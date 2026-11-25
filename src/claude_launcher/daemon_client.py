"""CLI-side client for the session daemon (stdlib only — fast to import).

Discovery: the daemon writes ``daemon.json`` (host/port/pid) and a ``token``
file under ``<launcher home>/daemon/``; the client reads both, so auth is
automatic for the local user. When the daemon is not running, commands run
from a user's shell auto-start it (tmux-style): spawn ``python -m
claude_launcher.daemon`` fully detached, then poll ``/api/health`` until it
answers. Two racing CLIs may both spawn — the daemon's singleton lock picks
one winner and the loser exits, so both clients converge. A managed
session's shell never auto-starts one (claunch-19liw.2.1, see
:func:`ensure_running`).
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Optional

from . import request_spool
from .daemon import actors, paths, runtime_state
from claude_launcher import request_context

#: How long auto-start waits for the daemon to come up when it cannot see
#: the process it spawned (a monkeypatched spawn, or one that already exited
#: -- the lock loser of a racing double start, whose winner is the one to
#: wait for).
START_TIMEOUT = 15.0

#: How long auto-start keeps waiting *past* START_TIMEOUT while the daemon
#: process it spawned is demonstrably still alive and still booting. The boot
#: cost is not fixed: every session marked for restore is relaunched, one
#: after another, before the port is bound -- measured at about 0.9s each on
#: this machine (ConPTY spawn, transcript check, 256KB of log replayed into
#: pyte), so eleven sessions took 15.8s from process start to "listening"
#: (2026-09-04) and a 15s wait reported a daemon that was 0.8s from up as
#: one that "did not come up". A fixed number is wrong again at twice the
#: sessions; the process being alive is the fact the wait should follow.
START_ALIVE_TIMEOUT = 120.0

#: One health probe's timeout. Every other diagnosis duration derives from
#: this (the tests' too), so "how slow is too slow" lives in exactly one place.
HEALTH_TIMEOUT = 1.0

#: How long :func:`diagnose` must watch before it may say WEDGED. Tied to
#: START_TIMEOUT by internal consistency rather than by measurement:
#: ``ensure_running`` grants a starting daemon this long to answer its first
#: health check, so a diagnosis that judged sooner would be calling daemons
#: wedged in situations claunch's own start path waits out as normal.
VERDICT_BUDGET = START_TIMEOUT

#: Default gap between two probes of one diagnosis.
PROBE_GAP = 0.5

#: Budget for callers that only want an observation ("did it answer just
#: now?"): two probes' worth. More time would buy nothing an observation is
#: allowed to claim -- anything longer is the verdict path's job.
OBSERVATION_BUDGET = 2 * (HEALTH_TIMEOUT + PROBE_GAP)


class DaemonClientError(Exception):
    """Raised for daemon-unreachable and API-error conditions.

    ``status`` is the HTTP status when the daemon answered with one, and
    ``None`` when the request never got an answer. Callers that decide
    whether to try again read it through :func:`permanent`: a refusal the
    daemon made about the request itself does not change on a retry, while
    an unreachable daemon, a timeout or a 5xx can.
    """

    def __init__(self, message: str = "", *, status: Optional[int] = None,
                 timed_out: bool = False) -> None:
        super().__init__(message)
        self.status = status
        #: The request was SENT and no answer came back inside its timeout.
        #: That is a different fact from "nothing is listening", and the two
        #: were reported in one sentence until claunch-v9bpb.3: a board read
        #: that took 120.9s said "cannot reach daemon", which reads as "the
        #: daemon is down" and sends the reader to start one. It was up.
        self.timed_out = timed_out


#: Statuses that mean "ask again later" even though they are 4xx: the daemon
#: answered, but about its own present state rather than about the request.
RETRYABLE_4XX = frozenset({408, 429})


def permanent(exc: BaseException) -> bool:
    """Whether retrying ``exc`` unchanged cannot give a different answer.

    True only for a 4xx that names a problem with the request (a bad field, a
    refused policy, a taken name). Everything else — no answer, a timeout, a
    5xx, the two 4xx statuses above — is transient by this answer, because the
    cost of one extra try is far below the cost of giving up on a child the
    daemon would have created on the next tick.
    """
    status = getattr(exc, "status", None)
    return isinstance(status, int) and 400 <= status < 500 and status not in RETRYABLE_4XX


class DaemonSpooled(DaemonClientError):
    """A write was queued for the daemon instead of sent (claunch-19liw.2.1).

    Not a failure of the command: the request is on disk and the daemon
    applies it once, when it is up. The CLI prints this and exits 0, so a
    caller does not send again (a resend is a second request id).
    """

    def __init__(self, message: str, request_id: str, path) -> None:
        super().__init__(message)
        self.request_id = request_id
        self.path = path


def _in_session() -> str:
    """The managed session whose shell this is, or ''."""
    return request_context.getenv("CLAUNCH_SESSION", "").strip()


class DaemonClient:
    def __init__(self, base_url: str, token: str, *, actor: Optional[str] = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        #: The ``X-Claunch-Actor`` this client declares (daemon/actors.py):
        #: by default the managed session whose shell this is, so the daemon
        #: can record an agent's spawn or kill as the agent's rather than a
        #: person's (claunch-o6xws). The daemon's own calls set it explicitly.
        self.actor = actor if actor is not None else actors.env_header()

    # ------------------------------------------------------------------ #
    # transport
    # ------------------------------------------------------------------ #
    def request(
        self,
        method: str,
        path: str,
        body: Optional[dict] = None,
        *,
        timeout: float = 30.0,
        raw: bool = False,
        data: Optional[bytes] = None,
        content_type: Optional[str] = None,
    ):
        """``body`` goes as JSON; ``data`` instead sends those bytes as they
        are under ``content_type`` (an image upload's raw body)."""
        url = self.base_url + path
        request_id = ""
        if request_spool.spoolable(method, path):
            request_id = request_spool.new_request_id()
        if data is None and body is not None:
            data = json.dumps(body).encode("utf-8")
            content_type = "application/json"
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        if self.actor:
            req.add_header(actors.HEADER, self.actor)
        if request_context.in_call_scope():
            req.add_header(actors.MCP_CALL_HEADER, "1")
        if data is not None and content_type:
            req.add_header("Content-Type", content_type)
        if request_id:
            req.add_header(request_spool.HEADER, request_id)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = resp.read()
        except urllib.error.HTTPError as exc:
            detail = _error_detail(exc)
            raise DaemonClientError(f"{method} {path}: {detail}",
                                    status=exc.code) from exc
        except (urllib.error.URLError, OSError) as exc:
            # A TIMEOUT IS NOT AN ABSENCE. ``urlopen`` raises URLError with a
            # socket.timeout (or TimeoutError) inside for "nobody answered in
            # time", and the same class for "nothing is listening". Only the
            # second is a reason to think the daemon is gone, and the first
            # was being worded as one (claunch-v9bpb.3: a board read that
            # took 120.9 s was reported as "cannot reach daemon", and the
            # daemon was up the whole time).
            cause = getattr(exc, "reason", exc)
            timed_out = isinstance(cause, (TimeoutError, socket.timeout))
            if timed_out:
                reason = (f"the daemon did not answer inside {timeout:g}s "
                          f"(request sent to {self.base_url}; this is a slow "
                          f"answer, not an unreachable daemon)")
            else:
                reason = f"cannot reach daemon at {self.base_url}: {exc}"
            if request_id and _in_session():
                # It may have been applied by a daemon that was only slow;
                # the id lets the daemon skip this copy if so.
                raise _spool(method, path, body, reason, request_id) from exc
            raise DaemonClientError(reason, timed_out=timed_out) from exc
        if raw:
            return payload
        try:
            return json.loads(payload.decode("utf-8"))
        except ValueError:
            return {}

    def get(self, path: str, **kw):
        return self.request("GET", path, **kw)

    def post(self, path: str, body: Optional[dict] = None, **kw):
        return self.request("POST", path, body if body is not None else {}, **kw)

    def put(self, path: str, body: Optional[dict] = None, **kw):
        return self.request("PUT", path, body if body is not None else {}, **kw)

    def patch(self, path: str, body: Optional[dict] = None, **kw):
        return self.request("PATCH", path, body if body is not None else {}, **kw)

    def delete(self, path: str, **kw):
        return self.request("DELETE", path, **kw)


def _spool(method: str, path: str, body: Optional[dict], reason: str,
           request_id: Optional[str] = None) -> DaemonSpooled:
    """Queue one write for the daemon and return the exception that says so."""
    request_id = request_id or request_spool.new_request_id()
    target = request_spool.put(_in_session(), method, path, body, request_id)
    return DaemonSpooled(
        f"queued {request_id} -- {reason}; the daemon delivers it once it is "
        f"up (do not resend: {target}). A session does not start the daemon: "
        "ask the user to start it ('claunch daemon start') if it stays down",
        request_id,
        target,
    )


class SpoolingClient(DaemonClient):
    """What :func:`ensure_running` hands a session's shell when the daemon
    cannot be reached (claunch-19liw.2.1).

    Nothing is sent. A write :func:`request_spool.spoolable` admits is
    queued (:class:`DaemonSpooled`); every other call -- reads, and writes
    that must not land late -- fails with ``reason``. Callers keep their
    one ``ensure_running()`` line; the decision lives here.
    """

    def __init__(self, reason: str) -> None:
        super().__init__("", "")
        self.reason = reason

    def request(self, method: str, path: str, body: Optional[dict] = None, **kw):
        if request_spool.spoolable(method, path):
            raise _spool(method, path, body, self.reason)
        raise DaemonClientError(
            f"{self.reason}; {method} {path} was not sent. A session does not "
            "start the daemon: ask the user to start it ('claunch daemon start')"
        )


def _error_detail(exc: urllib.error.HTTPError) -> str:
    try:
        doc = json.loads(exc.read().decode("utf-8"))
        if isinstance(doc, dict) and doc.get("error"):
            return str(doc["error"])
        if isinstance(doc, dict) and doc.get("timeout"):
            return "timed out"
    except Exception:
        pass
    return f"HTTP {exc.code}"


# --------------------------------------------------------------------------- #
# discovery / auto-start
# --------------------------------------------------------------------------- #
def _base_url(doc: dict) -> str:
    host = str(doc.get("host") or "127.0.0.1")
    # A wildcard bind is reachable locally via loopback.
    connect_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    return f"http://{connect_host}:{doc.get('port')}"


#: Why the most recent :func:`_health_ok` returned False ("" after a success).
#: Read by :func:`diagnose` to put the error next to each probe's duration
#: (claunch-9gm02); the return value stays a bool for every other caller.
_last_probe_error = ""


def _health_ok(base_url: str) -> bool:
    global _last_probe_error
    try:
        req = urllib.request.Request(base_url + "/api/health")
        with urllib.request.urlopen(req, timeout=HEALTH_TIMEOUT) as resp:
            ok = resp.status == 200
            _last_probe_error = "" if ok else f"HTTP {resp.status}"
            return ok
    except Exception as exc:
        _last_probe_error = f"{type(exc).__name__}: {exc}"
        return False


def format_probe_trace(report: dict) -> str:
    """One line per health probe of ``report``: its duration and its outcome.

    Empty when the report carries no trace. Printed by callers that give up
    on a daemon so the next occurrence says whether the probes timed out
    (a busy loop) or were refused (nothing listening)."""
    return "\n".join(
        f"  probe {i}: {t['elapsed']:.3f}s {t['outcome']}"
        for i, t in enumerate(report.get("trace") or [], 1)
    )


def is_serving() -> bool:
    """True when an announced daemon actually answers health checks."""
    doc = runtime_state.read_daemon_json()
    return bool(doc) and _health_ok(_base_url(doc))


#: The report behind the most recent :func:`connect_with_diagnosis`, kept so
#: :func:`ensure_running` can log why it spawned (claunch-9gm02).
_last_report: dict = {}


def connect_with_diagnosis(
    *, budget: Optional[float] = None, gap: float = PROBE_GAP
) -> tuple[Optional[DaemonClient], dict]:
    """A client for the running daemon, plus the evidence behind the answer.

    Exists because a single failed probe is not an absence, and this function's
    one-line predecessor said it was. It sent exactly one health check with a
    one-second timeout; ``/api/health`` has a 13ms median but the daemon runs
    one event loop, so any turn of it that blocks takes the whole HTTP surface
    with it for as long as it lasts. Measured against a live daemon: 6 of 100
    connects came back empty while the other 94 in the same loop proved it was
    up, and one probe was seen taking 2.667s. Every claunch surface read those
    six as "daemon is not running" -- a sentence whose natural next move is to
    start a replacement, aimed at a daemon that was fine.

    So the answer is not a bool any more. The report distinguishes what the
    caller has to act on differently:

    - :data:`SERVING` -- a client, and nothing to report;
    - :data:`NOT_RUNNING` / :data:`STALE_RECORD` -- genuinely absent, decided
      from the record rather than from silence (nothing announced, or an
      announcement whose pid is gone). No patience is spent on either: they
      are not ambiguous;
    - :data:`UNRESPONSIVE` -- announced, alive, and did not answer inside the
      budget. An observation. It may be busy, and from out here busy and stuck
      look identical, so this must never be phrased as an absence.

    The budget defaults to :data:`OBSERVATION_BUDGET`, which is what that
    constant is for: two probes' worth is enough to outlast the stall that
    caused the wrong answers, and no short look is allowed to claim more.
    Only the failing path pays it -- an answering daemon returns on probe one.
    """
    report = diagnose(
        budget=OBSERVATION_BUDGET if budget is None else budget, gap=gap
    )
    global _last_report
    _last_report = report
    if report["state"] != SERVING:
        return None, report
    token = runtime_state.load_or_create_token()
    return DaemonClient(report["base_url"], token), report


def connect() -> Optional[DaemonClient]:
    """A client for the running daemon, or None if it isn't up.

    The bool-shaped view of :func:`connect_with_diagnosis`, for callers whose
    next move is the same either way. A caller that *reports* the failure to a
    person wants the other one: only the report tells "not running" apart from
    "did not answer", and only the first of those should send anyone to start
    a daemon.
    """
    return connect_with_diagnosis()[0]


def is_absent(report: dict) -> bool:
    """Whether ``report`` establishes that no daemon is running.

    True only for the two states decided from the record itself. Silence is
    never enough: a live pid that answered nothing is unconfirmed, not absent.
    """
    return report.get("state") in (NOT_RUNNING, STALE_RECORD)


def unreachable_reason(report: dict) -> str:
    """How to tell a person why there is no client, without overclaiming.

    The whole mitigation lives in this sentence. "daemon is not running" is
    an instruction as much as a description -- its reader starts a daemon --
    so it is reserved for the states that actually establish absence. Silence
    from a live process gets the facts instead: how hard we looked, and which
    pid is sitting there so the reader can check for themselves.
    """
    state = report.get("state")
    if state == NOT_RUNNING:
        return "daemon is not running"
    pid = report.get("pid")
    if state == STALE_RECORD:
        return f"daemon is not running (daemon.json names pid {pid}, which is gone)"
    since = report.get("started_at")
    up = f"pid {pid} up since {since}" if since else f"pid {pid}"
    return (
        f"daemon did not answer ({report.get('probes')} probe(s) over "
        f"{float(report.get('budget') or 0.0):.1f}s) -- it may be busy; "
        f"daemon.json says {up}"
    )


def _open_log_for_child() -> int:
    """Open ``daemon.log`` as a descriptor the daemon's stdout/stderr append to.

    ``open(..., "ab")`` is not enough on Windows: the C runtime emulates
    append by seeking to the end before each of *this* process's writes, and
    a child inheriting the handle writes at the handle's own position instead
    -- the end of the file as it was at spawn. The daemon's logging handler
    appends through a handle of its own, so the first thing the child printed
    to stderr (a DeprecationWarning, a traceback) landed on top of the log
    lines written since and erased their start (claunch-t8bgj.1). A handle
    opened with only ``FILE_APPEND_DATA`` makes the OS place every write at
    the current end, whoever writes it. POSIX ``O_APPEND`` already does that.
    """
    log = paths.log_file()
    if sys.platform != "win32":
        return os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    import _winapi
    import msvcrt

    FILE_APPEND_DATA = 0x0004
    SYNCHRONIZE = 0x00100000
    FILE_SHARE_ALL = 0x1 | 0x2 | 0x4  # read | write | delete
    OPEN_ALWAYS = 4
    FILE_ATTRIBUTE_NORMAL = 0x80
    handle = _winapi.CreateFile(
        str(log), FILE_APPEND_DATA | SYNCHRONIZE, FILE_SHARE_ALL,
        0, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, 0,
    )
    try:
        return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_APPEND)
    except OSError:
        _winapi.CloseHandle(handle)
        raise


def _parent_command(ppid: int) -> str:
    """The parent's command line, or "?" where the platform does not say."""
    try:
        raw = open(f"/proc/{ppid}/cmdline", "rb").read()
    except OSError:
        return "?"
    return raw.replace(b"\0", b" ").decode("utf-8", "replace").strip() or "?"


def spawn_record(reason: str) -> str:
    """The log line :func:`spawn_daemon` leaves about who started a daemon.

    The candidate daemon this starts may lose the singleton lock and exit
    within seconds, leaving "another daemon holds the lock" in daemon.log
    with no trace of its sender (claunch-ny5i3). Command, parent and the
    verdict that led here are what identify the sender afterwards."""
    ppid = os.getppid()
    return (
        f"{time.strftime('%Y-%m-%d %H:%M:%S')} claunch.spawn INFO "
        f"spawn_daemon: pid={os.getpid()} ppid={ppid} "
        f"session={request_context.getenv('CLAUNCH_SESSION') or '-'} "
        f"cmd={' '.join(sys.argv)!r} parent={_parent_command(ppid)!r} "
        f"reason={reason}\n"
    )


def daemon_cwd(start: Optional[str] = None) -> str:
    """The directory the daemon runs in (claunch-2yiij.1).

    The main checkout of the repository ``start`` (default: this process's
    directory) is in, or the home directory outside any repository. A daemon
    that took its caller's directory ran in whichever session's worktree
    started it, and everything it reads through ``os.getcwd()`` -- an API
    call sent without a ``cwd``, the dashboard's CLI shell, the board pinned
    at startup -- answered for that checkout, and for a directory gone once
    the worktree is removed. The main checkout is the one answer every
    worktree of a repository shares (``worktree.repo_root`` reads the common
    git dir).
    """
    from . import worktree

    if start is None:
        try:
            start = request_context.cwd()
        except OSError:  # the caller's directory was removed under it
            start = ""
    try:
        root = worktree.repo_root(start) if start else None
    except worktree.WorktreeError:  # no git to ask: a spawn must not fail on it
        root = None
    return str(root) if root is not None else os.path.expanduser("~")


def spawn_daemon(
    env: Optional[dict] = None, *, reason: str = "unspecified",
    profiling: bool = False,
) -> Optional[subprocess.Popen]:
    """Start the daemon as a fully detached background process.

    ``env`` replaces the child's whole environment; ``None`` (the default)
    inherits this process's. Callers that need to hand the child one extra
    variable pass a copy with that variable added, rather than setting it on
    ``os.environ`` here — a spawn must not leave its caller's environment
    changed behind it.

    ``profiling`` marks the child as the daemon to profile (claunch-1owdq):
    the child starts normally and, once it is up, attaches ``py-spy record
    --pid`` to itself (:func:`daemon.profiling.start_capture`) and writes
    :func:`daemon.profiling.output_path` — the one way to see what the event
    loop is doing during a boot, where an outside ``py-spy dump`` is refused
    by ``ptrace_scope=1``. The daemon is not launched *under* the profiler:
    py-spy kills a command it started when the capture window ends, and this
    child has to outlive its own capture. Here that is only the marker in
    the child's environment; nothing about how it is launched changes.
    Raises ``FileNotFoundError`` when py-spy is missing, before anything is
    spawned: callers check :func:`daemon.profiling.availability` first.

    Returns the child handle so :func:`ensure_running` can tell a daemon that
    is still booting from one that is gone. Nothing waits on it: the daemon
    outlives every CLI that starts it.
    """
    paths.daemon_dir().mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, "-m", "claude_launcher.daemon"]
    if profiling:
        from .daemon import profiling as profiling_mod

        ok, why = profiling_mod.availability()
        if not ok:
            raise FileNotFoundError(why)
        if profiling_mod.find_py_spy() is None:
            raise FileNotFoundError("py-spy is not installed")
        output = profiling_mod.output_path()
        # py-spy writes the capture when its window ends, minutes after this
        # spawn -- so the directory has to exist now, not then: a profiler
        # that cannot write its file has recorded nothing the person can
        # read.
        os.makedirs(os.path.dirname(output), exist_ok=True)
        env = dict(os.environ if env is None else env)  # mcp-env: process-global spawns the daemon from this process
        env[profiling_mod.ENV_OUTPUT] = output
    # The daemon acts for every session, so it must not carry any one
    # session's identity. Spawned from a session's shell (an
    # ensure_running there, or a successor of a daemon that was), it would
    # otherwise keep that session's CLAUNCH_SESSION, owner tag
    # (claunch-ihwel), harness markers and Herdr pane for every later
    # generation, and act under that name (claunch-2yiij).
    from . import session_env

    env = session_env.scrub(env)
    # What the registry has now, not what this process was handed at birth.
    # A successor is spawned from inside the outgoing daemon, so without this
    # every generation keeps the PATH of whichever shell first started the
    # daemon: a tool installed since then is reported as not installed while
    # sitting on disk (claunch-7etck.1, claunch-labxh). Merge only — see
    # :mod:`win_path` for why nothing is removed.
    from . import win_path

    env = win_path.refresh_environment(env)
    log = _open_log_for_child()
    try:
        os.write(log, spawn_record(reason).encode("utf-8", "replace"))
    except OSError:
        pass
    kwargs = {}
    if sys.platform == "win32":
        CREATE_NO_WINDOW = 0x08000000
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        kwargs["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        return subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            close_fds=True,
            env=env,
            cwd=daemon_cwd(),
            **kwargs,
        )
    finally:
        os.close(log)


#: Gap between two looks while :func:`ensure_running` waits out a daemon
#: that is restarting or busy.
RECOVER_GAP = 0.5


def ensure_running(*, auto_start: bool = True) -> DaemonClient:
    """Connect to the daemon, starting it only from a user's shell.

    A daemon that does not answer is usually one that is restarting or busy
    and back within seconds (claunch-19liw.2: 436 of 504 session-shell spawns
    were for UNRESPONSIVE), so the first move is to look again for up to
    :data:`START_TIMEOUT` before deciding anything. What is decided then:

    - from a managed session's shell (``CLAUNCH_SESSION`` set) nothing is
      spawned, whatever the state: a daemon started there inherits that
      session's environment and acts under its name for every later
      generation (claunch-19liw.2.1). The caller gets a
      :class:`SpoolingClient`, which queues the writes that may land late
      and fails everything else;
    - UNRESPONSIVE fails everywhere (claunch-4ui): a live daemon holds the
      singleton lock, so a replacement only loses the lock race after
      15 seconds of waiting, and the diagnosis says why it is not absent;
    - absent (NOT_RUNNING / STALE_RECORD) in a user's shell starts one, as
      it always has (the user's decision on claunch-19liw.2). The wait is
      skipped when the lock is free: nothing is coming back by itself.

    ``auto_start=False`` takes one look and fails instead of starting, for
    the daemon's own calls back into itself.
    """
    _check_registered()
    session = _in_session()
    started = time.monotonic()
    # The daemon's own call back into itself takes one look, as before.
    deadline = started + (START_TIMEOUT if auto_start else 0.0)
    while True:
        client, report = connect_with_diagnosis()
        if client is not None:
            return client
        if (
            not session
            and is_absent(report)
            and runtime_state.lock_is_free()
        ):
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(RECOVER_GAP)
    reason = unreachable_reason(report)
    if session:
        return SpoolingClient(
            f"{reason} (looked for {int(time.monotonic() - started)}s)"
        )
    if not is_absent(report):
        raise DaemonClientError(
            f"{reason}; not starting another (a live daemon holds the lock). "
            f"Check it with 'claunch daemon status' (see {paths.log_file()})"
        )
    if not auto_start:
        raise DaemonClientError(
            "daemon is not running (start it with 'claunch daemon start')"
        )
    return start(report, via="ensure_running")


def _check_registered() -> None:
    """Refuse a ``-L NAME`` that names no instance (claunch-19liw.2.2).

    An instance is registered when its state directory exists
    (:func:`paths.known_instances`). A name seen for the first time is
    usually a typo or another kind of name -- on 10-21 a relay's directory
    label went into ``-L`` and started an instance that registered with the
    relays under the main daemon's name -- so only ``claunch -L NAME daemon
    start`` makes one.
    """
    name = paths.instance()
    if not name or (paths.base_home() / "daemons" / name).is_dir():
        return
    known = ", ".join(n or "(default)" for n in paths.known_instances()) or "none"
    raise DaemonClientError(
        f"no daemon instance named {name!r} (registered: {known}); "
        f"nothing was started. Create it with 'claunch -L {name} daemon start'"
    )


def _check_relay_name() -> None:
    """Refuse an instance named like a relay's directory label
    (claunch-19liw.2.2): that label is how the relays tell daemons apart,
    and ``-L`` with it is the mistake that put two daemons under one name."""
    name = paths.instance()
    if not name:
        return
    from . import store

    taken = sorted({
        str(r.get("name") or "").strip() for r in store.relays_config()
    } - {""})
    if name in taken:
        raise DaemonClientError(
            f"instance name {name!r} is a relay name in daemon.relays "
            f"({', '.join(taken)}); pick another instance name"
        )


def connect_or_start() -> DaemonClient:
    """The running daemon, or a new one: for the commands whose job is to
    start it (``claunch daemon start``/``restart``), from any shell."""
    client, report = connect_with_diagnosis()
    if client is not None:
        return client
    return start(report)


def _check_config() -> None:
    """Refuse to spawn a daemon that would refuse to start: its home has no
    config file (:func:`config.missing_config_error`)."""
    from . import config

    missing = config.missing_config_error()
    if missing is not None:
        raise DaemonClientError(missing)


def _check_shared_server(out=None) -> None:
    """Refuse to spawn (or stop) a daemon that would exit with
    ``SHARED_SERVER_EXIT`` because a board reads through the shared Dolt
    server and nothing ours answers on its port (claunch-0fnha).

    The daemon makes the same check first thing and exits 4, but it runs
    detached with its output in ``daemon.log``, so the terminal only got
    "daemon exited with code 4 before coming up". A restart was worse: the
    predecessor had already shut its sessions down by then (2026-11-25
    11:36, seven sessions, no daemon afterwards). This asks
    :func:`beads_service.startup_refusal` with the same boards
    (:func:`beads_service.startup_board_dirs`) before anything is spawned or
    stopped, and writes the reason and the server-mode boards to stdout.
    """
    from . import beads_service

    dirs = beads_service.startup_board_dirs()
    refusal = beads_service.startup_refusal(dirs)
    if refusal is None:
        return
    out = out or (lambda line: print(line, flush=True))
    out(f"claunch daemon: not starting -- {refusal}")
    boards = [d for d in dirs if beads_service.board_uses_shared_server(d)]
    if boards:
        out(f"claunch daemon: boards in shared-server mode "
            f"({beads_service.SHARED_HOST}:{beads_service.SHARED_PORT}):")
        for d in boards:
            out(f"  {d}")
    out("claunch daemon: start the server with 'claunch beads service "
        f"--from {boards[0].parent if boards else '<board workspace>'}', "
        "then run this command again")
    raise DaemonClientError(
        f"daemon not started: {refusal} (nothing was stopped or spawned)"
    )


def start(report: Optional[dict] = None, *, via: str = "start") -> DaemonClient:
    """Spawn the daemon and wait until it answers.

    The explicit start: ``claunch daemon start``/``restart`` and the
    user-shell branch of :func:`ensure_running` come here, and nothing
    else does. ``report`` is the diagnosis that led here, for the spawn
    record.

    The wait after a spawn has two clocks. :data:`START_TIMEOUT` is the
    fixed one, and the only one when the spawned process cannot be watched
    or has already exited (a racing double start's loser exits 0 while the
    winner is still coming up, so an exit is not yet a failure). While the
    spawned process is alive and not yet serving, the wait extends to
    :data:`START_ALIVE_TIMEOUT` instead -- a daemon relaunching its sessions
    is not a daemon that failed to start, and the operator is told once that
    it is being waited for rather than being handed a false "did not come
    up" seconds before it does.
    """
    _check_config()
    _check_relay_name()
    _check_shared_server()
    report = report if report is not None else (_last_report or {})
    proc = spawn_daemon(
        reason=f"{via}: {report.get('state')} -- {report.get('why')}"
    )
    started = time.monotonic()
    deadline = started + START_TIMEOUT
    alive_deadline = started + START_ALIVE_TIMEOUT
    told_waiting = False
    while True:
        client = connect()
        if client is not None:
            return client
        now = time.monotonic()
        alive = proc is not None and proc.poll() is None
        if now >= deadline:
            if not alive or now >= alive_deadline:
                break
            if not told_waiting:
                told_waiting = True
                print(
                    f"daemon (pid {proc.pid}) is still starting after "
                    f"{int(START_TIMEOUT)}s -- it relaunches every restorable "
                    f"session before it listens; waiting up to "
                    f"{int(START_ALIVE_TIMEOUT)}s in total",
                    file=sys.stderr,
                )
        time.sleep(0.1)
    waited = int(time.monotonic() - started)
    if proc is not None and proc.poll() is not None and proc.returncode != 0:
        raise DaemonClientError(
            f"daemon exited with code {proc.returncode} before coming up "
            f"(see {paths.log_file()})"
        )
    raise DaemonClientError(
        f"daemon did not come up within {waited}s (see {paths.log_file()})"
    )


def stop(*, timeout: float = 10.0, mode: Optional[str] = None,
         keep_stale: bool = False) -> bool:
    """Ask a running daemon to shut down; returns False if none was running.

    ``mode`` is what the daemon does with the PTY host and its sessions
    (claunch-xnnct.1): None or ``"stop"`` ends them, ``"keep"`` leaves them
    running for the next daemon (the first half of :func:`restart`),
    ``"full"`` ends them for a restart that brings a new host up.

    A keep stop onto a PTY host that runs other code than the files on disk
    is refused (409, :class:`DaemonClientError`) unless ``keep_stale``
    (claunch-xnnct.3); see :func:`restart_check`."""
    client = connect()
    if client is None:
        return False
    body: Optional[dict] = {"mode": mode} if mode else None
    if body is not None and keep_stale:
        body["keep_stale"] = True
    client.post("/api/daemon/shutdown", body, timeout=5.0)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        # daemon.json disappears early in shutdown; the singleton lock is only
        # released when the process has fully exited (sessions drained). Wait
        # for the lock too, or an immediate restart's fresh daemon loses the
        # lock race against the dying predecessor and exits.
        if (
            runtime_state.read_daemon_json() is None
            and not _health_ok(client.base_url)
            and runtime_state.lock_is_free()
        ):
            return True
        time.sleep(0.1)
    return True  # request accepted; daemon is still draining sessions


#: How long :func:`restart` keeps re-spawning the successor while the
#: predecessor's lock is still held, measured from the first spawn attempt.
#: A count of attempts was the previous shape (4, ~86s including the
#: successors' own grace windows) and it lost to a predecessor draining 18
#: sessions serially (claunch-a5l9, 2026-09-10 17:31). The drain is
#: concurrent now (``Manager.shutdown_all``), so this is headroom, not the
#: expected wait.
RESTART_LOCK_BUDGET = 300.0

#: Backoff between spawn attempts: doubles each retry, capped below.
RESTART_BACKOFF_START = 2.0
RESTART_BACKOFF_CAP = 20.0


def restart_check(report: Optional[dict] = None) -> Optional[dict]:
    """Whether a keep restart now would leave the PTY host on older code
    (``GET /api/daemon/restart-check``, claunch-xnnct.3).

    ``report`` is a :func:`diagnose` the caller already made; it is used as
    it is, so the check adds one request and no probes. Without one this
    connects. None when there is no answer: no daemon (or a report that
    found none), or one older than the check (it has no host code to
    compare, and its shutdown does not refuse)."""
    if report is not None:
        if report.get("state") != SERVING or not report.get("base_url"):
            return None
        client = DaemonClient(report["base_url"], runtime_state.load_or_create_token())
    else:
        client = connect()
    if client is None:
        return None
    try:
        doc = client.get("/api/daemon/restart-check", timeout=10.0)
    except DaemonClientError:
        return None
    return doc if isinstance(doc, dict) and "stale" in doc else None


def restart(*, stop_timeout: float = 10.0, with_pty_host: bool = False,
            keep_stale: bool = False) -> DaemonClient:
    """Stop the running daemon and bring a successor up, retrying the spawn.

    With the PTY host on, the sessions keep running across it and the
    successor adopts them; ``with_pty_host`` ends them and the host too, and
    the successor starts a new host and relaunches them (claunch-xnnct.1).

    ``stop()`` waits at most ``stop_timeout`` for the predecessor to actually
    release its singleton lock and gives up rather than hanging forever (see
    its docstring) — a predecessor whose session winddown runs long is not
    yet gone when that returns. A single :func:`connect_or_start` call right
    after would spawn a successor that loses the lock race, and that
    successor's own grace window (``_acquire_with_grace`` in
    ``daemon/__main__.py``) is a second bounded wait that can lose too — by
    design it then exits quietly (code 0), which is correct for the *other*
    case that same code path has to handle: a genuine double-start against a
    daemon that is actually serving. Nothing at that layer can tell "lost,
    try again" apart from "lost, a rival already won", so the retrying
    belongs here instead: spawn again, with backoff, for as long as
    something other than an answering daemon still holds the lock.

    Raises :class:`DaemonClientError` naming every attempt once
    :data:`RESTART_LOCK_BUDGET` seconds have passed with the lock still
    held. The caller (the CLI's restart command) is the last thing standing
    at that point — there is no daemon left to carry a failure through the
    ordinary restart-notice channel — so this is the one place the failure
    can still be made clear.
    """
    # Before the stop: a successor that refuses to start would leave no
    # daemon at all.
    _check_config()
    _check_shared_server()
    before =runtime_state.read_daemon_json() or {}
    predecessor = int(before.get("pid") or 0)
    stop(timeout=stop_timeout, mode="full" if with_pty_host else "keep",
         keep_stale=keep_stale)
    delay = RESTART_BACKOFF_START
    last_exc: Optional[DaemonClientError] = None
    attempt = 0
    started = time.monotonic()
    while True:
        attempt += 1
        try:
            client = connect_or_start()
            announced = runtime_state.read_daemon_json() or {}
            if (
                predecessor
                and int(announced.get("pid") or 0) == predecessor
                and not runtime_state.lock_is_free()
            ):
                # The predecessor answered, and it still holds the singleton
                # lock -- it is draining, not serving. ``stop()`` returns
                # True either way (it reports "request accepted", see its
                # docstring), its record can outlive it, and its listener
                # stays up until the very end of teardown. Handing this back
                # as the successor spawned nothing on 2026-09-11 22:18 and
                # left no daemon at all for 45 minutes. The lock is what
                # tells the two apart: it is released only as that process
                # exits, and by then nothing of its HTTP surface answers.
                raise DaemonClientError(
                    f"daemon (pid {predecessor}) is still shutting down"
                )
            return client
        except DaemonClientError as exc:
            last_exc = exc
            if runtime_state.lock_is_free():
                # Not a lock race: the lock let go and a fresh spawn still
                # failed for some other reason. More waiting will not help.
                break
            if time.monotonic() - started >= RESTART_LOCK_BUDGET:
                break
            time.sleep(min(delay, RESTART_BACKOFF_CAP))
            delay *= 2
    raise DaemonClientError(
        f"daemon restart failed after {attempt} attempt(s) over "
        f"{time.monotonic() - started:.0f}s: {last_exc} -- "
        f"the predecessor may still be draining sessions (see "
        f"{paths.log_file()}); re-run 'claunch daemon restart' once "
        "'claunch daemon status' reports it gone (an operator's command -- "
        "an agent session asks the operator instead)"
    )


def status() -> Optional[dict]:
    """daemon.json merged with live /api/daemon info, or None when not running."""
    doc = runtime_state.read_daemon_json()
    if not doc:
        return None
    client = connect()
    if client is None:
        return None
    try:
        info = client.get("/api/daemon")
    except DaemonClientError:
        return None
    merged = dict(doc)
    merged.update(info if isinstance(info, dict) else {})
    return merged


# --------------------------------------------------------------------------- #
# diagnosis: telling "not running" apart from "running but not answering"
# --------------------------------------------------------------------------- #
#: States :func:`diagnose` reports.
NOT_RUNNING = "not_running"    # nothing announced, or the announcement is stale
STALE_RECORD = "stale_record"  # daemon.json names a pid that is gone
WEDGED = "wedged"              # the process is alive and holds the lock, but
                               # answers nothing — an event loop that stopped
                               # turning takes the whole HTTP surface with it
SERVING = "serving"            # answering health checks
UNRESPONSIVE = "unresponsive"  # answered nothing inside a SHORT budget while
                               # the process lives -- an observation, not a
                               # verdict: from the outside a merely busy
                               # daemon looks exactly like this


def process_alive(pid: int) -> Optional[bool]:
    """Whether ``pid`` is a live process; ``None`` when we cannot tell.

    Deliberately not ``os.kill(pid, 0)``: on Windows Python maps ``os.kill``
    onto ``TerminateProcess``, so the usual POSIX liveness probe would *kill*
    the daemon it was asked about. Windows gets a query-only handle instead,
    and POSIX keeps signal 0 (``EPERM`` means alive but not ours).
    """
    if pid <= 0:
        return None
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not handle:
            return False  # gone (or, rarely, not ours to look at)
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return None
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def diagnose(*, budget: Optional[float] = None, gap: float = PROBE_GAP) -> dict:
    """What the daemon is doing, from the outside, with the evidence for it.

    Exists because "cannot connect" has two very different causes and the
    client used to report both as "not running": a daemon whose event loop is
    blocked keeps its pid, its port and — the part that makes it unrecoverable
    without help — its singleton lock, so every attempt to start a replacement
    stands down for a predecessor that is never coming back.

    The judgment is budget-based, not count-based. Probes run ``gap`` apart
    until one answers or ``budget`` seconds are spent; a count of consecutive
    failures says how often we looked, not how long the daemon was silent —
    and it was exactly that (2–3 probes, ≈4.5s) that once let this function
    call a daemon wedged while ``ensure_running`` would have sat out the same
    silence as a normal start. So:

    - one answered probe anywhere inside the budget → SERVING;
    - zero answers across a budget of at least ``VERDICT_BUDGET``, from a
      process that still lives → WEDGED, the verdict, with budget, probe
      count and answer count in the report (the probe count is a phase clue
      only: a wedged daemon flips between timing probes out and refusing
      them outright, which swings how many probes fit the same budget);
    - zero answers across anything shorter → UNRESPONSIVE, the same facts
      named as an observation, because no short look can tell busy from
      stuck.

    A dead pid short-circuits to STALE_RECORD after the first failed probe —
    the budget is patience for a live process, and that one is gone.
    """
    verdict_budget = VERDICT_BUDGET
    if budget is None:
        budget = verdict_budget
    doc = runtime_state.read_daemon_json()
    if not doc:
        return {
            "state": NOT_RUNNING,
            "pid": None,
            "started_at": None,
            "base_url": None,
            "lock_free": runtime_state.lock_is_free(),
            "budget": budget,
            "probes": 0,
            "successes": 0,
            "why": "no daemon.json — nothing has announced itself",
        }
    base_url = _base_url(doc)
    pid = int(doc.get("pid") or 0)
    # Carried into every report so an "unconfirmed" answer can name the very
    # process its reader would otherwise go and replace.
    started_at = doc.get("started_at") or None

    def _stale(probes: int) -> dict:
        return {
            "state": STALE_RECORD,
            "pid": pid,
            "started_at": started_at,
            "base_url": base_url,
            "lock_free": runtime_state.lock_is_free(),
            "budget": budget,
            "probes": probes,
            "trace": trace,
            "successes": 0,
            "why": f"daemon.json names pid {pid}, which is gone",
        }

    deadline = time.monotonic() + max(0.0, budget)
    probes = 0
    trace: list = []
    while True:
        probes += 1
        t0 = time.monotonic()
        answered = _health_ok(base_url)
        trace.append({
            "elapsed": time.monotonic() - t0,
            "outcome": "ok" if answered else (_last_probe_error or "failed"),
        })
        if answered:
            return {
                "state": SERVING,
                "pid": pid,
                "started_at": started_at,
                "base_url": base_url,
                "lock_free": False,
                "budget": budget,
                "probes": probes,
                "trace": trace,
                "successes": 1,
                "why": f"answering /api/health (probe {probes})",
            }
        if probes == 1 and process_alive(pid) is False:
            return _stale(probes)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(max(gap, 0.0), remaining))
    if process_alive(pid) is False:
        return _stale(probes)
    if budget >= verdict_budget:
        return {
            "state": WEDGED,
            "pid": pid,
            "started_at": started_at,
            "base_url": base_url,
            # Reported rather than assumed: a wedged daemon normally still
            # holds the lock, and whether it does decides if a replacement
            # can start.
            "lock_free": runtime_state.lock_is_free(),
            "budget": budget,
            "probes": probes,
            "trace": trace,
            "successes": 0,
            "why": (
                f"pid {pid} is alive and {base_url} is announced, yet "
                f"{probes} health probe(s) across {budget:.0f}s got "
                f"0 answers"
            ),
        }
    return {
        "state": UNRESPONSIVE,
        "pid": pid,
        "started_at": started_at,
        "base_url": base_url,
        "lock_free": runtime_state.lock_is_free(),
        "budget": budget,
        "probes": probes,
        "trace": trace,
        "successes": 0,
        "why": (
            f"pid {pid} is alive and {base_url} is announced, but nothing "
            f"answered within {budget:.1f}s ({probes} probe(s)) — an "
            f"observation, not a verdict: a merely busy daemon can look "
            f"exactly like this"
        ),
    }


def terminate_process(pid: int, *, timeout: float = 10.0) -> bool:
    """End ``pid`` and wait for it to actually go; ``True`` when it is gone.

    The last resort for a daemon that stopped answering. There is no gentler
    lever: the singleton lock is an OS file lock held by the process itself,
    so nothing outside it can hand the lock to a successor — the holder has
    to die first. On Windows the whole process tree goes (``taskkill /T``),
    because a daemon killed on its own would leave its session children
    running with nothing driving them, and the successor would then restore
    those same sessions a second time.
    """
    if pid <= 0:
        return False
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=timeout,
            )
        else:
            import signal

            os.kill(pid, signal.SIGTERM)
    except (OSError, subprocess.SubprocessError):
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process_alive(pid) is False:
            return True
        time.sleep(0.2)
    return process_alive(pid) is False
