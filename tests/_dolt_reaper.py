"""Tie a test's isolated ``dolt sql-server`` to the pytest process (claunch-7qowo).

``bd`` starts the shared server detached: once ``bd`` exits, the server is a
child of init, not of pytest. A fixture that kills it at teardown therefore
only works when the teardown runs. It does not run when the pytest worker is
SIGKILLed (a cancelled test window, the memory guard, a timeout), and it does
not run when the fixture fails before its ``yield``. Measured 2026-11-25: 17
``dolt sql-server`` processes under init with configs inside test basetemps,
``/tmp/pytest-of-*`` and session scratch dirs, most over a day old, each with
a ``dolt-server.pid`` that still named the live process -- the kill had simply
never been attempted.

:class:`ServerReaper` closes that gap with a watcher process:

* The watcher holds the read end of a pipe whose write end only this pytest
  process has (Python pipes are non-inheritable, so ``bd`` and the server do
  not get a copy). When pytest dies for any reason the kernel closes the
  write end, the watcher reads EOF, and it kills every ``dolt sql-server``
  running on this test's shared-server config.
* The watcher detaches (double fork + ``setsid``). A window cancel ends every
  descendant of the runner (``daemon.window_verdict.end_descendants``); a
  watcher that stayed a child of pytest would be killed in the same sweep.
* Servers are found by the config path in their argv, read from ``/proc``,
  never by port (a port may belong to someone else by then) and not only by
  the pid file (``bd`` can restart a server mid-test and rewrite it). Without
  ``/proc`` the pid file is the fallback.

Run as a script, this file is the watcher: ``python -I _dolt_reaper.py
<shared dir>``. It imports only the standard library.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

CONFIG_NAME = "dolt-server-config.yaml"
PID_NAME = "dolt-server.pid"


def _config_paths(shared_dir: Path) -> set[str]:
    raw = os.path.join(str(shared_dir), CONFIG_NAME)
    return {raw, os.path.realpath(raw)}


def _argv(pid: int) -> list[str]:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            data = fh.read()
    except OSError:
        return []
    return [a.decode("utf-8", "replace") for a in data.split(b"\0") if a]


def is_server_of(argv: list[str], shared_dir: Path) -> bool:
    """True when ``argv`` is a ``dolt sql-server`` on ``shared_dir``'s config."""
    if "sql-server" not in argv:
        return False
    configs = _config_paths(shared_dir)
    for arg in argv:
        if arg in configs:
            return True
        if arg.startswith("--config=") and arg.split("=", 1)[1] in configs:
            return True
    return False


def server_pids(shared_dir: Path) -> list[int]:
    """Pids of the ``dolt sql-server`` processes running on this config."""
    shared_dir = Path(shared_dir)
    proc = Path("/proc")
    if proc.is_dir():
        found = []
        for entry in proc.iterdir():
            if entry.name.isdigit() and entry.name != str(os.getpid()):
                if is_server_of(_argv(int(entry.name)), shared_dir):
                    found.append(int(entry.name))
        return found
    try:
        return [int((shared_dir / PID_NAME).read_text().strip())]
    except (OSError, ValueError):
        return []


def kill_servers(shared_dir: Path) -> list[int]:
    """SIGKILL this config's servers; return the pids that were signalled."""
    killed = []
    kill = getattr(signal, "SIGKILL", signal.SIGTERM)
    for pid in server_pids(shared_dir):
        try:
            os.kill(pid, kill)
        except OSError:
            continue
        killed.append(pid)
    return killed


class ServerReaper:
    """Kill ``shared_dir``'s servers at :meth:`close` or when pytest dies.

    Start it before anything can start a server, and close it in a
    ``finally`` so a fixture that fails before its ``yield`` still cleans up.
    """

    def __init__(self, shared_dir: Path):
        self.shared_dir = Path(shared_dir)
        self._proc: subprocess.Popen | None = None

    def start(self) -> "ServerReaper":
        # The intermediate child forks the watcher and exits at once; the
        # pipe's write end stays here, so the watcher sees EOF exactly when
        # this process closes it or dies.
        self._proc = subprocess.Popen(
            [sys.executable, "-I", __file__, str(self.shared_dir)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True)
        if hasattr(os, "fork"):
            self._proc.wait(timeout=30)
        return self

    def close(self) -> list[int]:
        killed = kill_servers(self.shared_dir)
        if self._proc is not None and self._proc.stdin is not None:
            try:
                self._proc.stdin.close()
            except OSError:
                pass
        self._proc = None
        return killed

    def __enter__(self) -> "ServerReaper":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.close()


def _watch(shared_dir: Path) -> None:
    if hasattr(os, "fork"):
        if os.fork() != 0:
            os._exit(0)
        os.setsid()
    try:
        while sys.stdin.buffer.read(65536):
            pass
    except OSError:
        pass
    kill_servers(shared_dir)


if __name__ == "__main__":
    _watch(Path(sys.argv[1]))
