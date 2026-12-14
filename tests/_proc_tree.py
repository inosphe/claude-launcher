"""End a process a test started, and everything it started (claunch-4d3qx).

A fixture that starts a ``bd serve`` (fake or real) used to end it with one
``killpg(SIGKILL)`` in ``finally``. That kills one group: a descendant that
moved to a group of its own stays, and nothing records which processes the
test owned once their parent is gone. This module holds the shape the browser
harness already uses (``tests/test_web_topology.py`` ``_descendants``,
``_proc_stat``, ``_kill_tree``), for the serve fixtures:

1. collect the descendants (before any signal: once the root dies its
   children are re-parented and the link to it is gone);
2. SIGTERM the root's group;
3. wait a grace period for the root to exit;
4. collect again, from the root and every pid of (1);
5. SIGKILL every collected pid whose kernel start time is unchanged (a pid
   reused during the grace is left alone), the groups those pids lead, and
   the root's group.

``src/claude_launcher/cflow/engine.py`` has a ``_kill_tree`` of the same name
that signals one group only; it is not this shape.

It also names a test run on the command line (:data:`SERVE_MARK`), so a
``bd serve`` that does outlive its test can be told from a daemon's by ``ps``
alone; the environment of a process in another namespace cannot be read, its
command line can.

What no in-process cleanup can cover is the test process itself being
SIGKILLed: no ``finally`` and no ``atexit`` runs. The fake ``bd`` covers that
by ending itself when its parent changes (``tests/test_bd_serve_orphan_reclaim.py``
``_fake_bd``).
"""

from __future__ import annotations

import atexit
import os
import shlex
import signal
import subprocess
import time
from pathlib import Path

from claude_launcher import posix_shell

#: Seconds a group gets after SIGTERM before what is left is killed.
TERM_GRACE = 5.0

#: The flag the fake ``bd`` takes on its command line. The real ``bd`` refuses
#: an unknown flag (measured, 1.3.4: ``Error: unknown flag: --claunch-test``),
#: so a real serve carries the mark in its argv[0] path instead
#: (:func:`write_marked_wrapper`, conftest's ``marked_bd_on_path``).
MARK_FLAG = "--claunch-test"


def _serve_mark() -> str:
    session = os.environ.get("CLAUNCH_SESSION") or "nosession"
    worker = os.environ.get("PYTEST_XDIST_WORKER") or "main"
    return f"claunch-test-{session}-{worker}-{os.getpid()}"


#: This pytest process's mark: session, xdist worker and pid.
SERVE_MARK = _serve_mark()


def write_marked_wrapper(where, real) -> Path:
    """``<where>/<SERVE_MARK>/bd``: a script that becomes ``real`` in the same
    pid with argv[0] set to its own (marked) path.

    Nothing but ``exec -a``: the kernel hands the interpreter the script's
    full path as ``$0``, so a ``bd`` found on PATH shows that path on its
    command line. ``exec -a`` is bash's (dash has none), hence bash.
    """
    bash = posix_shell.find_posix_bash()
    if bash is None:
        raise FileNotFoundError("no bash for the marked bd wrapper")
    path = Path(where) / SERVE_MARK / os.path.basename(real)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!{bash}\nexec -a "$0" {shlex.quote(str(real))} "$@"\n')
    path.chmod(0o755)
    return path


def proc_stat(pid):
    """``(ppid, starttime)`` from ``/proc/<pid>/stat``, or None (gone, or no
    ``/proc``). The command name may hold spaces and parentheses, so the
    fields are counted from the last ``)``."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
            rest = fh.read().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return None
    try:
        if rest[0] == "Z":
            return None
        return int(rest[1]), int(rest[19])
    except (IndexError, ValueError):
        return None


def process_table():
    """``{pid: (ppid, starttime)}`` for every live process in ``/proc``."""
    table = {}
    proc_dir = Path("/proc")
    if not proc_dir.is_dir():
        return table
    for entry in proc_dir.iterdir():
        if entry.name.isdigit():
            stat = proc_stat(int(entry.name))
            if stat is not None:
                table[int(entry.name)] = stat
    return table


def descendants(roots, table=None):
    """``{pid: starttime}`` for every descendant of the ``roots`` pids."""
    table = process_table() if table is None else table
    children = {}
    for pid, (ppid, _start) in table.items():
        children.setdefault(ppid, []).append(pid)
    found, stack = {}, list(roots)
    while stack:
        for child in children.get(stack.pop(), ()):
            if child not in found:
                found[child] = table[child][1]
                stack.append(child)
    return found


def _quietly(fn, *args):
    try:
        fn(*args)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def kill_tree(root, *, grace=TERM_GRACE, table=process_table, stat=proc_stat,
              kill=os.kill, killpg=None, getpgid=None,
              wait_exit=None, own_group=None):
    """End ``root`` (a pid leading its own group) and everything it started.

    The five steps are the module docstring's. ``wait_exit(timeout)`` waits
    for the root itself (a ``Popen.wait``); without one the root's
    ``/proc`` entry is polled. Every collaborator is a parameter so the order
    and the reuse check can be measured without a process. ``killpg`` and
    ``getpgid`` default to the ``os`` functions at call time: Windows has
    neither, and a default bound at import made the module unimportable
    there (claunch-jtiaw.1.1.4).
    """
    if os.name == "nt":                             # pragma: no cover
        _quietly(kill, root, signal.SIGTERM)
        return
    killpg = os.killpg if killpg is None else killpg
    getpgid = os.getpgid if getpgid is None else getpgid
    own = os.getpgrp() if own_group is None else own_group
    first = descendants([root], table())
    root_start = (stat(root) or (None, None))[1]
    _quietly(killpg, root, signal.SIGTERM)
    if wait_exit is not None:
        try:
            wait_exit(grace)
        except subprocess.TimeoutExpired:
            pass
    else:
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline and stat(root) is not None:
            time.sleep(0.05)
    later = descendants([root, *first], table())
    tree = {**later, **first}
    if root_start is not None:
        tree.setdefault(root, root_start)

    def same(pid, start):
        now = stat(pid)
        return now is not None and (start is None or now[1] == start)

    live = {pid: start for pid, start in tree.items() if same(pid, start)}
    groups = {root}
    for pid in live:
        try:
            groups.add(getpgid(pid))
        except OSError:
            pass
    for group in groups - {own}:
        _quietly(killpg, group, signal.SIGKILL)
    for pid, start in live.items():
        if same(pid, start):
            _quietly(kill, pid, signal.SIGKILL)


#: Roots a fixture started and has not ended yet (pid -> its Popen).
_TRACKED: dict = {}


def track(proc):
    """Remember ``proc`` until :func:`release`; ended at interpreter exit."""
    _TRACKED[proc.pid] = proc
    return proc


def release(proc, *, grace=TERM_GRACE):
    """End ``proc``'s tree and forget it. Safe to call on a dead process."""
    _TRACKED.pop(proc.pid, None)
    if proc.poll() is None:
        kill_tree(proc.pid, grace=grace, wait_exit=lambda t: proc.wait(timeout=t))
    else:
        # The leader is gone and its children were re-parented, so the tree
        # can no longer be walked; a member still in its group can be reached.
        if os.name != "nt":
            _quietly(os.killpg, proc.pid, signal.SIGKILL)
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass


@atexit.register
def _release_all():                                 # pragma: no cover
    """A fixture whose ``finally`` did not run (an exit that skipped
    teardown) still leaves nothing behind when the interpreter exits."""
    for proc in list(_TRACKED.values()):
        release(proc, grace=1.0)
