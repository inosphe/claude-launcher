"""Memory-pressure guards of the daemon (claunch-eqhdk, claunch-44qww,
claunch-yl2gy).

On 2026-11-17 and 2026-11-19 the machine ran out of memory twice: test runs
outside the window (gds6 node:test, 166 processes) and a broadcast that woke
185 held sessions (217 claude processes in 23 minutes) pushed it into swap,
and the daemon's loop stalled for seconds to minutes at a time while the
kernel paged. Nothing in the daemon looked at memory before starting more.

Two thresholds, read off the machine's used share of physical memory
(``(total - available) / total``):

* :func:`admit_pct` (``daemon.memory_admit_pct``, default :data:`ADMIT_PCT`
  90%, set on the web Settings page) -- the daemon refuses to start more: a new session,
  a restore of a paused, held or killed one (every path goes through
  ``SessionManager.launch``), and a new sweep grant of the measurement window
  (``WindowManager.acquire``; the delayed-sweep clock does not claim a job).
  An agent's spawn that is refused this way is not answered with an error but
  waits: the spawn gate files the request, asks the person as well, and the
  guard's clock creates it on the first reading below the limit
  (``MemoryGuardClock.on_free``, claunch-gdy6i).
* :data:`KILL_PCT` (90%) -- :class:`MemoryGuardClock` ends every run that
  holds the measurement window (its whole process tree) and takes its grant
  back. A new sweep grant is refused at the lower of the two limits, so a
  grant is never made at a reading the clock would end it at.

The reading is cached for :data:`CACHE_TTL` seconds: a boot that restores a
fleet asks once per session. A platform where memory cannot be read is never
refused -- the guard is a brake, and an unreadable gauge must not stop the
daemon from doing its work.

Tests replace the reader with :func:`set_reader` (``tests/conftest.py`` pins
it to "unknown" for every test, so a full machine does not fail the suite).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
import time
from typing import Callable, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

#: Default of ``daemon.memory_admit_pct``: at or above this used share
#: (percent) nothing new is started.
ADMIT_PCT = 90.0
#: The range the setting accepts (the web Settings page and its PUT).
MIN_ADMIT_PCT = 50.0
MAX_ADMIT_PCT = 100.0
#: At or above this used share the window holders are ended.
KILL_PCT = 90.0
#: Seconds one reading is reused.
CACHE_TTL = 2.0
#: Seconds between the clock's readings.
POLL = 5.0
#: Seconds a SIGTERMed process tree is given before SIGKILL.
KILL_GRACE = 5.0
#: The first wait after an automatic relaunch is refused for memory, doubled
#: on each refusal after that up to :data:`BACKOFF_MAX` (claunch-oq0a8
#: follow-up): 30s, 1m, 2m, ... 32m, 60m, 60m. Memory is not short forever,
#: so the retries go on; a launch that gets through clears it.
BACKOFF_FIRST = 30.0
BACKOFF_MAX = 3600.0


def backoff_delay(attempts: int) -> float:
    """Seconds to wait after the ``attempts``-th refusal in a row."""
    if attempts <= 0:
        return 0.0
    return min(BACKOFF_MAX, BACKOFF_FIRST * (2.0 ** min(attempts - 1, 32)))

Reading = Optional[Tuple[int, int]]  # (total bytes, available bytes)


def _read_platform() -> Reading:
    """``(total, available)`` bytes of physical memory, or None."""
    from . import sysperf

    psutil = sysperf._psutil()
    if psutil is not None:
        vm = psutil.virtual_memory()
        return int(vm.total), int(vm.available)
    if sys.platform == "win32":  # pragma: no cover - Windows only
        reading = sysperf.read_win32()
        return int(reading["mem_total"]), int(reading["mem_available"])
    with open("/proc/meminfo", encoding="ascii", errors="replace") as fh:
        mem = sysperf.parse_meminfo(fh.read())
    return int(mem["mem_total"]), int(mem["mem_available"])


_reader: Callable[[], Reading] = _read_platform
_cache: Tuple[float, Optional[float]] = (0.0, None)
_cache_set = False


def set_reader(reader: Optional[Callable[[], Reading]]) -> None:
    """Replace how memory is read (tests); None restores the platform's."""
    global _reader, _cache, _cache_set
    _reader = reader if reader is not None else _read_platform
    _cache, _cache_set = (0.0, None), False


def used_pct(*, fresh: bool = False) -> Optional[float]:
    """The used share of physical memory in percent, or None when unknown."""
    global _cache, _cache_set
    now = time.monotonic()
    if not fresh and _cache_set and now - _cache[0] < CACHE_TTL:
        return _cache[1]
    try:
        reading = _reader()
    except Exception:  # noqa: BLE001 - an unreadable gauge refuses nothing
        log.debug("memory reading failed", exc_info=True)
        reading = None
    pct: Optional[float] = None
    if reading:
        total, available = reading
        if total > 0:
            pct = max(0.0, min(100.0, (total - available) * 100.0 / total))
    _cache, _cache_set = (now, pct), True
    return pct


def admit_pct() -> float:
    """The admission limit in percent: ``daemon.memory_admit_pct`` as saved
    (read on every call, so a change applies without a restart), else
    :data:`ADMIT_PCT`. A value outside the accepted range is clamped into it."""
    try:
        from .. import store

        raw = store.daemon_config().get("memory_admit_pct", ADMIT_PCT)
        value = float(raw)
    except Exception:  # noqa: BLE001 - an unreadable setting keeps the default
        return ADMIT_PCT
    if value != value:  # NaN
        return ADMIT_PCT
    return max(MIN_ADMIT_PCT, min(MAX_ADMIT_PCT, value))


def admission_refusal(action: str, *, fresh: bool = False,
                      sweep: bool = False) -> Optional[str]:
    """Why ``action`` (a new session, a restore, a new sweep) is refused
    under memory pressure, or None when it may go ahead.

    ``fresh`` reads the machine now instead of reusing a reading up to
    :data:`CACHE_TTL` seconds old. The launch takes the reading that way
    (:meth:`manager.SessionManager._admit_launch`): a wait released on a low
    reading must not start its session on that same reading if the pressure
    came back before the spawn (claunch-gdy6i.1).

    ``sweep`` caps the limit at :data:`KILL_PCT`: a sweep granted above it
    would be ended by the clock on its next tick."""
    pct = used_pct(fresh=fresh)
    limit = admit_pct()
    if sweep:
        limit = min(limit, KILL_PCT)
    if pct is None or pct < limit:
        return None
    return (
        f"memory pressure: {pct:.0f}% of physical memory is in use "
        f"(the limit for starting {action} is {limit:.0f}%) -- not started. "
        "Free memory (end idle sessions or test runs) and try again."
    )


# --------------------------------------------------------------------- #
# ending process trees
# --------------------------------------------------------------------- #


def _tree_children(entries) -> Dict[int, List[int]]:
    """``{ppid: [pid, ...]}`` from ``[(pid, ppid, born), ...]``.

    A child born before its listed parent is a pid the parent's entry was
    reused for, not a descendant, and is left out (claunch-iw67w). ``born``
    is None when unreadable -- the child is kept rather than guessed away."""
    born = {pid: b for pid, _, b in entries if b is not None}
    kids: Dict[int, List[int]] = {}
    for pid, ppid, b in entries:
        pb = born.get(ppid)
        if b is not None and pb is not None and b < pb:
            continue
        kids.setdefault(ppid, []).append(pid)
    return kids


def _win_process_snapshot() -> list:
    """``[(pid, ppid, born), ...]`` for every process on Windows, read from a
    Toolhelp32 snapshot and ``GetProcessTimes`` (no psutil: the daemon's tool
    environment has none, claunch-iw67w). ``born`` is the creation time in
    100 ns FILETIME ticks, None when it cannot be read. Empty when the
    snapshot cannot be taken."""
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32FirstW.restype = wintypes.BOOL
        k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32NextW.restype = wintypes.BOOL
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(FILETIME),
            ctypes.POINTER(FILETIME),
            ctypes.POINTER(FILETIME),
            ctypes.POINTER(FILETIME),
        ]
        k32.GetProcessTimes.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
    except Exception:  # noqa: BLE001 -- no kernel32: no tree
        return []
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    invalid = ctypes.c_void_p(-1).value
    if not snap or snap == invalid:
        return []
    out: list = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            pid = int(entry.th32ProcessID)
            born = None
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if h:
                created, exited, kernel, user = FILETIME(), FILETIME(), FILETIME(), FILETIME()
                if k32.GetProcessTimes(h, ctypes.byref(created), ctypes.byref(exited),
                                       ctypes.byref(kernel), ctypes.byref(user)):
                    born = (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
                k32.CloseHandle(h)
            out.append((pid, int(entry.th32ParentProcessID), born))
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return out


def _win_children_map() -> Dict[int, List[int]]:
    return _tree_children(_win_process_snapshot())


def _table() -> Tuple[Dict[int, List[int]], Dict[int, Optional[int]]]:
    """``(children map, birth time by pid)`` for every process this platform
    lists. A birth time is whatever the platform counts in (psutil's
    ``create_time`` seconds, the Toolhelp32 FILETIME ticks, the ``/proc``
    starttime ticks): equal values mean the same process; None is unreadable."""
    from . import sysperf

    psutil = sysperf._psutil()
    if psutil is not None:
        entries: list = []
        for proc in psutil.process_iter(["pid", "ppid"]):
            with contextlib.suppress(Exception):
                born = None
                with contextlib.suppress(Exception):
                    born = proc.create_time()
                entries.append((int(proc.info["pid"]), int(proc.info["ppid"] or 0), born))
        return _tree_children(entries), {pid: b for pid, _, b in entries}
    if sys.platform == "win32":
        # No psutil and no /proc: Toolhelp32 (claunch-iw67w). Without it the
        # map was empty and every "tree" was its root alone.
        entries = _win_process_snapshot()
        return _tree_children(entries), {pid: b for pid, _, b in entries}
    try:
        names = os.listdir("/proc")
    except OSError:
        return {}, {}
    entries = []
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", encoding="ascii", errors="replace") as fh:
                stat = fh.read()
        except OSError:
            continue
        # The command name may hold spaces and parentheses; after the last
        # ')' come state, ppid, ... and starttime (field 22, rest[19]).
        rest = stat[stat.rfind(")") + 2:].split()
        if len(rest) > 1 and rest[1].isdigit():
            born = int(rest[19]) if len(rest) > 19 and rest[19].isdigit() else None
            entries.append((int(name), int(rest[1]), born))
    return _tree_children(entries), {pid: b for pid, _, b in entries}


def _children_map() -> Dict[int, List[int]]:
    """``{ppid: [pid, ...]}`` of every process this platform lists."""
    return _table()[0]


def _same(born: Dict[int, Optional[int]], first: Dict[int, Optional[int]], p: int) -> bool:
    """Is pid ``p`` in ``born`` still the process ``first`` recorded for it?
    A pid missing from the snapshot, with another birth time, or with a birth
    time unreadable in either reading (None) is not: identity that cannot be
    confirmed is never acted on (claunch-iw67w review (a))."""
    if p not in born or p not in first:
        return False
    return born[p] is not None and first[p] is not None and born[p] == first[p]


def process_tree(pid: int) -> List[int]:
    """``pid`` and every descendant, parents first."""
    if pid <= 0:
        return []
    kids = _table()[0]
    out: List[int] = []
    todo = [pid]
    seen = set()
    while todo:
        cur = todo.pop(0)
        if cur in seen:
            continue
        seen.add(cur)
        out.append(cur)
        todo.extend(kids.get(cur, []))
    return out


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        # Signal 0 is CTRL_C_EVENT on Windows (claunch-ud8ih): not a probe.
        from ..daemon_client import process_alive

        return bool(process_alive(pid))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def end_tree_report(pid: int, *, grace: float = KILL_GRACE) -> Tuple[int, List[int]]:
    """SIGTERM ``pid`` and its descendants, then SIGKILL what is left after
    ``grace`` seconds. Reads the tree once more after the kill: a descendant
    spawned meanwhile is killed too, and what is still alive is answered as
    ``left`` -- ``(signalled, left)``. Only ``pid`` and its descendants are
    ever included; this process is never one of them.

    Each pid is remembered with its birth time from the first snapshot, and
    the SIGKILL and the re-read act on a pid only while it is still that
    process: Windows reuses pids quickly, and a reused root pid's new
    children are no descendants of this tree (claunch-iw67w review). A root
    that is gone or now another process ends the re-read: nothing new is
    added, and only the first tree's survivors are reported. Blocking: run
    it off the event loop."""
    if pid <= 0 or pid == os.getpid():
        return 0, []
    me = os.getpid()
    kids, born = _table()
    tree: List[int] = []
    todo = [pid]
    seen: set = set()
    while todo:
        cur = todo.pop(0)
        if cur in seen or cur == me:
            continue
        seen.add(cur)
        tree.append(cur)
        todo.extend(kids.get(cur, []))
    if not tree:
        return 0, []
    first: Dict[int, Optional[int]] = {p: born.get(p) for p in tree}
    sent = 0
    for p in tree:
        with contextlib.suppress(OSError):
            os.kill(p, signal.SIGTERM)
            sent += 1
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        _k, now = _table()
        if not any(_same(now, first, p) and _alive(p) for p in tree):
            break
        time.sleep(0.2)
    kill = getattr(signal, "SIGKILL", signal.SIGTERM)
    _k, now = _table()
    for p in tree:
        if _same(now, first, p) and _alive(p):
            with contextlib.suppress(OSError):
                os.kill(p, kill)
    # Read the tree again: descendants whose parent went down mid-kill (or
    # that were started after the snapshot) are in this one -- only under a
    # parent that is still the process first seen, and only while the root is.
    kids2, now = _table()
    extra: List[int] = []
    if _same(now, first, pid):
        root_born = first[pid]
        todo = [pid]
        walked: set = set()
        while todo:
            cur = todo.pop(0)
            if cur in walked or not _same(now, first, cur):
                continue
            walked.add(cur)
            for c in kids2.get(cur, []):
                if c == me or c in seen:
                    continue
                cb = now.get(c)
                if root_born is not None and cb is not None and cb < root_born:
                    continue
                seen.add(c)
                first[c] = cb
                extra.append(c)
                with contextlib.suppress(OSError):
                    os.kill(c, kill)
                todo.append(c)
    deadline = time.monotonic() + 1.0
    while True:
        _k, now = _table()
        left = [p for p in seen if _same(now, first, p) and _alive(p)]
        if not left or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    return sent, left


def end_tree(pid: int, *, grace: float = KILL_GRACE) -> int:
    """SIGTERM ``pid`` and its descendants, then SIGKILL what is left after
    ``grace`` seconds. Returns how many processes were signalled. Blocking:
    run it off the event loop."""
    return end_tree_report(pid, grace=grace)[0]


def _ender_report(result) -> Tuple[int, List[int]]:
    """``(signalled, left)`` from an ender's answer: :func:`end_tree_report`'s
    pair, or a plain count from an injected ender."""
    if isinstance(result, tuple):
        return int(result[0]), list(result[1])
    return int(result or 0), []


# --------------------------------------------------------------------- #
# the clock
# --------------------------------------------------------------------- #


def leftover_line(left) -> str:
    """The line a reclaim notice carries when descendants stayed alive."""
    return "자식 남음: pid " + ", ".join(str(p) for p in left)


#: The most leftover processes one parent signal names (the rest only
#: counted): the line is typed into the parent's terminal and thread.
LEFTOVER_NAMES = 3
#: Longest command line a leftover line carries; longer ones are cut with an
#: ellipsis marker (the line can carry paths or tokens).
LEFTOVER_CMDLINE = 160


def _cut_cmdline(text: str) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= LEFTOVER_CMDLINE:
        return text
    return text[: LEFTOVER_CMDLINE - 1].rstrip() + "…"


def leftover_processes_line(procs) -> str:
    """The line for the processes a memory reclaim left alive, as the
    window's leftover record describes them (pid, image name, command line
    cut to :data:`LEFTOVER_CMDLINE`; at most :data:`LEFTOVER_NAMES` named,
    the rest counted; claunch-brdp5). ``procs`` are
    :func:`window.describe_process` answers or bare pids."""
    items = list(procs or [])
    parts = []
    for p in items[:LEFTOVER_NAMES]:
        if isinstance(p, dict):
            text = f"pid {p.get('pid')} {p.get('name') or '?'}"
            if p.get("cmdline"):
                text += f" ({_cut_cmdline(p['cmdline'])})"
        else:
            text = f"pid {p}"
        parts.append(text)
    line = "leftover: " + "; ".join(parts)
    more = len(items) - len(parts)
    if more > 0:
        line += f"; +{more} more"
    return line


def holder_notice(holder: dict, pct: float, left=()) -> str:
    """What the holder's session is told when its run was ended. ``left`` are
    descendants still alive after the kill (claunch-iw67w)."""
    return "\n".join([
        "---",
        "# claunch window: test run ended under memory pressure -- "
        "machine-generated, not typed by the user",
        f"grant: {holder.get('grant_id') or '?'} ({holder.get('cls') or '?'})",
        f"label: {holder.get('label') or 'no label'}",
        f"memory: {pct:.0f}% of physical memory in use (limit {KILL_PCT:.0f}%)",
        "The daemon ended this run's process tree and took the window back. "
        "Its result is not a verdict. Do not rerun it until memory is free "
        "again; new sweeps are refused above "
        f"{min(admit_pct(), KILL_PCT):.0f}%.",
        *([leftover_line(left)] if left else []),
        "---",
    ])


class MemoryGuardClock:
    """At or above :data:`KILL_PCT`, end every run holding the window.

    Below :func:`admit_pct` it also calls the hooks registered with
    :meth:`on_free`: creations the guard refused and filed as waiting are
    made then, without waiting for the person who was asked to allow them
    (claunch-gdy6i).

    Only this daemon instance's holders with a pid are ended: a pid-less
    grant (``claunch window acquire`` from a shell) has no process to end,
    and another instance's entries are that daemon's to judge.
    """

    def __init__(self, window, manager=None, *, poll: float = POLL,
                 ender: Optional[Callable[[int], int]] = None) -> None:
        self.window = window
        self.manager = manager
        self.poll = poll
        self._ender = ender or end_tree_report
        self._task: Optional[asyncio.Task] = None
        self._free_hooks: List[Callable[[float], object]] = []

    def on_free(self, hook: Callable[[float], object]) -> None:
        """Call ``hook(pct)`` on every tick whose reading is below
        :func:`admit_pct`. It may be a coroutine function; one that raises
        is logged and does not stop the next."""
        self._free_hooks.append(hook)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def shutdown(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.poll)
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("memory guard tick failed")

    async def _memory_freed(self, pct: float) -> None:
        for hook in list(self._free_hooks):
            try:
                result = hook(pct)
                if asyncio.iscoroutine(result):
                    await result
            except Exception:  # noqa: BLE001 - one hook must not stop the next
                log.exception("memory guard: a free-memory hook failed")

    async def tick(self) -> List[dict]:
        """One reading; returns the holders ended (empty below the limit)."""
        pct = used_pct(fresh=True)
        if pct is not None and pct < admit_pct():
            await self._memory_freed(pct)
        if pct is None or pct < KILL_PCT:
            return []
        ended: List[dict] = []
        for holder in self.window.memory_victims():
            pid = int(holder.get("pid") or 0)
            try:
                count, left = _ender_report(await asyncio.to_thread(self._ender, pid))
            except Exception:  # noqa: BLE001 - the next holder still goes
                log.exception("memory guard: could not end pid %s", pid)
                continue
            self.window.evict(holder["grant_id"], end="memory", left=left)
            log.warning(
                "memory guard: %.0f%% memory in use; ended window holder %s "
                "(%s, session %s, pid %s, %d process(es))%s: %s",
                pct, holder.get("grant_id"), holder.get("cls"),
                holder.get("session") or holder.get("requested_by") or "-",
                pid, count, f", {leftover_line(left)}" if left else "",
                holder.get("label") or "",
            )
            ended.append(holder)
            await self._tell(holder, pct, left)
        return ended

    async def _tell(self, holder: dict, pct: float, left=()) -> None:
        name = str(holder.get("session") or "")
        if not name or self.manager is None:
            return
        try:
            session = self.manager.get(name)
        except Exception:  # noqa: BLE001 - no such session
            return
        if not getattr(session, "exited", False):
            with contextlib.suppress(Exception):
                await session.deliver(holder_notice(holder, pct, left))
        await self._tell_parent(session, holder, pct, left)

    async def _tell_parent(self, session, holder: dict, pct: float, left=()) -> None:
        """Tell the holder session's parent that its child's run was ended and
        the window reclaimed -- only when the child's ``to_parent`` and the
        parent's ``from_children`` both name ``window-reclaimed``
        (claunch-0d6c2 acceptance 5). The signal restarts the same wait's
        stalled clock so the same event is not told twice."""
        from . import child_restart, child_signals, session_state

        sdef = getattr(session, "sdef", None)
        parent = str(getattr(sdef, "parent", "") or "")
        cwd = str(getattr(sdef, "cwd", "") or "")
        name = str(getattr(sdef, "name", "") or "")
        if not parent or not cwd or not session_state.notify_enabled(sdef):
            return
        try:
            parent_sess = self.manager.get(parent)
        except Exception:  # noqa: BLE001 - no parent session
            return
        parent_sdef = getattr(parent_sess, "sdef", None)
        if not session_state.notify_enabled(parent_sdef):
            return
        parent_cwd = str(getattr(parent_sdef, "cwd", "") or "")
        child_decl = child_signals.to_parent_of(cwd, name)
        parent_decl = child_signals.from_children_of(parent_cwd, parent) if parent_cwd else {}
        if not child_signals.allowed("window-reclaimed", child_decl, parent_decl):
            return
        runs = child_restart.live_runs(cwd, name)
        if runs:
            main_scope, _main = runs[0]
            inner_scope, inner = runs[-1]
            wait_names = child_restart._wait_of(inner)
            on = child_signals.run_wait_line(wait_names, inner_scope)
            issue = (child_signals.issue_of(cwd, inner_scope)
                     or child_signals.issue_of(cwd, main_scope))
        else:
            on, issue = "", ""
        line = child_signals.signal_summary_line("window-reclaimed", name, on, issue)
        extra = [f"grant: {holder.get('grant_id') or '?'} ({holder.get('cls') or '?'})",
                 f"label: {holder.get('label') or '-'}",
                 f"memory: {pct:.0f}% of physical memory in use"]
        # claunch-brdp5: the window keeps what the reclaim could not end as a
        # leftover record (pid, birth time, image name now); the parent's
        # notice carries those processes by pid and name.
        procs = []
        if left:
            with contextlib.suppress(Exception):
                gid = holder.get("grant_id")
                for view in self.window.leftovers():
                    if view.get("grant_id") == gid:
                        procs = list(view.get("processes") or [])
        if procs:
            extra.append(leftover_processes_line(procs))
        elif left:
            extra.append(leftover_line(left))
        policy = child_signals.receiver_policy(parent_decl)
        sent = False
        if policy["deliver"] == "task":
            sent = child_signals.deliver_tasks(
                parent_cwd, parent, policy["task"],
                [{"signal": "window-reclaimed", "child": name, "on": on,
                  "issue": issue, "line": line}])
        text = child_signals.signal_block(
            "window-reclaimed", name, on=on, issue=issue, extra=extra,
            protocol=("your child session's run was ended under memory pressure and "
                      "its window was reclaimed; the run's result is not a verdict. "
                      "Note it and decide whether to rerun."))
        if not sent:
            sent = child_restart._deliver(self.manager, parent, text)
        if sent:
            session_state.request_run_wait_reset(name)
