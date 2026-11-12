"""Profiled daemon restarts (claunch-1owdq).

A restart that arrives here is the only way to see the daemon's own stack
during the stretches where it stops turning: the event loop stalls that the
2026-11-12 restart investigation could not explain (85s after a boot, 100s in
a shutdown hook -- both recorded as "원인 미상") cannot be caught from
outside the process because ``ptrace_scope=1`` refuses an unrelated shell's
``py-spy dump``. A process may still trace its own children, so the successor
daemon is spawned **under** ``py-spy record``: the profiler is its parent, it
samples from the first instruction the daemon executes, and the capture needs
no attach permission at all.

What that costs is that the daemon's parent is now ``py-spy`` rather than
init. The profiler is told a bounded ``--duration`` and, when it ends, it
writes the file and detaches; the daemon it started keeps running (measured
with py-spy 0.4.2: ``record -d 2 -- python3 sleep_8s.py`` wrote the file at
2s and the child finished its 8s). Nothing about a restart's meaning moves:
the daemon still drains, still releases the singleton lock, still spawns its
successor from ``__main__``, and the PTY host is still a process of its own
(``keep`` keeps it, ``full`` ends it) -- profiling wraps the daemon only.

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

import os
import shutil
import sys
import time
from typing import Optional, Sequence

#: Environment variable that tells a starting daemon it was spawned under the
#: profiler, carrying the file the capture will be written to. The successor
#: pops it before anything it starts can inherit it (``__main__.main``), the
#: same way :data:`daemon.__main__.SUCCESSOR_PORT_ENV` is handled -- a
#: marker left in the environment would reach every session the daemon
#: launches and survive into later generations.
ENV_OUTPUT = "CLAUNCH_DAEMON_PROFILE_OUT"

#: How long one capture runs. The stalls this exists for happen in the first
#: minutes of a boot (the successor's restore and its first 85s of load), so
#: a bounded window is enough and keeps a long-lived daemon's sample buffer
#: from growing for hours. The profiler detaches at the end; the daemon is
#: not restarted and does not stop being the daemon.
DURATION = 600

#: Samples per second. 100 is py-spy's default and what the stall
#: investigations in this repository used, so the captures are comparable.
RATE = 100

#: Raw output, not a pre-rendered flamegraph: it is line-oriented and written
#: as samples arrive (measured: the file existed at the end of a 2s window),
#: so a reader can look at a partial capture while the daemon still runs, and
#: the same file can be rendered by anything that understands py-spy's raw
#: format.
FORMAT = "raw"

#: Set by the starting daemon (:func:`note_boot`), read by :func:`info`.
#: Module state is enough: the reader and the writer are the same process.
_STATE = {
    "active": False,
    "output": None,
    "since": None,
}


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


def command(argv: Sequence[str], output: str) -> list[str]:
    """``argv`` (the daemon's own launch command) under the profiler.

    The profiler is the parent, which is the whole point: ptrace_scope=1
    allows a parent to trace its child, and py-spy records from the child's
    first instruction. ``--duration`` bounds the capture; when it ends
    py-spy writes ``output`` and detaches, leaving the daemon running.
    """
    exe = find_py_spy()
    if exe is None:
        raise FileNotFoundError("py-spy is not installed")
    return [
        exe,
        "record",
        "-f",
        FORMAT,
        "-r",
        str(RATE),
        "-d",
        str(DURATION),
        "-o",
        output,
        "--",
        *argv,
    ]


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
        "duration": DURATION,
        "rate": RATE,
    }
