"""Windows Job Objects: end a session's whole process tree, not just its root.

The Unix backend makes the PTY child a session leader and signals the
process group, so everything the harness started goes down with it. Windows
has no process groups worth the name: ``TerminateProcess`` reaches exactly
one pid, and ``taskkill /T`` walks parent links that break as soon as an
intermediate parent has already exited. What Windows has instead is the Job
Object -- a kernel container every descendant inherits at creation, whose
membership survives the death of any intermediate parent.

One job per PTY child, created with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``:

* :meth:`ProcessJob.terminate` ends every member at once (the forced kill);
* :meth:`ProcessJob.close` drops the last handle, which the flag turns into
  the same kill -- so a child that exited on its own, leaving a dev server
  or a ``tail -f`` behind, still takes its leftovers with it when the
  session's PTY is closed;
* the daemon dying (crash, kill) closes the handle too, so no session tree
  outlives the daemon that was driving it.

The child is assigned *after* it is spawned (pywinpty owns the
``CreateProcess`` call), so a grandchild forked in the first milliseconds
would be missed. In practice the harness spends far longer than that
starting up before it launches anything, and the alternative -- reaching
into pywinpty's spawn -- is not worth the coupling.

Assignment can be refused: a daemon that is itself inside a job forbidding
nested jobs (rare since Windows 8) gets ``ERROR_ACCESS_DENIED``. That is
logged once per daemon and the session runs without a job, exactly as before
this module existed -- a session that starts is worth more than one that
does not.
"""

from __future__ import annotations

import logging
import sys
from typing import List, Optional

log = logging.getLogger("claunch.daemon.win_job")

_warned_unavailable = False


def _warn_once(message: str) -> None:
    global _warned_unavailable
    if not _warned_unavailable:
        _warned_unavailable = True
        log.warning("%s", message)


def _kernel32():
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    k32.SetInformationJobObject.restype = wintypes.BOOL
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.AssignProcessToJobObject.restype = wintypes.BOOL
    k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateJobObject.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    k32.QueryInformationJobObject.restype = wintypes.BOOL
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k32.OpenJobObjectW.restype = wintypes.HANDLE
    k32.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE,
                                   ctypes.POINTER(wintypes.BOOL)]
    k32.IsProcessInJob.restype = wintypes.BOOL
    k32.GetCurrentProcess.argtypes = []
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    return k32


def _extended_limit_struct():
    import ctypes
    from ctypes import wintypes

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
            ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    return JOBOBJECT_EXTENDED_LIMIT_INFORMATION


_JobObjectExtendedLimitInformation = 9
_JobObjectBasicProcessIdList = 3
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_LIMIT_JOB_MEMORY = 0x0200
_JOB_OBJECT_ALL_ACCESS = 0x1F001F

#: Limit flags read by :func:`own_job_flags` (claunch-0wuyj).
KILL_ON_JOB_CLOSE = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
BREAKAWAY_OK = 0x0800
SILENT_BREAKAWAY_OK = 0x1000
#: ``CreateProcess`` flag: start the child outside the creator's job.
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


def pid_running(pid: int) -> bool:
    """Is ``pid`` a process still running? Windows only; False when it is
    gone or cannot be queried (claunch-brdp5)."""
    if sys.platform != "win32" or pid <= 0:
        return False
    import ctypes
    from ctypes import wintypes

    try:
        k32 = _kernel32()
        proc = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not proc:
            return False
        try:
            code = wintypes.DWORD(0)
            if not k32.GetExitCodeProcess(proc, ctypes.byref(code)):
                return False
            return code.value == _STILL_ACTIVE
        finally:
            k32.CloseHandle(proc)
    except Exception:
        return False


#: ``CreateProcess`` flag: the child's first thread waits for
#: :func:`resume_process`.
CREATE_SUSPENDED = 0x00000004


def resume_process(pid: int) -> bool:
    """Resume a process started with :data:`CREATE_SUSPENDED`."""
    if sys.platform != "win32" or pid <= 0:
        return False
    import ctypes
    from ctypes import wintypes

    try:
        k32 = _kernel32()
        proc = k32.OpenProcess(0x0800, False, int(pid))   # PROCESS_SUSPEND_RESUME
        if not proc:
            return False
        try:
            ntdll = ctypes.WinDLL("ntdll")
            ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
            ntdll.NtResumeProcess.restype = ctypes.c_long
            return ntdll.NtResumeProcess(proc) == 0
        finally:
            k32.CloseHandle(proc)
    except Exception:
        return False


def own_job_flags() -> Optional[int]:
    """The limit flags of the innermost job this process is in, 0 when it
    is in a job whose limits could not be read, None when it is in none (or
    not Windows).

    Only the innermost job can be read: Windows gives a process no handle to
    the jobs it is in, and ``QueryInformationJobObject(NULL, ...)`` answers
    for the innermost one alone. A job further out stays unseen
    (claunch-0wuyj MEASURE)."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    try:
        k32 = _kernel32()
        inside = wintypes.BOOL(0)
        if not k32.IsProcessInJob(k32.GetCurrentProcess(), None, ctypes.byref(inside)):
            return 0
        if not inside.value:
            return None
        info = _extended_limit_struct()()
        if not k32.QueryInformationJobObject(None, _JobObjectExtendedLimitInformation,
                                             ctypes.byref(info), ctypes.sizeof(info), None):
            return 0
        return int(info.BasicLimitInformation.LimitFlags)
    except Exception:
        return 0


class ProcessJob:
    """A kill-on-close job holding one PTY child and everything under it."""

    def __init__(self, handle, k32) -> None:
        self._handle = handle
        self._k32 = k32

    @classmethod
    def create(cls) -> Optional["ProcessJob"]:
        """A kill-on-close job with nothing in it yet; ``None`` when not
        Windows or the OS refuses. Never raises."""
        if sys.platform != "win32":
            return None
        import ctypes

        try:
            k32 = _kernel32()
            job = k32.CreateJobObjectW(None, None)
            if not job:
                raise OSError(ctypes.get_last_error(), "CreateJobObjectW")
            info = _extended_limit_struct()()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(
                job,
                _JobObjectExtendedLimitInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                err = ctypes.get_last_error()
                k32.CloseHandle(job)
                raise OSError(err, "SetInformationJobObject")
            return cls(job, k32)
        except Exception as exc:
            _warn_once(f"job object unavailable ({exc}); process trees will not be "
                       "ended as a unit")
            return None

    @classmethod
    def create_named(cls, name: str, *, memory_limit: int = 0) -> Optional["ProcessJob"]:
        """A job called ``name`` *without* kill-on-close, optionally with a
        job memory limit in bytes; ``None`` when not Windows or the OS
        refuses. Never raises.

        A detached window task lives in one (claunch-0wuyj): closing this
        handle ends nothing, and a later process reaches the tree with
        :meth:`open_named` as long as some process still holds a handle on
        the job. The task holds its own: a job whose last handle closed
        cannot be opened by name again, even with members left (MEASURE)."""
        if sys.platform != "win32":
            return None
        import ctypes

        try:
            k32 = _kernel32()
            job = k32.CreateJobObjectW(None, name)
            if not job:
                return None
            if memory_limit > 0:
                info = _extended_limit_struct()()
                info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_JOB_MEMORY
                info.JobMemoryLimit = int(memory_limit)
                if not k32.SetInformationJobObject(
                    job, _JobObjectExtendedLimitInformation,
                    ctypes.byref(info), ctypes.sizeof(info),
                ):
                    k32.CloseHandle(job)
                    return None
            return cls(job, k32)
        except Exception:
            return None

    @classmethod
    def open_named(cls, name: str) -> Optional["ProcessJob"]:
        """The job called ``name``, or ``None`` when none is reachable."""
        if sys.platform != "win32" or not name:
            return None
        try:
            k32 = _kernel32()
            job = k32.OpenJobObjectW(_JOB_OBJECT_ALL_ACCESS, False, name)
            return cls(job, k32) if job else None
        except Exception:
            return None

    def assign_self(self) -> bool:
        """Put this process in the job (its later children follow)."""
        if self._handle is None:
            return False
        try:
            return bool(self._k32.AssignProcessToJobObject(
                self._handle, self._k32.GetCurrentProcess()))
        except Exception:
            return False

    def limits(self) -> Optional[dict]:
        """``{"flags", "job_memory"}`` of the job, or None."""
        if self._handle is None:
            return None
        import ctypes

        try:
            info = _extended_limit_struct()()
            if not self._k32.QueryInformationJobObject(
                self._handle, _JobObjectExtendedLimitInformation,
                ctypes.byref(info), ctypes.sizeof(info), None,
            ):
                return None
            return {"flags": int(info.BasicLimitInformation.LimitFlags),
                    "job_memory": int(info.JobMemoryLimit)}
        except Exception:
            return None

    def assign(self, pid: int) -> bool:
        """Put ``pid`` in the job, and with it everything it starts later.

        A process already in another job (a session harness under the memory
        limit's job) joins this one as a nested job, which Windows 8 and
        later allow. False when the OS refuses -- the caller then falls back
        to the ppid tree walk (claunch-iw67w)."""
        if self._handle is None or pid <= 0:
            return False
        import ctypes

        try:
            proc = self._k32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
            if not proc:
                return False
            try:
                return bool(self._k32.AssignProcessToJobObject(self._handle, proc))
            finally:
                self._k32.CloseHandle(proc)
        except Exception:
            return False

    @classmethod
    def for_pid(cls, pid: int) -> Optional["ProcessJob"]:
        """Create a job and put ``pid`` in it; ``None`` when that cannot be
        done here (not Windows, or the OS refused). Never raises."""
        job = cls.create()
        if job is None:
            return None
        if job.assign(pid):
            return job
        job.close()
        _warn_once(f"job object unavailable for pid {pid}; session trees "
                   "will not be ended as a unit")
        return None

    def members(self) -> List[int]:
        """The pids currently in the job (``JobObjectBasicProcessIdList``).
        Empty when the job is closed or the query fails."""
        if self._handle is None:
            return []
        import ctypes
        from ctypes import wintypes

        try:
            count = 256
            for _ in range(4):
                size = 8 + count * ctypes.sizeof(ctypes.c_size_t)
                raw = ctypes.create_string_buffer(size)
                if not self._k32.QueryInformationJobObject(
                    self._handle, _JobObjectBasicProcessIdList, raw, size, None
                ):
                    return []
                assigned = ctypes.c_uint32.from_buffer(raw, 0).value
                listed = ctypes.c_uint32.from_buffer(raw, 4).value
                if assigned > count:
                    count = assigned + 16
                    continue
                arr = ctypes.cast(ctypes.addressof(raw) + 8,
                                  ctypes.POINTER(ctypes.c_size_t))
                return [int(arr[i]) for i in range(min(listed, count))]
            return []
        except Exception:
            return []

    def running_members(self) -> List[int]:
        """Job members whose process is still running (an exited process a
        handle still pins is not one)."""
        return [p for p in self.members() if pid_running(p)]

    def terminate(self, exit_code: int = 1) -> None:
        """End every process in the job right now."""
        if self._handle is None:
            return
        try:
            self._k32.TerminateJobObject(self._handle, exit_code)
        except Exception:
            pass

    def close(self) -> None:
        """Drop the handle -- with kill-on-close, this ends any member still
        running. Safe to call more than once."""
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            self._k32.CloseHandle(handle)
        except Exception:
            pass

    def __del__(self) -> None:  # pragma: no cover - GC safety net
        try:
            self.close()
        except Exception:
            pass
