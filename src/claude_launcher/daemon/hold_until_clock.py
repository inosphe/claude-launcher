"""The daemon releases a ``HOLD-UNTIL`` when its prerequisite lands (claunch-wq4z6).

A landing-order hold used to rest on a parent session remembering to lift it
(``gds6-630f.3`` sat held behind ``gds6-630f.1`` until the user asked). A
session now writes ``HOLD-UNTIL: <prerequisite> merged @ <tip> -- <reason>``
(``claude_launcher/hold_until.py``) and this clock watches the prerequisite:

* it closes as ``merged <hash>``: the clock writes
  ``CLEARED: hold @ <tip> -- <prerequisite> merged <hash> (daemon)`` on the
  held issue, signed with the author :data:`hold_until.DAEMON_AUTHOR`, and
  tells the session that wrote the marker (its spawn parent when that session
  is gone, a thread message to the user when neither is live);
* it closes without ``merged``: nothing is released. The clock writes
  ``PREREQ CLOSED UNMERGED @ <tip> -- ...`` once and tells the same
  recipient. The comment is also what keeps the notice from repeating after a
  restart;
* a plain ``HOLD:`` is never released here. The clock only lists it.

It does not wake the assignee or start a round: that is the receiving
session's decision.

Reading cost. One board listing per board (``Board.issues``, shared and cached
across readers) tells which issues changed and how many comments each has.
Comments are read only for an issue whose ``updated_at`` or comment count
differs from the last pass, at most :data:`MAX_READS` per pass and
:data:`READ_CONCURRENCY` at a time, as awaited subprocess calls: nothing here
blocks the event loop. The unresolved holds found are kept and re-checked
against the listing on every pass, so a prerequisite that closes needs no
comment read at all.

Restart (claunch-wq4z6.2). The change keys (``_seen``) and the holds found
(``_holds``) are written to ``<daemon dir>/hold-until-scan.json`` at the end of
a pass whose content changed (one atomic write per pass at most) and read back
at boot, so a restarted daemon reads only the issues whose key differs from the
stored one. Without that file (missing, unreadable, another ``version``) every
open issue that has comments is read, :data:`MAX_READS` at a time, and
``Clock.snapshot()['unread']`` says how many still wait. The file only decides
which comments to read: a release is still judged from the current listing
every pass and from a fresh comment read right before it is written. An issue
whose daemon mark has no notice recorded yet is left out of the file, so the
next boot reads it again and announces it.

Every board the daemon knows is watched (the same list the Beads tab shows).
A prerequisite is looked up on the held issue's own board: boards cannot
depend on each other, so a prerequisite id absent from that board is reported
``missing`` and never released.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from .. import atomic
from .. import hold_until as hu
from .. import store as cfg_store

log = logging.getLogger("claunch.daemon.hold_until_clock")

#: Seconds between passes and the first pass's delay after boot.
TICK = 60.0
INITIAL = 20.0
#: The shortest ``hold_until_interval`` the web setting accepts: a pass reads
#: every board, so a shorter wait would keep the daemon polling them.
MIN_INTERVAL = 5.0
#: Comment reads per pass, and how many run at once.
MAX_READS = 40
READ_CONCURRENCY = 4
#: The marker the daemon writes when a prerequisite closed with no merge.
UNMERGED = "PREREQ CLOSED UNMERGED"
#: The ``version`` of ``hold-until-scan.json``; another value is ignored.
SCAN_VERSION = 1
SCAN_FILE = "hold-until-scan.json"
_DONE = ("closed", "tombstone")

#: Row ``state`` values of the held-landing list.
WAITING = "waiting"          # prerequisite still open
RELEASABLE = "releasable"    # prerequisite merged, no release written yet
UNMERGED_STATE = "unmerged"  # prerequisite closed without a merge
MISSING = "missing"          # prerequisite not on this board
PLAIN_HOLD = "plain"         # a HOLD: nobody releases automatically


def config(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg = cfg_store.daemon_config() if cfg is None else cfg
    try:
        interval = float(cfg.get("hold_until_interval") or TICK)
    except (TypeError, ValueError):
        interval = TICK
    return {"enabled": bool(cfg.get("hold_until_clock", True)),
            "interval": interval if interval > 0 else TICK}


class MemoryNotified:
    """The record of releases already announced, in memory (tests)."""

    def __init__(self) -> None:
        self._keys: set = set()

    def has(self, key: str) -> bool:
        return key in self._keys

    def add(self, key: str) -> None:
        self._keys.add(key)


class NotifiedLog(MemoryNotified):
    """The same record, kept in ``<daemon dir>/hold-until-notified.jsonl``.

    Append-only (``journal``): a restart reads it back, so a release the
    previous daemon already announced is not announced again, and one whose
    comment landed but whose notice did not go out is found by its missing
    entry."""

    def __init__(self, path=None) -> None:
        super().__init__()
        from .. import journal
        from . import paths

        self.path = path or (paths.daemon_dir() / "hold-until-notified.jsonl")
        self._keys = {str(e.get("key")) for e in journal.read(self.path, events=["notified"])}

    def add(self, key: str) -> None:
        from datetime import datetime, timezone

        from .. import journal

        super().add(key)
        journal.append(self.path, "notified", {"key": key},
                       at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))


def _change_key(issue: Dict[str, Any]) -> Tuple[str, int]:
    return (str(issue.get("updated_at") or ""), int(issue.get("comment_count") or 0))


def unmerged_text(hold: hu.Hold, prereq: Dict[str, Any]) -> str:
    return (f"{UNMERGED} @ {hold.tip} — {hold.prereq} closed without a merge "
            f"({str(prereq.get('close_reason') or 'no reason given').strip()[:160]}); "
            f"nothing was released")


def _state(hold: hu.Hold, prereq: Optional[Dict[str, Any]]) -> str:
    if hold.kind == hu.PLAIN:
        return PLAIN_HOLD
    if prereq is None:
        return MISSING
    if str(prereq.get("status")) not in _DONE:
        return WAITING
    return RELEASABLE if hu.merged_hash(prereq.get("close_reason")) else UNMERGED_STATE


class Clock:
    """One pass every ``hold_until_interval`` seconds over every board.

    The board, the comment reads/writes, the session lookups and the thread
    store are injected so a test runs the pass without a daemon."""

    def __init__(self, *, boards: Callable[[], Awaitable[List[Any]]],
                 issues: Callable[[Any], Awaitable[List[Dict[str, Any]]]],
                 comments: Callable[[Any, str], Awaitable[List[Dict[str, Any]]]],
                 write: Callable[[Any, str, str], Awaitable[Any]],
                 notify: Callable[[Any, Dict[str, Any], hu.Hold, str, str], Any],
                 cfg: Optional[Dict[str, Any]] = None,
                 interval: Optional[float] = None, initial: Optional[float] = None,
                 max_reads: int = MAX_READS, notified: Any = None,
                 scan_path: Any = None):
        self.boards, self.issues, self.comments = boards, issues, comments
        self.write, self.notify = write, notify
        #: Releases already announced (``has``/``add``).
        self.notified = notified if notified is not None else MemoryNotified()
        #: ``(board, issue) -> comments`` of an issue the daemon has written a
        #: mark on, until its notices are confirmed.
        self._marked: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        self.cfg = cfg
        self.interval = interval
        self.initial = INITIAL if initial is None else initial
        self.max_reads = max_reads
        self.task: Optional[asyncio.Task] = None
        #: ``(board, issue) -> change key`` of the last comment read.
        self._seen: Dict[Tuple[str, str], Tuple[str, int]] = {}
        #: ``(board, issue) -> unresolved holds`` found by that read.
        self._holds: Dict[Tuple[str, str], List[hu.Hold]] = {}
        #: ``(board, issue) -> comments`` of that read, for the duplicate check.
        self._comments: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        self._rows: List[Dict[str, Any]] = []
        self._unread = 0
        self.last: Optional[Dict[str, Any]] = None
        #: Issues whose daemon mark is not announced yet: not persisted.
        self._owed: set = set()
        self.scan_path = scan_path
        self._saved: Optional[str] = None
        if scan_path is not None:
            self._load_scan()

    # -- lifecycle -------------------------------------------------------------
    def start(self) -> None:
        if self.task is None:
            self.task = asyncio.get_running_loop().create_task(
                self._run(), name="hold-until-clock")

    async def shutdown(self) -> None:
        task, self.task = self.task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _run(self) -> None:
        if self.initial > 0:
            await asyncio.sleep(self.initial)
        while True:
            try:
                self.last = await self.pass_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 -- one bad pass must not end the clock
                log.exception("hold-until pass failed")
            await asyncio.sleep(self.interval or config(self.cfg)["interval"])

    # -- the list the web reads --------------------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        return {"rows": [dict(r) for r in self._rows], "unread": self._unread,
                "at": (self.last or {}).get("at")}

    # -- one pass ------------------------------------------------------------------
    async def pass_once(self) -> Dict[str, Any]:
        record: Dict[str, Any] = {"at": time.time(), "released": [], "unmerged": [],
                                  "errors": []}
        if not config(self.cfg)["enabled"]:
            record["skipped"] = "hold_until_clock is off"
            return record
        rows: List[Dict[str, Any]] = []
        unread = 0
        budget = self.max_reads
        names: set = set()
        for board in await self.boards():
            name = str(board)
            names.add(name)
            try:
                listing = await self.issues(board)
            except Exception as exc:  # noqa: BLE001 -- one unreadable board does not stop the rest
                record["errors"].append(f"{name}: {exc}")
                continue
            by_id = {str(i.get("id")): i for i in listing if isinstance(i, dict)}
            live = {k for k in (*self._holds, *self._seen) if k[0] == name}
            todo = []
            for iid, issue in by_id.items():
                key = (name, iid)
                live.discard(key)
                if str(issue.get("status")) in _DONE:
                    self._holds.pop(key, None)
                    self._seen.pop(key, None)
                elif (issue.get("comment_count") or 0) > 0 \
                        and self._seen.get(key) != _change_key(issue):
                    todo.append(iid)
            for key in live:                       # the issue left the listing
                self._holds.pop(key, None)
                self._seen.pop(key, None)
            unread += max(0, len(todo) - budget)
            batch, budget = todo[:budget], max(0, budget - len(todo))
            await self._read(board, name, by_id, batch, record)
            for iid in batch:
                comments = self._marked.pop((name, iid), None)
                if comments is not None:
                    rows += await self._tell_owed(board, name, by_id[iid], comments, record)
            for (bname, iid), found in list(self._holds.items()):
                if bname != name or iid not in by_id:
                    continue
                for hold in found:
                    row = await self._settle(board, name, by_id, iid, hold, record)
                    rows.append(row)
        self._rows, self._unread = rows, unread
        await self._save_scan(names, record)
        return record

    # -- the scan state file ---------------------------------------------------------
    def _load_scan(self) -> None:
        """Read ``_seen``/``_holds`` back; any fault leaves the state empty."""
        try:
            doc = json.loads(atomic.read_text(self.scan_path))
            if not isinstance(doc, dict) or doc.get("version") != SCAN_VERSION:
                return
            seen: Dict[Tuple[str, str], Tuple[str, int]] = {}
            holds: Dict[Tuple[str, str], List[hu.Hold]] = {}
            comments: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
            for e in doc["issues"]:
                key = (str(e["board"]), str(e["issue"]))
                updated, count = e["seen"]
                seen[key] = (str(updated), int(count))
                found = [hu.Hold(kind=str(h["kind"]), author=str(h["author"]),
                                 at=str(h["at"]), index=int(h["index"]),
                                 tip=str(h["tip"]), prereq=str(h["prereq"]),
                                 reason=str(h["reason"])) for h in e["holds"]]
                if found:
                    holds[key] = found
                    comments[key] = [
                        {"author": hu.DAEMON_AUTHOR, "text": f"{UNMERGED} @ {tip}"}
                        for tip in e["unmerged"]]
        except (OSError, ValueError, KeyError, TypeError):
            log.info("hold-until: no usable scan state at %s; reading from scratch",
                     self.scan_path)
            return
        self._seen, self._holds, self._comments = seen, holds, comments

    def _scan_doc(self, names: set) -> str:
        issues = []
        for key, change in sorted(self._seen.items()):
            if key[0] not in names or key in self._owed:
                continue
            found = self._holds.get(key, [])
            issues.append({
                "board": key[0], "issue": key[1], "seen": list(change),
                "holds": [{"kind": h.kind, "author": h.author, "at": h.at,
                           "index": h.index, "tip": h.tip, "prereq": h.prereq,
                           "reason": h.reason} for h in found],
                "unmerged": [h.tip for h in found if self._written(key, UNMERGED, h)]})
        return json.dumps({"version": SCAN_VERSION, "issues": issues},
                          ensure_ascii=False, separators=(",", ":"))

    async def _save_scan(self, names: set, record: Dict[str, Any]) -> None:
        """Write the state when it differs from what the file holds (once a
        pass); a failed write is logged and retried on the next change."""
        if self.scan_path is None:
            return
        for key in [k for k in self._seen if k[0] not in names]:
            self._seen.pop(key, None)       # a board the daemon no longer lists
            self._holds.pop(key, None)
        doc = self._scan_doc(names)
        if doc == self._saved:
            return

        def write() -> None:
            self.scan_path.parent.mkdir(parents=True, exist_ok=True)
            with atomic.scratch(self.scan_path) as tmp:
                tmp.write_text(doc, encoding="utf-8")
                atomic.replace(tmp, self.scan_path)

        try:
            await asyncio.to_thread(write)
            self._saved = doc
        except OSError as exc:
            log.warning("hold-until: scan state not saved: %s", exc)
            record["errors"].append(f"scan state: {exc}")

    async def _read(self, board: Any, name: str, by_id: Dict[str, Dict[str, Any]],
                    ids: List[str], record: Dict[str, Any]) -> None:
        gate = asyncio.Semaphore(READ_CONCURRENCY)

        async def one(iid: str) -> None:
            async with gate:
                try:
                    comments = await self.comments(board, iid)
                except Exception as exc:  # noqa: BLE001
                    record["errors"].append(f"{name}/{iid}: {exc}")
                    return
            key = (name, iid)
            self._seen[key] = _change_key(by_id[iid])
            if self._marks(comments):
                self._marked[key] = comments
            else:
                self._owed.discard(key)
            found = hu.unresolved(comments)
            if found:
                self._holds[key] = found
                # the comments are kept for the settle step's duplicate check
                self._comments[key] = comments
            else:
                self._holds.pop(key, None)
                self._comments.pop(key, None)

        await asyncio.gather(*(one(i) for i in ids))

    async def _settle(self, board: Any, name: str, by_id: Dict[str, Dict[str, Any]],
                      iid: str, hold: hu.Hold, record: Dict[str, Any]) -> Dict[str, Any]:
        issue = by_id[iid]
        prereq = by_id.get(hold.prereq) if hold.kind == hu.UNTIL else None
        state = _state(hold, prereq)
        row = {"board": name, "issue": iid, "title": issue.get("title"),
               "assignee": issue.get("assignee"), "status": issue.get("status"),
               "kind": hold.kind, "tip": hold.tip, "prereq": hold.prereq or None,
               "prereq_status": (prereq or {}).get("status"),
               "held_at": hold.at, "by": hold.author, "reason": hold.reason,
               "state": state, "no_dep": False}
        if hold.kind == hu.UNTIL:
            row["no_dep"] = not self._has_dep(issue)
        key = (name, iid)
        try:
            if state == RELEASABLE:
                # A write that landed but answered with an error would repeat
                # on retry: read the issue's comments once more right before
                # the release is written (once per release) and stand down
                # when the record is there. An unmerged note needs no such
                # read: the cached comments say whether it is written, and a
                # second note is harmless.
                fresh = await self.comments(board, iid)
                self._comments[key] = fresh
                if not any(h.index == hold.index for h in hu.unresolved(fresh)):
                    self._forget(key, hold)
                    self._seen.pop(key, None)
                    owed = await self._tell_owed(board, name, issue, fresh, record)
                    row["state"] = "unnotified" if owed else "released"
                    return row
            if state == RELEASABLE:
                text = hu.daemon_release_text(hold, hu.merged_hash(prereq.get("close_reason")))
                await self.write(board, iid, text)
                record["released"].append(f"{name}/{iid}")
                self._forget(key, hold)
                self._seen.pop(key, None)       # re-read: the release is now a comment
                self._announce(board, name, issue, hold, "released", text, row)
            elif state == UNMERGED_STATE and not self._written(key, UNMERGED, hold):
                text = unmerged_text(hold, prereq)
                await self.write(board, iid, text)
                record["unmerged"].append(f"{name}/{iid}")
                self._seen.pop(key, None)
                self._announce(board, name, issue, hold, "unmerged", text, row)
        except Exception as exc:  # noqa: BLE001 -- a failed write is retried next pass
            record["errors"].append(f"{name}/{iid}: {exc}")
        return row

    @staticmethod
    def _nkey(name: str, iid: str, hold: hu.Hold, kind: str) -> str:
        return f"{name}|{iid}|{hold.tip}|{kind}"

    def _announce(self, board: Any, name: str, issue: Dict[str, Any], hold: hu.Hold,
                  kind: str, text: str, row: Dict[str, Any]) -> None:
        """Tell the receiver once and record it. A notice nobody could take
        stays unrecorded and shows in the list as ``unnotified``."""
        if self.notify(board, issue, hold, kind, text) is False:
            row["state"] = "unnotified"
            return
        self.notified.add(self._nkey(name, str(issue.get("id")), hold, kind))
        if kind == "released":
            row["state"] = "released"

    @staticmethod
    def _marks(comments: List[Dict[str, Any]]) -> List[Tuple[hu.Hold, str, str]]:
        """The daemon's own marks in ``comments``: ``(hold, kind, text)`` for a
        release it wrote or an unmerged-prerequisite note it wrote."""
        out: List[Tuple[hu.Hold, str, str]] = []
        for h in hu.holds(comments):
            if h.kind != hu.UNTIL:
                continue
            rel = hu.releases(h, comments)
            if rel is not None and str(rel.get("author")) == hu.DAEMON_AUTHOR:
                out.append((h, "released", str(rel.get("text") or "")))
                continue
            for c in comments[h.index + 1:]:
                if str(c.get("author")) == hu.DAEMON_AUTHOR and \
                        str(c.get("text") or "").startswith(f"{UNMERGED} @ {h.tip}"):
                    out.append((h, "unmerged", str(c.get("text") or "")))
                    break
        return out

    async def _tell_owed(self, board: Any, name: str, issue: Dict[str, Any],
                         comments: List[Dict[str, Any]], record: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Announce each daemon mark on this issue that has no record yet --
        a release whose comment landed but whose notice did not go out (the
        daemon stopped between the two, or the write answered with an error).
        Writes nothing to the board. The rows returned are the ones nobody
        could be told about."""
        rows: List[Dict[str, Any]] = []
        iid = str(issue.get("id"))
        for hold, kind, text in self._marks(comments):
            if self.notified.has(self._nkey(name, iid, hold, kind)):
                continue
            row = {"board": name, "issue": iid, "title": issue.get("title"),
                   "assignee": issue.get("assignee"), "status": issue.get("status"),
                   "kind": hold.kind, "tip": hold.tip, "prereq": hold.prereq,
                   "prereq_status": "closed", "held_at": hold.at, "by": hold.author,
                   "reason": hold.reason, "state": "released", "no_dep": False}
            self._announce(board, name, issue, hold, kind, text, row)
            record.setdefault("notified", []).append(self._nkey(name, iid, hold, kind))
            if row["state"] == "unnotified":
                rows.append(row)
        (self._owed.add if rows else self._owed.discard)((name, iid))
        return rows

    @staticmethod
    def _has_dep(issue: Dict[str, Any]) -> bool:
        return int(issue.get("dependency_count") or 0) > 0

    def _forget(self, key: Tuple[str, str], hold: hu.Hold) -> None:
        left = [h for h in self._holds.get(key, []) if h is not hold]
        if left:
            self._holds[key] = left
        else:
            self._holds.pop(key, None)

    def _written(self, key: Tuple[str, str], marker: str, hold: hu.Hold) -> bool:
        """Whether the daemon already wrote ``marker`` for this tip."""
        needle = f"{marker} @ {hold.tip}"
        return any(str(c.get("author")) == hu.DAEMON_AUTHOR
                   and str(c.get("text") or "").startswith(needle)
                   for c in self._comments.get(key, []))


# --------------------------------------------------------------------------- #
# the daemon's wiring: real board, sessions and threads
# --------------------------------------------------------------------------- #
def notice_text(root: Any, issue: Dict[str, Any], hold: hu.Hold, kind: str, text: str) -> str:
    """The notice a session or the user receives. Four lines at most: the
    issue and tip, what happened, and the one thing the receiver decides."""
    iid = issue.get("id")
    # First line names the daemon: a user notice is stored as an agent message
    # of the marker author's thread, and must not read as that session's own.
    if kind == "released":
        head = f"claunch-daemon: {iid} 보류 해제 — {hold.prereq} merged"
        what = f"선행 {hold.prereq}가 merged로 닫혀 데몬이 보류(@ {hold.tip})를 해제했다(CLEARED 코멘트)."
        todo = ("착지를 이어 갈지는 이 이슈의 담당자(또는 이 세션)가 정한다 — "
                "데몬은 세션을 깨우거나 새 회차를 주지 않았다.")
    else:
        head = f"claunch-daemon: {iid} 보류 유지 — {hold.prereq}가 merged 없이 닫힘"
        what = f"선행 {hold.prereq}가 merged 없이 닫혔다. 보류(@ {hold.tip})는 풀리지 않았다."
        todo = "보류를 풀지, 다른 선행으로 바꿀지 정한다."
    return f"{head}\n{what}\n{todo}\nboard: {root} — `claunch beads comments {iid}`"


def install(app) -> "Clock":
    """Build the clock for this daemon (started by the caller).

    Recipient order: the session that wrote the marker when it is live, else
    its spawn parent when live, else the user -- a thread message that the
    dashboard turns into a notice card (an ``agent`` message of the marker
    author's thread that names ``@user``; a ``system`` message would draw no
    card, ``threads.store.rail`` counts only agent messages)."""
    import os

    from .. import workspaces
    from ..threads import store as thread_store

    board = app["beads"]
    manager = app["manager"]

    async def boards() -> List[Any]:
        extra = [os.getcwd()] + [w.path for w in workspaces.list_all() if w.exists()]
        _, order = await board._group_by_root(list(manager.list()), extra)
        return list(order)

    async def issues(root: Any) -> List[Dict[str, Any]]:
        return await board.issues(root)

    async def comments(root: Any, iid: str) -> List[Dict[str, Any]]:
        got = await board.br(root, ["comments", iid])
        return got if isinstance(got, list) else []

    async def write(root: Any, iid: str, text: str) -> Any:
        return await board.br(root, ["comments", "add", iid, text], actor=hu.DAEMON_AUTHOR)

    def live(name: str) -> Optional[str]:
        if not name:
            return None
        try:
            s = manager.get(name)
        except Exception:  # noqa: BLE001 -- not a session this daemon holds
            return None
        return None if getattr(s, "exited", False) else name

    def parent_of(name: str) -> str:
        try:
            return str(getattr(manager.get(name).sdef, "parent", None) or "")
        except Exception:  # noqa: BLE001
            return ""

    def notify(root: Any, issue: Dict[str, Any], hold: hu.Hold, kind: str, text: str) -> bool:
        """True when the notice was handed to a session or posted for the user."""
        body = notice_text(root, issue, hold, kind, text)
        key = f"hold-until:{root}:{issue.get('id')}:{hold.tip}:{kind}"
        try:
            target = live(hold.author) or live(parent_of(hold.author))
            if target is not None and app.get("plan_outbox") is not None:
                app["plan_outbox"].send(key, target, "hold-until", lambda: body)
                return True
            threads = app.get("threads")
            if threads is None or not hold.author:
                log.warning("hold-until: nobody to tell about %s", issue.get("id"))
                return False
            ref = key
            if threads.by_ref(hold.author, ref) is not None:
                return True
            title = f"보류 알림 — {issue.get('id')}"
            tid = threads.open(hold.author, hold.author, title)["thread"]["id"]
            threads.post(hold.author, tid, f"@{thread_store.USER} {body}", ref=ref)
            return True
        except Exception:  # noqa: BLE001 -- a notice never fails the pass
            log.warning("hold-until: notice for %s failed", issue.get("id"), exc_info=True)
            return False

    from . import paths

    clock = Clock(boards=boards, issues=issues, comments=comments, write=write, notify=notify,
                  notified=NotifiedLog(), scan_path=paths.daemon_dir() / SCAN_FILE)
    app["hold_until_clock"] = clock
    return clock
