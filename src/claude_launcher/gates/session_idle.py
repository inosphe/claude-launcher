"""Has this session been idle long enough for its run to end?

``gds-job-v2`` (claunch-fvbz0) is a run with no task and no choice: the agent
in the session never reports to it, so nothing an agent does can end it.
What ends it is this probe, polled by the run's one ``wait``: when the
session has done its work and gone quiet for ``--for`` seconds, the wait
passes, the run is done, and the daemon's kill-on-end stops the session
(``daemon/cflow_clock._scan_v2_ends``). A deadline around the wait is the
backstop for a session that never goes quiet. It is this probe's too
(``--deadline``, measured from the session's ``created_at``): a v2
``timeout``'s seconds are a literal of the definition, and the deadline is
the caller's input. The definition keeps a long literal ``timeout`` around
the wait for the one case this probe cannot answer at all.

"Idle" is the daemon's own judgement, read off ``GET /api/sessions/<name>``
as ``idle_for`` (``Session.idle_since``), not a timestamp compared here. The
harness decides what idle means. An attached-only harness such as pi
(``background_render: false``) is judged by PTY silence, and pi keeps its
working spinner animating every 80ms from ``turn_start`` to ``agent_end``,
tool calls included -- a long tool call that prints nothing still writes
bytes, so it is not idle (measured, claunch-fvbz0 MEASURE). claude is judged
by its screen and its live turn marker. Either way, a correction typed into
the session after a rejected submission is input the harness answers on
screen, and the count starts again.

Exit codes, as a ``wait`` probe reads them:

    0  the session has been idle for at least ``--for`` seconds, it is
       older than ``--deadline`` seconds, or it has exited (its run has
       nothing left to wait on)
    1  not yet: busy, starting (no output yet), or idle for less
    2  could not tell: no daemon, no such session, an answer without the
       fields this reads. Never folded into 0 -- the run keeps polling and
       the deadline decides.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

#: The session has been idle long enough (or is gone).
IDLE = 0
#: Busy, starting, or idle for less than the threshold.
NOT_YET = 1
#: The question could not be answered.
CANNOT_TELL = 2

#: Status strings the daemon reports (``daemon/session.STATUS_*``).
_EXITED = "exited"
_STARTING = "starting"


def session_age(info: Dict[str, Any], now: Optional[datetime] = None) -> Optional[float]:
    """Seconds since the session's ``created_at``, or None when it has none
    this can read."""
    raw = info.get("created_at")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        created = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return max(0.0, (now - created).total_seconds())


def verdict(info: Optional[Dict[str, Any]], seconds: float,
            deadline: Optional[float] = None,
            now: Optional[datetime] = None) -> Tuple[int, str]:
    """(exit code, one line) for one session record."""
    if not isinstance(info, dict) or "status" not in info:
        return CANNOT_TELL, "cannot tell: the session record has no status"
    status = str(info.get("status") or "")
    if status.startswith(_EXITED) or info.get("exited_at"):
        return IDLE, f"session exited ({status or 'exited'})"
    if deadline is not None:
        # Before the idle reading, so a daemon too old to report idle_for
        # still ends the run on time.
        age = session_age(info, now)
        if age is not None and age >= deadline:
            return IDLE, f"session deadline reached: {age:.0f}s old (>= {deadline:.0f}s)"
    if status == _STARTING:
        return NOT_YET, "session is starting: no output yet"
    if "idle_for" not in info:
        # A daemon older than this gate: it cannot say how long, and a
        # bare "idle" status says nothing about the threshold.
        return CANNOT_TELL, "cannot tell: the daemon reports no idle_for (older daemon)"
    idle_for = info.get("idle_for")
    if idle_for is None:
        return NOT_YET, f"session is {status or 'busy'}"
    try:
        idle_for = float(idle_for)
    except (TypeError, ValueError):
        return CANNOT_TELL, f"cannot tell: idle_for is not a number ({idle_for!r})"
    if idle_for >= seconds:
        return IDLE, f"session idle for {idle_for:.0f}s (>= {seconds:.0f}s)"
    return NOT_YET, f"session idle for {idle_for:.0f}s (< {seconds:.0f}s)"


def read_info(session: str, client=None) -> Tuple[Optional[Dict[str, Any]], str]:
    """(the daemon's record of ``session``, why there is none)."""
    try:
        if client is None:
            from .. import daemon_client

            client = daemon_client.connect()
        if client is None:
            return None, "no daemon"
        info = client.get(f"/api/sessions/{quote(session, safe='')}")
    except Exception as exc:  # noqa: BLE001 - every failure is "cannot tell"
        return None, str(exc)
    if not isinstance(info, dict):
        return None, "the daemon answered something that is not a session record"
    return info, ""


def main(argv: Optional[List[str]] = None, *, client=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--for", dest="seconds", type=float, required=True,
        help="seconds the session must have been idle",
    )
    parser.add_argument(
        "--deadline", type=float, default=None,
        help="also pass once the session is this many seconds old "
             "(from its created_at), idle or not",
    )
    parser.add_argument(
        "--session", default=None,
        help="the session to read (default: this probe's session -- a v2 "
             "probe is given the run's driver)",
    )
    args = parser.parse_args(argv)
    if args.seconds < 0 or (args.deadline is not None and args.deadline < 0):
        print("cannot tell: --for and --deadline must not be negative", file=sys.stderr)
        return CANNOT_TELL
    session = (args.session or os.environ.get("CLAUNCH_SESSION") or "").strip()
    if not session:
        print("cannot tell: no session -- CLAUNCH_SESSION is unset and "
              "--session was not given", file=sys.stderr)
        return CANNOT_TELL
    info, why = read_info(session, client)
    if info is None:
        print(f"cannot tell: {why}", file=sys.stderr)
        return CANNOT_TELL
    code, line = verdict(info, args.seconds, args.deadline)
    print(line, file=sys.stderr if code == CANNOT_TELL else sys.stdout)
    return code


if __name__ == "__main__":  # pragma: no cover - exercised through cli_gate
    raise SystemExit(main())
