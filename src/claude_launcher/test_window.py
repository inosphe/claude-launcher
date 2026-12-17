"""Client-side acquisition for the machine test window.

The daemon arbitrates all guarded runs. When it is unavailable, acquisition
fails: independent file locks cannot account for existing daemon grants.

``CLAUNCH_WINDOW=off`` disables the guard only in an operator shell. Inside a
managed session (``$CLAUNCH_SESSION`` set) it is ignored with a warning: the
window exists because sessions cannot see each other's load, and a session
switching it off for itself is the case the window was built against.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Iterator, List, Mapping, Optional, Sequence, Tuple

from . import daemon_client, pool_ref, window_enforce
from .daemon import paths

SWEEP = "sweep"
TARGETED = "targeted"
#: A heavy non-pytest run (UBT, gen_dts, PIE, GTest): its own lane of
#: ``window_heavy_cap`` (default 1) beside the pytest classes (claunch-hco3e).
HEAVY = "heavy"
CLASSES = (SWEEP, TARGETED, HEAVY)

WINDOW_MODE_ENV = "CLAUNCH_WINDOW"
WINDOW_GRANT_ENV = "CLAUNCH_WINDOW_GRANT_ID"
WINDOW_CLASS_ENV = "CLAUNCH_WINDOW_CLASS"
WINDOW_WORKERS_ENV = "CLAUNCH_WINDOW_ADVISORY_N"
#: Set only in the environment a grant owner hands its *direct* child pytest
#: (``child_env``): that pytest reports its result into the grant, and pops
#: the variable so a pytest a test spawns does not overwrite it.
WINDOW_REPORT_ENV = "CLAUNCH_WINDOW_REPORT"
#: Beside ``WINDOW_REPORT_ENV``: a file the reporting pytest writes its
#: :func:`pytest_result` to instead of posting it, for an owner that runs the
#: suite where the daemon is out of reach (tools/sweep.py hands the suite a
#: throwaway launcher home, claunch-gziru) and posts the result itself.
WINDOW_RESULT_FILE_ENV = "CLAUNCH_WINDOW_RESULT_FILE"
#: The session a sessionless run works for (a delayed sweep runs without
#: ``CLAUNCH_SESSION`` so it outlives its leader). Shown on the Window page and
#: in the run history; the daemon never treats it as the grant's owner.
WINDOW_REQUESTED_BY_ENV = "CLAUNCH_WINDOW_REQUESTED_BY"
#: ``0`` keeps a run from being offered to other machines (claunch-ohsyx).
WINDOW_BORROW_ENV = "CLAUNCH_WINDOW_BORROW"
#: ``0`` keeps a run from the daemon's test worker pool (claunch-i5bqz.4)
#: while still letting another machine's operator borrow it. The pool takes
#: a run through the same borrow path, so ``CLAUNCH_WINDOW_BORROW=0`` keeps
#: it from the pool too.
WINDOW_POOL_ENV = "CLAUNCH_WINDOW_POOL"
#: ``CLAUNCH_WINDOW_REF=0`` reports no measuring ref (claunch-i5bqz.19): the
#: request is then run here only. ``CLAUNCH_WINDOW_SNAPSHOT_UNTRACKED=0`` leaves
#: the untracked files out of a snapshot.
WINDOW_REF_ENV = "CLAUNCH_WINDOW_REF"
WINDOW_SNAPSHOT_UNTRACKED_ENV = "CLAUNCH_WINDOW_SNAPSHOT_UNTRACKED"
#: What a caller that cannot pass keywords asks the window for (claunch-i5bqz.19.1):
#: the merge train's runner sets them for ``tools/preview_land.py --train``, whose
#: ``changed_tests.py`` then queues one request per prefix. ``acquire`` reads them
#: as defaults only: a caller's own ``priority``, ``wait`` (anything but the
#: default) and ``workers`` win, and ``workers`` is capped, not raised. They stop
#: at the request: ``WindowGrant.child_env`` removes them from the environment of
#: the pytest it covers, so a test that calls ``acquire`` keeps its own defaults.
WINDOW_PRIORITY_ENV = "CLAUNCH_WINDOW_PRIORITY"
WINDOW_WAIT_ENV = "CLAUNCH_WINDOW_WAIT"
WINDOW_MAX_WORKERS_ENV = "CLAUNCH_WINDOW_MAX_WORKERS"
REQUEST_DEFAULT_ENVS = (WINDOW_PRIORITY_ENV, WINDOW_WAIT_ENV, WINDOW_MAX_WORKERS_ENV)
#: Set by a deferrable root on the runner it starts (claunch-az237.8.1):
#: JSON naming the grant the runner takes instead of acquiring one, and the
#: done/pid files it writes. Read once and removed from the environment, so
#: nothing below the runner (pytest) sees it.
WINDOW_DEFER_RUNNER_ENV = "CLAUNCH_WINDOW_DEFER_RUNNER"
#: The exit of a root whose run a person deferred.
DEFER_EXIT = 75
#: Seconds between a deferrable root's looks at its verdict.
DEFER_POLL = 2.0

#: The client's default wait: the daemon's default ceiling
#: (``daemon/window.py`` ``MAX_WAIT``, config ``window_max_wait``), which cuts
#: a longer one. 1800 until claunch-wz0zd.
DEFAULT_WAIT = 5400.0
DEFAULT_SWEEP_WORKERS = 8
DEFAULT_TARGETED_WORKERS = 4

#: The fallback's targeted capacity (the daemon itself has no targeted cap
#: since claunch-xavjh.5; this bounds only the OS-lock fallback).
FALLBACK_TARGETED_SLOTS = 3

#: How long a queued request keeps trying to reach the daemon after its
#: long-poll broke (a daemon restart), and how often. The daemon keeps the
#: place of a waiter that sent a ``request_id`` for ``REATTACH_GRACE``
#: (300s, ``daemon/window.py``); this stays inside it.
REJOIN_GRACE = 240.0
REJOIN_POLL = 3.0


class WindowUnavailable(RuntimeError):
    """The arbiter answered but did not grant the requested window."""


class RemoteResult(Exception):
    """Another machine ran this request and sent its result (claunch-ohsyx).

    Raised by :func:`acquire` instead of returning a grant: there is nothing
    left to run here. ``remote`` carries ``exit_code``, the output's tail,
    the junit report and the window result; :func:`replay_remote` turns it
    into this pytest's own ending.
    """

    def __init__(self, remote: dict):
        self.remote = remote
        try:
            self.exit_code = int(remote.get("exit_code"))
        except (TypeError, ValueError):
            self.exit_code = 3
        super().__init__(
            f"this run was borrowed by {remote.get('machine') or 'another machine'} "
            f"and finished there with exit {self.exit_code}"
        )


#: The exit a person's verdict turns into (daemon/window.py VERDICT_EXIT).
VERDICT_EXIT = {"skip": 0, "reject": 1, "defer": 75}
#: The verdicts that replace the run's own exit (``defer`` keeps it: the
#: runner finishes the tests and its receipt carries their real result).
ENDING_VERDICTS = ("skip", "reject")


class ReattachAmbiguous(WindowUnavailable):
    """Two or more waiting requests of this session run this command in this
    cwd (claunch-yoqw5): none was taken and nothing was queued. ``candidates``
    are their records; ``claunch window wait <id>`` takes one."""

    def __init__(self, message: str, candidates: Sequence[Mapping]) -> None:
        super().__init__(message)
        self.candidates = [dict(c) for c in candidates or ()]


class WaitedRequestEnded(Exception):
    """``claunch window wait <id>`` named a request that already ended: its
    record, with the result, instead of a grant (claunch-yoqw5)."""

    def __init__(self, record: Mapping) -> None:
        super().__init__(f"request {record.get('request_id')} already ended")
        self.record = dict(record)


class HumanVerdict(WindowUnavailable):
    """A person judged this run before it started (claunch-az237.8).

    Raised by :func:`acquire` instead of returning a grant: ``skip`` counts
    as passed (exit 0), ``reject`` as failed (exit 1). ``verdict`` is the
    daemon's record (verdict, by, at, reason). A subclass of
    :class:`WindowUnavailable`, so a caller that knows neither still stops
    without running the tests.
    """

    def __init__(self, verdict: dict):
        self.verdict = dict(verdict or {})
        self.exit_code = VERDICT_EXIT.get(self.verdict.get("verdict"), 1)
        super().__init__(verdict_line(self.verdict, ran=False))


class QueuedDefer(HumanVerdict):
    """A person deferred this run while it waited (claunch-az237.8.3).

    Raised by :func:`acquire` for a ``defer_aware`` request: the daemon kept
    the run's place in the queue and waits for the root to hand it to a
    runner (:func:`defer_waiting`). ``grant`` names that place; it holds
    nothing yet, so releasing it is a no-op. A caller that knows only
    :class:`HumanVerdict` exits 75 without a runner, and the place lapses
    after the daemon's reattach grace.
    """

    def __init__(self, verdict: dict, grant: "WindowGrant", *, wait: float,
                 workers: int, label: str):
        super().__init__(verdict)
        self.grant = grant
        self.wait = float(wait)
        self.workers = int(workers or 0)
        self.label = label


def verdict_line(verdict: Optional[Mapping], *, ran: bool = True) -> str:
    """One line for a run a person judged, as callers print it."""
    verdict = verdict or {}
    what = verdict.get("verdict") or "?"
    counted = {"skip": "passed", "defer": "deferred"}.get(what, "failed")
    text = (f"HUMAN VERDICT: {what} by {verdict.get('by') or 'a person'} — "
            f"counted as {counted}")
    if not ran:
        text += " (the tests did not run)"
    if verdict.get("reason"):
        text += f": {verdict['reason']}"
    return text


@dataclass
class WindowGrant:
    cls: str
    grant_id: str
    advisory_n: int
    source: str
    wait_seconds: float
    session: Optional[str]
    _client: Optional[daemon_client.DaemonClient] = field(default=None, repr=False)
    _locks: list = field(default_factory=list, repr=False)
    _owns: bool = field(default=True, repr=False)
    _released: bool = field(default=False, repr=False)
    _verdict: Optional[dict] = field(default=None, repr=False)
    #: (checkout, local measuring ref) of this request; deleted when the
    #: request is over (release, handoff), claunch-i5bqz.19
    _ref: Optional[tuple] = field(default=None, repr=False)
    #: claunch-yoqw5: this grant took a waiting place kept for its session
    #: (``adopted``), the commit that place was asked at, and -- for
    #: ``claunch window wait`` -- the place's cwd and command.
    adopted: bool = False
    asked_commit: Optional[str] = None
    track: Optional[dict] = None

    def drop_ref(self) -> None:
        """Delete this request's local measuring ref (best effort, once)."""
        ref, self._ref = self._ref, None
        if ref:
            _drop_ref(ref)

    def child_env(self, base: Optional[Mapping[str, str]] = None) -> dict[str, str]:
        """Environment that tells a nested pytest process this grant covers it.

        The runner guard is applied again here (``window_enforce.apply``): the
        session's environment carries it, but a caller that replaces
        ``PYTHONPATH`` -- ``PYTHONPATH=<worktree>/src`` to test a worktree's
        code is the usual one -- drops the directory holding
        ``claunch_window_guard`` while ``PYTEST_PLUGINS`` still names it, and
        the child pytest then ends at plugin import (exit 4) before it
        collects anything (s7458-d, 2026-11-27). ``apply`` keeps the caller's
        paths where they are and only adds the guard directory after them.
        """
        env = dict(os.environ if base is None else base)
        env[WINDOW_GRANT_ENV] = self.grant_id
        env[WINDOW_CLASS_ENV] = self.cls
        env[WINDOW_WORKERS_ENV] = str(self.advisory_n)
        env[WINDOW_REPORT_ENV] = "1"
        for name in REQUEST_DEFAULT_ENVS:
            env.pop(name, None)  # the request's defaults end at the request
        window_enforce.apply(env)
        return env

    def install_environment(self) -> None:
        """Publish the grant to xdist workers spawned by this pytest process."""
        os.environ[WINDOW_GRANT_ENV] = self.grant_id
        os.environ[WINDOW_CLASS_ENV] = self.cls
        os.environ[WINDOW_WORKERS_ENV] = str(self.advisory_n)

    def receipt(self) -> dict:
        return {
            "class": self.cls,
            "holder": self.session or f"pid {os.getpid()}",
            "source": self.source,
            "wait_seconds": self.wait_seconds,
            "advisory_n": self.advisory_n,
        }

    def verdict(self) -> Optional[dict]:
        """A person's verdict on this run (claunch-az237.8), or None.

        The root asks after its child ended: a verdict means the daemon ended
        that child, and the run counts as passed (``skip``) or failed
        (``reject``) instead of as the child's exit.
        """
        if self._verdict is not None:
            return self._verdict
        if self._client is None or not self.grant_id or self.source != "daemon":
            return None
        try:
            answer = self._client.get(
                "/api/window/verdict?grant_id=" + urllib.parse.quote(self.grant_id),
                timeout=5.0)
        except (daemon_client.DaemonClientError, OSError):
            return None
        verdict = (answer or {}).get("verdict") if isinstance(answer, dict) else None
        if isinstance(verdict, dict) and verdict.get("verdict") in VERDICT_EXIT:
            self._verdict = verdict
            return verdict
        return None

    def handoff(self, pid: int) -> Optional[str]:
        """Move this deferred grant to ``pid``, a runner this process started
        (claunch-az237.8.1). None = moved; otherwise why not. The caller
        exits 75 only on None: a grant that still names it is reaped with it.
        Once moved, this process no longer releases the grant."""
        if self._client is None or not self.grant_id or self.source != "daemon":
            return "this grant is not the daemon's"
        try:
            answer = self._client.post(
                "/api/window/handoff", {"grant_id": self.grant_id, "pid": int(pid)},
                timeout=10.0)
        except (daemon_client.DaemonClientError, OSError) as exc:
            return str(exc)
        if not isinstance(answer, dict) or int(answer.get("pid") or 0) != int(pid):
            return f"unexpected answer: {answer!r}"
        self._owns = False
        self.drop_ref()
        return None

    def _post_release(self) -> None:
        """POST the release; a detached run (claunch-0wuyj) asks again of a
        daemon that came back, whose port and token may be new."""
        body = {"grant_id": self.grant_id, "owner_pid": os.getpid()}
        budget = _daemon_retry()
        deadline = time.monotonic() + budget
        client = self._client
        while True:
            try:
                client.post("/api/window/release", body, timeout=5.0)
                return
            except (daemon_client.DaemonClientError, OSError):
                if time.monotonic() >= deadline:
                    raise
            fresh = _await_daemon(max(0.0, deadline - time.monotonic()),
                                  "release the test window")
            if fresh is None:
                raise daemon_client.DaemonClientError("no daemon answered the release")
            client = self._client = fresh

    def release(self) -> None:
        self.drop_ref()
        if self._released or not self._owns:
            return
        self._released = True
        try:
            if self._client is not None and self.grant_id:
                self._post_release()
        except (daemon_client.DaemonClientError, OSError) as exc:
            print(f"WARNING: test window release failed: {exc}", file=sys.stderr)
        finally:
            _release_locks(self._locks)
            self._locks = []


def install_verdict_handler(grant: WindowGrant) -> bool:
    """For a pytest that holds its own grant: end on a person's verdict.

    The daemon sends ``SIGUSR1`` to a root that asked for it
    (``verdict_signal``) when the run is judged; the handler reads the
    verdict and ends pytest with its exit (``pytest.exit`` is re-raised
    through a running test, not reported as its failure). False = not
    installed (no such signal here, or not the main thread).
    """
    sig = getattr(__import__("signal"), "SIGUSR1", None)
    if sig is None:
        return False
    import signal as _signal
    import threading

    if threading.current_thread() is not threading.main_thread():
        return False

    def handler(signum, frame):  # noqa: ARG001 - the signal API
        verdict = grant.verdict()
        if verdict is None:
            return
        import pytest

        pytest.exit(verdict_line(verdict), returncode=VERDICT_EXIT[verdict["verdict"]])

    _signal.signal(sig, handler)
    return True


def apply_verdict(session, grant: Optional[WindowGrant]) -> Optional[dict]:
    """At pytest's end: a judged run ends with the verdict's exit.

    Sets ``session.exitstatus`` (pytest returns it after sessionfinish) and
    prints the verdict line. None = no verdict, nothing changed.
    """
    if grant is None:
        return None
    verdict = grant.verdict()
    if verdict is None:
        return None
    session.exitstatus = VERDICT_EXIT[verdict["verdict"]]
    print("\n" + verdict_line(verdict), file=sys.stderr, flush=True)
    return verdict


# ---- deferrable runs (claunch-az237.8.1) ------------------------------------ #
#
# A run that says ``defer_aware`` does not run its tests in the process that
# acquired the grant (the root, which its caller waits on). The root starts
# the same command again as a runner, in a new session, and waits on it:
#
#   root  -- acquire(defer_aware) -- run_deferrable --+-- waits, polls verdict
#                                                      |
#   runner (same argv; acquire() hands it the grant) --+-- runs the tests,
#                                                          writes the receipt
#                                                          and the done file
#
# On ``defer`` the root moves the grant to the runner (WindowGrant.handoff)
# and exits 75 only once the daemon answered; the runner goes on to the end.
# On ``skip``/``reject`` the daemon ends the runner's children (the tests) and
# spares the runner (window_verdict.end_descendants), which writes the
# verdict as before. The runner is the pytest's parent, so the exit code it
# records is the measured one; it re-derives everything else (selection,
# tree, the pytest environment) from the same argv and environment.

_runner_state: dict = {}


def defer_state_dir() -> Path:
    """Where a deferred run's done and pid files go: the session's scratch
    directory when there is one, else a fresh private temp directory (a
    person's shell has no ``CLAUNCH_SCRATCH``; never a fixed ``/tmp`` name)."""
    scratch = os.environ.get("CLAUNCH_SCRATCH", "").strip()
    if scratch:
        out = Path(scratch) / "window-defer"
        out.mkdir(parents=True, exist_ok=True)
        return out
    import tempfile

    return Path(tempfile.mkdtemp(prefix="claunch-defer-"))


def _runner_grant():
    """The grant a deferrable root handed this runner, or None.

    A run deferred while it waited was handed a place in the queue, not a
    grant (claunch-az237.8.3): the answer is then the spec ``acquire`` asks
    again with -- the request id, the pid the place names, the wait left.
    """
    raw = os.environ.pop(WINDOW_DEFER_RUNNER_ENV, "")
    if not raw:
        return None
    import json

    try:
        spec = json.loads(raw)
        grant_id = str(spec["grant_id"])
        cls = str(spec.get("cls") or TARGETED)
        workers = max(1, int(spec.get("advisory_n") or 1))
    except (ValueError, KeyError, TypeError):
        print(f"WARNING: ignoring a malformed {WINDOW_DEFER_RUNNER_ENV}", file=sys.stderr)
        return None
    _runner_state.clear()
    _runner_state.update({"done": spec.get("done") or "", "grant_id": grant_id})
    if spec.get("watch") == "stdin":
        _watch_root(sys.stdin.fileno())
    if isinstance(spec.get("rejoin"), dict):
        rejoin = dict(spec["rejoin"])
        rejoin.update({"grant_id": grant_id, "cls": cls, "advisory_n": workers})
        return rejoin
    return WindowGrant(
        cls=cls,
        grant_id=grant_id,
        advisory_n=workers,
        source="daemon",
        wait_seconds=float(spec.get("wait_seconds") or 0.0),
        session=os.environ.get("CLAUNCH_SESSION"),
        _client=daemon_client.connect(),
    )


HANDOFF_BYTE = b"h"


def _end_own_tree(code: int = 143) -> None:
    """End this runner and everything it started (its pytest, xdist workers).

    The runner leads its own session (POSIX), so its process group is that
    tree. On Windows there is no group signal for it; its descendants are
    found by ``psutil`` when it is there."""
    if os.name == "nt":
        # Descendants by Toolhelp32 (claunch-iw67w): psutil is not in the
        # daemon's tool environment, so this used to end nothing on Windows.
        with contextlib.suppress(Exception):
            from .daemon import memory_guard

            memory_guard.end_tree(os.getpid(), grace=0)
        os._exit(code)
    import signal

    with contextlib.suppress(OSError):
        os.killpg(os.getpgrp(), signal.SIGTERM)
    os._exit(code)


def _private_watch_fd(fd: int) -> int:
    """Move the root's pipe off ``fd`` for the watch; ``fd`` reads devnull.

    The watch blocks in a read of that pipe for the runner's whole life. On
    Windows a pipe handle is synchronous: while that read is pending, a call
    on the same file object from another process -- every child that
    inherited it as stdin (``git add -A`` in ``tree_hash``, ``git diff``, a
    test's own subprocess) -- waits behind it, at no CPU, until the root
    writes. Each targeted run under the window stopped at its first git call
    (claunch-tbsay.1.1.2). ``os.dup`` gives the watch a non-inheritable copy;
    ``fd`` (the runner's stdin, which children inherit) then reads devnull.
    The root's write end is untouched, so the handoff byte and the EOF still
    reach the watch. Returns ``fd`` when the move fails: the watch matters
    more than its children's stdin."""
    try:
        watch_fd = os.dup(fd)
    except OSError:
        return fd
    try:
        null = os.open(os.devnull, os.O_RDONLY)
        try:
            os.dup2(null, fd)
        finally:
            os.close(null)
    except OSError:
        pass
    return watch_fd


def _watch_root(fd: int) -> None:
    """Tie this runner's life to its root until the handoff.

    The root holds the only write end of the runner's stdin. When the root
    hands the grant over it writes :data:`HANDOFF_BYTE` and the watch stops;
    the runner then outlives the root. If the pipe reaches EOF first, the
    root is gone for any reason (SIGTERM, a shell ``timeout``, a group kill)
    while it still held the grant: the daemon takes that grant back, so the
    tests would run outside the window. The runner ends its tree instead.
    The kernel closes the pipe when the root dies, so this needs no pid
    polling (no pid reuse, no poll delay)."""
    import threading

    handed = threading.Event()
    _runner_state["handed_event"] = handed
    watch_fd = _private_watch_fd(fd)

    def watch() -> None:
        # os.read on the raw fd: a thread blocked in the buffered
        # sys.stdin.read holds its lock, and the interpreter aborts on it at
        # exit (SIGABRT) when the runner ends normally.
        try:
            got = os.read(watch_fd, 1)
        except Exception:
            got = b""
        if got == HANDOFF_BYTE:
            _runner_state["handed"] = True
            handed.set()
            return
        print("the deferrable root ended before a handoff; ending its runner "
              "and its tests (they would run outside the window)",
              file=sys.stderr, flush=True)
        _end_own_tree()

    threading.Thread(target=watch, name="defer-root-watch", daemon=True).start()


#: The exit ``run_command_report`` answers when the command exited cleanly
#: but processes it started were still alive after its job was closed
#: (claunch-brdp5). A command that leaves processes behind but whose job
#: ends them keeps its own exit code: resident build helpers (MSBuild node
#: reuse, mspdbsrv, VBCSCompiler) are normal and must not fail a build.
LEFTOVER_EXIT = 86


def run_command(argv: Sequence[str], env: Optional[Mapping[str, str]] = None) -> int:
    """Run ``argv`` to its end for ``window run`` and answer its exit code."""
    return run_command_report(argv, env=env)[0]


def _detached_creationflags() -> int:
    """Windows: ``CREATE_NO_WINDOW`` under a detached window task.

    A window run started by ``window_task`` (``CLAUNCH_WINDOW_TASK`` in its
    environment) has no console: the task process runs ``DETACHED_PROCESS``.
    Starting a console program from it without ``CREATE_NO_WINDOW`` gives the
    child a new console; with Windows Terminal as the default terminal that
    opens a window which fails with ``ERROR_NO_DATA`` (0x800700e8). A run in
    a session keeps its inherited console and passes no flag."""
    if os.name != "nt":
        return 0
    from . import window_task

    if not os.environ.get(window_task.TASK_ENV):
        return 0
    return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def _inherited_std_streams(flags: int) -> dict:
    """The stream kwargs that name the parent's standard handles explicitly.

    ``CREATE_NO_WINDOW`` gives a console child no standard handles unless
    STARTUPINFO names them, and ``subprocess`` only fills STARTUPINFO when a
    stream is passed. Passing fds 1 and 2 keeps the inherited stdout and stderr
    (the detached run's output pipe) on the child; stdin ``None`` makes
    ``subprocess`` read the parent's ``STD_INPUT_HANDLE`` itself."""
    if not flags:
        return {}
    return {"stdout": 1, "stderr": 2}


def run_command_report(
    argv: Sequence[str], env: Optional[Mapping[str, str]] = None
) -> Tuple[int, dict]:
    """Run ``argv`` to its end for ``window run`` and answer ``(code, info)``.

    On Windows the command is put in a kill-on-close Job Object (claunch-iw67w).
    The daemon ends a run at memory pressure by ending the wrapper process;
    as that process dies the kernel closes the job handle and ends every
    member -- the command, its children and grandchildren, including those
    whose parent had already exited and so are not on a ppid chain. Putting
    the command in the job is best effort: when the OS refuses (an ancestor's
    job forbids it), the command runs as before and the daemon's tree walk
    (``memory_guard.end_tree``, Toolhelp32) ends its descendants. When the
    command exits, the job is closed too, so nothing it started outlives it.
    On POSIX ``subprocess.run`` as before (the wrapper's own process group
    is what the daemon ends).

    ``info`` is empty unless the command exited leaving processes in its
    job (claunch-brdp5): then ``left_by_command`` is their pids and
    ``ended_by_job`` says whether closing the job ended them. A process
    still alive after the close is ``still_alive`` and, when the command's
    own code was 0, turns the code into :data:`LEFTOVER_EXIT`. What the job
    ended is a warning on stderr only; the command's code is kept."""
    env = dict(os.environ) if env is None else env
    if os.name != "nt":
        return subprocess.run(list(argv), env=env).returncode, {}
    from .daemon import win_job

    job = win_job.ProcessJob.create()
    flags = _detached_creationflags()
    kw: dict = {"creationflags": flags, **_inherited_std_streams(flags)} if flags else {}
    try:
        proc = subprocess.Popen(list(argv), env=env, **kw)
    except BaseException:
        # The command did not start (FileNotFoundError, PermissionError,
        # ...): nothing was put in the job, so closing it ends nothing.
        if job is not None:
            job.close()
        raise
    if job is not None and not job.assign(proc.pid):
        job.close()      # the OS refused: the tree walk ends it instead
        job = None
    info: dict = {}
    try:
        code = proc.wait()
        if job is not None:
            left = job.running_members()
            if left:
                info = {"left_by_command": left}
    finally:
        if job is not None:
            job.close()
    if info:
        left = info["left_by_command"]
        still = [p for p in left if win_job.pid_running(p)]
        deadline = time.monotonic() + 2.0
        while still and time.monotonic() < deadline:
            time.sleep(0.05)
            still = [p for p in left if win_job.pid_running(p)]
        pids = ", ".join(str(p) for p in (still or left))
        if still:
            info["ended_by_job"] = False
            info["still_alive"] = still
            print(f"window run: the command exited (code {code}) and {len(still)} "
                  f"process(es) are STILL ALIVE after its job was closed: pid {pids}",
                  file=sys.stderr)
            if code == 0:
                code = LEFTOVER_EXIT
        else:
            info["ended_by_job"] = True
            print(f"window run: the command exited (code {code}) leaving {len(left)} "
                  f"process(es) running: pid {pids}; the job ended them",
                  file=sys.stderr)
    return code, info


def is_runner() -> bool:
    """Is this process a deferrable root's runner (it took a handed grant)?"""
    return bool(_runner_state)


def runner_exit(code: int) -> int:
    """At a runner's end: write its exit into the done file (whole, by
    rename, as ``gates/targeted_done`` reads it). Returns ``code``. A no-op
    in any process that is not a runner."""
    done = _runner_state.get("done") if _runner_state else ""
    if done:
        tmp = Path(done + ".tmp")
        with contextlib.suppress(OSError):
            tmp.write_text(f"{int(code)}\n", encoding="ascii")
            os.replace(tmp, done)
    return code


def run_deferrable(grant: WindowGrant, argv: Sequence[str], *,
                   poll: float = DEFER_POLL,
                   state_dir: Optional[Path] = None) -> int:
    """The root's side: start ``argv`` as the runner and wait on it.

    Returns the runner's exit, or :data:`DEFER_EXIT` once a person deferred
    the run and the daemon moved the grant to the runner. A handoff the
    daemon refused is said, and the root then waits for the runner as if no
    verdict had come. The caller still releases ``grant`` afterwards (a
    no-op once it was handed off).
    """
    proc, done, pid_file = _start_runner(grant, argv, state_dir)
    tried = False
    try:
        while True:
            try:
                return proc.wait(timeout=poll)
            except subprocess.TimeoutExpired:
                pass
            if tried:
                continue
            verdict = grant.verdict()
            if not verdict:
                continue
            tried = True
            if verdict.get("verdict") != "defer":
                # skip/reject: the daemon ends the tests and spares the
                # runner, which writes the verdict; wait for it.
                continue
            why = grant.handoff(proc.pid)
            if why is not None:
                print(f"WARNING: the deferred run could not be handed to its "
                      f"runner ({why}); waiting for the tests instead",
                      file=sys.stderr, flush=True)
                continue
            # The grant is the runner's now: release its watch before this
            # root exits, so the root's exit no longer ends the tests.
            # If the root dies between the handoff reply and this write, the
            # runner sees EOF and ends its tree although it holds the grant:
            # the grant is released with it (no window leak) and no done file
            # is written, so the deferred run reads as lost. That is intended.
            _release_runner(proc)
            print(verdict_line(verdict), flush=True)
            print(f"the tests go on in pid {proc.pid}; its exit will be "
                  f"written to {done} (pid file {pid_file}), and its receipt "
                  f"carries the result with this verdict", flush=True)
            return DEFER_EXIT
    except KeyboardInterrupt:
        _stop_runner(proc)
        raise


def defer_waiting(exc: QueuedDefer, argv: Sequence[str], *,
                  state_dir: Optional[Path] = None) -> int:
    """The root's side of a defer that came while the run waited
    (claunch-az237.8.3): start ``argv`` as the runner, hand it the run's
    place in the queue, and return :data:`DEFER_EXIT`.

    The runner asks again with the place's request id (``acquire``), waits
    in that place, runs the tests and writes its exit -- a timeout or a
    cancel in the queue included -- to the done file. A handoff the daemon
    refuses ends the runner before it asked, and is raised as
    :class:`WindowUnavailable`: nobody would wait in the place.
    """
    grant = exc.grant
    rejoin = {"wait": max(1.0, exc.wait), "workers": exc.workers, "label": exc.label}
    proc, done, pid_file = _start_runner(grant, argv, state_dir, rejoin=rejoin)
    why = grant.handoff(proc.pid)
    if why is not None:
        _stop_runner(proc)
        raise WindowUnavailable(
            f"the deferred run could not hand its place in the queue to its "
            f"runner ({why})")
    _release_runner(proc)
    print(verdict_line(exc.verdict, ran=False).replace(
        " (the tests did not run)", " (while it waited)"), flush=True)
    print(f"the run waits on in its place as pid {proc.pid}; its exit will be "
          f"written to {done} (pid file {pid_file}), and its receipt carries "
          f"the result with this verdict", flush=True)
    return DEFER_EXIT


def _release_runner(proc) -> None:
    """Tell the runner the handoff is done (its root may now exit)."""
    with contextlib.suppress(OSError, ValueError):
        proc.stdin.write(HANDOFF_BYTE)
        proc.stdin.flush()


def _stop_runner(proc) -> None:
    # The runner is in its own session and got no SIGINT: end it with us.
    with contextlib.suppress(OSError):
        proc.terminate()
    with contextlib.suppress(Exception):
        proc.wait(timeout=10)


def _start_runner(grant: WindowGrant, argv: Sequence[str],
                  state_dir: Optional[Path], *, rejoin: Optional[dict] = None):
    """Start ``argv`` as ``grant``'s runner; ``(proc, done, pid_file)``."""
    import json

    state = state_dir or defer_state_dir()
    done = state / f"{grant.grant_id}.done"
    pid_file = state / f"{grant.grant_id}.pid"
    env = dict(os.environ)
    # Same repair as ``child_env``: the runner runs the caller's command, so a
    # ``PYTHONPATH`` the caller replaced would cost its pytest the guard too.
    window_enforce.apply(env)
    spec = {
        "grant_id": grant.grant_id, "cls": grant.cls, "advisory_n": grant.advisory_n,
        "wait_seconds": grant.wait_seconds, "done": str(done),
        "watch": "stdin",
    }
    if rejoin is not None:
        spec["rejoin"] = dict(rejoin, pid_file=str(pid_file))
    env[WINDOW_DEFER_RUNNER_ENV] = json.dumps(spec)
    kw: dict = {}
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | _detached_creationflags()
        kw["creationflags"] = flags
        kw.update(_inherited_std_streams(_detached_creationflags()))
    else:
        # Its own session: the root's caller (a shell, a ``timeout``) may end
        # the root's process group once the root exits 75.
        kw["start_new_session"] = True
    # The runner's stdin is a pipe only this root writes: its EOF tells the
    # runner the root died before a handoff (see ``_watch_root``).
    proc = subprocess.Popen(list(argv), env=env, stdin=subprocess.PIPE, **kw)
    # The pid file names the pid the grant is handed to (proc.pid), written
    # here before the poll loop, so before any exit 75. The runner does not
    # write it: on Windows a venv's python.exe is a launcher that starts the
    # interpreter as its child, so the runner's os.getpid() is not proc.pid
    # (claunch-5xqhd.3.4). On POSIX Popen execs argv in the forked child, so
    # proc.pid is the runner's own pid and the file's content is unchanged.
    with contextlib.suppress(OSError):
        tmp = Path(str(pid_file) + ".tmp")
        tmp.write_text(f"{proc.pid}\n", encoding="ascii")
        os.replace(tmp, pid_file)
    return proc, done, pid_file


def inherited_grant() -> Optional[WindowGrant]:
    grant_id = os.environ.get(WINDOW_GRANT_ENV)
    if not grant_id:
        return None
    cls = os.environ.get(WINDOW_CLASS_ENV, TARGETED)
    fallback = DEFAULT_SWEEP_WORKERS if cls == SWEEP else DEFAULT_TARGETED_WORKERS
    try:
        workers = max(1, int(os.environ.get(WINDOW_WORKERS_ENV, fallback)))
    except ValueError:
        workers = fallback
    return WindowGrant(
        cls=cls,
        grant_id=grant_id,
        advisory_n=workers,
        source="inherited",
        wait_seconds=0.0,
        session=os.environ.get("CLAUNCH_SESSION"),
        _owns=False,
    )


def _env_number(name: str, cast):
    """``name`` from the environment as ``cast``-ed, or None when unset or not a number."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = cast(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if value == value and value not in (float("inf"), float("-inf")) else None


def _with_request_defaults(priority: int, wait: float, workers: int, min_workers: int):
    """``acquire``'s arguments with the request defaults of the environment
    (:data:`WINDOW_PRIORITY_ENV` and the others) filled in where the caller said
    nothing: priority 0, the default wait, a width that is not narrower than the
    cap. Returns ``(priority, wait, workers, min_workers)``."""
    if priority == 0:
        env_priority = _env_number(WINDOW_PRIORITY_ENV, int)
        if env_priority is not None:
            priority = env_priority
    if wait == DEFAULT_WAIT:
        env_wait = _env_number(WINDOW_WAIT_ENV, float)
        if env_wait is not None and env_wait > 0:
            wait = env_wait
    cap = _env_number(WINDOW_MAX_WORKERS_ENV, int)
    if cap is not None and cap >= 1:
        workers = cap if not workers else min(workers, cap)
        if min_workers:
            min_workers = min(min_workers, workers)
    return priority, wait, workers, min_workers


#: the local measuring ref the running acquire made, for its wrapper
_made = threading.local()


def _drop_ref(ref: tuple) -> None:
    with contextlib.suppress(Exception):
        pool_ref.delete_local(ref[0], ref[1])


def acquire(*args, **kwargs) -> "WindowGrant":
    """:func:`_acquire`, and the request's local measuring ref deleted as soon
    as the request is over (claunch-i5bqz.19): at the grant's release, at the
    handoff, or here when no grant is returned (a remote result, a refusal,
    an error). A deferred request keeps it: its place in the queue stays."""
    _made.ref = None
    try:
        grant = _acquire(*args, **kwargs)
    except QueuedDefer:
        raise
    except BaseException:
        ref, _made.ref = _made.ref, None
        if ref:
            _drop_ref(ref)
        raise
    ref, _made.ref = _made.ref, None
    if ref:
        if isinstance(grant, WindowGrant) and grant.source != "disabled":
            grant._ref = ref
        else:
            _drop_ref(ref)
    return grant


def _acquire(
    cls: str,
    *,
    label: str = "",
    wait: float = DEFAULT_WAIT,
    session: Optional[str] = None,
    workers: int = 0,
    min_workers: int = 0,
    min_wait: float = 0.0,
    priority: int = 0,
    borrow_args: Optional[Sequence[str]] = None,
    borrow_cwd: Optional[str] = None,
    borrow_files: Optional[Sequence[str]] = None,
    borrow_shard: Optional[Mapping] = None,
    borrow_judge: bool = False,
    borrow_tree: Optional[str] = None,
    borrow_command: Optional[Sequence[str]] = None,
    verdict_signal: bool = False,
    verdict_aware: bool = False,
    defer_aware: bool = False,
    track: Optional[Mapping] = None,
    no_lend: bool = False,
    adopt: Optional[str] = None,
) -> WindowGrant:
    """Acquire a daemon grant or fail if the daemon is unavailable.

    ``track`` (claunch-yoqw5) is a ``claunch window run``'s cwd, command
    fingerprint, command and commit (:func:`run_track`): in a session the
    request is kept in the session's open windows, and a request that
    matches one of them whose client is gone takes its place back.
    ``no_lend`` keeps the request off the worker pool and peers (no borrow
    info is sent). ``adopt`` takes the named waiting request's place.

    ``workers`` is the xdist width the run wants (0 = the class ceiling); a
    run that will not use xdist should say 1, so the machine's worker budget
    is charged what the run actually spends. ``min_workers`` is the
    narrowest width the run accepts to start now (0 = the daemon's default:
    ``sweep_min_width`` for a sweep, 1 for a targeted run); under worker
    lanes the grant may be anywhere between the two (claunch-xavjh).
    ``min_wait`` bounds how long that floor holds: after so many seconds in
    the queue the daemon grants what is free instead (claunch-xavjh.9).

    ``borrow_args`` are the run's pytest arguments. With them a queued
    request may be borrowed by another machine (claunch-ohsyx): the answer
    is then that machine's result, raised as :class:`RemoteResult`.
    ``borrow_cwd`` is where the run runs (default: this process's cwd).
    ``borrow_files`` and ``borrow_shard`` describe a sweep shard to the
    daemon's test worker pool (claunch-i5bqz.4): the test files it runs and
    ``{index, total}``. ``CLAUNCH_WINDOW_POOL=0`` keeps the run from the pool.
    ``borrow_judge`` (claunch-i5bqz.9) marks a targeted request whose caller
    files its own receipt (``tools/changed_tests.py``): the pool takes the
    worker platform's known failures out of that run's verdict, which it does
    not for a hand-run pytest that has no receipt to name them in.

    ``borrow_command`` (claunch-i5bqz.32) is the command of ``claunch window
    run``. When it runs pytest (:func:`pytest_command`) the request is a
    pytest request, as if ``borrow_args`` were given (claunch-i5bqz.38); a
    pytest under an environment-changing ``uv run`` option stays on this
    machine. Any other command is carried, made portable by
    :func:`portable_command`, under ``command`` instead of ``pytest_args``,
    and a pool worker whose operator allowed such commands runs it as it
    is. A peer borrow never takes a command (``window_borrow.recipe``).

    ``borrow_tree`` (claunch-i5bqz.19) is the tree the caller measured: a
    request with changes is reported to the pool as a snapshot commit of the
    working directory, and when that snapshot's tree is not ``borrow_tree``
    (the files moved since the caller looked) no ref is reported and no pool
    worker runs it.

    A person may judge the run while it waits: the answer is then
    :class:`HumanVerdict` and the tests are not run. ``verdict_signal``
    asks the daemon for ``SIGUSR1`` when the run is judged while held --
    for a root that is pytest itself, which may have no child to end.
    ``verdict_aware`` tells the daemon this caller reads a verdict
    (:meth:`WindowGrant.verdict`) and turns it into its exit and receipt;
    without it (or ``verdict_signal``) the daemon refuses to judge the run.
    ``defer_aware`` (claunch-az237.8.1) also lets a person defer the held
    run: the caller must run its tests in a runner it can hand the grant to
    (:meth:`WindowGrant.handoff`; see :func:`run_deferrable`).
    """
    if cls not in CLASSES:
        raise ValueError(f"unknown test window class {cls!r}")
    if isinstance(priority, bool) or not isinstance(priority, int):
        raise ValueError("priority must be an integer")
    runner = _runner_grant()
    if isinstance(runner, WindowGrant):
        # A deferrable root acquired this run's grant and started us to run
        # its tests (run_deferrable): take that grant, queue for nothing.
        return runner
    rejoin = runner  # a place in the queue handed to us (defer_waiting), or None
    inherited = inherited_grant()
    if inherited is not None and inherited.cls == HEAVY and cls != HEAVY:
        # A heavy grant spends no pytest worker budget, so a pytest started
        # under it asks for its own grant instead of riding on it.
        inherited = None
    if inherited is not None:
        if priority < 0:
            raise WindowUnavailable("background tests must request their own priority grant")
        if cls == SWEEP and inherited.cls != SWEEP:
            raise WindowUnavailable(
                "a targeted parent grant cannot cover an exclusive sweep"
            )
        return inherited

    priority, wait, workers, min_workers = _with_request_defaults(
        priority, wait, workers, min_workers)
    owner = session or os.environ.get("CLAUNCH_SESSION")
    if os.environ.get(WINDOW_MODE_ENV, "").strip().lower() == "off":
        if priority < 0:
            raise WindowUnavailable("background tests require an enabled daemon priority queue")
        managed = os.environ.get("CLAUNCH_SESSION")
        if managed:
            print(
                f"WARNING: CLAUNCH_WINDOW=off is ignored inside managed session "
                f"{managed!r}; only the operator's shell may run tests unguarded",
                file=sys.stderr,
            )
        else:
            width = DEFAULT_SWEEP_WORKERS if cls == SWEEP else DEFAULT_TARGETED_WORKERS
            print(
                "WARNING: CLAUNCH_WINDOW=off; this test run has no concurrency guard",
                file=sys.stderr,
            )
            return WindowGrant(cls, "disabled", width, "disabled", 0.0, owner)

    if rejoin is not None:
        cls = str(rejoin.get("cls") or cls)
        wait = float(rejoin.get("wait") or wait)
        workers = int(rejoin.get("workers") or workers)
        label = str(rejoin.get("label") or label)
    started = time.monotonic()
    client = daemon_client.connect()
    if client is None and _daemon_retry() > 0:
        # A detached run (claunch-0wuyj) outlives a daemon restart: no daemon
        # answering is a gap to wait out, not a refusal.
        client = _await_daemon(_daemon_retry(), "ask for the test window")
    if client is not None:
        body = {
            "class": cls,
            "session": owner,
            "pid": os.getpid(),
            "label": label,
            "wait": max(0.0, wait),
            # This process holds the grant for its lifetime and releases it on
            # exit; a grant left by a run that was killed is reaped by its pid
            # (claunch-zawnr).
            "bound": True,
            # Sent again if the long-poll breaks, so a daemon restart costs the
            # run its connection and not its place in the queue.
            "request_id": secrets.token_hex(6),
        }
        if verdict_signal:
            body["verdict_signal"] = True
        if verdict_aware or verdict_signal or defer_aware:
            body["verdict_aware"] = True
        if defer_aware:
            body["defer_aware"] = True
            # ... while it waits too: this client hands its place in the
            # queue to a runner (defer_waiting; claunch-az237.8.3).
            body["defer_queued"] = True
        if track and owner:
            body["track"] = dict(track)
        if no_lend:
            body["no_lend"] = True
        if adopt:
            body["adopt"] = str(adopt)
        if rejoin is not None:
            # The place the root handed us: its request id, and the pid it
            # now names (the root's proc.pid -- on Windows a venv launcher
            # is not os.getpid()).
            body["request_id"] = str(rejoin["grant_id"])
            body["pid"] = _handed_pid(rejoin)
        if workers:
            body["workers"] = max(1, int(workers))
        if min_workers:
            body["min_workers"] = max(1, int(min_workers))
            if min_wait and min_wait > 0:
                body["min_wait"] = float(min_wait)
        if priority:
            body["priority"] = priority
        requested_by = os.environ.get(WINDOW_REQUESTED_BY_ENV, "").strip()
        if requested_by and not owner:
            body["requested_by"] = requested_by
        if (borrow_args is not None or borrow_command is not None) \
                and wait > 0 and _borrow_on() and not no_lend and not adopt:
            if borrow_args is not None:
                info = borrow_info(borrow_args, cwd=borrow_cwd)
            else:
                info = command_borrow_info(borrow_command, cwd=borrow_cwd)
            if info is not None:
                if borrow_files is not None:
                    # A sweep shard (claunch-i5bqz.4): the files a pool
                    # worker runs, beside arguments a peer borrow refuses.
                    info["files"] = [str(f) for f in borrow_files]
                if borrow_shard:
                    info["shard"] = dict(borrow_shard)
                if borrow_judge:
                    info["judge"] = True
                if not _pool_on():
                    info["pool"] = False
                elif _ref_on() and info.get("toplevel") and not info.get("command_why"):
                    # The commit a pool worker runs (claunch-i5bqz.19): HEAD
                    # of a clean tree, else a snapshot. Without it the
                    # request runs here.
                    made = pool_ref.make(info["toplevel"], pool_ref.new_token(),
                                         untracked=_snapshot_untracked())
                    if made is not None and borrow_tree and made["tree"] != borrow_tree:
                        pool_ref.delete_local(info["toplevel"], made["name"])
                        made = None
                    if made is not None:
                        info["ref"] = made
                        _made.ref = (info["toplevel"], made["name"])
                body["borrow"] = info
        # Said before the POST, which blocks until the grant or the budget runs
        # out. Without it a run that queues on the machine's window and is then
        # killed by its own shell `timeout` leaves no output at all, and
        # "waiting for the window" is indistinguishable from "hung" — measured
        # 2026-10-06: a six-module run waited 1187s for its grant under an 800s
        # timeout, and the session that ran it diagnosed a stalled checkout and
        # wrote that into a round report. Flushed, so the line survives the
        # kill. The wait itself is untouched here: the caps, the queue order
        # and the budget are the daemon's.
        if wait > 0:
            print(
                f"waiting for the {cls} test window (up to {wait:.0f}s)…",
                file=sys.stderr,
                flush=True,
            )
        try:
            result, client = _post_acquire(client, body, wait, started)
        except daemon_client.DaemonClientError as exc:
            if priority < 0:
                raise WindowUnavailable("background tests require the daemon priority queue") from exc
            raise WindowUnavailable(f"daemon test window unavailable: {exc}") from exc
        if isinstance(result.get("verdict"), dict):
            if result.get("deferred") and result.get("grant_id"):
                raise QueuedDefer(
                    result["verdict"],
                    WindowGrant(cls=cls, grant_id=str(result["grant_id"]), advisory_n=1,
                                source="daemon", wait_seconds=0.0, session=owner,
                                _client=client, _owns=False),
                    wait=wait - (time.monotonic() - started), workers=workers,
                    label=label,
                )
            raise HumanVerdict(result["verdict"])
        if result.get("ambiguous"):
            raise ReattachAmbiguous(str(result.get("reason") or "ambiguous"),
                                    result.get("candidates") or [])
        if isinstance(result.get("done"), dict):
            raise WaitedRequestEnded(result["done"])
        if result.get("refused"):
            raise WindowUnavailable(str(result.get("reason") or "refused"))
        if result.get("borrowed"):
            result = _await_borrowed(client, result, cls, owner, started, wait, priority)
            if isinstance(result, WindowGrant):
                return result
        if result.get("granted"):
            fallback = (
                DEFAULT_SWEEP_WORKERS if cls == SWEEP else DEFAULT_TARGETED_WORKERS
            )
            try:
                workers = max(1, int(result.get("advisory_n") or fallback))
            except (TypeError, ValueError):
                workers = fallback
            return WindowGrant(
                cls=str(result.get("cls") or cls) if adopt else cls,
                grant_id=str(result["grant_id"]),
                advisory_n=workers,
                source="daemon",
                wait_seconds=round(time.monotonic() - started, 3),
                session=owner,
                _client=client,
                adopted=bool(result.get("adopted")),
                asked_commit=result.get("asked_commit") or None,
                track=result.get("track") if isinstance(result.get("track"), dict) else None,
            )
        detail = result.get("error") or (
            "timed out" if result.get("timeout") else "not granted"
        )
        if result.get("reason"):
            detail += f" ({result['reason']})"
        # The elapsed half is what turns "not granted" into a measurement: a
        # refusal that came back at once and one that spent the whole budget
        # queued read the same without it.
        raise WindowUnavailable(
            f"test window {cls} {detail} after {time.monotonic() - started:.0f}s"
        )

    if priority < 0:
        raise WindowUnavailable("background tests require the daemon priority queue")
    raise WindowUnavailable("daemon test window unavailable")


# Callers read the keywords acquire takes (changed_tests looks up
# ``borrow_judge``, ``borrow_tree``): the wrapper shows _acquire's signature.
functools.update_wrapper(acquire, _acquire, assigned=("__module__",))


def command_fingerprint(argv: Sequence[str]) -> str:
    """The match key of a command (claunch-yoqw5): the same argv, the same
    fingerprint. The cwd is matched beside it, and the commit is not part."""
    import hashlib

    data = json.dumps([str(a) for a in argv], ensure_ascii=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()[:16]


def head_commit(cwd) -> Optional[str]:
    """HEAD of ``cwd``'s checkout, or None outside git."""
    return _git_out(Path(cwd), "rev-parse", "HEAD") or None


def run_track(argv: Sequence[str], cwd=None) -> dict:
    """What a ``claunch window run`` tells the daemon to keep in the
    session's open windows (claunch-yoqw5)."""
    import shlex

    where = str(Path(cwd or os.getcwd()).resolve())
    out = {
        "cwd": where,
        "fingerprint": command_fingerprint(argv),
        "summary": shlex.join([str(a) for a in argv])[:200],
        "argv": [str(a) for a in argv],
    }
    commit = head_commit(where)
    if commit:
        out["commit"] = commit
    task = os.environ.get("CLAUNCH_WINDOW_TASK", "").strip()
    if task:
        # Run for a detached run (claunch-0wuyj): the open window line names
        # the id ``window wait`` follows it by.
        out["task"] = task
    return out


def _handed_pid(rejoin: Mapping) -> int:
    """The pid a handed place names, once the root's handoff is done.

    The runner asks only after the root wrote :data:`HANDOFF_BYTE`: before
    it, the place still names the root and the daemon would take this
    request for a new one. The pid is the root's pid file (proc.pid)."""
    handed = _runner_state.get("handed_event")
    if handed is not None:
        handed.wait()
    pid_file = rejoin.get("pid_file") or ""
    with contextlib.suppress(OSError, ValueError):
        return int(Path(pid_file).read_text(encoding="ascii").strip())
    return os.getpid()


def _post_acquire(client, body: dict, wait: float, started: float):
    """POST the acquire; after a broken long-poll, ask again with the same id.

    Returns ``(answer, client)``: the client that answered, which may be a new
    one (a restarted daemon listens on a new port with a new token). A request
    that does not wait (``wait`` 0) is not repeated.
    """
    rejoin_until: Optional[float] = None
    grace = max(REJOIN_GRACE, _daemon_retry())
    while True:
        sent = time.monotonic()
        try:
            return client.post(
                "/api/window/acquire", body, timeout=max(5.0, body["wait"] + 5.0)
            ), client
        except daemon_client.DaemonClientError as exc:
            now = time.monotonic()
            left = wait - (now - started)
            if wait <= 0 or left <= 1.0:
                raise
            if rejoin_until is None or now - sent > 2 * REJOIN_POLL:
                # A first break, or one after a connection that held: a new
                # grace period.
                rejoin_until = now + grace
                print(
                    f"lost the daemon while waiting for the test window ({exc}); "
                    f"asking again with the same request for up to "
                    f"{min(grace, left):.0f}s",
                    file=sys.stderr,
                    flush=True,
                )
            if now >= rejoin_until:
                raise
            time.sleep(REJOIN_POLL)
            fresh = daemon_client.connect()
            if fresh is not None:
                client = fresh
            body["wait"] = max(1.0, wait - (time.monotonic() - started))


# ---- remote borrowing (claunch-ohsyx) --------------------------------------- #

#: How long one await step may keep the connection (daemon/window.py
#: ``AWAIT_STEP``), and how many failed steps in a row end the wait.
AWAIT_STEP = 60.0
AWAIT_RETRIES = 3

#: pytest options whose value is a path of this machine's run, not of the
#: test selection; another machine sets its own.
_MACHINE_OPTIONS = ("--basetemp", "--junit-xml", "--junitxml", "--result-log")


def _borrow_on() -> bool:
    return os.environ.get(WINDOW_BORROW_ENV, "").strip().lower() not in ("0", "off", "no", "false")


def _ref_on() -> bool:
    return os.environ.get(WINDOW_REF_ENV, "").strip().lower() not in ("0", "off", "no", "false")


def _snapshot_untracked() -> bool:
    return os.environ.get(WINDOW_SNAPSHOT_UNTRACKED_ENV, "").strip().lower() \
        not in ("0", "off", "no", "false")


def _pool_on() -> bool:
    return os.environ.get(WINDOW_POOL_ENV, "").strip().lower() not in ("0", "off", "no", "false")


def _git_out(cwd: Path, *args: str) -> Optional[str]:
    flags = _detached_creationflags()
    kw: dict = {"creationflags": flags} if flags else {}
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30, **kw,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def portable_args(args: Sequence[str], cwd: Path, top: Path, *,
                  pytest: bool = True) -> Optional[list]:
    """``args`` as another checkout of the repository can run them, or None.

    The machine's own outputs (basetemp, a junit path) are dropped; an
    absolute path inside the repository becomes relative to ``cwd``; one
    outside it cannot be reproduced elsewhere, so the run is not portable.
    """
    out: list = []
    skip = False
    for raw in [str(a) for a in args]:
        if skip:
            skip = False
            continue
        name, eq, value = raw.partition("=")
        if pytest and name in _MACHINE_OPTIONS:
            skip = not eq
            continue
        target = value if (eq and raw.startswith("-")) else raw
        path_part = target.split("::", 1)[0]
        if path_part and os.path.isabs(path_part):
            try:
                rel = Path(path_part).resolve().relative_to(top)
            except ValueError:
                return None
            fixed = os.path.relpath(top / rel, cwd).replace(os.sep, "/")
            target = fixed + target[len(path_part):]
            raw = f"{name}={target}" if (eq and raw.startswith("-")) else target
        out.append(raw)
    return out


def borrow_info(args: Sequence[str], cwd: Optional[str] = None) -> Optional[dict]:
    """What another machine needs to run this pytest in its own checkout.

    None outside a git repository. A dirty tree is still described, with
    ``dirty``: the lender's page then says why it cannot be borrowed.
    """
    here = Path(cwd or os.getcwd()).resolve()
    top_s = _git_out(here, "rev-parse", "--show-toplevel")
    if not top_s:
        return None
    top = Path(top_s).resolve()
    head = _git_out(top, "rev-parse", "HEAD")
    tree = _git_out(top, "rev-parse", "HEAD^{tree}")
    status = _git_out(top, "status", "--porcelain")
    if not head or not tree or status is None:
        return None
    # The branch the request was made on (claunch-i5bqz.10): the pool pushes
    # the head under this name, not under whatever the checkout holds by the
    # time the request is lent. None when HEAD is detached.
    branch = _git_out(top, "symbolic-ref", "-q", "--short", "HEAD") or None
    try:
        rel = here.relative_to(top).as_posix()
    except ValueError:
        return None
    return {
        "v": 1,
        "toplevel": str(top),
        "rel_cwd": "" if rel == "." else rel,
        "head": head,
        "tree": tree,
        "dirty": bool(status),
        "branch": branch,
        "pytest_args": portable_args(args, here, top),
    }


#: The word a command carries for the interpreter that runs it on a pool
#: worker (claunch-i5bqz.32): the workspace's python there, not this one.
PYTHON_TOKEN = "{python}"

_PYTHON_NAME = re.compile(r"^python(\d+(\.\d+)*)?(\.exe)?$", re.IGNORECASE)


def portable_command(command: Sequence[str], cwd: Path, top: Path) -> Tuple[Optional[list], str]:
    """``command`` as another checkout of the repository can run it:
    ``(words, "")``, or ``(None, why)`` when it cannot be reproduced elsewhere.

    A Python interpreter as the first word becomes :data:`PYTHON_TOKEN` (the
    worker runs the workspace's own python); an absolute path inside the
    repository becomes relative to ``cwd``; one outside it is this machine's
    and the command stays here. So does a command whose argument holds a
    path anywhere else in it (a shell string, ``KEY=/abs``) or refers to an
    environment variable: the worker would write its own file or expand its
    own value, and only stdout, stderr and the exit come back. Unlike
    :func:`portable_args` no option is dropped: a command's options are not
    pytest's.
    """
    words = [str(w) for w in command]
    if not words or not words[0]:
        return None, "the command has no program name"
    first = words[0]
    if _PYTHON_NAME.match(Path(first).name):
        words[0] = PYTHON_TOKEN
    elif os.path.isabs(first) and not _inside(first, top):
        return None, f"its program {first} is outside the repository"
    out = portable_args(words[1:], cwd, top, pytest=False)
    if out is None:
        return None, "its arguments name paths outside the repository"
    for word in out:
        why = _machine_bound(word)
        if why:
            return None, f"its argument {word!r} {why}"
    head = words[0]
    if head != PYTHON_TOKEN and os.path.isabs(head):
        head = os.path.relpath(Path(head).resolve(), cwd).replace(os.sep, "/")
    return [head, *out], ""


#: A path inside an argument rather than the whole of one: in a shell string
#: (``bash -c 'pytest > /home/x/o.txt'``), after ``KEY=`` (``make OUT=/x``) or a
#: redirection. Only a whole argument (or ``--opt=``'s value) is rewritten by
#: :func:`portable_args`; a path anywhere else names this machine's file, and
#: the worker would write or read its own (claunch-i5bqz.32 review).
_EMBEDDED_PATH = re.compile(r"""(?:^|[\s='"(;|&<>,])(/[^\s'"`;|&<>()]*|[A-Za-z]:[\\/][^\s'"`;|&<>()]*)""")
#: A variable the worker's shell or program would expand from ITS environment.
_ENV_REF = re.compile(r"\$\{?[A-Za-z_][A-Za-z0-9_]*|%[A-Za-z_][A-Za-z0-9_]*%")
#: Paths that name the same thing on every machine.
_DEVICE_PATHS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/stdin"})


def _machine_bound(word: str) -> str:
    """Why ``word`` (a command argument after :func:`portable_args`) means
    something only on this machine, or "": it holds an absolute path, or it
    refers to an environment variable."""
    for match in _EMBEDDED_PATH.finditer(word):
        if match.group(1) not in _DEVICE_PATHS:
            return f"holds the path {match.group(1)} of this machine"
    ref = _ENV_REF.search(word)
    if ref:
        return f"refers to the environment variable {ref.group(0)}, which the worker sets otherwise"
    return ""


def _inside(path: str, top: Path) -> bool:
    try:
        Path(path).resolve().relative_to(top)
    except ValueError:
        return False
    return True


#: ``uv run`` options that only change how the requester's machine syncs or
#: reports. A pool worker prepares its own environment (``uv sync --extra
#: test``, or the repository's ``.claunch/pool.yaml``) and runs pytest itself,
#: so these are dropped from a pytest ``window run`` (claunch-i5bqz.38). Any
#: other option before the program (``--extra``, ``--with``, ``--python``,
#: ``--group``, ``--env-file``, an option this list does not know) shapes the
#: environment pytest runs in, which the worker does not reproduce.
_UV_SYNC_OPTIONS = frozenset({
    "--no-sync", "--frozen", "--locked", "--offline", "--no-progress",
    "-q", "--quiet", "-v", "--verbose",
})
#: ``uv run`` options that take the next word as their value (``--extra
#: test``): that word is not the program.
_UV_VALUE_OPTIONS = frozenset({
    "--extra", "--with", "--with-requirements", "--with-editable", "--python",
    "-p", "--group", "--only-group", "--env-file", "--project", "--directory",
    "--package", "--index", "--index-url", "--refresh-package",
})
_PYTEST_PROGRAMS = frozenset({"pytest", "pytest.exe", "py.test"})


def _is_python(word: str) -> bool:
    return word == PYTHON_TOKEN or bool(_PYTHON_NAME.match(Path(word.strip('"')).name))


def pytest_command(command: Sequence[str]) -> Tuple[Optional[list], str]:
    """Whether ``command`` (the words after ``claunch window run --``) runs
    pytest: ``(pytest_args, "")`` when it does and a pool worker can run it
    as a pytest job; ``(None, why)`` when it is pytest but under a ``uv run``
    option that changes the environment, so it must stay on this machine;
    ``(None, "")`` for any other command (claunch-i5bqz.38).

    Recognised: ``pytest ...``, ``<python> -m pytest ...`` (an interpreter
    path or :data:`PYTHON_TOKEN`), and either of them after ``uv run`` with
    :data:`_UV_SYNC_OPTIONS` only. A shell string, a script, ``KEY=1 pytest``
    or ``python -u -m pytest`` is not recognised and stays a command.
    """
    words = [str(w) for w in command]
    if not words:
        return None, ""
    uv_options: List[str] = []
    if Path(words[0].strip('"')).name.lower() in ("uv", "uv.exe") \
            and len(words) > 1 and words[1] == "run":
        index = 2
        while index < len(words) and words[index].startswith("-"):
            if words[index] == "--":
                index += 1
                break
            uv_options.append(words[index])
            if words[index] in _UV_VALUE_OPTIONS and index + 1 < len(words):
                index += 1
            index += 1
        rest = words[index:]
    else:
        rest = words
    changing = [o for o in uv_options if o not in _UV_SYNC_OPTIONS]
    # The program is the first word after the options (a known option's value
    # is skipped above); a later word named pytest is an argument.
    if not rest:
        return None, ""
    word = rest[0]
    if Path(word.strip('"')).name.lower() in _PYTEST_PROGRAMS:
        args = rest[1:]
    elif _is_python(word) and rest[1:3] == ["-m", "pytest"]:
        args = rest[3:]
    else:
        return None, ""
    if changing:
        name = changing[0].split("=", 1)[0]
        return None, (f"pytest with uv option {name} changes the environment "
                      "a pool worker would not reproduce; runs locally")
    return list(args), ""


def command_borrow_info(command: Sequence[str], cwd: Optional[str] = None) -> Optional[dict]:
    """:func:`borrow_info` for ``claunch window run``'s command
    (claunch-i5bqz.32, .38).

    A pytest command (:func:`pytest_command`) is described as a pytest run:
    its arguments under ``pytest_args`` and no ``command``, so the pool
    treats it like the pytest the window guard sends (baseline ready, the
    pytest verdict rules). A pytest command under an environment-changing
    ``uv run`` option carries ``command`` None and a ``command_why``: it
    stays on this machine. Any other command is not pytest:
    ``pytest_args`` is None (a peer and a pytest recipe refuse it) and the
    portable command is under ``command``, or None with ``command_why``."""
    args, local_why = pytest_command(command)
    if args is not None:
        info = borrow_info(args, cwd=cwd)
        if info is not None:
            # The same check the worker applies (it refuses -p, --rootdir ...
            # with an error): a request it would refuse stays on this machine.
            from .test_exec import vet_borrow
            refused = (vet_borrow(info) if info.get("pytest_args") is not None
                       else "an argument is not portable to another checkout")
            if refused:
                info["pytest_args"] = None
                info["command"] = None
                info["command_why"] = f"pytest cannot run on a pool worker: {refused}"
        return info
    info = borrow_info([], cwd=cwd)
    if info is None:
        return None
    if local_why:
        info["pytest_args"] = None
        info["command"] = None
        info["command_why"] = local_why
        return info
    here = Path(cwd or os.getcwd()).resolve()
    words, why = portable_command(command, here, Path(info["toplevel"]))
    info["pytest_args"] = None
    info["command"] = words
    if words is None:
        info["command_why"] = why
    return info


def pytest_args_of(command: str) -> Optional[list]:
    """The pytest arguments of a shell command line that runs pytest
    (``uv run --no-sync pytest ...``, ``<python> -m pytest ...``); None for
    any other command."""
    import shlex

    try:
        words = shlex.split(command, posix=os.name != "nt")
    except ValueError:
        return None
    for index, word in enumerate(words):
        stem = Path(word.strip('"')).name.lower()
        if stem in ("pytest", "pytest.exe", "py.test"):
            return words[index + 1:]
        if word == "-m" and index + 1 < len(words) and words[index + 1] == "pytest":
            return words[index + 2:]
    return None


def requested_width_of(args: Sequence[str]) -> int:
    """The xdist width ``args`` ask for: 1 without ``-n``, 0 for ``auto``."""
    args = [str(a) for a in args]
    for index, arg in enumerate(args):
        value = None
        if arg in ("-n", "--numprocesses") and index + 1 < len(args):
            value = args[index + 1]
        elif arg.startswith("--numprocesses="):
            value = arg.split("=", 1)[1]
        elif arg.startswith("-n") and len(arg) > 2:
            value = arg[2:]
        if value is not None:
            return int(value) if value.isdigit() else 0
    return 1


def _await_borrowed(client, answer: dict, cls: str, owner: Optional[str],
                    started: float, wait: float, priority: int):
    """Wait for a borrowed request: its remote result, or a grant here once
    the borrow ends. Returns a grant or the final answer dict; raises
    :class:`RemoteResult` for a result."""
    grant_id = str(answer.get("grant_id") or "")
    seen = None
    failures = 0
    while True:
        borrowed = answer.get("borrowed")
        if borrowed:
            line = (borrowed.get("machine"), borrowed.get("phase"))
            if line != seen:
                seen = line
                print(f"test window: this run is borrowed by {line[0]} ({line[1]}); "
                      "waiting for its result…", file=sys.stderr, flush=True)
        elif seen is not None:
            seen = None
            print("test window: the borrow ended; waiting here again…",
                  file=sys.stderr, flush=True)
        try:
            answer = client.post("/api/window/await",
                                 {"grant_id": grant_id, "wait": AWAIT_STEP},
                                 timeout=AWAIT_STEP + 15.0)
            failures = 0
        except daemon_client.DaemonClientError as exc:
            failures += 1
            if failures < AWAIT_RETRIES:
                time.sleep(5.0)
                continue
            if priority < 0:
                raise WindowUnavailable("background tests require the daemon priority queue") from exc
            raise WindowUnavailable(f"daemon test window unavailable while waiting: {exc}") from exc
        if answer.get("remote"):
            raise RemoteResult(answer["remote"])
        if answer.get("pending"):
            continue
        return answer


def _stdout_writable(text: str) -> str:
    """Return *text* safe to write to ``sys.stdout`` without an encoding error."""
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    errors = getattr(sys.stdout, "errors", None) or "strict"
    try:
        text.encode(encoding, errors)
    except (LookupError, UnicodeEncodeError):
        try:
            return text.encode(encoding, "replace").decode(encoding, "replace")
        except LookupError:
            return text
    return text


def replay_remote(config, remote: dict, *, result_file: Optional[str] = None) -> None:
    """End this pytest as the borrowed run ended: its output, its junit
    report at this run's ``--junit-xml``, its window result in the result
    file, and its exit code. Does not return (``pytest.exit``)."""
    import json

    import pytest

    machine = remote.get("machine") or "another machine"
    header = (f"claunch window: this run was borrowed and ran on {machine} "
              f"({remote.get('platform') or '?'}, Python {remote.get('python') or '?'}, "
              f"{remote.get('recipe') or '?'} recipe, tree {str(remote.get('tree') or '')[:12]})")
    text = remote.get("output") or ""
    if remote.get("output_truncated"):
        text = "[… earlier output cut; the tail follows]\n" + text
    capman = config.pluginmanager.get_plugin("capturemanager")
    ctx = capman.global_and_fixture_disabled() if capman is not None else contextlib.nullcontext()
    with ctx:
        sys.stdout.write(_stdout_writable(header + "\n" + text + ("" if text.endswith("\n") else "\n")))
        sys.stdout.flush()
    xmlpath = getattr(config.option, "xmlpath", None)
    if xmlpath:
        try:
            from _pytest.junitxml import xml_key

            xml = config.stash.get(xml_key, None)
            if xml is not None:
                # Its sessionfinish would write an empty report over this one.
                config.pluginmanager.unregister(xml)
        except Exception:  # noqa: BLE001 — a pytest without that internal
            pass
        if remote.get("junit"):
            Path(xmlpath).parent.mkdir(parents=True, exist_ok=True)
            Path(xmlpath).write_text(remote["junit"], encoding="utf-8")
    if result_file and remote.get("window_result"):
        Path(result_file).write_text(json.dumps(remote["window_result"]), encoding="utf-8")
    code = RemoteResult(remote).exit_code
    pytest.exit(f"borrowed run on {machine} finished with exit {code}", returncode=code)


def _fallback(
    cls: str,
    owner: Optional[str],
    started: float,
    wait: float,
    *,
    reason: str,
) -> WindowGrant:
    """The deployment fallback: OS file locks for both classes."""
    deadline = time.monotonic() + max(0.0, wait)
    if cls == TARGETED:
        locks = [_take_any_slot(deadline, wait)]
        print(
            "WARNING: daemon test window unavailable; targeted run holds fallback "
            f"slot lock {locks[0].name} ({reason})",
            file=sys.stderr,
        )
        workers = DEFAULT_TARGETED_WORKERS
        grant_id = "targeted-fallback"
    else:
        locks = [_take_lock(_lock_path("test-window-fallback.lock"), deadline, wait)]
        try:
            for slot in range(FALLBACK_TARGETED_SLOTS):
                locks.append(_take_lock(_slot_path(slot), deadline, wait))
        except WindowUnavailable:
            _release_locks(locks)
            raise
        print(
            "WARNING: daemon test window unavailable; sweep holds the OS sweep "
            f"lock and every targeted slot lock ({reason})",
            file=sys.stderr,
        )
        workers = DEFAULT_SWEEP_WORKERS
        grant_id = "sweep-fallback"
    return WindowGrant(
        cls=cls,
        grant_id=grant_id,
        advisory_n=workers,
        source="fallback",
        wait_seconds=round(time.monotonic() - started, 3),
        session=owner,
        _locks=locks,
    )


def _lock_path(name: str) -> Path:
    # The base home's daemon directory, not this instance's: the fallback
    # guards the machine, like the daemon's window it stands in for
    # (claunch-afmzw).
    path = paths.base_home() / "daemon" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _slot_path(slot: int) -> Path:
    return _lock_path(f"test-window-targeted-{slot}.lock")


def _open_lock(path: Path) -> BinaryIO:
    handle = path.open("a+b")
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"\0")
        handle.flush()
    return handle


def _take_lock(path: Path, deadline: float, wait: float) -> BinaryIO:
    handle = _open_lock(path)
    while True:
        try:
            _try_lock(handle)
            return handle
        except OSError:
            if wait <= 0 or time.monotonic() >= deadline:
                handle.close()
                raise WindowUnavailable(f"fallback lock {path.name} was not granted")
            time.sleep(0.2)


def _take_any_slot(deadline: float, wait: float) -> BinaryIO:
    """One free targeted slot, polling every slot until the deadline."""
    handles = [_open_lock(_slot_path(i)) for i in range(FALLBACK_TARGETED_SLOTS)]
    try:
        while True:
            for handle in handles:
                try:
                    _try_lock(handle)
                except OSError:
                    continue
                handles.remove(handle)
                return handle
            if wait <= 0 or time.monotonic() >= deadline:
                raise WindowUnavailable(
                    f"all {FALLBACK_TARGETED_SLOTS} targeted fallback slots are held"
                )
            time.sleep(0.2)
    finally:
        for handle in handles:
            handle.close()


def _release_locks(locks: list) -> None:
    for handle in reversed(locks):
        try:
            _unlock(handle)
        except OSError:
            pass
        finally:
            handle.close()


def _try_lock(handle: BinaryIO) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(handle: BinaryIO) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def reportable(grant_id: Optional[str]) -> bool:
    """Only a daemon grant has a history line to carry a result."""
    return bool(grant_id) and grant_id != "disabled" and not grant_id.endswith("-fallback")


def report_result(grant_id: str, result: dict) -> bool:
    """Attach a finished run's result to its grant in the daemon's history.

    Best effort by design: a daemon that is down, or predates the endpoint,
    costs the history one result and costs the test run nothing.
    """
    if not reportable(grant_id):
        return False
    budget = _daemon_retry()
    deadline = time.monotonic() + budget
    while True:
        client = daemon_client.connect()
        if client is None and budget > 0:
            client = _await_daemon(max(0.0, deadline - time.monotonic()), "report the result")
        if client is None:
            return False
        try:
            answer = client.post(
                "/api/window/report", {"grant_id": grant_id, "result": result}, timeout=3.0
            )
        except daemon_client.DaemonClientError:
            if time.monotonic() < deadline:
                time.sleep(REJOIN_POLL)
                continue
            return False
        return bool(answer.get("reported"))


def _daemon_retry() -> float:
    """Seconds a detached run repeats its daemon calls while no daemon
    answers (``window_task.RETRY_ENV``); 0 for every other run."""
    raw = os.environ.get("CLAUNCH_WINDOW_DAEMON_RETRY", "").strip()
    if not raw:
        return 0.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 0.0


def _await_daemon(budget: float, what: str):
    """A client once a daemon answers, polling for up to ``budget`` s."""
    if budget <= 0:
        return None
    print(f"no daemon answers; waiting up to {budget:.0f}s for one to {what}",
          file=sys.stderr, flush=True)
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        time.sleep(min(REJOIN_POLL, max(0.05, deadline - time.monotonic())))
        client = daemon_client.connect()
        if client is not None:
            return client
    return None


#: What a failed test's report says when it failed by running out of time:
#: an exception type (``TimeoutError``, ``asyncio.TimeoutError``,
#: ``subprocess.TimeoutExpired``, ``concurrent.futures.TimeoutError``) or a
#: helper's wait-loop message ("timed out waiting for ..."). The window lowers
#: its worker budget on these (claunch-afmzw), so a false positive costs
#: parallelism, not a verdict.
TIMEOUT_PATTERN = re.compile(
    r"\b(?:\w+\.)*Timeout(?:Error|Expired)\b|\btimed[ -]out\b|\btimeout (?:after|waiting|expired)\b",
    re.IGNORECASE,
)


def count_timeouts(reports) -> int:
    """How many failed/errored test reports read as timeouts."""
    count = 0
    for report in reports or ():
        text = getattr(report, "longreprtext", None)
        if text is None:
            text = str(getattr(report, "longrepr", "") or "")
        # Only pytest's "E" lines (the exception and its message): the rest
        # of a traceback quotes source, and source that merely handles a
        # TimeoutError is not a timeout.
        errors = [ln for ln in (text or "").splitlines() if ln.startswith("E ")]
        if TIMEOUT_PATTERN.search("\n".join(errors) if errors else (text or "")):
            count += 1
    return count


def pytest_result(exitstatus: int, stats: Mapping, collected: int, duration: float) -> dict:
    """A pytest session's end state in the window's result fields."""
    outcome = {0: "passed", 1: "failed", 2: "interrupted", 5: "no_tests"}.get(
        int(exitstatus), "error"
    )
    return {
        "outcome": outcome,
        "exit_code": int(exitstatus),
        "passed": len(stats.get("passed", ())),
        "failed": len(stats.get("failed", ())),
        "errors": len(stats.get("error", ())),
        "skipped": len(stats.get("skipped", ())),
        "collected": int(collected or 0),
        "duration": round(float(duration), 1),
        "timeouts": count_timeouts(
            list(stats.get("failed", ())) + list(stats.get("error", ()))
        ),
    }


def _expand_tx(tx) -> list:
    """xdist's ``--tx`` list with ``N*spec`` written out, one entry per worker."""
    out = []
    for spec in tx or []:
        count, star, rest = str(spec).partition("*")
        if star and count.isdigit():
            out.extend([rest] * int(count))
        else:
            out.append(str(spec))
    return out


def requested_xdist_width(option) -> int:
    """How many xdist workers this pytest invocation would start (1 = none).

    Read after xdist's ``pytest_cmdline_main`` has turned ``-n`` into
    ``--tx`` entries, which is where ``pytest_sessionstart`` stands.
    """
    return max(1, len(_expand_tx(getattr(option, "tx", None))))


def clamp_xdist_width(option, width: int) -> Optional[tuple]:
    """Cut xdist's worker list to the granted width; returns (before, after).

    Returns None when nothing changed. Only local ``popen`` workers are cut:
    a remote spec is a deliberate layout this guard has no business editing.
    xdist's DSession creates its nodes in a ``trylast`` sessionstart, so a
    conftest sessionstart that calls this runs first (pytest-xdist 3.x).
    """
    specs = _expand_tx(getattr(option, "tx", None))
    width = max(1, int(width))
    if len(specs) <= width or not all(s.startswith("popen") for s in specs):
        return None
    option.tx = specs[:width]
    if isinstance(getattr(option, "numprocesses", None), int):
        option.numprocesses = width
    return (len(specs), width)


@contextmanager
def hold(cls: str, **kwargs) -> Iterator[WindowGrant]:
    grant = acquire(cls, **kwargs)
    try:
        yield grant
    finally:
        grant.release()
