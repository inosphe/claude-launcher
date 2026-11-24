"""Profiled daemon restarts (claunch-1owdq).

A restart that arrives here is the only way to see the daemon's own stack
during the stretches where it stops turning: the event loop stalls that the
2026-11-12 restart investigation could not explain (85s after a boot, 100s in
a shutdown hook -- both recorded as "원인 미상") cannot be caught from
outside the process because ``ptrace_scope=1`` refuses an unrelated shell's
``py-spy dump``.

The daemon is **not** launched under the profiler. ``py-spy record -- cmd``
kills the command it started when the capture window ends, whatever the
command does about signals (measured with py-spy 0.4.2: a child that ignores
SIGINT, SIGTERM and SIGHUP still dies at ``-d`` expiry), so a daemon spawned
that way would die 600s after the restart and take every session's PTY with
it. Instead the successor starts normally and then has the profiler attach to
it by pid (:func:`start_capture`):

1. the daemon allows a tracer with ``prctl(PR_SET_PTRACER, ANY)`` -- the
   ``ptrace_scope=1`` gate is about *who* may attach, and a process may name
   its own tracer;
2. it starts ``py-spy record --pid <own pid> -d 600 -o <capture>`` as a
   child of its own, so the tracer is a process this daemon started;
3. it waits until ``/proc/self/status`` reports that pid as ``TracerPid``,
   then narrows the allowance back to exactly that pid.

When the window ends py-spy writes the capture and exits. It has no child of
its own to kill, so the daemon keeps running -- measured on this host:
``py-spy record --pid <pid> -d 3`` returned 0 with the target still alive and
the capture written.

Nothing about a restart's meaning moves: the daemon still drains, still
releases the singleton lock, still spawns its successor from ``__main__``,
and the PTY host is still a process of its own (``keep`` keeps it, ``full``
ends it) -- profiling wraps the daemon only.

Linux only, and only where ``py-spy`` can be found (:func:`availability`).
Both facts are read before a request is accepted, so a person who asks for a
profiled restart is refused with the reason on the card instead of getting a
restart whose capture silently never happens. Every other platform does what
it did before: the button is disabled and the API answers 409.

The capture goes under the daemon directory, not a session's scratch: it
outlives the session that asked for it, and it is the daemon's artifact the
same way ``daemon.log`` is. :func:`info` reports the path and whether this
process is itself the profiled one, for ``GET /api/daemon``.
"""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import time
from typing import Optional, Sequence

#: Environment variable that tells a starting daemon it is the one to profile,
#: carrying the file the capture will be written to. The successor pops it
#: before anything it starts can inherit it (``__main__.main``), the same way
#: :data:`daemon.__main__.SUCCESSOR_PORT_ENV` is handled -- a marker left in
#: the environment would reach every session the daemon launches and survive
#: into later generations.
ENV_OUTPUT = "CLAUNCH_DAEMON_PROFILE_OUT"

#: How long one capture runs. The stalls this exists for happen in the first
#: minutes of a boot (the successor's restore and its first 85s of load), so
#: a bounded window is enough and keeps a long-lived daemon's sample buffer
#: from growing for hours. The profiler exits at the end; the daemon it was
#: sampling is not told and does not stop being the daemon.
DURATION = 600

#: Samples per second. Not py-spy's default of 100: the first profiled
#: restart (2026-11-13, a daemon of 109 threads and 4.1GB) could not keep up
#: at 100 -- py-spy fell 489s behind its own clock and its 600s window took
#: 18 minutes (claunch-tjpx5). 20 still gives 12,000 samples per window.
RATE = 20

#: Sample without stopping the daemon. By default py-spy pauses the target
#: for every sample; at that size each pause outlasted the sampling interval,
#: the process was seen in state ``t`` (traced, stopped) on every read, and
#: the event loop stood still for 502s of a 12-minute window -- the
#: profiling made the stall it was there to explain (claunch-tjpx5). A
#: nonblocking sample can catch a stack mid-update; that costs a few odd
#: samples, not the daemon.
NONBLOCKING = True

#: The last py-spy release measured to read nothing from a free-threaded
#: (``Py_GIL_DISABLED``) CPython 3.14: 0.4.2 fails a launched or attached
#: free-threaded 3.14.7 with "failed to get gil_thread_id", and against the
#: running daemon it recorded 230,216 samples with an empty stack each
#: (claunch-tjpx5). A free-threaded daemon refuses a profiled restart with
#: this or an older py-spy; a newer one is let through to the stack probe in
#: :func:`start_capture`, which decides on what it actually reads.
FREE_THREADED_BROKEN_THROUGH = (0, 4, 2)

#: Raw output, not a pre-rendered flamegraph: it is line-oriented and can be
#: rendered by anything that understands py-spy's raw format. py-spy writes it
#: once, when the window ends (0.4.2: the file appeared only then); until
#: then only its progress log, ``<output>.log``, exists.
FORMAT = "raw"

#: ``prctl(2)`` numbers for the Yama ptrace allowance: with
#: ``PR_SET_PTRACER_ANY`` set, a process may be traced by any process of the
#: same user even under ``ptrace_scope=1``; with a pid, only by that process.
_PR_SET_PTRACER = 0x59616D61
_PR_SET_PTRACER_ANY = ctypes.c_ulong(-1).value

#: Set by :func:`start_capture` / :func:`note_boot`, read by :func:`info`.
#: Module state is enough: the reader and the writer are the same process.
_STATE = {
    "active": False,
    "output": None,
    "since": None,
    "tracer": 0,
    "proc": None,
    "failure": None,
}

#: ``py-spy --version`` answers by executable path; :func:`availability` runs
#: on every ``GET /api/daemon``, so the version is not asked for each time.
_VERSIONS: dict = {}


def supported() -> bool:
    """Whether this platform can run the profiled restart at all.

    The question is ptrace and signal semantics, which is why it is a
    platform gate rather than a capability probe: on Windows the daemon is
    launched with ``creationflags`` and has no py-spy equivalent; the POSIX
    path has only been exercised on Linux (the user's decision:
    claunch-1owdq -- "일단은 리눅스만 지원").
    """
    return sys.platform.startswith("linux")


def find_py_spy() -> Optional[str]:
    """The ``py-spy`` executable to launch, or None.

    ``shutil.which`` first -- the daemon's PATH is refreshed from the
    registry on every start (``daemon_client.spawn_daemon``), so a
    user-installed tool is found the same way the person's shell finds it --
    then the two places a pip user install lands without it being on PATH.
    """
    found = shutil.which("py-spy")
    if found:
        return found
    for candidate in (
        os.path.expanduser("~/.local/bin/py-spy"),
        "/usr/local/bin/py-spy",
        "/usr/bin/py-spy",
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def free_threaded() -> bool:
    """Whether this interpreter is a free-threaded (no-GIL) build.

    The build, not whether the GIL happens to be on at run time: what py-spy
    cannot read is the interpreter's memory layout, which the build fixes."""
    return bool(sysconfig.get_config_var("Py_GIL_DISABLED"))


def py_spy_version(exe: str) -> Optional[tuple]:
    """``(major, minor, patch)`` of the py-spy at ``exe``, or None when it
    does not say."""
    if exe in _VERSIONS:
        return _VERSIONS[exe]
    version = None
    try:
        out = subprocess.run(
            [exe, "--version"], capture_output=True, text=True, timeout=5
        ).stdout
        match = re.search(r"(\d+)\.(\d+)\.(\d+)", out or "")
        if match:
            version = tuple(int(part) for part in match.groups())
    except (OSError, subprocess.SubprocessError):
        version = None
    _VERSIONS[exe] = version
    return version


def availability() -> tuple[bool, str]:
    """Whether a profiled restart can run here, and why not when it cannot.

    Read before a request is accepted (``api.h_daemon_restart`` and the
    gate's approve handler) so the refusal carries the reason the card can
    print. It says nothing about a *running* capture -- that is :func:`info`.
    """
    if not supported():
        return (
            False,
            "profiled restarts are supported on Linux only "
            f"(this daemon runs on {sys.platform})",
        )
    if find_py_spy() is None:
        return (
            False,
            "py-spy was not found (looked on PATH and in ~/.local/bin); "
            "install it with 'pip install py-spy' or 'cargo install py-spy'",
        )
    if free_threaded():
        exe = find_py_spy()
        version = py_spy_version(exe)
        if version is None or version <= FREE_THREADED_BROKEN_THROUGH:
            shown = ".".join(map(str, version)) if version else "of unknown version"
            limit = ".".join(map(str, FREE_THREADED_BROKEN_THROUGH))
            return (
                False,
                f"this daemon runs a free-threaded Python ({sys.version.split()[0]}) "
                f"and py-spy {shown} cannot read its stacks (py-spy {limit} and "
                "older record empty stacks or fail with 'failed to get "
                "gil_thread_id'); a newer py-spy is needed",
            )
    return True, ""


def output_path(stamp: Optional[str] = None) -> str:
    """Where one capture is written: under this instance's daemon directory.

    The file is the daemon's artifact, not a session's (``daemon.log`` shares
    the directory), so it is not put in a session's scratch: the session that
    asked may be gone long before the person reads the capture. The name
    carries the UTC minute so two profiled restarts never collide.
    """
    from . import paths

    stamp = stamp or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    directory = paths.daemon_dir() / "profiles"
    return str(directory / f"daemon-{stamp}.{FORMAT}")


def attach_command(
    pid: int,
    output: str,
    *,
    duration: int = DURATION,
    rate: int = RATE,
) -> list[str]:
    """The ``py-spy`` command that attaches to ``pid`` and writes ``output``.

    ``--pid`` rather than ``-- cmd``: py-spy kills a command it launched when
    the window ends, and the daemon must outlive its own capture. Attaching
    needs the target to allow it (:func:`allow_trace`) because
    ``ptrace_scope=1`` refuses a tracer that is not an ancestor.
    """
    exe = find_py_spy()
    if exe is None:
        raise FileNotFoundError("py-spy is not installed")
    argv = [
        exe,
        "record",
        "--pid",
        str(int(pid)),
        "-f",
        FORMAT,
        "-r",
        str(int(rate)),
        "-d",
        str(int(duration)),
        "-o",
        output,
    ]
    if NONBLOCKING:
        argv.append("--nonblocking")
    return argv


#: A frame as ``py-spy dump`` prints it: ``    func (path/file.py:123)``.
_FRAME = re.compile(r"\(\S+\.py:\d+\)")


def probe_stacks(pid: int, *, timeout: float = 15.0) -> str:
    """Whether py-spy reads Python frames from ``pid``: ``""`` when it does,
    otherwise why not.

    One ``py-spy dump`` before the window opens. The calling thread is itself
    inside :func:`start_capture` while it waits, so a py-spy that can read
    this interpreter prints at least that frame; one that cannot fails or
    prints threads with no frames -- the capture it would make is 600s of
    empty stacks, paid for by the daemon (claunch-tjpx5)."""
    exe = find_py_spy()
    if exe is None:
        return "py-spy is not installed"
    argv = [exe, "dump", "--pid", str(int(pid))]
    if NONBLOCKING:
        argv.append("--nonblocking")
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return f"py-spy dump did not answer within {timeout:g}s"
    except OSError as exc:
        return str(exc)
    text = ((done.stdout or "") + (done.stderr or "")).strip()
    if done.returncode != 0:
        tail = text.replace("\n", " ")[-300:]
        return f"py-spy dump exited with {done.returncode}: {tail}".strip()
    if not _FRAME.search(done.stdout or ""):
        return "py-spy read no Python frames from this daemon (every stack empty)"
    return ""


def allow_trace(pid: Optional[int] = None) -> bool:
    """Allow ``pid`` (or anyone, when None) to ptrace this process.

    ``prctl(PR_SET_PTRACER, ...)`` is the one lever a process has over the
    Yama restriction: it names who may attach to *itself*. ``None`` is the
    moment before the profiler is launched (its pid is not known yet);
    :func:`start_capture` narrows it to the profiler once it has attached.
    Returns False where the call is unavailable or refused -- the caller
    reports that instead of pretending a capture started.
    """
    if not supported():
        return False
    arg = _PR_SET_PTRACER_ANY if pid is None else int(pid)
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
    except OSError:
        try:
            libc = ctypes.CDLL(None, use_errno=True)
        except OSError:
            return False
    try:
        return libc.prctl(_PR_SET_PTRACER, ctypes.c_ulong(arg), 0, 0, 0) == 0
    except (AttributeError, ctypes.ArgumentError):
        return False


def _failed(reason: str) -> dict:
    return {"active": False, "output": None, "tracer": 0, "reason": reason}


def start_capture(
    output: str,
    *,
    duration: int = DURATION,
    rate: int = RATE,
    wait: float = 10.0,
    grace: float = 1.5,
) -> dict:
    """:func:`_start_capture`, and the reason it did not start kept for
    :func:`info`: a profiled restart whose capture never ran is otherwise
    told only to ``daemon.log``, and the person who pressed the button reads
    the page (claunch-tjpx5)."""
    state = _start_capture(output, duration=duration, rate=rate, wait=wait, grace=grace)
    _STATE["failure"] = None if state["active"] else (state.get("reason") or "unknown")
    return state


def _start_capture(
    output: str,
    *,
    duration: int = DURATION,
    rate: int = RATE,
    wait: float = 10.0,
    grace: float = 1.5,
) -> dict:
    """Attach a profiler to *this* process and start sampling (:func:`note_boot`).

    Called from ``__main__.main`` when the successor finds the marker in its
    environment. Returns the state it reached -- ``{"active", "output",
    "tracer", "reason"}`` -- and never raises: a capture that cannot start is
    a restart that still happened, and the reason belongs in the daemon log
    and on the page rather than in a boot failure.

    "Did it attach" is read from the profiler's own exit, not from
    ``TracerPid``: a refused attach fails within a second (measured: 0.73s,
    rc 1, "Permission Denied"), while a working one has to stay up for its
    whole window. ``TracerPid`` is not a usable signal because py-spy
    detaches between bursts -- an idle process shows 0 most of the time even
    while its capture is running (measured: 3 samples in 3s, TracerPid 0
    whenever it was read between them).
    """
    ok, reason = availability()
    if not ok:
        note_boot("")
        return {"active": False, "output": None, "tracer": 0, "reason": reason}
    pid = os.getpid()
    if not allow_trace(None):
        note_boot("")
        return {
            "active": False,
            "output": None,
            "tracer": 0,
            "reason": "this process could not allow a tracer (prctl PR_SET_PTRACER failed)",
        }
    unreadable = probe_stacks(pid)
    if unreadable:
        allow_trace(0)
        note_boot("")
        return _failed(f"capture not started: {unreadable}")
    log_path = output + ".log"
    try:
        os.makedirs(os.path.dirname(output), exist_ok=True)
        argv = attach_command(pid, output, duration=duration, rate=rate)
        log = open(log_path, "wb")
    except (OSError, FileNotFoundError) as exc:
        allow_trace(0)
        note_boot("")
        return {"active": False, "output": None, "tracer": 0, "reason": str(exc)}
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            close_fds=True,
        )
    except OSError as exc:
        log.close()
        allow_trace(0)
        note_boot("")
        return {"active": False, "output": None, "tracer": 0, "reason": str(exc)}

    # A window shorter than the grace would end before the grace is read;
    # keep the probe inside the window it is judging.
    grace = min(grace, max(0.2, duration * 0.5))
    started = time.monotonic()
    deadline = started + wait
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            detail = _log_tail(log_path)
            log.close()
            allow_trace(0)                 # nobody may attach after all
            note_boot("")
            return {
                "active": False,
                "output": None,
                "tracer": 0,
                "reason": f"py-spy exited with {rc} before sampling: {detail}".strip(),
            }
        if time.monotonic() - started >= grace:
            allow_trace(proc.pid)          # narrow: only this profiler now
            note_boot(output)
            _STATE["tracer"] = proc.pid
            _STATE["proc"] = proc
            return {"active": True, "output": output, "tracer": proc.pid, "reason": ""}
        time.sleep(0.05)

    log.close()
    allow_trace(0)
    note_boot("")
    return {
        "active": False,
        "output": None,
        "tracer": 0,
        "reason": f"py-spy did not stay up past the {grace:g}s grace window",
    }


def _log_tail(path: str, limit: int = 400) -> str:
    """The profiler's own words when it refused to attach."""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return ""
    text = data.decode("utf-8", "replace").strip().replace("\n", " ")
    return text[-limit:]


def note_boot(output: str) -> None:
    """This process is the profiled one: remember what and since when.

    Called from ``__main__.main`` right after the marker is popped, so
    ``GET /api/daemon`` can say a capture is running (and where) while the
    page it serves is open.
    """
    _STATE["active"] = bool(output)
    _STATE["output"] = output or None
    _STATE["since"] = time.time() if output else None


def info() -> dict:
    """What ``GET /api/daemon`` carries about profiled restarts.

    ``available``/``reason`` are the pre-flight answer for the buttons;
    ``active``/``output`` describe the process answering the request. Kept
    JSON-safe: it is read by the page, not by Python.
    """
    ok, reason = availability()
    return {
        "supported": supported(),
        "available": ok,
        "reason": reason,
        "active": bool(_STATE["active"]),
        "output": _STATE["output"],
        "since": _STATE["since"],
        # Why this boot was asked to profile itself and is not: None unless
        # a capture was requested and did not start.
        "failure": _STATE["failure"],
        "duration": DURATION,
        "rate": RATE,
        "nonblocking": NONBLOCKING,
    }
