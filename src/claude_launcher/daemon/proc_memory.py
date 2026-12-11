"""The process table with each process's resident memory, per platform.

The session memory watch (:mod:`.session_memory`) needs one thing from the
operating system: every process's pid, parent pid and resident set size, read
often (once a second) and cheaply. Each platform answers it differently, and
this module is the one place that knows how:

* psutil, when it is installed (any platform);
* Linux: ``/proc/<pid>/stat`` (parent and RSS in pages in one read);
* Windows: a Toolhelp snapshot for the parents and ``K32GetProcessMemoryInfo``
  for each working set;
* macOS and the BSDs: ``ps -axo pid=,ppid=,rss=``.

The command line is read only for the processes a caller asks about
(:func:`command`), not on every snapshot.

Tests replace the reader with :func:`set_reader`.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from typing import Callable, Dict, Optional

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProcMem:
    pid: int
    ppid: int
    #: Resident set size in bytes.
    rss: int


Snapshot = Dict[int, ProcMem]


def _psutil():
    from . import sysperf

    return sysperf._psutil()


def _read_psutil(psutil) -> Snapshot:
    out: Snapshot = {}
    for proc in psutil.process_iter(["pid", "ppid", "memory_info"]):
        info = proc.info
        mem = info.get("memory_info")
        if mem is None:
            continue
        pid = int(info["pid"])
        out[pid] = ProcMem(pid, int(info.get("ppid") or 0), int(mem.rss))
    return out


_PAGE = 0


def _read_linux(proc_root: str = "/proc") -> Snapshot:
    global _PAGE
    if not _PAGE:
        _PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
    out: Snapshot = {}
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return out
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"{proc_root}/{entry}/stat", "rb") as fh:
                stat = fh.read().decode("ascii", "replace")
        except OSError:
            continue
        # comm may hold spaces and parentheses: fields start after the last ')'.
        # fields[0] is the state (stat field 3), so ppid is [1] and rss
        # (field 24, in pages) is [21].
        fields = stat[stat.rfind(")") + 2:].split()
        if len(fields) < 22:
            continue
        try:
            out[int(entry)] = ProcMem(int(entry), int(fields[1]), int(fields[21]) * _PAGE)
        except ValueError:
            continue
    return out


def _read_ps() -> Snapshot:  # pragma: no cover - macOS / BSD
    out: Snapshot = {}
    try:
        text = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,rss="], capture_output=True, text=True,
            timeout=10, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return out
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 3 or not all(p.isdigit() for p in parts[:3]):
            continue
        pid = int(parts[0])
        out[pid] = ProcMem(pid, int(parts[1]), int(parts[2]) * 1024)  # ps: KiB
    return out


def _read_windows() -> Snapshot:  # pragma: no cover - Windows only
    import ctypes
    from ctypes import wintypes

    from .session_procs import _windows_snapshot

    class PMC(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    out: Snapshot = {}
    for pid, proc in _windows_snapshot().items():
        rss = 0
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if handle:
            try:
                pmc = PMC()
                pmc.cb = ctypes.sizeof(pmc)
                if k32.K32GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                    rss = int(pmc.WorkingSetSize)
            finally:
                k32.CloseHandle(handle)
        out[pid] = ProcMem(pid, proc.ppid, rss)
    return out


def _read_platform() -> Snapshot:
    psutil = _psutil()
    if psutil is not None:
        return _read_psutil(psutil)
    if sys.platform == "win32":
        return _read_windows()
    if os.path.isdir("/proc/self"):
        return _read_linux()
    return _read_ps()


_reader: Callable[[], Snapshot] = _read_platform


def set_reader(reader: Optional[Callable[[], Snapshot]]) -> None:
    """Replace how the table is read (tests); None restores the platform's."""
    global _reader
    _reader = reader if reader is not None else _read_platform


def snapshot() -> Snapshot:
    """Every process this platform lists, with its RSS; empty when the table
    cannot be read at all."""
    try:
        return _reader()
    except Exception:  # noqa: BLE001 - an unreadable table acts on nothing
        log.exception("process memory snapshot failed")
        return {}


def command(pid: int) -> str:
    """``pid``'s command line, best effort; ``""`` when it cannot be read."""
    psutil = _psutil()
    try:
        if psutil is not None:
            return " ".join(psutil.Process(pid).cmdline())
        if os.path.isdir("/proc/self"):
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                return " ".join(a.decode("utf-8", "replace") for a in fh.read().split(b"\0") if a)
        if sys.platform == "win32":  # pragma: no cover - Windows only
            from .session_procs import _windows_snapshot

            proc = _windows_snapshot().get(pid)
            return proc.cmd if proc else ""
        return subprocess.run(  # pragma: no cover - macOS / BSD
            ["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
            timeout=5, stdin=subprocess.DEVNULL).stdout.strip()
    except Exception:  # noqa: BLE001
        return ""
