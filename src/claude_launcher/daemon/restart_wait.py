"""Sessions that are waiting for the daemon to restart (claunch-2ybw3.4).

The ``await_daemon_restart`` MCP tool (:mod:`claude_launcher.restart_wait_mcp`)
lets a session wait for a restart with one tool call: the call returns once a
different daemon answers, or says "not restarted" at its timeout. This module
is the daemon's half of it, and it answers two questions.

**Can this session's call outlive a restart at all?** The MCP server is a
child of the harness, and the harness lives through a restart only when its
PTY is held by the PTY host (daemon setting ``pty_host``; a restart that keeps
sessions detaches them and the next daemon adopts them). Everywhere else the
restart ends the harness and the call with it, and the session is relaunched
with ``--resume``. :func:`kept` says which it is, with the reason, so the tool
can answer at once instead of leaving a call that never returns.

**Who must the restart not type into?** A session whose call survived gets the
restart as that call's result; the resume nudge (:mod:`.resume`) would tell it
the same thing a second time, as a turn of its own. So a registration leaves a
marker in the session's directory, and the next daemon reads the markers when
it builds its nudge (:func:`consume`): a session that was *adopted* and whose
wait has not run out is left off the nudge's audience. A session that was
relaunched lost the call, so the nudge is the only notice it gets and it stays
on the list whatever its marker says.

The marker is a file because the daemon that reads it is not the daemon that
wrote it. It carries a wall-clock deadline for the same reason: a wait that
timed out while the daemon was down has already answered "not restarted", and
its marker must not excuse the session from the nudge.
"""

from __future__ import annotations

import json
import logging
import math
import time
from numbers import Real
from typing import Iterable, Optional, Set, Tuple

from .. import store
from . import paths

log = logging.getLogger("claunch.daemon.restart_wait")

#: The marker's file name inside the session's directory.
MARKER = "restart_wait.json"

#: ``daemon.restart_wait_timeout`` when the file holds no usable value.
DEFAULT_TIMEOUT = 1800.0

#: Bounds on one call's timeout, in seconds. The lower one keeps a call from
#: being a busy poll; the upper one is a day, far past any restart.
MIN_TIMEOUT = 30.0
MAX_TIMEOUT = 86400.0


def _bounded(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value):
        return None
    value = float(value)
    return value if MIN_TIMEOUT <= value <= MAX_TIMEOUT else None


def default_timeout() -> float:
    """``daemon.restart_wait_timeout``, read live: how long a call that names
    no timeout waits. A value outside the bounds reads as the default."""
    try:
        value = _bounded(store.daemon_config().get("restart_wait_timeout"))
    except Exception:  # noqa: BLE001 -- an unreadable config is not fatal
        value = None
    return DEFAULT_TIMEOUT if value is None else value


def timeout_from(value) -> float:
    """The timeout a request asks for (None: the configured default).

    Raises ``ValueError`` for anything that is not a number inside the bounds.
    """
    if value is None:
        return default_timeout()
    bounded = _bounded(value)
    if bounded is None:
        raise ValueError(
            f"timeout must be a number from {MIN_TIMEOUT:g} to {MAX_TIMEOUT:g} seconds"
        )
    return bounded


def kept(session) -> Tuple[bool, str]:
    """Whether a restart that keeps sessions leaves ``session`` running, and
    why not when it does not.

    The same test :meth:`Session.detach` applies: only a PTY the host holds
    can be let go of and adopted. The setting is read as well, because a host
    that is running with ``pty_host`` since turned off is ended by the next
    daemon before it restores anything (``__main__._end_leftover_pty_host``).
    """
    if getattr(session, "exited", False):
        return False, "the session has exited"
    pty = getattr(session, "pty", None)
    if pty is None or not callable(getattr(pty, "detach", None)):
        return False, (
            "this session's PTY is held by the daemon, not by the PTY host "
            "(daemon.pty_host is off, or the platform has no PTY host): a "
            "restart ends the session's process and this call with it, and "
            "the session is relaunched with its conversation"
        )
    try:
        enabled = bool(store.daemon_config().get("pty_host"))
    except Exception:  # noqa: BLE001
        enabled = True
    if not enabled:
        return False, (
            "daemon.pty_host has been turned off: the next daemon ends the PTY "
            "host and relaunches its sessions, which ends this call"
        )
    return True, ""


def _marker(name: str):
    return paths.session_dir(name) / MARKER


def register(name: str, *, timeout: float, boot_id: str,
             now: Optional[float] = None) -> dict:
    """Record that ``name`` waits for a restart of the daemon ``boot_id``."""
    now = time.time() if now is None else now
    record = {
        "session": name,
        "boot_id": boot_id,
        "registered_at": now,
        "timeout": timeout,
        "deadline": now + timeout,
    }
    path = _marker(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(record), encoding="utf-8")
    tmp.replace(path)
    return record


def clear(name: str) -> bool:
    """Drop ``name``'s marker (its wait ended). True when there was one."""
    try:
        _marker(name).unlink()
    except FileNotFoundError:
        return False
    except OSError:
        log.warning("could not remove the restart-wait marker of %r", name, exc_info=True)
        return False
    return True


def read(name: str) -> Optional[dict]:
    """``name``'s marker, or None when there is none or it cannot be read."""
    try:
        doc = json.loads(_marker(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def consume(names: Iterable[str], adopted: Iterable[str], *,
            now: Optional[float] = None) -> Set[str]:
    """The sessions among ``names`` the restart must not nudge, at boot.

    Every marker found is removed: it described a wait against the previous
    daemon, and this daemon is the answer to it. A session is returned only
    when both hold -- it is in ``adopted`` (its process, and so its call,
    lived through the restart) and its deadline is still ahead (the call has
    not already returned "not restarted").
    """
    now = time.time() if now is None else now
    adopted = set(adopted)
    waiting: Set[str] = set()
    for name in dict.fromkeys(names):
        record = read(name)
        if record is None:
            if _marker(name).exists():
                clear(name)  # unreadable: nothing to honour, do not keep it
            continue
        clear(name)
        deadline = record.get("deadline")
        live = (
            isinstance(deadline, Real) and not isinstance(deadline, bool)
            and deadline > now
        )
        if name in adopted and live:
            waiting.add(name)
        else:
            log.info(
                "restart wait of %r is not honoured (%s); it is nudged as usual",
                name, "relaunched, its call is gone" if live else "its wait had run out",
            )
    if waiting:
        log.info(
            "resume nudge skips %d session(s) waiting on this restart with "
            "await_daemon_restart: %s", len(waiting), ", ".join(sorted(waiting)),
        )
    return waiting
