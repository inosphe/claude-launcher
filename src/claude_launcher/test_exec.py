"""Running a test suite in a throwaway checkout, outside the daemon.

The pieces the borrower (``daemon/window_borrow.py``, claunch-ohsyx) and the
test worker (``worker_lease.py``, claunch-i5bqz.2) share: the check on a
lent run's pytest arguments, the commit fetch, the detached checkout and its
tree check, the test environment's setup command and interpreter, the
suite's isolated environment, the subprocess runner and the process kill.

Nothing here imports the daemon package: ``claunch worker`` runs on machines
without a daemon. The borrower re-exports every name it used to define, so
its behaviour and the points its tests patch are unchanged.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import logging
import os
import posixpath
import signal
import subprocess
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable, List, Optional

from . import reposync, test_window

log = logging.getLogger(__name__)

#: What of a run travels back. The output's tail carries pytest's summary
#: and short failure lines, which is what ``tools/sweep.py`` reads.
OUTPUT_TAIL = 256 * 1024
JUNIT_MAX = 4 * 1024 * 1024
GIT_TIMEOUT = 300.0
SETUP_TIMEOUT = 1800.0


#: pytest options that change which configuration, conftest files or plugins
#: a run loads. The lender's arguments select tests; they may not reach past
#: the borrower's checkout or swap its plugins (claunch-onqp6).
_SCOPE_OPTIONS = ("--config-file", "--rootdir", "--confcutdir", "--override-ini")
# The long options a lent run may carry, by what follows them: nothing, a
# value that is not a path, or a path the checkout check applies to. A value
# comes after ``=`` or as the next token. Any other long option -- a
# plugin's ``--tx``/``--px``, ``--pdbcls``, ``--pythonwarnings`` -- is
# refused rather than guessed at.
_LONG_FLAGS = frozenset((
    "--lf", "--last-failed", "--ff", "--failed-first", "--nf", "--new-first",
    "--sw", "--stepwise", "--sw-skip", "--strict-markers", "--no-header",
    "--no-summary", "--quiet", "--verbose", "--exitfirst", "--showlocals",
    "--runxfail", "--disable-warnings"))
_LONG_VALUED = frozenset((
    "--tb", "--maxfail", "--durations", "--durations-min", "--capture",
    "--numprocesses", "--maxprocesses", "--dist", "--color", "--verbosity"))
_LONG_PATHS = frozenset(("--deselect", "--ignore", "--ignore-glob"))
# The short options a lent run may carry, read the way pytest reads a bundle
# such as ``-xvs``: a flag takes nothing, a valued option takes the rest of
# its token or else the next one. Any other letter -- ``-p``, ``-c`` and
# ``-o`` among them -- is refused rather than guessed at.
_SHORT_FLAGS = frozenset("xqvsl")
_SHORT_VALUED = frozenset("kmrn")
_SHORT_SCOPE = frozenset("pco")


def _escapes(path: str, base: str = "") -> bool:
    """``path`` is absolute (on either OS) or leaves the checkout when read
    from ``base``, both relative to the checkout's top."""
    path = path.replace("\\", "/")
    if PurePosixPath(path).is_absolute() or PureWindowsPath(path).drive:
        return True
    joined = posixpath.normpath(posixpath.join(base, path)) if path else base
    return joined == ".." or joined.startswith("../")


def _short_bundle(raw: str) -> "tuple[Optional[str], bool]":
    """The letter of ``raw`` (``-xvs``) a borrow refuses, or None, and
    whether the bundle's last option takes the next token as its value."""
    for i, letter in enumerate(raw[1:], 1):
        if letter in _SHORT_VALUED:
            return None, i == len(raw) - 1
        if letter not in _SHORT_FLAGS:
            return letter, False
    return None, False


def vet_borrow(info: dict) -> Optional[str]:
    """Why the borrower must not run ``info``'s pytest, or None.

    ``rel_cwd`` must name a directory inside the checkout; every argument's
    path (a positional test id or an ``--opt=value`` value, before ``::``)
    must stay inside it from there; the options that move pytest's
    configuration or plugins (``-p``, ``-c``, ``-o``, ``--config-file``,
    ``--rootdir``, ``--confcutdir``, ``--override-ini``) are refused
    outright, and so is any short option outside ``_SHORT_FLAGS`` and
    ``_SHORT_VALUED``, bundled or not, and any long option outside
    ``_LONG_FLAGS``, ``_LONG_VALUED`` and ``_LONG_PATHS``. An ``@file``
    token is refused wherever it stands: pytest expands it into arguments
    this check never sees.
    """
    rel = str(info.get("rel_cwd") or "")
    if _escapes(rel):
        return f"rel_cwd {rel!r} is outside the checkout"
    base = posixpath.normpath(rel.replace("\\", "/")) if rel else ""
    base = "" if base == "." else base
    value_next = False
    path_next = False
    for raw in [str(a) for a in info.get("pytest_args") or []]:
        if raw.startswith("@"):
            return f"pytest argument {raw!r} reads its arguments from a file"
        if value_next:
            value_next = False
            if path_next and _escapes(raw.split("::", 1)[0], base):
                return f"pytest argument {raw!r} names a path outside the checkout"
            path_next = False
            continue
        if len(raw) > 1 and raw.startswith("-") and not raw.startswith("--"):
            letter, value_next = _short_bundle(raw)
            if letter in _SHORT_SCOPE:
                return f"pytest option {raw!r} changes the run's configuration or plugins"
            if letter is not None:
                return f"pytest option {raw!r} is not one a borrowed run may carry"
            continue
        name, eq, value = raw.partition("=")
        if name in _SCOPE_OPTIONS:
            return f"pytest option {raw!r} changes the run's configuration or plugins"
        if raw.startswith("--"):
            if name in _LONG_FLAGS and not eq:
                continue
            if name in _LONG_VALUED or name in _LONG_PATHS:
                if not eq:
                    value_next, path_next = True, name in _LONG_PATHS
                    continue
                if name in _LONG_VALUED:
                    continue
            else:
                return f"pytest option {raw!r} is not one a borrowed run may carry"
        target = value if (eq and raw.startswith("-")) else ("" if raw.startswith("-") else raw)
        if _escapes(target.split("::", 1)[0], base):
            return f"pytest argument {raw!r} names a path outside the checkout"
    return None



def _python(checkout: Path) -> Path:
    return checkout / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def setup_command(checkout: Path) -> Optional[List[str]]:
    """``uv sync`` for the checkout, with the ``test`` extra when it has one;
    None when the checkout is not a uv project."""
    if not (checkout / "uv.lock").exists() or not (checkout / "pyproject.toml").exists():
        return None
    try:
        import tomllib
    except ImportError:  # Python < 3.11
        tomllib = None
    extras = {}
    if tomllib is not None:
        with contextlib.suppress(OSError, ValueError):
            doc = tomllib.loads((checkout / "pyproject.toml").read_text(encoding="utf-8"))
            extras = (doc.get("project") or {}).get("optional-dependencies") or {}
    return ["uv", "sync", "--extra", "test"] if "test" in extras else ["uv", "sync"]


#: Launcher variables the borrowed suite does not inherit (tools/sweep.py's
#: ``_SUITE_DROPPED_VARS`` plus the session's): it runs in a throwaway
#: launcher home and reaches no daemon.
SUITE_DROPPED_VARS = (
    "CLAUNCH_SESSION", "CLAUNCH_INSTANCE", "CLAUNCH_DAEMON", "CLAUNCH_INSTANCE_APPLIED",
    "CLAUNCH_INSTANCE_PREV", "CLAUNCH_DAEMON_PORT", "VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT",
    "PYTEST_ADDOPTS",
)


def suite_env(home: Path, *, grant_id: str, cls: str, width: int, result_file: Path) -> dict:
    env = dict(os.environ)
    for name in SUITE_DROPPED_VARS:
        env.pop(name, None)
    env["CLAUDE_LAUNCHER_HOME"] = str(home)
    env["CLAUNCH_INSTANCE_BASE"] = str(home)
    env["CLAUDE_LAUNCHER_SYNC_FILE"] = str(home / ".claunch.yaml")
    # The grant B's window gave this run: the suite's conftest treats it as
    # inherited, clamps -n to its width and writes its result to the file.
    env[test_window.WINDOW_GRANT_ENV] = grant_id
    env[test_window.WINDOW_CLASS_ENV] = cls
    env[test_window.WINDOW_WORKERS_ENV] = str(width)
    env[test_window.WINDOW_REPORT_ENV] = "1"
    env[test_window.WINDOW_RESULT_FILE_ENV] = str(result_file)
    return env




# --------------------------------------------------------------------------- #
# the checkout
# --------------------------------------------------------------------------- #
def has_commit(repo: str, sha: str) -> bool:
    return reposync._ok(repo, "cat-file", "-e", f"{sha}^{{commit}}")


def fetch_commit(repo: str, remote: str, sha: str, branch: Optional[str],
                 say: Optional[Callable[[str], None]] = None) -> None:
    """Make ``sha`` present in ``repo``: already there, or fetched with
    ``branch`` from ``remote``, or (the branch moved on and dropped it) by
    id from a remote that serves reachable commits so. RuntimeError when
    none of that brings it. ``say`` is given a line per step: the command
    and, when git refused, its last line of error."""
    say = say or (lambda _line: None)
    if has_commit(repo, sha):
        say(f"{sha[:12]} is already in {repo}")
        return
    if branch:
        _fetch(repo, ("fetch", "--no-tags", remote, branch), say)
        if has_commit(repo, sha):
            return
    _fetch(repo, ("fetch", "--no-tags", remote, sha), say)
    if not has_commit(repo, sha):
        where = f"{remote} {branch}" if branch else remote
        raise RuntimeError(f"{sha[:12]} could not be fetched from {where}")


def _fetch(repo: str, args: tuple, say: Callable[[str], None]) -> None:
    """One ``git fetch``; a refusal is said and passed over (the caller
    checks for the commit), a timeout or a git that cannot run raises."""
    say(f"$ git -C {repo} {' '.join(args)}")
    started = time.monotonic()
    try:
        reposync.git(repo, *args, timeout=GIT_TIMEOUT)
    except reposync.SyncError as exc:
        if not str(exc).startswith(f"git {' '.join(args)}: "):
            raise
        say(f"[{exc} after {time.monotonic() - started:.1f}s]")
        return
    say(f"[exit 0 after {time.monotonic() - started:.1f}s]")


def add_detached(repo: str, checkout: Path, sha: str) -> None:
    """A detached checkout of ``sha`` at ``checkout``, through
    :func:`worktree.create` (claunch-t9ska.3) with ``git worktree add`` only
    (``plain``: a test run here never had the create hook's files). Its
    purpose is ``session``, not ``temp``: the run that uses it may outlive
    the process that made it (a daemon restart), so the temp reaper must not
    take it; :func:`remove_checkout` and the slot code remove it."""
    from . import worktree as worktree_mod

    root = worktree_mod.repo_root(repo) or Path(repo)
    try:
        # No creation record (claunch-t9ska.12): outside the worktrees root
        # its removal is judged by its git registration alone until it moves
        # (claunch-t9ska.15).
        worktree_mod.create(Path(root), checkout.name, path=checkout, start=sha, detach=True,
                            plain=True, owner="", record=False)
    except worktree_mod.WorktreeError as exc:
        raise reposync.SyncError(str(exc)) from None


def tree_of(checkout: Path) -> str:
    return reposync.git(str(checkout), "rev-parse", "HEAD^{tree}")


def _git_cleanup(argv: list) -> bool:
    """One ``git worktree`` command of the cleanup, ended after
    :data:`GIT_TIMEOUT`. Whoever waits for the cleanup is the lease's
    ``finally``, which gives the worker's budget back only after it
    (claunch-i5bqz.48); a git that never ends would keep the budget for
    good. Returns False when it ran out of time: the checkout is then in an
    unknown state and the caller marks its slot dirty."""
    try:
        subprocess.run(argv, capture_output=True, timeout=GIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        log.warning("%s did not end in %.0fs", " ".join(argv[3:5]), GIT_TIMEOUT)
        return False
    return True


def remove_checkout(repo: Optional[str], workdir: Path, checkout: Path) -> bool:
    """Remove the worktree ``checkout`` from ``repo`` and the whole
    ``workdir`` around it. False when a git command of the cleanup ran out
    of time (:func:`_git_cleanup`)."""
    from . import worktree_remove

    ended = True
    if repo and os.path.lexists(checkout):
        # The one removal (claunch-t9ska.4): a link inside goes as itself,
        # never followed; a held file is retried once.
        try:
            worktree_remove.remove(repo, checkout, explicit=True, force=True)
        except Exception as exc:  # noqa: BLE001 -- the directory pass below still runs
            log.warning("removing %s: %s", checkout, exc)
    # A process killed a moment ago still holds its working directory on
    # Windows, so the first removal can fail silently; retry briefly.
    for attempt in range(25 if os.name == "nt" else 1):
        worktree_remove.delete_directory(workdir)
        if not os.path.lexists(workdir):
            break
        time.sleep(0.2)
    if repo:
        ended = _git_cleanup(["git", "-C", repo, "worktree", "prune"]) and ended
    return ended


#: ``signal.SIGKILL``; Windows' ``signal`` has no such name, and the POSIX
#: branch of :func:`kill_tree` is exercised there with an injected ``killpg``
#: (claunch-jtiaw.1.1.4). 9 is SIGKILL on every POSIX system.
SIGKILL = getattr(signal, "SIGKILL", 9)


def _kill(proc) -> None:
    with contextlib.suppress(ProcessLookupError, OSError):
        if os.name != "nt":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()


def kill_tree(proc, *, os_name: Optional[str] = None, run=subprocess.run,
              killpg=None) -> None:
    """Kill ``proc`` and every process under it.

    POSIX: the process was started in its own session, so its group holds
    the xdist workers too. Windows has no group kill: ``proc.kill()`` ends
    pytest alone and leaves its xdist workers running, so ``taskkill /T /F``
    ends the whole tree, and ``proc.kill()`` follows in case taskkill could
    not run. ``run`` and ``killpg`` are injectable so both branches are
    testable on any host. The borrower keeps :func:`_kill` (claunch-i5bqz.2:
    its behaviour does not change)."""
    with contextlib.suppress(ProcessLookupError, OSError):
        if (os_name or os.name) != "nt":
            (killpg or os.killpg)(proc.pid, SIGKILL)
            return
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True, timeout=30, check=False)
        proc.kill()


class RunTimeout(RuntimeError):
    """A command run by :func:`_run_proc` did not finish in its timeout."""


async def _uncancelled(awaitable):
    """Await ``awaitable`` to its end even if the caller is cancelled
    meanwhile, then pass the cancel on. The cleanup thread cannot be stopped
    anyway; returning early would let the run's terminal status be written
    while its checkout is still being removed (claunch-whm4e.1.1.1.1).

    Once a cancel has arrived the await ends in CancelledError whatever the
    awaitable ended with: an error it raised is logged and kept as the
    cancel's ``__context__``, and does not replace the cancel
    (claunch-whm4e.1.1.1.1.1). ``asyncio.wait`` leaves ``inner`` running
    when the waiter is cancelled, as ``shield`` did, without leaving a
    cancelled shield whose late error asyncio reports as never retrieved."""
    inner = asyncio.ensure_future(awaitable)
    cancelled = False
    while not inner.done():
        try:
            await asyncio.wait({inner})
        except asyncio.CancelledError:
            cancelled = True
    if not cancelled:
        return inner.result()
    try:
        inner.result()
    except Exception as exc:  # noqa: BLE001 — the cancel wins; keep the error
        log.warning("cleanup failed after a cancel: %s", exc)
        raise asyncio.CancelledError
    raise asyncio.CancelledError


def _arg_paths(args: list) -> "list[tuple[str, str]]":
    """Each path argument of an already vetted ``args`` as ``(raw, path)``:
    a positional test id or a ``_LONG_PATHS`` value (``--opt=v`` or the
    next token), cut before ``::``."""
    found = []
    value_next = path_next = False
    for raw in [str(a) for a in args]:
        if value_next:
            if path_next:
                found.append((raw, raw.split("::", 1)[0]))
            value_next = path_next = False
            continue
        if len(raw) > 1 and raw.startswith("-") and not raw.startswith("--"):
            value_next = _short_bundle(raw)[1]
            continue
        name, eq, value = raw.partition("=")
        if raw.startswith("--"):
            if name in _LONG_PATHS and eq:
                found.append((raw, value.split("::", 1)[0]))
            elif (name in _LONG_VALUED or name in _LONG_PATHS) and not eq:
                value_next, path_next = True, name in _LONG_PATHS
            continue
        if raw and raw != "-":
            found.append((raw, raw.split("::", 1)[0]))
    return found


def _lent_cwd(checkout: Path, info: dict) -> Path:
    """The lent ``rel_cwd`` under ``checkout``, refused if it or one of the
    pytest path arguments read from it resolves outside the checkout
    (through a symlink in the checkout) or into a virtualenv the link scan
    skipped, or if any symlink in the checkout leads outside it."""
    top = checkout.resolve()
    cwd = checkout / (info.get("rel_cwd") or "")
    try:
        cwd.resolve().relative_to(top)
    except ValueError:
        raise RuntimeError(f"rel_cwd {info.get('rel_cwd')!r} resolves outside the checkout")
    paths = []
    for raw, path in _arg_paths(info.get("pytest_args") or []):
        try:
            (cwd / path).resolve().relative_to(top)
        except ValueError:
            raise RuntimeError(f"pytest argument {raw!r} resolves outside the checkout")
        paths.append((raw, (cwd / path).resolve()))
    # A directory argument, or none, is walked by pytest, and pytest follows
    # a symlinked directory it meets on the way (claunch-vur61.1).
    link, venvs = _link_scan(top)
    if link is not None:
        raise RuntimeError(f"symlink {link!r} in the checkout resolves outside it")
    # pytest skips a virtualenv it meets on the way but collects one it is
    # pointed at, so the scan's skip holds only for a walk from above it.
    for venv in venvs:
        rel = venv.relative_to(top).as_posix()
        if cwd.resolve().is_relative_to(venv):
            raise RuntimeError(f"rel_cwd {info.get('rel_cwd')!r} is inside the virtualenv {rel!r}")
        for raw, path in paths:
            if path.is_relative_to(venv):
                raise RuntimeError(f"pytest argument {raw!r} is inside the virtualenv {rel!r}")
    return cwd


def _link_scan(top: Path) -> "tuple[Optional[str], list[Path]]":
    """The first symlink under ``top`` (relative, posix) whose target is
    outside ``top`` (or None), and the virtualenvs the scan skipped. Skips
    ``.git`` and virtualenvs (a directory holding ``pyvenv.cfg``, as
    ``uv sync`` makes): pytest does not collect in a virtualenv it walks
    into without ``--collect-in-virtualenv``, and its ``python`` links to
    an interpreter outside the checkout."""
    venvs = []
    for root, dirs, files in os.walk(top, followlinks=False):
        here = Path(root)
        kept = []
        for d in dirs:
            if d == ".git":
                continue
            if not (here / d).is_symlink() and (here / d / "pyvenv.cfg").exists():
                venvs.append(here / d)
                continue
            kept.append(d)
        dirs[:] = kept
        for name in [*dirs, *files]:
            path = here / name
            if not path.is_symlink():
                continue
            try:
                path.resolve().relative_to(top)
            except ValueError:
                return path.relative_to(top).as_posix(), venvs
    return None, venvs


def _proc_group_kwargs(os_name: Optional[str] = None) -> dict:
    """``Popen`` arguments that put the child in a process group of its own.

    POSIX: its own session, so :func:`_kill` can end the group. Windows: its
    own process group and own console (``CREATE_NO_WINDOW |
    CREATE_NEW_PROCESS_GROUP``, the flags routing.py and beads_service.py
    use). A process group alone keeps the worker's console, and a console
    control event the suite raises (``os.kill(pid, 0)`` is ``CTRL_C_EVENT`` on
    Windows, not limited to a group) reaches every process on that console,
    the worker included ("the worker is stopping", claunch-ud8ih). Output is
    piped, so a windowless console changes nothing for collection. The group
    is ended by :func:`kill_tree` (``taskkill /T``), not by Ctrl-C."""
    if (os_name or os.name) != "nt":
        return {"start_new_session": True}
    return {"creationflags": 0x08000000 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)}


async def _run_proc(argv, *, cwd, env, state: dict, timeout: Optional[float] = None,
                    kill=None, on_output: Optional[Callable[[str], None]] = None):
    """Run ``argv`` with stdout and stderr together; the process is kept in
    ``state`` so a stop kills it (with its xdist workers, as a group).
    ``kill`` ends it on a timeout or a cancel (default :func:`_kill`).
    ``on_output`` is given the output as it comes, decoded (a test worker's
    live log, claunch-i5bqz.26); the whole output is returned either way."""
    kill = kill or _kill
    kwargs = _proc_group_kwargs()
    proc = await asyncio.create_subprocess_exec(
        *[str(a) for a in argv], cwd=str(cwd), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, **kwargs)
    state["proc"] = proc
    state["last_output"] = time.monotonic()
    chunks: list = []
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    async def drain() -> None:
        # Reading in pieces (not communicate()) stamps the time of the last
        # output, which the worker reports so the daemon can tell a run that
        # still prints from one that only keeps beating.
        while True:
            piece = await proc.stdout.read(65536)
            if not piece:
                break
            chunks.append(piece)
            state["last_output"] = time.monotonic()
            if on_output is not None:
                text = decoder.decode(piece)
                if text:
                    on_output(text)
        if on_output is not None:
            rest = decoder.decode(b"", final=True)
            if rest:
                on_output(rest)
        await proc.wait()

    try:
        await asyncio.wait_for(drain(), timeout)
    except asyncio.TimeoutError:
        kill(proc)
        raise RunTimeout(f"{argv[0]} did not finish in {timeout:.0f}s") from None
    except asyncio.CancelledError:
        kill(proc)
        raise
    finally:
        if state.get("proc") is proc and proc.returncode is not None:
            state.pop("proc", None)
    return proc.returncode, b"".join(chunks).decode("utf-8", errors="replace")
