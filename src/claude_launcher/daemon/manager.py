"""Session registry: create/kill/list plus definition persistence and restore.

Sessions die with the daemon (the tmux model), but their *definitions* are
persisted to ``sessions.json`` so a restarting daemon can relaunch the ones
marked ``restore``. Claude pins an id at creation; Codex reports its chosen id
through its rollout metadata immediately after spawn. Both are stored in the
definition so a relaunch recovers that session's own conversation.

Everything it does *not* relaunch is kept as a :class:`DeadSession` record,
so a session that exited (or opted out of restore) can still be respawned days
later. Archive is the normal retirement path and retains that record. Explicit
remove/clear calls are the exceptional paths that permanently drop it.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
# Bound apart from the module: tests stand a stub in for `time` (monotonic
# only), and the restore timings must not depend on what that stub carries.
from time import perf_counter as _perf_counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple, Union

from .. import borrowing, credentials, harnesses as harness_registry
from .. import dsh_provider
from .. import profile as profile_mod
from .. import profile_keys
from .. import projects
from .. import spawn as spawn_mod
from .. import parent_ref
from .. import transcripts
from .. import auto_compact as auto_compact_mod
from .. import codex_mode
from ..worktree_clone import links
from ..cflow2 import relocate as slot_relocate
from . import tree_access, tree_delete
from . import actors, briefing, codex_sessions, ctxsize, db, harness as harness_mod, pi_sessions
from . import progress as progress_mod
from . import line_sync, paths, pty_backend, search_records, session_events, session_input, session_states, spawn_events, thread_notices, vm_guard
from . import session_seq
from .harness import SessionDef
from .screen import BACKGROUND_RENDER_BUDGET, RenderBudget
from .session import (
    STATUS_BUSY, DeadSession, Session, _utcnow, delivery_wake, lost_output_note,
    unlaunched,
)
from . import dsh_tui_session
from .dsh_acp_session import DshAcpSession
from .dsh_tui_session import DshTuiSession

#: Either a live session or the record left behind by one that ended.
AnySession = Union[Session, DeadSession]

_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

#: Distinguishes "leave this MCP setting alone" from the explicit ``None``
#: that clears a session override in :meth:`SessionManager.mcp_settings`.
_MCP_UNCHANGED = object()

#: The fields a local reparent/detach clears so a session never holds a local
#: and a remote parent at once (claunch-oyrb6.2, SessionDef.remote_parent).
_NO_REMOTE_PARENT = dict(remote_parent=None, remote_parent_machine=None,
                         remote_parent_mesh=None)


def _remote_label(sdef) -> Optional[str]:
    remote = parent_ref.remote_of_sdef(sdef)
    return remote.label() if remote else None


def previous_parent(sdef) -> Optional[str]:
    return parent_ref.previous_label(sdef)

#: Longest user note a session may carry. The note is stored in the session
#: record and copied into the search corpus, so it is bounded rather than
#: free: a paste that lands here by accident must not grow either without
#: limit. The web UI's own field carries the same cap.
MAX_NOTE = 2000
#: Exit codes Windows stamps on a console process it ends itself, at a logoff
#: or a system shutdown/restart: DBG_TERMINATE_PROCESS (0x40010004). An exit
#: with this code is the machine going down around the session, not the
#: session ending — the daemon usually goes down a moment later, and until it
#: does it would otherwise record every such exit as final. 2026-09-23 11:09
#: KST: a Windows restart ended 23 sessions this way while the daemon was
#: still alive to persist them as exited, and the next boot's restore_all
#: skipped every one (claunch-wnwa5). POSIX exit statuses are 0-255, so the
#: value cannot come from anywhere else.
OS_ENDED_EXIT_CODES = frozenset({0x40010004})
log = logging.getLogger(__name__)

#: "Leave it as it is" for an optional keyword whose None means "drop".
_KEEP = object()

#: The ``by`` the restore queue wakes a delayed record with.
RESTORE_QUEUE = "restore-queue"

#: Wakes the daemon starts on its own, with no person asking for this
#: incarnation: the restore queue running late, a mesh delivery, a cflow
#: notice or reminder, a status-check refresh (and the cflow and cflow2
#: clocks' ``-checks`` requests to a held driver), the CLI's cflow nudge
#: (``/deliver``), and ``notice`` -- a delivery the daemon makes on its own
#: (a session reminder, a window or QA nudge, a beads wind-down, a restart
#: notice) that names itself with :func:`~.session.delivery_wake`, and
#: ``timer`` -- a report timer the agent set for itself, fired by the
#: daemon's clock (daemon/agent_timers.py), which is the agent's own schedule
#: but not a person at the keyboard. A
#: session woken by one of these does not get
#: :attr:`Session.resumed_by_human`, so a finished one-shot run's kill-on-end
#: still ends it (claunch-u9m6z: s122 was woken by a mesh delivery and the
#: kill was called off as if a person had respawned it). Any other ``by`` --
#: an attach, typed input, a peer's typed line, the API's wake, a QA
#: answer, a thread message -- is a person and keeps the deference; a
#: ``by`` missing from this set is read as a person, so a new wake source
#: errs toward keeping a session. ``message`` -- what a
#: :meth:`Session.deliver` that reaches a held session wakes it with when
#: its caller does not say otherwise -- stays out: that caller may be a
#: person's door (a forced QA answer, a rebrief, a retrospective), so only
#: a delivery made inside ``delivery_wake(...)`` is read as the daemon's
#: (claunch-2ri1b).
AUTOMATIC_WAKES = frozenset({
    RESTORE_QUEUE, "mesh", "cflow", "cflow2", "status-checks", "deliver",
    "cflow-checks", "cflow2-checks", "notice", "timer",
})


#: The wakes that end a pinned hold (claunch-oq0a8): the explicit wake route
#: (``POST /api/sessions/{name}/wake``, the web UI's Wake button) and a
#: person's own action in the plan panel (``plan``: a decision, feedback or
#: a stance choice, claunch-dwde7) and nothing else. A viewer's attach is
#: not one -- the web UI attaches to whatever it shows -- and neither is
#: typing to it or any daemon clock.
MANUAL_WAKES = frozenset({"api", "plan"})


def is_manual_wake(by: str) -> bool:
    """Whether a wake ``by`` may end a pinned hold."""
    return by in MANUAL_WAKES


def _on_running_loop() -> bool:
    """Whether the caller is on a thread with a running event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _daemon_loop(manager) -> Optional[asyncio.AbstractEventLoop]:
    """The loop the daemon runs on, read from a caller that may be elsewhere.

    ``threads_api`` and ``megathread_api`` reach the delivery paths through
    ``asyncio.to_thread``, so a held session's wake is asked for on a worker
    thread, where ``asyncio.get_running_loop()`` raises. Without this the
    wake was dropped there and a message to a *held* session -- a remote
    guest's block above all (daemon/shadow_threads.py runs ``deliver`` in a
    thread) -- never brought it back (claunch-98u4y). The loop is bound when
    the app starts (:meth:`SessionManager.bind_loop`); a manager no app has
    started answers None and the callers keep their old "cannot schedule"
    answer."""
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        pass
    loop = getattr(manager, "_app_loop", None)
    return loop if loop is not None and not loop.is_closed() else None


def _start_on(loop: asyncio.AbstractEventLoop, run, keep=None) -> bool:
    """Start the coroutine ``run()`` on ``loop``, from its thread or a worker.

    A thread route asks for a held session's wake from a worker thread
    (``threads_api`` delivers under ``asyncio.to_thread`` when a thread has a
    remote guest), where ``get_running_loop`` raises and ``create_task`` is
    not the caller's to take. There the task is made by ``call_soon_threadsafe``
    instead -- and because that answer is not synchronous, ``keep`` (the
    manager's ``_wake_tasks`` bookkeeping) runs where the task is made rather
    than at the call. False when the loop closed between the check and the
    hand-over (claunch-98u4y)."""
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None

    def start() -> None:
        try:
            task = loop.create_task(run())
        except RuntimeError:          # the loop closed under us
            return
        if keep is not None:
            keep(task)

    if running is loop:
        start()
        return True
    try:
        loop.call_soon_threadsafe(start)
    except RuntimeError:
        return False
    return True


def _same_registry_stamp(cached: tuple, stamp: tuple) -> bool:
    """Whether the cached record's stamp describes the record ``stamp`` does.

    The definition is compared by identity: the stamp holds the definition
    object itself, not its address. ``reconcile_models`` swaps the object
    (``dataclasses.replace``) and the allocator may hand the new one the
    freed address of the old, which is what an ``id()`` stamp reads as
    "unchanged" and then writes the old definition's record (claunch-onftx).
    Identity also keeps the ordinary poll cheap: it asks the one question
    that matters ("is this still that definition") instead of comparing a
    dozen fields whose equality would be a rebuild-free answer anyway only
    when the replacement changed nothing -- and a replacement that changes
    nothing is not what ``reconcile_models`` makes.
    """
    return cached[0] is stamp[0] and cached[1] == stamp[1]


def _remove_tree(path: Path, what: str = "archive") -> None:
    """Delete ``path`` and everything under it, ignoring what will not go.

    A link anywhere in it -- ``scratch/scope-<id>`` as a junction to a
    registered worktree (claunch-t9ska.13) -- is removed as itself and its
    target stays: :func:`tree_delete.remove_tree` walks with
    ``worktree_clone.links.classify``, not ``shutil.rmtree``. It logs what
    stayed in place.
    """
    tree_delete.remove_tree(path, what=what)


def sweep_sessions_trash(pid: Optional[int] = None) -> list[Path]:
    """Delete what earlier daemons left in :func:`paths.sessions_trash_root`.

    Archive moves a session's directory there and deletes it on a worker
    thread (:func:`_take_session_dir`); a daemon that ends before that
    deletion finishes leaves the moved tree behind, and nothing else ever
    removes it (claunch-4p0st.1.1.1.1). The boot calls this on a worker
    thread. Entries this process moved (``<name>.<pid>.<ns>`` with ``pid``,
    default this process) are skipped: their deletion is still running.
    Returns the entries it removed.
    """
    own = str(os.getpid() if pid is None else pid)
    root = paths.sessions_trash_root()
    try:
        entries = list(root.iterdir())
    except OSError:
        return []
    removed: list[Path] = []
    for entry in entries:
        parts = entry.name.rsplit(".", 2)
        if len(parts) == 3 and parts[1] == own:
            continue
        # A worktree moved here with its session directory no longer matches
        # its git registration: no removal can judge it, so the tree stays
        # for a person (claunch-t9ska.17).
        holding = tree_delete.find_worktrees(entry) \
            if links.classify(entry) == links.DIR else []
        if holding:
            log.warning("archive: %s in the trash holds %d worktree(s), left for a "
                        "person to check: %s", entry, len(holding), holding[:5])
            continue
        # One call for every kind: a junction in the trash (is_dir() True,
        # is_symlink() False on Windows) goes as a link, its target stays.
        _remove_tree(entry)
        if not tree_delete.exists(entry):
            removed.append(entry)
    if removed:
        log.info("archive: removed %d tree(s) left in %s", len(removed), root)
    return removed


def _take_session_dir(name: str, taken: Path) -> bool:
    """Remove an archived session's directory. Returns whether it is gone.

    Deleting a session directory walks every file it holds, and the auto
    archive clock files a batch of them per tick: on the event loop that
    walk held the daemon for 6.768s at a time (claunch-4p0st.1.1.1). On a
    running loop the directory is therefore renamed into
    :func:`paths.sessions_trash_root` -- one rename on the same file system --
    and the moved tree is deleted on a worker thread. The rename is what
    keeps a respawn safe while that deletion runs: the session constructor
    makes a new ``sessions/<name>`` that the worker never sees.

    A rename that fails (a file still open on Windows, permissions) leaves
    the directory where it was and reports it not cleaned, so a later archive
    tries again, as before. Without a running loop (the CLI, plain tests)
    the deletion runs inline: there is no loop to hold.
    """
    if not tree_delete.exists(taken):
        return True
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _remove_tree(taken)
        return not tree_delete.exists(taken)
    trash_root = paths.sessions_trash_root()
    moved = trash_root / f"{name}.{os.getpid()}.{time.monotonic_ns()}"
    try:
        trash_root.mkdir(parents=True, exist_ok=True)
        os.replace(taken, moved)
    except OSError as exc:
        log.warning("archive: could not move %s aside for removal: %s", taken, exc)
        return False
    loop.run_in_executor(None, _remove_tree, moved)
    return True


def _now_iso() -> str:
    """The lifecycle-marker timestamp format (``archived_at`` and the rest)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _known(**details) -> dict:
    """Event details minus the ones nobody knew: an actor is added to an
    event only when there is one (claunch-o6xws), so the events of a path
    that passes none read as they always did."""
    return {k: v for k, v in details.items() if v is not None}


def _append_transcript(name: str, data: bytes, gap: int) -> None:
    """Append output a session made while no daemon was attached to its
    transcript (claunch-xnnct.1), for a record no live Session writes."""
    if not data and not gap:
        return
    try:
        with open(paths.session_log(name), "ab") as fh:
            if gap:
                fh.write(lost_output_note(gap))
            fh.write(data)
    except OSError:
        log.warning("could not log %r's output from the PTY host", name, exc_info=True)


def ended_by_os(exit_code: Optional[int]) -> bool:
    """Whether ``exit_code`` says Windows ended the process at a logoff or
    shutdown (see :data:`OS_ENDED_EXIT_CODES`)."""
    return exit_code in OS_ENDED_EXIT_CODES


class ManagerError(Exception):
    """Raised for bad session names, duplicates, or unknown sessions."""


@dataclass
class _ChildPlan:
    """A child the spawn policy allowed, before its checkout and record."""
    session: Any
    child: dict
    request: dict
    parent: str
    placed: Optional[str]
    name: str
    requested: str
    identity: str
    created_by: Optional[dict]


class MemoryRefused(ManagerError):
    """A launch refused under memory pressure (claunch-eqhdk); the automatic
    callers back off and retry (:meth:`SessionManager.memory_backoff_wait`)."""


@dataclass
class _PendingClaim:
    """A conversation the daemon is still waiting for a harness to name.

    ``claim(timeout)`` scans for it and returns the id or ``None``;
    ``previous`` is the pinned id it will replace (``None`` when the launch
    pinned nothing yet), and the claim is dropped the moment the pin moves
    some other way. ``since`` and ``give_up`` bound the wait; ``what`` and
    ``cwd`` are for the log line when it is abandoned.
    """

    session: Session
    claim: Callable[[float], Optional[str]]
    previous: Optional[str]
    since: float
    give_up: float
    what: str
    cwd: str


def _brings_back(entry) -> bool:
    """Whether a registry record is one a boot actually brings back.

    The registry keeps every session it has ever known -- on this machine
    1551 records for ~48 live ones -- so a boot's progress and its total
    have to be counted over *this* population, not over the file. One
    predicate for both, or the banner runs past its own total
    (claunch-9akgh review).
    """
    return bool(
        isinstance(entry, dict)
        and (entry.get("was_running") or entry.get("delayed_at"))
    )


@dataclass
class HostRelaunch:
    """What :meth:`SessionManager.relaunch_host_ended` did, by name: the
    pass's share of the lists a boot fills for its restore queue and resume
    nudge (claunch-hor3b.1)."""

    relaunched: List[str] = field(default_factory=list)
    #: Filed delayed, for a restore queue to wake (``restore_stagger`` set).
    delayed: List[str] = field(default_factory=list)
    #: Relaunch raised: filed failed.
    failed: List[str] = field(default_factory=list)
    #: Its program outlived the host (an orphan the host's SIGKILL left):
    #: not relaunched, as a boot does not relaunch a session still running
    #: in a host it cannot reach -- a second copy of one conversation.
    running: List[str] = field(default_factory=list)
    busy: List[str] = field(default_factory=list)
    idle: Dict[str, Optional[str]] = field(default_factory=dict)
    #: The same names' long-turn record (:attr:`SessionManager.resumed_idle_work`).
    idle_work: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    blank: List[str] = field(default_factory=list)


class _Adoption:
    """An adoption halfway through a restore (claunch-opirg).

    :meth:`SessionManager._adopt_begin` stages the session and re-attaches
    it to the PTY host; :meth:`build` rebuilds its screen from the log tail
    and the host's replay; :meth:`SessionManager._adopt_finish` hands that
    screen over and starts the session. ``build`` is the pyte work -- 0.3s
    a session -- and touches nothing the event loop holds, so the boot runs
    it on a worker thread; the synchronous restore runs it inline.
    """

    def __init__(self, host, sdef, entry, row, session, handle, replay, reply, rec):
        self.host, self.sdef, self.entry, self.row = host, sdef, entry, row
        self.session, self.handle = session, handle
        self.replay, self.reply, self.rec = replay, reply, rec
        # Read here, on the loop: the build must not touch session.screen.
        screen = session.screen
        self._size = (screen.cols, screen.rows, screen.history_limit)
        self.screen = None
        #: Raised by the build, kept for :meth:`_adopt_finish` to raise on
        #: the loop -- an exception out of a worker thread would end the
        #: boot's whole restore instead of this one adoption.
        self.error: Optional[BaseException] = None
        self.seconds = 0.0

    def build(self) -> None:
        t0 = _perf_counter()
        try:
            cols, rows, limit = self._size
            self.screen = self.session.adopted_screen(
                self.replay, self.rec, cols, rows, limit
            )
        except Exception as exc:
            self.error = exc
        finally:
            self.seconds = _perf_counter() - t0


#: The definition fields a restart can change, and the name a person reads for
#: each in the restart message (:func:`resume.session_restarted_block`). Order matters:
#: it is the order the message lists them in.
_RESTART_SETTINGS: Tuple[Tuple[str, str], ...] = (
    ("profile", "profile"),
    ("model", "model"),
    ("borrow", "borrow"),
    ("null_token", "null token"),
    ("disable_artifact_tool", "Artifact tool"),
)

#: Definition fields whose change re-resolves the settings env: such an edit
#: clears the snapshot so the relaunch captures a fresh one atomically. An
#: ``env``-only edit (ENABLE_TOOL_SEARCH, CLAUNCH_MCP_SURFACE, auto-compact) is
#: an explicit override on top of the snapshot and must not replace it.
_SNAPSHOT_REFRESH_FIELDS = frozenset(
    {
        "profile",
        "borrow",
        "harness",
        "model",
        "effort",
        "tools",
        "null_token",
        "args",
        "disable_artifact_tool",
    }
)


def _setting_changes(
    old: SessionDef, new: SessionDef
) -> Dict[str, Tuple[Any, Any]]:
    """Which restart settings actually moved, by label, before -> after.

    Named apart from the message that renders them so a test can pin the pair
    the person reads without also pinning the prose (the labels above are the
    contract; the sentences are not).

    Only :data:`_RESTART_SETTINGS` is consulted — ``cwd``, ``args``, ``env``
    and the Artifact-tool-adjacent fields other restarts change are outside
    this message's purpose, which is to name the definition fields a person
    can answer for. ``profile`` is listed for the restarts that do move it
    (a migrate or a spawn); the Restart settings route no longer offers it
    (claunch-credy). A restart that moves only the excluded fields finds this
    empty, and the caller
    (:meth:`SessionManager._announce_restart`) treats empty as "no setting to
    name" and sends nothing: the user picked a notice for restarts that
    actually change an answer, not a turn for every relaunch. So the four
    restarts that only move ``args``/``env`` (skip-permissions, runtime mode,
    auto-compact, set-key) relaunch the process without a notice. That is a
    known gap, not an oversight — widening it is a decision on the board, not
    a detail of this helper.
    """
    changes: Dict[str, Tuple[Any, Any]] = {}
    for field_name, label in _RESTART_SETTINGS:
        before = getattr(old, field_name, None)
        after = getattr(new, field_name, None)
        if before != after:
            changes[label] = (before, after)
    return changes


class _SessionMap(dict):
    """The registry dict, carrying a membership epoch (claunch-n95vg).

    :meth:`SessionManager._by_creation` used to sort the whole registry on
    every call, and the loop calls it from ``list``, ``children``,
    ``live_children`` and ``descendants``. At fleet scale that sort is the
    most sampled loop frame; sorting once per membership change instead
    needs a cheap, unfakeable signal that the membership changed.

    Bumping ``epoch`` inside every mutating dict method is that signal: a
    mutation site added later cannot forget to invalidate the snapshot,
    because it cannot insert or delete without going through one of these.
    A plain dict assigned over ``self._sessions`` (a test double, say) has no
    epoch, and :meth:`SessionManager._tree_snapshot` falls back to sorting on
    every call -- slower, never wrong.
    """

    __slots__ = ("epoch", "on_state")

    def __init__(self, *args, on_state=None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.epoch = 0
        #: Told whenever a record's state field is written (claunch-tyuio;
        #: ``session._StateNotified``). Attached here, where every record
        #: enters, so no creation path can forget it.
        self.on_state = on_state

    def __setitem__(self, key, value) -> None:  # type: ignore[override]
        super().__setitem__(key, value)
        if self.on_state is not None:
            try:
                value._state_hook = self.on_state
            except AttributeError:      # a record type without the hook
                pass
        self.epoch += 1

    def __delitem__(self, key) -> None:  # type: ignore[override]
        super().__delitem__(key)
        self.epoch += 1

    def pop(self, *args, **kwargs):  # type: ignore[override]
        value = super().pop(*args, **kwargs)
        self.epoch += 1
        return value

    def popitem(self):  # type: ignore[override]
        value = super().popitem()
        self.epoch += 1
        return value

    def clear(self) -> None:  # type: ignore[override]
        super().clear()
        self.epoch += 1

    def update(self, *args, **kwargs) -> None:  # type: ignore[override]
        super().update(*args, **kwargs)
        self.epoch += 1

    def setdefault(self, key, default=None):  # type: ignore[override]
        present = key in self
        value = super().setdefault(key, default)
        if not present:
            self.epoch += 1
        return value


class SessionManager:
    #: Filesystem discovery for a rollout that Codex has not written yet is
    #: retried from ordinary manager reads.  One dashboard request can perform
    #: hundreds of those reads, so retries are rate-limited per manager rather
    #: than repeated once per ``get()`` call.
    #: How long the launch-time wait (off the loop) gives Codex to write
    #: its rollout before the listing-poll retries take over.
    _CODEX_CLAIM_LAUNCH_TIMEOUT = 2.0
    #: How long :meth:`persist_soon` waits, so the relaunches that land
    #: together after a restart share one registry write (claunch-7l7b7).
    PERSIST_COALESCE_SECONDS = 1.0
    _CODEX_CLAIM_RETRY_INTERVAL = 1.0
    #: The interval grows (doubling, up to this) while a claim keeps
    #: failing, and the claim is abandoned after ``_CODEX_CLAIM_GIVE_UP``
    #: seconds. A rollout that never matches — the session's cwd is not the
    #: one Codex recorded (a workspace/cwd mismatch on restore) — otherwise
    #: means one filesystem scan per second on the event loop for the life
    #: of the session; on 2026-09-11 that scan, slowed to seconds each by a
    #: bloated heap, was what kept the daemon from answering at all.
    _CODEX_CLAIM_RETRY_MAX = 30.0
    _CODEX_CLAIM_GIVE_UP = 600.0
    #: How long the off-loop wait after a codex ``/new`` lasts before the
    #: claim is left to the listing polls. Codex writes the rollout at the
    #: command, so this usually settles it; it is a head start, not a limit.
    _CODEX_SWITCH_WAIT = 3.0
    #: How long a pi ``/new`` claim stays pending. pi writes the file with
    #: the first assistant answer after the command, and a session can sit
    #: unanswered for a long time; the scan behind it is one directory
    #: listing plus the first line of each new file, so waiting is cheap.
    _PI_SWITCH_GIVE_UP = 6 * 3600.0

    def __init__(
        self,
        *,
        idle_threshold: float,
        scrollback: int,
        restore_default: bool,
        focused_session_scheduling: bool = True,
        background_render_delay: float = 0.05,
        background_render_budget: float = BACKGROUND_RENDER_BUDGET,
        restore_stagger: float = 0.0,
    ) -> None:
        self.idle_threshold = idle_threshold
        #: Seconds between the restore queue's relaunches
        #: (``restore_stagger_seconds``, claunch-0j6gb.2). 0 — the default
        #: here, so a manager built without the daemon's config behaves as it
        #: always did — relaunches everything inside :meth:`restore_all`.
        self.restore_stagger = max(0.0, float(restore_stagger or 0.0))
        self.scrollback = scrollback
        self.restore_default = restore_default
        self.focused_session_scheduling = focused_session_scheduling
        self.background_render_delay = background_render_delay
        #: One bucket for every background feeder in this daemon (see
        #: ``screen.RenderBudget``): the sum of unattended rendering, not the
        #: per-session pace, is what saturated the loop on 2026-09-11.
        self.render_budget = RenderBudget(background_render_budget)
        #: The registry sorted into its seven state partitions
        #: (claunch-tyuio; see :meth:`state_lists`). Rebuilt with the tree,
        #: and moved one name at a time by :meth:`note_state` when a record
        #: changes state without the registry's membership moving. Set before
        #: the registry below, whose on_state hook reads it.
        self._state_lists: Optional[session_states.StateLists] = None
        #: Told when a record moves to another state partition
        #: (:meth:`add_state_listener`, claunch-2zzjl), and the partition each
        #: name was last announced in, so a write of an unchanged value is
        #: not announced again.
        self._state_listeners: List[Callable[[], None]] = []
        self._announced: Dict[str, str] = {}
        self._sessions: Dict[str, AnySession] = _SessionMap(on_state=self.note_state)
        #: The creation-ordered list and the parent index, rebuilt from
        #: ``_sessions`` at most once per membership epoch (claunch-n95vg;
        #: see :meth:`_tree_snapshot`).
        self._tree_epoch = -1
        self._tree_map: Optional[Dict[str, AnySession]] = None
        self._tree_order: List[Tuple[str, AnySession]] = []
        self._tree_index: Dict[str, List[str]] = {}
        self.events = session_events.Events(paths.daemon_dir())
        #: Failed and downgraded session creations, as warning events on the
        #: session a person would look at (claunch-is4o4). Installed here so
        #: the modules that meet a failure without a manager handle
        #: (``onboard.inherit_mesh``, ``cflow2_exec``, ``delayed_sweep``) can
        #: report through ``spawn_events.report``.
        self.spawn_failures = spawn_events.Failures(self.events, self._spawn_target)
        spawn_events.install(self.spawn_failures)
        #: What each session last published about its own progress (see
        #: :mod:`progress`): fed by the OSC hook set in :meth:`stage` and by
        #: ``POST /api/sessions/{name}/progress``, read by the list routes.
        self.progress = progress_mod.ProgressStore(paths.session_progress_json())
        #: The durable session registry (:mod:`claude_launcher.daemon.db`). One
        #: row per session; :meth:`persist` writes it, :meth:`restore_all` reads
        #: it. A daemon that predates the database hands its ``sessions.json``
        #: over here, once.
        self._store = db.SessionStore(paths.sessions_db())
        imported = self._store.migrate_from_json(paths.sessions_json())
        if imported:
            log.info(
                "migrated %d session record(s) from sessions.json into "
                "sessions.db", imported,
            )
        #: True only while :meth:`restore_all` is still filling the set. Any
        #: persist made meanwhile must upsert without pruning, or it would
        #: delete every record not loaded yet; relaunches skip theirs.
        self._loading = False
        #: True from :meth:`expect_restore` (the daemon's boot, before the
        #: port answers) until the first :meth:`restore_all` /
        #: :meth:`restore_all_async` has finished. A name this manager does
        #: not know yet is then a session still to be brought back, not one
        #: that ended: the window kept its waiters for their clients to rejoin
        #: and reaped them as dead sessions half a second into the restore
        #: (claunch-qzomq: ``kept 13`` at 16:50:49, ``reaped 13`` at 16:50:56,
        #: the fleet adopted at 16:52:31).
        self.restore_pending = False
        #: Seconds the current :meth:`restore_all` spent per launch step.
        self._restore_clock = {
            "prepare": 0.0, "spawn": 0.0, "attach": 0.0, "adopt": 0.0,
            "yield": 0.0,
        }
        #: Names whose relaunch failed in the current :meth:`restore_all`.
        #: The pass is a generator now, so the return value cannot carry
        #: them out of it; the two callers read this instead.
        self._restore_failed: List[str] = []
        #: Set by :meth:`clear` and :meth:`remove` for the one persist that
        #: follows, so a *deliberate* empty write is allowed to prune the store
        #: to empty — the one case the empty-snapshot guard must let through.
        self._allow_empty_persist = False
        #: Names :meth:`restore_all` relaunched that the previous daemon
        #: recorded as *working* — the audience for the resume nudge
        #: (:mod:`claude_launcher.daemon.resume`). Written once per process,
        #: at restore; empty on a daemon that restored nothing.
        self.resumed_busy: List[str] = []
        #: Names :meth:`restore_all` relaunched that were *idle* at the
        #: shutdown, with the PTY stamp (``last_output_at``) the previous
        #: daemon recorded for them. An idle agent may have ended its turn
        #: to wait for a background command, which the restart killed, so
        #: nothing will start its next turn either; the resume nudge reads
        #: the stamp to tell such a session from one that finished long ago
        #: (claunch-ccoof).
        self.resumed_idle: Dict[str, Optional[str]] = {}
        #: The same idle names' record of continuous work (claunch-trh9f.5):
        #: ``{"long_turn_at": <ISO end of the latest turn of at least
        #: activity.LONG_TURN seconds, or None>, "turns_seen": <whether the
        #: harness showed a turn signal at all>}``. The resume nudge counts an
        #: idle session as cut off only when a long turn ended shortly before
        #: the restart; a harness without a turn signal keeps the PTY stamp.
        self.resumed_idle_work: Dict[str, Dict[str, Any]] = {}
        #: The long-turn record each restored record came back with, so a
        #: session that ran no turn in this process still writes it at the
        #: next persist (:meth:`_long_turn_record`).
        self._restored_turns: Dict[str, Dict[str, Any]] = {}
        #: Names :meth:`restore_all` relaunched whose conversation was *not*
        #: on disk yet, so the restore opened an empty one
        #: (:func:`harness.restores_blank`). Kept apart from
        #: :attr:`resumed_busy` because the two ask different questions: that
        #: one is "was a turn cut off", this one is "did the session come back
        #: knowing anything at all". A session can be on both lists, on either,
        #: or on neither, and an *idle* blank restore still lost everything it
        #: knew — so this list is not filtered by what the session was doing.
        self.resumed_blank: List[str] = []
        #: Names :meth:`restore_all` took over from the PTY host still
        #: running (claunch-xnnct.1). The conversation was never lost, but
        #: the restart cut the daemon-mediated side of whatever the session
        #: was doing, so an adopted session joins the resume nudge's
        #: audience on the same lists a relaunched one lands on
        #: (:attr:`resumed_busy` / :attr:`resumed_idle`, claunch-slia4).
        self.adopted: List[str] = []
        #: Names :meth:`restore_all` filed as *delayed* instead of relaunching
        #: (claunch-0j6gb.2), in registry order; the restore queue
        #: (:mod:`claude_launcher.daemon.restore_queue`) ranks and wakes
        #: them. They are also on :attr:`resumed_busy` / :attr:`resumed_idle`
        #: as their state said, so the resume nudge reaches them once they
        #: are up.
        self.restore_queue: List[str] = []
        #: The delayed names that were mid-turn when the previous daemon went
        #: down. A delayed record reads ``exited``, so :meth:`persist` would
        #: otherwise write ``was_busy: False`` for it and a second restart
        #: before its turn would forget it was working.
        self._delayed_busy: Set[str] = set()
        #: Called with the new incarnation each time a delayed record comes
        #: back, whatever woke it (the queue, a viewer, a message). The resume
        #: nudge registers here: whether a codex restore is blank is only
        #: known once the launch has run.
        self.delayed_wake_hooks: List[Callable[[Session], None]] = []
        #: Called with a *failed* record when a person settles it (kill,
        #: archive, remove — :meth:`unhold`): the part of its ending the
        #: failure put off. The board registers its sweep here as well as on
        #: :attr:`exit_hooks`, and skips a failed session on the latter
        #: (claunch-0j6gb.1); every other exit hook already ran at the exit.
        self.settle_hooks: List[Callable[[AnySession], None]] = []
        #: Called with ``(session, how)`` when a record leaves the working
        #: fleet: ``how`` is ``archived`` (:meth:`archive`, the first time)
        #: or ``removed`` (:meth:`remove`). The gate registry closes the
        #: session's open gates here (claunch-6vq2m.1); an exit is not a
        #: filing -- a killed or paused session's gates stay open.
        self.filed_hooks: List[Callable[[AnySession, str], None]] = []
        #: Called with ``(session name, how, kept rows)`` when archive or
        #: ``clear --logs`` left a session directory in place because a
        #: registered worktree in it stayed (claunch-t9ska.17): the daemon
        #: tells a person which paths and why (one notice per pass).
        self.kept_tree_hooks: List[Callable[[str, str, list], None]] = []
        #: Called with a session once its child is gone for good — whatever
        #: ended it. Registered by whoever has a stake in an ending (the
        #: board sweep, :mod:`claude_launcher.daemon.beads`); not called for
        #: the endings a daemon shutdown causes, which are not endings at
        #: all — those sessions come back with the next daemon.
        self.exit_hooks: List[Callable[[Session], None]] = []
        #: Called with a session as it comes up again — a launch (respawn,
        #: restore, resume) and the adopt of a surviving PTY. Registered by
        #: whoever has something queued for a session that was ended and has
        #: no terminal to type into (:mod:`claude_launcher.daemon.thread_notices`
        #: is typed in from here). :meth:`_flush_wake_messages` is the
        #: manager's own, for the queue a pinned hold keeps.
        self.launch_hooks: List[Callable[[Session], None]] = [
            self._flush_wake_messages,
        ]
        #: Called with the new incarnation after :meth:`respawn` /
        #: :meth:`respawn_async` -- a person's resume, a hold's wake, a
        #: delayed record's turn. The opening a session never received is
        #: handed over from here (``onboard.deliver_owed_opening``,
        #: claunch-5e0uv).
        self.respawn_hooks: List[Callable[[Session], None]] = []
        # Old process objects, not names: the replacement must still report
        # its own exit normally. Values record an exit received during restart.
        self._restarting: Dict[int, bool] = {}
        #: The restart notices (:meth:`_announce_restart`) still being typed.
        #: Held so they are not garbage-collected mid-wait, and cancellable
        #: with the manager.
        self._restart_notices: Set[asyncio.Task] = set()
        #: Called, with nothing, after every :meth:`persist` — the one funnel
        #: every registry change goes through (a session created, exited,
        #: re-parented, re-labelled). The search index's fleet corpus follows
        #: the registry from here (:meth:`daemon.rag.RagService.enqueue`);
        #: not called while the daemon is shutting down.
        self.change_hooks: List[Callable[[], None]] = []
        self.shutting_down = False
        #: The sessions :meth:`shutdown_all` found running and is ending,
        #: by name, with no ending already asked for. Their exit is the
        #: daemon's, so :meth:`persist` keeps them ``was_running`` after it:
        #: a persist that lands mid-shutdown -- a board sweep finishing, a
        #: kill request still being served -- otherwise read ``exited`` off
        #: the live objects and filed them as plain kills, and the next boot
        #: retired every one of them (claunch-5aysr.1: 52 of 92 sessions at
        #: the 2026-10-15T12:00:46Z restart). A verb that asks for one of
        #: them to end meanwhile takes it out (:meth:`_asked_to_end`), and an
        #: archive files it away for good (an archived record never restores).
        self._ended_by_shutdown: Dict[str, AnySession] = {}
        #: Records :meth:`restore_all` retired because they did not come back
        #: at a restart — the ``--no-restore`` sessions that were running when
        #: the previous daemon went down, and the relaunches that failed. Their
        #: exit never reaches :attr:`exit_hooks`: the hook is only wired in
        #: :meth:`create`, and by the time :meth:`restore_all` runs the board
        #: does not even exist yet. The board sweep their ending calls for is
        #: owed at boot, and :meth:`take_retired_for_sweep` is who collects it.
        self._retired_for_sweep: List[DeadSession] = []
        #: One lock per name for :meth:`wake_async`, and the tasks
        #: :meth:`wake_soon` scheduled (kept so they are not collected).
        self._wake_locks: Dict[str, asyncio.Lock] = {}
        #: Per name: (refusals in a row, monotonic time before which no
        #: automatic wake tries again) -- see :meth:`_note_memory_refusal`.
        self._memory_backoff: Dict[str, Tuple[int, float]] = {}
        #: The one lock an async create holds from naming to registration:
        #: the API create route (as ``app["session_stage_lock"]``),
        #: :meth:`stage_child_async` and :meth:`create_async` for a new
        #: session (the simulation API; a restore takes no lock). One object, so no two of them settle or reserve
        #: the same name while another prepares off the loop
        #: (claunch-0ephi.2, claunch-lrt95.16.1.3). Held on the loop only,
        #: never acquired inside a worker thread.
        self.stage_lock = asyncio.Lock()
        self._wake_tasks: Set[asyncio.Task] = set()
        #: The daemon's own loop, bound by :meth:`bind_loop` when the app
        #: starts. ``threads_api``/``megathread_api`` reach the delivery paths
        #: from worker threads (``asyncio.to_thread``), where asking for "the
        #: running loop" raises; a held session's wake asked for there used to
        #: be dropped and the message never typed in (claunch-98u4y).
        self._app_loop: Optional[asyncio.AbstractEventLoop] = None
        # Notifications belong to a name while its replacement is staged.
        # A staged Session is registered before launch_async finishes.
        self._wake_messages: Dict[str, List[str]] = {}
        self._wake_message_tasks: Dict[str, asyncio.Task] = {}
        #: Names whose pending message wake a person's message joined after
        #: a notice started it (:meth:`queue_message`).
        self._wake_message_people: Set[str] = set()
        #: Names mid-wake. The respawn takes the record out of the registry
        #: while the new child spawns, and a reader in that gap must not
        #: take the session for removed (:meth:`is_waking`).
        self._waking: Set[str] = set()
        #: Blocks a wake queued for the returned session that are still
        #: waiting to be typed in -- the resumed TUI settling can take
        #: seconds, and the row reads `waking` until the block lands
        #: (:meth:`waking_now`, claunch-dwde7).
        self._wake_delivering: Dict[str, int] = {}
        # A harness can write the file that names its conversation well after
        # the moment claunch would like to know it: codex writes its rollout
        # after the launch wait expires, pi writes the file ``/new`` creates
        # only with the first assistant answer. Every such claim is kept here
        # with the snapshot it was armed from, so ordinary dashboard polling
        # can settle it later (:meth:`_recover_claims`) without blocking the
        # session or falling back to whichever conversation is newest.
        self._pending_claims: Dict[str, _PendingClaim] = {}
        self._next_claim_retry = 0.0
        self._claim_interval = self._CODEX_CLAIM_RETRY_INTERVAL
        #: A TUI keeps one process alive across ``/new`` while changing the
        #: conversation underneath it (codex its rollout UUID, pi its session
        #: file). Each watcher is armed from that exact terminal command, with
        #: a pre-command snapshot, so concurrent sessions in the same cwd
        #: cannot be confused by a cwd-wide "latest" lookup.
        self._codex_switch_tasks: Dict[str, asyncio.Task] = {}
        self._codex_launch_tasks: Dict[str, asyncio.Task] = {}
        self._dsh_tui_launch_tasks: Dict[str, asyncio.Task] = {}
        #: Background flushes of operator lines queued while a session was
        #: exited (see :meth:`flush_queued_input`); held so none is collected.
        self._input_flush_tasks: Set[asyncio.Task] = set()
        #: The write :meth:`persist_soon` scheduled and has not run yet;
        #: any :meth:`persist` takes its place.
        self._persist_handle: Optional[asyncio.TimerHandle] = None
        #: The one thread a loop-side :meth:`persist` hands its registry write
        #: to (claunch-4p0st.4), made on the first such write. One worker, so
        #: the writes run in the order they were made.
        self._persist_executor: Optional[ThreadPoolExecutor] = None
        #: Each snapshot's number, taken when it is built, and the number of
        #: the last one written: a write whose snapshot is older than what is
        #: already on disk is skipped, so the last state built is the one
        #: that stays (claunch-dgnv.1.1) whichever thread writes it.
        self._persist_seq = 0
        self._persist_written_seq = 0
        #: Held across a write; the counter has its own lock so the loop never
        #: waits on a write to number its snapshot.
        self._persist_lock = threading.Lock()
        self._persist_seq_lock = threading.Lock()
        #: Each session's registry record from the last snapshot, with the
        #: stamp it was built from (claunch-3q2j2). Built fresh in this
        #: method, the record costs ``sdef.to_dict()`` for every session --
        #: 7,662 records on this machine, 0.10-0.71s a write by measurement,
        #: and it was the innermost frame of the loop's longest stall at one
        #: restart (8.864s) -- while almost all of them are unchanged between
        #: two persists. A stamp that matches
        #: means every value the record carries still reads the same, so the
        #: stored dict is written again as it is; only the sessions that
        #: changed are rebuilt, on the persist thread (see :meth:`persist`).
        #: Keyed by name, and rebuilt each snapshot from the sessions present
        #: then, so a removed session's record dies here too. The pair is
        #: stored with ``None`` while its build is in flight and replaced by
        #: the (stamp, record) pair in one assignment, so two threads
        #: persisting at once (the loop and the model-reconcile worker) can
        #: only make one of them rebuild a record it could have reused --
        #: never reuse one whose stamp does not match.
        self._registry_cache: Dict[str, Tuple[tuple, Optional[dict]]] = {}

    @property
    def _pending_codex_claims(self) -> Dict[str, "_PendingClaim"]:
        """The pending claims, under the name the codex-only version had."""
        return self._pending_claims

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    def stage(
        self,
        sdef: SessionDef,
        *,
        restoring: bool = False,
        created_at: Optional[str] = None,
        last_visited_at: Optional[str] = None,
        last_input_at: Optional[str] = None,
        delivery_hold: bool = False,
        auto: Optional[bool] = None,
        parent: Optional[str] = None,
        prepared: bool = False,
    ) -> Session:
        """Register a session without starting it.

        The first half of :meth:`create`, separated because onboarding has to
        happen in between: a mesh join and a cflow run both key on the session
        (the join refuses a name that is not a live session here), while the
        opening message they compose has to be known *before* the harness is
        spawned to be passed on its command line. So the session is real from
        this point — named, registered, joinable — and not yet running.

        Every staged session must be either :meth:`launch`ed or
        :meth:`discard`ed; nothing else should be handed one.

        ``created_at`` carries an existing session's creation time into the
        object replacing it. Only the relaunch paths pass it (restore,
        respawn, redefine): those keep the name, the conversation, the mesh
        memberships and the parent edge, so the creation time is one more
        thing that must survive them — see :meth:`list`.
        ``last_visited_at``/``last_input_at`` ride along on the same argument
        and for the same reason: when a person last looked in on this session
        and last typed into it are facts about the session, not about the
        process, and a relaunch that dropped them would tell the rail that
        nobody has ever been near a session somebody was reading a minute ago.
        ``delivery_hold`` rides in on the same terms and for the same reason:
        a person pinned this session shut, and the relaunch is that session
        continuing, so the pin continues with it (see
        :attr:`Session._delivery_hold`).

        ``auto`` says whether ``sdef.name`` is a name the counter handed out
        or one a person typed, and it exists because the definition cannot
        answer that: :meth:`stage_child` and the web create route settle a
        candidate and put it *on the definition* before arriving here, so a
        filled-in name means "the caller already chose" for a hand-typed
        ``s9000`` and for the counter's ``s7`` alike. ``None`` — every path
        that builds a definition itself — means "read it off the name": empty
        is an auto assignment, filled in is a choice. Only an auto name moves
        the counter.

        ``parent`` is the session this one is being created as a child of, when
        the definition alone cannot say so — it is the same value
        :meth:`stage_child` passes to :meth:`settle_name`, and it only matters
        for an auto name (it decides which counter the name spends). The
        definition's own ``parent`` is used when this is ``None``, so a
        caller that only fills the field is still named as a child.

        ``prepared`` says ``sdef`` already came out of :meth:`prepare_stage`:
        its name is reserved and its location recorded, so only the in-memory
        half runs here. The create route prepares in a worker thread, under
        its stage lock, because that half is disk writes and ``git`` runs
        (claunch-lrt95.16.1.1); every other caller lets stage() prepare.
        """
        if prepared:
            name = sdef.name
            if name in self._sessions:
                # Another path registered it while the preparation ran in its
                # thread; the reservation on disk is spent, as discard's is.
                # A restore recorded no location, so it has nothing to give back.
                if not restoring:
                    self._release_prepared(sdef)
                raise ManagerError(f"session {name!r} already exists")
        else:
            sdef = self.prepare_stage(sdef, restoring=restoring, auto=auto, parent=parent)
            name = sdef.name
        if created_at is None:
            created_at = self._fresh_created_at()
        try:
            normalized = harness_mod.normalize(sdef, restoring=restoring)
            entry = harness_registry.get(normalized.harness)
            if (
                entry is not None
                and entry.provider_adapter == dsh_provider.ADAPTER
                and normalized.harness == "dsh-acp"
            ):
                session_cls = DshAcpSession
            elif (
                entry is not None
                and entry.provider_adapter == dsh_provider.ADAPTER
                and normalized.harness == dsh_provider.TUI_HARNESS
            ):
                session_cls = DshTuiSession
            else:
                session_cls = Session
            session = session_cls(
                normalized,
                idle_threshold=self.idle_threshold,
                scrollback=self.scrollback,
                created_at=created_at,
                last_visited_at=last_visited_at,
                last_input_at=last_input_at,
                delivery_hold=delivery_hold,
                focused_session_scheduling=self.focused_session_scheduling,
                background_render_delay=self.background_render_delay,
                render_budget=self.render_budget,
            )
        except BaseException:
            # A refused definition (an unknown profile, say) after the
            # preparation: nothing is registered, so the tree it took goes back.
            if not restoring:
                self._release_prepared(sdef)
            raise
        session.on_exit = self._session_exited
        session.on_command_submitted = self._session_command_submitted
        session.on_progress = self._session_progress
        session.wake_on_message = self.wake_async
        session.queue_on_message = self.queue_message
        session.message_restore_pending = self.message_restore_pending
        session.staged_by = asyncio.current_task()
        self._sessions[name] = session
        return session

    def prepare_stage(
        self,
        sdef: SessionDef,
        *,
        restoring: bool = False,
        auto: Optional[bool] = None,
        parent: Optional[str] = None,
    ) -> SessionDef:
        """The disk half of :meth:`stage`: ``sdef`` with its name reserved and
        its location recorded. Safe to run in a worker thread; it registers
        nothing (claunch-lrt95.16.1.1).

        The name is reserved here, and only here: every check that could
        refuse this request has already passed, so a number is spent only on
        a session that is going to exist. That is why the resume check runs
        first -- it reads only the registry and can refuse.
        ``settle_name`` (which callers that must name a worktree use) computes
        a candidate and writes nothing -- see its docstring for why the two
        are split.

        A caller that prepares and then does not stage hands the result to
        :meth:`_release_prepared`; the number stays spent, as in
        :meth:`discard`.
        """
        sdef = self._resolve_resume(sdef)
        requested = str(sdef.name or "")
        if auto is None:
            auto = not requested.strip()
        holder = parent if parent is not None else (sdef.parent or None)
        name = self._reserve(
            self.settle_name(requested, parent=holder), auto=auto, parent=holder
        )
        sdef = replace(sdef, name=name)
        if not restoring:
            sdef = self._record_location(sdef)
        return sdef

    def _release_prepared(self, sdef: SessionDef) -> None:
        """Give back what :meth:`prepare_stage` recorded for a session that
        will not be staged: the tree it took ownership of. Like
        :meth:`discard`, the reserved number is not handed back."""
        if self._sessions.get(sdef.name) is None:
            tree_access.release_owner(sdef.name)

    def _session_progress(self, session: Session, body: bytes) -> None:
        """Store a progress sequence a session wrote to its terminal.

        One the store refuses is dropped with a debug line: the program that
        wrote it has no channel to hear an error on, and its output must go
        on regardless.
        """
        try:
            self.progress.set(session.sdef.name, progress_mod.parse_osc(body))
        except ValueError as exc:
            log.debug("progress from %r refused: %s", session.sdef.name, exc)

    def _session_command_submitted(self, session: Session, command: str) -> None:
        """Follow the conversation a TUI's ``/new`` replaces underneath it.

        Codex keeps one process alive across ``/new`` while changing the
        rollout UUID; pi does the same while changing its session file. Both
        leave the definition's pinned conversation pointing at the one the
        session just left, so a restore would reopen that one and the
        transcript page would read it. The watcher is armed from the exact
        command, with a snapshot taken before it reaches the child, so
        concurrent sessions in one cwd cannot be confused by a cwd-wide
        "latest" lookup. Other submitted lines are ignored here.
        """
        words = command.split()
        if not words or words[0] != "/new":
            return
        if self._sessions.get(session.sdef.name) is not session:
            return
        if session.sdef.harness == "codex":
            self._watch_codex_new(session)
        elif session.sdef.harness == harness_mod.PI_HARNESS:
            self._watch_pi_new(session)

    def _watch_codex_new(self, session: Session) -> None:
        """Arm the claim for the rollout codex is about to write for ``/new``.

        The claim is a *pending* one (:meth:`_arm_claim`), retried by the
        listing polls, and only additionally waited for a few seconds off the
        loop. The one-shot wait this replaced gave up after three seconds and
        left the pin on the superseded rollout: measured on this machine
        2026-09-14, session ``s536`` ran ``/new`` at 09:46:39Z, codex wrote
        rollout ``01a09f4f`` for that cwd the same second, and the daemon
        logged "could not discover Codex /new conversation id" at 09:46:42 --
        after which every restore reopened the conversation from before the
        command. Why the scan inside the window missed a file that a scan
        today finds is not known; what is known is that a claim with no
        second chance is the wrong shape for a file another process writes.
        """
        name = session.sdef.name
        try:
            prof = profile_mod.require_selector(session.sdef.profile or "")
            entry = harness_registry.get("codex")
            if entry is None:
                return
            codex_home = entry.profile_home(prof.config_dir)
            known = codex_sessions.snapshot(codex_home)
        except Exception:
            log.exception(
                "could not snapshot Codex rollouts before /new in session %r",
                name,
            )
            return
        cwd = session.sdef.cwd
        self._arm_claim(
            session,
            what="codex /new",
            cwd=cwd,
            claim=lambda timeout: codex_sessions.claim_new(
                codex_home, cwd, known, timeout=timeout
            ),
            previous=session.sdef.conversation_id,
            give_up=self._CODEX_CLAIM_GIVE_UP,
        )
        previous = self._codex_switch_tasks.pop(name, None)
        if previous is not None:
            previous.cancel()
        task = asyncio.create_task(
            self._claim_in_thread(session, timeout=self._CODEX_SWITCH_WAIT)
        )
        self._codex_switch_tasks[name] = task
        task.add_done_callback(functools.partial(self._codex_switch_finished, name))

    def _watch_pi_new(self, session: Session) -> None:
        """Arm the claim for the session file pi creates for ``/new``.

        pi names that file itself (``<timestamp>_<id>.jsonl``, beside the one
        claunch pinned at launch) and writes it only with the first assistant
        answer, which may be minutes away -- so there is no short wait here at
        all, only the pending claim the listing polls retry. The header pi
        stamps into that file carries the moment of the command, and the
        claim uses it to tell this session's ``/new`` from another session's
        in the same directory (see :mod:`pi_sessions`). The pinned id becomes
        the new file's stem, which is exactly what :func:`harness.pi_session_file`
        turns back into the path a restore reopens.
        """
        name = session.sdef.name
        if not session.sdef.conversation_id:
            return  # nothing pinned to follow from (a pre-pin definition)
        if harness_mod.steers_pi_conversation(session.sdef.args):
            return  # the caller chose the conversation; it is not ours to move
        cwd = os.path.abspath(session.sdef.cwd or os.getcwd())
        try:
            prof = profile_mod.require_selector(session.sdef.profile or "")
            entry = harness_registry.get(harness_mod.PI_HARNESS)
            if entry is None:
                return
            session_dir = Path(harness_mod.pi_session_file(
                str(entry.profile_home(prof.config_dir)),
                cwd,
                session.sdef.conversation_id,
            )).parent
            known = pi_sessions.snapshot(session_dir)
        except Exception:
            log.exception(
                "could not snapshot pi session files before /new in session %r",
                name,
            )
            return
        since = time.time()
        self._arm_claim(
            session,
            what="pi /new",
            cwd=cwd,
            claim=lambda timeout: pi_sessions.claim_new(
                session_dir, cwd, known, since=since, timeout=timeout
            ),
            previous=session.sdef.conversation_id,
            give_up=self._PI_SWITCH_GIVE_UP,
        )

    def _codex_switch_finished(self, name: str, task: asyncio.Task) -> None:
        """Forget a completed watcher without deleting a newer replacement."""
        if self._codex_switch_tasks.get(name) is task:
            self._codex_switch_tasks.pop(name, None)

    def _arm_claim(
        self,
        session: Session,
        *,
        what: str,
        cwd: str,
        claim: Callable[[float], Optional[str]],
        previous: Optional[str],
        give_up: float,
    ) -> None:
        """Register a conversation claim for the listing polls to settle.

        ``claim(timeout)`` scans for the conversation and returns its id or
        ``None``; ``previous`` is the id it replaces (``None`` for a launch
        that pinned nothing yet). A newer claim for the same session replaces
        an older one: the pin it would have set is already superseded.
        """
        self._pending_claims[session.sdef.name] = _PendingClaim(
            session=session,
            claim=claim,
            previous=previous,
            since=time.monotonic(),
            give_up=give_up,
            what=what,
            cwd=cwd,
        )
        self._claim_interval = self._CODEX_CLAIM_RETRY_INTERVAL
        self._next_claim_retry = 0.0

    def _settle_claim(self, name: str, conversation_id: str) -> bool:
        """Apply a found conversation id to its pending claim, if still due."""
        pending = self._pending_claims.get(name)
        if pending is None:
            return False
        session = self._sessions.get(name)
        if session is not pending.session:
            self._drop_claim(name)
            return False
        if session.sdef.conversation_id != pending.previous:
            # Something else moved the pin while this claim waited (a newer
            # /new re-armed it, a hook re-pinned it): this answer is stale.
            self._drop_claim(name)
            return False
        session.sdef = replace(session.sdef, conversation_id=conversation_id)
        self._drop_claim(name)
        self.persist()
        log.info(
            "%s: conversation id for session %r is now %s (was %s)",
            pending.what, name, conversation_id, pending.previous,
        )
        return True

    def repin_conversation(
        self, name: str, conversation_id: str, *, source: str = ""
    ) -> Dict[str, object]:
        """Move a session's pinned conversation to the one the harness reports.

        The claude path: its SessionStart hook (``claunch rebrief``, armed on
        ``compact`` and ``clear``) is handed the session id claude is now on,
        and ``/clear`` mints a new one -- measured on this machine 2026-09-15:
        a session pinned at ``5867d547`` fired the hook with ``source: clear``
        and ``session_id: d545fc0c``, and its transcript moved to
        ``d545fc0c.jsonl``. Until the hook reported it, the definition kept
        the old id, so a restore reopened the conversation from before the
        ``/clear`` and the transcript page read it. ``/compact`` keeps the id
        (1822 records of one compacted transcript carry one ``sessionId``),
        and reporting the same id changes nothing.

        Returns what happened; raises :class:`ManagerError` for an unknown
        session or an empty id.
        """
        session = self.get(name)
        conversation_id = str(conversation_id or "").strip()
        if not conversation_id:
            raise ManagerError("conversation id is empty")
        previous = session.sdef.conversation_id
        if previous == conversation_id:
            return {
                "changed": False,
                "conversation_id": conversation_id,
                "previous": previous,
            }
        session.sdef = replace(session.sdef, conversation_id=conversation_id)
        # A pending claim was about the conversation this session just left.
        self._drop_claim(name)
        self.persist()
        log.info(
            "session %r moved to conversation %s (was %s; reported by %s)",
            name, conversation_id, previous, source or "harness",
        )
        return {
            "changed": True,
            "conversation_id": conversation_id,
            "previous": previous,
        }

    def _session_exited(self, session: Session) -> None:
        """Fan a session's exit out to :attr:`exit_hooks` — unless the daemon
        is going down, in which case nothing has ended.

        The exit reaches the store *here*, and not at whatever the next
        :meth:`persist` for another reason happens to be. ``was_running`` is
        read off the live object, and every ending that goes through a verb
        persists in the same breath as the signal it sends — while the child
        is still on its way out, so what lands on disk is ``True``. A daemon
        that then goes down without a graceful :meth:`shutdown_all` (an
        abrupt exit, a successor that takes the lock while the predecessor is
        still draining) leaves that stale ``True`` behind, and the next boot's
        :meth:`restore_all` relaunches a session whose child is already gone:
        the kill is undone by the restart, and a run the daemon ends comes
        back only to be ended again. Writing it here means the record is right
        from the moment it becomes right, whatever happens to the daemon
        after.

        :attr:`change_hooks` has documented this as the one funnel a session's
        *exit* goes through since it was written; until now it was the one
        registry change that did not.
        """
        if self.shutting_down:
            return
        # A delivery task cancelled before its first step cannot report back,
        # so clear any wake-delivery count here: an ended session is not
        # waking (claunch-dwde7 review). The guard runs first because this
        # funnel is also called on a bare stand-in without manager state
        # (tests/test_basetemp_reaper.py, claunch-rsq1x); keep the lookup
        # tolerant for the same reason.
        waking = getattr(self, "_wake_delivering", None)
        if waking is not None:
            waking.pop(session.sdef.name, None)
        self._attribute_ending(session)
        # The record has left the running partition (it is exited by now);
        # a failure below moves it once more (claunch-tyuio).
        self.note_state(session)
        if ended_by_os(session.exit_code):
            # Windows is logging off or shutting down, and got to the child
            # before it got to the daemon. That is the daemon's shutdown
            # arriving out of order, and it is treated like one: persist()
            # keeps the record running so the next boot restores it, and the
            # exit hooks — the board sweep that would return its issue to
            # open above all — do not run, because nothing has ended.
            log.warning(
                "session %r was ended by Windows (logoff/shutdown, code %#x); "
                "kept for restore at the next boot",
                session.sdef.name, session.exit_code,
            )
            session.ended_by_os = True
            self.events.record(session, "exit", "OS 종료로 세션 프로세스 종료",
                               exit_code=session.exit_code,
                               **_known(ended_by=getattr(session, "ended_by", None)))
            self.persist()
            return
        if self._ended_with_host(session):
            # The PTY host went away under the session (claunch-hor3b.1):
            # the program did not end, its terminal did. Treated as a
            # restart without the host treats it -- the record stays one the
            # next boot restores (persist), the exit hooks do not run (the
            # board keeps its in_progress issue), and the host watch
            # relaunches it as soon as a new host is up
            # (relaunch_host_ended).
            log.warning(
                "session %r ended with the PTY host (code %s); kept to be relaunched",
                session.sdef.name, session.exit_code,
            )
            self.events.record(session, "exit", "PTY host 종료로 세션 프로세스 종료",
                               exit_code=session.exit_code,
                               **_known(ended_by=getattr(session, "ended_by", None)))
            self.persist()
            return
        if getattr(session, "held_at", None):
            # A hold ends the program, not the session (Session.held_at): the
            # board keeps its in_progress issue, side runs keep running, and
            # nobody is told the session is gone. The hooks run if and when
            # the hold is turned into a real ending (unhold).
            self.events.record(session, "hold", "유휴 세션 hold: 프로세스 종료",
                               exit_code=session.exit_code,
                               **_known(ended_by=getattr(session, "ended_by", None)))
            # Coalesced (claunch-4p0st.2): an idle sweep holds sessions in a
            # batch and their exits arrive together, each one a full registry
            # rebuild on the loop when written at once (a 42-session pass
            # stalled the loop 12.9s). What a crash inside the window leaves
            # is a held record read as running, which the next boot
            # relaunches -- an idle session resumable by construction
            # (hold() refuses any other), so nothing is lost.
            self.persist_soon()
            return
        if self._failed_on_its_own(session):
            # Nobody asked for this ending (claunch-0j6gb.1): the program
            # died under the session — a harness that could not start, a
            # crash. Filed apart from a kill. The exit hooks run as for any
            # ending (the parent hears of the crash, the window is given
            # back), except the board sweep: the issue stays in_progress for
            # the respawn that is the usual answer, and is swept when a
            # person settles the record (kill, archive or remove → unhold →
            # settle_hooks).
            session.failed_at = _now_iso()
            self.note_state(session)
            launch_failure = getattr(session, "launch_failure", None)
            if launch_failure:
                self.events.record(session, "fail", "세션 시작 준비 실패",
                                   exit_code=session.exit_code, reason=launch_failure)
            else:
                self.events.record(session, "fail", "요청 없이 비정상 종료",
                                   exit_code=session.exit_code,
                                   **_known(ended_by=getattr(session, "ended_by", None)))
            log.warning(
                "session %r exited on its own with code %s; filed as failed",
                session.sdef.name, session.exit_code,
            )
        else:
            self.events.record(session, "exit",
                               "PTY host 종료로 세션 프로세스 종료 (restore 꺼짐)"
                               if self._host_took(session) else "세션 프로세스 종료",
                               exit_code=session.exit_code,
                               **_known(ended_by=getattr(session, "ended_by", None)))
        self.persist()
        if id(session) in self._restarting:
            self._restarting[id(session)] = True
        else:
            self._run_exit_hooks(session)

    def _asked_to_end(self, session: AnySession) -> None:
        """A verb asked for ``session`` to end: if a shutdown in progress
        counted it among its own endings, that ending is this verb's now, and
        the record reads as it does (see :attr:`_ended_by_shutdown`)."""
        if self._ended_by_shutdown.get(session.sdef.name) is session:
            del self._ended_by_shutdown[session.sdef.name]

    def _attribute_ending(self, session: Session) -> None:
        """Fill in who ended ``session`` when no verb said so (claunch-o6xws).

        A verb that knows its caller writes :attr:`Session.ended_by` before
        it signals; what is left here is what only the exit can tell: the
        machine went down (``os``), or nobody asked at all -- no kill, pause,
        hold or relaunch -- so the session's own program ended (``self``:
        ``/exit``, a crash). An asked-for ending whose asker is not known
        (a path that does not pass one) stays None, which the rail reads as
        "unknown" rather than guessing.
        """
        if getattr(session, "ended_by", None) is not None:
            return
        if ended_by_os(session.exit_code):
            session.ended_by = actors.make(actors.OS)
            return
        if id(session) in self._restarting:
            return
        if self._host_took(session):
            session.ended_by = actors.make(actors.DAEMON, reason="pty-host-ended")
            return
        if getattr(session, "kill_requested", False):
            return
        if getattr(session, "paused_at", None) or getattr(session, "held_at", None):
            return
        session.ended_by = actors.make(actors.SELF)

    def _ended_with_host(self, session: Session) -> bool:
        """Whether an exit is the PTY host's going (:meth:`_host_took`) and
        the record is one a boot would bring back: ``restore`` on, as
        :meth:`_restore_entry` asks. Such a record is kept for
        :meth:`relaunch_host_ended`; one with ``restore`` off ends there,
        as a restart without the host leaves it (claunch-hor3b.1)."""
        return bool(session.sdef.restore) and self._host_took(session)

    def _host_took(self, session: Session) -> bool:
        """Whether an exit is the PTY host's going rather than the
        program's (claunch-hor3b.1): the handle said so, and nothing --
        kill, pause, hold or relaunch -- asked for the ending."""
        if not getattr(session, "ended_by_host", False):
            return False
        if getattr(session, "kill_requested", False):
            return False
        if getattr(session, "paused_at", None) or getattr(session, "held_at", None):
            return False
        return id(session) not in self._restarting

    def _failed_on_its_own(self, session: Session) -> bool:
        """Whether an exit is a failure: a nonzero code, and no kill, pause,
        hold or relaunch asked for it. A clean exit 0 the agent's harness
        made by itself (``/exit``) is an ending somebody chose, and stays
        killed."""
        if getattr(session, "launch_failure", None):
            # Killed by its own create, whose setup failed after the program
            # started (fail_launch): a failure, whoever sent the signal.
            return True
        if getattr(session, "kill_requested", False):
            return False
        if getattr(session, "paused_at", None) or id(session) in self._restarting:
            return False
        if self._host_took(session):
            # Its terminal ended, not its program (claunch-hor3b.1): with
            # restore off it is an ending, as at a restart, not a crash.
            return False
        code = session.exit_code
        return code is not None and code != 0

    def _run_exit_hooks(self, session: AnySession) -> None:
        for hook in list(self.exit_hooks):
            try:
                hook(session)
            except Exception:  # one hook must not silence the next
                log.exception("exit hook %r failed for %r", hook, session.sdef.name)

    def launch(
        self, session: Session, *, restoring: bool = False, opening: str = "",
        memory_override: bool = False,
    ) -> Session:
        """Start a staged session. ``opening`` is a first user message for the
        harnesses that take one on their command line (see
        :func:`harness.takes_opening_argv`).

        ``memory_override`` starts it even while the memory guard refuses new
        sessions: the spawn gate passes it for a create a PERSON approved
        while memory was over :data:`memory_guard.ADMIT_PCT`
        (claunch-gdy6i). Nothing else in the daemon sets it."""
        self._admit_launch(session, restoring, memory_override)
        clock = self._restore_clock if restoring and self._loading else None
        t0 = _perf_counter()
        prepared = self._prepare_launch(session, restoring=restoring, opening=opening)
        try:
            if restoring:
                # Before the spawn: the first bytes of the new program land on
                # a blank grid with the old lines behind it.
                session.seed_screen_from_log()
            t1 = _perf_counter()
            session.start(*prepared[:3])
        except BaseException:
            self._rollback_settings_snapshot(session)
            raise
        session._settings_snapshot_rollback = None
        if clock is not None:
            clock["prepare"] += t1 - t0
            clock["spawn"] += _perf_counter() - t1
        return self._launched(session, restoring, *prepared[2:])

    async def launch_async(
        self, session: Session, *, restoring: bool = False, opening: str = "",
        memory_override: bool = False,
    ) -> Session:
        """:meth:`launch` with the process spawn off the event loop (see
        :meth:`Session.start_async`); what the HTTP handlers call."""
        self._admit_launch(session, restoring, memory_override)
        # On a worker: the preparation writes the MCP entry and the VM-only
        # hook mark, and a routed session's shim start probes and binds its
        # loopback ports (routing.ensure_shim, _port_free) -- 4 of the samples
        # in 28 loop stalls of 5 s or more on a saturated disk
        # (claunch-lrt95.6). Still before the spawn, as on the loop.
        prepared = await asyncio.to_thread(
            self._prepare_launch, session, restoring=restoring, opening=opening)
        try:
            if restoring:
                # The replay off the loop (claunch-7l7b7), still before the spawn.
                await session.seed_screen_from_log_async()
            await session.start_async(*prepared[:3])
        except BaseException:
            self._rollback_settings_snapshot(session)
            raise
        session._settings_snapshot_rollback = None
        launched = self._launched(session, restoring, *prepared[2:],
                                  durable_done=not restoring)
        if not restoring:
            # The opening-task archive and the registry snapshot are both
            # sqlite writes, and on the loop they stopped every socket and
            # keystroke: 2 of the 7 samples in a 3.783 s stall ran
            # ``_registry_fields`` and ``remember_many`` on the loop through
            # ``_launched`` (claunch-0ephi.21). One worker call runs both,
            # and this still returns only after they are on disk -- the
            # durability contract the loop-side write had. The change hooks
            # fire on the loop afterwards, where a RAG enqueue can see one
            # (claunch-0ephi.16).
            await asyncio.to_thread(self._launch_disk_writes, session)
            self._run_change_hooks()
        return launched

    def _admit_launch(self, session: Session, restoring: bool,
                      memory_override: bool = False) -> None:
        """Refuse to start a program under memory pressure (claunch-eqhdk).

        Every new session and every restore -- a resume of a paused record,
        a wake of a held one, a respawn of a killed one, the boot's restore
        and the PTY host relaunch -- reaches the spawn through :meth:`launch`
        or :meth:`launch_async`, so this one check covers them all. Each
        caller already handles a launch that raises: a create discards the
        staged record, a respawn keeps the exited one, a restore files it as
        failed to relaunch.

        ``memory_override`` is the spawn gate's: a person answered the
        request the refusal filed, so the create goes ahead and is logged
        rather than measured again (claunch-gdy6i).

        The reading is taken fresh rather than reused from the guard's short
        cache. The spawn gate's release decides on one reading and creates on
        the next call; a pressure that returns between them must refuse this
        launch and put the request back to waiting instead of starting a
        session on evidence that has already been overtaken (claunch-gdy6i.1)."""
        from . import memory_guard

        name = session.sdef.name
        refusal = None
        if not memory_override:
            refusal = memory_guard.admission_refusal(
                f"a restore of session {name!r}" if restoring
                else f"a new session {name!r}",
                fresh=True,
            )
        if refusal:
            self._note_memory_refusal(name, refusal)
            raise MemoryRefused(refusal)
        if memory_override and memory_guard.admission_refusal("a new session"):
            log.warning("launch of %r admitted past memory pressure: the person "
                        "answered the spawn request it filed", name)
        if self._memory_backoff.pop(name, None) is not None:
            log.info("launch of %r admitted after memory backoff", name)

    def _note_memory_refusal(self, name: str, refusal: str) -> None:
        """Count a refusal and set when an automatic wake may try again.
        One log line per refusal; the automatic callers do not retry inside
        the wait, so this is one line per backoff step, not per pass."""
        from . import memory_guard

        attempts = self._memory_backoff.get(name, (0, 0.0))[0] + 1
        delay = memory_guard.backoff_delay(attempts)
        self._memory_backoff[name] = (attempts, time.monotonic() + delay)
        log.warning("launch refused (attempt %d; automatic retry in %.0fs): %s",
                    attempts, delay, refusal)

    def memory_backoff_wait(self, name: str) -> float:
        """Seconds until an automatic wake of ``name`` may try again after a
        memory refusal; 0 when it may try now (or was never refused)."""
        state = self._memory_backoff.get(name)
        if state is None:
            return 0.0
        return max(0.0, state[1] - time.monotonic())

    def _memory_backing_off(self, name: str, by: str) -> bool:
        """Whether an automatic wake ``by`` must skip ``name`` for now. A
        person's wake (attach, typing, the wake route) always tries."""
        return by in AUTOMATIC_WAKES and self.memory_backoff_wait(name) > 0

    def _prepare_launch(self, session: Session, *, restoring: bool, opening: str):
        """Everything :meth:`launch` does before the spawn: returns
        ``(argv, env, cwd, codex_home, known_codex_sessions)``."""
        codex_home = None
        known_codex_sessions = None
        if session.sdef.harness == "codex":
            prof = profile_mod.require_selector(session.sdef.profile or "")
            entry = harness_registry.get("codex")
            if entry is not None:
                codex_home = entry.profile_home(prof.config_dir)
                # Three answers to "which conversation is this session's",
                # strongest first: the args say so outright, a pre-pin
                # definition is matched by cwd, or the rollout codex is about
                # to write is claimed after the spawn.
                if not session.sdef.conversation_id:
                    named = codex_sessions.names_conversation(session.sdef.args)
                    if named:
                        session.sdef = replace(
                            session.sdef, conversation_id=named
                        )
                if restoring and not session.sdef.conversation_id:
                    conversation_id = codex_sessions.latest(
                        codex_home,
                        session.sdef.cwd,
                        taken=self._pinned_conversations(
                            except_for=session.sdef.name
                        ),
                    )
                    if conversation_id:
                        session.sdef = replace(
                            session.sdef, conversation_id=conversation_id
                        )
                if not session.sdef.conversation_id:
                    if codex_sessions.resumes_existing(session.sdef.args):
                        # A resumed conversation writes no new session_meta
                        # record, so a claim could only time out and then retry
                        # forever (see codex_sessions.resumes_existing).
                        log.info(
                            "session %r resumes a codex conversation it does not "
                            "name; leaving its id unpinned rather than waiting "
                            "for a rollout codex will not write",
                            session.sdef.name,
                        )
                    else:
                        known_codex_sessions = codex_sessions.snapshot(codex_home)
        if (
            session.sdef.harness == dsh_provider.TUI_HARNESS
            and not session.sdef.conversation_id
            and not harness_mod.steers_conversation(session.sdef.args)
        ):
            # dsh-tui records its active session in the isolated home; take
            # the pre-launch snapshot before the process can replace it, so
            # the manager can claim only the session this launch creates.
            tui_home = dsh_tui_session.home_for(session.sdef)
            if tui_home is not None:
                session._dsh_tui_claim = (
                    tui_home,
                    dsh_tui_session.snapshot(tui_home),
                )
        if session.sdef.harness == harness_mod.CLAUDE_HARNESS:
            # Claude Code reads its MCP entries when it starts: set the
            # claunch entry to daemon.mcp_transport first (claunch-2tt2r.2).
            from . import mcp_transport

            try:
                mcp_transport.align(session.sdef)
            except Exception:  # noqa: BLE001 -- a session must not fail to start over it
                log.warning("could not align the MCP transport of %r", session.sdef.name,
                            exc_info=True)
            # Claude Code's workspace trust dialog cannot be answered from a
            # session's PTY and exits the program before it starts. Check the
            # profile's answer for this directory before the spawn and inject
            # it when missing, so a fresh worktree needs no manual trust step.
            try:
                from .. import workspace_trust

                trust_prof = (
                    profile_mod.require_selector(session.sdef.profile)
                    if session.sdef.profile
                    else None
                )
                if (trust_prof is not None and session.sdef.cwd
                        and workspace_trust.ensure(trust_prof, session.sdef.cwd)):
                    log.info(
                        "session %r: injected workspace trust for %s into %s",
                        session.sdef.name, session.sdef.cwd,
                        workspace_trust.config_path(trust_prof),
                    )
            except Exception:  # noqa: BLE001 -- a session must not fail to start over it
                log.warning("could not inject workspace trust for %r",
                            session.sdef.name, exc_info=True)
        capture_snapshot = getattr(self, "_capture_settings_snapshot", None)
        persist_snapshot = getattr(self, "_persist_settings_snapshot", None)
        previous_sdef = (
            capture_snapshot(session)
            if callable(capture_snapshot) and callable(persist_snapshot)
            else None
        )
        try:
            argv, env, cwd = harness_mod.build_command(
                session.sdef, restoring=restoring, opening=opening
            )
        except BaseException:
            if previous_sdef is not None:
                session.sdef = previous_sdef
            raise
        if previous_sdef is not None:
            persist_snapshot(session, previous_sdef, restoring=restoring)
        # The env and cwd the HTTP MCP transport runs this session's tool
        # calls with (daemon/mcp_endpoint.py, claunch-2tt2r.2): with no
        # ``claunch mcp`` process in between, the spawn's own values are the
        # session's identity.
        session.launch_env = dict(env)
        session.launch_cwd = cwd
        # VM-only mode can be switched on only for a process that carries the hook.
        try:
            vm_guard.mark_hooked(
                session.sdef.name,
                session.sdef.harness == harness_mod.CLAUDE_HARNESS and harness_mod.REBRIEF_HOOK_SETTINGS_JSON in argv,
            )
        except OSError:
            log.warning("could not record the VM-only hook for %r", session.sdef.name, exc_info=True)
        # Which key the child is about to run on, from the token it was given
        # (claunch-i985h). Recorded here, where the answer exists, because the
        # profile's token file stops being able to answer it the moment another
        # session of the pool launches: the rail's key modal shows this id as
        # *this session's* key, and "whatever the token file held" was a guess
        # dressed as a fact.
        session.launched_key = harness_mod.launch_key(session.sdef, env)
        # A restoring launch replays the previous run's log next (launch,
        # launch_async): the relaunched program gets a brand-new screen, and
        # the daemon's pyte history is the only scrollback the web terminal
        # has, so without it the restart silently costs every viewer their
        # wheel.
        return argv, env, cwd, codex_home, known_codex_sessions

    def _capture_settings_snapshot(self, session: Session) -> Optional[SessionDef]:
        """Resolve the settings snapshot and attach it before the first spawn.

        A session with no snapshot (new, or a pre-upgrade record) resolves the
        current template/profile/provider settings now. Returns the previous
        definition when a snapshot was captured so a failed build can restore
        it, or None when the session already has one. Nothing is persisted
        here: the record is written after ``build_command`` succeeds and before
        the process starts.
        """
        if session.sdef.settings_snapshot is not None:
            return None
        snapshot = harness_mod.settings_snapshot_for(session.sdef)
        old = session.sdef
        session.sdef = replace(old, settings_snapshot=snapshot)
        return old

    def _persist_settings_snapshot(
        self, session: Session, previous: SessionDef, *, restoring: bool
    ) -> None:
        """Write the newly captured snapshot before the process starts.

        A save failure restores the definition and fails the launch before a
        process exists. A successful write leaves a rollback token so
        ``launch()``/``launch_async()`` can undo the row if the spawn itself
        then fails.
        """
        try:
            _stamp, record = self._registry_record(session)
            with self._persist_lock:
                self._store.save([record], prune=False)
        except Exception as exc:  # noqa: BLE001 -- launch must fail, not half-write
            session.sdef = previous
            raise harness_mod.HarnessError(
                f"could not save the settings snapshot of session "
                f"{session.sdef.name!r}: {exc}"
            ) from exc
        session._settings_snapshot_rollback = (previous, restoring)

    def _rollback_settings_snapshot(self, session: Session) -> None:
        """Undo the snapshot row when the process never started."""
        pending = getattr(session, "_settings_snapshot_rollback", None)
        if pending is None:
            return
        session._settings_snapshot_rollback = None
        previous, restoring = pending
        name = session.sdef.name
        session.sdef = previous
        try:
            with self._persist_lock:
                if restoring:
                    _stamp, record = self._registry_record(session)
                    self._store.save([record], prune=False)
                else:
                    self._store.delete([name])
        except Exception:  # noqa: BLE001 -- best effort after a failed launch
            log.exception(
                "could not roll back the settings snapshot row of %r", name
            )

    def _launched(
        self, session: Session, restoring: bool, cwd: str, codex_home, known_codex_sessions,
        *, durable_done: bool = False,
    ) -> Session:
        """Everything :meth:`launch` does after the spawn.

        ``durable_done`` says the caller has already run the launch's two disk
        writes (:meth:`_launch_disk_writes`) or will, as ``launch_async`` does
        on a worker thread after this returns (claunch-0ephi.21). The default
        keeps the synchronous path exactly as it was: archive here, persist at
        the end.
        """
        if not restoring:
            self.events.record(session, "create", "세션 생성", cwd=cwd,
                               borrow=session.sdef.borrow)
            # The opening task is archived here rather than left to the
            # search corpus to pick up, because that corpus only runs once
            # semantic search is configured: on a daemon without it, a
            # session created and later cleared would take its task with
            # it. Best effort for the same reason the event above is --
            # a session must not fail to start because an archive write
            # did.
            if not durable_done:
                self._archive_opening_task(session)
        if codex_home is not None and known_codex_sessions is not None:
            # The rollout appears a moment after the child starts, and the
            # scan that waits for it (``claim_new``) polls the whole rollout
            # directory. Waited for here, on the loop, that is the daemon —
            # every socket, every keystroke — stopped for the wait: 2.03 s
            # measured with 162 rollouts (claunch-wpd0). So the wait goes
            # to a thread, and the pending entry is registered first so the
            # listing-poll retry (:meth:`_recover_claims`) covers a
            # rollout that outlasts it.
            known = known_codex_sessions
            self._arm_claim(
                session,
                what="codex launch",
                cwd=cwd,
                claim=lambda timeout: codex_sessions.claim_new(
                    codex_home, cwd, known, timeout=timeout
                ),
                previous=None,
                give_up=self._CODEX_CLAIM_GIVE_UP,
            )
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                task = loop.create_task(
                    self._claim_in_thread(
                        session, timeout=self._CODEX_CLAIM_LAUNCH_TIMEOUT
                    )
                )
                self._codex_launch_tasks[session.sdef.name] = task
                task.add_done_callback(
                    functools.partial(self._codex_launch_finished, session.sdef.name)
                )
        tui_claim = getattr(session, "_dsh_tui_claim", None)
        if tui_claim is not None:
            session._dsh_tui_claim = None
            tui_home, known_tui = tui_claim
            self._arm_claim(
                session,
                what="dsh-tui launch",
                cwd=cwd,
                claim=lambda timeout: dsh_tui_session.claim_new(
                    tui_home, known_tui, timeout=timeout
                ),
                previous=None,
                give_up=self._CODEX_CLAIM_GIVE_UP,
            )
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                task = loop.create_task(
                    self._claim_in_thread(session, timeout=5.0)
                )
                self._dsh_tui_launch_tasks[session.sdef.name] = task
                task.add_done_callback(
                    functools.partial(
                        self._dsh_tui_launch_finished, session.sdef.name
                    )
                )
        self.flush_queued_input(session)
        self._run_launch_hooks(session)
        if restoring and not self._loading:
            # A respawn or a wake: after a restart the restore queue and
            # every use-wake (a mesh message, a viewer) land here in bursts,
            # each of which used to write the whole registry on the loop
            # (claunch-7l7b7). They share one write instead.
            self.persist_soon()
        elif not restoring and not durable_done:
            # A restore persists once, after the last relaunch (restore_all).
            # Persisting here as well rewrote the whole registry -- every
            # record, exited ones included -- and re-read every live session's
            # transcript for the model once per relaunched session: work that
            # grew with the square of the fleet, on the path that runs before
            # the port is bound (claunch-t8bgj).
            self.persist()
        return session

    def _archive_opening_task(self, session: Session, *, notify: bool = True) -> None:
        """Archive the opening task; a failed write must not fail a launch."""
        try:
            search_records.capture_task(session.sdef.name, session.sdef.task,
                                        session.created_at or "", notify=notify)
        except (OSError, sqlite3.Error):
            log.exception("could not archive the opening task for %s", session.sdef.name)

    def _launch_disk_writes(self, session: Session) -> None:
        """The two sqlite writes a create used to make on the loop.

        ``launch_async`` hands this to ``asyncio.to_thread`` and awaits it, so
        the caller still returns only after the records are on disk; what
        leaves the loop is the wait itself (claunch-0ephi.21, whose stall
        samples reached ``_registry_fields`` and ``remember_many`` through
        ``_launched``). Both failures are logged and neither reaches the
        launch: a session must start even when an archive or registry write
        cannot land.
        """
        self._archive_opening_task(session, notify=False)
        try:
            self.persist()
        except Exception:  # noqa: BLE001 -- an unbuildable record must not fail a launch
            log.exception("failed to persist the session registry after launch")

    def flush_queued_input(self, session: Session) -> bool:
        """Type the operator lines queued while ``session`` was exited.

        Scheduled, not awaited: the flush waits for the program to take
        input, which is seconds after launch. Returns whether a flush was
        scheduled (there was something queued and a loop to run it on).
        """
        if not session_input.pending(session.sdef.name):
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        task = loop.create_task(session_input.flush(session))
        self._input_flush_tasks.add(task)
        task.add_done_callback(self._input_flush_tasks.discard)
        return True

    def _flush_wake_messages(self, session: Session) -> None:
        """Launch hook: type the blocks a pinned hold kept queued.

        :meth:`queue_message` keeps a block addressed to a pinned hold in
        the session's thread-notice journal and schedules no wake
        (claunch-aojyf.1). Nothing takes it off again: the drain lives
        inside the wake task, and a pinned hold never starts one. A
        person's wake or respawn launches the session through here, so this
        is where the queue reaches the terminal -- once, in arrival order,
        and never before the session is awake.

        The journal is a file, which is the whole reason it is used: a
        daemon restart erased the in-memory FIFO this used to drain, and the
        boot does not bring a pinned hold back (``_brings_back``), so the
        block was gone by the time the person woke the session
        (claunch-aojyf.1.1). The record and its journal survive; the launch
        the wake performs is this same hook.

        Scheduled, not awaited: the flush waits for the program to take
        input, which is seconds after launch.
        """
        if session.exited or not thread_notices.pending(session.sdef.name):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(thread_notices.flush(session))
        self._input_flush_tasks.add(task)
        task.add_done_callback(self._input_flush_tasks.discard)

    def _run_launch_hooks(self, session: Session) -> None:
        """Tell :attr:`launch_hooks` a session is up: whatever was queued
        while it had no terminal is delivered from here."""
        for hook in list(self.launch_hooks):
            try:
                hook(session)
            except Exception:  # noqa: BLE001 -- one hook must not silence the next
                log.exception("launch hook %r failed for %r", hook, session.sdef.name)

    async def _claim_in_thread(self, session: Session, *, timeout: float) -> None:
        """Wait off-loop, up to ``timeout``, for a pending claim to settle.

        The scan polls a whole rollout directory; waited for on the loop,
        that is the daemon -- every socket, every keystroke -- stopped for
        the wait (2.03 s measured with 162 rollouts, claunch-wpd0). A miss
        here is not a failure: the claim stays pending and the listing polls
        keep looking (:meth:`_recover_claims`).
        """
        name = session.sdef.name
        pending = self._pending_claims.get(name)
        if pending is None or pending.session is not session:
            return
        claim = functools.partial(pending.claim, timeout)
        try:
            conversation_id = await asyncio.get_running_loop().run_in_executor(
                None, claim
            )
        except asyncio.CancelledError:
            return
        except Exception:
            log.exception(
                "could not discover the %s conversation id for session %r",
                pending.what, name,
            )
            return
        if self._sessions.get(name) is not session:
            return
        if not conversation_id:
            if self._pending_claims.get(name) is pending:
                log.info(
                    "%s conversation id for session %r not written within "
                    "%.0fs; listing polls keep looking",
                    pending.what, name, timeout,
                )
            return
        self._settle_claim(name, conversation_id)

    def _codex_launch_finished(self, name: str, task: asyncio.Task) -> None:
        if self._codex_launch_tasks.get(name) is task:
            self._codex_launch_tasks.pop(name, None)

    def _dsh_tui_launch_finished(self, name: str, task: asyncio.Task) -> None:
        if self._dsh_tui_launch_tasks.get(name) is task:
            self._dsh_tui_launch_tasks.pop(name, None)

    def _pinned_conversations(self, *, except_for: str = "") -> Set[str]:
        """Every conversation id another session definition already holds.

        What :func:`codex_sessions.latest` must not hand out a second time. A
        cwd is shared by as many sessions as the user puts in one checkout, so
        the unpinned restore's "most recent rollout in this cwd" is only this
        session's conversation when it is the only session there; otherwise it
        is somebody else's, and two sessions appending to one transcript is the
        failure this excludes. Exited records count: their conversation is
        still the one a respawn reopens.
        """
        # A snapshot: ``launch_async`` prepares on a worker thread while the
        # loop may add or drop a session (claunch-lrt95.6).
        return {
            other.sdef.conversation_id
            for name, other in list(self._sessions.items())
            if name != except_for and other.sdef.conversation_id
        }

    def _recover_claims(self) -> None:
        """Settle claims whose file appeared after their launch-time wait.

        Session-list and metadata requests already poll the manager, so they
        are a reliable retry point.  Every retry is a single filesystem scan
        (``timeout=0``); a slow harness therefore does not delay the API.
        The pre-command snapshot remains the ownership boundary, and the
        session object identity prevents a stale claim from attaching to a
        later process that reused the same name.
        """
        if not self._pending_claims:
            return
        now = time.monotonic()
        if now < self._next_claim_retry:
            return
        self._next_claim_retry = now + self._claim_interval

        changed = False
        found_any = False
        for name, pending in list(self._pending_claims.items()):
            session = self._sessions.get(name)
            if (
                session is not pending.session
                or session.sdef.conversation_id != pending.previous
            ):
                self._drop_claim(name)
                continue
            try:
                conversation_id = pending.claim(0)
            except Exception:
                log.exception(
                    "%s conversation scan failed for session %r", pending.what, name
                )
                conversation_id = None
            if not conversation_id:
                if now - pending.since >= pending.give_up:
                    self._abandon_claim(pending, now - pending.since)
                continue
            session.sdef = replace(
                session.sdef, conversation_id=conversation_id
            )
            self._drop_claim(name)
            changed = found_any = True
            log.info(
                "discovered delayed %s conversation id for session %r: %s",
                pending.what, name, conversation_id,
            )
        if changed:
            self.persist()
        if not self._pending_claims:
            self._next_claim_retry = 0.0
            self._claim_interval = self._CODEX_CLAIM_RETRY_INTERVAL
        elif not found_any:
            self._claim_interval = min(
                self._claim_interval * 2, self._CODEX_CLAIM_RETRY_MAX
            )

    def _drop_claim(self, name: str) -> None:
        self._pending_claims.pop(name, None)

    def _abandon_claim(self, pending: "_PendingClaim", waited: float) -> None:
        """Stop looking for a conversation file that has not appeared in the
        grace window.

        The session keeps running; only the pin is wrong or missing. For a
        launch claim (nothing pinned yet) a restore falls back to ``--last``
        for its cwd; for a ``/new`` claim the pin stays on the conversation
        the session left, and a restore reopens that one. Said where it will
        be seen: the daemon log names the session and cwd, and the person
        watching the session is told on screen.
        """
        session = pending.session
        name = session.sdef.name
        self._drop_claim(name)
        if pending.previous is None:
            log.warning(
                "gave up discovering the Codex conversation id for session %r "
                "after %.0fs: no rollout records cwd %r (a workspace/cwd "
                "mismatch?); the session keeps running unpinned and a restore "
                "will resume the newest conversation for that cwd",
                name, waited, pending.cwd,
            )
            text = (
                "Codex conversation id not found after "
                f"{int(waited // 60)} min (no rollout for {pending.cwd}); this "
                "session is unpinned — a restore resumes the cwd's newest "
                "conversation"
            )
        else:
            log.warning(
                "gave up discovering the %s conversation for session %r after "
                "%.0fs; the pin stays on %s, the conversation it left, and a "
                "restore reopens that one",
                pending.what, name, waited, pending.previous,
            )
            text = (
                f"the conversation {pending.what} created was not found after "
                f"{int(waited // 60)} min; a restore reopens the previous one"
            )
        try:
            session.notify(text, ttl=60, level="warn")
        except Exception:  # a notice must never break the manager
            log.debug("claim give-up notice for %r failed", name, exc_info=True)

    def discard(self, name: str, *, keep_state: bool = False) -> None:
        """Drop a staged session that will never start.

        ``keep_state`` is for a relaunch of an existing session (a respawn,
        a wake, a restore: ``restoring``) whose launch raised. The record it
        replaces comes back, and so must what belongs to that name -- its
        briefing and its shared session line. Forgetting them is right only
        for a brand-new name (claunch-lluxq); on 2026-11-20 every memory
        refusal of a wake went through here and erased the briefing of each
        refused session.

        The number it took is *not* handed back: the counter never rewinds (see
        :mod:`session_seq`), so an attempt that failed mid-way costs one number
        and nothing else. That is deliberate — the alternative, trying to work
        out whether a failed attempt may safely give its number back, is where a
        double allocation would come from.
        """
        session = self._sessions.get(name)
        if session is not None and getattr(session, "pty", None) is None:
            self._sessions.pop(name, None)
            if not keep_state:
                line_sync.forget(name)
                briefing.forget([name])
                # Only a session that never started gives its tree back: it
                # could not have written anything. An owner that ran and then
                # exited keeps its record (claunch-fnu6g E, D3) -- the tree is
                # recovered by a person's ``take over`` (the workspace gate's
                # ``by: user`` option) or an explicit release, never by the
                # exit deciding for them.
                if getattr(session, "exit_code", None) is None:
                    tree_access.release_owner(name)

    def fail_launch(self, name: str, reason: str) -> bool:
        """File a session whose create failed after the caller was answered
        as *failed*, with ``reason`` (claunch-6qhv4).

        A create answers once the session is staged and its request checked;
        the issue link, the mesh join, the run and the program's start come
        after. When one of those fails the record stays, filed as failed like
        a program that died on its own, so the person and the parent read why
        instead of finding the session gone. A session that never started is
        retired into an exited record here and its exit hooks run; one whose
        program is running is killed, and its exit files it
        (:meth:`_failed_on_its_own`). Returns whether a record was filed."""
        session = self._sessions.get(name)
        if session is None or getattr(session, "failed_at", None):
            return False
        if getattr(session, "pty", None) is not None:
            if session.exited:
                return False
            session.launch_failure = reason
            session.kill(force=True)
            return True
        if session.exited:
            return False
        now = _now_iso()
        dead = self._retire(session.sdef, {
            "created_at": getattr(session, "created_at", None) or now,
            "exited_at": now,
            "failed_at": now,
        })
        self.note_state(dead)
        self.events.record(dead, "fail", "세션 시작 실패", reason=reason)
        log.warning("session %r failed to start; filed as failed: %s", name, reason)
        self.persist()
        self._run_exit_hooks(dead)
        self._run_change_hooks()
        return True

    def _check_name(self, name: str) -> None:
        if not _NAME_RE.match(name):
            raise ManagerError(
                f"invalid session name {name!r}: use letters, digits, '.', '_' or '-'"
            )
        if name in self._sessions:
            if self._sessions[name].exited:
                raise ManagerError(
                    f"session {name!r} already exists as an exited record — "
                    f"respawn it to reuse its conversation, or drop it first "
                    f"with 'claunch kill-session {name}'"
                )
            raise ManagerError(f"session {name!r} already exists")

    def create(
        self,
        sdef: SessionDef,
        *,
        restoring: bool = False,
        opening: str = "",
        created_at: Optional[str] = None,
        last_visited_at: Optional[str] = None,
        last_input_at: Optional[str] = None,
        delivery_hold: bool = False,
    ) -> Session:
        """Build and start a session.

        ``opening`` is a first user message for harnesses that take one on
        their command line; see :func:`harness.takes_opening_argv`.
        ``created_at`` is :meth:`stage`'s: the creation time of the session
        this one is continuing, on the relaunch paths — as are the two
        attention stamps beside it.
        """
        session = self.stage(
            sdef,
            restoring=restoring,
            created_at=created_at,
            last_visited_at=last_visited_at,
            last_input_at=last_input_at,
            delivery_hold=delivery_hold,
        )
        try:
            return self.launch(session, restoring=restoring, opening=opening)
        except Exception:
            self.discard(session.sdef.name, keep_state=restoring)
            raise

    async def create_async(
        self, sdef: SessionDef, *, restoring: bool = False, opening: str = "", **stamps
    ) -> Session:
        """:meth:`create` with the process spawn off the event loop;
        ``stamps`` are :meth:`stage`'s keywords. A new session's name
        reservation and location record run in a worker thread under
        :attr:`stage_lock` (claunch-lrt95.16.1.3); the process spawn runs
        after the lock.

        A restore stages on the loop, without the lock: its preparation
        writes nothing (the name is its own, no number is reserved and no
        location is recorded), and :meth:`respawn_async` has taken the old
        record off the list before calling here, so any await before
        :meth:`stage` would leave the name missing to every reader
        meanwhile."""
        if restoring:
            session = self.stage(sdef, restoring=True, **stamps)
        else:
            async with self.stage_lock:
                sdef = await asyncio.to_thread(
                    self.prepare_stage, sdef,
                    auto=stamps.pop("auto", None), parent=stamps.pop("parent", None))
                session = self.stage(sdef, prepared=True, **stamps)
        try:
            return await self.launch_async(session, restoring=restoring, opening=opening)
        except Exception:
            self.discard(session.sdef.name, keep_state=restoring)
            raise

    def _resolve_resume(self, sdef: SessionDef) -> SessionDef:
        """Turn a ``resume`` that names a session into that session's
        conversation id.

        The registry is the only place that mapping exists, which is why it
        happens here rather than in :mod:`harness`. Callers name a *session*
        because that is what they can see (in the web UI's picker, in
        ``claunch sessions``); a raw conversation uuid passes straight
        through, so the stored definition — and every later restore of it —
        only ever deals in ids.
        """
        if not sdef.resume:
            return sdef
        source = self._sessions.get(sdef.resume)
        if source is None:
            return sdef  # a conversation uuid (or claude's own history)
        cid = source.sdef.conversation_id
        if not cid:
            raise ManagerError(
                f"session {sdef.resume!r} has no pinned conversation to resume "
                f"(it was started with its own --resume/--continue args)"
            )
        return replace(sdef, resume=cid)

    def assign_identity(self, session: Session, identity: str) -> None:
        """Fix who a staged session is, before its command line is built.

        Identity goes into the system prompt, which is settled when the harness
        is spawned — so it can be decided any time before :meth:`launch`, and
        not one moment after.
        """
        if identity:
            session.sdef = replace(session.sdef, identity=identity)

    def spawn(
        self, parent: str, request: dict, *, identity: str = "", opening: str = ""
    ) -> Session:
        """Create and start a child of ``parent`` under the spawn policy.

        :meth:`stage_child` plus :meth:`launch`, for callers with nothing to
        arrange in between.
        """
        session = self.stage_child(parent, request, identity=identity)
        try:
            return self.launch(session, opening=opening)
        except Exception:
            self.discard(session.sdef.name)
            raise

    def stage_child(
        self,
        parent: str,
        request: dict,
        *,
        identity: str = "",
        warnings: Optional[List[str]] = None,
        exempt_depth: bool = False,
        person_fields: bool = False,
        place_under: Optional[str] = None,
        created_by: Optional[dict] = None,
    ) -> Session:
        """See :meth:`_plan_child` (the policy half, whose docstring this
        was). Blocking: the checkout is cut on the calling thread."""
        plan = self._plan_child(
            parent, request, identity=identity, warnings=warnings,
            exempt_depth=exempt_depth, person_fields=person_fields,
            place_under=place_under, created_by=created_by)
        self._cut_child(plan)
        return self._stage_planned_child(plan)

    async def stage_child_async(
        self,
        parent: str,
        request: dict,
        *,
        identity: str = "",
        warnings: Optional[List[str]] = None,
        exempt_depth: bool = False,
        person_fields: bool = False,
        place_under: Optional[str] = None,
        created_by: Optional[dict] = None,
        parent_asleep: bool = False,
    ) -> Session:
        """:meth:`stage_child` with the checkout cut in a worker thread. On
        2026-11-20 ``git worktree add`` run by a spawn on the loop was about
        8% of the event loop's stall samples. Async stagings run one at a
        time: a name settled for one child must not be settled again for
        another while the first checkout is being cut."""
        async with self.stage_lock:
            plan = self._plan_child(
                parent, request, identity=identity, warnings=warnings,
                exempt_depth=exempt_depth, person_fields=person_fields,
                place_under=place_under, created_by=created_by,
                parent_asleep=parent_asleep)
            await asyncio.to_thread(self._cut_child, plan)
            sdef, auto, holder = self._planned_child_def(plan)
            # The name's reservation and the location record are disk writes
            # and git runs; they go to a worker thread too (claunch-lrt95.16.1.3).
            sdef = await asyncio.to_thread(
                self.prepare_stage, sdef, auto=auto, parent=holder)
            return self.stage(sdef, prepared=True)

    def _plan_child(
        self,
        parent: str,
        request: dict,
        *,
        identity: str = "",
        warnings: Optional[List[str]] = None,
        exempt_depth: bool = False,
        person_fields: bool = False,
        place_under: Optional[str] = None,
        created_by: Optional[dict] = None,
        parent_asleep: bool = False,
    ) -> "_ChildPlan":
        """Register a child of ``parent`` under the spawn policy, unstarted.

        ``place_under`` separates the session the child is BUILT from (always
        ``parent``: its definition, directory and -- for ``fork`` -- its
        conversation) from the one it is RECORDED under. ``None`` keeps them
        the same; a session name hangs the child there instead, and ``""``
        makes it a root. The quick-fork's sibling placement is the one user:
        a copy of ``parent``'s conversation that answers to ``parent``'s own
        parent. The spawn counts (depth, children) are read where the child
        lands, because that is the subtree it grows.

        ``exempt_depth`` is handed to :func:`claude_launcher.spawn.check` as
        the keyword of the same name -- the daemon's own say-so that this one
        child is not counted against ``max_depth``. Never
        read from ``request``; see the policy function for why.

        ``warnings`` is passed straight down to
        :func:`claude_launcher.spawn.check`, which appends to it what the
        policy *allowed but wants said* — a project default workspace the
        policy keeps the child out of, today. The
        caller owns the list because it is the caller that has somewhere to
        put it: the API turns it into a field of the 201 body.

        The agent-facing counterpart of :meth:`create`: the child is built
        from the parent's own definition, with only the fields
        :mod:`claude_launcher.spawn` permits taken from ``request``. Raises
        :class:`~claude_launcher.spawn.SpawnDenied` when the policy refuses,
        which callers map to 403 rather than 400 — the request was well
        formed, it was simply not allowed.

        A child inherits its parent's ``restore``, because its lifetime is
        bound to the work it was spawned for and not to the daemon process.
        The state a child accumulates outlives the process holding it — its
        pinned conversation, its mesh membership, the cflow run keyed by its
        session name — and only a session of that same name can ever pick
        that up again. A child that stayed dead across a restart therefore
        strands every one of them, silently and for as long as nobody looks.
        ``--no-restore`` on a root still marks the whole subtree ephemeral,
        which is how a throwaway worker says so.
        """
        session = self.get(parent)
        # A held or paused parent is asleep with its transcript and record
        # kept. An ordinary spawn still refuses it (the child would report
        # into a session nobody is reading), but a quick-fork only reads the
        # transcript on disk, so it passes ``parent_asleep`` and the copy is
        # staged under the sleeping record (s7466).
        asleep = bool(getattr(session, "held_at", None) or getattr(session, "paused_at", None))
        if session.exited and not (parent_asleep and asleep):
            raise ManagerError(
                f"session {parent!r} has exited — an exited session cannot "
                "spawn children"
            )
        placed = parent if place_under is None else place_under
        if placed and placed != parent and self.get(placed).exited:
            raise ManagerError(
                f"session {placed!r} has exited — an exited session cannot "
                "take children"
            )
        policy = spawn_mod.SpawnPolicy.load()
        child = spawn_mod.check(
            policy,
            request,
            parent=session.sdef.to_dict(),
            # A root has no parent whose depth or brood it adds to.
            depth=self.depth(placed) if placed else 0,
            warnings=warnings,
            exempt_depth=exempt_depth,
            person_fields=person_fields,
        )
        # Settled here rather than left to :meth:`stage`, because the child's
        # worktree is named after the child (``<parent>-<child>``) and the
        # checkout is cut before the record exists. Checked here too: a name
        # already taken refuses before the CHECKOUT is made, which is the
        # expensive half. Settling writes nothing (see
        # :meth:`settle_name`), so a request refused below this line costs no
        # number. An auto-assigned name is only a candidate here: ``stage``
        # reserves it, which is what moves the counter -- and ``auto`` tells it
        # whether this candidate came from the counter, because a definition
        # with the name already filled in cannot say so on its own.
        requested = str(request.get("name") or "")
        name = self.settle_name(requested, parent=parent)
        return _ChildPlan(session=session, child=child, request=request, parent=parent,
                          placed=placed, name=name, requested=requested,
                          identity=identity, created_by=created_by)

    @staticmethod
    def _cut_child(plan: "_ChildPlan") -> None:
        """The disk half of a child: its checkout and a fork's conversation
        copy. Blocking (``git worktree add``, file copies), so the async
        path runs it in a worker thread."""
        # After the policy and before the record: a checkout is a thing on
        # disk, so it is made only once nothing left can refuse the request.
        plan.child = spawn_mod.make_worktree(plan.child, plan.request,
                                             parent=plan.parent, name=plan.name,
                                             parent_cwd=str(
                                                 plan.session.sdef.cwd or ""))
        # Same moment, same reason: a fork onto another profile needs the
        # parent's conversation copied into that profile, and only once
        # nothing can refuse the request (claunch-yl0to).
        spawn_mod.carry_forked_conversation(plan.child, plan.request,
                                            parent=plan.session.sdef.to_dict())

    def _stage_planned_child(self, plan: "_ChildPlan") -> Session:
        sdef, auto, holder = self._planned_child_def(plan)
        return self.stage(sdef, auto=auto, parent=holder)

    def _planned_child_def(
        self, plan: "_ChildPlan"
    ) -> Tuple[SessionDef, bool, str]:
        """The child's definition, whether its name came from the counter,
        and the session whose counter it spends -- what :meth:`prepare_stage`
        takes."""
        session, child, request = plan.session, plan.child, plan.request
        name, placed, requested = plan.name, plan.placed, plan.requested
        parent, identity, created_by = plan.parent, plan.identity, plan.created_by
        return (
            SessionDef.from_dict(
                {
                    **child,
                    "name": name,
                    "cols": int(request.get("cols") or session.sdef.cols),
                    "rows": int(request.get("rows") or session.sdef.rows),
                    # Role belongs to the mesh membership arranged from the
                    # original request. The session definition keeps no second
                    # copy whose vocabulary or delivery differs by harness.
                    "role": None,
                    "parent": placed or None,
                    # The caller's (SessionDef.created_by), never inherited
                    # from the parent's definition nor read off the request.
                    "created_by": created_by,
                    # Set explicitly: spawn.check() hands back the inherited
                    # subset and ``restore`` is not in it, so leaving it out
                    # would take from_dict's default and ignore a parent
                    # created --no-restore.
                    "restore": session.sdef.restore,
                    # Who the child IS. Optional here: a caller that needs the
                    # child's resolved cwd to work it out can stage first and
                    # :meth:`assign_identity` before launching.
                    "identity": identity,
                    # Recorded, not (re)played: the live copy goes in once via
                    # the opening block, and this record is what lets a
                    # re-briefing restate it after a compaction (see rebrief).
                    "task": str(request.get("task") or ""),
                    # The board link, when the parent names one outright;
                    # otherwise settled at onboarding from the task text or
                    # minted there (see daemon.beads.Board.ensure_issue).
                    "issue": str(request.get("issue") or ""),
                    # Only a quick-fork carries this, and only with the copy
                    # it names: the field is what unlocks 'merge' back to the
                    # origin, so a child that did not copy that conversation
                    # must not be able to claim it (see daemon.handoff).
                    "quick_fork_of": (
                        str(request.get("quick_fork_of") or "")
                        if request.get("fork") else ""
                    ),
                }
            ),
            # A name the request did not give came from the counter, and this
            # is the only place that still knows it: by now ``name`` is on the
            # definition, where nothing distinguishes it from a person's.
            not requested.strip(),
            # Which counter that name spends: the child one of the session it
            # was built from (``parent``, not ``place_under`` -- a quick-fork's
            # sibling is recorded elsewhere but named off the parent it copied).
            parent,
        )

    def spawn_capabilities(self, parent: str) -> dict:
        """What ``parent`` may spawn right now (policy + its current counts)."""
        session = self._sessions.get(parent)
        return spawn_mod.capabilities(
            spawn_mod.SpawnPolicy.load(),
            depth=self.depth(parent),
            # For 'fork' alone: whether there is a conversation to copy is a
            # fact about this session, not about the policy.
            parent=session.sdef.to_dict() if session else None,
        )

    def settle_name(self, name: str = "", *, parent: Optional[str] = None) -> str:
        """The name a session about to be created will have, checked now.

        For a caller that must name something after the session before its
        record exists -- the worktree cut for it -- so a name already taken is
        refused there rather than later. Empty means the next name the counter
        would hand out: ``sN`` for a root (:meth:`auto_name`), and
        ``<parent>-a`` / ``<parent>-1`` for a child of ``parent``
        (:meth:`auto_child_name`, claunch-yz8ns).

        **Nothing is written here, and no number is spent.** A caller reaches
        this while its request can still be refused (``POST /api/sessions``
        checks the worktree, the harness, the profile and the kind after the
        name is settled), and a name that spent a number on a refused request
        would leave behind exactly the empty directories this counter exists to
        stop accumulating. So an auto-assigned name is a *candidate*:
        :meth:`stage` reserves it, and if another creator took it in between,
        :meth:`_reserve` picks the next one. The cost of that is the worktree a
        caller named after the candidate — a request that loses that race gets
        a session named ``s7`` cut into a checkout named ``s6``. That is a
        misnamed directory, not a lost identity, and it is much cheaper than
        wrecking the naming invariant for every refused request.
        """
        given = (name or "").strip()
        if not given:
            given = self.auto_child_name(parent) if parent else self.auto_name()
        self._check_name(given)
        return given

    def auto_name(self) -> str:
        """The next ``sN`` the counter would hand out -- without taking it.

        The counter (:mod:`session_seq`) is a high-water mark rather than a
        search: it only moves forward, so deleting a session directory does not
        make a lower number available again. That is the whole point — a
        recycled name appends to another session's output log, report directory
        and worktree name, and two histories then look like one.

        ``clear-sessions --logs`` deletes the directory and leaves the counter
        where it is. The numbers are not freed.
        """
        return session_seq.next_name(
            lambda name: name in self._sessions, records=list(self._sessions)
        )

    def auto_child_name(self, parent: str) -> str:
        """The next name a child of ``parent`` would get -- without taking it.

        The suffix's shape comes from ``parent``'s own depth (root = 0), not
        from anything about the child: a root's children count in letters
        (``s12-a``) and everything below in numbers (``s12-a-1``), which is the
        rule the user asked for (claunch-yz8ns). Its own counter
        (:func:`session_seq.child_names`) is a high-water mark for the same
        reason the root one is: ``clear-sessions --logs`` must not hand a
        child's suffix to a second session.
        """
        return session_seq.next_child_name(
            parent,
            self.depth(parent),
            lambda name: name in self._sessions,
        )

    def _reserve(self, name: str, *, auto: bool, parent: Optional[str] = None) -> str:
        """Make ``name`` real: its directory exists and no other session holds it.

        The one place a name becomes a session's. Called from :meth:`stage`,
        which is reached only once every check that could refuse the request
        has passed (see :meth:`settle_name` for the ordering that has to hold).

        ``auto`` says whether the counter produced this name, and it decides
        everything: only a name the counter produced may move the counter. A
        person's ``s9000`` is a name in the sequence's *shape*, not a number the
        sequence spent, and treating it as one would jump the counter to 9001 —
        which is the symptom this issue exists to remove, arrived at from the
        other side. So a hand-given name is only checked, and (as before the
        counter existed) a directory left behind by a cleared session does not
        stop a person from reusing their own name.

        ``parent`` is the session this one is a child of, when the request said
        so. It decides *which* counter an auto candidate spends: a child's
        (``session_seq.claim_child``) or the root's (``session_seq.claim``).
        Read off the name instead it would be a guess — ``s12-a`` is a child's
        name and also a name a person may type.

        An ``auto`` candidate that the filesystem or another record took since
        it was computed is replaced by the next one.
        """
        if name in self._sessions:
            raise ManagerError(f"session {name!r} already exists")
        if not auto:
            return name
        taken = lambda n: n in self._sessions
        if parent:
            base = session_seq.child_base(parent)
            if session_seq.claim_child(name, base, self.depth(parent), taken):
                return name
            return session_seq.allocate_child(parent, self.depth(parent), taken)
        if session_seq.claim(name, taken):
            return name
        # The candidate was taken between settling and reserving it -- by
        # another process's request, or by a record this check does not see.
        # Ask the counter again rather than failing a request that is otherwise
        # ready to run.
        return session_seq.allocate(taken, records=list(self._sessions))

    def get(self, name: str) -> AnySession:
        self._recover_claims()
        try:
            return self._sessions[name]
        except KeyError:
            raise ManagerError(f"no session named {name!r}") from None

    @property
    def restoring(self) -> bool:
        """Whether the boot restore is still adopting, or is still to come.

        The daemon binds its port first, so for a while after a restart a
        session is in the registry and in the PTY host but not yet in
        ``_sessions``. The HTTP MCP endpoint waits that window out instead of
        reading a missing session as a permanent refusal (claunch-164hi).

        The wait used to start only once :attr:`_loading` was set inside the
        restore, which is *after* the port accepts: the boot between
        ``site.start()`` and the restore still answered a session it had not
        adopted with the raw 403 (claunch-g9rgf). :attr:`restore_pending` is
        up from :meth:`expect_restore`, which the boot calls before it binds
        the port, so reading it here closes that window. A manager that never
        restores leaves it false.
        """
        return self._loading or self.restore_pending

    def apply_background_render(self, *, delay: float, budget_kib: float) -> None:
        """Apply ``daemon.background_render_delay`` and
        ``daemon.background_render_budget_kib`` to the running daemon.

        The budget is one shared :class:`RenderBudget`, so changing its rate
        reaches every feeder; a budget of 0 switches background rendering
        off for all sessions. Each session is then re-paced and woken so a
        tail parked while the budget was 0 starts rendering again (bounded
        by ``BACKGROUND_PENDING_MAX``, paced by the budget like any other
        background output). Sessions that are attached are not affected.
        """
        self.background_render_delay = max(0.0, float(delay))
        self.render_budget.set_rate(float(budget_kib) * 1024)
        for session in list(self._sessions.values()):
            apply = getattr(session, "apply_background_render", None)
            if apply is not None:
                apply(self.background_render_delay)

    def _spawn_target(self, name: str) -> Optional[AnySession]:
        """The session a spawn event is filed on, or ``None``.

        :meth:`get`'s question asked the way :mod:`spawn_events` asks it: a
        report about a failure names its target, which may since have exited
        and been dropped, and a missing one leaves nothing to file on."""
        try:
            return self.get(name)
        except ManagerError:
            return None

    def _fresh_created_at(self) -> str:
        """The creation stamp for a session made now, never older than the
        newest one already in the registry.

        The wall clock can step back (a time sync, a VM resuming), and
        :meth:`_by_creation` orders by the stamp, so a session made after
        another would otherwise list ahead of it. Clamping keeps the stamp
        non-decreasing, which leaves registry insertion order to settle ties.
        """
        newest = max((s.created_at or "" for s in self._sessions.values()), default="")
        return max(_utcnow(), newest)

    def _by_creation(self) -> List[Tuple[str, AnySession]]:
        """The registry, oldest session first.

        The one ordering every listing surface takes: ``claunch ls``, the web
        dashboard, the agent-facing tree. Names cannot carry it — they are
        auto-generated with a counter (:meth:`auto_name`), so a string sort
        files ``s100`` between ``s10`` and ``s11`` and a fleet past nine reads
        as no order at all.

        ``created_at`` is a fixed-width UTC ISO stamp (``timespec="seconds"``,
        always a ``+00:00`` offset), so comparing the strings *is* comparing
        the times — no parsing, and a missing one sorts first as the oldest
        thing the daemon can say about a record it has no stamp for. Second
        resolution means sessions made in the same second tie; ``sorted`` is
        stable, so they keep registry insertion order, which is creation
        order as well.

        The list is built once per membership epoch and copied out here
        (claunch-n95vg): callers are free to sort or filter what they get
        back without touching the snapshot.
        """
        return list(self._tree_snapshot()[0])

    def _compute_tree(
        self,
    ) -> Tuple[List[Tuple[str, AnySession]], Dict[str, List[str]]]:
        """Sort the registry and index it by parent, in one pass.

        The parent index holds names in the same creation order as the top
        level, so :meth:`children` is a dict lookup instead of a scan of
        every session.
        """
        order = sorted(self._sessions.items(), key=lambda kv: kv[1].created_at or "")
        index: Dict[str, List[str]] = {}
        for name, session in order:
            sdef = getattr(session, "sdef", None)
            parent = getattr(sdef, "parent", None)
            if parent and parent != name:
                index.setdefault(parent, []).append(name)
        return order, index

    def _tree_snapshot(
        self,
    ) -> Tuple[List[Tuple[str, AnySession]], Dict[str, List[str]]]:
        """The ordered registry and parent index, built at most once per
        registry epoch (claunch-n95vg).

        ``epoch`` lives on the registry itself (:class:`_SessionMap`), so a
        create, kill, clear or restore moves it without anyone having to
        remember to say the tree changed. A registry that is a plain dict (a
        test double) has no epoch; then nothing is cached and every call
        computes — slower, never stale.

        Redrawing ``SessionDef.parent`` is not a membership change, so
        :meth:`reparent`, :meth:`detach` and :meth:`escalate_children` call
        :meth:`_tree_changed` after they move a child.
        """
        sessions = self._sessions
        epoch = getattr(sessions, "epoch", None)
        if epoch is None:
            return self._compute_tree()
        if sessions is not self._tree_map or epoch != self._tree_epoch:
            self._tree_order, self._tree_index = self._compute_tree()
            self._tree_epoch = epoch
            self._tree_map = sessions
        return self._tree_order, self._tree_index

    def _tree_changed(self) -> None:
        """Forget the cached tree after a parent edge was redrawn in place."""
        self._tree_epoch = -1
        self._tree_map = None
        self._tree_order = []
        self._tree_index = {}

    def list(self) -> List[AnySession]:
        """Every session, live or exited, oldest first (see :meth:`_by_creation`)."""
        self._recover_claims()
        return [session for _, session in self._by_creation()]

    # ------------------------------------------------------------------ #
    # states
    #
    # ``session_category`` is the one answer to "which partition is this
    # record in", and every list surface used to ask it again for every
    # record on every read: the rail poll assembled all 8,017 records to
    # draw 40 (claunch-tyuio). :meth:`state_lists` holds the same answer as
    # name lists so a read that wants one state starts from that state's
    # names. The function is not moved or copied -- it is still what fills
    # these lists, and a consumer that keeps calling it per row is not
    # wrong, only slower.
    # ------------------------------------------------------------------ #
    def state_lists(self) -> session_states.StateLists:
        """The registry sorted into its state partitions, in creation order.

        Built from :meth:`_by_creation` at most once per membership epoch
        (a create, drop, restore or respawn rebuilds), and moved in place by
        :meth:`note_state` for the transitions that do not touch the
        registry. A registry with no epoch (a test double) is rebuilt on
        every call -- slower, never stale, the same trade
        :meth:`_tree_snapshot` makes.
        """
        self._recover_claims()
        epoch = getattr(self._sessions, "epoch", None)
        if epoch is None:
            return session_states.StateLists().build(self._by_creation(), None)
        index = self._state_lists
        if index is None or index.epoch != epoch:
            index = session_states.StateLists().build(self._by_creation(), epoch)
            self._state_lists = index
        return index

    def forget_state_lists(self) -> None:
        """Drop the cache so the next read rebuilds it (the anomaly path: a
        row disagreed with the lists, so one rebuild is tried before the
        answer is refused)."""
        self._state_lists = None

    def note_state(self, session: AnySession) -> None:
        """A record's state changed in place: move it in the state lists.

        Called by every path that flips ``exited``/``held_at``/``paused_at``/
        ``delayed_at``/``failed_at``/``archived_at`` without replacing the
        record. Costs a dict lookup when nothing was built yet (the next
        read rebuilds), and one bucket move otherwise.
        """
        index = self._state_lists
        listeners = self._state_listeners
        if index is None and not listeners:
            return
        sdef = getattr(session, "sdef", None)
        name = str(getattr(sdef, "name", "") or "")
        if not name:
            return
        try:
            category = session_states.session_category(session)
        except AttributeError:
            # A record still being built (the hook rides every state-field
            # write): it is not in the lists yet, and the read that follows
            # its creation rebuilds them.
            return
        if index is not None:
            index.note(name, category)
        # Tell the listeners only when the record's partition actually moved:
        # the hook rides every write of a state field, including writes of the
        # value it already held (claunch-2zzjl).
        if listeners and self._announced.get(name) != category:
            self._announced[name] = category
            for listener in tuple(listeners):
                try:
                    listener()
                except Exception:  # noqa: BLE001 - a listener never fails a transition
                    log.exception("session state listener failed")

    def add_state_listener(self, listener: Callable[[], None]) -> None:
        """Call ``listener`` (no arguments) whenever a record moves to another
        state partition -- an exit, a hold, a pause, an archive -- whichever
        path made the move (claunch-2zzjl).

        The session rail's precompute is woken this way: before, only HTTP
        writes woke it, so a session that ended on its own stayed ``running``
        on the rail until the builder's idle backoff ran out. The listener
        runs on the thread that wrote the state field and must not block.
        """
        self._state_listeners.append(listener)

    def sessions_named(self, names: Iterable[str]) -> List[AnySession]:
        """The records for ``names``, in that order.

        A name that is gone by the time it is read is skipped: the caller
        holds an index that a concurrent ending can move, and a page built
        from it must not fail over a row that ended between the two reads.
        """
        out: List[AnySession] = []
        for name in names:
            session = self._sessions.get(name)
            if session is not None:
                out.append(session)
        return out

    # ------------------------------------------------------------------ #
    # hierarchy
    #
    # The tree is derived from ``SessionDef.parent``, not stored a second
    # time: the ordered list and the parent index are built from the
    # registry by :meth:`_tree_snapshot` and dropped when the registry's
    # epoch moves (membership) or a parent edge is redrawn (see
    # :meth:`_tree_changed`). Nothing here is a second place a session can
    # exist — every answer is computed from the definitions themselves.
    #
    # Every walk is cycle-guarded. A cycle cannot be built through
    # :meth:`spawn` (the parent must already exist, so an edge always points
    # at an older session), but ``parent`` is a plain field on a definition
    # the API accepts and ``sessions.json`` persists, so a hand-edited file or
    # a direct POST can still produce one. Guarding costs a ``set`` and turns
    # a daemon hang into a wrong-but-finite answer.
    # ------------------------------------------------------------------ #
    def children(self, name: str) -> List[str]:
        """Direct children of ``name``, live or exited, oldest first.

        Siblings are ordered like the top level (:meth:`_by_creation`): a
        listing indents them under their parent, so name order here would
        put the tenth child of a lead ahead of its second just as visibly.

        Read from the parent index (:meth:`_tree_snapshot`), so the cost is
        the number of children, not the size of the fleet (claunch-n95vg).
        """
        return list(self._tree_snapshot()[1].get(name, ()))

    def live_children(self, name: str) -> List[str]:
        """Direct children of ``name`` that are still running.

        The only place the running/exited distinction is drawn: the tree,
        :meth:`descendants` and :meth:`commands` all need the exited record,
        or an agent could neither see what it built nor drop the record of a
        child it had just ended.
        """
        return [
            n for n in self._tree_snapshot()[1].get(name, ())
            if not self._sessions[n].exited
        ]

    def ancestors(self, name: str) -> List[str]:
        """``name``'s ancestors, nearest first, stopping at the first one that
        no longer exists — a dangling parent makes its child a root."""
        out: List[str] = []
        seen = {name}
        current = self._sessions[name].sdef.parent if name in self._sessions else None
        while current and current in self._sessions and current not in seen:
            out.append(current)
            seen.add(current)
            current = self._sessions[current].sdef.parent
        return out

    def depth(self, name: str) -> int:
        """How deep ``name`` sits: a session with no (resolvable) parent is 0."""
        return len(self.ancestors(name))

    def descendants(self, name: str) -> List[str]:
        """Every session under ``name``, breadth-first."""
        out: List[str] = []
        queue = self.children(name)
        seen = {name}
        while queue:
            current = queue.pop(0)
            if current in seen:
                continue
            seen.add(current)
            out.append(current)
            queue.extend(self.children(current))
        return out

    def commands(self, actor: str, target: str) -> bool:
        """Whether session ``actor`` may act on session ``target``.

        Authority runs down the tree only: a session commands its own
        descendants and nothing else. Siblings are explicitly excluded — two
        workers spawned by the same lead are peers, and a peer that can kill
        its peer turns a coordination bug into a lost session.

        Humans are not subject to this at all; it gates the agent-facing
        surface, which is the only caller that has an ``actor``.
        """
        return bool(actor) and actor != target and actor in self.ancestors(target)

    def require_commands(self, actor: str, target: str) -> None:
        """:meth:`commands`, as a raise — the check every agent path shares."""
        if actor == target:
            return
        if not self.commands(actor, target):
            raise ManagerError(
                f"session {actor!r} does not command {target!r}: a session may "
                "act on the sessions it spawned (and their descendants), not "
                "on its siblings or its parent"
            )

    def reparent(self, child: str, parent: str, *, actor: str = "") -> dict:
        """Move ``child`` — and everything under it — under ``parent``.

        The tree is nothing but ``SessionDef.parent`` (see above), so the move
        itself is one field and a persist; the guards are the substance:

        * no cycle: ``parent`` may not be ``child`` or anything under it;
        * an exited ``parent`` is refused, as it is refused a spawn — a
          subtree hung from a dead session is a subtree nobody commands;
        * ``spawn.max_depth`` still holds for the DEEPEST session moved, so a
          re-parent cannot carry a subtree past the limit a spawn respects;
        * with an ``actor`` (an agent; an operator passes none) authority runs
          down the tree as it does everywhere else: the actor must command
          ``child``, and ``parent`` must be the actor itself or a session it
          commands. That is exactly what lets a lead hand its own workers to a
          nested worker it spawned for their domain — and nothing else: a
          worker cannot adopt a sibling, a session cannot move itself, and
          nobody can push a session under a stranger.

        What does not change: the child's terminal, conversation, mesh
        handle and cflow run. Only who it answers to — and the mesh edge to
        that new parent is the caller's to open (:meth:`MeshManager.link_lineage`),
        since the tree does not know which meshes the pair share.
        """
        if child == parent:
            raise ManagerError(f"session {child!r} cannot be its own parent")
        if actor and actor == child:
            raise ManagerError(
                f"session {child!r} cannot move itself: a re-parent is done by "
                "the session that commands it, or by an operator"
            )
        target = self.get(child)
        new_parent = self.get(parent)
        if new_parent.exited:
            raise ManagerError(
                f"session {parent!r} has exited — an exited session cannot "
                "take children"
            )
        if parent in self.descendants(child):
            raise ManagerError(
                f"session {parent!r} is under {child!r}: re-parenting would "
                "make a cycle"
            )
        if actor:
            self.require_commands(actor, child)
            if parent != actor:
                self.require_commands(actor, parent)
        policy = spawn_mod.SpawnPolicy.load()
        below = max(
            (self.depth(d) - self.depth(child) for d in self.descendants(child)),
            default=0,
        )
        deepest = self.depth(parent) + 1 + below
        if deepest > policy.max_depth:
            raise ManagerError(
                f"re-parenting {child!r} under {parent!r} would put a session "
                f"{deepest} level(s) deep and the limit is {policy.max_depth} "
                "(spawn.max_depth) — move fewer or shallower sessions"
            )
        previous = target.sdef.parent
        # A local parent replaces a remote one (claunch-oyrb6.2): the two are
        # never held at once.
        target.sdef = replace(target.sdef, parent=parent, orphan_of=None,
                              **_NO_REMOTE_PARENT)
        self._tree_changed()
        self.persist()
        return {
            "session": child,
            "parent": parent,
            "previous": previous,
            "depth": self.depth(child),
        }

    def adopt_remote(self, child: str, session: str, machine: str,
                     mesh: str) -> dict:
        """Record ``session`` on host ``machine`` as ``child``'s parent
        (claunch-oyrb6.2, epic claunch-oyrb6 step 1).

        Called only once a person on THIS host approved the remote adoption
        card (daemon/adopt_gate): the authority is the child host's, so there
        is no ``actor``. ``machine`` is the parent's mesh machine id
        (``member.machine``), the address ``MeshManager._peer_call`` takes.

        ``parent`` is cleared, never set to the remote name: every local path
        compares parent *names*, and a local session sharing the name must not
        become the parent (see ``SessionDef.remote_parent``). A target that
        already has a parent — local or another remote one — is moved, not
        refused; the card showed the person that previous parent, and the
        answer names it in ``previous``.

        Guards: ``spawn.max_depth`` with the remote parent counted as depth 0
        (the child lands at 1, its subtree below it). A cycle through another
        host cannot be seen from here — the parent's daemon holds the rest of
        that chain — so only the local half is checked: the parent is on
        another machine, so it is not under ``child`` here.
        """
        session, machine, mesh = (session or "").strip(), \
            (machine or "").strip(), (mesh or "").strip()
        if not session or not machine or not mesh:
            raise ManagerError(
                "a remote parent needs its session, machine and mesh")
        target = self.get(child)
        policy = spawn_mod.SpawnPolicy.load()
        below = max(
            (self.depth(d) - self.depth(child) for d in self.descendants(child)),
            default=0,
        )
        deepest = 1 + below
        if deepest > policy.max_depth:
            raise ManagerError(
                f"adopting {child!r} under {session!r} on {machine!r} would put "
                f"a session {deepest} level(s) deep and the limit is "
                f"{policy.max_depth} (spawn.max_depth)"
            )
        previous = previous_parent(target.sdef)
        target.sdef = replace(
            target.sdef, parent=None, orphan_of=None, remote_parent=session,
            remote_parent_machine=machine, remote_parent_mesh=mesh)
        self._tree_changed()
        self.events.record(target, "adopt-remote", "원격 부모로 입양",
                           parent=session, machine=machine, mesh=mesh,
                           previous=previous)
        self.persist()
        return {
            "session": child,
            "parent": session,
            "machine": machine,
            "mesh": mesh,
            "previous": previous,
            "depth": 1,
        }

    def session_parent(self, name: str) -> Optional[str]:
        """The parent of session ``name`` when both are sessions here --
        exactly the half of :meth:`direct_kin` that one session answers, so
        a roster's kin pairs can be read in one pass (MeshManager._kin_keys).
        """
        session = self._sessions.get(name)
        if session is None:
            return None
        parent = session.sdef.parent
        if not parent or parent not in self._sessions:
            return None
        return parent

    def direct_kin(self, a: str, b: str) -> bool:
        """Whether sessions ``a`` and ``b`` are a direct parent/child pair,
        either way round (claunch-mz09h).

        One generation only: a grandparent is not kin here. This is the pair
        the mesh lets talk regardless of mesh wiring, membership or project
        (:meth:`MeshManager._kin_pair`), so it is read from the live tree on
        every ask — a :meth:`detach` ends it at once.
        """
        if not a or not b or a == b:
            return False
        sa, sb = self._sessions.get(a), self._sessions.get(b)
        if sa is None or sb is None:
            return False
        return sa.sdef.parent == b or sb.sdef.parent == a

    def detach(self, child: str, *, actor: str = "") -> dict:
        """Cut ``child`` loose from its parent: it becomes a root.

        The inverse of nothing — there is no re-attach verb beyond
        :meth:`reparent`, which an operator may still use, but nothing undoes
        a detach by itself. The child's own subtree stays under it.

        With an ``actor`` (an agent) the actor must command ``child`` — its
        parent or an ancestor above it — exactly as for :meth:`reparent`;
        a session cannot detach itself. An operator passes none.
        """
        target = self.get(child)
        if actor and actor == child:
            raise ManagerError(
                f"session {child!r} cannot detach itself: a detach is done by "
                "the session that commands it, or by an operator"
            )
        previous = (target.sdef.parent or target.sdef.orphan_of
                    or _remote_label(target.sdef))
        if not previous:
            raise ManagerError(f"session {child!r} has no parent to detach from")
        if actor:
            self.require_commands(actor, child)
        # An orphan's detach is how an operator says it is a root after all;
        # a remote parent (claunch-oyrb6.2) is cut the same way. No agent here
        # commands a session whose parent is remote (require_commands walks
        # local parents), so that cut is the operator's on this host.
        target.sdef = replace(target.sdef, parent=None, orphan_of=None,
                              **_NO_REMOTE_PARENT)
        self._tree_changed()
        self.events.record(target, "detach", "부모-자식 관계 해제",
                           previous=previous, actor=actor or "operator")
        self.persist()
        return {"session": child, "previous": previous}

    def kill(self, name: str, *, force: bool = False,
             by: Optional[dict] = None) -> AnySession:
        """Kill a running session; leave an already-exited one alone.

        Idempotent for every caller, operator included: a second kill of a
        session that has already ended changes nothing and returns the same
        record the first one left. Ending and forgetting are separate verbs —
        this one only ends. :meth:`remove` and :meth:`clear` are the only
        things that drop a record.

        It used to deregister on the second call, which made *repeating* the
        command the destructive act, and a caller repeats a command precisely
        when the first one looked like it had not worked. That cost a record
        that was supposed to stay respawnable once already (via the agent
        route, which has been guarded ever since); the guard is now here,
        where every caller gets it, instead of at each route.
        """
        session = self.get(name)
        # A kill ends the session's detached window runs too (claunch-0wuyj),
        # also when its harness had already exited: they outlive the harness
        # by design, and the kill is the person saying they are not wanted.
        self._end_detached_runs(name, by=by, reason="session kill")
        if not session.exited and unlaunched(session):
            return self._end_unlaunched(session, by=by)
        if not session.exited:
            actors.note(session, by)
            self._asked_to_end(session)
            session.kill(force=force)
            self.events.record(session, "kill", "세션 종료 요청", force=force,
                               **_known(by=by))
            self.persist()
        return session

    @staticmethod
    def _end_detached_runs(name: str, *, by: Optional[dict] = None, reason: str,
                           then: Optional[Callable[[], object]] = None) -> bool:
        """End ``name``'s live detached window runs (claunch-0wuyj).

        Always off the event loop: ending a run waits for its task process
        to let go of its lock, up to seconds. ``then`` is called on the loop
        once the runs are gone, and only when there were live runs: an
        archive files the record now and takes the session directory again
        then, since the runs held files in it (an archive repeated is the
        clean, see :meth:`archive`). Without a running loop (the CLI, plain
        tests) the runs are ended inline and ``then`` follows. Returns
        whether there were live runs to end."""
        from . import window_tasks

        tasks = window_tasks.current()
        if tasks is None:
            return False
        who = str((by or {}).get("name") or (by or {}).get("kind") or "daemon")
        try:
            if then is None:
                tasks.end_session_soon(name, by=who, reason=reason)
                return True
            if not tasks.live(name):
                return False
        except Exception:  # noqa: BLE001
            log.exception("could not end the detached runs of %s", name)
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        def work() -> None:
            try:
                tasks.end_session(name, by=who, reason=reason)
            except Exception:  # noqa: BLE001
                log.exception("could not end the detached runs of %s", name)
            if loop is None:
                then()
            else:
                loop.call_soon_threadsafe(then)

        if loop is None:
            work()
        else:
            threading.Thread(target=work, daemon=True,
                             name=f"detached-runs-end-{name}").start()
        return True

    def _refile(self, name: str) -> None:
        """Archive ``name`` again: its directory, once its detached runs let
        go of their files (claunch-0wuyj)."""
        refiling = self.__dict__.setdefault("_refiling", set())
        refiling.add(name)
        try:
            self.archive(name)
        except (ManagerError, KeyError):
            pass   # respawned or removed meanwhile
        except Exception:  # noqa: BLE001
            log.exception("could not take %s's directory after its detached runs", name)
        finally:
            refiling.discard(name)

    def _end_unlaunched(self, session: Session, *, by: Optional[dict]) -> DeadSession:
        """Kill of a staged record whose program never started and never
        will (:func:`session.unlaunched`): there is nothing to signal, so the
        ending is filed directly -- an exited record, which respawn and
        remove reach, with the exit hooks an ending runs (claunch-l4vl0.2).
        Before this, kill noted the asker and left the record ``starting``
        for good: respawn and DELETE refused it as still running."""
        actors.note(session, by)
        dead = self._retire(session.sdef, {
            "created_at": session.created_at,
            "last_visited_at": getattr(session, "last_visited_at", None),
            "last_input_at": getattr(session, "last_input_at", None),
            "exited_at": _now_iso(),
            "ended_by": getattr(session, "ended_by", None),
        })
        # The hooks below are this ending's sweep; the boot's is not owed.
        if dead in self._retired_for_sweep:
            self._retired_for_sweep.remove(dead)
        self.note_state(dead)
        self.events.record(dead, "kill", "시작되지 않은 세션 종료 요청",
                           **_known(by=by))
        self.persist()
        self._run_exit_hooks(dead)
        return dead

    def pause(self, name: str, *, force: bool = False,
              by: Optional[dict] = None) -> AnySession:
        """Pause a running session: the same ending as :meth:`kill`, with the
        record marked ``paused_at`` so it reads as a pause rather than a kill.

        A pause is the operator's temporary stop — a session looping, or two
        of them racing — and the whole of its difference from a kill is in
        the record: the process is terminated the same way, the record stays
        respawnable the same way, and :meth:`respawn` clears the marker by
        constructing a fresh Session. The board is the one other place it
        differs (claunch-ijot0): the session's in_progress issue is not
        returned to open, as it is not for a hold -- the sweep runs when the
        pause becomes an ending (:meth:`unpause`, :meth:`settle_pause`).
        Idempotent like ``kill``: a session that has already exited is left
        as it is, killed or paused.
        """
        session = self.get(name)
        if not session.exited:
            actors.note(session, by)
            self._asked_to_end(session)
            session.pause(force=force)
            self.events.record(session, "pause", "세션 일시 중지 요청", force=force,
                               **_known(by=by))
            self.persist()
        return session

    def unpause(self, name: str, *, by: Optional[dict] = None) -> bool:
        """File a paused record as killed: the operator's kill of a pause.

        The process ended at the pause, so the only thing left for a kill to
        change is the record. Clearing ``paused_at`` moves it from the rail's
        Paused filter to Killed, and out of the bulk "resume the paused" set —
        a session the operator has decided is finished must not come back from
        a button that said *resume the paused*. Anything else is left alone: a
        running session (that is :meth:`kill`'s job) and an exited one that was
        never paused. Returns whether the marker was cleared.

        Only the operator's kill route calls this. :meth:`kill` itself stays a
        no-op on every exited record, because the daemon's own callers (the
        kill-all pass, a handoff's source) reach it without meaning to refile
        a pause.
        """
        session = self.get(name)
        if not session.exited or not getattr(session, "paused_at", None):
            return False
        session.paused_at = None
        self.note_state(session)          # paused -> killed (claunch-tyuio)
        # The record now reads as this kill, so it names this kill's asker.
        if by:
            session.ended_by = dict(by)
        self.events.record(session, "kill", "일시 중지된 세션을 종료로 전환", **_known(by=by))
        self.persist()
        self._run_settle_hooks(session)
        return True

    def settle_pause(self, name: str) -> bool:
        """The board sweep a pause put off, owed when a paused record is
        archived or removed (claunch-ijot0). A pause keeps the session's
        in_progress issue for the resume; filing the record away is its real
        ending. ``paused_at`` stays: an archived pause still reads paused.
        Returns whether the sweep was owed."""
        session = self.get(name)
        if not session.exited or not getattr(session, "paused_at", None):
            return False
        if getattr(session, "swept_at", None):
            return False
        self._run_settle_hooks(session)
        return True

    def _run_settle_hooks(self, session: AnySession) -> None:
        for hook in list(self.settle_hooks):
            try:
                hook(session)
            except Exception:  # one hook must not silence the next
                log.exception("settle hook %r failed for %r", hook, session.sdef.name)

    # ---- hold (claunch-5l35i) ------------------------------------------------ #

    @staticmethod
    def resumable(session: AnySession) -> bool:
        """Whether a respawn brings this session back *with its conversation*.

        The precondition of a hold: freeing the process is only harmless when
        the wake reopens the same conversation. Claude with a pinned id and a
        transcript behind it, codex with a resolved rollout; anything else (a
        shell, pi, a claude that has not written its first line yet) would
        come back blank, so it is never held.
        """
        return SessionManager._resumable_def(session.sdef)

    @staticmethod
    def _resumable_def(sdef: SessionDef) -> bool:
        """:meth:`resumable` asked of a definition (no session object yet)."""
        if not sdef.conversation_id:
            return False
        if sdef.harness == harness_mod.CLAUDE_HARNESS:
            return not harness_mod.restores_blank(sdef)
        return sdef.harness == "codex"

    def hold(self, name: str, *, force: bool = False, reason: str = "",
             by: Optional[dict] = None, pin: bool = False) -> AnySession:
        """Free a running session's program and file the record as held.

        The session stays what it was everywhere else — its issue, its mesh
        row, its runs — and comes back through :meth:`wake_async`. Refuses a
        session :meth:`resumable` says would come back blank.

        ``pin`` (claunch-oq0a8) makes it a pinned hold: no automatic wake
        (:func:`is_manual_wake`) ends it, and the resumable check is skipped
        -- a person asked for this program to stop whatever it would come
        back as. An exited record is pinned in place: a held one keeps its
        hold and gains the pin, a delayed one leaves the restore queue, and
        a killed, paused or failed one is returned as it is.
        """
        session = self.get(name)
        if session.exited:
            if pin and getattr(session, "held_at", None):
                self._pin_hold(session, reason=reason, by=by)
            return session
        if pin:
            actors.note(session, actors.with_reason(by, reason))
            self._asked_to_end(session)
            session.hold(force=force, pin=True)
            self.events.record(session, "hold", "세션 고정 hold 요청", force=force,
                               reason=reason, pinned=True, **_known(by=by))
            self.persist_soon()
            return session
        if not self.resumable(session):
            raise ManagerError(
                f"session {name!r} cannot be held: a respawn would not reopen "
                "its conversation"
            )
        actors.note(session, actors.with_reason(by, reason))
        self._asked_to_end(session)
        session.hold(force=force)
        self.events.record(session, "hold", "세션 hold 요청", force=force,
                           reason=reason, **_known(by=by))
        # One write per sweep pass, not per held session (claunch-4p0st.2):
        # see the held branch of _session_exited for what a crash meanwhile
        # leaves behind.
        self.persist_soon()
        return session

    def _pin_hold(self, session: AnySession, *, reason: str = "",
                  by: Optional[dict] = None) -> None:
        """Pin an exited held record (see :meth:`hold`)."""
        name = session.sdef.name
        changed = not getattr(session, "hold_pinned_at", None)
        session.hold_pinned_at = getattr(session, "hold_pinned_at", None) or _now_iso()
        if getattr(session, "delayed_at", None):
            session.delayed_at = None
            changed = True
            try:
                self.restore_queue.remove(name)
            except ValueError:
                pass
            self._delayed_busy.discard(name)
            self.note_state(session)      # delayed -> hold (claunch-tyuio)
        if changed:
            self.events.record(session, "hold", "hold 고정", reason=reason,
                               pinned=True, **_known(by=by))
            self.persist_soon()

    def hold_pinned(self, name: str) -> bool:
        """Whether ``name`` is a pinned hold (claunch-oq0a8)."""
        try:
            session = self.get(name)
        except ManagerError:
            return False
        return bool(getattr(session, "held_at", None)
                    and getattr(session, "hold_pinned_at", None))

    def unhold(self, name: str, *, by: Optional[dict] = None) -> bool:
        """Turn a hold into a real ending: the operator killed (or archived)
        a held record. The exit hooks the hold skipped run now — the board
        sweep returns its issue, side runs end — and the record reads killed.
        Returns whether the marker was cleared.

        A delayed record (a hold the restore queue owns) is settled the same
        way. So is a failed one (claunch-0j6gb.1), except that its exit hooks
        already ran at the exit and only the board sweep it put off is owed:
        that is :attr:`settle_hooks`."""
        session = self.get(name)
        if not session.exited:
            return False
        held = getattr(session, "held_at", None)
        failed = getattr(session, "failed_at", None)
        if not held and not failed:
            return False
        delayed = getattr(session, "delayed_at", None)
        session.held_at = None
        session.failed_at = None
        if hasattr(session, "delayed_at"):
            session.delayed_at = None
        # A held record is being ended for real, so no launch will come to
        # take a block a pinned hold kept waiting (claunch-aojyf.1). It is
        # settled with the hold, as a dropped block, so a later launch of a
        # same-named session does not type it in (claunch-aojyf.1.1: the
        # queue is a file now and would otherwise outlive the hold).
        self._wake_messages.pop(name, None)
        self._wake_delivering.pop(name, None)
        thread_notices.drop(name)
        self.note_state(session)          # hold/failed -> killed (claunch-tyuio)
        self._delayed_busy.discard(name)
        # A hold freed the program and the asker now ends the session, so
        # the record names them. A failure's ending stays its own: the
        # program died by itself, and settling the record does not change
        # who ended it.
        if held and by:
            session.ended_by = dict(by)
        self.events.record(
            session, "kill",
            "실패한 세션을 종료로 전환" if failed and not held
            else "대기 중인 세션을 종료로 전환" if delayed
            else "hold된 세션을 종료로 전환",
            **_known(by=by),
        )
        self.persist()
        if held:
            self._run_exit_hooks(session)
        else:
            self._run_settle_hooks(session)
        return True

    async def wake_async(self, name: str, *, by: str = "") -> AnySession:
        """Bring a held session back (respawn with its conversation).

        Anything else is returned as it is: a live session is already awake,
        and a killed or paused record is not this verb's to revive. Concurrent
        wakes of one name (a viewer and a mesh delivery at once) share one
        respawn. A delayed record whose relaunch raises is filed failed
        (:meth:`fail_delayed`) before the error is re-raised.
        """
        lock = self._wake_locks.setdefault(name, asyncio.Lock())
        async with lock:
            session = self.get(name)
            if not getattr(session, "held_at", None):
                return session
            if getattr(session, "hold_pinned_at", None) and not is_manual_wake(by):
                # A pinned hold (claunch-oq0a8): only a person's explicit
                # wake or respawn ends it.
                log.debug("pinned hold %r not woken (%s)", name, by or "?")
                return session
            if self._memory_backing_off(name, by):
                return session  # refused for memory a moment ago: wait it out
            # A wake is under way from here on: the daemon reports `waking` on
            # the row while the dying program exits and the relaunch runs
            # (claunch-dwde7), so the UI can tell it from a hold still asleep.
            self._waking.add(name)
            try:
                # hold marks the record before the asynchronous process exit.
                # Messages in that interval must wait rather than enter the dying PTY.
                if not session.exited:
                    await session.wait_for("exited", timeout=10.0, threshold=self.idle_threshold)
                    session = self.get(name)
                    if not session.exited or not getattr(session, "held_at", None):
                        return session
                delayed = bool(getattr(session, "delayed_at", None))
                try:
                    relaunched = await self.respawn_async(name)
                except MemoryRefused:
                    # Not a failure: memory will free up. The record stays held
                    # (a delayed one stays delayed, for the queue to retry), and
                    # an automatic caller is answered with it instead of an
                    # error it would only log; a person sees the refusal.
                    if by in AUTOMATIC_WAKES:
                        return self.get(name)
                    raise
                except Exception as exc:
                    # A delayed record whose relaunch raised is failed, whoever
                    # woke it (claunch-f9ene). Left delayed, nothing would try it
                    # again: the queue passes a record it finds mid-wake (it is
                    # out of the registry then), and a use-wake does not retry.
                    if delayed:
                        self.fail_delayed(name, reason=str(exc))
                    raise
                if by in AUTOMATIC_WAKES:
                    # _respawned marked a person's respawn; nobody asked for this.
                    relaunched.resumed_by_human = False
                if delayed:
                    self._delayed_woken(relaunched, by)
                else:
                    log.info("held session %r woken (%s)", name, by or "respawn")
                return relaunched
            finally:
                self._waking.discard(name)

    def _delayed_woken(self, session: Session, by: str) -> None:
        """Book-keeping for a delayed record that just came back."""
        name = session.sdef.name
        self._delayed_busy.discard(name)
        log.info("delayed session %r started (%s)", name, by or "respawn")
        for hook in list(self.delayed_wake_hooks):
            try:
                hook(session)
            except Exception:  # one hook must not silence the next
                log.exception("delayed wake hook %r failed for %r", hook, name)

    def fail_delayed(self, name: str, reason: str = "") -> bool:
        """File a delayed record whose relaunch raised as *failed*
        (claunch-0j6gb.1): the queue will not try it again, and a person
        reads why instead of a record that stays "delayed" forever. Its
        exit hooks run now, as a failure's do — all but the board sweep,
        which waits for the person settling it. Returns whether the record
        was delayed."""
        session = self.get(name)
        if not session.exited or not getattr(session, "delayed_at", None):
            return False
        session.held_at = None
        session.delayed_at = None
        session.failed_at = _now_iso()
        self.note_state(session)          # delayed -> failed (claunch-tyuio)
        self._delayed_busy.discard(name)
        self.events.record(session, "fail", "대기 중이던 세션 복원 실패",
                           reason=reason)
        self.persist()
        # A delayed record is a hold, so none of its ending ran; now it has
        # ended, as a failure — everything but the board sweep.
        self._run_exit_hooks(session)
        return True

    def is_waking(self, name: str) -> bool:
        """Whether a wake of ``name`` is under way right now: ``wake_async``
        is relaunching it, or a queued wake task is waiting to (a held one
        exiting, a memory backoff, claunch-dwde7)."""
        return name in self._waking or name in self._wake_message_tasks

    def waking_now(self, name: str) -> bool:
        """Whether a row should draw ``name`` as waking (claunch-dwde7): a
        wake in flight, or the block that woke it still waiting to be typed
        into the resumed program."""
        return self.is_waking(name) or bool(self._wake_delivering.get(name))

    @property
    def restore_failed(self) -> tuple:
        """Names the current boot's restore pass could not relaunch.

        A copy, not the live list: the roster's restart axis reads it once
        per answer (``api._sessions_list``) and a pass that resets its list
        while a row walk is in flight must not move under it.
        """
        return tuple(self._restore_failed)

    def message_restore_pending(self, name: str) -> bool:
        """Keep staged recipients on the same FIFO as the first wake message.

        Not ``is_waking``: that also counts the queued wake task, which is
        still the task flushing these very messages. While it ran, the flush
        read restore-pending and ``queue_delivery`` sent the message back to
        ``queue_message``, where the task's ``finally`` dropped it
        (claunch-rsq1x). Only the relaunch in flight or a non-empty staged
        FIFO is a restore.
        """
        return name in self._waking or name in self._wake_messages

    def bind_loop(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        """Remember the loop this daemon runs on (see ``_daemon_loop``).

        Called from the app's startup hooks, once. A manager built for a test
        or a CLI answers None until then, and the delivery paths keep the
        old answer: nothing can schedule a wake."""
        self._app_loop = loop or asyncio.get_running_loop()

    def queue_message(self, name: str, text: str, *, by: str = "message") -> bool:
        """Keep notifications in arrival order across replacement staging."""
        session = self.get(name)
        if self.hold_pinned(name) and not is_manual_wake(by):
            # A pinned hold is ended only by a person's wake or a respawn
            # (claunch-oq0a8), so nothing schedules a wake here. The block
            # is kept in the session's thread-notice journal instead of
            # being dropped: the launch hook (_flush_wake_messages) types it
            # in once the person wakes the session, and until then nothing
            # does (claunch-aojyf.1). This used to answer False and drop it,
            # and a person who woke the session afterwards found nothing to
            # read. The journal is a file, so the block also outlives a
            # daemon restart (claunch-aojyf.1.1) -- the FIFO this used to
            # keep it on was in memory, and the boot brings no pinned hold
            # back to drain it.
            return thread_notices.park(name, text)
        if not getattr(session, "held_at", None) and not self.message_restore_pending(name):
            if session.exited:
                return False
            with delivery_wake(by):
                return session.queue_delivery(text)
        loop = _daemon_loop(self)
        if loop is None:
            return False
        self._wake_messages.setdefault(name, []).append(text)
        if name in self._wake_message_tasks:
            if by not in AUTOMATIC_WAKES:
                # A notice started the wake under way; a person's message
                # joining it still makes this a person's incarnation.
                self._wake_message_people.add(name)
            return True

        async def run() -> None:
            try:
                held = self.get(name)
                current = await self._wake_through_backoff(name, by)
                # Only a relaunch is anyone's incarnation: a record that was
                # merely restoring comes back as the same object.
                if name in self._wake_message_people and current is not held:
                    current.resumed_by_human = True
                if current.exited:
                    return
                # No await between removing the restore FIFO and transferring
                # it to the live FIFO: incoming calls cannot overtake it.
                # The queue_delivery loop below must stay await-free too
                # (claunch-rsq1x): another message arriving meanwhile takes
                # the direct path in queue_message and has to land behind
                # these blocks in the session's FIFO.
                messages = self._wake_messages.pop(name, [])
                if not messages:
                    return
                # The row stays `waking` until the block is typed in: a
                # resumed TUI takes seconds to settle and the send waits for
                # that (:meth:`Session._await_readable`, claunch-dwde7).
                self._wake_delivering[name] = len(messages)

                def typed(_ok, _name=name):
                    left = self._wake_delivering.get(_name, 0) - 1
                    if left > 0:
                        self._wake_delivering[_name] = left
                    else:
                        self._wake_delivering.pop(_name, None)

                for message in messages:
                    try:
                        accepted = current.queue_delivery(message, on_done=typed)
                    except TypeError:
                        # A double or stand-in whose queue_delivery takes text
                        # alone; nothing reports back, so stop showing waking.
                        accepted = current.queue_delivery(message)
                        if accepted:
                            typed(True)
                    except Exception:
                        self._wake_delivering.pop(name, None)
                        raise
                    if not accepted:
                        typed(False)
            except Exception:  # noqa: BLE001 -- acceptance is not a delivery receipt
                log.exception("message wake of held session %r failed", name)
            finally:
                self._wake_messages.pop(name, None)
                self._wake_message_tasks.pop(name, None)
                self._wake_message_people.discard(name)

        def keep(task: asyncio.Task) -> None:
            self._wake_message_tasks[name] = task
            self._wake_tasks.add(task)
            task.add_done_callback(self._wake_tasks.discard)

        if not _start_on(loop, run, keep):
            self._wake_messages.pop(name, None)
            return False
        return True

    async def _wake_through_backoff(self, name: str, by: str) -> AnySession:
        """:meth:`wake_async` for a wake that carries messages: a refusal for
        memory keeps them queued and tries again when the backoff ends,
        until the record wakes or stops being a hold (killed, archived,
        pinned). Before this the queue was dropped at the first refusal --
        on 2026-11-20 the notices of 12 sessions were lost that way."""
        while True:
            try:
                current = await self.wake_async(name, by=by)
            except MemoryRefused:
                current = self.get(name)
            if not current.exited or not getattr(current, "held_at", None):
                return current
            if self.hold_pinned(name) and not is_manual_wake(by):
                return current
            wait = self.memory_backoff_wait(name)
            if wait <= 0:
                return current  # not held back by memory: nothing to wait for
            await asyncio.sleep(wait + 0.01)

    def wake_soon(self, name: str, *, by: str = "", deliver: str = "") -> bool:
        """Schedule :meth:`wake_async` from synchronous code on the loop, and
        queue ``deliver`` into the woken session. Returns whether the caller's
        delivery was accepted -- a wake was scheduled, or (for a pinned hold,
        which no automatic wake ends) the text was kept for the person's wake
        (claunch-aojyf.1). False when there is nothing to schedule."""
        try:
            session = self.get(name)
        except ManagerError:
            return False
        if self.hold_pinned(name) and not is_manual_wake(by):
            if not deliver:
                return False
            # No wake is scheduled -- a queue whose wake never comes would
            # have dropped it, which is exactly what happened (claunch-aojyf.1).
            # queue_message keeps it in the thread-notice journal and the
            # launch hook types it in once a person wakes the session.
            return self.queue_message(name, deliver, by=by)
        if deliver:
            # queue_message keeps it through a memory backoff (one wake task
            # waits it out); only a bare wake is skipped inside the wait.
            if getattr(session, "held_at", None) or self.message_restore_pending(name):
                return self.queue_message(name, deliver, by=by)
            # A live session has nothing to wake: callers try it directly first
            # or gate on held/exited. False here means no wake was scheduled.
            return False
        if self._memory_backing_off(name, by):
            return False
        if not getattr(session, "held_at", None):
            return False
        loop = _daemon_loop(self)
        if loop is None:
            return False

        async def run() -> None:
            try:
                await self.wake_async(name, by=by)
            except Exception:  # noqa: BLE001 -- held stays held; delayed is now failed
                log.exception("wake of held session %r failed", name)
                return

        def keep(task: asyncio.Task) -> None:
            self._wake_tasks.add(task)
            task.add_done_callback(self._wake_tasks.discard)

        return _start_on(loop, run, keep)

    def resume_soon(self, name: str, *, by: str = "", deliver: str = "") -> bool:
        """Schedule :meth:`respawn_async` for an exited record, and queue
        ``deliver`` into it once it is back (claunch-xxxsx).

        The verb a person's own action on a stopped record needs: answering
        the cflow gate of a paused or killed session is a use of that session,
        and an answer typed into a record nobody runs is an answer nobody
        reads. ``wake_soon`` is the sibling for a held record, which keeps the
        hold's own bookkeeping (:meth:`wake_async`, the delayed queue); a live
        session is already awake, and a held one belongs to that path, so both
        are refused here rather than respawned twice.

        Returns whether a resume was scheduled — False for a live or held
        record, one already coming back, or when no loop is running.
        """
        try:
            session = self.get(name)
        except ManagerError:
            return False
        if not session.exited or getattr(session, "held_at", None):
            return False
        if name in self._waking:
            return False
        loop = _daemon_loop(self)
        if loop is None:
            return False

        async def run() -> None:
            try:
                back = await self.respawn_async(name)
            except Exception:  # noqa: BLE001 -- the answer stands; the record stays down
                log.exception("resume of exited session %r failed", name)
                return
            if deliver:
                back.queue_delivery(deliver)

        def keep(task: asyncio.Task) -> None:
            self._wake_tasks.add(task)
            task.add_done_callback(self._wake_tasks.discard)

        return _start_on(loop, run, keep)

    def adoptable_children(self, name: str, to: str) -> List[str]:
        """The live children of ``name`` that :meth:`escalate_children` with
        ``to`` would move, or :class:`ManagerError` saying why it would not.

        Nothing is changed. The merge path (claunch-dsqhp) asks this before
        it writes the report, so the block names only children the move
        will take; the move itself runs after the delivery and asks again.
        The checks are those of :meth:`reparent`: a live target, no cycle,
        ``spawn.max_depth``.
        """
        if to == name:
            raise ManagerError(
                f"session {name!r} cannot take its own children: a "
                "session cannot be its own parent"
            )
        target = self.get(to)
        if target.exited:
            raise ManagerError(
                f"session {to!r} has exited — an exited session cannot "
                "take children"
            )
        if name in self._sessions and to in self.descendants(name):
            raise ManagerError(
                f"session {to!r} is under {name!r}: taking its children "
                "would make a cycle"
            )
        moved = self.live_children(name)
        if moved:
            policy = spawn_mod.SpawnPolicy.load()
            # Levels below the deepest moved child, which lands at
            # ``depth(to) + 1`` itself -- the same arithmetic as
            # :meth:`reparent`, measured from each child rather than
            # from ``name``.
            below = max(
                (
                    self.depth(d) - self.depth(child)
                    for child in moved
                    for d in self.descendants(child)
                ),
                default=0,
            )
            deepest = self.depth(to) + 1 + below
            if deepest > policy.max_depth:
                raise ManagerError(
                    f"moving {name!r}'s children under {to!r} would put "
                    f"one {deepest} level(s) deep and the limit is "
                    f"{policy.max_depth} (spawn.max_depth)"
                )
        return moved

    def escalate_children(
        self, name: str, *, to: Optional[str] = None
    ) -> List[str]:
        """Move ``name``'s direct children up to ``name``'s own parent.

        The step every record-dropping path takes before the ``del``. The tree
        is derived from ``SessionDef.parent`` on every walk (see above), so a
        record that disappears leaves its children naming a session that is no
        longer there — :meth:`ancestors` stops at the first missing name, and
        the whole subtree silently becomes a set of roots. Nothing reports
        that: the grandchildren are still running, still hold conversations
        and worktrees and cflow runs, and the session that used to command
        them (the grandparent) no longer does.

        Promoting them one level up keeps the edge that existed in fact — a
        lead's worker's worker still answers to the lead — instead of leaving
        it to be re-drawn by hand. The move is always *shallower*, so no depth
        check is needed, and the new parent is an ancestor of the children, so
        no cycle can be made. A grandparent that is itself gone (or absent —
        ``name`` was a root) leaves them without a parent, but not as roots a
        human started: each keeps ``name`` in ``orphan_of`` (claunch-ikiys),
        so the listings show an orphan of ``name`` rather than a new root.

        ``to`` names an explicit new parent instead, and that is the merge
        path (claunch-dsqhp): a quick-fork that merges hands the sessions it
        spawned to the session its wrap-up went to, because that one now
        carries the work. The move is not necessarily shallower there — a
        sibling-placed copy's children go under the origin, which is not
        their old parent's parent — so ``to`` is checked for a cycle and for
        ``spawn.max_depth``, as :meth:`reparent` checks them. Only
        the LIVE children move: the copy's record stays, and an exited child
        under it still names a record that exists.

        Returns the children moved, oldest first. The mesh edge to the new
        parent is the caller's, exactly as it is for :meth:`reparent`
        (:meth:`MeshManager.link_lineage`); this class knows nothing of meshes.
        """
        if to is not None:
            moved = self.adoptable_children(name, to)
            for child in moved:
                # A child of a live copy is no orphan, but the move is the
                # same re-drawing :meth:`reparent` does, so it clears the
                # mark the same way (claunch-ikiys).
                self._sessions[child].sdef = replace(
                    self._sessions[child].sdef, parent=to, orphan_of=None
                )
            if moved:
                self._tree_changed()
            return moved
        session = self._sessions.get(name)
        above = session.sdef.parent if session else None
        if above not in self._sessions or above == name:
            above = None
        moved = self.children(name)
        for child in moved:
            target = self._sessions[child]
            target.sdef = replace(
                target.sdef, parent=above, orphan_of=None if above else name)
        if moved:
            self._tree_changed()
        return moved

    def remove(
        self, name: str, *, children: str = "escalate"
    ) -> Tuple[AnySession, List[str]]:
        """Drop one exited session's record — the per-session half of
        :meth:`clear`.

        A running session is refused outright: forgetting is not how anything
        ends, and a route that reached for this on a live session has the
        verbs confused. The mesh guard is the caller's, for the reason
        :meth:`clear` spells out — this class knows nothing of meshes.

        ``children`` decides what happens to the subtree below ``name``, and
        the two answers are the two things an operator can mean:

        * ``escalate`` (default) — the children move up to ``name``'s own
          parent (:meth:`escalate_children`) and keep running. This is the
          answer that loses nothing.
        * ``remove`` — every descendant's record is dropped along with it.
          Refused, with nothing dropped, if any of them is still running:
          the same rule as ``name`` itself, applied to the whole subtree, so
          a cascade cannot become an accidental mass end-of-session.

        Returns the removed record and the names of the sessions the choice
        touched: the children promoted, or the descendants dropped.
        """
        if children not in ("escalate", "remove"):
            raise ManagerError(
                f"unknown children policy {children!r} — 'escalate' (move them "
                "up to the removed session's own parent) or 'remove' (drop "
                "their records too)"
            )
        session = self.get(name)
        if not session.exited:
            raise ManagerError(
                f"session {name!r} is still running — kill it first"
            )
        # Forgetting a held record is its real ending: settle what it owed.
        self.unhold(name)
        self.settle_pause(name)
        self._end_detached_runs(name, reason="session remove")
        dropped: List[AnySession] = []
        if children == "remove":
            below = self.descendants(name)
            running = [n for n in below if not self._sessions[n].exited]
            if running:
                raise ManagerError(
                    f"{name!r} has {len(running)} running session(s) under it "
                    f"({', '.join(running)}) — kill them first, or remove "
                    f"{name!r} on its own and let them move up to its parent"
                )
            for child in below:
                dropped.append(self._sessions.pop(child))
                line_sync.forget(child)
            self.progress.forget(below)
            briefing.forget(below)
            touched = below
        else:
            touched = self.escalate_children(name)
        del self._sessions[name]
        # The shared session line lives beside the record, not in it; a name
        # created again later must not open on the deleted session's line.
        line_sync.forget(name)
        # Same for the progress it published, and its briefing.
        self.progress.forget([name])
        briefing.forget([name])
        # Removing the last record leaves the set empty on purpose, so let this
        # one persist prune the store to empty past the empty-snapshot guard.
        self._allow_empty_persist = True
        self.persist()
        for gone in [session, *dropped]:
            self._run_filed_hooks(gone, "removed")
        return session, touched

    def set_keep_alive(self, name: str, on: bool) -> AnySession:
        """Set (or clear) a session's keep-alive flag.

        The flag is read by the run-event clock right beside its kill: a
        finished one-shot run whose driving session carries it gets the
        durable ending record but not the termination — a user asked for that
        session's context to stay. The session itself sets it on a user's
        "don't close me", and the operator clears it when that ends.

        Clearing it leaves ``keep_alive_granted`` alone (claunch-rbl1f): that
        marker is the history of the daemon's one-time grant, not the state of
        the flag, so a flag somebody turns off stays off.
        """
        session = self.get(name)
        session.sdef = replace(session.sdef, keep_alive=bool(on))
        self.persist()
        return session

    def set_window_keepwarm(self, name: str, on: Optional[bool]) -> AnySession:
        """Set a session's window keep-warm (claunch-uz50d).

        ``None`` returns it to the template/profile default
        (``CLAUNCH_WINDOW_KEEPWARM``). Read live by the keep-warm clock, so
        no restart.
        """
        session = self.get(name)
        session.sdef = replace(
            session.sdef, window_keepwarm=None if on is None else bool(on)
        )
        self.persist()
        return session

    def set_keepwarm_timer(self, name: str, until: Optional[float]) -> AnySession:
        """Set (or, with ``None``, clear) a session's keep timer end."""
        session = self.get(name)
        session.sdef = replace(
            session.sdef, keepwarm_until=None if until is None else float(until)
        )
        self.persist()
        return session

    def set_keep_alive_granted(self, name: str, on: bool) -> AnySession:
        """Record (or clear) that the daemon granted this session keep-alive.

        ``keep_alive`` is the flag as it stands now and may be turned off by
        the user or the session itself; this marker is the history of the
        grant (claunch-rbl1f). The operator keep-alive pass reads it so that a
        session is granted exactly once: with the marker set it never touches
        the flag again, which is what lets a cleared flag stay cleared across
        passes and daemon restarts.
        """
        session = self.get(name)
        session.sdef = replace(session.sdef, keep_alive_granted=bool(on))
        self.persist()
        return session

    def set_provider_warning_ignored(self, name: str, on: bool) -> AnySession:
        """Record (or clear) a session's dismissal of the provider warning.

        The warning asks the operator to consider running a claude-harness
        session on yolo mode when its provider is not Anthropic's own. "Ignore"
        is a per-session answer, so it belongs to the definition rather than to
        a browser: it survives a reload, a daemon restart and a respawn, and a
        record that never carried it keeps showing the warning.
        """
        session = self.get(name)
        session.sdef = replace(session.sdef, provider_warning_ignored=bool(on))
        self.persist()
        return session

    @staticmethod
    def _record_location(sdef: SessionDef) -> SessionDef:
        """A new session's location and tree ownership (claunch-fnu6g A).

        The location is the checkout it is created in, or the worktree a
        spawn cut for it (``spawn.make_worktree`` leaves that record on the
        definition). A session that is not a quick-fork and stands in a linked
        worktree nobody owns becomes its owner; one owned by another session
        stays that session's (taking a tree over is a person's). Never raises:
        a record that cannot be written leaves the session without one, and
        the default rule reads that as read-only."""
        try:
            loc = sdef.location
            if not loc and sdef.cwd:
                loc = tree_access.location(sdef.cwd, tree_access.SOURCE_CREATED)
                sdef = replace(sdef, location=loc)
            if loc and not sdef.quick_fork_of:
                tree_access.record_owner(
                    loc["path"], sdef.name,
                    source=loc.get("source") or tree_access.SOURCE_CREATED,
                    base_branch=loc.get("base_branch") or "",
                    base_commit=loc.get("base_commit") or "")
        except Exception:  # a record must never stop a session from starting
            log.warning("location record for %r failed", sdef.name, exc_info=True)
        return sdef

    def set_location(self, name: str, loc: Dict[str, str]) -> AnySession:
        """Record ``name``'s location (the deploy backfill)."""
        session = self.get(name)
        session.sdef = replace(session.sdef, location=dict(loc))
        self.persist()
        return session

    def set_access(self, name: str, value: Optional[str], *, by: str) -> AnySession:
        """A person's ro/rw for ``name``; ``None`` returns it to the default
        rule. The API lets only a dashboard login call this (claunch-fnu6g B)."""
        if value is not None and value not in tree_access.ACCESS_VALUES:
            raise ManagerError(f"access must be one of {', '.join(tree_access.ACCESS_VALUES)}")
        session = self.get(name)
        record = ({"value": value, "by": by, "at": tree_access._now()}
                  if value is not None else None)
        session.sdef = replace(session.sdef, access=record)
        self.persist()
        return session

    def set_self_merge_allowed(self, name: str, on: bool, *, actor: str = "") -> AnySession:
        """Set (or clear) whether a quick-fork may merge on its own.

        Only a quick-fork carries the flag, and the fork itself may not set
        it: the flag stands in for the operator's merge press (see
        :mod:`claude_launcher.daemon.handoff`).
        """
        session = self.get(name)
        if not session.sdef.quick_fork_of:
            raise ManagerError(
                f"session {name!r} is not a quick-fork: only a quick-fork's merge "
                "waits for the operator, so there is nothing to allow"
            )
        if actor and actor == name:
            raise ManagerError(
                f"session {name!r} cannot allow its own merge: that is the "
                "operator's choice, made from the web UI"
            )
        session.sdef = replace(session.sdef, self_merge_allowed=bool(on))
        self.persist()
        return session

    def set_observe_pin(self, name: str, on: bool) -> AnySession:
        """Set (or clear) whether the observer's pinned-only scope covers this.

        Written to the definition rather than to the observer's own settings
        because two views read the same value — the observer card and the
        session rail — and the rail's poll is the session list (see
        :attr:`SessionDef.observe_pin`). The observer reads it live from the
        session it is already iterating, so flipping it takes effect on the
        next pass with no wake: a session that just left the scope is skipped,
        and one that just entered it is observed on the loop's own schedule.
        """
        session = self.get(name)
        session.sdef = replace(session.sdef, observe_pin=bool(on))
        self.persist()
        return session

    def set_auto_key_switch(self, name: str, on: bool) -> AnySession:
        """Set (or clear) this session's permission to be switched on a limit.

        A definition edit, not a restart (:meth:`set_key` is the restart
        path): the answer only says what the daemon may do *next* time a
        usage limit appears, so changing it now costs nothing and changes
        nothing about the running process. The clock reads it off the live
        session each pass (:mod:`daemon.key_switch`), so the switch applies
        without anything else being woken.
        """
        session = self.get(name)
        session.sdef = replace(session.sdef, auto_key_switch=bool(on))
        self.persist()
        return session

    def set_note(self, name: str, note: str) -> AnySession:
        """Set (or, with an empty value, clear) a session's user note.

        The note is the *person's* annotation on a terminal, so it is written
        straight to the definition and persisted there; nothing reads it back
        into the session itself (see :attr:`SessionDef.note`). An empty or
        whitespace-only value clears it, which is what makes the same call the
        editor's save and its "remove" — the field is either there or absent,
        and there is no empty-string note to render.
        """
        session = self.get(name)
        text = str(note or "").strip()
        if len(text) > MAX_NOTE:
            raise ValueError(f"a note is at most {MAX_NOTE} characters")
        session.sdef = replace(session.sdef, note=text or None)
        self.persist()
        return session

    def set_reminder_note(self, name: str, note: str) -> AnySession:
        """Set (or, with an empty value, clear) a session's temporary
        instructions (:attr:`SessionDef.reminder_note`).

        The same shape as :meth:`set_note` -- trimmed, capped at
        :data:`MAX_NOTE`, empty clears -- but refused on an exited session:
        this text exists to be delivered, and an exited session receives no
        reminder.
        """
        session = self.get(name)
        if getattr(session, "exited", False):
            raise ValueError(f"session {name!r} has exited")
        text = str(note or "").strip()
        if len(text) > MAX_NOTE:
            raise ValueError(
                f"temporary instructions are at most {MAX_NOTE} characters"
            )
        session.sdef = replace(session.sdef, reminder_note=text or None)
        self.persist()
        return session

    def set_cflow_declined(
        self, name: str, *, workflow: str = "", reason: str = "", by: str = ""
    ) -> AnySession:
        """Record that this session's user declined a cflow run for it
        (:attr:`SessionDef.cflow_declined`). Recording again replaces the
        earlier answer; :meth:`clear_cflow_declined` withdraws it."""
        session = self.get(name)
        record = {
            "workflow": str(workflow or "").strip(),
            "reason": str(reason or "").strip()[:MAX_NOTE],
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "by": str(by or "").strip(),
        }
        session.sdef = replace(session.sdef, cflow_declined=record)
        self.persist()
        return session

    def clear_cflow_declined(self, name: str) -> AnySession:
        """Withdraw a recorded refusal -- the user changed their mind. Not
        called on a run start: the session is told to run ``claunch cflow
        decline --clear`` before it starts one."""
        session = self.get(name)
        if session.sdef.cflow_declined is not None:
            session.sdef = replace(session.sdef, cflow_declined=None)
            self.persist()
        return session

    def set_model(self, name: str, model: str) -> AnySession:
        """Set the model the session's *next* launch will be started on.

        The running program is not touched -- a harness picks its model at
        startup, so this takes effect at the next restore or respawn, the same
        way the creation-time choice did.

        :meth:`reconcile_models` covers the ordinary case on its own by
        following what the harness answers on. This is the lever for what it
        cannot follow: a session that has not taken a turn yet (no reading to
        read), a model id the registry does not map, and a deliberate "bring
        it back on something else next time".

        The choice is checked against the harness's declared models, so an
        unknown one is refused here rather than at the relaunch that would
        otherwise fail long after the person typed it. An empty value clears
        the choice, which puts the session back on the harness default.
        """
        session = self.get(name)
        sdef = session.sdef
        chosen = str(model or "").strip()
        if chosen:
            entry = harness_registry.get(sdef.harness)
            if entry is not None and entry.provider_adapter == dsh_provider.ADAPTER:
                # dsh model choices are the provider table's role words, so
                # the vocabulary follows the session's provider, not a fixed
                # list on the harness declaration.
                roles = dsh_provider.roles_for_session(sdef)
                if not roles:
                    raise harness_mod.HarnessError(
                        f"harness {sdef.harness!r} has no provider model roles "
                        f"for profile {sdef.profile!r}"
                    )
                if chosen not in roles:
                    raise harness_mod.HarnessError(
                        f"unknown model {chosen!r} for harness {sdef.harness!r} "
                        f"(known: {', '.join(roles)})"
                    )
            elif entry is None or not entry.models:
                raise harness_mod.HarnessError(
                    f"harness {sdef.harness!r} does not declare selectable models"
                )
            elif chosen not in entry.models:
                raise harness_mod.HarnessError(
                    f"unknown model {chosen!r} for harness {sdef.harness!r} "
                    f"(known: {', '.join(entry.models)})"
                )
            if harness_mod.steers_model(sdef.args):
                raise harness_mod.HarnessError(
                    "this session's extra args already select a model; the "
                    "saved choice would not win"
                )
        # A model change is a session-definition edit: the next launch
        # re-resolves and captures a fresh settings snapshot.
        session.sdef = replace(sdef, model=chosen or None, settings_snapshot=None)
        # A person naming the model outranks what the last reading said, so
        # the unmapped-id note it may have left stops being the open question.
        session.unmapped_model_id = None
        self.persist()
        return session

    def clear(
        self, *, logs: bool = False, keep: Iterable[str] = ()
    ) -> List[str]:
        """Drop the record of every session that is no longer running.

        Running sessions are untouched. This is the *only* thing that makes a
        session unresumable, which is why the daemon never does it on its own —
        it happens when a human asks (``claunch clear-sessions``, or the web
        UI's clear button). ``logs`` also deletes their session directories —
        captured output, scratch and uploads, the same clean :meth:`archive`
        performs.

        Neither answer frees a name: session numbers come from a counter that
        only moves forward (:mod:`session_seq`), so a cleared session's ``sN``
        is never handed out again.

        ``keep`` spares named records. The caller decides what goes in it: the
        manager knows nothing of meshes, and a record a mesh row still names is
        one whose deletion strands that row (see ``_mesh_holds`` in the API,
        the only caller that passes this).

        Children are escalated exactly as they are by :meth:`remove` — a live
        session whose exited parent is cleared here would otherwise be left
        naming a record nobody can respawn. The drop list is walked
        ancestors-first (shallowest depth first, measured before anything is
        deleted) so a chain of cleared records passes its live grandchildren
        all the way up to the first session that survives the clear.

        A pinned hold's kept blocks are settled here too (claunch-aojyf.1.1).
        They live in the session's journal, which is a file: dropping the
        record alone would leave them queued for whatever session next holds
        that name, and a hand-given name may be reused (see :meth:`_reserve`).
        The other two ways a held record goes away reach :meth:`unhold`, which
        settles them; this one deletes the record directly and did not.
        ``logs`` deletes the session directory, which takes the journal with
        it.
        """
        spared = set(keep)
        names = [
            name
            for name, s in self._sessions.items()
            if s.exited and name not in spared
        ]
        for name in sorted(names, key=self.depth):
            self.escalate_children(name)
        self.progress.forget(names)
        briefing.forget(names)
        for name in names:
            del self._sessions[name]
            line_sync.forget(name)
            if logs:
                self._take_session_tree(name, paths.session_dir(name), "clear --logs")
            else:
                thread_notices.drop(name)
        # A clear that drops every exited record legitimately empties the set;
        # let this persist prune the store to empty past the empty-snapshot
        # guard, which otherwise keeps an unasked-for empty write from erasing.
        self._allow_empty_persist = True
        self.persist()
        return names

    def respawn(self, name: str) -> Session:
        """Relaunch an exited session under its original definition.

        Restore semantics apply: conversation-aware harnesses come back with
        the conversation id pinned at creation (Claude) or discovered just
        after it (Codex), so quitting the program by accident is recoverable
        — same conversation, same session name. Works just as well on a record
        that outlived the daemon that spawned it.
        """
        session = self._respawn_take(name)
        try:
            relaunched = self.create(**self._respawn_args(session))
        except Exception:
            self._sessions[name] = session  # keep the exited record on failure
            raise
        return self._respawned(session, relaunched)

    async def respawn_async(self, name: str) -> Session:
        """:meth:`respawn` with the process spawn off the event loop."""
        session = self._respawn_take(name)
        try:
            relaunched = await self.create_async(**self._respawn_args(session))
        except Exception:
            self._sessions[name] = session  # keep the exited record on failure
            raise
        return self._respawned(session, relaunched)

    def host_ended(self) -> List[str]:
        """The records waiting for :meth:`relaunch_host_ended`, in creation
        order (a parent before the sessions it spawned, as at boot)."""
        return [
            s.sdef.name for s in self._sessions.values()
            if s.exited and not s.archived_at and self._ended_with_host(s)
        ]

    def bound_to_host(self, client) -> List[str]:
        """Live sessions whose terminal is still a handle of ``client`` --
        the host connection whose loss is being handled. Their exits are on
        the way; :meth:`relaunch_host_ended` waits for them first."""
        return [
            s.sdef.name for s in self._sessions.values()
            if not s.exited and getattr(getattr(s, "pty", None), "_client", None) is client
        ]

    async def relaunch_host_ended(self) -> "HostRelaunch":
        """Bring back every session the PTY host took down with it
        (claunch-hor3b.1), through the same judgement the next boot's
        :meth:`restore_all` makes of it (:meth:`_restore_entry`): only a
        ``restore`` definition comes back (:meth:`_ended_with_host`), a
        resumable one is filed *delayed* for a restore queue when
        ``restore_stagger`` is set, the rest relaunch now with their
        conversation, and each lands on :attr:`resumed_busy` /
        :attr:`resumed_idle` / :attr:`resumed_blank` as at boot.

        Those lists and :attr:`restore_queue` belong to the boot's nudge and
        queue, which have run by now; the returned :class:`HostRelaunch`
        carries this pass's share of them, for the caller to start its own.
        A relaunch that raises leaves the record *failed*, as a delayed
        record whose wake raised is (:meth:`fail_delayed`)."""
        out = HostRelaunch()
        for name in self.host_ended():
            if self.shutting_down:
                break
            session = self._sessions.get(name)
            if session is None or not session.exited or not self._ended_with_host(session):
                continue
            if self._outlived_host(session):
                # Its terminal is gone but its program is not (the host was
                # killed and the child did not take the hangup). Relaunching
                # would run the conversation twice; it is left an exited
                # record a person respawns once the orphan is dealt with,
                # as restore_all leaves one stranded in an unreachable host.
                session.ended_by_host = False
                log.warning(
                    "session %r outlived the PTY host (pid %s still running); "
                    "not relaunching it", name, session.pid,
                )
                self.events.record(
                    session, "restore",
                    "PTY host 종료 뒤에도 프로세스가 실행 중이라 재실행하지 않음",
                    pid=session.pid,
                )
                self.persist()
                out.running.append(name)
                continue
            entry = self._registry_entry(session)
            queued, blanked = len(self.restore_queue), len(self.resumed_blank)
            del self._sessions[name]
            failed: List[str] = []
            self._restore_entry(entry, {}, None, None, failed, why="PTY host 종료")
            if name not in self._sessions:
                # _restore_entry left nothing in its place (the record would
                # not parse back into a definition): the one taken off goes
                # back, or the record would be gone from the list and, at
                # the next persist, from disk (claunch-hor3b.2).
                self._sessions[name] = session
                failed.append(name)
            if failed:
                self._host_relaunch_failed(name)
                out.failed.append(name)
            elif name in self.restore_queue[queued:]:
                out.delayed.append(name)
            else:
                out.relaunched.append(name)
            if name not in failed:
                if entry.get("was_busy"):
                    out.busy.append(name)
                    self._note_restored_turns(name, entry)
                else:
                    out.idle[name] = entry.get("last_output_at")
                    out.idle_work[name] = self._note_restored_turns(name, entry)
                if name in self.resumed_blank[blanked:]:
                    out.blank.append(name)
            # As restore_all_async does: the loop answers between records.
            await asyncio.sleep(0)
        if out.relaunched or out.delayed or out.failed or out.running:
            log.warning(
                "after the PTY host ended: relaunched %d, delayed %d, failed %d, "
                "still running %d (%s)",
                len(out.relaunched), len(out.delayed), len(out.failed), len(out.running),
                ", ".join(out.relaunched + out.delayed + out.failed + out.running),
            )
        return out

    def outlived_host(self) -> List[str]:
        """The :meth:`host_ended` records whose program is still running."""
        return [n for n in self.host_ended() if self._outlived_host(self._sessions[n])]

    @staticmethod
    def _outlived_host(session: AnySession) -> bool:
        from .window import pid_alive

        pid = getattr(session, "pid", None)
        return bool(pid) and pid_alive(int(pid))

    def _host_relaunch_failed(self, name: str) -> None:
        """A record :meth:`relaunch_host_ended` could not bring back.
        :meth:`_restore_entry` retired it as a plain exit owed a boot sweep;
        mid-run nobody collects that, so it is filed failed now and its
        exit hooks run as a failure's do (the board sweep waits for the
        person settling it)."""
        dead = self._sessions[name]
        if dead in self._retired_for_sweep:
            self._retired_for_sweep.remove(dead)
        dead.failed_at = _now_iso()
        self.note_state(dead)             # exited -> failed (claunch-tyuio)
        self.events.record(dead, "fail", "PTY host 종료 뒤 세션 복원 실패")
        self.persist()
        self._run_exit_hooks(dead)

    def _respawn_take(self, name: str) -> AnySession:
        session = self.get(name)
        if not session.exited:
            raise ManagerError(
                f"session {name!r} is still running (attach to it, or kill it first)"
            )
        del self._sessions[name]
        return session

    @staticmethod
    def _respawn_args(session: AnySession) -> dict:
        return dict(
            sdef=session.sdef,
            restoring=True,
            created_at=session.created_at,
            last_visited_at=session.last_visited_at,
            last_input_at=session.last_input_at,
            delivery_hold=session.delivery_held(),
        )

    def _respawned(self, session: AnySession, relaunched: Session) -> Session:
        # A person asked for this incarnation, by name, right now -- unlike
        # restore_all's unattended relaunch after a daemon restart. See
        # Session.resumed_by_human for what this buys the session.
        relaunched.resumed_by_human = True
        relaunched.resumed_at = time.time()
        action = "resume" if session.paused_at else "respawn"
        # What kind of comeback this is, for the hooks below: a held wake
        # is the same work continuing, not a restart (child_restart).
        relaunched.relaunch_kind = ("delayed" if getattr(session, "delayed_at", None)
                                    else "held" if getattr(session, "held_at", None)
                                    else action)
        if getattr(session, "delayed_at", None):
            self.events.record(relaunched, "resume", "대기 중이던 세션 복원")
        elif getattr(session, "held_at", None):
            self.events.record(relaunched, "wake", "hold된 세션 복귀")
        else:
            self.events.record(relaunched, action,
                               "일시 중지된 세션 재개" if action == "resume" else "세션 재실행")
        for hook in list(self.respawn_hooks):
            try:
                hook(relaunched)
            except Exception:  # noqa: BLE001 -- one hook must not silence the next
                log.exception("respawn hook %r failed for %r", hook, relaunched.sdef.name)
        return relaunched

    def archive(self, name: str, *, reason: Optional[str] = None,
                persist: bool = True) -> AnySession:
        """Move an exited record out of the working fleet while retaining it.

        The definition, conversation id and lineage remain in place, so
        archive is reversible through :meth:`respawn`. Repeating the
        operation is idempotent and preserves the original archive time.

        Filing a record is also the clean that ``clear-sessions --logs``
        performs (claunch-i0vje.2): the session directory -- captured output,
        scratch, uploads -- is removed and only the record stays. Doing it
        here rather than in a route is what makes every way of filing take
        it: a person's archive, :meth:`stop_and_archive`, and the clock in
        :mod:`.auto_archive` all reach this method. :meth:`respawn` recreates
        the directory (``Session.__init__``) and starts a fresh output log,
        so resume still works; what the deleted directory held does not come
        back. The removal is retried by a later archive of the same record --
        a file still open on Windows, or a record filed before this rule
        existed, leaves the rest to be taken then.

        This is the filing half alone, so it refuses a session that is still
        running: a record written as archived while its program runs would
        describe something that is not true yet. :meth:`stop_and_archive` is
        the verb for a live session, and every operator route reaches for
        that one — this one is what the bulk "archive the exited ones" pass
        calls, where the refusal is the selection working.

        ``reason`` lands on the archive event (``auto-archive`` for the
        clock in :mod:`.auto_archive`), so the history tells it apart from a
        person's archive.
        """
        session = self.get(name)
        if not session.exited:
            raise ManagerError(
                f"session {name!r} is still running — "
                "archive it with stop_and_archive, which ends it first"
            )
        # Filing a held record away is its real ending: settle what it owed.
        self.unhold(name)
        self.settle_pause(name)
        if name not in self.__dict__.get("_refiling", ()):
            # Once only: a run that would not end leaves its files for a
            # later archive, as an open file always has.
            self._end_detached_runs(name, reason="session archive",
                                    then=lambda: self._refile(name))
        first_filing = not session.archived_at
        if first_filing:
            session.archived_at = datetime.now(timezone.utc).isoformat(
                timespec="seconds"
            )
            self.note_state(session)      # exited -> archived (claunch-tyuio)
            # The bulk sweep files several records per tick and writes the
            # registry once for the lot (``persist=False``); a caller that
            # files one record keeps the synchronous write here
            # (claunch-0ephi.17: a whole-fleet pass per filing was the
            # 3.819 s stall under ``auto_archive.sweep_once``).
            if persist:
                self.persist()
        # The clean rides on the filing itself (claunch-i0vje.2). It runs on
        # every call, not only the first: a second archive takes what an open
        # file or an older daemon left behind, and doing it here is what makes
        # stop_and_archive and the auto archive clock clean on the same terms.
        # On the daemon's loop the tree is moved aside and deleted on a worker
        # thread (claunch-4p0st.1.1.1, :func:`_take_session_dir`).
        taken = paths.session_dir(name)
        # A registered worktree in the tree (a scope checkout under scratch)
        # is taken through worktree_remove first, where it lies: moving the
        # tree aside would part it from its git registration
        # (claunch-t9ska.17), and a nested git clone with work the tree may
        # not take keeps the directory whole (claunch-t9ska.19). The bounded
        # looks are what the loop can afford.
        if tree_delete.exists(taken) and (tree_delete.may_hold_worktree(taken)
                                          or tree_delete.may_hold_clone(taken)):
            cleaned = self._archive_with_worktrees(name, taken)
        else:
            cleaned = _take_session_dir(name, taken)
        if cleaned is False:
            log.warning(
                "archive of %s left part of %s in place (kept, or an open file or "
                "permissions); a later archive tries again", name, taken,
            )
        if first_filing:
            self.events.record(session, "archive", "세션 보관",
                               cleaned=cleaned,
                               **({"reason": reason} if reason else {}))
            self._run_filed_hooks(session, "archived")
        return session

    def _take_session_tree(self, name: str, taken: Path, how: str) -> bool:
        """Remove ``taken`` where it lies, its registered worktrees first
        (:func:`tree_delete.remove_worktrees`); a worktree or nested git
        clone that stays keeps the whole directory, reported. Returns
        whether it is gone."""
        if not tree_delete.exists(taken):
            return True
        kept = tree_delete.remove_worktrees(taken, name)
        if kept:
            self._report_kept_tree(name, how, kept)
            return False
        # The read-only look first, as on the loop path: a tree whose clones
        # keep it stays whole (its notice mark among the files).
        clones = tree_delete.kept_clones(taken)
        if clones:
            self._report_kept_tree(name, how, clones)
            return False
        done = tree_delete.remove_tree(taken, what=how)
        clones = done.get("kept_clones") or []
        if clones:
            self._report_kept_tree(name, how, clones)
            return False
        return not tree_delete.exists(taken)

    def _archive_with_worktrees(self, name: str, taken: Path):
        """Archive's clean of a tree that may hold a worktree: the worktrees
        go through ``worktree_remove`` on a worker thread (a git status each),
        then -- back on the loop, the session still filed -- the tree moves
        aside as any other (:func:`_take_session_dir`). A kept worktree keeps
        the directory, reported; a later archive tries again. Returns
        ``"deferred"`` on a running loop, else whether the tree is gone."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return self._take_session_tree(name, taken, "archive")
        record = self._sessions.get(name)

        def still_filed() -> bool:
            current = self._sessions.get(name)
            return current is record and bool(getattr(current, "archived_at", None))

        def job() -> tuple:
            # Asked again here: a respawn between the filing and this thread
            # owns the directory now, worktrees included.
            if not still_filed():
                return [], []
            kept = tree_delete.remove_worktrees(taken, name)
            if kept:
                return kept, []
            # Nested git clones with work the tree may not take (t9ska.19):
            # the directory stays whole, reported, as for a kept worktree.
            return [], tree_delete.kept_clones(taken)

        def finish(fut) -> None:
            try:
                kept, clones = fut.result()
            except Exception:  # noqa: BLE001 -- the tree stays, as a refused rename
                log.exception("archive of %s: taking its worktrees failed", name)
                return
            if kept or clones:
                self._report_kept_tree(name, "archive", kept + clones)
                return
            if not still_filed():
                log.info("archive of %s: the session came back; its directory stays", name)
                return
            if not _take_session_dir(name, taken):
                log.warning("archive of %s left part of %s in place; a later archive "
                            "tries again", name, taken)

        fut = loop.run_in_executor(None, job)
        fut.add_done_callback(finish)
        return "deferred"

    def _report_kept_tree(self, name: str, how: str, kept: list) -> None:
        """Log, record and hand to :attr:`kept_tree_hooks` the worktrees and
        nested git clones that kept ``name``'s directory in place."""
        log.warning("%s of %s: %d item(s) stayed, the session directory with them: %s",
                    how, name, len(kept), [(r["path"], r["code"]) for r in kept[:5]])
        session = self._sessions.get(name)
        if session is not None:
            self.events.record(session, "session_tree_kept",
                               "세션 디렉터리에 남은 항목", how=how, kept=kept)
        # One notice per set of kept paths: the directory stays with them, so
        # the mark beside it makes a second archive of the same tree quiet.
        if not tree_delete.first_notice(paths.session_dir(name), kept):
            return
        for hook in list(self.kept_tree_hooks):
            try:
                hook(name, how, kept)
            except Exception:  # noqa: BLE001 - a hook never breaks the verb
                log.exception("kept-tree hook %r failed for %s", hook, name)

    def _run_filed_hooks(self, session: AnySession, how: str) -> None:
        for hook in list(self.filed_hooks):
            try:
                hook(session, how)
            except Exception:  # noqa: BLE001 - a hook never breaks the verb
                log.exception("filed hook %r failed for %s", hook, session.sdef.name)

    async def stop_and_archive(
        self, name: str, *, force: bool = False, by: Optional[dict] = None
    ) -> AnySession:
        """Archive a session whatever state it is in, ending it first if it
        is still running.

        :meth:`archive` files a record that has already ended, so archiving a
        live session used to be three operator steps: kill it, wait for the
        exit to land, archive it. The middle step is the one that does not
        work by hand — :meth:`Session.kill` only signals the child, and the
        record turns ``exited`` later, when the reader task sees EOF, so an
        archive pressed straight after a kill finds the session still running
        and is refused. That is the whole reason archive read as unavailable
        on a live session, and it is why this is one verb rather than a note
        in the documentation telling the operator to try again in a moment.

        The stop is :meth:`Session.shutdown`, the same primitive
        :meth:`redefine` stops a session with: it terminates the child, waits
        for the exit to land, escalates to SIGKILL, and marks the record
        itself if even that is ignored. So the call returns with the session
        actually ended and the archive time written in the same breath.
        ``force`` goes straight to the escalation instead of waiting out the
        grace period.

        The board wind-down is not consulted here, and that is deliberate: it
        belongs to the kill route, where a first press means "let it settle
        its issues, then stop". A session on its way to the archive has no
        turn left to settle anything in, so asking for one would leave the
        operator waiting for a reply to a request that has already been
        answered. Its issues are released by the exit path's own sweep,
        exactly as they are for any other ending.
        """
        session = self.get(name)
        if not session.exited:
            self.events.record(
                session, "kill", "보관을 위한 세션 종료",
                force=force, reason="archive", **_known(by=by),
            )
            actors.note(session, actors.with_reason(by, "archive"))
            await session.shutdown(grace=0.0 if force else 5.0)
            self.persist()
        return self.archive(name)

    async def redefine(self, name: str, **changes) -> Session:
        """Stop a session and relaunch it under a changed definition.

        The skeleton every restart-with-changes shares: shut the session down
        (an exited one is already down), recreate it under ``replace(old,
        **changes)`` with restore semantics, and put the old record back if
        the relaunch fails — the failure mode is "stopped, still what it
        was", never half-changed. The name, the pinned conversation, the mesh
        memberships and the parent edge survive by not being touched.

        What may be *refused* is each caller's own check, done before this
        stops anything: a migrate refuses a missing directory, a reborrow an
        unknown lender. The one refusal made here is the no-op — a restart
        that would change nothing must not cost the session its process.

        A successful restart owes the session a message (claunch-nt1u0.1). The
        turn that asked for it died with the old process, and the daemon's own
        resume nudge is about a *daemon* restart, not this one; with nothing
        typed in, the harness sits on its last message and reads as stuck
        (operator, 2026-11-22). So the relaunched session is handed
        :func:`resume.session_restarted_block`, naming the settings that moved. The no-op
        refusal above is what makes this the right place: a definition that did
        not change is refused, so this branch is exactly "a setting changed".
        """
        session = self.get(name)
        old = session.sdef
        new = replace(old, **changes)
        changed = new != old
        if changed and (set(changes) & _SNAPSHOT_REFRESH_FIELDS):
            # A session-definition edit (profile, borrow, model, harness, ...)
            # re-resolves settings; env-only overrides (mcp_settings,
            # auto_compact) keep the snapshot so dropping an override returns
            # to the snapshot value, not a live template. A key that repeats
            # the current value is not an edit.
            new = replace(new, settings_snapshot=None)
        if new == old:
            raise ManagerError(
                f"session {name!r} already runs exactly that definition — "
                "nothing to restart for"
            )
        with self._restart_exit_hooks(session):
            if not session.exited:
                await session.shutdown()
            relaunched = self._recreate(name, session, new)
        self._announce_restart(relaunched, old, new)
        return relaunched

    def _announce_restart(
        self, relaunched: AnySession, old: SessionDef, new: SessionDef
    ) -> None:
        """Tell a just-restarted session that it was restarted, and how.

        Fire-and-forget: the restart has already succeeded and its caller is
        waiting on an HTTP response, so a message that cannot be typed yet must
        not turn that into an error. :meth:`Session.deliver` already waits for
        the TUI (``_await_readable``) and queues behind an open composer, which
        is the whole of what a relaunch needs — it is the same path every other
        automated delivery takes.

        Nothing is sent when the session has no terminal to read it (a dead
        restore, a session created without a PTY in a test double).
        """
        # Imported here, not at module scope: ``resume`` reaches ``rebrief``,
        # which reaches ``mesh``, which imports this module's ``AnySession``
        # back (the same cycle ``memory_guard`` is loaded around).
        from . import resume as resume_nudge

        changes = _setting_changes(old, new)
        if not changes:
            return
        block = resume_nudge.session_restarted_block(relaunched.sdef.name, changes)

        async def announce() -> None:
            try:
                delivered = await relaunched.deliver(block)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — a message must not fail a restart
                log.exception(
                    "restart notice for %r failed", relaunched.sdef.name
                )
                return
            if not delivered:
                log.info(
                    "restart notice for %r was not delivered; the session "
                    "keeps the definition change but starts no turn",
                    relaunched.sdef.name,
                )

        task = asyncio.ensure_future(announce())
        self._restart_notices.add(task)
        task.add_done_callback(self._restart_notices.discard)

    @contextmanager
    def _restart_exit_hooks(self, session: AnySession):
        """Defer permanent-exit effects until a restart's outcome is known.

        Success keeps the session's work; failure (including cancellation)
        releases it if the old process ended. An exit arriving after a failed
        shutdown is handled normally once this guard has been removed.
        """
        if id(session) in self._restarting:
            raise ManagerError(f"session {session.sdef.name!r} is already restarting")
        self._restarting[id(session)] = False
        try:
            yield
        except BaseException:
            if self._restarting.pop(id(session)):
                self._run_exit_hooks(session)
            raise
        finally:
            self._restarting.pop(id(session), None)

    def _recreate(
        self, name: str, session: AnySession, new_def: SessionDef
    ) -> Session:
        """Create over a stopped session's slot, keeping its record on failure.

        The record swap every relaunch-under-a-definition ends with: the old
        record leaves the registry for the create, and goes back — stopped,
        and honest about it — if the create fails, so a failed relaunch
        strands nothing.
        """
        del self._sessions[name]
        try:
            relaunched = self.create(
                new_def,
                restoring=True,
                created_at=session.created_at,
                last_visited_at=session.last_visited_at,
                last_input_at=session.last_input_at,
                delivery_hold=session.delivery_held(),
            )
        except Exception:
            self._sessions[name] = session  # keep the record, as it was
            self.persist()
            raise
        # A restart under a changed definition (a key switch, a borrow) is a
        # resume as far as the fault pause is concerned: the new key or
        # profile gets the grace before an old limit line pauses it again
        # (claunch-x9agn).
        relaunched.resumed_at = time.time()
        return relaunched

    # -- restart-with-changes: the two halves of who the program is ---------
    #
    # A restart on the detail panel's Restart settings changes what the
    # session *is*, and the two answers it may change are separate halves of
    # one definition: whose token it spends (borrow / --null) and which model
    # it starts on. The profile is not one of them (claunch-credy): the
    # conversation is filed under the profile's config directory, so moving
    # the profile would leave the pinned transcript behind and the session
    # would come back empty. These live here rather than inline in
    # :meth:`reborrow` so the refusals are testable one at a time.

    def _checked_model_for(self, old: SessionDef, model: Optional[str]) -> str:
        """The model a ``model`` argument means; ``""`` is the harness default.

        ``None`` is "leave it alone" — the same convention :meth:`reborrow`'s
        other halves use, and the reason an absent key in the request body
        cannot silently clear a session's model choice.

        "Leave it alone" still has to be a model the harness declares
        (claunch-k3m8i). The relaunch validates the whole definition through
        :func:`harness.normalize`, which checks the stored model too, so a
        session already holding a model its harness no longer lists cannot be
        restarted at all — and before this check the refusal came from
        ``normalize`` *after* :meth:`redefine` had stopped the session. The
        panel's new ``(current — …)`` row made that reachable by letting a
        person keep the stale value on purpose, so the check belongs here,
        with the other pre-stop checks.
        """
        if model is None:
            chosen = old.model or ""
        else:
            chosen = str(model or "").strip()
        if not chosen:
            return ""
        entry = harness_registry.get(old.harness)
        if entry is None or not entry.models:
            raise ManagerError(
                f"harness {old.harness!r} does not declare selectable models"
            )
        if chosen not in entry.models:
            if model is None:
                raise ManagerError(
                    f"session's stored model {chosen!r} is not one harness "
                    f"{old.harness!r} declares any more (known: "
                    f"{', '.join(entry.models)}) — pick one, or ask for the "
                    f"harness default, in the same restart"
                )
            raise ManagerError(
                f"unknown model {chosen!r} for harness {old.harness!r} "
                f"(known: {', '.join(entry.models)})"
            )
        if harness_mod.steers_model(old.args):
            raise ManagerError(
                "this session's extra args already select a model; the "
                "saved choice would not win"
            )
        return chosen

    async def reborrow(
        self, name: str, borrow: Optional[str], *, null_token: bool = False,
        disable_artifact_tool: Optional[bool] = None,
        model: Optional[str] = None,
    ) -> Session:
        """Restart a session on other answers to "whose token, which model".

        :meth:`migrate` for the auth half of a definition instead of the
        location half, and simpler for it: the directory does not move, so
        the conversation stays filed where it always was and there is no
        transcript to carry. The answers are the same three creation offers
        — borrow a profile's token (and provider), run on the session's own
        profile's, or run with none (``--null``) — and they are *one*
        choice, so picking any of them clears the others: a borrow set on a
        ``--null`` session turns the token back on, and a token asked back
        on a borrowed session turns the borrow off. The new choice is the
        definition's, so it holds across daemon restarts exactly like one
        made at creation. Claude's Artifact-tool setting is persisted in the
        same definition and can be changed in the same restart; the token is
        still looked up fresh at every relaunch.

        ``model`` is the other half of the same restart (claunch-nt1u0): the
        panel that changes whose token a session spends is also where a
        person changes *which model* it starts on, and doing that in one stop
        rather than two is the whole point. It may not be omitted to mean
        "clear it" — ``None`` is "leave it as it is", and an empty string is
        the harness default.

        The **profile is not one of them** (claunch-credy). A conversation is
        filed under the profile's ``CLAUDE_CONFIG_DIR``, so a restart that
        changed the profile could not find the transcript it pins: claude
        would come back on a fresh conversation (`harness.restores_blank`)
        and the session would lose everything above it. The panel therefore
        no longer offers a profile row, and this method has no ``profile``
        parameter at all — the route refuses the key, like ``harness``.

        Refused while nothing has been stopped: a harness with no shared-token
        route, a borrow paired with ``--null`` (creation's own refusal — the
        two flags answer "whose token" with opposite answers), an unknown or
        qualified lender, a model the harness does not declare, and a no-op.
        ``--null`` itself remains Claude-only.
        """
        session = self.get(name)
        old = session.sdef
        entry = harness_registry.get(old.harness)
        if entry is None:
            raise ManagerError(f"unknown harness {old.harness!r}")
        artifact_tool = (
            old.disable_artifact_tool
            if disable_artifact_tool is None else disable_artifact_tool
        )
        if artifact_tool and old.harness != harness_mod.CLAUDE_HARNESS:
            raise ManagerError(
                "the Artifact tool setting only applies to the claude harness"
            )
        new_model = self._checked_model_for(old, model)
        model_changed = new_model != (old.model or "")
        auth_changed = borrow != old.borrow or null_token != old.null_token
        artifact_changed = artifact_tool != old.disable_artifact_tool
        if auth_changed and not entry.borrowable:
            raise ManagerError(
                f"--borrow is not supported by harness {old.harness!r}; "
                "OAuth harnesses use their profile's own namespaced login"
            )
        lender = (borrow or "").strip() or None
        if lender is not None and null_token:
            raise ManagerError(
                "--null launches without any OAuth token; it cannot be "
                f"combined with --borrow {lender}"
            )
        if null_token and old.harness != harness_mod.CLAUDE_HARNESS:
            raise ManagerError(
                f"--null only applies to the claude harness, not {old.harness!r}"
            )
        if lender is not None:
            # Checked now rather than left for the relaunch to discover: a
            # typo must cost a 400, not a stopped session. (The token itself
            # is *not* required — same terms as creation, where a tokenless
            # lender simply starts unauthenticated.) The runtime is the
            # profile the relaunch will use — this restart never changes it.
            try:
                runtime = profile_mod.require_selector(old.profile or "")
                resolved, _report = borrowing.require_allowed(
                    runtime, lender, entry=entry
                )
                lender = resolved.name
            except (profile_mod.ProfileError, borrowing.BorrowError) as exc:
                raise ManagerError(str(exc)) from exc
        if not (auth_changed or artifact_changed or model_changed):
            if lender:
                raise ManagerError(
                    f"session {name!r} already borrows {lender!r}"
                )
            raise ManagerError(
                f"session {name!r} already starts with no token (--null)"
                if old.null_token
                else f"session {name!r} already runs on profile "
                     f"{old.profile!r}'s own token — nothing to clear"
            )
        # A pin names a key of the pool the old answer read; a new answer to
        # "whose token" — or another profile, which reads another pool — means
        # the pin goes with it (claunch-e48es) and the new pool's strategy picks.
        changes: Dict[str, Any] = {
            "borrow": lender,
            "null_token": null_token,
            "disable_artifact_tool": artifact_tool,
        }
        if model is not None:
            changes["model"] = new_model or None
        if auth_changed:
            changes["key_id"] = None
        relaunched = await self.redefine(name, **changes)
        if model_changed:
            self.events.record(
                relaunched, "restart-settings", "세션 모델 변경",
                previous_model=old.model, model=relaunched.sdef.model,
            )
        if auth_changed:
            details = {
                "previous": old.borrow, "current": lender,
                "previous_null": old.null_token, "null_token": null_token,
            }
            if artifact_changed:
                details.update({
                    "previous_disable_artifact_tool": old.disable_artifact_tool,
                    "disable_artifact_tool": artifact_tool,
                })
            self.events.record(
                relaunched, "borrow", "세션 인증 프로파일 변경", **details
            )
        if artifact_changed:
            self.events.record(
                relaunched, "restart-settings", "Artifact 도구 설정 변경",
                previous_disable_artifact_tool=old.disable_artifact_tool,
                disable_artifact_tool=artifact_tool,
            )
        return relaunched

    def _validate_key_pin(self, name: str, key_id: Optional[str]):
        """Check that ``key_id`` is a key (or None) this session may pin.

        Shared by :meth:`set_key` (pin and restart now) and
        :meth:`set_key_pin` (pin for the next launch without restarting), so
        both answers refuse the same things with the same message.
        """
        session = self.get(name)
        old = session.sdef
        if not old.profile:
            raise ManagerError(
                f"session {name!r} has no profile, so it reads no key pool"
            )
        try:
            prof = profile_mod.require_selector(old.borrow or old.profile)
        except profile_mod.ProfileError as exc:
            raise ManagerError(str(exc)) from exc
        if old.null_token:
            raise ManagerError(
                f"session {name!r} runs with no token (--null); there is no key "
                "to switch"
            )
        try:
            view = profile_keys.view(prof)
        except (profile_keys.KeysError, credentials.CredentialsError) as exc:
            raise ManagerError(str(exc)) from exc
        if view.get("owner") is None:
            raise ManagerError(
                f"profile {prof.name!r} holds no key pool; a session can only "
                "be pinned to a key when the profile it launches on has one"
            )
        ids = [str(item.get("id")) for item in view.get("keys") or []]
        if key_id is not None and key_id not in ids:
            raise ManagerError(
                f"no key {key_id!r} in the pool of profile {view['owner']!r} "
                f"(ids: {', '.join(ids)})"
            )
        if key_id == old.key_id:
            raise ManagerError(
                f"session {name!r} is already pinned to that key"
                if key_id
                else f"session {name!r} is not pinned to a key — nothing to clear"
            )
        return session, old, prof, view

    def set_key_pin(self, name: str, key_id: Optional[str]) -> AnySession:
        """Pin a session to one key for its next launch, without restarting.

        The definition edit of :meth:`set_key` without the relaunch: the
        running process keeps the key it was launched with, and the pin
        applies from the next launch (and every restore after it). ``None``
        clears the pin; the next launch then follows the pool's strategy.
        Nothing is stopped, so the ``key_id`` validation is the same one
        :meth:`set_key` applies.
        """
        session, old, prof, view = self._validate_key_pin(name, key_id)
        if key_id is None:
            # Clearing the pin is a launch decision, like set_key(None): a
            # restore keeps the key already in the token file, so the strategy
            # has to pick before the pin goes, or the next restore is handed the
            # key that was just pinned (and may be the spent one).
            try:
                profile_keys.select_for_launch(prof)
            except (profile_keys.KeysError, credentials.CredentialsError) as exc:
                raise ManagerError(str(exc)) from exc
        session.sdef = replace(session.sdef, key_id=key_id)
        self.persist()
        self.events.record(
            session, "key-pin", "세션 키 고정 저장",
            profile=view["owner"], previous=old.key_id, current=key_id,
        )
        return session

    async def set_key(self, name: str, key_id: Optional[str]) -> Session:
        """Restart a session pinned to one key of the pool it launches from.

        :meth:`redefine` for the key half of a definition, the way
        :meth:`reborrow` is for the auth half: the pin is written to the
        definition, so it holds across daemon restarts exactly like one made
        at creation, and the relaunch goes through the restore path — the
        same name, the same conversation (``--resume``), nothing to carry.

        ``key_id`` must be a key of the pool the session's launch actually
        reads (``profile_keys.owner`` — a child holding no token of its own
        pins a key of its nearest ancestor's pool). For a borrowing session
        that is the lender's pool, since the lender's token is what it
        authenticates with (claunch-e48es). ``None`` unpins and runs the pool's
        strategy now: this relaunch is a restore, which keeps the key already
        in the token file, so the strategy has to pick before it — otherwise
        "No pin — let the pool's strategy pick" would restart the session on
        the key it was pinned to (claunch-hego3).

        Refused while nothing has been stopped: a session with no profile, a
        ``--null`` session (no token is injected, so there is no key to
        switch), a profile chain with no pool, an unknown key, and a no-op.
        """
        session, old, prof, view = self._validate_key_pin(name, key_id)
        if key_id is None:
            # Clearing the pin is a launch decision, not a restore: the
            # relaunch below goes through the restore path, which deliberately
            # keeps the key the session was already using, so without this the
            # "No pin — let the pool's strategy pick" choice would hand the
            # session straight back to the token file's key — the key it was
            # pinned to, which may be the one that just hit its usage limit
            # (claunch-hego3). Run the strategy now; the restore keeps what it
            # writes. A failure here stops nothing: the old process is still
            # running and the pin is untouched.
            try:
                profile_keys.select_for_launch(prof)
            except (profile_keys.KeysError, credentials.CredentialsError) as exc:
                raise ManagerError(str(exc)) from exc
        relaunched = await self.redefine(name, key_id=key_id)
        self.events.record(
            relaunched, "key", "세션 키 전환",
            profile=view["owner"], previous=old.key_id, current=key_id,
        )
        return relaunched

    async def skip_permissions(self, name: str, skip: bool) -> Session:
        """Restart a session with permission prompts off — or back on.

        The third answer :meth:`redefine` restarts for, after migrate's
        where and reborrow's whose-token: whether the harness asks before it
        acts. The harness declaration supplies the argv, so the toggle is an
        args edit — appended once, or taken out — and everything else about
        the session (conversation, directory, auth) is untouched.

        Refused while nothing has been stopped: a harness without this
        capability, and a no-op. Only the declared argv group is ever
        touched — a session started with its own extra args keeps them.
        """
        session = self.get(name)
        old = session.sdef
        entry = harness_mod.harness_registry.get(old.harness)
        flags = tuple(entry.skip_permissions_args) if entry else ()
        if not flags:
            raise ManagerError(
                f"harness {old.harness!r} does not declare a skip-permissions mode"
            )
        width = len(flags)
        has = any(tuple(old.args[i:i + width]) == flags
                  for i in range(len(old.args) - width + 1))
        if has == skip:
            raise ManagerError(
                f"session {name!r} already skips permission prompts"
                if skip
                else f"session {name!r} is not skipping permission prompts "
                     "— nothing to turn back on"
            )
        if has:
            args_list = list(old.args)
            for i in range(len(args_list) - width + 1):
                if tuple(args_list[i:i + width]) == flags:
                    del args_list[i:i + width]
                    break
            args = tuple(args_list)
        else:
            args = (*old.args, *flags)
        return await self.redefine(name, args=args)

    async def runtime_mode(self, name: str, yolo: bool, sandbox: bool) -> Session:
        """Restart a session with its YOLO and Sandbox switches rewritten.

        The detail panel's pair for a harness that declares a sandbox (Codex):
        approvals and the sandbox are separate options there, and turning one
        while keeping the other needs both written at once — the skip group
        alone, appended by :meth:`skip_permissions`, would drop the packaged
        bypass default and leave the sandbox to whatever Codex defaults to.
        So the session's own args are rewritten by :func:`codex_mode.
        runtime_args`, the rule the create forms and the wizard use, and the
        session relaunches into its conversation like the other restarts.

        Refused while nothing has been stopped: a harness that declares no
        sandbox pair, and a no-op (the switches already read that way).
        """
        session = self.get(name)
        old = session.sdef
        entry = harness_mod.harness_registry.get(old.harness)
        capabilities = entry.to_dict() if entry else {}
        if not codex_mode.declares_runtime(capabilities):
            raise ManagerError(
                f"harness {old.harness!r} declares no sandbox switch"
            )
        if codex_mode.runtime_state(old.args, capabilities) == (yolo, sandbox):
            raise ManagerError(
                f"session {name!r} already runs with YOLO "
                f"{'on' if yolo else 'off'} and the sandbox "
                f"{'on' if sandbox else 'off'}"
            )
        args = tuple(codex_mode.runtime_args(
            old.args, capabilities, yolo=yolo, sandbox=sandbox
        ))
        return await self.redefine(name, args=args)

    async def auto_compact(
        self, name: str, enabled: bool, window: Optional[int], *, rng=_KEEP
    ) -> Session:
        """Restart a claude session with auto-compact switched and re-pinned.

        Claude reads both answers from its environment at launch — the
        on/off switch (``DISABLE_AUTO_COMPACT``) and the threshold
        (``CLAUDE_CODE_AUTO_COMPACT_WINDOW``) — so changing either is an edit
        of the definition's own env and a relaunch, like
        :meth:`skip_permissions` is of its args. ``window=None`` drops the
        session's pin and returns the threshold to the profile's
        ``auto_compact_at``. The env is the spawn's last layer, so the answer
        overrides the profile's and survives a daemon restart.

        Refused while nothing has been stopped: another harness (the switch
        is claude's), a window that is not a positive integer, and a no-op.
        """
        session = self.get(name)
        old = session.sdef
        if old.harness != harness_mod.CLAUDE_HARNESS:
            raise ManagerError(
                f"auto-compact is claude's switch; session {name!r} runs "
                f"{old.harness!r}"
            )
        try:
            enabled, window = auto_compact_mod.parse(
                {"enabled": enabled, "window": window}
            )
        except ValueError as exc:
            raise ManagerError(str(exc)) from exc
        env = auto_compact_mod.with_auto_compact(
            old.env, enabled=enabled, window=window
        )
        if rng is not _KEEP:
            # The session's own compaction range (claunch-iod34); None drops
            # it so the profile's range applies again.
            from .. import compact_range

            env = compact_range.with_range(env, rng)
        if env == dict(old.env):
            raise ManagerError(
                f"session {name!r} already runs with that auto-compact setting"
            )
        return await self.redefine(name, env=env)

    async def tool_search(self, name: str, value) -> Session:
        """Restart a session with its ENABLE_TOOL_SEARCH answer changed."""
        return await self.mcp_settings(name, tool_search=value)

    async def mcp_surface(self, name: str, value) -> Session:
        """Restart a session with its CLAUNCH_MCP_SURFACE answer changed."""
        return await self.mcp_settings(name, surface=value)

    async def mcp_settings(
        self,
        name: str,
        *,
        tool_search=_MCP_UNCHANGED,
        surface=_MCP_UNCHANGED,
    ) -> Session:
        """Restart a session with ENABLE_TOOL_SEARCH and/or MCP surface changed.

        Claude Code reads ``ENABLE_TOOL_SEARCH`` from its launch environment
        and the daemon's ``/mcp`` endpoint reads both that and
        ``CLAUNCH_MCP_SURFACE`` from the same session env to pick the MCP
        surface (legacy or eco). Both values live in the definition's own
        env, the last layer of the spawn env, so they override the profile's
        env and survive a daemon restart. Passing ``None`` for a setting
        drops the session's override and returns it to the profile's env /
        the default rule. A no-op or a value the launcher cannot act on is
        refused before anything stops.
        """
        from .. import mcp_surface

        session = self.get(name)
        old = session.sdef
        if old.harness != harness_mod.CLAUDE_HARNESS:
            switch = "ENABLE_TOOL_SEARCH" if surface is _MCP_UNCHANGED else (
                "CLAUNCH_MCP_SURFACE" if tool_search is _MCP_UNCHANGED
                else "MCP settings"
            )
            raise ManagerError(
                f"{switch} is claude's switch; session {name!r} runs "
                f"{old.harness!r}"
            )
        env = dict(old.env)
        if tool_search is not _MCP_UNCHANGED:
            try:
                normalized_ts = mcp_surface.normalize_tool_search(tool_search)
            except ValueError as exc:
                raise ManagerError(str(exc)) from exc
            env = mcp_surface.with_tool_search(env, value=normalized_ts)
        if surface is not _MCP_UNCHANGED:
            try:
                normalized_surface = mcp_surface.normalize_surface(surface)
            except ValueError as exc:
                raise ManagerError(str(exc)) from exc
            env = mcp_surface.with_surface(env, value=normalized_surface)
        if env == dict(old.env):
            if tool_search is not _MCP_UNCHANGED and surface is _MCP_UNCHANGED:
                which = "ENABLE_TOOL_SEARCH"
            elif surface is not _MCP_UNCHANGED and tool_search is _MCP_UNCHANGED:
                which = "CLAUNCH_MCP_SURFACE"
            else:
                which = "MCP"
            raise ManagerError(
                f"session {name!r} already runs with that {which} setting"
            )
        return await self.redefine(name, env=env)

    async def refresh_settings_snapshot(self, name: str) -> Session:
        """Explicitly re-resolve and re-capture a session's settings snapshot.

        The settings snapshot is normally frozen after the first launch and
        replaced only on creation, a session-definition edit, or this
        explicit action. The relaunch goes through the ordinary capture path,
        which saves the new snapshot before spawning and restores the old
        record if the relaunch fails.
        """
        session = self.get(name)
        old = session.sdef
        new = replace(old, settings_snapshot=None)
        with self._restart_exit_hooks(session):
            if not session.exited:
                await session.shutdown()
            relaunched = self._recreate(name, session, new)
        self._announce_restart(relaunched, old, new)
        return relaunched

    async def migrate(
        self, name: str, new_cwd: str, project: Optional[str] = None
    ) -> Tuple[Session, bool, List[str]]:
        """Move a session to another directory: stop it, carry its claude
        conversation's transcript, and relaunch it there.

        The one thing a plain kill-and-recreate cannot do. Claude keeps
        transcripts per working directory (see :mod:`claude_launcher.transcripts`),
        so a session relaunched somewhere else resumes nothing — unless its
        transcript is re-filed under the new directory first, which is exactly
        the step this method adds inside :meth:`redefine`'s stop-and-relaunch
        skeleton. Everything else about the session survives by not being
        touched: the name, the pinned conversation id, the mesh memberships
        keyed on the name, the parent edge.

        Two kinds of metadata travel with the directory change. The session's
        cflow v2 run slots (keyed ``(cwd, scope)``, see
        :mod:`claude_launcher.cflow2.store`) move to the same scope directory
        under ``new_cwd`` — left behind, the session's ``flow_*`` calls would
        resolve the run store under the new cwd and find nothing. And when
        ``project`` is given, ``sdef.project`` is re-filed under it (validated
        against the registry) — the listings read the project live from the
        definition, so nothing else here needs re-keying. A mesh *mirror* is
        the exception: its row stores the project it was filed under at join
        time, so the route that calls this (``h_session_migrate``) re-files it
        through ``MeshManager.refile_mirrors_for`` after the move. Archived
        (finished) runs and the beads board's already-minted issues stay on
        the old board; only where *new* issues mint moves, with the cwd.

        Refused while nothing has been stopped or moved: a target that is not
        a directory, a session already there, a claude session with no pinned
        conversation (its transcript cannot be identified, so moving it would
        silently lose the conversation), a profile that no longer exists, and
        a ``project`` the registry does not hold.
        A relaunch that fails afterwards puts everything back — the transcript
        returns to the old slug, moved run slots return to the old directory,
        and the record keeps its old definition — so the failure mode is
        "still where it was", not "half-moved".

        Returns the relaunched session, whether a transcript was actually
        carried (``False`` for other harnesses, and for a conversation that
        never wrote one — resuming that was already broken, and is reported
        rather than refused because the move changes nothing about it), and
        the scope names of the cflow v2 run slots that moved with it (empty
        when there was nothing to move).
        """
        session = self.get(name)
        old = session.sdef
        new_cwd = os.path.abspath(new_cwd)
        if not os.path.isdir(new_cwd):
            raise ManagerError(f"target directory does not exist: {new_cwd}")
        if os.path.normcase(new_cwd) == os.path.normcase(
            os.path.abspath(old.cwd or "")
        ):
            raise ManagerError(f"session {name!r} is already in {new_cwd}")
        new_project = old.project
        if project is not None:
            try:
                new_project = (
                    None
                    if projects.normalize(project) == projects.DEFAULT
                    else projects.require(project).name
                )
            except projects.ProjectError as exc:
                raise ManagerError(str(exc)) from exc
        config_dir = None
        if old.harness == harness_mod.CLAUDE_HARNESS:
            if not old.conversation_id:
                raise ManagerError(
                    f"session {name!r} has no pinned conversation to carry "
                    "(it was started with its own --resume/--continue/"
                    "--session-id args), so its transcript cannot be "
                    "identified and migrating would lose the conversation"
                )
            try:
                config_dir = profile_mod.require_selector(old.profile).config_dir
            except profile_mod.ProfileError as exc:
                raise ManagerError(str(exc)) from exc
        with self._restart_exit_hooks(session):
            if not session.exited:
                await session.shutdown()
            moved = None
            if config_dir is not None:
                moved = transcripts.relocate(
                    config_dir, old.conversation_id, old.cwd, new_cwd
                )
            moved_slots: List[str] = []
            try:
                moved_slots = slot_relocate.move_slots(old.cwd, new_cwd, name)
                relaunched = self._recreate(
                    name, session, replace(
                        old, cwd=new_cwd, project=new_project,
                        location=tree_access.location(new_cwd, tree_access.SOURCE_MIGRATE))
                )
            except Exception:
                if moved_slots:
                    # the slots go back with the transcript
                    slot_relocate.move_slots(new_cwd, old.cwd, name)
                if moved is not None:
                    # Restore the transcript alongside the old definition.
                    transcripts.relocate(
                        config_dir, old.conversation_id, new_cwd, old.cwd
                    )
                raise
        self.events.record(relaunched, "worktree", "세션 작업 디렉터리 이동",
                           previous=old.cwd, current=new_cwd,
                           transcript_moved=moved is not None,
                           slots_moved=moved_slots,
                           project=old.project if new_project != old.project else None)
        return relaunched, moved is not None, list(moved_slots)

    async def shutdown_all(self, mode: str = "stop", *, reason: str = "stop") -> None:
        """End every live session, the daemon going down.

        ``mode`` is the restart mode (claunch-xnnct.1): ``"keep"`` lets go of
        the sessions that run in the PTY host and leaves them running for
        the next daemon to adopt (:meth:`restore_all`), ending only the ones
        on a local PTY; ``"full"`` and ``"stop"`` end them all, as without a
        host. The host process itself is the caller's to close or shut down.

        ``reason`` (``"restart"`` or ``"stop"``) is what the sessions this
        ends are filed as having been ended for: their ``ended_by`` is the
        daemon with that reason. A session the next boot restores starts a
        new incarnation and does not show it; one it does not restore (a
        ``--no-restore`` session, a relaunch that failed) keeps it, and so
        says who ended it (claunch-5aysr.1).
        """
        self.shutting_down = True  # these exits are the daemon's, not the sessions'
        # A restart notice still being typed is for a session this shutdown is
        # about to end; let it go rather than leave the task holding a dead
        # PTY. (None of them is awaited: the shutdown budget belongs to the
        # sessions, and a notice already past its readiness wait is seconds.)
        for task in list(self._restart_notices):
            task.cancel()
        self._ended_by_shutdown = {
            name: s for name, s in self._sessions.items()
            if not s.exited and not getattr(s, "kill_requested", False)
        }
        # A restart immediately after /new must not persist the superseded
        # UUID while its short filesystem watcher is still in flight.
        pending = list(self._codex_switch_tasks.values())
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        # ...and a claim the listing polls have not been asked about since the
        # file appeared (a pi /new answered while nobody had the dashboard
        # open) gets one last scan, so the restore reopens the right one.
        self._next_claim_retry = 0.0
        self._recover_claims()
        self.persist()  # record which sessions were alive, for restore
        # Concurrently, not one after another: each shutdown waits up to its
        # grace window for the child to go, so a serial loop over N live
        # sessions held the singleton lock for about N x grace seconds. With
        # 18 sessions that was 90s+ -- longer than a restarting successor's
        # whole retry budget, which lost the lock race and left no daemon
        # running (claunch-a5l9, 2026-09-10 17:31). Together, the drain is
        # bounded by one grace window whatever the session count.
        live = [s for s in self._sessions.values() if not s.exited]
        started = time.monotonic()
        if mode == "keep":
            records = await asyncio.gather(
                *(session.detach() for session in live), return_exceptions=True
            )
            detached = [s for s, r in zip(live, records) if isinstance(r, dict)]
            for s, r in zip(live, records):
                if isinstance(r, BaseException):
                    log.warning("session %r could not be detached (%s); ending it",
                                s.sdef.name, r)
            if detached:
                # Again, now with where each log ends: what adopt starts from.
                self.persist()
                log.info(
                    "left %d session(s) running in the PTY host in %.1fs",
                    len(detached), time.monotonic() - started,
                )
            live = [s for s in live if s not in detached]
        by = actors.make(actors.DAEMON, reason=reason)
        for session in self._ended_by_shutdown.values():
            if session in live:
                actors.note(session, by)
        await asyncio.gather(
            *(session.shutdown() for session in live), return_exceptions=True
        )
        if live:
            # What the endings are filed as (ended_by); was_running stays as
            # the first persist wrote it (_ended_by_shutdown).
            self.persist()
        log.info(
            "shut down %d live session(s) in %.1fs",
            len(live),
            time.monotonic() - started,
        )

    # ------------------------------------------------------------------ #
    # model reconciliation
    # ------------------------------------------------------------------ #
    def reconcile_models(self) -> List[str]:
        """Carry the model a session is *actually* answering on into its def.

        ``SessionDef.model`` is what the next launch puts on the command line,
        and until now nothing wrote it after creation. A person who switched
        model inside the harness (claude's ``/model``) therefore got the
        creation-time choice back at the next daemon restart, because
        :meth:`restore_all` replays the saved definition and the explicit
        ``--model`` flag on it outranks whatever the harness had persisted for
        itself. The rail showed the new model the whole time -- it reads the
        transcript, not the definition -- so the two disagreed with nothing
        saying so (docs/session-model-persistence.md).

        This is the same shape as ``conversation_id``: a value the harness
        settles at runtime, observed and written back into the definition.
        Only the newest reading is consulted; an older one is a choice already
        superseded. An id that :func:`harness.alias_for_model_id` cannot read
        leaves the definition alone and is recorded on the session, so the
        mismatch surfaces instead of being guessed at.

        Returns the names whose definition changed -- empty on the ordinary
        poll, which is why this is cheap enough to run on a timer.
        """
        changed: List[str] = []
        for session in list(self._sessions.values()):
            if session.exited:
                continue
            sdef = session.sdef
            entry = harness_registry.get(sdef.harness)
            if entry is None:
                continue
            is_dsh = entry.provider_adapter == dsh_provider.ADAPTER
            if not is_dsh and not entry.models:
                continue
            try:
                reading = ctxsize.for_session(sdef)
            except Exception:  # a reading is never worth failing a poll for
                continue
            observed = (reading or {}).get("model")
            if not observed:
                continue
            if is_dsh:
                # dsh reports the backend id from the provider table; the
                # saved choice is the table's role word (d-model).
                alias = dsh_provider.role_for_session(sdef, observed)
            else:
                alias = harness_mod.alias_for_model_id(entry, observed)
            if alias is None:
                # Not an error: a harness may answer on something this
                # registry does not name. Remember it for the session's meta
                # so a person can set the model explicitly, and say so once.
                if getattr(session, "unmapped_model_id", None) != observed:
                    session.unmapped_model_id = observed
                    known = (
                        ", ".join(dsh_provider.roles_for_session(sdef))
                        if is_dsh else ", ".join(entry.models)
                    ) or "no role table"
                    log.info(
                        "session %r reports model id %r, which harness %r does "
                        "not map to any of %s; leaving its saved model %r alone",
                        sdef.name, observed, sdef.harness,
                        known, sdef.model,
                    )
                continue
            session.unmapped_model_id = None
            if alias == sdef.model:
                continue
            log.info(
                "session %r is answering on %r (%s); its saved model was %r",
                sdef.name, alias, observed, sdef.model,
            )
            session.sdef = replace(sdef, model=alias)
            changed.append(sdef.name)
        return changed

    # ------------------------------------------------------------------ #
    # persistence / restore
    # ------------------------------------------------------------------ #
    def persist_soon(self) -> None:
        """:meth:`persist`, :attr:`PERSIST_COALESCE_SECONDS` from now, shared
        by every call made meanwhile. Without a running loop (the CLI, a
        synchronous caller) it persists at once. The write is the same
        :meth:`persist` -- the restore guard (``_loading``) and the
        empty-snapshot guard apply to it as to any other -- and any
        :meth:`persist` before it, ``shutdown_all``'s first of all, takes its
        place."""
        if self._persist_handle is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.persist()
            return
        self._persist_handle = loop.call_later(
            self.PERSIST_COALESCE_SECONDS, self._persist_due
        )

    def _persist_due(self) -> None:
        self._persist_handle = None
        self.persist()

    def _long_turn_record(self, session: AnySession) -> Dict[str, Any]:
        """``last_long_turn_at`` / ``turns_observed`` for the record: what
        this process's activity detector saw, else what the record came back
        with at restore (claunch-trh9f.5)."""
        prev = self._restored_turns.get(session.sdef.name) or {}
        at = prev.get("long_turn_at")
        seen = bool(prev.get("turns_seen"))
        activity = getattr(session, "_activity", None)
        if activity is not None:
            try:
                end = activity.last_long_turn_end()
                if end is not None:
                    at = datetime.fromtimestamp(
                        time.time() - (time.monotonic() - end), timezone.utc
                    ).isoformat(timespec="seconds")
                seen = seen or bool(activity.observes_turns)
            except Exception:  # noqa: BLE001 -- a record must still be written
                log.debug("long-turn record of %r unreadable", session.sdef.name,
                          exc_info=True)
        return {"last_long_turn_at": at, "turns_observed": seen}

    def consume_long_turn(self, name: str) -> None:
        """The resume nudge has settled ``name``'s restored long turn
        (delivered, held, or the session was working again): stop carrying
        that turn forward, so the next restart does not count it a second
        time (claunch-trh9f.5 review). A long turn this process's detector
        sees later is new work and is recorded as before."""
        work = self._restored_turns.get(name)
        if not work or not work.get("long_turn_at"):
            return
        work["long_turn_at"] = None
        self.persist_soon()

    def _note_restored_turns(self, name: str, entry: dict) -> Dict[str, Any]:
        """Keep the long-turn record ``entry`` carries for ``name`` and
        return it in the shape :attr:`resumed_idle_work` holds."""
        work = {"long_turn_at": entry.get("last_long_turn_at"),
                "turns_seen": bool(entry.get("turns_observed"))}
        self._restored_turns[name] = work
        return work

    def _registry_entry(self, session: AnySession) -> dict:
        """The record :meth:`persist` writes for ``session`` -- also what
        :meth:`relaunch_host_ended` hands :meth:`_restore_entry`, so a
        session the PTY host took down is judged as the next boot would."""
        return self._registry_record(session)[1]

    def _registry_record(self, session: AnySession) -> Tuple[tuple, dict]:
        """``session``'s record and the stamp the cache is keyed on.

        The stamp holds everything the record carries besides ``def``, in
        one tuple (see :attr:`_registry_cache`, claunch-3q2j2), and it is
        built from the same dict the record is, so a field added to the
        record is in the stamp without a second edit. ``sdef`` itself is
        compared by identity: :meth:`reconcile_models` swaps the object
        (``dataclasses.replace``) rather than editing it.
        """
        fields = self._registry_fields(session)
        return (self._registry_stamp(session, fields),
                {"def": session.sdef.to_dict(), **fields})

    def _registry_stamp(self, session: AnySession, fields: Optional[dict] = None) -> tuple:
        """The cache stamp for ``session``, from ``fields`` when the caller
        has just read them.

        ``fields`` is compared as it is: ``dict ==`` is a content comparison,
        and it reaches the lists and dicts inside (a PTY argv, the PTY record
        itself), which are rebuilt on every call and would otherwise read as
        a change every persist.
        """
        if fields is None:
            fields = self._registry_fields(session)
        # The object, not its address: a definition that took a freed one's
        # address is still a different definition (claunch-onftx).
        return (session.sdef, fields)

    def _registry_fields(self, session: AnySession) -> dict:
        """Everything the registry record carries besides ``def``."""
        return {
            # An exit Windows caused at a logoff or shutdown counts
            # as running: the machine went down around it, and the
            # next boot is what brings it back (see ended_by_os).
            # The flag, not the exit code: a record retired at an
            # earlier boot keeps its code and must stay retired.
            "was_running": not session.exited
            or (self._ended_by_shutdown.get(session.sdef.name) is session
                and not session.archived_at)
            or (
                getattr(session, "ended_by_os", False)
                and not session.archived_at
            )
            # Likewise an exit the PTY host's going caused
            # (claunch-hor3b.1): until the host watch relaunches
            # it, the next boot is what brings it back.
            or (
                self._ended_with_host(session)
                and not session.archived_at
            ),
            # Whether an agent was mid-turn here. persist() runs
            # first in shutdown_all, before anything is torn down,
            # so at a restart this is what the session was doing in
            # the last moment before the daemon went down — the one
            # question a restored-but-idle terminal cannot answer
            # about itself (see daemon/resume.py).
            "was_busy": session.status() == STATUS_BUSY
            or session.sdef.name in self._delayed_busy,
            "exit_code": session.exit_code,
            # carried across restarts so a retired record keeps
            # answering like the session it was
            "pid": session.pid,
            "created_at": session.created_at,
            "last_output_at": session.last_output_at,
            # The end of the latest turn of continuous work and whether the
            # harness shows turns at all (claunch-trh9f.5, daemon/resume.py).
            **self._long_turn_record(session),
            # When a person last looked in and last typed. Kept across
            # the restart because that is exactly when the question
            # gets asked: the sessions worth finding after a daemon
            # comes back are the ones nobody has been near.
            "last_visited_at": session.last_visited_at,
            "last_input_at": session.last_input_at,
            "exited_at": session.exited_at,
            # Archive retains the record and only changes which fleet
            # view owns it. Kept outside SessionDef because it is
            # lifecycle state, not a launch option.
            "archived_at": session.archived_at,
            # The pause marker, kept for the same reason: a paused
            # record that came back from a restart as a plain kill
            # would drop out of the bulk resume it was paused for.
            "paused_at": getattr(session, "paused_at", None),
            # The hold marker (claunch-5l35i): a held record that came
            # back from a restart as a plain kill would lose its wake
            # and owe a board sweep it must not make.
            "held_at": getattr(session, "held_at", None),
            # The pinned-hold marker (claunch-oq0a8): no automatic wake
            # ends this hold, across restarts too.
            "hold_pinned_at": getattr(session, "hold_pinned_at", None),
            # The restore queue's marker (claunch-0j6gb.2): a boot
            # that finds it relaunches the record through the queue
            # again rather than leaving it a plain hold.
            "delayed_at": getattr(session, "delayed_at", None),
            # The failure marker (claunch-0j6gb.1): a failed record
            # that came back as a plain kill would owe the board
            # sweep its failure put off.
            "failed_at": getattr(session, "failed_at", None),
            # Whether this ending's board sweep was made. Without it
            # every boot swept every exited record again, and the one
            # write a sweep makes that does not change state -- the
            # ORPHANED FOLLOW-UP comment -- piled up once per restart
            # (claunch-fh8u1.2: 29 copies on one issue).
            "swept_at": getattr(session, "swept_at", None),
            # Who ended this incarnation (claunch-o6xws): only the
            # live object knew, and a record retired at the next boot
            # must keep answering the rail's "killed by whom".
            "ended_by": getattr(session, "ended_by", None),
            # A person's standing "type nothing in here". Written
            # here so it survives the restart that has nothing to do
            # with them; an exited record always reports False (see
            # DeadSession.set_delivery_hold), so retiring a held
            # session does drop the pin — the record has no terminal
            # left to hold mail out of.
            "delivery_hold": session.delivery_held(),
            # The PTY host session it runs in (claunch-xnnct.1): what
            # the next daemon matches to adopt it instead of
            # relaunching it. None for a local PTY or an exited one.
            "pty": (session.pty_record()
                    if callable(getattr(session, "pty_record", None)) else None),
        }

    def persist(self) -> None:
        """Write the session registry.

        The snapshot -- every session's record, and whether this write may
        prune -- is built here, on the caller's thread. On the event loop the
        write itself (the diff, ``json.dumps`` and the sqlite commit of a
        registry that reached 40MB, 0.3-1.5s a call) then runs on
        :attr:`_persist_executor`'s one thread, and the change hooks run back
        on the loop once it is on disk (claunch-4p0st.4). Without a running
        loop (the CLI, the model-reconcile worker) and while the daemon is
        shutting down it is written before this returns: ``shutdown_all``'s
        write is what the next boot restores from, and nothing waits for a
        worker after it.
        """
        handle = self._persist_handle
        if handle is not None and _on_running_loop():
            # This write covers what the pending one was scheduled for. Not
            # from a worker thread (the model-reconcile clock persists there):
            # a timer is the loop's to cancel, and the pending write is then
            # only one write too many.
            self._persist_handle = None
            handle.cancel()
        # The last chance to catch a model switch made since the timer's last
        # pass: at a shutdown this runs before anything is torn down, and what
        # it writes is exactly what restore_all will relaunch from.
        try:
            self.reconcile_models()
        except Exception:
            log.warning("model reconciliation failed; persisting as-is", exc_info=True)
        # A snapshot, not a walk of the live dict: a persist from the
        # model-reconcile worker runs beside the loop's, and a dict that
        # changed size under that walk would raise.
        cache = self._registry_cache
        fresh: Dict[str, Tuple[tuple, Optional[dict]]] = {}
        entries: List[Optional[dict]] = []
        #: ``(index, name, sdef, fields)`` for the sessions whose record the
        #: cache could not supply. They are built on the persist thread, not
        #: here: what crosses the thread boundary is the definition object
        #: (``reconcile_models`` replaces it rather than editing it, and the
        #: record is ``sdef.to_dict()`` of it) and the plain values read
        #: above, so the event loop keeps only the read this cache needs to
        #: tell a change from a repeat (claunch-3q2j2).
        dirty: List[Tuple[int, str, SessionDef, dict]] = []
        for name, session in list(self._sessions.items()):
            fields = self._registry_fields(session)
            stamp = self._registry_stamp(session, fields)
            hit = cache.get(name)
            if (hit is not None and hit[1] is not None
                    and _same_registry_stamp(hit[0], stamp)):
                # Nothing the record reads has changed: write the record
                # that was built last time instead of rebuilding it.
                fresh[name] = hit
                entries.append(hit[1])
                continue
            fresh[name] = (stamp, None)
            dirty.append((len(entries), name, session.sdef, fields))
            entries.append(None)
        self._registry_cache = fresh
        # Prune only in steady state: while a restore is still filling the
        # set, deleting the records not loaded yet would be the very clobber
        # this store exists to prevent. `allow_empty` lets clear/remove empty
        # it on purpose; every other empty write is refused by the store's
        # own guard. Both are read now, with the snapshot they belong to.
        prune = not self._loading
        allow_empty = self._allow_empty_persist
        self._allow_empty_persist = False
        with self._persist_seq_lock:
            self._persist_seq += 1
            seq = self._persist_seq
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None or self.shutting_down:
            # No thread to hand anything to: the snapshot is built here, and
            # nothing is running that could be held up by it.
            for name, stamp, record in self._fill_records(entries, dirty):
                self._registry_cache[name] = (stamp, record)
            self._write_snapshot(seq, entries, prune, allow_empty)
            if not self.shutting_down:
                self._run_change_hooks()
            return
        if self._persist_executor is None:
            self._persist_executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="claunch-persist"
            )
        self._persist_executor.submit(
            self._persist_job, loop, seq, entries, dirty, prune, allow_empty
        )

    def _fill_records(
        self, entries: List[Optional[dict]], dirty: List[Tuple[int, str, SessionDef, dict]]
    ) -> List[Tuple[str, tuple, dict]]:
        """Build the records the cache could not supply, in place.

        This is the part of a persist that used to run on the event loop for
        the whole fleet; it runs on the persist thread now, over the sessions
        that changed only (claunch-3q2j2). Returns the built pairs so the
        loop can put them in the cache."""
        built: List[Tuple[str, tuple, dict]] = []
        for index, name, sdef, fields in dirty:
            record = {"def": sdef.to_dict(), **fields}
            entries[index] = record
            built.append((name, (sdef, fields), record))
        return built

    def _persist_job(
        self, loop, seq: int, entries: List[Optional[dict]],
        dirty: List[Tuple[int, str, SessionDef, dict]], prune: bool,
        allow_empty: bool,
    ) -> None:
        """Build the snapshot's missing records, then write it -- the work
        :attr:`_persist_executor`'s one thread does for a loop-side persist."""
        try:
            built = self._fill_records(entries, dirty)
        except Exception:
            log.exception("failed to build the session registry snapshot")
            return
        if built:
            try:
                loop.call_soon_threadsafe(self._adopt_records, built)
            except RuntimeError:  # the loop closed while the build ran
                pass
        self._write_snapshot_then_notify(loop, seq, entries, prune, allow_empty)

    def _adopt_records(self, built: List[Tuple[str, tuple, dict]]) -> None:
        """Put records built on the persist thread into the cache."""
        cache = self._registry_cache
        for name, stamp, record in built:
            cache[name] = (stamp, record)

    def _write_snapshot(self, seq: int, entries: List[dict], prune: bool,
                        allow_empty: bool) -> bool:
        """Commit snapshot ``seq`` unless a newer one is already on disk.

        Returns ``False`` only when it was skipped for that newer one, whose
        own write runs the change hooks. A save that failed with an sqlite
        error is logged and returns ``True``: the in-memory change the hooks
        announce happened either way, and the synchronous path (and the
        write before claunch-4p0st.4) ran them after a failed save too
        (claunch-4p0st.4.1)."""
        with self._persist_lock:
            if seq <= self._persist_written_seq:
                return False
            # Held across the save: a newer snapshot written by another
            # thread in between would otherwise be overwritten by this one.
            try:
                self._store.save(entries, prune=prune, allow_empty=allow_empty)
            except sqlite3.Error:
                log.exception("failed to persist the session registry")
                return True
            self._persist_written_seq = seq
            return True

    def _write_snapshot_then_notify(self, loop, seq, entries, prune, allow_empty) -> None:
        try:
            owed = self._write_snapshot(seq, entries, prune, allow_empty)
        except Exception:
            log.exception("failed to persist the session registry")
            return
        if not owed:
            return
        try:
            loop.call_soon_threadsafe(self._run_change_hooks)
        except RuntimeError:  # the loop closed while the write ran
            pass

    def flush_persist(self) -> None:
        """Block until every registry write handed to the worker has run.
        For a caller that reads the store right after a loop-side
        :meth:`persist` (a test, a shutdown that must not leave one behind)."""
        executor = self._persist_executor
        if executor is not None:
            executor.submit(lambda: None).result()

    def _run_change_hooks(self) -> None:
        if self.shutting_down:
            return
        for hook in list(self.change_hooks):
            try:
                hook()
            except Exception:  # one hook must not silence the next
                log.exception("change hook %r failed", hook)

    def expect_restore(self) -> None:
        """Say that a restore of the previous fleet is coming
        (:attr:`restore_pending`). The boot calls it before anything may ask
        about a session, and the restore clears it when it ends."""
        self.restore_pending = True

    def restore_all(self) -> List[str]:
        """Bring back everything the previous daemon knew about.

        Sessions it recorded as running are relaunched when they opted into
        ``restore``. Everything else is *kept, not dropped*: an exited session,
        one created ``--no-restore``, and a relaunch that failed all come back
        as exited records the user can respawn (or clear) later.

        Returns the names whose relaunch failed — they are listed as exited
        records, so nothing is lost by retrying or dropping them. The ones
        that came back *and* were mid-turn when the previous daemon went down
        are recorded in :attr:`resumed_busy`: a restored session is alive but
        nothing is driving it, and that list is who should be told to carry
        on (:mod:`claude_launcher.daemon.resume`).

        The ones whose conversation was not on disk to reopen are recorded in
        :attr:`resumed_blank`. They came back alive and empty — no scrollback,
        and no opening task, which a restore does not replay — so "carry on"
        is not what they need and not what they are sent.
        """
        try:
            for work in self._restore_steps():
                if work is not None:
                    work.build()
        finally:
            self.restore_pending = False
        return self._restore_failed

    async def restore_all_async(self, progress=None) -> List[str]:
        """:meth:`restore_all`, with the loop still answering while it runs.

        The boot used to restore the whole fleet before binding its port, so
        every client spent the restore looking at a dead daemon -- on this
        machine 11.7s for 33 sessions, entirely inside the restart's black
        out (claunch-9akgh). The port is bound first now, and this variant
        yields to the event loop between registry entries so the API, the
        dashboards and the terminals of sessions already back can be
        answered while the rest are still being brought up.

        ``progress(done, total)`` is called once before the first entry (0,
        total) and after each one, for the boot status a restart reader
        polls (``api.boot_status``). total counts the records this boot
        tries to bring back; the rest are kept as exited records, which is
        cheap and happens in the same pass.
        """
        try:
            return await self._restore_all_async(progress)
        finally:
            self.restore_pending = False

    async def _restore_all_async(self, progress) -> List[str]:
        # The registry is read and parsed on a worker thread (claunch-4p0st.3):
        # a few thousand JSON rows held the loop 1.6-2.9s at every boot. The
        # loading guard goes up first -- the port is already bound, and a
        # persist landing before the restore has filled the set must not
        # prune the records still being read.
        self._loading = True
        try:
            entries = await asyncio.to_thread(self._store.load_all, remember=True)
        except sqlite3.Error:
            log.exception("failed to read the session registry")
            self._loading = False
            self._restore_failed = []
            return self._restore_failed
        steps = self._restore_steps(progress=progress, entries=entries)
        for work in steps:
            if work is not None:
                # An adoption's screen, built on a worker thread while the
                # loop serves everything else (claunch-opirg); the step
                # resumes on the loop and hands it over.
                await asyncio.to_thread(work.build)
            else:
                t0 = _perf_counter()
                await asyncio.sleep(0)
                self._restore_clock["yield"] += _perf_counter() - t0
        return self._restore_failed

    def _restore_steps(self, progress=None, entries=None):
        """The body of :meth:`restore_all`, yielding after every entry.

        A generator rather than a plain loop because the two callers differ
        in exactly one place: the synchronous restore used by tests and by
        anything that is not serving HTTP, and the asynchronous one the
        daemon's boot runs with its port already bound. Everything else --
        the loading guard, the kept-record reconciliation, the persist and
        the timing -- is one implementation.

        The failure list is cleared here rather than in either caller: the
        boot only ever calls the asynchronous variant, but a process that
        restores twice must not carry the first pass's names into the second,
        and one reset in the shared body is the only place both entry points
        pass through (claunch-9akgh.1).

        ``entries`` is the registry already read -- the asynchronous caller
        reads it on a worker thread; without it the rows are read here.
        """
        self._restore_failed = []
        if entries is None:
            try:
                entries = self._store.load_all(remember=True)
            except sqlite3.Error:
                log.exception("failed to read the session registry")
                return
        failed: List[str] = self._restore_failed
        host = pty_backend.current_host()
        stranded = pty_backend.stranded_host() if host is None else None
        kept: Dict[str, dict] = {}
        if host is not None:
            try:
                kept = {str(r.get("sid")): r for r in host.list()}
            except Exception:
                log.warning("could not list the PTY host's sessions; restoring "
                            "as without one", exc_info=True)
                host = None
        # While the set is being filled, a persist would write a partial
        # fleet; pruning on it would delete the records not loaded yet. The
        # relaunches below skip theirs (see _launched), and the flag still
        # guards anything else that persists meanwhile. Hold it for the whole
        # loop, drop it before the one steady-state persist at the end.
        self._loading = True
        self._restore_clock = {
            "prepare": 0.0, "spawn": 0.0, "attach": 0.0, "adopt": 0.0,
            "yield": 0.0,
        }
        started = _perf_counter()
        try:
            # Said up front: this is how many records the pass brings back,
            # which is also the total the boot status reports (claunch-9akgh).
            relaunching = sum(1 for e in entries if _brings_back(e))
            if relaunching:
                log.info(
                    "restoring %d session(s) (about a second each)",
                    relaunching,
                )
            if progress is not None:
                progress(0, relaunching)
            done = 0
            for entry in entries:
                work = self._restore_entry(entry, kept, host, stranded, failed)
                if work is not None:
                    # The caller builds the adopted screen -- inline, or on a
                    # worker thread for the boot -- and resumes us to finish.
                    yield work
                    self._finish_adoption(work, entry, stranded, failed)
                # `done` counts the same population `total` does. The
                # registry holds far more records than this boot brings
                # back -- exited ones kept for respawn -- and counting every
                # record made the boot banner run past its own total
                # ("restoring 1551/48" against this machine's 1551-record
                # registry, claunch-9akgh review). It lands exactly on
                # `total` because every counted record passes through here
                # once, processed or skipped.
                if _brings_back(entry):
                    done += 1
                    if progress is not None:
                        progress(done, relaunching)
                yield None
            for row in kept.values():
                # Running in the host with no record here that owns it: a
                # session this registry ended or forgot, or one whose record
                # names another process. Nothing would ever drive it.
                log.warning(
                    "PTY host session %s (%r, pid %s) matches no running "
                    "record; ending it", row.get("sid"), row.get("name"), row.get("pid"),
                )
                self._end_kept(host, row)
        finally:
            self._loading = False
        if self.adopted:
            log.info("adopted %d session(s) from the PTY host: %s",
                     len(self.adopted), ", ".join(self.adopted))
        persist_started = _perf_counter()
        self.persist()
        if relaunching:
            # The boot's longest stretch, broken into its parts, so a slow
            # restart is read off the log instead of re-measured by hand:
            # "prepare" is building the command and replaying the previous
            # run's scrollback, "spawn" is the process and pseudo console.
            # "yield" is the loop's own turns between records: the boot
            # hands it back after each one, and what the API, the sessions
            # already back and the rest of the boot do in those turns is
            # wall time of this restore too -- the 51.9s of 112.1s that
            # used to be filed as "other" (claunch-opirg).
            clock = self._restore_clock
            now = _perf_counter()
            log.info(
                "restore took %.1fs for %d session(s): prepare/replay %.1fs, "
                "spawn %.1fs, attach %.1fs, adopt/replay %.1fs, "
                "loop turns %.1fs, persist %.1fs, other %.1fs",
                now - started,
                relaunching,
                clock["prepare"],
                clock["spawn"],
                clock["attach"],
                clock["adopt"],
                clock["yield"],
                now - persist_started,
                (persist_started - started)
                - clock["prepare"] - clock["spawn"]
                - clock["attach"] - clock["adopt"] - clock["yield"],
            )

    def _restore_entry(
        self, entry: dict, kept: Dict[str, dict], host, stranded, failed: List[str],
        *, why: str = "데몬 재시작",
    ) -> Optional["_Adoption"]:
        """One registry record, as :meth:`_restore_steps` walks them.

        Split out so the generator can yield between records: this is where
        a boot's seconds go (an adopt replays up to ``REPLAY_TAIL_BYTES`` of
        pyte work per session), and holding the event loop for all of it is
        what kept the port from answering during a restart.

        An adoption is returned half done: its screen is still to be built
        (:meth:`_Adoption.build`, which the boot runs on a worker thread),
        and :meth:`_finish_adoption` takes it from there. Everything else is
        handled here and returns None.
        """
        try:
            sdef = SessionDef.from_dict(entry.get("def") or {})
        except (KeyError, ValueError, TypeError):
            return
        if sdef.name in self._sessions:
            return  # a duplicated record must not clobber a live one
        row = self._kept_row(kept, sdef, entry)
        if row is not None:
            # Still running in the PTY host (claunch-xnnct.1): taken
            # over as it is, before the restore queue and the
            # relaunch below, which are for programs that ended.
            try:
                return self._adopt_begin(host, sdef, entry, row)
            except Exception:
                self._adopt_failed(host, sdef, row)
        self._relaunch_entry(sdef, entry, stranded, failed, why=why)
        return None

    def _finish_adoption(
        self, work: "_Adoption", entry: dict, stranded, failed: List[str]
    ) -> None:
        """The second half of an adoption :meth:`_restore_entry` began, once
        its screen is built. A failure here falls back the way one in the
        first half does: the host session is ended and the record restored
        like a program that ended."""
        try:
            self._adopt_finish(work)
        except Exception:
            self._adopt_failed(work.host, work.sdef, work.row)
            if work.session.kill_requested:
                # Ended while its screen was built: the ending stands, and a
                # relaunch would undo it.
                ended = work.session
                self._retire(work.sdef, {
                    **work.entry, "exited_at": _now_iso(),
                    "paused_at": getattr(ended, "paused_at", None),
                    "held_at": getattr(ended, "held_at", None),
                    "hold_pinned_at": getattr(ended, "hold_pinned_at", None),
                    "ended_by": getattr(ended, "ended_by", None),
                })
            else:
                self._relaunch_entry(work.sdef, entry, stranded, failed)

    def _adopt_failed(self, host, sdef: SessionDef, row: dict) -> None:
        log.exception(
            "failed to adopt session %r from the PTY host; "
            "ending it there and restoring it", sdef.name,
        )
        dropped = self._sessions.pop(sdef.name, None)
        if dropped is not None:
            # A writer held for the attach (Session.write_bytes) is let go.
            dropped.adopting = None
        self._end_kept(host, row)

    def _relaunch_entry(
        self, sdef: SessionDef, entry: dict, stranded, failed: List[str],
        *, why: str = "데몬 재시작",
    ) -> None:
        """The rest of :meth:`_restore_entry`: a record no PTY host session
        carries over -- relaunched, deferred to the restore queue, or kept
        as an exited record."""
        if stranded is not None and entry.get("pty") and entry.get("was_running"):
            # Still running in a PTY host this daemon could neither
            # use nor end (claunch-xnnct.1): a relaunch would run
            # the same conversation a second time.
            dead = self._retire(sdef, entry)
            # Nor has it ended, so it owes the board no sweep
            # (SESSION ENDED) either.
            if dead in self._retired_for_sweep:
                self._retired_for_sweep.remove(dead)
            log.warning(
                "session %r still runs in PTY host pid %s, which this daemon "
                "cannot reach; not relaunching it", sdef.name, stranded,
            )
            self.events.record(
                dead, "restore", "연결할 수 없는 PTY 호스트에서 실행 중이라 재실행하지 않음",
                host_pid=stranded,
            )
            return
        # A record still delayed when the previous daemon went down
        # was never started by it: it is owed the restore it did not
        # get, not left a plain hold.
        if sdef.restore and (entry.get("was_running") or entry.get("delayed_at")):
            if self.restore_stagger > 0 and self._resumable_def(sdef):
                self._defer_restore(sdef, entry, why=why)
                return
            # Asked before the relaunch, not after: the answer is about
            # the transcript the *previous* daemon left behind, and the
            # session we are about to start writes one of its own.
            blank = harness_mod.restores_blank(sdef)
            try:
                # Its own creation time, not this restart's: the
                # listings are ordered by it, and a restart that
                # restamped every relaunched session would flatten the
                # whole fleet into one moment and lose the order.
                restored = self.create(
                    sdef,
                    restoring=True,
                    created_at=entry.get("created_at"),
                    last_visited_at=entry.get("last_visited_at"),
                    last_input_at=entry.get("last_input_at"),
                    delivery_hold=bool(entry.get("delivery_hold")),
                )
                self.events.record(restored, "resume", f"{why} 후 세션 복원")
                if entry.get("was_busy"):
                    self.resumed_busy.append(sdef.name)
                    self._note_restored_turns(sdef.name, entry)
                else:
                    self.resumed_idle[sdef.name] = entry.get("last_output_at")
                    self.resumed_idle_work[sdef.name] = self._note_restored_turns(
                        sdef.name, entry)
                if not blank:
                    # Codex's blank restore is decided by the launch
                    # that just ran, not by the transcript the previous
                    # daemon left, so it is read here off the live
                    # definition -- `launch` resolves the conversation
                    # in place (see harness.codex_restores_blank).
                    launched = self._sessions.get(sdef.name)
                    blank = launched is not None and (
                        harness_mod.codex_restores_blank(launched.sdef)
                    )
                if blank:
                    self.resumed_blank.append(sdef.name)
                return
            except MemoryRefused:
                if self._resumable_def(sdef):
                    # The restore queue retries it with the backoff.
                    self._defer_restore(sdef, entry, why=why)
                    return
                log.warning("session %r not restored: memory pressure, and a "
                            "relaunch would not reopen its conversation", sdef.name)
                failed.append(sdef.name)
            except Exception:
                # The traceback is the only record this failure will
                # ever have: the record is retired on the next line
                # and nothing retries a relaunch, so the next boot
                # starts from a session that is simply not there
                # any more. Without it the log names the session and
                # says nothing about why — `failed to restore session
                # 's560'` and `'s571'` (2026-09-18 11:35:57) are
                # unrecoverable for exactly this reason.
                log.exception("failed to restore session %r", sdef.name)
                failed.append(sdef.name)
        self._retire(sdef, entry)

    @staticmethod
    def _kept_row(kept: Dict[str, dict], sdef: SessionDef, entry: dict) -> Optional[dict]:
        """The PTY host session ``entry`` was running in, taken off ``kept``
        -- or None. Name, sid and pid must all agree, and the record must be
        one the previous daemon left running; a row that fails that stays in
        ``kept``, which ends whatever is left there."""
        rec = entry.get("pty")
        if not isinstance(rec, dict):
            return None
        row = kept.get(str(rec.get("sid")))
        if row is None:
            return None
        if (row.get("name") != sdef.name or row.get("pid") != rec.get("pid")
                or not entry.get("was_running") or entry.get("held_at")
                or entry.get("archived_at")):
            return None
        return kept.pop(str(rec.get("sid")))

    def _adopt_begin(
        self, host, sdef: SessionDef, entry: dict, row: dict
    ) -> Optional["_Adoption"]:
        """Take over a session the PTY host kept across the restart.

        Running: a :class:`Session` is staged on it and re-attached to the
        host, and the adoption is returned for its screen to be built and
        :meth:`_adopt_finish` to hand it over (:meth:`Session.adopt`) --
        same process, no relaunch, no resume.
        Exited while no daemon was attached: the output it made since is
        logged, and it is filed as an ending the way :meth:`_retire` files
        one that happened across a restart (its board sweep is claimed at
        boot), with the host's code and time. Nothing is left to do: None.
        """
        rec = entry["pty"]
        sid = str(rec["sid"])
        from_seq = int(rec.get("seq") or 0)
        if row.get("exited"):
            handle, replay, reply = host.attach(sid, name=sdef.name, from_seq=from_seq)
            if rec.get("seq") is not None:
                _append_transcript(sdef.name, replay, int(reply.get("gap") or 0))
            code = reply.get("code")
            stamp = row.get("exited_at")
            exited_at = (
                datetime.fromtimestamp(float(stamp), timezone.utc).isoformat(timespec="seconds")
                if stamp else _now_iso()
            )
            dead = self._retire(sdef, {
                **entry, "exit_code": code, "exited_at": exited_at,
                "pid": row.get("pid"),
                # A nonzero code nobody asked for is a failure, as
                # _session_exited files one (claunch-0j6gb.1).
                "failed_at": exited_at if code not in (None, 0) else None,
                # Nothing asked for it (a kept session had no kill, pause
                # or hold pending), so the ender is what only the exit can
                # tell, as _attribute_ending decides it (claunch-o6xws).
                "ended_by": actors.make(actors.OS if ended_by_os(code) else actors.SELF),
            })
            handle.close()
            try:
                host.ack_exit(sid)
            except Exception:
                log.debug("ack_exit for %s failed", sid, exc_info=True)
            self.events.record(dead, "exit", "데몬이 없는 동안 세션 프로세스 종료",
                               exit_code=code, ended_by=dead.ended_by)
            return None
        session = self.stage(
            sdef,
            restoring=True,
            created_at=entry.get("created_at"),
            last_visited_at=entry.get("last_visited_at"),
            last_input_at=entry.get("last_input_at"),
            delivery_hold=bool(entry.get("delivery_hold")),
        )
        # What an adoption costs, in its two parts: the host round trip that
        # hands back the output since the previous daemon detached, and the
        # pyte replay of the log tail that rebuilds the screen. The restore
        # log used to call all of it "other" (11.4s of 11.7s on 2026-10-21,
        # claunch-9akgh), which named no cause at all.
        clock = self._restore_clock if self._loading else None
        t0 = _perf_counter()
        handle, replay, reply = host.attach(sid, name=sdef.name, from_seq=from_seq)
        if clock is not None:
            clock["attach"] += _perf_counter() - t0
        # No spawn here, so no env was built: the HTTP MCP transport's caller
        # context is read back from the adopted process (claunch-2tt2r.2).
        from . import mcp_transport

        session.launch_env = mcp_transport.adopted_env(reply.get("pid"), sdef.name)
        # The cwd a spawn uses is the definition's (harness.build_command
        # returns ``sdef.cwd``), so the adopted process started there too.
        session.launch_cwd = sdef.cwd
        if session.launch_env is None:
            log.info("no launch env for adopted session %r; its /mcp calls are "
                     "refused until it is relaunched", sdef.name)
        # The loop runs while the screen is built: a persist keeps the host
        # session, and a kill, pause or hold is owed to the attach.
        session.adopting = dict(rec)
        return _Adoption(host, sdef, entry, row, session, handle, replay, reply, rec)

    def _adopt_finish(self, work: "_Adoption") -> None:
        """Hand an adopted session its built screen and start it."""
        session, handle = work.session, work.handle
        clock = self._restore_clock if self._loading else None
        if clock is not None:
            clock["adopt"] += work.seconds
        if self._sessions.get(session.sdef.name) is not session:
            # Dropped or replaced while its screen was built (an archive, a
            # redefine): nothing is left to hand the program to. Ended
            # before the handle is closed: a close drops the host session
            # without ending its program, and the end then finds nothing
            # (claunch-opirg.1).
            session.adopting = None
            self._end_kept(work.host, work.row)
            handle.close()
            return
        t1 = _perf_counter()
        try:
            if work.error is not None:
                raise work.error
            session.adopt(handle, work.replay, work.reply, work.rec, screen=work.screen)
        except Exception:
            handle.detach()
            raise
        finally:
            if clock is not None:
                clock["adopt"] += _perf_counter() - t1
        reply, entry = work.reply, work.entry
        self.adopted.append(session.sdef.name)
        # The nudge audience a relaunch fills (manager.persist writes
        # ``was_busy`` per record; the relaunch path reads it the same
        # way). An idle adopted session whose run is waiting on it — a
        # choose its last turn never picked — would otherwise sit
        # forever: the cflow2 clock only wakes a driver when a wait
        # actually fires, and a choose has none (claunch-slia4).
        if entry.get("was_busy"):
            self.resumed_busy.append(session.sdef.name)
            self._note_restored_turns(session.sdef.name, entry)
        else:
            self.resumed_idle[session.sdef.name] = entry.get("last_output_at")
            self.resumed_idle_work[session.sdef.name] = self._note_restored_turns(
                session.sdef.name, entry)
        self.events.record(session, "adopt", "데몬 재시작 후 PTY 호스트의 세션 인수",
                           pid=session.pid, replayed=len(work.replay),
                           gap=int(reply.get("gap") or 0))
        self.flush_queued_input(session)
        self._run_launch_hooks(session)

    @staticmethod
    def _end_kept(host, row: dict) -> None:
        try:
            host.end(str(row.get("sid")))
        except Exception:
            log.warning("could not end PTY host session %s", row.get("sid"), exc_info=True)

    def _defer_restore(self, sdef: SessionDef, entry: dict, *,
                       why: str = "데몬 재시작") -> DeadSession:
        """File a session the boot owes a relaunch as *delayed* (a hold the
        restore queue owns, claunch-0j6gb.2) instead of relaunching it now.

        Only for a definition that comes back with its conversation
        (:meth:`_resumable_def`): a hold's wake is a respawn, and a blank
        relaunch would be decided by when it ran. Every wake path a hold has
        — a viewer, a mesh message, a cflow notice, a checks request, typing
        to it — therefore brings it forward of the queue for free.
        """
        stamp = entry.get("delayed_at") or _now_iso()
        dead = self._retire(
            sdef, {**entry, "held_at": entry.get("held_at") or stamp,
                   "delayed_at": stamp, "failed_at": None},
        )
        self.restore_queue.append(sdef.name)
        if entry.get("was_busy"):
            self.resumed_busy.append(sdef.name)
            self._delayed_busy.add(sdef.name)
            self._note_restored_turns(sdef.name, entry)
        else:
            self.resumed_idle[sdef.name] = entry.get("last_output_at")
            self.resumed_idle_work[sdef.name] = self._note_restored_turns(sdef.name, entry)
        self.events.record(dead, "delayed", f"{why} 후 복원 대기열에 등록")
        return dead

    def _retire(self, sdef: SessionDef, entry: dict) -> DeadSession:
        """Register a definition as an exited record (nothing is running)."""
        dead = DeadSession(
            sdef,
            exit_code=entry.get("exit_code"),
            pid=entry.get("pid"),
            created_at=entry.get("created_at"),
            last_output_at=entry.get("last_output_at"),
            last_visited_at=entry.get("last_visited_at"),
            last_input_at=entry.get("last_input_at"),
            exited_at=entry.get("exited_at"),
            archived_at=entry.get("archived_at"),
            paused_at=entry.get("paused_at"),
            held_at=entry.get("held_at"),
            hold_pinned_at=entry.get("hold_pinned_at"),
            delayed_at=entry.get("delayed_at"),
            failed_at=entry.get("failed_at"),
            swept_at=entry.get("swept_at"),
            ended_by=actors.coerce(entry.get("ended_by")),
            scrollback=self.scrollback,
            idle_threshold=self.idle_threshold,
        )
        self._sessions[sdef.name] = dead
        dead.wake_on_message = self.wake_async
        dead.queue_on_message = self.queue_message
        dead.message_restore_pending = self.message_restore_pending
        # This ending never reaches the exit hooks (see
        # :attr:`_retired_for_sweep`), so the issue sweep it owes has to be
        # claimed at boot instead — by whoever owns the board.
        #
        # An archived record is the exception: archiving is the operator's own
        # "this is done, filed away", and the board sweep it owed ran when it
        # first exited, in the daemon life that archived it. Sweeping it again
        # here re-touches issues reconciled long ago — pure churn — and at
        # archive scale (hundreds of records) it is a slow boot for nothing.
        # A filed-away record is inert: it stays browsable, and the daemon
        # stops processing it.
        #
        # So is one whose sweep was already made (``swept_at``): the sweep is
        # owed once per ending, and the only records still owing it are the
        # ones that ended across the restart or whose sweep never finished.
        # And so is a held one: a hold is not an ending (Session.held_at).
        # And a failed one, for the same reason (claunch-0j6gb.1), and a
        # paused one: its issue waits for the resume (claunch-ijot0).
        if (not dead.archived_at and not dead.swept_at and not dead.held_at
                and not dead.failed_at and not dead.paused_at):
            self._retired_for_sweep.append(dead)
        return dead

    def take_retired_for_sweep(self) -> List[DeadSession]:
        """The retired records whose board sweep is owed, once and once only.

        Called at boot after the board exists (the daemon's ``build_app``).
        Emptied here so a second call — a test rebuilding the app over the
        same manager — does not sweep the same records twice.
        """
        taken = self._retired_for_sweep
        self._retired_for_sweep = []
        return taken
