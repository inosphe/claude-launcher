"""The machine-wide supervisor for the shared Dolt server (claunch-*).

One Dolt SQL server per machine, one process that owns its lifecycle. Every
daemon on the box reads boards through it; none of them starts or stops it.

**Why it is a separate process and not part of a daemon.** Two daemons on one
machine would each try to own the server, and which one won would depend on
start order -- the "inconsistent ownership race" this exists to remove. A
supervisor outside every daemon has no such question: there is exactly one,
it holds a lock while it lives, and its lifetime is the machine's.

**What bd already gives us, and what it does not.** ``bd`` enforces the
server's singleton itself: ``~/.beads/shared-server/dolt-server.lock`` and
``dolt-server.pid`` are its own, and a second ``bd dolt start`` from a
different project answers "already running" rather than forking another
server (measured: the shared config appears once, port 3308 binds once).
So this module does not implement that lock. What it adds is:

* **singleness of the supervisor** -- a flock, so a second ``claunch beads
  service`` refuses instead of both polling the same port;
* **restart** -- ``bd`` starts the server on demand and never notices it
  dying; a supervisor that only checked once would let the board be dead
  until somebody ran a command;
* **a loud word about a stolen port** -- if 3308 answers but bd's recorded
  pid is not running, this keeps supervising and logs a warning every poll
  rather than starting over it. ``bd``'s shared config pins the port, so it
  cannot quietly pick another one and hide the squatter; the alternative,
  refusing to run at all, would take the supervisor down over a condition
  the operator has to fix outside it anyway.

The board itself is NOT touched here. Moving a board from embedded Dolt to
the shared server is a migration with its own approval, and this process is
what has to be up before one is attempted -- not what performs it.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

#: The shared server's state directory, which is ``bd``'s own choice:
#: ``bd init --shared-server`` writes its config, lock and pid here and a
#: second invocation finds them. Kept spelled out rather than derived so a bd
#: upgrade that moves the directory fails here, loudly, instead of silently
#: supervising nothing.
SHARED_DIR = ("~", ".beads", "shared-server")

#: Where the shared server listens. Fixed, and that is the point: a second
#: server cannot take a port that is already bound, so two servers can never
#: both come up unnoticed (``bd serve --help`` says the same of its own
#: port). The supervisor checks this port rather than trusting a pid file,
#: because a pid file outlives the process that wrote it.
SHARED_HOST = "127.0.0.1"
SHARED_PORT = 3308

#: How often the loop asks whether the server still answers.
POLL_SECONDS = 30.0

#: A start is allowed this long before the loop records a failure and keeps
#: polling. bd's own measurement is 0.40-0.68s to a ready server, so this is
#: generous by two orders of magnitude -- a start that takes longer is stuck,
#: not slow.
START_TIMEOUT = 120.0


def shared_dir() -> Path:
    return Path(os.path.expanduser(os.path.join(*SHARED_DIR)))


def lock_path() -> Path:
    return shared_dir() / "claunch-beads-service.lock"


def pid_path() -> Path:
    return shared_dir() / "claunch-beads-service.pid"


def log_path() -> Path:
    return shared_dir() / "claunch-beads-service.log"


class AlreadyRunning(Exception):
    """Another supervisor holds the lock. The caller must not take over."""


def acquire_singleton(path: Optional[Path] = None) -> int:
    """``flock`` the supervisor's own lock; return the open descriptor.

    Non-blocking on purpose: a second supervisor exiting with a sentence is
    the answer the operator needs, and waiting would make a misconfigured
    systemd unit look like one that is working.

    The descriptor stays open for the life of the process -- that is what
    holds the lock. ``O_CLOEXEC`` is deliberately NOT set: nothing here
    execs, and a child that inherited it would keep the machine-wide lock
    alive after this process died.
    """
    path = lock_path() if path is None else path
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            raise AlreadyRunning(
                f"another 'claunch beads service' holds {path}") from None
        raise
    return fd


def port_open(host: str = SHARED_HOST, port: int = SHARED_PORT,
              timeout: float = 1.0) -> bool:
    """Whether anything accepts a TCP connection on the shared port.

    A connection is the whole question -- reaching the MySQL handshake is
    not needed, and asking anything further would make the probe fail for
    reasons that are not "the server is down".
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex((host, port)) == 0


def start_server(from_dir: Path, *, timeout: float = START_TIMEOUT,
                 runner: Callable[..., subprocess.CompletedProcess] = subprocess.run
                 ) -> subprocess.CompletedProcess:
    """Ask ``bd`` to start the shared server, from a board that uses one.

    ``bd dolt start`` is a per-project command and refuses on an embedded
    board, so the caller names a shared-server board. ``from_dir`` is that
    board's workspace root.
    """
    return runner(["bd", "dolt", "start"], cwd=str(from_dir),
                  capture_output=True, text=True, timeout=timeout)


def shared_pid_alive() -> bool:
    """Whether the shared server's recorded pid is alive.

    Only meaningful when the port answers. ``bd`` keeps ``dolt-server.pid``
    beside its config; a live pid plus an answering port is the shared
    server. A DEAD pid with an answering port means something else took the
    port after the server exited, and the message says so.

    There is no "refuse to start" branch on a FREE port. ``bd``'s shared
    config pins the port in ``dolt-server-config.yaml``, so it cannot quietly
    pick another one -- and a fresh machine has no pid file at all, which an
    earlier version of this treated as a foreign listener and refused on.
    """
    pid_file = shared_dir() / "dolt-server.pid"
    try:
        pid = int(pid_file.read_text().strip())
    except (OSError, ValueError):
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


#: The three answers ``shared_server_verdict`` can give. Kept as literal
#: strings rather than an enum so they read the same in a log line, a test
#: assertion and an operator's grep.
OK = "ok"
NO_SUPERVISOR = "no_supervisor"
FOREIGN_OWNER = "foreign_owner"


def shared_server_verdict(port_probe: Callable[[], bool] = None,
                          pid_alive: Callable[[], bool] = None) -> str:
    """Whether the shared server on the port is *ours*. Returns one of the
    three literals above.

    A caller that only asked "does 3308 answer?" cannot tell our server from
    a squatter: on 2026-11-20 an orphaned ``dolt sql-server`` whose config
    directory had been deleted held 3308 for 3h19m, and neither ``ss`` nor
    ``lsof`` could name its owner. Port-only is what let it read as healthy.

    The distinction the third answer carries is the whole point. A daemon
    that took the port's word for it would read boards through a server it
    does not own; refusing to start is the lesser failure. The supervisor
    itself keeps running and warns (it must not kill a stranger's process),
    but it needs to *say* which of the two cases it is in, and
    ``supervise`` was previously doing that with a bare ``if not
    shared_pid_alive()`` that no caller could branch on.

    Both probes are injected so a test never touches the real 3308 or the
    real ``/proc`` -- the same style as ``supervise``.
    """
    port_probe = port_probe or port_open
    pid_alive = pid_alive or shared_pid_alive
    if not port_probe():
        # Nothing answers. Whether a stale pid file survives is irrelevant:
        # a server we cannot reach is not a server.
        return NO_SUPERVISOR
    if not pid_alive():
        # Something answers and it is not the process bd recorded. Also the
        # case of no pid file at all -- a fresh machine has none, but a
        # fresh machine also has no listener, so reaching here means a
        # stranger took the port.
        return FOREIGN_OWNER
    return OK


def supervise(from_dir: Path, *, poll: float = POLL_SECONDS,
              once: bool = False,
              out: Callable[[str], None] = None,
              port_probe: Callable[[], bool] = None,
              pid_alive: Callable[[], bool] = None,
              starter: Callable[[Path], subprocess.CompletedProcess] = None
              ) -> int:
    """Keep the shared server answering. Returns an exit code.

    ``once`` makes one pass and returns -- for a unit test, or for a timer
    that wants "make sure it is up" rather than a resident process.

    The decision comes from ``shared_server_verdict`` and nowhere else, so a
    caller reading this log line and a caller reading the function get the
    same three cases.
    """
    out = out or (lambda line: print(line, flush=True))
    port_probe = port_probe or port_open
    pid_alive = pid_alive or shared_pid_alive
    starter = starter or start_server
    while True:
        verdict = shared_server_verdict(port_probe=port_probe,
                                        pid_alive=pid_alive)
        if verdict in (OK, FOREIGN_OWNER):
            out(f"beads service: shared server answering on "
                f"{SHARED_HOST}:{SHARED_PORT}")
            if verdict == FOREIGN_OWNER:
                # The port answers but bd's recorded pid is not running, so
                # whatever holds 3308 is not the shared server. Starting over
                # it is impossible (the bind would fail) and pretending it is
                # ours would hide another program squatting the board's port.
                out(f"beads service: WARNING {SHARED_HOST}:{SHARED_PORT} "
                    f"answers but {shared_dir() / 'dolt-server.pid'} names no "
                    f"live process; another program may own this port")
        else:
            out(f"beads service: starting the shared server "
                f"(from {from_dir})")
            try:
                done = starter(from_dir)
            except subprocess.TimeoutExpired:
                out(f"beads service: start did not finish within "
                    f"{START_TIMEOUT:.0f}s; will retry")
            else:
                if done.returncode != 0:
                    detail = (done.stderr or done.stdout or "").strip()
                    out(f"beads service: start failed ({done.returncode}): "
                        f"{detail[:400]}")
                else:
                    out("beads service: start reported success")
        if once:
            return 0
        time.sleep(poll)


def run(args: argparse.Namespace) -> int:
    from_dir = Path(args.from_dir or os.getcwd()).expanduser().resolve()
    if not from_dir.is_dir():
        print(f"claunch beads service: not a directory: {from_dir}",
              file=sys.stderr)
        return 2
    try:
        fd = acquire_singleton()
    except AlreadyRunning as exc:
        print(f"claunch beads service: {exc}", file=sys.stderr)
        return 1
    pid_path().write_text(f"{os.getpid()}\n")
    try:
        return supervise(from_dir, poll=args.poll, once=args.once)
    except KeyboardInterrupt:
        return 0
    finally:
        os.close(fd)


SERVICE_DESCRIPTION = (
    "Supervise the machine-wide shared Dolt server: the one server every "
    "claunch daemon on this box reads boards through. Runs in the foreground "
    "so a service manager (systemd Restart=always) owns its lifetime; exactly "
    "one may run, enforced with a lock. It never moves a board -- a board "
    "uses the shared server only after 'bd init --shared-server' has been "
    "run for it."
)


def add_arguments(p) -> None:
    p.add_argument(
        "--from", dest="from_dir", default=None, metavar="DIR",
        help=("a workspace whose board already uses the shared server; "
              "'bd dolt start' runs there (default: the current directory)"),
    )
    p.add_argument(
        "--poll", type=float, default=POLL_SECONDS, metavar="SECONDS",
        help=f"how often to check the server (default: {POLL_SECONDS:.0f})",
    )
    p.add_argument(
        "--once", action="store_true",
        help="check once, start if needed, and exit",
    )
