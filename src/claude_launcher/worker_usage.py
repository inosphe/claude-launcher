"""The load the worker's own leases put on the machine.

``worker_policy.evaluate`` judges a workstation's free CPU and memory without
the worker's own share (``Reading.own_cpu_pct``, ``Reading.own_mem_mb``), so a
running lease does not make the machine look busy to the next one. This module
measures that share: the process trees under each running lease's processes
(``uv sync``, pytest and its xdist workers).

Units match ``Reading.cpu_pct``: percent of the whole machine -- the CPU time
the trees used between two samples, divided by the wall time and by the
number of logical CPUs, times 100. Memory is the trees' resident set in MiB.

A process table comes from psutil when it is importable, else procfs (Linux,
WSL). Where neither exists (Windows or macOS without psutil) the share is 0
and :attr:`UsageMeter.source` says so; the policy then sees the whole load.
The table reader is injectable so every branch runs on any host.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, Optional, Tuple

#: pid -> (parent pid, CPU seconds used so far, resident bytes)
Table = Dict[int, Tuple[int, float, int]]


def psutil_table(psutil) -> Table:
    out: Table = {}
    for proc in psutil.process_iter(["pid", "ppid"]):
        try:
            times = proc.cpu_times()
            rss = proc.memory_info().rss
            out[proc.info["pid"]] = (proc.info["ppid"] or 0,
                                     float(times.user + times.system), int(rss))
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return out


def parse_proc_stat(text: str, tick: float, page: int) -> Optional[Tuple[int, float, int]]:
    """``/proc/<pid>/stat`` -> (ppid, CPU seconds, resident bytes). The
    command name is in parentheses and may hold spaces, so the fields are
    counted from the last ``)``."""
    end = text.rfind(")")
    if end < 0:
        return None
    fields = text[end + 2:].split()
    # fields[0] is the state (field 3); ppid is 4, utime 14, stime 15, rss 24.
    try:
        ppid = int(fields[1])
        cpu = (int(fields[11]) + int(fields[12])) * tick
        rss = int(fields[21]) * page
    except (IndexError, ValueError):
        return None
    return ppid, cpu, rss


def procfs_table(root: Path = Path("/proc")) -> Table:
    try:
        tick = 1.0 / os.sysconf("SC_CLK_TCK")
        page = os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, ValueError, OSError):
        tick, page = 0.01, 4096
    out: Table = {}
    for entry in root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            row = parse_proc_stat((entry / "stat").read_text(), tick, page)
        except OSError:
            continue
        if row is not None:
            out[int(entry.name)] = row
    return out


def default_reader() -> Tuple[Optional[Callable[[], Table]], str]:
    try:
        import psutil  # type: ignore[import-not-found]
    except ImportError:
        psutil = None
    if psutil is not None:
        return (lambda: psutil_table(psutil)), "psutil"
    if Path("/proc/self/stat").exists():
        return procfs_table, "procfs"
    return None, "none: no psutil and no procfs on this platform; own load counts as 0"


def descendants(table: Table, roots: Iterable[int]) -> set:
    children: Dict[int, list] = {}
    for pid, (ppid, _, _) in table.items():
        children.setdefault(ppid, []).append(pid)
    seen: set = set()
    stack = [r for r in roots if r in table]
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        stack.extend(children.get(pid, ()))
    return seen


class UsageMeter:
    """Successive samples of the trees under ``roots``. The first sample has
    no interval to divide by and reports 0 % CPU; each later one reports the
    CPU used since the one before. A process that appears between samples is
    counted from 0, one that disappears drops out."""

    def __init__(self, reader: Optional[Callable[[], Table]] = None, *,
                 source: Optional[str] = None,
                 cpus: Optional[int] = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if reader is None and source is None:
            reader, source = default_reader()
        self._reader = reader
        self.source = source or "injected"
        self._cpus = cpus or os.cpu_count() or 1
        self._clock = clock
        self._last: Dict[int, float] = {}
        self._at: Optional[float] = None

    def sample(self, roots: Iterable[int]) -> Tuple[float, float]:
        """``(own_cpu_pct, own_mem_mb)`` for the trees under ``roots`` now."""
        roots = [int(r) for r in roots if r]
        now = self._clock()
        if self._reader is None or not roots:
            self._last, self._at = {}, now
            return 0.0, 0.0
        try:
            table = self._reader()
        except Exception:  # noqa: BLE001 -- a racing table read: no figure this round
            return 0.0, 0.0
        tree = descendants(table, roots)
        used = 0.0
        mem = 0
        current: Dict[int, float] = {}
        for pid in tree:
            _, cpu, rss = table[pid]
            current[pid] = cpu
            used += max(0.0, cpu - self._last.get(pid, cpu if self._at is None else 0.0))
            mem += rss
        span = None if self._at is None else now - self._at
        self._last, self._at = current, now
        pct = 0.0 if not span or span <= 0 else min(100.0, used / (span * self._cpus) * 100.0)
        return pct, mem / (1024 * 1024)
