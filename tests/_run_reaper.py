"""No process a test started outlives the pytest that started it (claunch-8o0my).

On 2026-11-30, 16 processes started by tests were found under the subreaper
hours to days after their pytest was gone: two ``claude_launcher.daemon --name
adopt`` (tests/test_ptyhost_adopt.py) with their PTY host, session child and
``powershell.exe`` helper; ``--name a`` / ``--name b`` with a ``psmux-relay``
(tests/test_multi_daemon_mesh.py); nine ``dolt sql-server``. SIGKILLing the
pytest while those tests ran reproduced the first two shapes exactly: fixture
teardown never runs, and the daemon (``start_new_session``), its PTY host (its
own session again) and the host's session children (each its own session) are
reached by no process-group or descendant sweep of pytest. tests/_dolt_reaper.py
already closes the gap for the dolt servers (claunch-7qowo, 2026-11-25, after
every one of the nine had started); this closes it for everything else.

The handle is the run's owner mark, ``CLAUNCH_PTYHOST_OWNER`` (set by
tests/conftest.py at import, a fresh value in every pytest process, xdist
workers included). Every process a test starts inherits it through the
environment -- the daemon, the PTY host it starts (``ptyhost.client.start_host``
hands the environment on), the sessions, ``bd`` and the ``dolt`` it starts,
the relay -- whatever session or process group it moved to. ``/proc/<pid>/environ``
is the environment at ``exec``, so a mark is read as the process got it.

* :func:`start_watcher` starts a detached watcher (double fork + ``setsid``,
  so a window cancel's descendant sweep does not take it too) that holds the
  read end of a pipe only this pytest has the write end of. When pytest ends
  for any reason -- a normal exit or SIGKILL -- the watcher reads EOF and
  SIGKILLs every process carrying the mark, until a scan finds none. The
  watcher itself is started without the mark.
* The watcher is also given the run's base temp (its argv carries it as
  ``--reaper-root=<path>``, which :func:`_under` skips so the watcher is never
  mistaken for a leftover of its own run). A child whose environment was built
  from scratch carries no mark, and the session-end check below cannot run
  after SIGKILL; without the roots that child would outlive a killed run
  (measured: claunch-8o0my, 2026-12-02).
* The watcher never kills the pytest it watches or that pytest's ancestors
  (its argv carries their pids as ``--reaper-spare=<pid>``). The pytest
  closes the pipe while it is still shutting down; a pytest started with an
  argument that names its own base temp -- ``--basetemp <path>`` as two
  arguments, ``--junit-xml <root>/x.xml`` -- otherwise counted as a leftover of
  its own run and was SIGKILLed on the way out (claunch-0o5rb).
* :func:`leftovers` is the session-end check: the processes still carrying
  the mark, or naming a path under the run's base temp in their argv.

Linux only: it needs ``/proc/<pid>/environ``. Elsewhere every function is a
no-op and the behaviour is what it was. Run as a script, this file is the
watcher (``python -I _run_reaper.py <mark>``); it imports only the standard
library.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from typing import Callable, Iterable, List, Optional

MARK_ENV = "CLAUNCH_PTYHOST_OWNER"

#: How the watcher's argv carries the run's base temp. ``_under`` skips it, so
#: the watcher never counts as a leftover of the run it watches.
ROOT_ARG = "--reaper-root="

#: How the watcher's argv carries the pids it must never kill: the pytest
#: that started it and that pytest's ancestors (claunch-0o5rb).
SPARE_ARG = "--reaper-spare="


def supported() -> bool:
    return sys.platform.startswith("linux") and os.path.exists("/proc/self/environ")


def _read(pid: int, name: str) -> List[bytes]:
    try:
        with open(f"/proc/{pid}/{name}", "rb") as fh:
            return [a for a in fh.read().split(b"\0") if a]
    except OSError:
        return []


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            state = fh.read().rsplit(b")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state not in (b"Z", b"X")


def _ancestors() -> set:
    """This process and its ancestors: their argv names the base temp
    (``--basetemp=...``) and none of them is a leftover."""
    seen = set()
    pid = os.getpid()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        try:
            with open(f"/proc/{pid}/stat", "rb") as fh:
                pid = int(fh.read().rsplit(b")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            break
    return seen


def _under(argv: List[str], roots: Iterable[str]) -> bool:
    """Whether an argument names a path under one of ``roots``. The run's own
    base temp is skipped in both forms, ``--basetemp=<path>`` and the two
    arguments ``--basetemp <path>`` (claunch-0o5rb)."""
    after_basetemp = False
    for arg in argv:
        if after_basetemp:
            after_basetemp = False
            continue
        if arg == "--basetemp":
            after_basetemp = True
            continue
        if arg.startswith("--basetemp") or arg.startswith(ROOT_ARG):
            continue
        value = arg.split("=", 1)[1] if arg.startswith("-") and "=" in arg else arg
        for root in roots:
            if value == root or value.startswith(root + os.sep):
                return True
    return False


def marked(mark: str, roots: Iterable[str] = (),
           keep: Optional[Callable[[List[str]], bool]] = None,
           spare: Iterable[int] = ()) -> List[int]:
    """Live pids carrying ``mark`` in their environment, or (with ``roots``)
    naming a path under one of ``roots`` in their argv. ``keep`` narrows the
    answer by argv. Never this process or its ancestors, nor a pid in
    ``spare``."""
    if not supported() or not mark:
        return []
    entry = f"{MARK_ENV}={mark}".encode()
    roots = [os.path.realpath(str(r)) for r in roots] + [str(r) for r in roots]
    skip = _ancestors() | set(spare)
    found = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        if pid in skip:
            continue
        argv = [a.decode("utf-8", "replace") for a in _read(pid, "cmdline")]
        if not argv:  # a kernel thread, a zombie, or not ours to read
            continue
        if not (entry in _read(pid, "environ") or (roots and _under(argv, roots))):
            continue
        if keep is not None and not keep(argv):
            continue
        if _alive(pid):
            found.append(pid)
    return found


def kill(mark: str, roots: Iterable[str] = (),
         keep: Optional[Callable[[List[str]], bool]] = None,
         rounds: int = 20, spare: Iterable[int] = ()) -> List[int]:
    """SIGKILL what :func:`marked` finds, again until a scan finds nothing
    (a dying daemon can still start a child between two scans)."""
    killed: List[int] = []
    spare = set(spare)
    for _ in range(rounds):
        pids = marked(mark, roots, keep, spare)
        if not pids:
            break
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                continue
            if pid not in killed:
                killed.append(pid)
        time.sleep(0.1)
    return killed


def describe(pid: int) -> str:
    argv = " ".join(a.decode("utf-8", "replace") for a in _read(pid, "cmdline"))
    return f"{pid}: {argv[:300]}"


def leftovers(mark: str, roots: Iterable[str] = (), grace: float = 5.0) -> List[str]:
    """What is still running at the end of a session, described; empty when
    nothing is. A process that is on its way out gets ``grace`` seconds."""
    deadline = time.monotonic() + grace
    pids = marked(mark, roots)
    while pids and time.monotonic() < deadline:
        time.sleep(0.2)
        pids = marked(mark, roots)
    return [describe(pid) for pid in pids]


#: The watchers this process started, by mark. Held here for the life of the
#: process: a handle that were collected would close its pipe, and the
#: watcher would take that for pytest's end and kill the run's processes.
_HELD: dict = {}


def start_watcher(mark: str, roots: Iterable[str] = ()) -> Optional[subprocess.Popen]:
    """Start the watcher for ``mark`` once per process (its ``stdin`` is the
    pipe's write end). ``roots`` (the run's base temp) lets it also end a child
    that carries no mark but names a path under one of them: the shape a test
    that built its child's environment from scratch leaves, which the
    session-end check can only report while the run exits normally."""
    if not supported() or not mark or not hasattr(os, "fork"):
        return None
    if mark in _HELD:
        return _HELD[mark]
    env = {k: v for k, v in os.environ.items() if k != MARK_ENV}
    root_args = [ROOT_ARG + os.path.realpath(str(r)) for r in roots if r]
    # This process and its ancestors: the watcher runs while this pytest is
    # still shutting down, and its argv may name the root (claunch-0o5rb).
    spare_args = [SPARE_ARG + str(pid) for pid in sorted(_ancestors())]
    proc = subprocess.Popen(
        [sys.executable, "-I", os.path.abspath(__file__), mark, *root_args,
         *spare_args],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, close_fds=True, env=env)
    # The intermediate child forks the watcher and exits at once.
    proc.wait(timeout=30)
    _HELD[mark] = proc
    return proc


def _watch(mark: str, roots: Iterable[str] = (), spare: Iterable[int] = ()) -> None:
    if os.fork() != 0:
        os._exit(0)
    os.setsid()
    try:
        while sys.stdin.buffer.read(65536):
            pass
    except OSError:
        pass
    kill(mark, roots, spare=spare)


if __name__ == "__main__":
    _watch(sys.argv[1],
           [a[len(ROOT_ARG):] for a in sys.argv[2:] if a.startswith(ROOT_ARG)],
           [int(a[len(SPARE_ARG):]) for a in sys.argv[2:] if a.startswith(SPARE_ARG)])
