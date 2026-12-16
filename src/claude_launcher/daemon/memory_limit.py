"""The hard memory limit on a session's process tree, per platform.

:mod:`.session_memory` watches every session's tree once a second and ends
the process that took it over its limit. A watch can be late -- the process
that took this machine down on 2026-12-11 grew 2 GB a second -- so the
daemon also asks the operating system, where it can, to hold the whole tree
of a session under ``daemon.session_memory_hard_limit_mb`` itself. What the
operating system offers differs, and this module is the one place that knows
it. Each platform is one :class:`Backend`:

* Linux with a systemd user manager whose cgroups have the memory controller
  (:class:`SystemdScopeBackend`): the harness is started inside its own
  transient scope, ``systemd-run --user --scope -p MemoryMax=...``, so every
  process under it is in the scope's cgroup; at the limit the kernel's OOM
  killer ends the largest process in that cgroup. Swap is closed to the scope
  (``MemorySwapMax=0``): a tree at its limit is ended rather than pushed out
  to swap.
* Windows (:class:`JobObjectBackend`): the harness is put in a job object with
  ``JOB_OBJECT_LIMIT_JOB_MEMORY`` right after it starts; its later children
  are in the job too, and an allocation that would pass the limit fails.
* Everywhere else (macOS, Linux without systemd): :class:`NullBackend`, no
  hard limit; the watch alone holds the tree.

:func:`backend` picks one for this platform and keeps it; :func:`set_backend`
replaces it in tests. The limit applies to sessions started after it is set:
a running session keeps the limit it started under.
"""

from __future__ import annotations

import contextlib
import itertools
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Dict, List, Optional, Set

log = logging.getLogger(__name__)

MIB = 1024 * 1024

#: Prefix of the transient scope (Linux) or job name (Windows) of a session.
UNIT_PREFIX = "claunch-mem-"


class Backend:
    """No hard limit: the default, and what a platform without one uses."""

    name = "none"

    def status(self) -> dict:
        """``{"backend", "available", "reason"}`` for the Settings page."""
        return {"backend": self.name, "available": False,
                "reason": "this platform has no per-tree memory limit the daemon can set"}

    def available(self) -> bool:
        return bool(self.status().get("available"))

    def wrap_argv(self, argv: List[str], name: str, limit_bytes: int) -> List[str]:
        """The command to spawn so that ``argv`` runs under the limit."""
        return list(argv)

    def spawn_env(self, env: Dict[str, str]) -> Dict[str, str]:
        """``env`` with what :meth:`wrap_argv`'s command needs to run."""
        return env

    def after_spawn(self, pid: int, name: str, limit_bytes: int) -> bool:
        """Put the started ``pid`` under the limit; whether it was."""
        return False

    def members(self, pid: int) -> Optional[Set[int]]:
        """Every process under the same limit as ``pid`` (Linux: the scope's
        cgroup, which keeps a process that left its parent), or None."""
        return None

    def join(self, root_pid: int, pid: int) -> bool:
        """Put ``pid`` under the limit ``root_pid`` was started under, so the
        two share one limit; whether it was (claunch-0wuyj)."""
        return False


class NullBackend(Backend):
    pass


def _unit_name(name: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)[:60] or "session"
    return f"{UNIT_PREFIX}{safe}-{os.getpid()}-{int(time.time())}-{next(_SEQ)}"


_SEQ = itertools.count(1)


class SystemdScopeBackend(Backend):
    """Linux: each harness in its own transient systemd user scope."""

    name = "systemd-scope"
    CGROUP_ROOT = "/sys/fs/cgroup"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._status: Optional[dict] = None
        self._exe: Optional[str] = None
        self._env_fill: Dict[str, str] = {}

    def _bus_env(self) -> Dict[str, str]:
        """What ``systemd-run --user`` needs to find the user manager when
        the daemon's environment does not say (a daemon started outside a
        login shell)."""
        fill: Dict[str, str] = {}
        runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        if not os.environ.get("XDG_RUNTIME_DIR"):
            fill["XDG_RUNTIME_DIR"] = runtime
        if not os.environ.get("DBUS_SESSION_BUS_ADDRESS") and os.path.exists(f"{runtime}/bus"):
            fill["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime}/bus"
        return fill

    def _probe(self) -> dict:
        exe = shutil.which("systemd-run")
        if not exe:
            return {"backend": self.name, "available": False,
                    "reason": "systemd-run is not installed"}
        fill = self._bus_env()
        env = dict(os.environ, **fill)
        # Start a scope with a small limit and read the limit back from
        # inside it: that proves both that a user scope can be made and that
        # its cgroup enforces memory (the controller is delegated).
        probe = ("cat " + self.CGROUP_ROOT +
                 "$(sed -n 's/^0:://p' /proc/self/cgroup)/memory.max")
        try:
            run = subprocess.run(
                [exe, "--user", "--scope", "--quiet", "--collect",
                 "-p", "MemoryMax=64M", "--", "sh", "-c", probe],
                capture_output=True, text=True, timeout=15, env=env,
                stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as exc:
            return {"backend": self.name, "available": False,
                    "reason": f"systemd-run failed: {exc}"}
        if run.returncode != 0:
            detail = (run.stderr or run.stdout).strip().splitlines()
            return {"backend": self.name, "available": False,
                    "reason": "systemd-run --user --scope failed: "
                              + (detail[-1] if detail else f"exit {run.returncode}")}
        if run.stdout.strip() != str(64 * MIB):
            return {"backend": self.name, "available": False,
                    "reason": "a user scope does not enforce MemoryMax "
                              "(the memory controller is not delegated)"}
        self._exe, self._env_fill = exe, fill
        return {"backend": self.name, "available": True, "reason": ""}

    def status(self) -> dict:
        with self._lock:
            if self._status is None:
                try:
                    self._status = self._probe()
                except Exception as exc:  # noqa: BLE001 - a broken probe limits nothing
                    log.exception("memory limit probe failed")
                    self._status = {"backend": self.name, "available": False,
                                    "reason": f"probe failed: {exc}"}
                if self._status["available"]:
                    log.info("memory limit: sessions start in systemd user scopes")
                else:
                    log.info("memory limit: no hard limit (%s)", self._status["reason"])
            return dict(self._status)

    def ready(self) -> bool:
        """Whether the probe has run and passed. Never probes: the spawn
        path must not wait for it (:func:`warm` runs it at boot)."""
        status = self._status
        return bool(status and status.get("available") and self._exe)

    def wrap_argv(self, argv: List[str], name: str, limit_bytes: int) -> List[str]:
        if limit_bytes <= 0 or not self.ready():
            return list(argv)
        return [self._exe, "--user", "--scope", "--quiet", "--collect",
                f"--unit={_unit_name(name)}",
                "-p", f"MemoryMax={int(limit_bytes)}", "-p", "MemorySwapMax=0",
                "--", *argv]

    def spawn_env(self, env: Dict[str, str]) -> Dict[str, str]:
        if not self._env_fill:
            return env
        out = dict(env)
        for key, value in self._env_fill.items():
            out.setdefault(key, value)
        return out

    def members(self, pid: int) -> Optional[Set[int]]:
        try:
            with open(f"/proc/{pid}/cgroup", encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        except OSError:
            return None
        path = next((ln[3:] for ln in lines if ln.startswith("0::")), "")
        if not os.path.basename(path).startswith(UNIT_PREFIX):
            return None
        try:
            with open(f"{self.CGROUP_ROOT}{path}/cgroup.procs", encoding="ascii") as fh:
                return {int(p) for p in fh.read().split() if p.isdigit()}
        except OSError:
            return None


class JobObjectBackend(Backend):  # pragma: no cover - Windows only
    """Windows: each harness in a job object with a job memory limit."""

    name = "job-object"

    def __init__(self) -> None:
        self._jobs: Dict[int, int] = {}
        self._lock = threading.Lock()

    def status(self) -> dict:
        return {"backend": self.name, "available": True, "reason": ""}

    def after_spawn(self, pid: int, name: str, limit_bytes: int) -> bool:
        if limit_bytes <= 0 or pid <= 0:
            return False
        import ctypes
        from ctypes import wintypes

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                        ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class EXTENDED(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                ctypes.c_void_p, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        job = k32.CreateJobObjectW(None, _unit_name(name))
        if not job:
            log.warning("memory limit: CreateJobObject failed for %r", name)
            return False
        info = EXTENDED()
        info.BasicLimitInformation.LimitFlags = 0x200  # JOB_OBJECT_LIMIT_JOB_MEMORY
        info.JobMemoryLimit = int(limit_bytes)
        ok = k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
        proc = k32.OpenProcess(0x0101, False, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        if ok and proc:
            ok = k32.AssignProcessToJobObject(job, proc)
        if proc:
            k32.CloseHandle(proc)
        if not ok:
            log.warning("memory limit: could not put pid %s (%r) in a job", pid, name)
            k32.CloseHandle(job)
            return False
        with self._lock:
            # The job lives while a process is in it; the handle is kept so
            # the limit stays inspectable and is closed with the daemon.
            self._jobs[pid] = job
        return True

    def join(self, root_pid: int, pid: int) -> bool:
        """Put ``pid`` in the job ``root_pid``'s harness was put in by
        :meth:`after_spawn`: its JobMemoryLimit is then one limit on both
        trees. A job ``pid`` makes later nests inside this one."""
        with self._lock:
            job = self._jobs.get(int(root_pid))
        if not job or pid <= 0:
            return False
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        proc = k32.OpenProcess(0x0101, False, int(pid))  # SET_QUOTA | TERMINATE
        if not proc:
            return False
        try:
            return bool(k32.AssignProcessToJobObject(job, proc))
        finally:
            k32.CloseHandle(proc)


_backend: Optional[Backend] = None
_backend_lock = threading.Lock()


def _pick() -> Backend:
    if sys.platform == "win32":
        return JobObjectBackend()
    if sys.platform.startswith("linux"):
        return SystemdScopeBackend()
    return NullBackend()


def backend() -> Backend:
    """This platform's backend, made once."""
    global _backend
    with _backend_lock:
        if _backend is None:
            _backend = _pick()
        return _backend


def set_backend(value: Optional[Backend]) -> None:
    """Replace the backend (tests); None picks the platform's again."""
    global _backend
    with _backend_lock:
        _backend = value


def warm() -> None:
    """Probe this platform's backend now, off the caller's thread, so the
    first session start finds the answer ready."""
    threading.Thread(target=lambda: backend().status(), name="memory-limit-probe",
                     daemon=True).start()


def hard_limit_bytes() -> int:
    """``daemon.session_memory_hard_limit_mb`` in bytes; 0 when off."""
    from . import session_memory

    return int(session_memory.settings()["hard_limit_mb"]) * MIB


def spawn_argv(argv: List[str], env: Dict[str, str], name: str):
    """``(argv, env)`` to spawn a session's harness under the hard limit.

    Unchanged when the limit is off or this platform cannot set it; a
    failure here never stops a session from starting."""
    try:
        limit = hard_limit_bytes()
        if limit <= 0:
            return list(argv), env
        be = backend()
        return be.wrap_argv(list(argv), name, limit), be.spawn_env(env)
    except Exception:  # noqa: BLE001
        log.exception("memory limit: could not wrap %r", name)
        return list(argv), env


def join(root_pid: Optional[int], pid: Optional[int]) -> bool:
    """Put ``pid`` under the hard limit of the harness ``root_pid``, where the
    platform can add a process to it afterwards (Windows). Never raises."""
    if not root_pid or not pid:
        return False
    try:
        return bool(backend().join(int(root_pid), int(pid)))
    except Exception:  # noqa: BLE001
        return False


def after_spawn(pid: Optional[int], name: str) -> None:
    """Put a started harness under the hard limit where that happens after
    the start (Windows). Never raises."""
    if not pid:
        return
    with contextlib.suppress(Exception):
        limit = hard_limit_bytes()
        if limit > 0:
            backend().after_spawn(int(pid), name, limit)
