"""The milestone queue (claunch-ptgkg): milestone specs waiting their turn.

A person uploads a milestone spec (the file gds6 exports) on the Fleet page's
status tab and puts it in the queue. The queue holds the spec's text, not a
board write: enqueue only checks it (the same ``workspec.load`` /
``workspec.validate`` as the 명세 import's check) and refuses a second row for a
spec name that is still waiting or running. When a row's turn comes the
daemon imports it -- the same executor the Fleet page's 명세 import uses -- and the import ends
with the Fleet launch proposal it always files for a milestone spec
(``fleet_api.import_proposal``). Launching stays the person's: the queue
never presses Launch (``fleet.launch`` is a person's action, docs/fleet.md 6).

Decisions (plan of s6451-aj, approved by the user in th-dbcdf0 m-d3d9b866):

- d-store: the queue is this file, ``<launcher home>/fleet/milestone-queue.json``.
  Reordering and removing leave nothing on any board.
- d-pick: the daemon picks the next row when the running one's milestone is
  finished (``milestone.state`` answers ``next == "done"``: every scope and
  the human check closed -- and, since claunch-f92qg, not a check closed
  with no approval record and nothing landed), checked every
  :data:`TICK_SECONDS`. A person can
  also move on by hand (:meth:`MilestoneQueue.advance`) when a scheduler
  stopped without closing its epic.
- d-auto: the turn ends in a proposal, never in a launch.

Rows, in queue order::

    queued -> starting -> running -> done
                     \\-> failed      (import or proposal refused; ``error``)
    running -> failed                 (its proposal was declined or withdrawn)

``starting`` is the import in flight; a daemon that stops mid-import leaves
it there and :meth:`MilestoneQueue._load` puts it back to ``queued``.

The store does no board or network work itself: :meth:`tick` takes the
three questions it needs answered (is a milestone running outside the queue,
start this row, is this row's milestone finished) as callables, so the
order, the refusals and the turn rule are tested without a board.
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .. import atomic, workspec

log = logging.getLogger(__name__)

FILE = "milestone-queue.json"
#: How often the daemon looks whether the running milestone is finished.
TICK_SECONDS = 60

QUEUED = "queued"
STARTING = "starting"
RUNNING = "running"
DONE = "done"
FAILED = "failed"

#: A spec name in one of these blocks a second enqueue of the same name.
ACTIVE = (QUEUED, STARTING, RUNNING)
STATUSES = (QUEUED, STARTING, RUNNING, DONE, FAILED)
#: Finished rows kept for the page.
KEEP_FINISHED = 30
MAX_TEXT = 512 * 1024


class QueueRefused(Exception):
    """A request the queue will not take; ``status`` is the HTTP answer."""

    def __init__(self, status: int, message: str, **extra) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra


def _stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def path(base: Optional[Path] = None) -> Path:
    if base is None:
        from .. import config
        base = config.launcher_home()
    return Path(base) / "fleet" / FILE


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def parse(text, workspace: str = "") -> Tuple[Optional[dict], List[str]]:
    """The spec in ``text`` as a milestone spec ready to queue, or why not.

    The same reading as ``POST /api/spec/check`` (load, validate, the body's
    workspace filling one the spec does not name), plus the one thing the
    queue adds: only a milestone spec (one with a ``planner`` block) has a
    turn to wait for."""
    if not isinstance(text, str) or not text.strip():
        return None, ["'yaml' must be the spec's text"]
    if len(text) > MAX_TEXT:
        return None, [f"the spec is larger than {MAX_TEXT} bytes"]
    try:
        doc = workspec.load(text)
    except workspec.SpecError as exc:
        return None, [str(exc)]
    errs = workspec.validate(doc)
    if errs:
        return None, errs
    if not doc.get("planner"):
        return None, ["only a milestone spec (with a 'planner' block) can be queued; "
                      "import other specs from the Fleet page's 명세 import"]
    # The queue starts a turn without a person (d-auto: it imports and files a
    # proposal, it never launches). A spec that would start sessions on import
    # -- agents, or a leader it spawns or joins -- would do exactly that, under
    # the person's authority, at a moment nobody chose (claunch-ptgkg review).
    agents = [a.get("id", "?") for a in workspec._list(doc, "agents")]
    if agents:
        return None, [f"a queued milestone spec must not declare agents ({', '.join(agents)}): "
                      "its turn starts without a person, so it may not spawn sessions; "
                      "the Fleet proposal is the launch"]
    mode = (doc.get("leader") or {}).get("mode", "ask")
    if mode != "none":
        return None, [f"a queued milestone spec needs leader.mode: none (it has {mode!r}): "
                      "its turn starts without a person to choose or start a leader"]
    chosen = str(workspace or "")
    named = str(doc.get("workspace") or "")
    if chosen and named and chosen != named:
        return None, [f"the spec names workspace {named!r}; the body's {chosen!r} "
                      "would contradict it"]
    if chosen:
        doc = {**doc, "workspace": chosen}
    if not doc.get("workspace"):
        return None, ["this spec names no workspace: choose the registered workspace "
                      "whose board the import writes to"]
    return doc, []


class MilestoneQueue:
    """The queue of one daemon. ``path`` None keeps it in memory (tests)."""

    def __init__(self, *, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path is not None else None
        self.rows: List[dict] = []
        self._lock = threading.RLock()
        #: Why the head row is not starting, as the last tick saw it.
        self.wait = ""
        self._load()

    # ------------------------------------------------------------ storage
    def _load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("milestone queue %s unreadable: %s", self.path, exc)
            return
        rows = [r for r in (data.get("rows") or []) if isinstance(r, dict)
                and r.get("status") in STATUSES]
        for r in rows:
            if r["status"] == STARTING:   # the daemon stopped mid-import
                r["status"] = QUEUED
        self.rows = rows

    def _save(self) -> None:
        finished = [r for r in self.rows if r["status"] in (DONE, FAILED)]
        drop = {id(r) for r in finished[:-KEEP_FINISHED]} if len(finished) > KEEP_FINISHED else set()
        self.rows = [r for r in self.rows if id(r) not in drop]
        if self.path is None:
            return
        body = json.dumps({"rows": self.rows}, ensure_ascii=False, indent=1)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with atomic.scratch(self.path) as tmp:
                tmp.write_text(body, encoding="utf-8", newline="\n")
                atomic.replace(tmp, self.path)
        except OSError:
            log.exception("could not write %s", self.path)

    # ------------------------------------------------------------ reads
    def list(self) -> List[dict]:
        """The rows in queue order, without the spec text."""
        with self._lock:
            return [self._view(r) for r in self.rows]

    def get(self, rid: str) -> Optional[dict]:
        with self._lock:
            row = self._find(rid)
            return dict(row) if row else None

    @staticmethod
    def _view(row: dict) -> dict:
        out = {k: v for k, v in row.items() if k != "yaml"}
        out["size"] = len(row.get("yaml") or "")
        return out

    def _find(self, rid: str) -> Optional[dict]:
        return next((r for r in self.rows if r["id"] == rid), None)

    def running(self) -> Optional[dict]:
        with self._lock:
            return next((dict(r) for r in self.rows if r["status"] in (STARTING, RUNNING)), None)

    def next_queued(self) -> Optional[dict]:
        with self._lock:
            return next((dict(r) for r in self.rows if r["status"] == QUEUED), None)

    # ------------------------------------------------------------ writes
    def enqueue(self, *, text: str, doc: dict, by: str, profile: str = "",
                filename: str = "") -> dict:
        """Add a checked milestone spec at the end. A spec name that is
        still queued, starting or running is refused (409): the same
        milestone has one turn."""
        name = str(doc.get("name") or "")
        with self._lock:
            dup = next((r for r in self.rows if r["name"] == name and r["status"] in ACTIVE), None)
            if dup is not None:
                raise QueueRefused(409, f"명세 {name} 는 이미 대기열에 있다({dup['id']}, {dup['status']})",
                                   duplicate=dup["id"])
            row = {"id": "mq-" + secrets.token_hex(4), "name": name,
                   "title": str(doc.get("title") or ""),
                   "workspace": str(doc.get("workspace") or ""),
                   "project": str(doc.get("project") or ""),
                   "profile": str(profile or ""), "filename": str(filename or ""),
                   "fingerprint": fingerprint(text), "yaml": text,
                   "status": QUEUED, "by": by, "queued_at": _stamp(),
                   "started_at": "", "finished_at": "", "epic": "",
                   "proposal": "", "error": "", "note": ""}
            self.rows.append(row)
            self._save()
            return self._view(row)

    def move(self, rid: str, to) -> List[dict]:
        """Move a queued row ``up``/``down`` or to index ``to`` among the
        queued rows. Started and finished rows keep their place."""
        with self._lock:
            row = self._find(rid)
            if row is None:
                raise QueueRefused(404, "no queue row with that id")
            if row["status"] != QUEUED:
                raise QueueRefused(409, f"{rid} 는 {row['status']} 상태라 순서를 바꿀 수 없다")
            queued = [r for r in self.rows if r["status"] == QUEUED]
            at = queued.index(row)
            if to == "up":
                dest = at - 1
            elif to == "down":
                dest = at + 1
            elif isinstance(to, int) and not isinstance(to, bool):
                dest = to
            else:
                raise QueueRefused(400, "'to' must be 'up', 'down' or an index")
            dest = max(0, min(dest, len(queued) - 1))
            if dest != at:
                queued.insert(dest, queued.pop(at))
                slots = iter(queued)
                self.rows = [next(slots) if r["status"] == QUEUED else r for r in self.rows]
                self._save()
            return [self._view(r) for r in self.rows]

    def remove(self, rid: str) -> dict:
        """Take a row out. A row whose import is in flight or whose
        milestone is running is refused: its board work and proposal are
        already out there."""
        with self._lock:
            row = self._find(rid)
            if row is None:
                raise QueueRefused(404, "no queue row with that id")
            if row["status"] in (STARTING, RUNNING):
                raise QueueRefused(409, f"{rid} 는 {row['status']} 상태라 뺄 수 없다 — "
                                        "끝나면 done 이 되고, 다음으로 넘기려면 「다음 시작」을 쓴다")
            self.rows.remove(row)
            self._save()
            return self._view(row)

    def _set(self, row: dict, **fields) -> None:
        row.update(fields)
        self._save()

    # ------------------------------------------------------------ turns
    def tick(self, *, start: Callable[[dict], dict],
             finished: Callable[[dict], Tuple[bool, str]],
             outside: Callable[[], str] = lambda: "") -> dict:
        """One look at the head of the queue.

        ``finished(row)`` answers (finished?, why) for a running row: its
        milestone is done, or its proposal was declined (then the row
        fails with ``why``). ``outside()`` names a milestone running that
        the queue did not start ("" when none): the head waits for it.
        ``start(row)`` imports the row's spec and files its proposal,
        answering ``{ok, epic?, proposal?, error?}``.

        Answers ``{"moved": <what happened>, "wait": <why the head waits>}``."""
        with self._lock:
            cur = next((r for r in self.rows if r["status"] in (STARTING, RUNNING)), None)
            if cur is not None and cur["status"] == STARTING:
                self.wait = f"{cur['name']} import 중"
                return {"moved": "", "wait": self.wait}
            if cur is not None:
                try:
                    done, why = finished(dict(cur))
                except Exception as exc:  # an unreadable board keeps the turn
                    done, why = False, f"{cur['name']} 상태를 읽지 못했다: {exc}"
                if not done:
                    self.wait = why or f"{cur['name']} 진행 중"
                    return {"moved": "", "wait": self.wait}
                if why:   # finished without the milestone: the proposal was declined
                    self._set(cur, status=FAILED, finished_at=_stamp(), error=why)
                else:
                    self._set(cur, status=DONE, finished_at=_stamp())
            head = next((r for r in self.rows if r["status"] == QUEUED), None)
            if head is None:
                self.wait = ""
                return {"moved": "done" if cur else "", "wait": ""}
            busy = outside()
            if busy:
                self.wait = busy
                return {"moved": "done" if cur else "", "wait": busy}
            self._set(head, status=STARTING, started_at=_stamp(), error="")
            row = dict(head)
        # The import runs outside the lock: the page can still read the queue.
        try:
            got = start(row) or {}
        except Exception as exc:
            got = {"ok": False, "error": str(exc)}
        with self._lock:
            head = self._find(row["id"])
            if head is None:   # cannot happen: a starting row cannot be removed
                return {"moved": "started", "wait": ""}
            if got.get("ok"):
                self._set(head, status=RUNNING, epic=str(got.get("epic") or ""),
                          proposal=str(got.get("proposal") or ""),
                          note=str(got.get("note") or ""))
                self.wait = ""
                return {"moved": "started", "wait": ""}
            self._set(head, status=FAILED, finished_at=_stamp(),
                      error=str(got.get("error") or "import failed"))
            self.wait = ""
            return {"moved": "failed", "wait": ""}

    def starting(self, name: str) -> Optional[dict]:
        """The row importing spec ``name`` right now, or None."""
        with self._lock:
            row = next((r for r in self.rows
                        if r["status"] == STARTING and r.get("name") == name), None)
            return self._view(row) if row else None

    def end_deleted(self, name: str, why: str) -> List[dict]:
        """Spec ``name``'s issues were deleted from the board (claunch-0h6d4):
        its running row cannot finish -- its epic is gone -- so it fails with
        ``why``. A queued row is left queued: its turn imports the spec
        again, which is what a deletion is for. Answers the rows ended."""
        with self._lock:
            ended = []
            for row in self.rows:
                if row["status"] == RUNNING and row.get("name") == name:
                    self._set(row, status=FAILED, finished_at=_stamp(), error=why)
                    ended.append(self._view(row))
            return ended

    def advance(self, *, by: str) -> Optional[dict]:
        """A person's 「다음 시작」: the running row is marked done by hand
        (its scheduler stopped without closing its epic, or the person
        moves on). The next :meth:`tick` starts the next queued row.
        Answers the row that was ended, or None when nothing ran."""
        with self._lock:
            cur = next((r for r in self.rows if r["status"] == RUNNING), None)
            if cur is None:
                return None
            self._set(cur, status=DONE, finished_at=_stamp(),
                      note=f"{by} 가 다음 마일스톤으로 넘겼다")
            return self._view(cur)
