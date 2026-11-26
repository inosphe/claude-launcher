"""The running worker's status file, ``<launcher home>/worker/status.json``.

``claunch worker run`` writes it once a heartbeat round (``worker_process``):
the policy decision it last made with its own budget use and load, the budget
in use, each daemon's connection state and the leases it runs. It is built
from the same values the heartbeats carry, so the settings page and
``claunch worker config`` -- separate processes that cannot know the running
leases -- show what the worker process decided instead of a decision of their
own that leaves its load out.

A reader trusts the file only while it is fresh: written within
``STALE_FACTOR`` times its own ``interval`` and by a process that is still
alive. Otherwise the worker is not running and the reader decides by itself.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from . import atomic, config

STALE_FACTOR = 3.0
DEFAULT_INTERVAL = 15.0


def path() -> Path:
    return config.launcher_home() / "worker" / "status.json"


def write(doc: Dict[str, Any], file: Optional[Path] = None) -> Path:
    file = file or path()
    file.parent.mkdir(parents=True, exist_ok=True)
    with atomic.scratch(file) as tmp:
        tmp.write_text(json.dumps(doc, indent=1, ensure_ascii=False), encoding="utf-8")
        atomic.replace(tmp, file)
    return file


def remove(file: Optional[Path] = None, *, pid: Optional[int] = None) -> None:
    """Delete the file when it is this process's (``pid``), so a reader
    stops trusting it the moment the worker stops."""
    file = file or path()
    doc = read(file)
    if doc is not None and pid is not None and doc.get("pid") != pid:
        return
    try:
        file.unlink()
    except OSError:
        pass


def read(file: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    try:
        doc = json.loads(atomic.read_text(file or path()))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def pid_alive(pid: int, *, os_name: Optional[str] = None,
              kernel32: Any = None) -> bool:
    """Whether process ``pid`` exists. POSIX: signal 0. Windows: OpenProcess
    and GetExitCodeProcess (``STILL_ACTIVE`` is 259); ``kernel32`` is
    injectable so the branch runs on any host."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if (os_name or os.name) == "nt":
        if kernel32 is None:  # pragma: no cover - Windows only
            import ctypes

            kernel32 = ctypes.windll.kernel32
            code = ctypes.c_ulong()
            ref = ctypes.byref(code)
        else:
            code = ref = _ExitCode()
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            if not kernel32.GetExitCodeProcess(handle, ref):
                return False
            return code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class _ExitCode:
    """A stand-in for ``ctypes.c_ulong`` the injected kernel32 fills."""

    def __init__(self) -> None:
        self.value = 0


def fresh(file: Optional[Path] = None, *, now: Optional[float] = None,
          alive: Callable[[int], bool] = pid_alive) -> Optional[Dict[str, Any]]:
    """The status document when a running worker wrote it recently, else None."""
    doc = read(file)
    if doc is None:
        return None
    now = time.time() if now is None else now
    try:
        interval = float(doc.get("interval") or DEFAULT_INTERVAL)
        written = float(doc.get("written_at") or 0)
    except (TypeError, ValueError):
        return None
    if now - written > STALE_FACTOR * max(interval, 1.0):
        return None
    if not alive(doc.get("pid")):
        return None
    return doc
