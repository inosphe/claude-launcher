"""Find the ``dolt sql-server`` and ``bd db-proxy-child`` processes nothing owns (claunch-ox16a).

``bd`` starts its Dolt server detached: once ``bd`` exits, the server's parent
is init (or this machine's subreaper, pid 276). A script that started one and
never ran ``bd dolt stop`` leaves it running for as long as the machine runs.
On 2026-11-30 the operator ended 32 such processes, 5-10 days old. They came
from hand-written probe scripts, not from claunch:

* 19 had the real shared config in their argv
  (``~/.beads/shared-server/dolt-server-config.yaml``) although the real server
  (the pid in ``dolt-server.pid``) was running. The probes that match their
  start times ran ``unshare -r --mount``, mounted a tmpfs over ``~/.beads``,
  kept ``HOME`` and ran ``bd init --shared-server``. Inside that mount
  namespace bd's lock, pid file and config are on the tmpfs, so bd starts a
  server of its own whose argv spells the real path. Reproduced in a scratch
  ``HOME``: the server outlives the script and its config is not visible from
  outside the namespace.
* 9 servers and 2 proxy children had configs or roots in session scratch
  directories, most of which had been deleted.

What this module calls an orphan, and only that:

``duplicate``
    a ``dolt sql-server`` whose ``--config`` is the shared config of
    ``shared_dir`` while ``dolt-server.pid`` names a different, live server on
    the same config. bd's own lock allows one server per config in one mount
    namespace, so the second one is not the board's server. When the pid file
    does not name a live server on that config, nothing is reported: which one
    is the board's cannot be told.
``config_gone``
    a ``dolt sql-server`` whose ``--config`` file, or a ``bd db-proxy-child``
    whose ``--root`` directory, does not exist. Nothing can restart or stop it
    through bd any more.
``cwd_gone``
    a ``dolt sql-server`` with no ``--config`` whose working directory (its
    data directory) has been deleted.

Existence is checked from this process's mount namespace. Every rule also
requires a minimum age (:data:`MIN_AGE`), so a probe that is running right
now, or a server bd is restarting, is not touched. Processes of other users
are skipped. Without ``/proc`` (Windows) nothing is found.

The module reads ``/proc`` only; ``proc_root`` is a parameter so tests can
hand it a fake tree.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

CONFIG_NAME = "dolt-server-config.yaml"
PID_NAME = "dolt-server.pid"

DUPLICATE = "duplicate"
CONFIG_GONE = "config_gone"
CWD_GONE = "cwd_gone"

#: A process younger than this is never reported. The probes behind
#: claunch-ox16a ran for seconds to minutes; an hour leaves a long probe or a
#: bd restart alone and still ends an orphan the same day.
MIN_AGE = 3600.0

#: Seconds between SIGTERM and SIGKILL in :func:`terminate`.
GRACE = 5.0

#: Program names (argv[0] basename) that count as Dolt and as bd.
DOLT_PROGRAMS = ("dolt",)
BD_PROGRAMS = ("bd",)


@dataclass(frozen=True)
class Orphan:
    pid: int
    kind: str
    age: float
    start: int
    argv: Tuple[str, ...]
    session: str = ""

    def as_dict(self) -> dict:
        d = asdict(self)
        d["argv"] = list(self.argv)
        d["age"] = round(self.age, 1)
        return d


def _read(path: Path) -> Optional[bytes]:
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def _argv(proc: Path, pid: int) -> Tuple[str, ...]:
    data = _read(proc / str(pid) / "cmdline") or b""
    return tuple(a.decode("utf-8", "replace") for a in data.split(b"\0") if a)


def _start(proc: Path, pid: int) -> Optional[int]:
    """Field 22 of ``/proc/<pid>/stat``: start time in clock ticks since boot."""
    data = _read(proc / str(pid) / "stat")
    if not data:
        return None
    try:
        rest = data.decode("utf-8", "replace").rsplit(")", 1)[1].split()
        if rest[0] == "Z":
            return None
        return int(rest[19])
    except (IndexError, ValueError):
        return None


def _uid(proc: Path, pid: int) -> Optional[int]:
    data = _read(proc / str(pid) / "status")
    if not data:
        return None
    for line in data.decode("utf-8", "replace").splitlines():
        if line.startswith("Uid:"):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


def _session(proc: Path, pid: int) -> str:
    """``CLAUNCH_SESSION`` from the process's environment, when readable."""
    data = _read(proc / str(pid) / "environ") or b""
    for item in data.split(b"\0"):
        if item.startswith(b"CLAUNCH_SESSION="):
            return item.split(b"=", 1)[1].decode("utf-8", "replace")
    return ""


def _uptime(proc: Path) -> Optional[float]:
    data = _read(proc / "uptime")
    try:
        return float(data.split()[0]) if data else None
    except (IndexError, ValueError):
        return None


def _ticks() -> int:
    try:
        return int(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, ValueError, OSError):
        return 100


def _option(argv: Sequence[str], name: str) -> Optional[str]:
    """The value of ``name`` in ``argv`` (``--x v`` or ``--x=v``), else None."""
    for i, arg in enumerate(argv):
        if arg == name and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith(name + "="):
            return arg.split("=", 1)[1]
    return None


def _program(argv: Sequence[str]) -> str:
    return os.path.basename(argv[0]) if argv else ""


def is_server(argv: Sequence[str], programs: Iterable[str] = DOLT_PROGRAMS) -> bool:
    return _program(argv) in tuple(programs) and "sql-server" in argv


def is_proxy_child(argv: Sequence[str], programs: Iterable[str] = BD_PROGRAMS) -> bool:
    return (_program(argv) in tuple(programs) and len(argv) > 1
            and argv[1] == "db-proxy-child")


def _same_config(path: Optional[str], configs: set) -> bool:
    return bool(path) and (path in configs or os.path.realpath(path) in configs)


def _canonical_pid(shared_dir: Path) -> Optional[int]:
    try:
        return int((shared_dir / PID_NAME).read_text().strip())
    except (OSError, ValueError):
        return None


def scan(shared_dir: Path, *, proc_root: Path = Path("/proc"),
         min_age: float = MIN_AGE,
         dolt_programs: Iterable[str] = DOLT_PROGRAMS,
         bd_programs: Iterable[str] = BD_PROGRAMS,
         exists: Callable[[str], bool] = os.path.exists,
         uid: Optional[int] = None) -> List[Orphan]:
    """The orphans on this machine, by the rules in the module docstring."""
    proc = Path(proc_root)
    if not proc.is_dir():
        return []
    uptime = _uptime(proc)
    if uptime is None:
        return []
    hz = _ticks()
    me = os.getuid() if uid is None and hasattr(os, "getuid") else uid
    shared_dir = Path(shared_dir)
    raw = str(shared_dir / CONFIG_NAME)
    configs = {raw, os.path.realpath(raw)}
    canonical = _canonical_pid(shared_dir)
    canonical_ok = (canonical is not None
                    and _start(proc, canonical) is not None
                    and is_server(_argv(proc, canonical), dolt_programs)
                    and _same_config(_option(_argv(proc, canonical), "--config"),
                                     configs))
    found: List[Orphan] = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        argv = _argv(proc, pid)
        kind = None
        if is_server(argv, dolt_programs):
            cfg = _option(argv, "--config")
            if cfg is not None:
                if _same_config(cfg, configs):
                    if pid != canonical and canonical_ok:
                        kind = DUPLICATE
                elif os.path.isabs(cfg) and not exists(cfg):
                    kind = CONFIG_GONE
            else:
                try:
                    cwd = os.readlink(proc / str(pid) / "cwd")
                except OSError:
                    cwd = ""
                if cwd.endswith(" (deleted)"):
                    kind = CWD_GONE
        elif is_proxy_child(argv, bd_programs):
            root = _option(argv, "--root")
            if root and os.path.isabs(root) and not exists(root):
                kind = CONFIG_GONE
        if kind is None:
            continue
        if me is not None and _uid(proc, pid) != me:
            continue
        start = _start(proc, pid)
        if start is None:
            continue
        age = uptime - start / hz
        if age < min_age:
            continue
        found.append(Orphan(pid=pid, kind=kind, age=age, start=start,
                            argv=argv, session=_session(proc, pid)))
    return sorted(found, key=lambda o: o.pid)


def terminate(orphans: Iterable[Orphan], *, proc_root: Path = Path("/proc"),
              grace: float = GRACE,
              kill: Callable[[int, int], None] = os.kill,
              sleep: Callable[[float], None] = time.sleep) -> List[int]:
    """SIGTERM each orphan, SIGKILL what is left after ``grace``.

    Before each signal the process is read again: a pid whose start time or
    argv changed since the scan is a different process and is not signalled.
    Returns the pids that were signalled.
    """
    proc = Path(proc_root)

    def same(o: Orphan) -> bool:
        return _start(proc, o.pid) == o.start and _argv(proc, o.pid) == o.argv

    sent = []
    for o in orphans:
        if not same(o):
            continue
        try:
            kill(o.pid, signal.SIGTERM)
        except OSError:
            continue
        sent.append(o)
    deadline = time.monotonic() + grace
    pending = list(sent)
    while pending and time.monotonic() < deadline:
        pending = [o for o in pending if same(o)]
        if pending:
            sleep(0.1)
    hard = getattr(signal, "SIGKILL", signal.SIGTERM)
    for o in pending:
        if same(o):
            try:
                kill(o.pid, hard)
            except OSError:
                pass
    return [o.pid for o in sent]


def shared_dir() -> Path:
    from . import beads_service
    return beads_service.shared_dir()


DESCRIPTION = (
    "List dolt sql-server and bd db-proxy-child processes that nothing owns: "
    "a second server on the shared config that dolt-server.pid does not name "
    "(duplicate), and servers or proxy children whose config, root or data "
    "directory has been deleted (config_gone, cwd_gone). Only processes older "
    "than --min-age are listed. --kill ends them (SIGTERM, then SIGKILL)."
)


def command(args: List[str], *, out=None) -> int:
    """``claunch beads dolt-orphans [--kill] [--min-age S] [--json]``."""
    out = out or (lambda line: print(line, flush=True))
    parser = argparse.ArgumentParser(prog="claunch beads dolt-orphans",
                                     description=DESCRIPTION)
    parser.add_argument("--kill", action="store_true",
                        help="end the listed processes")
    parser.add_argument("--min-age", dest="min_age", type=float,
                        default=MIN_AGE, metavar="SECONDS",
                        help=f"skip processes younger than this "
                             f"(default: {MIN_AGE:.0f})")
    parser.add_argument("--json", action="store_true", help="answer in JSON")
    try:
        ns = parser.parse_args(args)
    except SystemExit as exc:
        return int(exc.code or 0)
    found = scan(shared_dir(), min_age=ns.min_age)
    ended = terminate(found) if ns.kill and found else []
    if ns.json:
        out(json.dumps({"orphans": [o.as_dict() for o in found],
                        "ended": ended}, ensure_ascii=False))
        return 0
    if not found:
        out("no orphaned dolt/bd processes")
        return 0
    for o in found:
        who = f" session={o.session}" if o.session else ""
        out(f"{o.pid}\t{o.kind}\tage={o.age / 3600:.1f}h{who}\t{' '.join(o.argv)}")
    if ns.kill:
        out(f"ended {len(ended)} of {len(found)}")
    else:
        out("run with --kill to end them")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(command(sys.argv[1:]))
