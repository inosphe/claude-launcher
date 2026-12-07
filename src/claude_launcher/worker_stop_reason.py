"""Why a ``claunch worker run`` process is ending.

The pool worker ends with "the worker is stopping" and nothing says who asked
(claunch-ud8ih). This module names the request that reached the process: a
POSIX signal, a Windows console control event, or the ``KeyboardInterrupt``
Python raises for Ctrl-C. Each request is logged the moment it arrives, so a
stop that was not the operator's leaves a line to match against the Windows
event log and against what ran on the machine at that time.
"""

from __future__ import annotations

import logging
import signal
import sys
from typing import Callable, List, Optional

log = logging.getLogger("claude_launcher.worker.stop")

#: ``SetConsoleCtrlHandler`` event numbers (winapi ``CTRL_*_EVENT``). A process
#: that calls ``os.kill(pid, 0)`` on Windows sends number 0, because Python
#: maps signal 0 to ``CTRL_C_EVENT`` there.
CONSOLE_EVENTS = {
    0: "CTRL_C_EVENT",
    1: "CTRL_BREAK_EVENT",
    2: "CTRL_CLOSE_EVENT",
    5: "CTRL_LOGOFF_EVENT",
    6: "CTRL_SHUTDOWN_EVENT",
}


def console_event_name(event: int) -> str:
    return CONSOLE_EVENTS.get(event, f"console event {event}")


def signal_name(signum: int) -> str:
    try:
        return signal.Signals(signum).name
    except ValueError:
        return f"signal {signum}"


class StopReasons:
    """The stop requests this process received, in order."""

    def __init__(self) -> None:
        self.items: List[str] = []

    def note(self, what: str) -> None:
        self.items.append(what)
        log.warning("stop requested: %s", what)

    def signal(self, signum: int) -> None:
        self.note(f"POSIX signal {signal_name(signum)}")

    def console_event(self, event: int) -> None:
        self.note(f"Windows console control event {console_event_name(event)}")

    def keyboard_interrupt(self) -> None:
        self.note("KeyboardInterrupt (Ctrl-C, or a CTRL_C_EVENT sent to this console)")

    def summary(self) -> str:
        return "; ".join(self.items) if self.items else "no stop request was recorded"


def install_console_handler(reasons: StopReasons) -> Optional[Callable]:
    """Log every console control event on Windows, then let the default
    handling run (the handler returns false). Returns the callback, which the
    caller must keep referenced for the life of the process; ``None`` off
    Windows or when the handler cannot be installed."""
    if sys.platform != "win32":
        return None
    import ctypes

    def on_event(event: int) -> bool:
        reasons.console_event(event)
        return False

    callback = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)(on_event)
    if not ctypes.windll.kernel32.SetConsoleCtrlHandler(callback, True):
        log.warning("console control events will not be logged: SetConsoleCtrlHandler failed")
        return None
    return callback
