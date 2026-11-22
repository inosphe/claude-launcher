"""Test load that runs outside the measurement window (2026-11-17 incident).

The window (:mod:`.window`) sees only the runs that ask it for a grant. On
2026-11-17 a session ran a repository script that started node:test with
Playwright chromium in five workspaces at once, without a grant: about 166
node processes and 18GB of chromium RSS, swap thrashing, and the daemon's
event loop stalled. The window reported an idle machine the whole time
(``~/.claude-launcher/daemon/diagnosis-2026-11-17-webui-stall.md`` 14-18).
After the session was killed the tree, started with ``setsid nohup``, was
adopted by init and kept running.

This module finds that load. :func:`scan` walks ``/proc`` (Linux only, this
uid only) and keeps the processes whose command line is a test runner and
whose environment carries ``CLAUNCH_SESSION`` but no
``CLAUNCH_WINDOW_GRANT_ID`` -- a managed session's test run that no grant
covers. It groups them by session.

:class:`UnwindowedClock` runs the scan on its own thread every
``window_unwindowed_scan`` seconds (0 = off) and keeps the latest snapshot.
The scan is synchronous file I/O over every process on the machine; on the
event loop it would stall HTTP exactly when the machine is loaded, which is
the failure this module exists to report (diagnosis section 18, problem 1).
Request handlers and the window only read the stored snapshot.

The clock also tells a live session once, per run (session and earliest
start), that its run is outside the window. A held session is not told: a
notice must not wake it (diagnosis section 17).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

SESSION_ENV = "CLAUNCH_SESSION"
GRANT_ENV = "CLAUNCH_WINDOW_GRANT_ID"
INSTANCE_ENV = "CLAUNCH_INSTANCE"

#: The config key: seconds between scans; 0 turns the scanner off.
SCAN_KEY = "window_unwindowed_scan"
DEFAULT_SCAN_INTERVAL = 30.0
#: The config key: whether unwindowed load is charged against the budget.
CHARGE_KEY = "window_charge_unwindowed"

#: The longest command line kept per process / per group sample.
CMD_MAX = 240
#: Pids kept per group in the snapshot (the count is exact regardless).
PIDS_MAX = 64

#: The binaries whose environment is worth reading. Everything else is
#: judged on its command line alone, so the scan reads ``environ`` (the
#: larger file) only for a small share of the processes.
_INTERPRETERS = re.compile(
    r"^(node|nodejs|tsx|bun|deno|python[0-9.]*|pytest|py\.test|vitest|jest|"
    r"chrome|chromium|chromium-browser|headless_shell|chrome-headless-shell)$"
)
_CARGO_TEST = re.compile(r"/target/(?:debug|release)/deps/[^/]+-[0-9a-f]{16}$")
_XDIST_WORKER = "exec(eval(sys.stdin.readline()))"


def supported(proc_root: Path = Path("/proc")) -> bool:
    return sys.platform.startswith("linux") and proc_root.is_dir()


def _read(path: Path, limit: int = 1 << 20) -> Optional[bytes]:
    try:
        with open(path, "rb") as fh:
            return fh.read(limit)
    except OSError:
        return None


def _argv(raw: bytes) -> List[str]:
    return [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]


#: Interpreter options that take the next argument as their value.
_PY_VALUE_OPTS = ("-W", "-X", "-Q")
_PYTEST_SCRIPTS = ("pytest", "py.test", "pytest-script.py")


def _python_pytest(rest: List[str]) -> Optional[Tuple[str, bool]]:
    """``("pytest", True)`` when a python command line runs pytest itself.

    Only what the interpreter executes counts: ``-m pytest``, the xdist
    worker's ``-c`` bootstrap, or a script whose name is pytest. Everything
    after the script (or after ``-m``/``-c``'s value) is that program's own
    arguments, so ``python claunch window run ... -- uv run pytest`` -- the
    wrapper waiting for or holding a grant -- is not a pytest process
    (claunch-xavjh.1: it was listed as unwindowed load).
    """
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "-m" or (a.startswith("-m") and len(a) > 2):
            mod = rest[i + 1] if a == "-m" and i + 1 < len(rest) else a[2:]
            return ("pytest", True) if mod in ("pytest", "py.test") else None
        if a == "-c":
            code = rest[i + 1] if i + 1 < len(rest) else ""
            return ("pytest", True) if _XDIST_WORKER in code else None
        if a == "-" or not a.startswith("-"):
            return ("pytest", True) if os.path.basename(a) in _PYTEST_SCRIPTS else None
        i += 2 if a in _PY_VALUE_OPTS else 1
    return None


def classify(argv: List[str], env: Optional[Dict[str, str]] = None) -> Optional[Tuple[str, bool]]:
    """``(kind, worker)`` for a test-load command line, or None.

    ``worker`` marks a process that runs tests itself (one node:test file
    process, one pytest, one browser): the charge counts those. A chromium
    renderer, GPU or zygote process (``--type=``) is load but not a worker.
    ``env`` lets a node:test child process be recognised: node starts each
    test file as a plain ``node <file>`` with ``NODE_TEST_CONTEXT`` set.
    """
    if not argv:
        return None
    exe = argv[0]
    base = os.path.basename(exe)
    rest = argv[1:]
    if _CARGO_TEST.search(exe):
        return "cargo-test", True
    if base in ("chrome", "chromium", "chromium-browser", "headless_shell",
                "chrome-headless-shell") or "ms-playwright" in exe:
        if not (
            "ms-playwright" in exe
            or "headless_shell" in base
            or any(a.startswith(("--headless", "--remote-debugging-pipe")) for a in rest)
        ):
            return None  # a person's own browser
        worker = not any(a.startswith("--type=") for a in rest)
        return "chromium", worker
    if base.startswith("python") or base in ("pytest", "py.test"):
        if base in ("pytest", "py.test"):
            return "pytest", True
        return _python_pytest(rest)
    if base in ("node", "nodejs", "tsx", "bun", "deno", "vitest", "jest"):
        if base in ("vitest", "jest"):
            return base, True
        joined = " ".join(rest)
        if "/vitest/" in joined or re.search(r"(^|[/ ])vitest(\.m?js)?( |$)", joined):
            return "vitest", True
        if "/jest" in joined or re.search(r"(^|[/ ])jest(\.js)?( |$)", joined):
            return "jest", True
        if "--test" in rest or any(a.startswith("--test-") for a in rest) or (
            base == "tsx" and "--test" in rest
        ):
            return "node-test", True
        if env is not None and env.get("NODE_TEST_CONTEXT"):
            return "node-test", True
        if base == "deno" and rest[:1] == ["test"]:
            return "deno-test", True
        if base == "bun" and rest[:1] == ["test"]:
            return "bun-test", True
        return None
    return None


def _environ(raw: bytes) -> Dict[str, str]:
    env: Dict[str, str] = {}
    for item in raw.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if sep:
            env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env


def _stat(raw: bytes) -> Optional[Tuple[int, int, int]]:
    """``(ppid, starttime ticks, rss pages)`` from ``/proc/<pid>/stat``."""
    text = raw.decode("utf-8", "replace")
    close = text.rfind(")")
    if close < 0:
        return None
    fields = text[close + 2:].split()
    try:
        # After "pid (comm)": state is field 3, so index = field - 3.
        return int(fields[1]), int(fields[19]), int(fields[21])
    except (IndexError, ValueError):
        return None


def _boot_time(proc_root: Path) -> float:
    raw = _read(proc_root / "stat") or b""
    for line in raw.decode("ascii", "replace").splitlines():
        if line.startswith("btime "):
            try:
                return float(line.split()[1])
            except (IndexError, ValueError):
                break
    return 0.0


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def scan(
    proc_root: Path = Path("/proc"),
    *,
    uid: Optional[int] = None,
    platform: Optional[str] = None,
    now: Optional[float] = None,
) -> dict:
    """One pass over ``proc_root``: the unwindowed test load, by session.

    Returns ``{"supported", "scanned_at", "duration_ms", "scanned",
    "groups"}``. Each group: ``session``, ``instance``, ``processes``,
    ``workers``, ``rss_bytes``, ``sample`` (a worker's command line),
    ``started_at``/``started_ts`` (the earliest process), ``pids`` (the
    first :data:`PIDS_MAX`) and ``kinds``. Session liveness is not judged
    here -- the scan runs off the event loop and the session manager is the
    loop's (:meth:`UnwindowedClock.annotate`).
    """
    started = time.monotonic()
    platform = sys.platform if platform is None else platform
    now = time.time() if now is None else now
    if not platform.startswith("linux") or not proc_root.is_dir():
        return {"supported": False, "scanned_at": _iso(now), "duration_ms": 0,
                "scanned": 0, "groups": []}
    uid = os.getuid() if uid is None else uid
    try:
        tick = float(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, ValueError, OSError):
        tick = 100.0
    try:
        page = int(os.sysconf("SC_PAGE_SIZE"))
    except (AttributeError, ValueError, OSError):
        page = 4096
    boot = _boot_time(proc_root)
    own_pid = os.getpid()
    groups: Dict[Tuple[str, str], dict] = {}
    scanned = 0
    try:
        entries = os.listdir(proc_root)
    except OSError:
        entries = []
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == own_pid:
            continue
        pdir = proc_root / name
        try:
            if os.stat(pdir).st_uid != uid:
                continue
        except OSError:
            continue
        scanned += 1
        raw = _read(pdir / "cmdline", 1 << 16)
        if not raw:
            continue
        argv = _argv(raw)
        if not argv:
            continue
        base = os.path.basename(argv[0])
        cheap = classify(argv)
        if cheap is None and not (_INTERPRETERS.match(base) or "ms-playwright" in argv[0]):
            continue
        env_raw = _read(pdir / "environ")
        if env_raw is None:
            continue
        env = _environ(env_raw)
        session = env.get(SESSION_ENV)
        if not session or env.get(GRANT_ENV):
            continue
        kind = cheap or classify(argv, env)
        if kind is None:
            continue
        stat = _stat(_read(pdir / "stat", 4096) or b"")
        if stat is None:
            continue
        ppid, start_ticks, rss_pages = stat
        start_ts = boot + start_ticks / tick if boot else now
        key = (session, env.get(INSTANCE_ENV, ""))
        group = groups.setdefault(key, {
            "session": session,
            "instance": key[1],
            "processes": 0,
            "workers": 0,
            "rss_bytes": 0,
            "sample": "",
            "started_ts": start_ts,
            "pids": [],
            "procs": [],
            "kinds": {},
        })
        group["processes"] += 1
        group["rss_bytes"] += rss_pages * page
        group["kinds"][kind[0]] = group["kinds"].get(kind[0], 0) + 1
        if kind[1]:
            group["workers"] += 1
        group["started_ts"] = min(group["started_ts"], start_ts)
        group["procs"].append(
            (start_ts, pid, ppid, kind[1], " ".join(argv)[:CMD_MAX], rss_pages * page))
    out = []
    for group in groups.values():
        procs = sorted(group.pop("procs"))
        workers = [p for p in procs if p[3]] or procs
        group["sample"] = workers[0][4]
        group["pids"] = [p[1] for p in procs][:PIDS_MAX]
        # Every process, for the window's charge (holder pids are taken out
        # there); internal, stripped from the API view.
        group["members"] = [[p[1], p[2], bool(p[3]), p[5]] for p in procs]
        group["started_at"] = _iso(group["started_ts"])
        group["started_ts"] = round(group["started_ts"], 1)
        out.append(group)
    out.sort(key=lambda g: (-g["workers"], g["session"]))
    return {
        "supported": True,
        "scanned_at": _iso(now),
        "scanned_ts": now,
        "duration_ms": round((time.monotonic() - started) * 1000.0, 1),
        "scanned": scanned,
        "groups": out,
    }


def uncovered_members(group: dict, covered) -> Optional[list]:
    """The group's member rows no window grant covers, or None without rows.

    A holder's or waiter's pid, and every member descending from one, is the
    window's: the pytest plugin acquires inside the pytest process, whose
    ``/proc/<pid>/environ`` (fixed at exec) never shows the grant, and a
    waiting pytest is queued, not running outside the window.
    """
    members = group.get("members") or []
    if not members:
        return None
    parent = {int(m[0]): int(m[1]) for m in members}

    def windowed(pid: int) -> bool:
        seen = set()
        while pid and pid not in seen:
            if pid in covered:
                return True
            seen.add(pid)
            pid = parent.get(pid, 0)
        return False

    return [m for m in members if not windowed(int(m[0]))]


def notice_block(group: dict) -> str:
    """The one notice a live session gets for an unwindowed run."""
    mib = int(group.get("rss_bytes") or 0) // (1 << 20)
    return (
        "[claunch window] Your test run is outside the machine test window.\n"
        f"The daemon sees {group.get('processes')} test process(es) "
        f"({group.get('workers')} worker(s), {mib} MiB RSS) under this session "
        f"with no window grant, started {group.get('started_at')}:\n"
        f"  {group.get('sample')}\n"
        "Other sessions' grants now wait on this load. Stop it, and run it "
        "again inside the window:\n"
        "  claunch window run --workers N -- <cmd>\n"
        "(N = the parallelism the command uses; `claunch window status` shows "
        "the budget.)"
    )


class UnwindowedClock:
    """Scan on a worker thread, keep the snapshot, notify sessions once.

    ``interval`` returns the seconds between scans (0 = off) and is read
    on its thread before each scan, so a config edit lands without a
    restart. ``scanner`` is :func:`scan` by default; tests inject one.
    """

    def __init__(
        self,
        manager,
        *,
        interval: Optional[Callable[[], float]] = None,
        scanner: Optional[Callable[[], dict]] = None,
        instance: Optional[str] = None,
        notify: bool = True,
        charge: Optional[Callable[[], bool]] = None,
        covered: Optional[Callable[[], set]] = None,
    ) -> None:
        self.manager = manager
        self._interval_src = interval or _interval_from_config
        self._scanner = scanner or scan
        self._charge_src = charge or charge_enabled_from_config
        self._instance = instance
        self._notify = notify
        #: The pids the window holds or queues (``TestWindow.covered_pids``);
        #: a group made only of those is not told it runs outside the window.
        self._covered_src = covered
        self._snapshot: Optional[dict] = None
        self._interval_seen = DEFAULT_SCAN_INTERVAL
        #: (session, instance, started_ts) already told.
        self._told: set = set()
        self._task: Optional[asyncio.Task] = None
        self._executor: Optional[concurrent.futures.ThreadPoolExecutor] = None

    # ---- what the window and the API read -------------------------------- #

    def snapshot(self) -> Optional[dict]:
        """The latest snapshot, or None before the first scan / when off.

        A snapshot older than three intervals (a stalled scanner) is
        withheld: a charge from load that may have ended long ago would
        hold the queue on a guess.
        """
        snap = self._snapshot
        if snap is None:
            return None
        age = time.time() - float(snap.get("scanned_ts") or 0)
        if age > max(3 * self._interval_seen, 120.0):
            return None
        return snap

    def view(self, covered=None) -> dict:
        """The snapshot as ``GET /api/window`` shows it.

        ``covered`` -- the window's holder and waiter pids -- takes out what
        the window already has: a group whose every member descends from one
        is dropped (counted in ``windowed``), and a partly covered group
        shows only its uncovered processes. The notice and the charge left
        those out since d3ea47a37; the list kept showing them as load
        "outside the window" (claunch-xavjh.1).
        """
        snap = self.snapshot()
        if snap is None:
            # No file is touched here: this runs on the loop.
            return {"enabled": self._interval_seen > 0,
                    "supported": sys.platform.startswith("linux"),
                    "scanned_at": None, "groups": [], "windowed": 0}
        groups = []
        windowed = 0
        for g in snap.get("groups") or []:
            row = {k: v for k, v in g.items() if k != "members"}
            if covered:
                left = uncovered_members(g, covered)
                if left is not None:
                    if not left:
                        windowed += 1
                        continue
                    if len(left) != len(g.get("members") or []):
                        row["processes"] = len(left)
                        row["workers"] = sum(1 for m in left if m[2])
                        row["pids"] = [int(m[0]) for m in left][:PIDS_MAX]
            groups.append(row)
        return {
            "enabled": True,
            "supported": snap.get("supported", False),
            "scanned_at": snap.get("scanned_at"),
            "duration_ms": snap.get("duration_ms"),
            "interval": self._interval_seen,
            "charge": snap.get("charge", True),
            "groups": groups,
            "windowed": windowed,
        }

    # ---- the loop side ----------------------------------------------------- #

    def annotate(self, snap: dict) -> dict:
        """Add ``alive`` / ``orphan`` from the session manager (loop side)."""
        here = self._instance
        if here is None:
            from . import paths
            here = paths.instance()
        for group in snap.get("groups") or []:
            alive: Optional[bool]
            held = False
            if (group.get("instance") or "") != here:
                alive = None  # another daemon instance's session
            elif self.manager is None:
                alive = None
            else:
                try:
                    session = self.manager.get(group["session"])
                except Exception:
                    session = None
                alive = session is not None and not getattr(session, "exited", False)
                held = bool(session is not None and getattr(session, "held_at", None))
            group["alive"] = alive
            group["held"] = held
            group["orphan"] = alive is False and not held
        return snap

    def accept(self, snap: dict) -> List[dict]:
        """Store an annotated snapshot; return the groups to notify now."""
        self._snapshot = snap
        covered: set = set()
        if self._covered_src is not None:
            try:
                covered = set(self._covered_src())
            except Exception:  # a notice is never worth a broken clock
                log.exception("window: covered pids unreadable")
        due = []
        current = set()
        for group in snap.get("groups") or []:
            key = (group["session"], group.get("instance") or "", group.get("started_ts"))
            current.add(key)
            if not group.get("alive") or group.get("held") or key in self._told:
                continue
            left = uncovered_members(group, covered)
            if left is not None and not left:
                continue  # all of it is a window holder's or waiter's
            due.append(group)
        # Forget runs that ended, so the set stays as small as the load.
        self._told &= current
        return due

    async def _tell(self, group: dict) -> None:
        key = (group["session"], group.get("instance") or "", group.get("started_ts"))
        try:
            session = self.manager.get(group["session"])
        except Exception:
            return
        if getattr(session, "exited", False) or getattr(session, "held_at", None):
            return  # never wake a held session for this
        try:
            # queue_delivery, not deliver: a clock that awaited a draft in
            # the terminal would stop scanning for the whole machine.
            accepted = bool(session.queue_delivery(notice_block(group)))
        except Exception:
            log.exception("unwindowed-load notice to %r failed", group["session"])
            return
        if accepted:
            self._told.add(key)
            log.info("window: unwindowed test load notice queued for %r (%d procs)",
                     group["session"], group.get("processes") or 0)

    def _scan_once(self) -> dict:
        """The scan and the charge switch, both read on the worker thread."""
        snap = self._scanner()
        snap["charge"] = bool(self._charge_src())
        return snap

    async def tick(self) -> None:
        loop = asyncio.get_running_loop()
        if self._executor is None:
            self._executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="window-unwindowed")
        interval = await loop.run_in_executor(self._executor, self._interval_src)
        self._interval_seen = float(interval or 0)
        if self._interval_seen <= 0:
            self._snapshot = None
            return
        snap = await loop.run_in_executor(self._executor, self._scan_once)
        due = self.accept(self.annotate(snap))
        if self._notify and self.manager is not None:
            for group in due:
                await self._tell(group)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def shutdown(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._executor is not None:
            self._executor.shutdown(wait=False)
            self._executor = None

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("window unwindowed-load scan failed")
            await asyncio.sleep(self._interval_seen if self._interval_seen > 0
                                else DEFAULT_SCAN_INTERVAL)


def _interval_from_config() -> float:
    from .. import store
    try:
        return max(0.0, float(store.daemon_config().get(SCAN_KEY, DEFAULT_SCAN_INTERVAL)))
    except Exception:
        return DEFAULT_SCAN_INTERVAL


def charge_enabled_from_config() -> bool:
    from .. import store
    try:
        return bool(store.daemon_config().get(CHARGE_KEY, True))
    except Exception:
        return True
