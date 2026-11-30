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
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from claude_launcher import request_context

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

#: How often a healthy supervisor looks for duplicate servers on its config
#: (:func:`sweep_duplicates`). A scan reads ``/proc``; every poll would be
#: affordable, but a duplicate is only ended after ``dolt_orphans.MIN_AGE``
#: anyway, so a few minutes more changes nothing.
SWEEP_SECONDS = 300.0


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
        if sys.platform == "win32":
            # No fcntl on Windows: lock the first byte. The lock lasts as long
            # as the descriptor stays open, like flock does.
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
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
    if sys.platform == "win32":
        # os.kill TERMINATES the process on Windows, so it cannot be a probe:
        # asked of the live Dolt server's pid it would kill the server.
        from .daemon_client import process_alive

        return bool(process_alive(pid))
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


#: What a board's two files can say about its storage mode, as one answer.
#: Three values rather than a bool because the two files can DISAGREE, and
#: that state has to survive the predicate: a board whose ``metadata.json``
#: says server but whose ``config.yaml`` does not switch is one bd will not
#: read through the server, and folding it into True would make the daemon
#: refuse to start over a server that board never uses (claunch-d4z32).
BOARD_EMBEDDED = "embedded"
BOARD_SERVER = "server"
BOARD_MODE_MISMATCH = "mismatch"


def _metadata_says_server(beads_dir: Path) -> Optional[bool]:
    """``metadata.json``'s answer, or ``None`` when it cannot answer.

    ``None`` is DIFFERENT from False: a missing or half-written file is a
    board that has not said anything yet, and a board that cannot describe
    itself must not be the reason a daemon refuses to start.
    """
    meta = Path(beads_dir) / "metadata.json"
    try:
        doc = json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    return doc.get("dolt_mode") == "server"


def _config_says_shared_server(beads_dir: Path) -> Optional[bool]:
    """``config.yaml``'s ``dolt.shared-server``, or ``None`` when absent.

    This is the file ``bd`` actually obeys: measured on 1.3.4, with
    ``metadata.json`` naming port 3391 and ``config.yaml`` carrying
    ``dolt.shared-server: true``, ``bd`` dials 3308 -- the yaml wins. So a
    board is only ON the shared server when this says so, whatever metadata
    records.

    Absent is ``None``, not False: an embedded board has no ``dolt:`` block
    at all, and so does a file that could not be parsed. The caller decides
    what to do with "cannot say" (see :func:`board_board_mode`).
    """
    config = Path(beads_dir) / "config.yaml"
    try:
        # Imported here: beads_service is imported by the CLI's help path,
        # and a YAML import at module scope would pay for it on every
        # `claunch beads --help`.
        import yaml
    except ImportError:  # pragma: no cover -- yaml ships with claunch
        return None
    try:
        # utf-8 explicitly: bd writes this file in utf-8 and its comments carry
        # non-ascii, while a Windows locale codec (cp949) cannot decode them --
        # a read that fails there reads as "no dolt block" and the board
        # answers MISMATCH.
        doc = yaml.safe_load(config.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    block = doc.get("dolt")
    if not isinstance(block, dict) or "shared-server" not in block:
        return None
    return block.get("shared-server") is True


#: Mode answers already computed, by board directory (claunch-pxir7.1).
#:
#: ``board_board_mode`` is asked once per session by the dashboard's queue
#: view (through ``Board.has_board`` -> ``BoardRef.exists``) and once per
#: ``br`` call by the shared-server gate (``daemon.beads._shared_server_board``);
#: every ask re-parsed ``config.yaml``. Measured on the live daemon, that YAML
#: parse was 1,442 s of 3,738 s of event-loop stall in 6.4 h.
#:
#: **Kept here, in this module, not on a ``Board``.** The gate and the CLI
#: call this function directly, so a cache on the daemon's board object would
#: leave both re-parsing -- and, worse, could answer the gate differently from
#: the queue view about the same directory.
#:
#: **Keyed on what the two files are now, not on time.** The key holds each
#: file's existence, ``st_mtime_ns`` and ``st_size``. A write that changes
#: either file changes the key, so the next ask re-reads -- including
#: ``bd config set dolt.shared-server ...``, which writes the yaml behind
#: claunch's back and is the case the gate cannot afford to answer stale
#: (a stale "not shared-server" skips ``drain.enter()``). Absence is part of
#: the key too, so a board that did not exist yet is re-read the moment
#: ``bd init`` writes its files. :func:`write_board_mode`, the one writer
#: claunch owns, also drops its entry outright, so a same-size rewrite inside
#: one mtime tick cannot hide behind the key.
_MODE_CACHE: Dict[str, Tuple[tuple, str]] = {}
_MODE_CACHE_LOCK = threading.Lock()
#: Entries kept before the cache is cleared and refilled. A daemon has a few
#: dozen boards; this bound only matters to a process that walks thousands of
#: temporary directories (the test suite).
_MODE_CACHE_MAX = 1024


def _stat_key(path: Path) -> Optional[tuple]:
    """``(mtime_ns, size)`` of ``path``, or ``None`` when it is not there."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _mode_key(beads_dir: Path) -> tuple:
    return (_stat_key(beads_dir / "config.yaml"),
            _stat_key(beads_dir / "metadata.json"))


def forget_board_mode(beads_dir: Optional[Path] = None) -> None:
    """Drop the cached mode of one board directory, or of every board."""
    with _MODE_CACHE_LOCK:
        if beads_dir is None:
            _MODE_CACHE.clear()
        else:
            _MODE_CACHE.pop(str(Path(beads_dir)), None)


def board_board_mode(beads_dir: Path) -> str:
    """Which storage mode this board is actually in: one of the three
    ``BOARD_*`` literals, cached on the two files' stat (see
    :data:`_MODE_CACHE`).

    **Both files, and a disagreement is its own answer.** Three measured
    facts make this necessary:

    * ``metadata.json``'s ``dolt_mode`` is what CLAUNCH reads today, and it
      cannot tell a ``--server --server-port 3391`` board from a
      ``--shared-server`` one -- both say ``"server"``.
    * ``config.yaml``'s ``dolt.shared-server`` is what BD obeys, and it
      OVERRIDES metadata's port.
    * Neither file updates the other. ``bd init --shared-server`` writes
      both, but ``bd config set dolt.shared-server true`` writes only the
      yaml, and a hand-run ``--server`` writes only the metadata.

    So a board can say "server" in one file and nothing in the other, and
    the honest answer for that board is ``BOARD_MODE_MISMATCH`` -- not
    "server", because bd would not read it through the server, and not
    "embedded", because claunch already believes otherwise.
    """
    beads_dir = Path(beads_dir)
    name = str(beads_dir)
    # Stat BEFORE reading: a write landing between the stat and the read is
    # stored under the older key, so the next ask sees a different key and
    # reads again. Stat after the read would let that write hide.
    key = _mode_key(beads_dir)
    with _MODE_CACHE_LOCK:
        hit = _MODE_CACHE.get(name)
    if hit is not None and hit[0] == key:
        return hit[1]
    mode = _read_board_mode(beads_dir)
    with _MODE_CACHE_LOCK:
        if len(_MODE_CACHE) >= _MODE_CACHE_MAX and name not in _MODE_CACHE:
            _MODE_CACHE.clear()
        _MODE_CACHE[name] = (key, mode)
    return mode


def _read_board_mode(beads_dir: Path) -> str:
    """:func:`board_board_mode` without the cache: read both files now."""
    in_metadata = _metadata_says_server(beads_dir)
    in_config = _config_says_shared_server(beads_dir)
    if in_metadata is None:
        # A board that cannot describe itself is embedded for every purpose
        # claunch has: it must never be the reason a daemon refuses to
        # start, and a half-written metadata.json is mid-creation, not
        # mid-migration. Reported as embedded even when the yaml asks for
        # the server -- such a board has no database claunch can name yet,
        # and the migration's own comparison reads the yaml separately.
        return BOARD_EMBEDDED
    if in_metadata and in_config is True:
        return BOARD_SERVER
    if in_metadata or in_config is True:
        # Exactly one file says server. Three measured ways to get here:
        # a `--server --server-port 3391` board (metadata only), a
        # `bd config set dolt.shared-server true` on an embedded board
        # (yaml only), and a half-migrated board. All three are boards whose
        # two files disagree about what bd will do, which is the state this
        # value exists to name rather than guess at.
        return BOARD_MODE_MISMATCH
    return BOARD_EMBEDDED


def write_board_mode(beads_dir: Path, *, shared_server: bool,
                     address: Optional[tuple] = None) -> None:
    """THE one place a board's storage mode is written. Both files, always.

    **Why one function.** The mode lives in two files that do not update
    each other: ``config.yaml``'s ``dolt.shared-server``, which is what ``bd``
    actually obeys, and ``metadata.json``'s ``dolt_mode``, which is the copy
    claunch reads. Every earlier writer touched one of them:

    * ``bd init --shared-server`` writes both (measured) -- but it is only
      available when creating a board;
    * ``bd config set dolt.shared-server true`` writes the yaml ALONE
      (measured: metadata untouched);
    * a hand-run ``bd init --server --server-port N`` writes metadata alone,
      and the resulting board reads as ``mismatch`` (claunch-d4z32).

    A board whose two files disagree is not a state to report and live with
    -- it is one bd and claunch answer differently about, so the invariant
    ("every board is on the shared server") cannot be checked on it. This
    function is therefore the only writer, and it writes both or neither.

    **Hierarchy, and it is bd's behaviour that decides it:** the yaml is the
    authority because bd follows it, and ``metadata.json`` is kept as its
    copy. Nothing here invents an address: shared-server mode has one, and
    ``SHARED_HOST``/``SHARED_PORT`` are it.

    Text, not ``bd config set``: that command opens the database first, so
    on a board whose server is down it exits 0 having written nothing
    (measured) -- exactly when a caller needs the write to land.
    """
    import re

    beads_dir = Path(beads_dir)
    config = beads_dir / "config.yaml"
    text = config.read_text(encoding="utf-8") if config.is_file() else ""
    if shared_server:
        if re.search(r"^dolt:\s*$", text, re.MULTILINE):
            text = re.sub(r"^    shared-server: (true|false)\s*\n", "", text,
                          flags=re.MULTILINE)
            text = re.sub(r"^(dolt:\s*\n)", r"\g<1>    shared-server: true\n",
                          text, count=1, flags=re.MULTILINE)
        else:
            text = text.rstrip("\n") + "\n\ndolt:\n    shared-server: true\n"
    else:
        text = re.sub(r"^dolt:\s*\n\s*shared-server: (true|false)\s*\n", "",
                      text, flags=re.MULTILINE)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(text, encoding="utf-8")

    meta = beads_dir / "metadata.json"
    try:
        doc = json.loads(meta.read_text())
    except (OSError, ValueError):
        doc = {}
    if not isinstance(doc, dict):
        doc = {}
    doc["dolt_mode"] = "server" if (shared_server or address) else "embedded"
    if shared_server or address:
        # ``address`` is TEST-ONLY: the isolated exercise needs a throwaway
        # port, and the yaml key cannot express one (see the docstring). It
        # never comes from an argv -- no operator path parses it.
        host, port = address if address else (SHARED_HOST, SHARED_PORT)
        doc["dolt_server_host"] = host
        doc["dolt_server_port"] = port
    else:
        doc.pop("dolt_server_host", None)
        doc.pop("dolt_server_port", None)
    meta.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    # The stat key would already differ in practice; dropping the entry makes
    # the writer's own next read independent of mtime resolution.
    forget_board_mode(beads_dir)


def board_uses_shared_server(beads_dir: Path) -> bool:
    """Whether one board's ``.beads/`` says it reads through a Dolt server.

    **Conservative over :func:`board_board_mode`**: a mismatch counts as
    True. The daemon's B rule asks this question to decide whether to refuse
    starting without a server, and refusing is the recoverable direction --
    the operator can start the supervisor. Reading boards through a
    stranger's server is not recoverable. A caller that needs to DISTINGUISH
    the mismatch (the migration's comparison step, the workspaces page's
    mode column) calls :func:`board_board_mode` instead.

    ``bd`` records the mode in ``metadata.json`` as ``"dolt_mode": "server"``
    and the request in ``config.yaml`` as ``dolt.shared-server: true``; this
    predicate is true only when the two agree. Before claunch-d4z32 it read
    metadata alone, which called every ``--server`` board a shared-server
    board -- and the boards the migration creates are exactly those.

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
    return board_board_mode(beads_dir) != BOARD_EMBEDDED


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


def startup_board_dirs() -> List[Path]:
    """The boards the daemon's startup refusal looks at: ``<ws>/.beads`` of
    every registered workspace.

    Only the workspaces this launcher knows about -- a board nobody registered
    is not one the daemon reads at startup. A registry read that fails is
    treated as "no boards": refusing to boot because a config file could not
    be parsed would turn a repairable setting into a daemon that cannot start
    to let anyone repair it.

    One function for two callers (claunch-0fnha): the daemon itself
    (``daemon.__main__._board_beads_dirs``) and the CLI that checks the same
    refusal before it spawns or stops one. Two enumerations would let the CLI
    refuse a start the daemon would allow, or wave through one it refuses.
    """
    try:
        from . import workspaces

        found = workspaces.list_all()
    except Exception:  # noqa: BLE001 - see the docstring
        return []
    return [Path(ws.path) / ".beads" for ws in found]


def board_beads_dirs() -> Optional[List[Path]]:
    """The ``.beads/`` directory of every registered workspace's board, or
    ``None`` when the registry cannot be read.

    ``None`` is a different answer from ``[]``. An empty list is "I looked and
    no board is registered", which says no registered board can be in server
    mode. A registry read that fails says nothing about the boards at all, so
    it must not turn into the bootstrap refusal -- the supervisor keeps its
    polling behaviour instead.

    **Do not reuse :func:`claude_launcher.daemon.__main__._board_beads_dirs`.**
    That one returns ``[]`` on a read failure, deliberately: refusing to boot
    because a config file could not be parsed would turn a repairable setting
    into a daemon nobody can start to repair it. ``[]`` is right for the
    daemon (never refuse to boot) and wrong for the supervisor (never refuse
    on unknown) -- injecting it here would read a broken registry as "no
    shared-server board exists" and refuse the bootstrap. The daemon's
    function is left exactly as it is for the same reason.

    ``workspace_ref`` is used rather than ``<ws>/.beads`` so a board moved by
    ``beads.boards.<name>`` is enumerated where it actually lives -- the same
    override :func:`board_of` has to honour. Any failure of that lookup makes
    the whole enumeration unknown, because a partial list would answer "no
    server board" for a board we simply did not manage to read.
    """
    try:
        from . import beads_db, workspaces

        return [Path(beads_db.workspace_ref(ws).db_path).parent
                for ws in workspaces.list_all()]
    except Exception:  # noqa: BLE001 - a read failure means "unknown"
        return None


def shared_server_boards(from_dir: Path, *,
                         enumerator: Callable[[], Optional[Iterable[Path]]] = None,
                         board_probe: Callable[[Path], Optional[Path]] = None
                         ) -> Optional[List[Path]]:
    """The boards that read through the shared server, or ``None`` for
    *unknown*.

    **The question is the machine's, not one board's.** There is one Dolt
    server on a machine (port 3308, from ``~/.beads/shared-server``), and
    every board is a database inside it. ``bd dolt start`` started from ANY
    shared-server board brings up that same machine-wide server; ``cwd``
    decides which board's config ``bd`` reads, never whether the server is
    machine-wide. So the bootstrap question is "does any board on this
    machine read through the shared server?", and a guard that asked about
    the one board ``from_dir`` names was wrong in both directions -- it
    refused while another board's bootstrap was already done, and it looked
    at no board at all when ``from_dir`` happened to be the only server one.

    **``--from`` is a hint, not the criterion.** A workspace nobody
    registered still has a board, and :func:`board_of` is what finds it, so
    the candidate set is the registry's boards **plus** that one. Dropping
    the registry read entirely would put back the old ``--from``-only
    question; dropping ``board_of`` would refuse a machine whose only server
    board is unregistered.

    ``None`` is a third answer and is not ``[]``. An empty list means "I
    looked, and no board reads through the server", which is the bootstrap
    refusal. ``None`` means the registry could not be read, which says nothing
    about the boards and must keep the retrying behaviour -- the same
    ``None``-is-not-``[]`` distinction :func:`board_beads_dirs` carries, and
    the reason the daemon's ``_board_beads_dirs`` must not be injected here.

    Both probes are injected so a test never touches the real registry.
    """
    enumerator = enumerator or board_beads_dirs
    board_probe = board_probe or board_of
    listed = enumerator()
    if listed is None:
        return None
    found: List[Path] = []
    for board in listed:
        if board_uses_shared_server(board):
            found.append(Path(board))
    hinted = board_probe(from_dir)
    if hinted is not None and board_uses_shared_server(hinted):
        if not any(_same_dir(hinted, b) for b in found):
            found.append(Path(hinted))
    return found


def _same_dir(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(str(a), str(b))
    except OSError:
        return os.path.normcase(os.path.abspath(str(a))) == \
            os.path.normcase(os.path.abspath(str(b)))


def start_board(from_dir: Path, boards: List[Path], *,
                board_probe: Callable[[Path], Optional[Path]] = None
                ) -> Path:
    """Which of several server-mode boards ``bd dolt start`` runs in.

    Any of them brings up the same machine-wide server, so this rule only has
    to be **deterministic** -- the log line names one board and the same
    machine picks the same one twice. ``--from`` wins when it is itself in
    server mode: the operator pointed at it, so that is the board they meant
    when they read the log. Otherwise the registry's order decides.

    ``from_dir`` need not be a board root: ``bd`` resolves the board by
    walking up, so the hint's board directory is what is returned when it is
    the one that matched.
    """
    board_probe = board_probe or board_of
    hinted = board_probe(from_dir)
    if hinted is not None:
        for board in boards:
            if _same_dir(Path(hinted), Path(board)):
                return Path(board)
    return Path(boards[0])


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
      (``cli_cflow``, ``cli_report``).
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
              stop_when_bootstrap_missing: bool = True,
              out: Callable[[str], None] = None,
              port_probe: Callable[[], bool] = None,
              pid_alive: Callable[[], bool] = None,
              starter: Callable[[Path], subprocess.CompletedProcess] = None,
              board_probe: Callable[[Path], Optional[Path]] = None,
              enumerator: Callable[[], Optional[Iterable[Path]]] = None,
              wait: Callable[[float], None] = None,
              sweeper: Callable[[], List[str]] = None,
              clock: Callable[[], float] = None
              ) -> int:
    """Keep the shared server answering. Returns an exit code.

    ``once`` makes one pass and returns -- for a unit test, or for a timer
    that wants "make sure it is up" rather than a resident process.

    The decision comes from ``shared_server_verdict`` and nowhere else, so a
    caller reading this log line and a caller reading the function get the
    same three cases.

    **A start that cannot succeed is not retried while somebody is
    watching.** ``bd dolt start`` refuses, deterministically, on a machine
    with no server-mode board ("not supported in embedded mode (no Dolt
    server)"): the same input gets the same answer forever, so a polling loop
    turns it into a silent infinite retry that looks like "it will come up
    soon". Measured 2026-11-20: the line repeated every poll for 5m49s with
    no exit code and no warning.

    ``stop_when_bootstrap_missing`` says what to do about that, and the two
    modes differ for a reason. In the **foreground** the operator is looking
    at this terminal, so stopping with :data:`BOOTSTRAP_REQUIRED_EXIT` and the
    instruction is the answer they need -- there is a person to read it. A
    **detached** supervisor has nobody watching and nothing that would start
    it again, so exiting with 5 means the machine quietly has no supervisor
    even after somebody finally runs ``bd init --shared-server``. It says the
    bootstrap sentence **once** and keeps polling instead; saying it every
    poll was the original defect, not polling itself.

    **It asks about the machine, not one board.** There is one Dolt server
    per machine (port 3308, ``~/.beads/shared-server``) and one database per
    board inside it, so ``bd dolt start`` from any shared-server board starts
    that same server. See :func:`shared_server_boards` for why the guard that
    asked about the one board ``from_dir`` names was wrong in both
    directions.

    ``enumerator`` and ``board_probe`` answer ``None`` for *unknown* rather
    than *nothing*: a caller whose lookup failed must not turn a failed read
    into a refusal, so it keeps the retrying behaviour. With no server-mode
    board at all the starter is **not called** (we already know the answer it
    would give; calling it only adds "bd said no" noise to the log).

    **Duplicates on its own config are ended** (claunch-ox16a). While the
    verdict is OK, every :data:`SWEEP_SECONDS` it runs ``sweeper``
    (:func:`run` passes :func:`sweep_duplicates`; the default ``None`` does
    not sweep, so a test never scans the machine's processes), which ends
    ``dolt sql-server`` processes on the shared config that
    ``dolt-server.pid`` does not name. A line the sweep has already said is
    not said again on the next sweep.
    """
    out = out or (lambda line: print(line, flush=True))
    port_probe = port_probe or port_open
    pid_alive = pid_alive or shared_pid_alive
    starter = starter or start_server
    board_probe = board_probe or board_of
    enumerator = enumerator or board_beads_dirs
    wait = wait or time.sleep
    clock = clock or time.monotonic
    bootstrap_said = False
    next_sweep = None
    swept_lines: List[str] = []
    while True:
        verdict = shared_server_verdict(port_probe=port_probe,
                                        pid_alive=pid_alive)
        if verdict in (OK, FOREIGN_OWNER):
            out(f"beads service: shared server answering on "
                f"{SHARED_HOST}:{SHARED_PORT}")
            if (sweeper is not None and verdict == OK
                    and (next_sweep is None or clock() >= next_sweep)):
                next_sweep = clock() + SWEEP_SECONDS
                try:
                    lines = list(sweeper())
                except Exception as exc:            # noqa: BLE001
                    lines = [f"beads service: duplicate sweep failed: {exc}"]
                for line in lines:
                    if line not in swept_lines:
                        out(line)
                swept_lines = lines
            if verdict == FOREIGN_OWNER:
                # The port answers but bd's recorded pid is not running, so
                # whatever holds 3308 is not the shared server. Starting over
                # it is impossible (the bind would fail) and pretending it is
                # ours would hide another program squatting the board's port.
                out(f"beads service: WARNING {SHARED_HOST}:{SHARED_PORT} "
                    f"answers but {shared_dir() / 'dolt-server.pid'} names no "
                    f"live process; another program may own this port")
        else:
            boards = shared_server_boards(from_dir, enumerator=enumerator,
                                          board_probe=board_probe)
            if boards is not None and not boards:
                # ``bd dolt start`` refuses when no board reads through the
                # server, and nothing this process does changes that -- so
                # retrying it forever reads to an operator as "it will come up
                # soon". Say what is missing ONCE and then follow the mode:
                # stop for a foreground operator, keep polling when detached.
                #
                # ``boards is None`` means a lookup failed, not that there is
                # no server board: a failed read must keep the retrying
                # behaviour, so only a registry we actually read can land here.
                if not bootstrap_said:
                    out("beads service: no board reads through the shared Dolt "
                        "server, so 'bd dolt start' cannot succeed (it refuses "
                        "on an embedded board)")
                    out("beads service: run 'bd init --shared-server' for one "
                        "board first, then start this again")
                    bootstrap_said = True
                if stop_when_bootstrap_missing:
                    return BOOTSTRAP_REQUIRED_EXIT
                if once:
                    return 0
                wait(poll)
                continue
            target = from_dir
            if boards:
                target = start_board(from_dir, boards, board_probe=board_probe)
            out(f"beads service: starting the shared server "
                f"(from {target})")
            try:
                done = starter(target)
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
        wait(poll)


def sweep_duplicates(*, min_age: Optional[float] = None) -> List[str]:
    """End duplicate servers on the shared config; return log lines.

    A duplicate is a ``dolt sql-server`` whose ``--config`` is this machine's
    shared config while ``dolt-server.pid`` names another live server on it
    (``dolt_orphans.DUPLICATE``). bd's lock allows one per config in one
    mount namespace, so a second one was started where bd could not see the
    first -- on 2026-11-21, 19 of them came from probe scripts that ran
    ``bd init --shared-server`` under ``unshare --mount`` with a tmpfs over
    ``~/.beads`` (claunch-ox16a). They are not the board's server and nothing
    else ends them.

    The other orphan kinds (config or data directory deleted) are reported,
    not ended: they are not on this supervisor's config, and
    ``claunch beads dolt-orphans --kill`` is the operator's command for them.
    """
    from . import dolt_orphans

    kwargs = {} if min_age is None else {"min_age": min_age}
    found = dolt_orphans.scan(shared_dir(), **kwargs)
    dups = [o for o in found if o.kind == dolt_orphans.DUPLICATE]
    others = [o for o in found if o.kind != dolt_orphans.DUPLICATE]
    lines = []
    if dups:
        ended = dolt_orphans.terminate(dups)
        lines.append(
            f"beads service: ended {len(ended)} duplicate dolt sql-server "
            f"process(es) on {shared_dir() / dolt_orphans.CONFIG_NAME} that "
            f"{shared_dir() / dolt_orphans.PID_NAME} does not name: "
            f"{' '.join(str(p) for p in ended)}")
    if others:
        lines.append(
            f"beads service: {len(others)} orphaned dolt/bd process(es) whose "
            f"config or data directory is gone: "
            f"{' '.join(str(o.pid) for o in others)}; "
            f"'claunch beads dolt-orphans --kill' ends them")
    return lines


#: How often :func:`detach` looks for the child's pid while it comes up.
#: Short, because a supervisor that took the lock is ready almost immediately
#: and the parent is a command the operator is waiting on.
DETACH_POLL = 0.1

#: How long :func:`detach` waits for the child to take the lock and record
#: its pid before calling it a failure. Generous next to the work it covers
#: (an interpreter start plus one flock), and short enough that a broken
#: start does not hang the operator's command.
DETACH_WAIT = 5.0


def _detach_argv(args: argparse.Namespace, from_dir: Path) -> list:
    """The command a detached supervisor runs: this program, attached (so it
    does not detach again), with the same board and poll interval.

    ``--foreground`` is passed WITHOUT ``--once`` so the child is the resident
    loop, and with ``--keep-polling`` because the child is not the thing a
    person is watching: the parent returned the terminal already. Without that
    flag a detached child would inherit the foreground bootstrap behaviour and
    die with exit 5 the first time the bootstrap was missing -- the exact
    silent death this issue removes.
    """
    return [sys.executable, "-m", "claude_launcher.cli", "beads", "service",
            "--foreground", "--keep-polling", "--from", str(from_dir),
            "--poll", str(args.poll)]


def detach(from_dir: Path, args: argparse.Namespace, *,
           out: Callable[[str], None] = None,
           spawn: Callable[..., object] = None,
           lock_held: Callable[[], bool] = None,
           pid_alive: Callable[[int], bool] = None,
           wait: Callable[[float], None] = None,
           spawn_wait: float = DETACH_WAIT,
           ) -> int:
    """Start a detached supervisor and return once it holds the lock.

    **The lock is taken by the CHILD, never here.** A parent that called
    :func:`acquire_singleton` first would hold it while the child started, and
    the child would die with :class:`AlreadyRunning` -- the exact failure this
    ordering avoids. So the parent checks whether *somebody else* already holds
    the lock (``lock_held``), and if nobody does it spawns a child that takes
    the lock itself on the way up.

    **It does not report success it did not observe.** A child that died
    immediately would still leave ``Popen`` returning happily, so the return
    value only becomes 0 once ``pid_path()`` names a live process. If nothing
    appears within ``spawn_wait`` seconds the child is reported as not having
    come up, and the exit code is non-zero -- a supervisor the operator thinks
    is running but is not is the one outcome worse than a refusal.

    The wait is counted in **polls**, not read off a clock: ``spawn_wait`` is
    divided by the poll interval, so an injected ``wait`` that returns
    instantly still walks the loop a bounded number of times. A test can then
    exercise both the "child came up" and "child never came up" branches
    without sleeping.
    """
    out = out or (lambda line: print(line, flush=True))
    spawn = spawn or _popen_detached
    lock_held = lock_held or _somebody_holds_the_lock
    pid_alive = pid_alive or _pid_is_alive
    wait = wait or time.sleep
    if lock_held():
        # AlreadyRunning before any process exists: the task's requirement is
        # that a second invocation creates none.
        print(f"claunch beads service: another 'claunch beads service' holds "
              f"{lock_path()}", file=sys.stderr)
        return 1
    log = log_path()
    # A pid file left by an earlier supervisor names a pid that may since have
    # been reused by an unrelated process -- reading it back would report a
    # success nobody observed. Removing it before the spawn keeps "pid_path()
    # exists" meaning "the child we are about to start wrote it".
    #
    # **Only a DEAD pid is stale, and only a dead one may be removed.** The
    # lock check above does not exclude a second parent: two invocations can
    # both see nobody holding the lock before either child has taken it, and
    # then the loser's unlink would delete the pid file the winner's child has
    # just written -- leaving a live supervisor with no pid file
    # (claunch-xo0bq). A pid that is alive is either that winner's child or a
    # process that merely reused the number; neither may be deleted here. A
    # dead pid cannot be a supervisor that is running, so removing it is what
    # the stale-file cleanup was for.
    stale = _recorded_pid()
    if stale is not None and not pid_alive(stale):
        try:
            pid_path().unlink()
        except OSError:
            pass
    try:
        child = spawn(_detach_argv(args, from_dir), log)
    except OSError as exc:
        print(f"claunch beads service: could not start the supervisor: {exc}",
              file=sys.stderr)
        return 1
    attempts = max(1, int(spawn_wait / DETACH_POLL) + 1)
    for _ in range(attempts):
        pid = _recorded_pid()
        if pid is not None and pid_alive(pid):
            out(f"beads service: detached (pid {pid}); log: {log}")
            return 0
        wait(DETACH_POLL)
    code = getattr(child, "returncode", None)
    detail = "" if code is None else f" (exit {code})"
    print(f"claunch beads service: the detached supervisor did not come up "
          f"within {spawn_wait:.0f}s{detail}; see {log}", file=sys.stderr)
    return 1


def _popen_detached(argv: list, log: Path):
    """``Popen`` the supervisor in its own session, logging to ``log``.

    The same shape the daemon uses (``daemon_client.spawn_daemon``):
    ``start_new_session`` for ``setsid`` so closing the terminal does not take
    it down, stdin from ``/dev/null`` so a read cannot block it, and both
    streams appended to one file so the operator has one path to read.
    """
    log.parent.mkdir(parents=True, exist_ok=True)
    kwargs = {}
    if sys.platform == "win32":
        CREATE_NO_WINDOW = 0x08000000
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        kwargs["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    with open(log, "ab") as handle:
        return subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=handle,
            close_fds=True,
            **kwargs,
        )


def _somebody_holds_the_lock() -> bool:
    """Whether a live supervisor already holds the lock.

    Asked by taking the lock and letting go again: ``acquire_singleton`` is
    non-blocking and raises :class:`AlreadyRunning` when another process has
    it. Releasing immediately is safe -- the child has not been spawned yet, so
    nothing can race into the gap and the fine-grained ordering is the child's
    own ``acquire_singleton`` on the way up.
    """
    try:
        fd = acquire_singleton()
    except AlreadyRunning:
        return True
    os.close(fd)
    return False


def _recorded_pid() -> Optional[int]:
    try:
        return int(pid_path().read_text().strip())
    except (OSError, ValueError):
        return None


def _pid_is_alive(pid: int) -> bool:
    if sys.platform == "win32":
        # Not os.kill(pid, 0) (claunch-r59y7). On Windows signal 0 is
        # CTRL_C_EVENT, so that call is not a query: it failed on a live
        # supervisor started in its own process group, which made detach()
        # report "did not come up within 5s" for a supervisor that was running
        # (2026-11-25 11:47, pid 62048), and made the stale-pid cleanup above
        # delete a live supervisor's pid file.
        from .daemon_client import process_alive

        return bool(process_alive(pid))
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


#: How long :func:`ensure_supervisor` waits for the supervisor it started to
#: record a live pid. Longer than :data:`DETACH_WAIT`: the board-creation
#: paths run from a daemon and from session shells, where an interpreter
#: start on Windows has been measured past 5s, and a false "did not come up"
#: here refuses a board instead of only printing a line.
ENSURE_WAIT = 30.0


def ensure_supervisor(from_dir: Path, *,
                      out: Callable[[str], None] = None,
                      lock_held: Callable[[], bool] = None,
                      detacher: Callable[..., int] = None,
                      ) -> Optional[str]:
    """Make sure a ``claunch beads service`` supervisor is running before a
    shared-server board is created. Returns ``None`` when one is running (or
    was just started), or the sentence saying why none could be started.

    A board made by ``bd init --shared-server`` reads through the one Dolt
    server on 3308, and ``bd init`` starts that server itself -- but nothing
    watches it. On 2026-11-25 a board was switched at 01:59 with no
    supervisor running, the server ``bd init`` had started died after 02:10
    (cause unknown), and nothing noticed until the next daemon start refused
    with exit 4 (claunch-r59y7).

    So the creation paths call this first. Two outcomes:

    * **auto-start**: nobody holds the supervisor lock, so a detached
      supervisor is started from ``from_dir`` (:func:`detach`). It needs no
      server-mode board yet: the detached child keeps polling
      (``--keep-polling``) and starts the server once the board exists.
    * **block**: the started supervisor did not record a live pid within
      :data:`ENSURE_WAIT`. The caller refuses to create the board, with this
      sentence, rather than make one nothing will keep reachable.
    """
    lock_held = lock_held or _somebody_holds_the_lock
    detacher = detacher or detach
    if lock_held():
        return None
    out = out or (lambda line: print(line, file=sys.stderr, flush=True))
    out(f"beads service: no supervisor holds {lock_path()}; starting one "
        f"(from {from_dir}) before the shared-server board is created")
    args = argparse.Namespace(poll=POLL_SECONDS)
    code = detacher(Path(from_dir), args, out=out, spawn_wait=ENSURE_WAIT)
    if code == 0:
        return None
    # detach() also answers 1 when another invocation won the race and its
    # child holds the lock now. Asked through the pid file, not the lock: a
    # probe that takes the lock while a child is coming up makes that child
    # die with AlreadyRunning (see _somebody_holds_the_lock).
    pid = _recorded_pid()
    if pid is not None and _pid_is_alive(pid):
        return None
    return (f"no 'claunch beads service' supervisor is running and the one "
            f"started now did not come up within {ENSURE_WAIT:.0f}s (see "
            f"{log_path()}); a shared-server board needs it to keep "
            f"{SHARED_HOST}:{SHARED_PORT} answering. Start it with "
            f"'claunch beads service --from {from_dir}' and try again")


def run(args: argparse.Namespace, *,
        wait: Callable[[float], None] = None) -> int:
    """The CLI entry point; ``wait`` is a test seam, not a user option.

    ``wait`` is threaded to :func:`supervise` so a test can drive the resident
    loop without sleeping through it. Without it a test that reaches the poll
    can only HANG -- neither red nor green -- and a mutation that removes an
    early return turns into an unreadable timeout instead of a failure. It is
    keyword-only and defaults to ``None`` (real ``time.sleep`` internally) so
    the CLI path is unchanged.
    """
    from_dir = Path(args.from_dir or request_context.cwd()).expanduser().resolve()
    # Before anything is started: a bad --from must not leave a supervisor
    # behind in a directory that does not exist.
    if not from_dir.is_dir():
        print(f"claunch beads service: not a directory: {from_dir}",
              file=sys.stderr)
        return 2
    foreground = getattr(args, "foreground", False)
    if not foreground and not args.once:
        return detach(from_dir, args)
    keep_polling = getattr(args, "keep_polling", False)
    try:
        fd = acquire_singleton()
    except AlreadyRunning as exc:
        print(f"claunch beads service: {exc}", file=sys.stderr)
        return 1
    pid_path().write_text(f"{os.getpid()}\n")
    try:
        return supervise(from_dir, poll=args.poll, once=args.once,
                         # A foreground operator is looking at this terminal,
                         # so stopping with the code and the instruction is
                         # what they need; a detached child has nobody to read
                         # it, and says the sentence once instead (see
                         # supervise). ``--keep-polling`` is how detach's child
                         # asks for that behaviour while still being attached.
                         #
                         # ``once`` is NOT the same question as ``foreground``:
                         # it asks "one pass or many", not "is a person
                         # reading". A single pass that cannot succeed has
                         # nothing to retry, and returning 0 from it tells a
                         # timer "the server is up" when the bootstrap is
                         # missing and it never will be -- so it keeps the
                         # exit code it had before this mode split.
                         stop_when_bootstrap_missing=(
                             args.once
                             or (foreground and not keep_polling)),
                         sweeper=sweep_duplicates,
                         wait=wait)
    except KeyboardInterrupt:
        return 0
    finally:
        os.close(fd)


SERVICE_DESCRIPTION = (
    "Supervise the machine-wide shared Dolt server: the one server every "
    "claunch daemon on this box reads boards through. It detaches itself into "
    "its own session (setsid) so it outlives the terminal that started it, "
    "prints the log path, and returns; --foreground keeps it attached for "
    "debugging. Exactly one may run, enforced with a lock. It never moves a "
    "board -- a board uses the shared server only after "
    "'bd init --shared-server' has been run for it."
)


def add_arguments(p) -> None:
    p.add_argument(
        "--from", dest="from_dir", default=None, metavar="DIR",
        help=("where to look for a board that uses the shared server; it is "
              "the discovery hint and the board 'bd dolt start' runs in when "
              "it is itself in server mode (default: the current directory)"),
    )
    p.add_argument(
        "--poll", type=float, default=POLL_SECONDS, metavar="SECONDS",
        help=f"how often to check the server (default: {POLL_SECONDS:.0f})",
    )
    p.add_argument(
        "--once", action="store_true",
        help="check once, start if needed, and exit (never detaches)",
    )
    p.add_argument(
        "--foreground", action="store_true",
        help="stay attached to this terminal instead of detaching (for "
             "debugging; stops with exit "
             f"{BOOTSTRAP_REQUIRED_EXIT} when the bootstrap is missing)",
    )
    p.add_argument(
        "--keep-polling", dest="keep_polling", action="store_true",
        help="internal: stay attached but keep polling when the bootstrap is "
             "missing (what a detached supervisor's child runs with)",
    )
