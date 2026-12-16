"""The session memory watch: each session's process tree, measured once a
second, and the process that takes it over its limit ended.

On 2026-12-11 the machine went down four times in two hours. Each time one
session had run ``node tests/web/threadspane_check.js``; a failed assertion in
it diffed the whole fake page against itself and the process reached 37 GB in
17 seconds. The memory guard (:mod:`.memory_guard`) only refuses new sessions
and ends the measurement window's runs, so nothing stopped it, and nothing
recorded which process it was.

This watch reads the process table with resident memory
(:mod:`.proc_memory`) once a second, on its own thread so that a stalled
event loop does not stall it, and sums each live session's tree: its harness
process, every descendant, and on Linux every process in the session's
memory scope (:mod:`.memory_limit`), which keeps a process that detached
from its parent. Then:

* a tree over ``daemon.session_memory_limit_mb`` -- its largest process other
  than the harness is ended with its own descendants;
* the machine at or over ``daemon.session_memory_system_pct`` of physical
  memory in use -- the session with the largest tree loses its largest
  process other than the harness, when that process holds at least
  :data:`MIN_VICTIM_BYTES` (memory used outside sessions is not theirs to
  answer for).

The harness itself is never ended here: that would end the session's
conversation with it. A tree that is over its limit by the harness alone is
recorded and reported. After an action the session is left alone for
:data:`COOLDOWN` seconds while the memory is given back. Every action is
logged, written to ``session-memory-events.jsonl`` under the daemon
directory, and told to the session as a message.

All four settings are read on every pass, so a change applies without a
restart (``session_memory_hard_limit_mb`` applies to sessions started after
it). The watch measures, and keeps each session's peak, while it acts on
nothing (``session_memory_watch`` off).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Deque, Dict, Iterable, List, Optional, Set, Tuple

from . import proc_memory

log = logging.getLogger(__name__)

MIB = 1024 * 1024
GIB = 1024 * MIB

#: Seconds between two passes.
POLL = 1.0
#: Seconds a session is left alone after one of its processes was ended.
COOLDOWN = 10.0
#: Under machine pressure, a process smaller than this is not ended.
MIN_VICTIM_BYTES = 512 * MIB
#: Seconds an ended process is given between SIGTERM and SIGKILL. Short: the
#: process this exists for grew 2 GB a second.
KILL_GRACE = 1.0
#: Events kept in memory for the Settings page.
RECENT = 20

DEFAULTS = {
    "watch": True,
    "limit_mb": 8192,
    "system_pct": 90.0,
    "hard_limit_mb": 16384,
}
#: Accepted ranges, for the API and for clamping a hand-edited value.
LIMIT_MB_RANGE = (256, 1024 * 1024)
SYSTEM_PCT_RANGE = (50.0, 100.0)
#: 0 turns the hard limit off.
HARD_LIMIT_MB_RANGE = (0, 1024 * 1024)

_KEYS = {
    "watch": "session_memory_watch",
    "limit_mb": "session_memory_limit_mb",
    "system_pct": "session_memory_system_pct",
    "hard_limit_mb": "session_memory_hard_limit_mb",
}


def _clamp(value, lo, hi, default):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    if value != value:  # NaN
        return default
    return max(lo, min(hi, value))


def settings() -> dict:
    """The four ``daemon.session_memory_*`` settings in effect, clamped into
    their ranges; the defaults when the store cannot be read."""
    try:
        from .. import store

        cfg = store.daemon_config()
    except Exception:  # noqa: BLE001
        cfg = {}
    hard = int(_clamp(cfg.get(_KEYS["hard_limit_mb"], DEFAULTS["hard_limit_mb"]),
                      *HARD_LIMIT_MB_RANGE, DEFAULTS["hard_limit_mb"]))
    return {
        "watch": bool(cfg.get(_KEYS["watch"], DEFAULTS["watch"])),
        "limit_mb": int(_clamp(cfg.get(_KEYS["limit_mb"], DEFAULTS["limit_mb"]),
                               *LIMIT_MB_RANGE, DEFAULTS["limit_mb"])),
        "system_pct": _clamp(cfg.get(_KEYS["system_pct"], DEFAULTS["system_pct"]),
                             *SYSTEM_PCT_RANGE, DEFAULTS["system_pct"]),
        "hard_limit_mb": hard,
    }


# --------------------------------------------------------------------- #
# measuring and deciding (pure: the tests' surface)
# --------------------------------------------------------------------- #


@dataclass
class Tree:
    session: str
    root: int
    #: pid -> rss bytes of every process counted for the session.
    procs: Dict[int, int] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(self.procs.values())

    def largest(self, *, exclude_root: bool = True) -> Optional[Tuple[int, int]]:
        """``(pid, rss)`` of the largest process, the harness left out."""
        best = None
        for pid, rss in self.procs.items():
            if exclude_root and pid == self.root:
                continue
            if best is None or rss > best[1]:
                best = (pid, rss)
        return best


@dataclass
class Action:
    session: str
    pid: int
    rss: int
    tree_total: int
    #: ``session_limit``, ``system_pressure`` or ``harness_over_limit`` (no
    #: process is ended for the last: the harness is the tree's largest).
    reason: str


def trees(roots: Dict[str, int], snap: proc_memory.Snapshot,
          members: Optional[Callable[[int], Optional[Set[int]]]] = None,
          extra: Optional[Callable[[str], Iterable[int]]] = None) -> List[Tree]:
    """Each session's tree: ``roots[name]`` and its descendants in ``snap``,
    plus the processes ``members(root)`` names (and theirs), plus the
    processes ``extra(name)`` names (and theirs): the session's detached
    window runs, which live outside its harness's tree (claunch-0wuyj)."""
    kids: Dict[int, List[int]] = {}
    for proc in snap.values():
        kids.setdefault(proc.ppid, []).append(proc.pid)
    out: List[Tree] = []
    for name, root in roots.items():
        if root not in snap:
            continue
        start = [root]
        if members is not None:
            try:
                start.extend(sorted(members(root) or ()))
            except Exception:  # noqa: BLE001
                pass
        if extra is not None:
            try:
                start.extend(sorted(extra(name) or ()))
            except Exception:  # noqa: BLE001
                pass
        tree = Tree(name, root)
        todo = list(start)
        while todo:
            pid = todo.pop()
            if pid in tree.procs or pid not in snap:
                continue
            tree.procs[pid] = snap[pid].rss
            todo.extend(kids.get(pid, ()))
        out.append(tree)
    return out


def decide(found: Iterable[Tree], cfg: dict, used_pct: Optional[float],
           resting: Iterable[str] = ()) -> List[Action]:
    """What to end this pass. ``resting`` are sessions still in their
    cooldown; ``used_pct`` the machine's share of memory in use (None when
    unknown)."""
    resting = set(resting)
    limit = int(cfg["limit_mb"]) * MIB
    actions: List[Action] = []
    acted: Set[str] = set()
    ranked = sorted(found, key=lambda t: t.total, reverse=True)
    for tree in ranked:
        if tree.session in resting or tree.total <= limit:
            continue
        victim = tree.largest()
        root_rss = tree.procs.get(tree.root, 0)
        if victim is None or victim[1] < root_rss:
            actions.append(Action(tree.session, tree.root, root_rss, tree.total,
                                  "harness_over_limit"))
        else:
            actions.append(Action(tree.session, victim[0], victim[1], tree.total,
                                  "session_limit"))
        acted.add(tree.session)
    if used_pct is not None and used_pct >= float(cfg["system_pct"]) and not any(
            a.reason != "harness_over_limit" for a in actions):
        for tree in ranked:
            if tree.session in resting or tree.session in acted:
                continue
            victim = tree.largest()
            if victim is not None and victim[1] >= MIN_VICTIM_BYTES:
                actions.append(Action(tree.session, victim[0], victim[1], tree.total,
                                      "system_pressure"))
            break  # only the largest tree answers for the machine
    return actions


# --------------------------------------------------------------------- #
# the watch
# --------------------------------------------------------------------- #


def _gb(n: int) -> str:
    return f"{n / GIB:.1f} GB"


def message(action: Action, cmd: str, cfg: dict, used_pct: Optional[float]) -> str:
    """What the session is told."""
    head = ("# claunch: session memory watch -- machine-generated, "
            "not typed by the user\n")
    if action.reason == "harness_over_limit":
        return (head + f"This session's process tree holds {_gb(action.tree_total)}, over the "
                f"per-session limit of {cfg['limit_mb']} MB, and the largest process in it is "
                "this session's own harness, which the watch does not end. Nothing was "
                "ended.")
    if action.reason == "system_pressure":
        why = (f"the machine had {used_pct:.0f}% of its memory in use (the limit is "
               f"{cfg['system_pct']:.0f}%) and this session's tree was the largest, "
               f"{_gb(action.tree_total)}")
    else:
        why = (f"this session's process tree held {_gb(action.tree_total)}, over the "
               f"per-session limit of {cfg['limit_mb']} MB")
    return (head + f"The daemon ended pid {action.pid} ({_gb(action.rss)}): `{cmd or '?'}` "
            f"and its children, because {why}. If that was a command you ran, its result "
            "is lost; find out what made it allocate this much before running it again. "
            + CLEANUP)


#: What a told session must not do next (claunch-qh2ez): on 2026-12-14 a session
#: answered this notice with ``pkill -f "python3 -"``, which matched the daemon's
#: own command line and ended the daemon.
CLEANUP = ("That process and its children are already gone: there is nothing left to "
           "end. If you still need to end a process, find its pid with `ps` and run "
           "`kill <pid>`. Do not end processes by pattern (`pkill -f`, `killall`): the "
           "pattern can match the claunch daemon and other sessions' processes.")


class SessionMemoryWatch:
    """The pass loop, on a daemon thread of its own."""

    def __init__(self, manager, *, loop: Optional[asyncio.AbstractEventLoop] = None,
                 poll: float = POLL, used_pct: Optional[Callable[[], Optional[float]]] = None,
                 kill: Optional[Callable[[int], object]] = None,
                 events_path=None) -> None:
        self.manager = manager
        self.loop = loop
        self.poll = poll
        if used_pct is None:
            from . import memory_guard

            used_pct = lambda: memory_guard.used_pct(fresh=True)  # noqa: E731
        self._used_pct = used_pct
        self._kill = kill or self._end_tree
        self._events_path = events_path
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        #: session -> monotonic time its cooldown ends.
        self._resting: Dict[str, float] = {}
        #: session -> {"bytes", "at"}: the largest tree seen since the boot.
        self.peaks: Dict[str, dict] = {}
        #: session -> bytes of the last pass.
        self.current: Dict[str, int] = {}
        self.recent: Deque[dict] = deque(maxlen=RECENT)
        #: harness_over_limit reports already sent, so one is not repeated.
        self._told_harness: Set[str] = set()
        self.passes = 0

    # ---- lifecycle ---- #

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="session-memory-watch",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self.poll):
            try:
                self.pass_once()
            except Exception:  # noqa: BLE001 - the watch outlives a bad pass
                log.exception("session memory watch: pass failed")

    # ---- one pass ---- #

    def _roots(self) -> Dict[str, int]:
        for _ in range(3):
            try:
                sessions = list(self.manager.list())
                break
            except RuntimeError:  # the registry changed under the copy
                continue
        else:
            return {}
        roots: Dict[str, int] = {}
        for session in sessions:
            pid = getattr(session, "pid", None)
            if getattr(session, "exited", False) or not pid:
                continue
            roots[session.sdef.name] = int(pid)
        return roots

    def pass_once(self) -> List[Action]:
        cfg = settings()
        roots = self._roots()
        if not roots:
            return []
        from . import memory_limit

        snap = proc_memory.snapshot()
        self._snap = snap
        found = trees(roots, snap, memory_limit.backend().members, self._detached_pids)
        now = time.monotonic()
        with self._lock:
            self.passes += 1
            self.current = {t.session: t.total for t in found}
            for tree in found:
                peak = self.peaks.get(tree.session)
                if peak is None or tree.total > peak["bytes"]:
                    self.peaks[tree.session] = {"bytes": tree.total, "at": time.time()}
            for name in [n for n in self.peaks if n not in roots]:
                self.peaks.pop(name, None)
            resting = [n for n, until in self._resting.items() if until > now]
        if not cfg["watch"]:
            return []
        used = self._used_pct()
        actions = decide(found, cfg, used, resting)
        for action in actions:
            self._act(action, cfg, used, now)
        return actions

    def _act(self, action: Action, cfg: dict, used: Optional[float], now: float) -> None:
        if action.reason == "harness_over_limit":
            if action.session in self._told_harness:
                return
            self._told_harness.add(action.session)
            cmd = ""
        else:
            self._told_harness.discard(action.session)
            cmd = proc_memory.command(action.pid)
            with self._lock:
                self._resting[action.session] = now + COOLDOWN
            task = self._detached_task_of(action.session, action.pid)
            if task is not None:
                # The process is in a detached window run (claunch-0wuyj):
                # the run ends as a whole, the way a session kill ends it.
                threading.Thread(target=self._end_detached,
                                 args=(action.session, task, action.reason), daemon=True,
                                 name=f"session-memory-kill-{task}").start()
            else:
                threading.Thread(target=self._kill, args=(action.pid,), daemon=True,
                                 name=f"session-memory-kill-{action.pid}").start()
        event = {
            "at": time.time(), "session": action.session, "pid": action.pid,
            "cmd": cmd[:300], "rss": action.rss, "tree": action.tree_total,
            "reason": action.reason, "limit_mb": cfg["limit_mb"],
            "system_pct": cfg["system_pct"], "used_pct": used,
            "ended": action.reason != "harness_over_limit",
        }
        log.warning(
            "session memory watch: %s pid %s (%s, %s) of session %r, tree %s, machine %s%%: %s",
            "ended" if event["ended"] else "over its limit by its harness:",
            action.pid, cmd[:120] or "-", _gb(action.rss), action.session,
            _gb(action.tree_total), "?" if used is None else f"{used:.0f}", action.reason)
        with self._lock:
            self.recent.appendleft(event)
        self._record(event)
        self._tell(action.session, message(action, cmd, cfg, used))

    @staticmethod
    def _detached_pids(session: str) -> List[int]:
        from . import window_tasks

        tasks = window_tasks.current()
        return tasks.pids(session) if tasks is not None else []

    def _detached_task_of(self, session: str, pid: int) -> Optional[str]:
        from . import window_tasks

        tasks = window_tasks.current()
        snap = getattr(self, "_snap", None)
        if tasks is None or snap is None:
            return None

        def parent(p: int) -> Optional[int]:
            proc = snap.get(p)
            return proc.ppid if proc is not None else None

        try:
            return tasks.task_of_pid(session, pid, parent)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _end_detached(session: str, task_id: str, reason: str) -> None:
        from . import window_tasks

        tasks = window_tasks.current()
        if tasks is None:
            return
        try:
            tasks.end(session, task_id, by="session memory watch",
                      reason=f"ended by the session memory watch ({reason})")
        except Exception:  # noqa: BLE001
            log.exception("session memory watch: could not end detached run %s", task_id)

    @staticmethod
    def _end_tree(pid: int) -> None:
        from . import memory_guard

        try:
            _sent, left = memory_guard.end_tree_report(pid, grace=KILL_GRACE)
            if left:
                log.warning("session memory watch: pid %s ended; %s",
                            pid, memory_guard.leftover_line(left))
        except Exception:  # noqa: BLE001
            log.exception("session memory watch: could not end pid %s", pid)

    def _record(self, event: dict) -> None:
        try:
            path = self._events_path
            if path is None:
                from . import paths

                path = paths.daemon_dir() / "session-memory-events.jsonl"
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(event) + "\n")
        except OSError:
            log.warning("session memory watch: could not record an event", exc_info=True)

    def _tell(self, name: str, text: str) -> None:
        loop = self.loop
        if loop is None or loop.is_closed():
            return

        def deliver() -> None:
            try:
                session = self.manager.get(name)
            except Exception:  # noqa: BLE001 - gone since the pass
                return
            send = getattr(session, "deliver", None)
            if callable(send):
                asyncio.ensure_future(send(text))

        try:
            loop.call_soon_threadsafe(deliver)
        except RuntimeError:  # the loop closed
            pass

    # ---- the Settings page ---- #

    def view(self, top: int = 10) -> dict:
        with self._lock:
            current = dict(self.current)
            peaks = {n: dict(p) for n, p in self.peaks.items()}
            recent = list(self.recent)
            passes = self.passes
        ranked = sorted(current.items(), key=lambda kv: kv[1], reverse=True)[:top]
        return {
            "passes": passes,
            "sessions": [
                {"session": n, "bytes": b,
                 "peak_bytes": peaks.get(n, {}).get("bytes", b),
                 "peak_at": peaks.get(n, {}).get("at")}
                for n, b in ranked
            ],
            "recent": recent,
        }


_watch: Optional[SessionMemoryWatch] = None


def install(watch: Optional[SessionMemoryWatch]) -> None:
    """Make ``watch`` the one :func:`current` answers (the daemon's boot)."""
    global _watch
    _watch = watch


def current() -> Optional[SessionMemoryWatch]:
    return _watch


def _kill_guard() -> bool:
    """``daemon.kill_guard`` (daemon/kill_guard.py): shown and set on this card,
    because the guard came out of this watch's notice (claunch-mcd89)."""
    try:
        from .. import store

        return bool(store.daemon_config().get("kill_guard", True))
    except Exception:  # noqa: BLE001
        return True


def state() -> dict:
    """Settings, defaults, ranges, the hard limit's backend and what the
    watch sees: the body of ``GET /api/session-memory-setting``."""
    from . import memory_guard, memory_limit

    watch = _watch
    return {
        **settings(),
        "defaults": dict(DEFAULTS),
        "ranges": {
            "limit_mb": list(LIMIT_MB_RANGE),
            "system_pct": list(SYSTEM_PCT_RANGE),
            "hard_limit_mb": list(HARD_LIMIT_MB_RANGE),
        },
        "kill_guard": _kill_guard(),
        "hard_limit": memory_limit.backend().status(),
        "used_pct": memory_guard.used_pct(),
        "running": watch is not None,
        **(watch.view() if watch is not None else {"passes": 0, "sessions": [], "recent": []}),
    }
