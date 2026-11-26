"""One initialized embedded bd board per pytest run, copied by every test
that needs a fresh one (claunch-ctmem).

``bd init`` on an embedded board takes 20 to 50 s on this machine, and
nearly all of that is waiting for the disk to sync: the same init on tmpfs
takes 2 to 4 s (measured with ``tools/isolated_home.py``; the
claunch-ctmem FOUND comment has the table). Four modules each began with
their own ``bd init --prefix t``: test_cli_beads, test_bd_settle,
test_milestone and test_cflow_landing_queue. Module-scoped fixtures already
kept that to one init per module, but under ``pytest-xdist`` a module-scoped
fixture runs once per worker the module's tests land on, and the four modules
never shared a board.

This module builds the board once for the whole run -- across xdist workers
too -- and hands out copies. A copied board is a board of its own: an issue
created in the copy is not in the original, and nothing in ``.beads`` names
the directory the board was made in (measured for test_cli_beads, which
already copied a module-level board).

**The one board.** ``git init -q -b master`` and then
``bd init --skip-agents --prefix t`` in that directory, with no ``--db``.
The four modules used slightly different argv: test_cli_beads ran
``bd --db <root>/.beads/beads.db init --prefix t`` with no git repository,
test_cflow_landing_queue ran ``bd init --prefix t`` without
``--skip-agents``. Compared on this machine, the boards differ only in the
files around ``.beads``: git hooks under ``.beads/hooks`` when a git
repository is present, and agent instruction files (``AGENTS.md``,
``CLAUDE.md``, ``.claude/``, ``.codex/``, ``.cursor/``, ``.agents/``) without
``--skip-agents``. None of the four tests reads those files. The build pins
the board with ``BEADS_DIR`` and gives no ``--db``, as test_cli_beads already
did: the run's base temp directory may be under the home (a sweep's basetemp
is under the launcher home), and there bd's walk up from the cwd reaches
``~/.beads`` (test_cli_beads ``_board_outside_home``).

**Sharing across workers.** The board lives in the run's base temp root
(the parent of each worker's ``popen-gwN``), so pytest's own basetemp
rotation removes it. The first worker to create ``bd-template.lock`` with
``bd-template.lock`` builds it in ``bd-template.build`` and renames that to
``bd-template``; the others wait for ``bd-template`` to appear. Only the
rename marks the board complete: a ``bd-template.build`` is never handed
out. A build that fails writes ``bd-template.failed`` with the reason, and
the waiting workers fail with it instead of waiting out the timeout.

**A builder that dies** (claunch-4clj6). The lock names its owner: a worker
writes ``owner`` (its pid, and the process start time where the system
gives one) into a directory of its own and renames that directory to
``bd-template.lock``. The rename is atomic and fails when the lock exists,
so the lock never exists without its owner record. A waiting worker checks
on every poll that the owner still runs -- ``os.kill(pid, 0)`` and the
start time in ``/proc/<pid>/stat`` on POSIX (a reused pid has another start
time; a zombie counts as gone), ``OpenProcess`` / ``GetExitCodeProcess`` /
``GetProcessTimes`` on Windows. When it does not, the waiter renames the
lock to ``bd-template.dead-<pid>-<start>``, removes the dead builder's
``bd-template.build`` and takes the lock itself. That tombstone is not
removed: a second waiter that read the same dead owner then fails to rename
the new owner's lock onto it (the target exists and is not empty) and goes
back to waiting instead of taking a live lock. Before this, a worker killed
mid-build (xdist ``--max-worker-restart``, a timeout kill) left every other
worker waiting the full ``WAIT_SECONDS``.

Do not write to the template itself: every caller gets a copy.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Callable

import pytest

NAME = "bd-template"
WAIT_SECONDS = 600


def _root(tmp_path_factory) -> Path:
    base = tmp_path_factory.getbasetemp()
    return base.parent if os.environ.get("PYTEST_XDIST_WORKER") else base


def _build(dest: Path) -> None:
    # ``BEADS_DIR`` pins the board to ``dest``: without it bd resolves the
    # board by walking up from the cwd, and with ``~/.beads/embeddeddolt``
    # present an init under the home exits 0 having written to the home's
    # board (test_cli_beads ``_board_outside_home``, claunch-0vtm9.4.1.1.1).
    env = {**os.environ, "BD_NON_INTERACTIVE": "1",
           "BEADS_DIR": str(dest / ".beads")}
    dest.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "master"], cwd=dest, env=env,
                   check=True, capture_output=True)
    p = subprocess.run(["bd", "init", "--skip-agents", "--prefix", "t"],
                       cwd=dest, env=env, capture_output=True, text=True,
                       timeout=300)
    if p.returncode != 0:
        raise RuntimeError(f"bd init exited {p.returncode}: "
                           f"{(p.stdout + p.stderr)[-1000:]}")
    # exit 0 alone does not say WHERE the board went (see above).
    if not (dest / ".beads" / "embeddeddolt").is_dir():
        raise RuntimeError(f"bd init exited 0 but made no board in {dest}: "
                           f"{(p.stdout + p.stderr)[-1000:]}")


def _proc_start(pid: int) -> str | None:
    """The process's start time as the system records it, or None when the
    system gives none (or the process is gone). Two processes that share a
    pid have different start times."""
    if sys.platform == "win32":
        return _win_proc(pid)[1]
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except OSError:
        return None
    # comm (field 2) may hold spaces and parentheses; the rest follows the
    # last ')'. starttime is field 22, the 20th after comm.
    return stat.rpartition(")")[2].split()[19]


def _win_proc(pid: int) -> tuple[bool, str | None]:
    """(runs, creation time) of a Windows process."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    handle = k32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not handle:
        # 5 is access denied: the process exists. Anything else (87, invalid
        # parameter) means no such process.
        return ctypes.get_last_error() == 5, None
    try:
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True, None
        if code.value != 259:  # STILL_ACTIVE
            return False, None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetProcessTimes(handle, *map(ctypes.byref, times)):
            return True, None
        created = times[0]
        return True, str((created.dwHighDateTime << 32) | created.dwLowDateTime)
    finally:
        k32.CloseHandle(handle)


def _owner_alive(owner: dict) -> bool:
    """Whether the process the lock's owner record names still runs."""
    pid = owner.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform == "win32":
        runs, start = _win_proc(pid)
    else:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass  # someone else's process: it exists
        try:
            state = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
            if state.rpartition(")")[2].split()[0] in ("Z", "X"):
                return False  # killed, not yet reaped
        except OSError:
            pass
        runs, start = True, _proc_start(pid)
    if not runs:
        return False
    recorded = owner.get("start")
    return recorded is None or start is None or recorded == start


def _take_lock(root: Path) -> bool:
    """Make ``bd-template.lock`` this process's, atomically: True when it
    is ours, False when another process holds it."""
    pid = os.getpid()
    mine = root / f"{NAME}.lock.{pid}-{uuid.uuid4().hex[:8]}"
    mine.mkdir()
    (mine / "owner").write_text(
        json.dumps({"pid": pid, "start": _proc_start(pid)}), encoding="utf-8")
    try:
        mine.rename(root / f"{NAME}.lock")
        return True
    except OSError:
        # exists (POSIX ENOTEMPTY/EEXIST, Windows FileExistsError)
        shutil.rmtree(mine, ignore_errors=True)
        return False


def _reclaim_if_dead(root: Path) -> bool:
    """Move a dead owner's lock aside. True when this call moved it."""
    lock = root / f"{NAME}.lock"
    try:
        owner = json.loads((lock / "owner").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False  # released or just reclaimed: try to take it again
    except (OSError, ValueError):
        owner = {}
    if _owner_alive(owner):
        return False
    tomb = root / f"{NAME}.dead-{owner.get('pid')}-{owner.get('start')}"
    try:
        lock.rename(tomb)
    except OSError:
        return False  # another waiter reclaimed it first
    shutil.rmtree(root / f"{NAME}.build", ignore_errors=True)
    return True


def _obtain(root: Path, build: Callable[[Path], None] | None = None,
            wait: float = WAIT_SECONDS) -> Path:
    """The completed board under ``root``, built here (by ``build``) when no
    live process is building it. Raises ``RuntimeError`` when the build
    failed here or elsewhere, ``TimeoutError`` when a live builder took
    longer than ``wait`` seconds."""
    build = build or _build
    ready = root / NAME
    failed = root / f"{NAME}.failed"
    deadline = time.monotonic() + wait
    while True:
        if ready.is_dir():
            return ready
        if failed.exists():
            raise RuntimeError(failed.read_text(encoding="utf-8"))
        if _take_lock(root):
            break
        if _reclaim_if_dead(root):
            continue
        if time.monotonic() >= deadline:
            raise TimeoutError(f"the shared bd board did not appear in "
                               f"{root} within {wait} s")
        time.sleep(0.2)
    if ready.is_dir():  # the previous owner finished, then died
        return ready
    staging = root / f"{NAME}.build"
    shutil.rmtree(staging, ignore_errors=True)
    try:
        build(staging)
    except Exception as exc:
        failed.write_text(str(exc), encoding="utf-8")
        raise
    _publish(staging, ready)
    return ready


RENAME_SECONDS = 60


def _publish(staging: Path, ready: Path, seconds: float = RENAME_SECONDS
             ) -> None:
    """Rename the finished build into place, retrying a sharing violation.

    On Windows a directory cannot be renamed while any process holds a file
    under it open, and the rename then fails with WinError 32. Sweep
    e68b502d (sha 08309bccaa) failed this rename right after a build that
    had exited 0; which process held the file is unknown (원인 미상), and the
    same build on this machine renamed at once when run alone. The holder
    is not this process -- the build has returned -- so waiting for it to
    let go is the remedy available here. A rename still refused after
    ``seconds`` raises as before, and the waiters fail with it through
    ``bd-template.failed``."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            staging.rename(ready)
            return
        except PermissionError as exc:
            if time.monotonic() >= deadline:
                (staging.parent / f"{NAME}.failed").write_text(
                    f"rename {staging} -> {ready} refused for {seconds} s: "
                    f"{exc}", encoding="utf-8")
                raise
            time.sleep(0.5)


def template(tmp_path_factory) -> Path:
    """The run's initialized board. Built by whichever worker asks first."""
    if shutil.which("bd") is None:
        pytest.skip("bd is not installed on this machine")
    root = _root(tmp_path_factory)
    try:
        return _obtain(root)
    except (RuntimeError, TimeoutError) as exc:
        pytest.fail(f"the shared bd board failed to build: {exc}")


def copy_board(tmp_path_factory, dest: Path) -> Path:
    """A fresh board of its own at ``dest`` (which may already exist, empty
    or not): a copy of the run's template."""
    shutil.copytree(template(tmp_path_factory), dest, symlinks=True,
                    dirs_exist_ok=True)
    return dest
