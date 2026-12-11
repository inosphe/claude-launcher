"""Tell the daemon about a run written outside it (claunch-l2jh0.1).

The daemon's run index (``daemon/run_index``) hears its own writes at once
through ``store.add_commit_listener``. A run written by another process -- a
``claunch cflow2`` command, an MCP stdio server answering locally -- was
seen only when the index next checked that run, which for a held, paused or
failed session is up to 300 s later and for a killed or archived one up to
1800 s (``cflow_clock.TIER_RECHECK``).

:func:`notify` posts ``(cwd, scope)`` to ``POST /api/cflow2/run-written``
after such a write, so the index re-reads the run on its next pass. It is a
hint: the run file stays the record, a lost notice costs only the delay
above, and nothing here ever fails the write. Inside the daemon it does
nothing (the listener is already there). The same run is posted at most once
per :data:`REPEAT` seconds, and after a failed post the process stops
posting for :data:`BACKOFF` seconds, so a daemon that is down or slow costs
a command at most one :data:`TIMEOUT`.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Dict, Tuple

from .. import request_context

PATH = "/api/cflow2/run-written"
#: Seconds one post may take.
TIMEOUT = 1.0
#: The same run is posted at most once in this many seconds.
REPEAT = 1.0
#: After a failed post, this process posts nothing for this long.
BACKOFF = 30.0
#: Set to a non-empty value to post nothing (tests, scripts).
OFF_ENV = "CLAUNCH_NO_RUN_NOTICE"

_lock = threading.Lock()
_sent: Dict[Tuple[str, str], float] = {}
_quiet_until = 0.0


def notify(cwd: Path, scope: str) -> bool:
    """Post the write of ``scope`` in ``cwd``; True when the daemon took it.
    Never raises."""
    global _quiet_until
    if request_context.mode() == request_context.DAEMON or os.environ.get(OFF_ENV):
        return False
    key = (str(cwd), str(scope))
    now = time.monotonic()
    with _lock:
        if now < _quiet_until or now - _sent.get(key, -REPEAT) < REPEAT:
            return False
        _sent[key] = now
    try:
        from .. import daemon_client
        from ..daemon import paths, runtime_state

        doc = runtime_state.read_daemon_json()
        if not doc:
            return False
        token = paths.token_file().read_text(encoding="utf-8").strip()
        client = daemon_client.DaemonClient(daemon_client._base_url(doc), token)
        client.request("POST", PATH, {"cwd": key[0], "scope": key[1]}, timeout=TIMEOUT)
        return True
    except Exception:  # noqa: BLE001 -- a notice never fails the write
        with _lock:
            _quiet_until = time.monotonic() + BACKOFF
        return False


def reset() -> None:
    """Forget the dedupe and back-off state (tests)."""
    global _quiet_until
    with _lock:
        _sent.clear()
        _quiet_until = 0.0
