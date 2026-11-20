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
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Iterable, Optional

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

#: Exit code of a supervisor that found no board in server mode. ``bd dolt
#: start`` answers "not supported in embedded mode (no Dolt server)" on every
#: such board, deterministically, so the polling loop can only repeat that
#: answer forever -- measured 2026-11-20: the same line every poll for 5m49s,
#: no exit, no warning, and nothing telling the operator the bootstrap was
#: missing. The code is 5 rather than 3 or 4 because the daemon already uses
#: those (``daemon.NO_CONFIG_EXIT`` and ``daemon.SHARED_SERVER_EXIT``) and
#: "no configuration" and "bootstrap not run" need different hands from
#: whoever reads a service manager's log. Fixed so it can be named in
#: ``RestartPreventExitStatus`` instead of a ``Restart=always`` loop.
BOOTSTRAP_REQUIRED_EXIT = 5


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


def board_uses_shared_server(beads_dir: Path) -> bool:
    """Whether one board's ``.beads/`` says it reads through a Dolt server.

    ``bd`` records this in ``metadata.json`` as ``"dolt_mode": "server"``
    for a shared-server board and ``"embedded"`` for the default layout. The
    config file (``config.yaml``) is the *request*; ``metadata.json`` is what
    ``bd init`` actually established, so that is what is read.

    **Do not substitute a file-existence check.** A ``bd`` board's database
    is the ``embeddeddolt`` *directory* beside ``beads.db`` (see
    ``beads_db.BoardRef.exists``), so ``db_path.is_file()`` answers False for
    a perfectly healthy board -- that shape is exactly what has killed a gate
    in this repository before. The question here is not "is there a board",
    it is "which backend does this board read".

    An unreadable or absent ``metadata.json`` is **not** server mode: a board
    that cannot say it uses the server must not be the reason a daemon
    refuses to start, or a half-migrated checkout could not be repaired by
    starting the daemon.
    """
    meta = Path(beads_dir) / "metadata.json"
    try:
        doc = json.loads(meta.read_text())
    except (OSError, ValueError):
        return False
    if not isinstance(doc, dict):
        return False
    return doc.get("dolt_mode") == "server"


def any_board_uses_shared_server(beads_dirs: Iterable[Path]) -> bool:
    """Whether any of these boards reads through the Dolt server.

    **The B rule**: a daemon refuses to start when a board needs the server
    and the server is not ours; with every board embedded it starts and says
    nothing, because that is the normal state today. Unconditional refusal
    (rule A) would have locked deployment -- every board is embedded until
    the migration, so a daemon carrying it would die on the next restart and
    the migration would have to be done with no daemon running. This rule
    gains the same force the moment a board becomes ``server``.

    **The daemon's question, not the supervisor's.** The daemon asks this of
    every registered board because a stranger's server would be read by all
    of them. A supervisor asks about the ONE board ``bd dolt start`` will run
    in -- ``bd`` runs with ``cwd=from_dir`` -- so it must not call this. See
    :func:`board_of`.
    """
    return any(board_uses_shared_server(d) for d in beads_dirs)


def board_of(from_dir: Path) -> Optional[Path]:
    """The ``.beads/`` directory of the board ``bd`` resolves from
    ``from_dir``, or ``None`` when no board can be derived from it.

    ``bd dolt start`` runs with ``cwd=from_dir`` and refuses when *that*
    board is embedded, so the supervisor has to name the same board ``bd``
    would. Three rules, and the first two are why ``<from_dir>/.beads`` is
    not written by hand here:

    * ``beads.boards.<name>`` can move a registered workspace's board out of
      ``<root>/.beads``. :func:`claude_launcher.cli_beads.resolve` is the one
      place those rules live, so it is asked rather than reconstructed.
    * ``bd`` **walks up**: started in ``repo/src/deep`` it finds
      ``repo/.beads``. A predicate reading ``from_dir / ".beads"`` would
      answer "embedded" for a server-mode board and refuse a start that was
      going to succeed -- the same defect as asking about the whole machine,
      one layer down. The walk is over ``(here, *here.parents)``, the idiom
      this repository already uses for the same question
      (``beads_db.source_checkout``, ``cli_cflow``, ``cli_report``).
    * ``resolve`` answers ``None`` for a directory that is neither a
      registered workspace nor inside a git repository that holds a board,
      and ``bd`` would still find a board above it. So the walk runs as a
      fallback rather than replacing the resolver.

    ``None`` is a third answer and is not ``False``: "no board derives from
    this directory" says nothing about a board's backend, so the caller must
    keep its retrying behaviour rather than refuse. It is returned when no
    rule names a board and when the resolver cannot be reached -- a read
    that failed is not a board that is embedded.
    """
    from . import cli_beads

    try:
        ref = cli_beads.resolve(str(from_dir))
    except Exception:  # noqa: BLE001 - a read failure means "unknown"
        return None
    if ref is not None:
        return Path(ref.db_path).parent
    here = Path(from_dir)
    for directory in (here, *here.parents):
        beads = directory / ".beads"
        if (beads / "metadata.json").is_file():
            return beads
    return None


def startup_refusal(beads_dirs: Iterable[Path],
                    port_probe: Callable[[], bool] = None,
                    pid_alive: Callable[[], bool] = None) -> Optional[str]:
    """Why the daemon must refuse to start, or ``None`` to carry on.

    ``no_supervisor`` and ``foreign_owner`` are both fatal. A port held by
    someone else is treated as worse than a port held by nobody: on
    2026-11-20 an orphaned ``dolt sql-server`` held 3308 for 3h19m with its
    config directory deleted, and neither ``ss`` nor ``lsof`` could name it.
    Reading boards through a stranger's server is the failure this prevents.

    The answer is a sentence rather than a bool so the fatal message says
    which of the two it was -- an operator paged by "no supervisor" looks for
    a stopped service, and by "foreign owner" looks for a squatter.
    """
    if not any_board_uses_shared_server(beads_dirs):
        # Nothing reads through the server, so a missing one blocks nothing.
        return None
    verdict = shared_server_verdict(port_probe=port_probe,
                                    pid_alive=pid_alive)
    if verdict == OK:
        return None
    if verdict == FOREIGN_OWNER:
        return (f"a board reads through the shared Dolt server, but "
                f"{SHARED_HOST}:{SHARED_PORT} is held by a process that is "
                f"not the one in {shared_dir() / 'dolt-server.pid'} (a board "
                f"on a stranger's server is worse than a board on none)")
    return (f"a board reads through the shared Dolt server, but nothing "
            f"answers on {SHARED_HOST}:{SHARED_PORT} -- start "
            f"'claunch beads service'")


def supervise(from_dir: Path, *, poll: float = POLL_SECONDS,
              once: bool = False,
              out: Callable[[str], None] = None,
              port_probe: Callable[[], bool] = None,
              pid_alive: Callable[[], bool] = None,
              starter: Callable[[Path], subprocess.CompletedProcess] = None,
              board_probe: Callable[[Path], Optional[Path]] = None
              ) -> int:
    """Keep the shared server answering. Returns an exit code.

    ``once`` makes one pass and returns -- for a unit test, or for a timer
    that wants "make sure it is up" rather than a resident process.

    The decision comes from ``shared_server_verdict`` and nowhere else, so a
    caller reading this log line and a caller reading the function get the
    same three cases.

    **A start that cannot succeed is not retried.** ``bd dolt start``
    refuses, deterministically, on a board that is not in server mode
    ("not supported in embedded mode (no Dolt server)"): the same input
    gets the same answer forever, so the polling loop turns it into a
    silent infinite retry that looks like "it will come up soon". Measured
    2026-11-20: the line repeated every poll for 5m49s with no exit code
    and no warning.

    **It asks about the board ``bd`` will run in, not about the machine.**
    ``bd dolt start`` runs with ``cwd=from_dir``, so the condition that
    decides its answer is that one board's backend. Asking
    :func:`any_board_uses_shared_server` instead -- "does any registered
    board use the server?" -- is wrong in both directions: a machine with
    one server board and an embedded ``from_dir`` would keep retrying
    forever (the failure this exists to stop), and a ``from_dir`` on a
    server board that nobody registered would be refused though ``bd``
    would have succeeded. :func:`board_of` names the board ``bd`` resolves.

    ``board_probe`` answers ``None`` for *unknown* rather than *embedded*:
    a caller whose board lookup failed must not turn a failed read into a
    refusal, so it keeps the retrying behaviour. With an embedded board the
    starter is **not called at all** (we already know the answer it would
    give; calling it only adds "bd said no" noise to the log), the
    bootstrap sentence is printed once, and the function returns
    :data:`BOOTSTRAP_REQUIRED_EXIT`.
    """
    out = out or (lambda line: print(line, flush=True))
    port_probe = port_probe or port_open
    pid_alive = pid_alive or shared_pid_alive
    starter = starter or start_server
    board_probe = board_probe or board_of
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
            board = board_probe(from_dir)
            if board is not None and not board_uses_shared_server(board):
                # ``bd dolt start`` refuses on an embedded board, and nothing
                # this process does changes that -- so the loop below would
                # repeat the same refusal forever, which reads to an operator
                # as "it will come up soon". Say what is missing once and stop
                # with a code a service manager can be told not to restart on.
                #
                # ``board is None`` means the lookup failed, not that the
                # board is embedded: a failed read must keep the retrying
                # behaviour, so only a board we actually read can land here.
                out("beads service: no board reads through the shared Dolt "
                    "server, so 'bd dolt start' cannot succeed (it refuses "
                    "on an embedded board)")
                out("beads service: run 'bd init --shared-server' for one "
                    "board first, then start this again")
                return BOOTSTRAP_REQUIRED_EXIT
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
