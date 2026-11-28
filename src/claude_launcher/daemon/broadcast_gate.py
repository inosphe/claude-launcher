"""The approval gate an agent's message to many sessions waits behind
(claunch-gaz90).

On 2026-11-19 23:28 one agent's ``*`` send to the ``claunch`` mesh reached
every member, held ones included. A held session wakes for a mesh delivery,
so 185 of them came back within 23 minutes -- 217 claude processes -- and the
machine ran out of memory. Nothing stood between one ``send`` call and the
wake of every record the mesh had ever enrolled.

So a send from an agent (``external`` off) whose recipients are
:data:`MIN_SESSIONS` or more distinct sessions is not sent: it is filed here,
the web UI shows it as a notification card, and only the person's answer
sends it.

Settlement:

* **Approved** -- the message is sent as asked, as if it had gone out then.
* **Rejected** -- nothing is sent.
* **Expired** -- nobody answered within :data:`GATE_TIMEOUT` seconds. The
  default answer is no: nothing is sent.
* **Failed** -- approved, but the send raised (the mesh is gone, the sender
  left it); nothing was sent.

Every settlement is typed into the sending session's terminal, so the agent
never polls. Records are kept in ``broadcast-requests.json``; a pending one
whose deadline passed while the daemon was down expires on the next read.
The person's own sends from the dashboard (``external``) are not gated.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional

from .. import atomic

log = logging.getLogger(__name__)

FILE = "broadcast-requests.json"

#: A send that reaches this many distinct sessions waits for a person.
MIN_SESSIONS = 5
#: Seconds a request waits for an answer; unanswered, it is not sent.
GATE_TIMEOUT = 300.0
#: Settled records kept for the notification history.
KEEP_SETTLED = 30
#: The longest body preview a record keeps for the card.
PREVIEW_MAX = 600

PENDING = "pending"
SENDING = "sending"
APPROVED = "approved"
REJECTED = "rejected"
EXPIRED = "expired"
FAILED = "failed"

OPEN = (PENDING, SENDING)


class GateRefused(Exception):
    """The request cannot be settled as asked (HTTP 4xx)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(when: datetime) -> str:
    # Milliseconds, not whole seconds: the deadline is ``requested_at`` plus
    # the caller's timeout, so truncating both to seconds dropped up to a
    # second of it -- a timeout below a second could be past the moment the
    # record was filed, and a caller's value meant nothing (claunch-wkju9).
    return when.isoformat(timespec="milliseconds")


def _parse(text) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None


def outcome_message(record: dict) -> str:
    """The block typed into the sending session when its request settles."""
    rid = record.get("id") or "?"
    count = record.get("session_count") or len(record.get("recipients") or [])
    head = f"[claunch broadcast-request {rid}]"
    where = f"mesh {record.get('mesh') or '?'}, {count} sessions"
    status = record.get("status")
    if status == APPROVED:
        body = (f"approved by {record.get('decided_by') or '?'}: the message was "
                f"sent ({where}, id {record.get('message_id') or '?'}).")
    elif status == REJECTED:
        body = (f"rejected by {record.get('decided_by') or '?'}: nothing was sent "
                f"({where}). Do not send it again; address the members who need "
                "it by name, fewer than "
                f"{MIN_SESSIONS} at a time, or ask the user.")
    elif status == EXPIRED:
        body = (f"expired: nobody answered within {int(GATE_TIMEOUT // 60)} "
                f"minutes, so nothing was sent ({where}). Do not resend it as is; "
                "address the members who need it by name, or ask the user.")
    elif status == FAILED:
        body = (f"approved, but the send failed: {record.get('error') or 'unknown error'} "
                f"({where}). Nothing was sent.")
    else:
        body = f"{status} ({where})"
    return f"{head} {body}"


def pending_reply(record: dict) -> dict:
    """What the send route answers for a gated send."""
    return {
        "id": None,
        "pending": True,
        "broadcast_request": record.get("id"),
        "recipients": [],
        "would_reach": list(record.get("recipients") or []),
        "session_count": record.get("session_count"),
        "deadline": record.get("deadline"),
        "queued": False,
        "notice": (
            f"not sent: this message would reach {record.get('session_count')} "
            f"sessions ({MIN_SESSIONS} or more), so it waits for a person's "
            f"approval (request {record.get('id')}, web UI notification card, "
            f"{int(GATE_TIMEOUT // 60)} minutes; unanswered means no). The answer "
            "is typed into this terminal as a [claunch broadcast-request] block "
            "-- do not poll and do not send it again."
        ),
    }


#: ``record -> send result``: sends the stored message. Injected by api.
SendFn = Callable[[dict], Awaitable[dict]]


class BroadcastGate:
    """The gated sends of one daemon, pending and recently settled.

    Everything runs on the event loop; the one await (the send) is guarded by
    the ``sending`` state, so a second Approve press finds nothing pending.
    """

    def __init__(
        self,
        *,
        path: Optional[Path] = None,
        notify: Optional[Callable[[str, str], bool]] = None,
        send: Optional[SendFn] = None,
        timeout: float = GATE_TIMEOUT,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self._notify = notify
        self._send = send
        self.timeout = timeout
        self.records: Dict[str, dict] = {}
        self._timers: Dict[str, asyncio.TimerHandle] = {}
        self._load()

    # ---- persistence ------------------------------------------------------ #
    def _load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("unreadable %s; starting with no broadcast requests", self.path)
            return
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get("id"):
                if row.get("status") == SENDING:
                    # The previous daemon went down mid-send; whether it went
                    # out is unknown, so it is not sent a second time.
                    row["status"] = FAILED
                    row["error"] = "the daemon stopped while sending"
                self.records[str(row["id"])] = row

    def _save(self) -> None:
        if self.path is None:
            return
        settled = [r for r in self.records.values() if r.get("status") not in OPEN]
        settled.sort(key=lambda r: r.get("decided_at") or r.get("requested_at") or "")
        for row in settled[:-KEEP_SETTLED] if len(settled) > KEEP_SETTLED else []:
            self.records.pop(row["id"], None)
        body = json.dumps(list(self.records.values()), ensure_ascii=False, indent=1)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with atomic.scratch(self.path) as tmp:
                tmp.write_text(body, encoding="utf-8", newline="\n")
                atomic.replace(tmp, self.path)
        except OSError:
            log.exception("could not write %s", self.path)

    # ---- the ask ------------------------------------------------------------ #
    def submit(self, *, mesh: str, session: str, sender: str, from_handle: str,
               to, body: str, recipients: List[str], session_count: int,
               options: Optional[dict] = None) -> dict:
        """File a gated send. Returns the record."""
        now = _now()
        record = {
            "id": secrets.token_hex(6),
            "mesh": str(mesh),
            "session": str(session or ""),
            "sender": str(sender or ""),
            "from_handle": str(from_handle or ""),
            "to": to if isinstance(to, str) else list(to),
            "body": str(body or ""),
            "preview": str(body or "")[:PREVIEW_MAX],
            "options": dict(options or {}),
            "recipients": list(recipients),
            "session_count": int(session_count),
            "requested_at": _iso(now),
            "deadline": _iso(now + timedelta(seconds=self.timeout)),
            "status": PENDING,
            "decided_by": None,
            "decided_at": None,
        }
        self.records[record["id"]] = record
        self._save()
        self._arm(record)
        log.warning(
            "broadcast gate: %s's send to %d sessions in mesh %r waits for "
            "approval (%s)", record["from_handle"] or record["sender"],
            record["session_count"], record["mesh"], record["id"],
        )
        return dict(record)

    def _arm(self, record: dict) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop (a sync caller); expire() settles it on a read
        deadline = _parse(record.get("deadline"))
        delay = max(0.0, (deadline - _now()).total_seconds()) if deadline else self.timeout
        rid = record["id"]
        old = self._timers.pop(rid, None)
        if old is not None:
            old.cancel()
        self._timers[rid] = loop.call_later(delay, self._on_timeout, rid)

    def start(self) -> None:
        """Arm the deadline of every pending record (the daemon's start)."""
        self.expire()
        for row in self.records.values():
            if row.get("status") == PENDING:
                self._arm(row)

    def _on_timeout(self, rid: str) -> None:
        self._timers.pop(rid, None)
        self.expire()

    def expire(self) -> List[dict]:
        """Settle every pending record whose deadline has passed."""
        now = _now()
        done = []
        for row in self.records.values():
            if row.get("status") != PENDING:
                continue
            deadline = _parse(row.get("deadline"))
            if deadline is not None and deadline <= now:
                row["status"] = EXPIRED
                row["decided_by"] = "timeout"
                row["decided_at"] = _iso(now)
                done.append(row)
        if done:
            self._save()
            for row in done:
                self._tell(row)
        return done

    # ---- reading ------------------------------------------------------------ #
    def list(self) -> List[dict]:
        self.expire()
        rows = sorted(
            self.records.values(),
            key=lambda r: (r.get("status") not in OPEN, r.get("requested_at") or ""),
        )
        return [_public(r) for r in rows]

    def get(self, rid: str) -> Optional[dict]:
        self.expire()
        row = self.records.get(rid)
        return _public(row) if row is not None else None

    # ---- the settlement ----------------------------------------------------- #
    async def approve(self, rid: str, *, decided_by: str = "web") -> Optional[dict]:
        """Send the message. None when ``rid`` is not pending."""
        self.expire()
        row = self.records.get(rid)
        if row is None or row.get("status") != PENDING:
            return None
        if self._send is None:
            raise GateRefused(503, "this daemon cannot send from the gate")
        self._disarm(rid)
        row["status"] = SENDING
        try:
            result = await self._send(dict(row))
        except Exception as exc:  # noqa: BLE001 - reported to the sender
            row["status"] = FAILED
            row["error"] = str(exc) or type(exc).__name__
        else:
            row["status"] = APPROVED
            row["message_id"] = (result or {}).get("id")
        row["decided_by"] = decided_by
        row["decided_at"] = _iso(_now())
        self._save()
        self._tell(row)
        return _public(row)

    def reject(self, rid: str, *, decided_by: str = "web") -> Optional[dict]:
        self.expire()
        row = self.records.get(rid)
        if row is None or row.get("status") != PENDING:
            return None
        self._disarm(rid)
        row["status"] = REJECTED
        row["decided_by"] = decided_by
        row["decided_at"] = _iso(_now())
        self._save()
        self._tell(row)
        return _public(row)

    def _disarm(self, rid: str) -> None:
        timer = self._timers.pop(rid, None)
        if timer is not None:
            timer.cancel()

    def _tell(self, row: dict) -> None:
        if self._notify is None or not row.get("session"):
            return
        try:
            row["told"] = bool(self._notify(row["session"], outcome_message(row)))
        except Exception:  # noqa: BLE001 - the answer stands without the note
            log.exception("could not tell %s about broadcast request %s",
                          row.get("session"), row.get("id"))
            row["told"] = False


def _public(row: dict) -> dict:
    """A record without the full body (the card shows the preview)."""
    return {k: v for k, v in row.items() if k != "body"}


def path(base: Optional[Path] = None) -> Path:
    from . import paths

    return (Path(base) if base is not None else paths.daemon_dir()) / FILE
