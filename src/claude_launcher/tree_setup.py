"""Prepare a work tree before a local test run (claunch-fdb2r).

A pool worker prepares every lease's checkout (``pool_setup``); a session's
own run -- ``claunch window run``, ``tools/changed_tests.py`` -- used the tree
as it found it. A fresh worktree has an empty ``.venv``, so its pytest either
fails to start or is another checkout's (claunch-7sj, claunch-mhgd3).

With ``daemon.window_setup`` on, a run first compares the tree with the stamp
the last setup left and, when they differ, runs the same setup protocol as a
pool worker (``.claunch/pool.yaml``, else claunch's lockfile rule) and writes
a new stamp. All of it happens before the window is asked for, so no slot is
held while ``uv sync`` or ``npm ci`` runs.

The stamp records the plan (its source and commands), a hash of every file the
plan is chosen from, the platform, and which environment directories
(``.venv``, ``node_modules``) existed after setup; any of these changing, or
a recorded directory missing, makes the next run prepare again. Stamp and lock
live in the tree's git directory (``git rev-parse --absolute-git-dir``), which
is per worktree, outside the tree and removed with the worktree.

Locks: setup takes the tree's lock exclusively; a test run holds it shared for
the life of its process, so a setup never rewrites an environment a test in
the same tree is using. Moving from exclusive to shared is not one step on
``flock``, so after the shared lock is held the stamp is read again and, if
another process changed the tree meanwhile, the whole round repeats.

A tree that is the checkout the running daemon was started from (its
``daemon.json`` ``code.repo``) is not prepared: the daemon imports from that
environment.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform as platform_mod
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable, List, Optional

from . import pool_setup

SETTING = "window_setup"
#: ``0`` turns the setup off for this process and its children: paths that
#: prepare the tree themselves (the landing preview, a train) set it, and a
#: run that holds the tree's lock sets it for the commands it starts.
ENV = "CLAUNCH_WINDOW_SETUP"
STAMP = "claunch-setup-stamp.json"
LOCK = "claunch-setup.lock"
#: The files the plan is chosen from (``pool_setup.read_file``/``auto``).
INPUT_FILES = (pool_setup.FILE, "uv.lock", "pyproject.toml", "package-lock.json",
               "pnpm-lock.yaml")
ENV_DIRS = (".venv", "node_modules")
STAMP_VERSION = 1
#: Rounds of setup -> shared lock -> re-check before giving up.
MAX_ROUNDS = 3

Out = Callable[[str], None]


class SetupFailed(RuntimeError):
    """The tree could not be prepared; the message says which step and why."""


@dataclass
class Result:
    #: off | no-git | daemon | no-plan | fresh | prepared
    status: str
    reason: str = ""


def _stderr(line: str) -> None:
    print(f"setup: {line}", file=sys.stderr, flush=True)


def os_name() -> str:
    return {"windows": "windows", "darwin": "macos"}.get(platform_mod.system().lower(), "linux")


def enabled(no_setup: bool = False, cfg: Optional[dict] = None) -> tuple:
    """(on, why): the flag, then the environment, then ``daemon.window_setup``."""
    if no_setup:
        return False, "--no-setup"
    if os.environ.get(ENV, "").strip() == "0":
        return False, f"{ENV}=0"
    if cfg is None:
        from . import store

        try:
            cfg = store.daemon_config()
        except Exception as exc:  # an unreadable settings file must not stop a test run
            return False, f"settings unreadable: {exc}"
    return bool(cfg.get(SETTING)), f"daemon.{SETTING}"


def _git(tree: Path, *args: str) -> Optional[str]:
    try:
        done = subprocess.run(["git", *args], cwd=tree, capture_output=True, text=True,
                              timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


def daemon_checkout() -> Optional[Path]:
    """The checkout the daemon was started from (``daemon.json`` ``code.repo``)."""
    from .daemon import paths

    try:
        doc = json.loads(paths.daemon_json().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    repo = ((doc or {}).get("code") or {}).get("repo") if isinstance(doc, dict) else None
    return Path(repo).resolve() if isinstance(repo, str) and repo else None


def fingerprint(tree: Path, os_: str) -> dict:
    """What the stamp is compared on. The plan is not in it: it is a function
    of these files and the platform (``pool_setup.plan_for`` without a
    workspace setting), so a process without ``yaml`` -- a run in a fresh
    tree's empty ``.venv`` -- can still check the stamp."""
    files = {}
    for name in INPUT_FILES:
        path = tree / name
        try:
            files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            files[name] = None
    return {"version": STAMP_VERSION, "os": os_, "files": files}


def read_stamp(path: Path) -> Optional[dict]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def stale(stamp: Optional[dict], fp: dict, tree: Path) -> Optional[str]:
    """Why the tree needs preparing, or None when the stamp still holds."""
    if stamp is None:
        return "no stamp"
    for key in ("version", "os", "files"):
        if stamp.get(key) != fp[key]:
            return f"{key} changed"
    for name in stamp.get("env_dirs") or []:
        if not (tree / name).is_dir():
            return f"{name} is gone"
    return None


def write_stamp(path: Path, fp: dict, tree: Path, plan: pool_setup.Plan,
                extra: Optional[dict] = None) -> None:
    doc = dict(fp, env_dirs=[d for d in ENV_DIRS if (tree / d).is_dir()],
               plan={"source": plan.source, "steps": [s.text for s in plan.steps]},
               **(extra or {}))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def run_plan(tree: Path, plan: pool_setup.Plan, out: Out) -> None:
    env = dict(os.environ)
    # The tree's own environment, not the caller's (a session's shell may have
    # another checkout's venv active).
    for name in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"):
        env.pop(name, None)
    total = len(plan.steps)
    for index, step in enumerate(plan.steps, 1):
        if step.argv is None:
            out(f"step {index}/{total} skipped: {step.text}")
            continue
        out(f"step {index}/{total} ({plan.source}): {step.text}")
        try:
            done = subprocess.run(step.argv, cwd=tree, env=env, timeout=step.timeout,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except FileNotFoundError:
            raise SetupFailed(f"step {index}/{total} {step.text}: command not found") from None
        except subprocess.TimeoutExpired:
            raise SetupFailed(f"step {index}/{total} {step.text}: "
                              f"no exit within {step.timeout:g}s") from None
        if done.returncode != 0:
            tail = done.stdout.decode("utf-8", "replace")[-1500:]
            raise SetupFailed(f"step {index}/{total} ({plan.source}) {step.text} "
                              f"exit {done.returncode}:\n{tail}")


# ---- the tree lock -------------------------------------------------------- #

def _open(path: Path) -> BinaryIO:
    handle = path.open("a+b")
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"\0")
        handle.flush()
    return handle


if os.name == "nt":  # pragma: no cover - exercised on Windows only
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class _Overlapped(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                    ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                    ("hEvent", wintypes.HANDLE)]

    _EXCLUSIVE, _FAIL_NOW = 0x2, 0x1

    def _lock(handle: BinaryIO, exclusive: bool, block: bool) -> bool:
        flags = (_EXCLUSIVE if exclusive else 0) | (0 if block else _FAIL_NOW)
        ok = ctypes.windll.kernel32.LockFileEx(
            msvcrt.get_osfhandle(handle.fileno()), flags, 0, 1, 0,
            ctypes.byref(_Overlapped()))
        return bool(ok)

    def _unlock(handle: BinaryIO) -> None:
        ctypes.windll.kernel32.UnlockFileEx(
            msvcrt.get_osfhandle(handle.fileno()), 0, 1, 0, ctypes.byref(_Overlapped()))
else:
    import fcntl

    def _lock(handle: BinaryIO, exclusive: bool, block: bool) -> bool:
        mode = (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | (0 if block else fcntl.LOCK_NB)
        try:
            fcntl.flock(handle.fileno(), mode)
        except BlockingIOError:
            return False
        return True

    def _unlock(handle: BinaryIO) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def take(path: Path, exclusive: bool, out: Out) -> BinaryIO:
    """The lock, waiting (and saying so once) while another process holds it."""
    handle = _open(path)
    if not _lock(handle, exclusive, block=False):
        out(("waiting for the tests running in this tree to end before preparing it"
             if exclusive else "waiting for the setup running in this tree to end")
            + f" ({path})")
        _lock(handle, exclusive, block=True)
    return handle


def release(handle: Optional[BinaryIO]) -> None:
    if handle is None:
        return
    try:
        _unlock(handle)
    except OSError:
        pass
    handle.close()


#: Shared locks this process holds for its test run; the OS drops them at exit.
_held: List[BinaryIO] = []


def release_all() -> None:
    while _held:
        release(_held.pop())


# ---- the entry point ------------------------------------------------------ #

def ensure(tree: Path, *, no_setup: bool = False, cfg: Optional[dict] = None,
           out: Out = _stderr) -> Result:
    """Check the tree, prepare it when its stamp no longer holds, and keep the
    tree's lock shared until this process exits (or :func:`release_all`).
    Raises :class:`SetupFailed` when a step fails or the plan cannot be read."""
    on, why = enabled(no_setup, cfg)
    if not on:
        return Result("off", why)
    top_s = _git(Path(tree), "rev-parse", "--show-toplevel")
    git_dir_s = _git(Path(tree), "rev-parse", "--absolute-git-dir")
    if top_s is None or git_dir_s is None:
        out(f"skipped: {tree} is not a git work tree (no place for the stamp)")
        return Result("no-git", str(tree))
    top, git_dir = Path(top_s).resolve(), Path(git_dir_s)
    daemon_repo = daemon_checkout()
    if daemon_repo is not None and daemon_repo == top:
        out(f"skipped: {top} is the checkout the running daemon was started from; "
            "preparing it would change the environment the daemon imports from")
        return Result("daemon", str(top))
    from . import test_exec, worker_lease

    os_ = os_name()
    try:
        plan = pool_setup.plan_for(top, workspace_setup=None, os_name=os_,
                                   uv_rule=worker_lease.default_setup,
                                   default_timeout=test_exec.SETUP_TIMEOUT)
    except pool_setup.SetupError as exc:
        raise SetupFailed(str(exc)) from None
    if plan is None:
        out(f"skipped: {top} has no {pool_setup.FILE} and no lockfile claunch knows")
        return Result("no-plan", str(top))
    stamp_path, lock_path = git_dir / STAMP, git_dir / LOCK
    prepared = False
    for _ in range(MAX_ROUNDS):
        fp = fingerprint(top, os_)
        if stale(read_stamp(stamp_path), fp, top) is not None:
            handle = take(lock_path, exclusive=True, out=out)
            try:
                # Read again under the lock: a setup that held it may have
                # just prepared the tree.
                fp = fingerprint(top, os_)
                why_stale = stale(read_stamp(stamp_path), fp, top)
                if why_stale is not None:
                    out(f"preparing {top} ({why_stale})")
                    try:
                        stamp_path.unlink()
                    except OSError:
                        pass
                    run_plan(top, plan, out)
                    # Hashed after the steps: ``uv sync`` writes ``uv.lock``
                    # where none is committed (this repository's case).
                    write_stamp(stamp_path, fingerprint(top, os_), top, plan)
                    prepared = True
            finally:
                release(handle)
        if _hold_if_fresh(top, git_dir, os_, out):
            if prepared:
                out(f"prepared {top}; stamp {stamp_path}")
            return Result("prepared" if prepared else "fresh", str(top))
        # Another process changed the tree between our setup and our shared
        # lock: go round again.
    raise SetupFailed(f"{top} kept changing while it was being prepared "
                      f"({MAX_ROUNDS} rounds)")


def _hold_if_fresh(top: Path, git_dir: Path, os_: str, out: Out) -> bool:
    """Take the tree's lock shared and keep it when the stamp still holds."""
    shared = take(git_dir / LOCK, exclusive=False, out=out)
    if stale(read_stamp(git_dir / STAMP), fingerprint(top, os_), top) is None:
        _held.append(shared)
        # The commands this process starts run under its shared lock: a
        # nested run (a window run around changed_tests) must not wait for an
        # exclusive lock its own parent holds shared.
        os.environ[ENV] = "0"
        return True
    release(shared)
    return False


def ensure_external(tree: Path, *, no_setup: bool = False, claunch: str = "claunch",
                    out: Out = _stderr) -> Result:
    """:func:`ensure` for a process that may lack claunch's dependencies --
    ``tools/changed_tests.py`` started by ``uv run --no-sync`` in a fresh
    tree, whose empty ``.venv`` has no ``yaml``. The setting is read and the
    tree prepared by ``claunch window setup`` (the installed CLI, which has
    them); this process then holds the lock shared and checks the stamp with
    the standard library only."""
    if no_setup:
        return Result("off", "--no-setup")
    if os.environ.get(ENV, "").strip() == "0":
        return Result("off", f"{ENV}=0")
    top_s = _git(Path(tree), "rev-parse", "--show-toplevel")
    git_dir_s = _git(Path(tree), "rev-parse", "--absolute-git-dir")
    if top_s is None or git_dir_s is None:
        return Result("no-git", str(tree))
    top, git_dir, os_ = Path(top_s).resolve(), Path(git_dir_s), os_name()
    for _ in range(MAX_ROUNDS):
        try:
            done = subprocess.run([claunch, "window", "setup", "--json", str(top)],
                                  stdout=subprocess.PIPE, text=True)
        except FileNotFoundError:
            out(f"skipped: no {claunch} on PATH to read daemon.{SETTING} and prepare {top}")
            return Result("unavailable", f"no {claunch}")
        if done.returncode == 2:
            # An installed CLI that predates ``window setup`` (argparse's usage error).
            out(f"skipped: this {claunch} has no 'window setup' (update the installed claunch)")
            return Result("unavailable", "no window setup")
        if done.returncode != 0:
            raise SetupFailed(f"claunch window setup exit {done.returncode} (its output is above)")
        try:
            status = str(json.loads(done.stdout.strip().splitlines()[-1]).get("status"))
        except (ValueError, IndexError, AttributeError):
            raise SetupFailed(f"claunch window setup answered {done.stdout!r}") from None
        if status not in ("fresh", "prepared"):
            return Result(status, "claunch window setup")
        if _hold_if_fresh(top, git_dir, os_, out):
            return Result(status, str(top))
    raise SetupFailed(f"{top} kept changing while it was being prepared "
                      f"({MAX_ROUNDS} rounds)")
