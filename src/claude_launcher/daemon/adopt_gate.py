"""The approval gate an agent's adoption of another session waits behind
(claunch-v5cav.2).

``reparent`` lets a session move only what it already commands: authority
runs down the tree. Adoption is the one move that runs the other way -- a
session asks for a session outside its own subtree (under a live parent, an
exited one, or none) to become its child. The design note
(``docs/session-hierarchy-management.md``, D1) puts every adoption behind a
person's card, and the user's request for this tool adds that the wait has
no deadline.

So an adoption is a request, the same shape as :mod:`kill_gate`: the agent
files it (the MCP ``adopt`` tool), the web UI shows it as a notification
card, and only the person's answer moves anything. Nothing here runs on a
timer, and nothing sweeps a pending request out for its age.

Filing refuses what no answer could make right: the asker itself, a session
the asker already commands (that move is ``reparent``'s and needs no card), a
session above the asker (the move would make a cycle), an exited session, and
a quick-fork (the person's own copy). One open request per target: the same
asker asking again gets its first request back; another asker is refused
while it is open.

Settlement:

* **Approved** -- the target and its subtree are moved under the asker by
  :meth:`SessionManager.reparent` as an operator (the cycle, exited-parent and
  ``spawn.max_depth`` guards still hold), and the mesh edges are opened as
  the reparent route opens them. The asker, the moved session and its former
  parent (when there was one and it is alive) are each told.
* **Failed** -- approved, but the move was refused (a guard tripped while the
  request waited). Nothing changed; the asker is told why.
* **Rejected** -- nothing changes.
* **Withdrawn** -- the asker took it back (only the asker can).
* **Moot** -- the asker or the target exited before anyone answered, found
  when the requests are read or at the moment of approval.
* **Unanswered** -- stays pending, across daemon restarts (the records live
  in ``adopt-requests.json``).

**Remote adoption** (claunch-oyrb6.2, epic claunch-oyrb6 step 1): the asker
is a session on another host, whose daemon relayed the ask over the mesh
(``/peer/adopt/request``, ``MeshManager.peer_adopt_accept``). The record
carries ``remote: {machine, mesh}``; the asker is never looked up here (a
local session that shares its name is not it). The card is this host's,
and so is the answer. Approved, the target is recorded with the remote
parent (:meth:`SessionManager.adopt_remote`) -- ``parent`` cleared, nothing
moved under a local session -- and the asker hears the outcome over the
relay (``/peer/adopt/outcome``). A target that already has a parent, local
or remote, is moved; the card shows that parent. A local former parent is
told here; telling a remote former parent is step 2.
"""

from __future__ import annotations

import json
import logging
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional

from .. import atomic

log = logging.getLogger(__name__)

FILE = "adopt-requests.json"

#: Settled records kept for the asker and the notification history to read.
#: Pending ones are never pruned.
KEEP_SETTLED = 20

#: The longest reason a request keeps; past it the rest is cut with a marker.
REASON_MAX = 4000

PENDING = "pending"
MOVING = "moving"
APPROVED = "approved"
REJECTED = "rejected"
WITHDRAWN = "withdrawn"
FAILED = "failed"
MOOT = "moot"

#: States in which the request still holds the gate for its target.
OPEN = (PENDING, MOVING)


class GateRefused(Exception):
    """The request cannot be filed or settled as asked (HTTP 400/403/404/409)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clean_reason(text) -> str:
    reason = str(text or "").strip()
    if len(reason) > REASON_MAX:
        reason = reason[:REASON_MAX].rstrip() + " ...(truncated)"
    return reason


def _sdef(session):
    return getattr(session, "sdef", None)


def _gone(session) -> bool:
    """Exited and not merely held: a held session is stopped on purpose and
    comes back, so its request is still worth an answer."""
    return bool(getattr(session, "exited", False)) and not getattr(session, "held_at", None)


def _where(parent: Optional[str]) -> str:
    return f"under {parent}" if parent else "top-level"


def _remote(record: dict) -> Optional[dict]:
    """The asker's host when the request came over the relay, else None."""
    remote = record.get("remote")
    if isinstance(remote, dict) and remote.get("machine"):
        return remote
    return None


def asker_label(record: dict) -> str:
    """The asker for prose: ``s1`` or ``s1 (host m1)``."""
    name = record.get("session") or "?"
    remote = _remote(record)
    return f"{name} (host {remote['machine']})" if remote else name


def outcome_message(record: dict) -> str:
    """The block typed into the asking session when its request settles."""
    rid = record.get("id") or "?"
    target = record.get("target") or "?"
    status = record.get("status")
    head = f"[claunch adopt-request {rid}]"
    by = record.get("decided_by") or "?"
    if status == APPROVED and _remote(record):
        body = (
            f"approved: session {target} on host {record.get('host') or '?'} "
            f"(with its subtree) is now your remote child -- it was "
            f"{_where(record.get('previous'))} (by {by}). Its daemon records you "
            "as its parent; until the remote-child steps of epic claunch-oyrb6 "
            "land, its gates go to a person on its host and its run events are "
            "not relayed to you. Reach it over the mesh."
        )
    elif status == APPROVED:
        body = (
            f"approved: session {target} (with its subtree) is now your child "
            f"-- it was {_where(record.get('previous'))} (by {by}). Its edge to "
            "you is open in every mesh you share. It has been told; tell it "
            "what you want from it. Its cflow run is unchanged, relation and "
            "landing target included."
        )
    elif status == REJECTED:
        body = (
            f"rejected: session {target} stays where it is (by {by}). Do not "
            "ask again for the same reason; carry on without it, or ask the "
            "user what they want."
        )
    elif status == FAILED:
        body = (
            f"approved, but moving {target} failed: "
            f"{record.get('error') or 'unknown error'}. Nothing changed."
        )
    elif status == MOOT:
        body = f"closed: {record.get('note') or 'nothing to adopt any more'}. Nothing changed."
    elif status == WITHDRAWN:
        body = f"withdrawn: session {target} stays where it is."
    else:
        body = f"{status}: session {target}"
    return f"{head} {body}"


def adopted_message(record: dict) -> str:
    """The block typed into the session that was moved."""
    if _remote(record):
        return (
            f"[claunch adopt {record.get('id') or '?'}] your parent is now "
            f"{asker_label(record)}, a session on another host (you were "
            f"{_where(record.get('previous'))}); the user on this host approved "
            "it. Report to it over the mesh. Until the remote-child steps of "
            "epic claunch-oyrb6 land, your run's parent gates go to a person "
            "here, with the reason on the card. Your terminal, conversation, "
            "mesh handle and cflow run are unchanged."
        )
    return (
        f"[claunch adopt {record.get('id') or '?'}] you were moved, with your "
        f"subtree, under {record.get('session') or '?'} (you were "
        f"{_where(record.get('previous'))}); the user approved it. "
        f"{record.get('session') or '?'} is your parent now: report to it. "
        "Your terminal, conversation, mesh handle and cflow run are unchanged "
        "-- the run's relation and landing target too."
    )


def former_parent_message(record: dict) -> str:
    """The block typed into the moved session's former parent."""
    return (
        f"[claunch adopt {record.get('id') or '?'}] session "
        f"{record.get('target') or '?'} (with its subtree) was moved under "
        f"{asker_label(record)} at its request; the user approved it. "
        "It is no longer your child. Your mesh edge to it was kept."
    )


#: ``(child, parent) -> result``: moves ``child`` under ``parent`` as an
#: operator and opens the mesh edges (the reparent route's work). Raises on a
#: refused move. Injected by api.build_app.
MoveFn = Callable[[str, str], Awaitable[dict]]

#: ``record -> bool``: carries a remote request's outcome back to the asking
#: daemon over the mesh relay (``/peer/adopt/outcome``). Injected by
#: api.build_app; True when the asker's daemon took it.
RemoteTellFn = Callable[[dict], Awaitable[bool]]


class AdoptGate:
    """The adoption requests of one daemon, pending and recently settled.

    Everything runs on the daemon's event loop, so there is no lock; the one
    await (the move) is guarded by the ``moving`` state, so a second Approve
    press on the same card finds nothing pending.
    """

    def __init__(
        self,
        *,
        manager,
        path: Optional[Path] = None,
        notify: Optional[Callable[[str, str], bool]] = None,
        move: Optional[MoveFn] = None,
        remote_tell: Optional[RemoteTellFn] = None,
    ) -> None:
        self.manager = manager
        self.path = Path(path) if path is not None else None
        self._notify = notify
        self._move = move
        self._remote_tell = remote_tell
        self.records: Dict[str, dict] = {}
        self._load()

    # ------------------------------------------------------------------ #
    # persistence
    # ------------------------------------------------------------------ #
    def _load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("unreadable %s; starting with no adopt requests", self.path)
            return
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            # A move the previous daemon was in the middle of did not finish
            # with it: put the question back in front of the person.
            if row.get("status") == MOVING:
                row["status"] = PENDING
            self.records[str(row["id"])] = row

    def _save(self) -> None:
        if self.path is None:
            return
        self._trim()
        body = json.dumps(list(self.records.values()), ensure_ascii=False, indent=1)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with atomic.scratch(self.path) as tmp:
                tmp.write_text(body, encoding="utf-8", newline="\n")
                atomic.replace(tmp, self.path)
        except OSError:
            log.exception("could not write %s", self.path)

    def _trim(self) -> None:
        settled = [r for r in self.records.values() if r.get("status") not in OPEN]
        settled.sort(key=lambda r: r.get("decided_at") or r.get("requested_at") or "")
        for row in settled[:-KEEP_SETTLED] if len(settled) > KEEP_SETTLED else []:
            self.records.pop(row["id"], None)

    # ------------------------------------------------------------------ #
    # the ask
    # ------------------------------------------------------------------ #
    def _get(self, name: str):
        try:
            return self.manager.get(name)
        except Exception:  # noqa: BLE001 -- ManagerError: no such record
            return None

    def _descendants(self, name: str) -> List[str]:
        try:
            return list(self.manager.descendants(name))
        except Exception:  # noqa: BLE001 -- a tree walk never blocks the ask
            return []

    def submit(self, *, session: str, target: str, reason: str = "") -> dict:
        """File ``session``'s adoption of ``target``. Returns the record; the
        same asker's open request for the same target is returned as it is
        (``existing``)."""
        session = str(session or "").strip()
        target = str(target or "").strip()
        if not session:
            raise GateRefused(400, "session (the asking session) is required")
        if not target:
            raise GateRefused(400, "target (the session to adopt) is required")
        if target == session:
            raise GateRefused(400, "a session cannot adopt itself")
        asker = self._get(session)
        if asker is None:
            raise GateRefused(404, f"no session named {session!r}")
        if asker.exited:
            raise GateRefused(400, f"session {session!r} has exited and cannot take children")
        found = self._get(target)
        if found is None:
            raise GateRefused(404, f"no session named {target!r}")
        origin = getattr(_sdef(found), "quick_fork_of", None)
        if origin:
            raise GateRefused(
                403,
                f"{target!r} is a quick-fork of {origin!r}: it belongs to the "
                "person and is not adopted",
            )
        if found.exited:
            raise GateRefused(
                400, f"session {target!r} has exited: there is nothing to adopt"
            )
        if target in self._descendants(session):
            raise GateRefused(
                409,
                f"session {target!r} is already under you: move it with the "
                "'reparent' tool, which needs no approval",
            )
        if session in self._descendants(target):
            raise GateRefused(
                400,
                f"you are under {target!r}: adopting it would make a cycle",
            )
        self.reconcile()
        for row in self.records.values():
            if row.get("target") != target or row.get("status") not in OPEN:
                continue
            if row.get("session") == session:
                return {**row, "existing": True}
            raise GateRefused(
                409,
                f"session {row.get('session')!r} already asked to adopt "
                f"{target!r} (request {row.get('id')}); it waits for the user",
            )
        record = {
            "id": secrets.token_hex(6),
            "session": session,
            "target": target,
            "reason": clean_reason(reason),
            "requested_at": _utcnow(),
            "status": PENDING,
            "target_role": str(getattr(_sdef(found), "role", "") or ""),
            "target_parent": getattr(_sdef(found), "parent", None),
            "target_cwd": getattr(_sdef(found), "cwd", "") or "",
            "decided_by": None,
            "decided_at": None,
        }
        self.records[record["id"]] = record
        self._save()
        return dict(record)

    def submit_remote(self, *, session: str, machine: str, mesh: str,
                      target: str, reason: str = "", host: str = "") -> dict:
        """File the adoption of local ``target`` by ``session`` on host
        ``machine`` (claunch-oyrb6.2). The relay already checked the link
        token and that both are members of ``mesh``
        (``MeshManager.peer_adopt_accept``). ``host`` is this daemon's own
        mesh machine id, named back to the asker in the outcome.

        The asker is not looked up here: it is not a session of this daemon,
        and a local session with its name is somebody else. So the subtree
        checks of :meth:`submit` do not apply -- nothing here is under a
        session on another host -- and the one cycle this host can see (the
        target already being the asker's remote child) is refused as moot.
        """
        session = str(session or "").strip()
        machine = str(machine or "").strip()
        mesh = str(mesh or "").strip()
        target = str(target or "").strip()
        if not session or not machine or not mesh:
            raise GateRefused(400, "a remote adoption needs the asking session, "
                                   "its machine and the mesh")
        if not target:
            raise GateRefused(400, "target (the session to adopt) is required")
        found = self._get(target)
        if found is None:
            raise GateRefused(404, f"no session named {target!r}")
        origin = getattr(_sdef(found), "quick_fork_of", None)
        if origin:
            raise GateRefused(
                403,
                f"{target!r} is a quick-fork of {origin!r}: it belongs to the "
                "person and is not adopted",
            )
        if found.exited:
            raise GateRefused(
                400, f"session {target!r} has exited: there is nothing to adopt"
            )
        from .. import parent_ref

        now = parent_ref.remote_of_sdef(_sdef(found))
        if now is not None and now.session == session and now.machine == machine:
            raise GateRefused(409, f"session {target!r} is already your child")
        self.reconcile()
        for row in self.records.values():
            if row.get("target") != target or row.get("status") not in OPEN:
                continue
            theirs = _remote(row)
            if row.get("session") == session and theirs \
                    and theirs.get("machine") == machine:
                return {**row, "existing": True}
            raise GateRefused(
                409,
                f"session {asker_label(row)!r} already asked to adopt "
                f"{target!r} (request {row.get('id')}); it waits for the user",
            )
        record = {
            "id": secrets.token_hex(6),
            "session": session,
            "remote": {"machine": machine, "mesh": mesh},
            # this daemon's own mesh machine id, for the asker's outcome line
            "host": str(host or "").strip() or None,
            "target": target,
            "reason": clean_reason(reason),
            "requested_at": _utcnow(),
            "status": PENDING,
            "target_role": str(getattr(_sdef(found), "role", "") or ""),
            "target_parent": parent_ref.previous_label(_sdef(found)),
            "target_cwd": getattr(_sdef(found), "cwd", "") or "",
            "decided_by": None,
            "decided_at": None,
        }
        self.records[record["id"]] = record
        self._save()
        return dict(record)

    # ------------------------------------------------------------------ #
    # reading
    # ------------------------------------------------------------------ #
    def _moot_reason(self, row: dict) -> Optional[str]:
        """Why a pending request can no longer be carried out, or None. A
        session the manager does not know is left alone: right after a daemon
        start the restore may not have put it back yet."""
        for who, field in self._local_fields(row):
            name = row.get(field) or ""
            found = self._get(name)
            if found is not None and _gone(found):
                return f"{who} {name} has exited"
        return None

    @staticmethod
    def _local_fields(row: dict):
        """The record's sessions that live on this daemon: a remote asker is
        not one of them, whatever a local session is called."""
        if _remote(row):
            return (("session", "target"),)
        return (("asking session", "session"), ("session", "target"))

    def reconcile(self) -> None:
        """Close the pending requests whose asker or target exited."""
        changed = []
        for row in self.records.values():
            if row.get("status") != PENDING:
                continue
            note = self._moot_reason(row)
            if note:
                self._close_moot(row, note)
                changed.append(row)
        if changed:
            self._save()
            for row in changed:
                self._tell(row)

    def _close_moot(self, row: dict, note: str) -> None:
        row["status"] = MOOT
        row["decided_by"] = "daemon"
        row["decided_at"] = _utcnow()
        row["note"] = note

    def list(self) -> List[dict]:
        self.reconcile()
        rows = sorted(
            self.records.values(),
            key=lambda r: (r.get("status") not in OPEN, r.get("requested_at") or ""),
        )
        return [dict(r) for r in rows]

    def get(self, rid: str) -> Optional[dict]:
        self.reconcile()
        row = self.records.get(rid)
        return dict(row) if row is not None else None

    # ------------------------------------------------------------------ #
    # the settlement
    # ------------------------------------------------------------------ #
    async def approve(self, rid: str, *, decided_by: str = "web") -> Optional[dict]:
        """Move the target under the asker. None when ``rid`` is not pending."""
        row = self.records.get(rid)
        if row is None or row.get("status") != PENDING:
            return None
        remote = _remote(row)
        if self._move is None and not remote:
            raise GateRefused(503, "this daemon cannot move sessions from the gate")
        # The wait has no deadline, so the world may have moved on: read it
        # again now, at the moment the answer acts.
        note = self._moot_reason(row)
        for who, field in self._local_fields(row):
            if note:
                break
            found = self._get(row.get(field) or "")
            if found is None:
                note = f"{who} {row.get(field)} no longer exists"
            elif found.exited:
                note = f"{who} {row.get(field)} has exited"
        if note:
            self._close_moot(row, note)
            row["decided_by"] = decided_by
            self._save()
            self._tell(row)
            return dict(row)
        row["status"] = MOVING
        row["previous"] = self._parent_of(row["target"])
        if remote:
            row["previous_local"] = bool(
                getattr(_sdef(self._get(row["target"])), "parent", None))
        try:
            if remote:
                info = self.manager.adopt_remote(
                    row["target"], row["session"], remote["machine"],
                    remote.get("mesh") or "")
            else:
                info = await self._move(row["target"], row["session"])
        except Exception as exc:  # noqa: BLE001 -- reported to the asker
            row["status"] = FAILED
            row["error"] = str(exc) or type(exc).__name__
        else:
            info = info or {}
            row["status"] = APPROVED
            row["previous"] = info.get("previous", row.get("previous"))
            row["depth"] = info.get("depth")
            row["connected"] = info.get("connected") or []
        row["decided_by"] = decided_by
        row["decided_at"] = _utcnow()
        self._save()
        self._tell(row)
        if row["status"] == APPROVED:
            self._tell_moved(row)
        return dict(row)

    def reject(self, rid: str, *, decided_by: str = "web") -> Optional[dict]:
        row = self._settle(rid, REJECTED, decided_by)
        if row is not None:
            self._tell(self.records[rid])
        return row

    def withdraw(self, rid: str, *, session: str) -> Optional[dict]:
        """The asker takes its request back; nobody else may."""
        row = self.records.get(rid)
        if row is None or row.get("status") != PENDING:
            return None
        if str(session or "") != row.get("session"):
            raise GateRefused(
                403, f"only {row.get('session') or 'the asker'} can withdraw {rid}"
            )
        return self._settle(rid, WITHDRAWN, str(session))

    def _settle(self, rid: str, status: str, decided_by: str) -> Optional[dict]:
        row = self.records.get(rid)
        if row is None or row.get("status") != PENDING:
            return None
        row["status"] = status
        row["decided_by"] = decided_by
        row["decided_at"] = _utcnow()
        self._save()
        return dict(row)

    def _parent_of(self, name: str) -> Optional[str]:
        from .. import parent_ref

        found = self._get(name)
        return parent_ref.previous_label(_sdef(found)) if found is not None else None

    def _say(self, to: str, message: str) -> bool:
        if self._notify is None or not to:
            return False
        try:
            return bool(self._notify(to, message))
        except Exception:  # noqa: BLE001 -- the answer stands without the note
            log.exception("could not tell %s about an adopt request", to)
            return False

    def _tell(self, row: dict) -> None:
        if not row.get("session"):
            return
        if _remote(row):
            # Never typed into a local session of the asker's name: the
            # outcome goes back over the relay, to the daemon that asked.
            self._tell_remote(row)
            return
        if self._notify is None:
            return
        row["told"] = self._say(row["session"], outcome_message(row))

    def _tell_remote(self, row: dict) -> None:
        if self._remote_tell is None:
            row["told"] = False
            return
        import asyncio

        snapshot = dict(row)

        async def send() -> None:
            try:
                told = bool(await self._remote_tell(snapshot))
            except Exception:  # noqa: BLE001 -- the answer stands without it
                log.exception("could not relay adopt outcome %s", snapshot.get("id"))
                told = False
            live = self.records.get(snapshot.get("id") or "")
            if live is not None:
                live["told"] = told
                self._save()

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            row["told"] = False
            return
        loop.create_task(send())

    def _tell_moved(self, row: dict) -> None:
        row["told_target"] = self._say(row.get("target") or "", adopted_message(row))
        previous = row.get("previous")
        local_previous = row.get("previous_local", True) if _remote(row) else True
        if previous and local_previous and (
                _remote(row) or previous != row.get("session")):
            row["told_previous"] = self._say(previous, former_parent_message(row))
        self._save()


def pending_reply(record: dict) -> dict:
    """What the adopt route answers: nothing moved yet, and how the asker
    hears the answer."""
    return {
        "pending": True,
        "adopt_request": record.get("id"),
        "target": record.get("target"),
        "existing": bool(record.get("existing")),
        "note": (
            "an adoption waits for a person, with no deadline: the request "
            f"{record.get('id')} is on the web UI's notification card. Nothing "
            "has moved. The answer is typed into this terminal as a "
            "[claunch adopt-request] block -- do not poll, and do not ask again."
        ),
    }


def path(base: Optional[Path] = None) -> Path:
    from . import paths

    return (Path(base) if base is not None else paths.daemon_dir()) / FILE
