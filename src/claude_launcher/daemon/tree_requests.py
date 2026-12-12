"""Worktree permission requests a person approves (claunch-bxqxw).

A cflow v2 node that writes a linked worktree is refused at entry when its
driver is neither the tree's recorded owner nor a granted co-writer
(``cflow2/tree_guard``, claunch-fnu6g D). Before this module the refusal left
the agent a tool error and the person a toast that faded after three
minutes; the workspace gate -- the only answer that changes a tree record --
opens at a different step and never saw the refusal. So a session that took
over a tree whose owner had exited (claunch-v3on9, claunch-5w4fg) had no
place where a person could say yes.

Here an ownership refusal files one request: *session S wants to write tree
T, owned by O*. The daemon's cflow2 clock files it when it reads the run's
violation record (:meth:`.cflow2_clock.Cflow2Clock._tree_cards`); a person
answers it on the dashboard (the notice panel, the session's detail panel):

* **approve** with ``take-over`` (S becomes the owner) or ``co-writer`` (S is
  granted co-writer; refused for a co-writer that was stopped from
  committing -- D6, only the owner commits). The tree record is changed
  through :mod:`.tree_access` and S is told to run the refused node again.
  The run is not touched: the refused node already failed, and its workflow
  goes on from there (user decision d-after-refusal).
* **reject** closes it; nothing changes and S is told no.

Whether S was told is recorded as it happened. An approval for a session that
has exited changes the record and says ``told: false`` with why -- it does
not claim a delivery that did not happen.

Only a person answers: the routes take a dashboard login only
(:func:`.api.h_tree_request_settle`), because an agent that could answer
would be granting itself a tree. One open request per (session, tree): a
second refusal of the same pair refreshes it instead of filing another.
Kept in ``<daemon dir>/tree-requests.json``.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .. import atomic

log = logging.getLogger(__name__)

FILE = "tree-requests.json"

#: How many settled requests are kept for the record.
KEEP_SETTLED = 40

#: How many runs keep a watermark of the refusals their pruned requests had
#: answered (claunch-zf42r). One entry per run, oldest dropped first.
KEEP_WATERMARKS = 200


def _violation_run(violation: str) -> tuple:
    """``(run key, at)`` of a violation key ``cwd|scope|instance|at`` -- the
    run is everything before the instance, ``at`` the refusal's time."""
    head, _, at = violation.rpartition("|")
    run, _, _instance = head.rpartition("|")
    return run, at

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"

ACTION_TAKE_OVER = "take-over"
ACTION_CO_WRITER = "co-writer"
ACTIONS = (ACTION_TAKE_OVER, ACTION_CO_WRITER)

#: The refusal kinds a request is filed for (``tree_guard.OWNERSHIP_REFUSALS``,
#: spelled here so the daemon does not import the engine for two strings).
REASON_NOT_OWNER = "not-owner"
REASON_CO_WRITER = "co-writer"


class RequestError(Exception):
    """The answer cannot be applied; ``status`` is the HTTP code."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def actions_for(reason: str) -> List[str]:
    """What a person may grant for a refusal of this kind: a co-writer that was
    stopped from committing needs the tree itself (D6)."""
    if reason == REASON_CO_WRITER:
        return [ACTION_TAKE_OVER]
    return list(ACTIONS)


def outcome_message(row: dict) -> str:
    """The block typed into the asking session when its request settles."""
    head = f"[claunch tree-request {row.get('id') or '?'}]"
    tree = row.get("tree") or "?"
    by = row.get("decided_by") or "?"
    label = row.get("label") or row.get("node") or "?"
    if row.get("status") == APPROVED:
        what = ("now the owner of" if row.get("action") == ACTION_TAKE_OVER
                else "now a co-writer of")
        return (f"{head} approved by {by}: you are {what} {tree}. Your run's node "
                f'"{label}" was refused there and failed; run it again -- the next '
                "round or a retry of that node now passes the ownership check.")
    return (f"{head} rejected by {by}: you are still not allowed to write {tree}. "
            "Work in a tree you own (a new worktree), or ask the person why.")


class TreeRequests:
    """The worktree permission requests of one daemon, pending and settled.

    Filed from the cflow2 clock's thread and answered from the event loop,
    so every read and write holds one lock.
    """

    def __init__(self, *, path: Optional[Path] = None,
                 notify: Optional[Callable[[str, str], bool]] = None) -> None:
        self.path = Path(path) if path is not None else None
        self._notify = notify
        self._lock = threading.Lock()
        self.records: Dict[str, dict] = {}
        #: run key (``cwd|scope``) -> the latest refusal time among the
        #: requests pruned from ``records``. A run's refusals are filed in time
        #: order, so a refusal of that run at or before it was already filed
        #: and settled; the clock re-reading the run after a restart must not
        #: file it again (claunch-zf42r).
        self.watermarks: Dict[str, str] = {}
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
            log.warning("unreadable %s; starting with no tree requests", self.path)
            return
        marks = {}
        if isinstance(rows, dict):
            marks = rows.get("watermarks") or {}
            rows = rows.get("requests") or []
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get("id"):
                self.records[str(row["id"])] = row
        if isinstance(marks, dict):
            self.watermarks = {str(k): str(v) for k, v in marks.items() if k and v}

    def _keep_watermark(self, row: dict) -> None:
        for violation in row.get("violations") or ():
            run, at = _violation_run(str(violation))
            if run and at and at > self.watermarks.get(run, ""):
                self.watermarks[run] = at

    def _filed_before(self, violation: str) -> bool:
        run, at = _violation_run(violation)
        mark = self.watermarks.get(run)
        return bool(run and at and mark and at <= mark)

    def _save(self) -> None:
        settled = [r for r in self.records.values() if r.get("status") != PENDING]
        settled.sort(key=lambda r: r.get("decided_at") or r.get("at") or "")
        for row in settled[:-KEEP_SETTLED] if len(settled) > KEEP_SETTLED else []:
            self._keep_watermark(row)
            self.records.pop(row["id"], None)
        if len(self.watermarks) > KEEP_WATERMARKS:
            newest = sorted(self.watermarks.items(), key=lambda kv: kv[1])[-KEEP_WATERMARKS:]
            self.watermarks = dict(newest)
        if self.path is None:
            return
        doc = {"requests": list(self.records.values()), "watermarks": self.watermarks}
        body = json.dumps(doc, ensure_ascii=False, indent=1)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with atomic.scratch(self.path) as tmp:
                tmp.write_text(body, encoding="utf-8", newline="\n")
                atomic.replace(tmp, self.path)
        except OSError:
            log.exception("could not write %s", self.path)

    # ------------------------------------------------------------------ #
    # filing
    # ------------------------------------------------------------------ #
    def file(self, *, session: str, tree: str, owner: str, reason: str,
             node: str = "", label: str = "", message: str = "", scope: str = "",
             cwd: str = "", violation: str = "") -> tuple:
        """``(record, created)``. A pending request for the same session and
        tree is refreshed (the newest refusal's node and text) rather than
        filed twice.

        ``violation`` names the refusal that files it (the run's violation
        record). A refusal already filed -- whatever became of its request --
        returns that request unchanged: the clock that reads the run's
        violations starts again from the first one after a daemon restart, and
        a request the person already settled must not come back pending."""
        if not session or not tree:
            raise RequestError(400, "a tree request needs the session and the tree")
        with self._lock:
            if violation:
                # The records first: a request still pending may sit behind its
                # run's watermark once a later refusal of that run was pruned.
                for row in self.records.values():
                    if violation in (row.get("violations") or ()):
                        return dict(row), False
                if self._filed_before(violation):
                    return {"status": "pruned", "violations": [violation],
                            "session": session, "tree": tree}, False
            for row in self.records.values():
                if (row.get("status") == PENDING and row.get("session") == session
                        and row.get("tree") == tree):
                    row.update({"owner": owner, "reason": reason, "node": node,
                                "label": label, "message": message, "scope": scope,
                                "cwd": cwd, "refreshed_at": _now(),
                                "actions": actions_for(reason)})
                    if violation:
                        row["violations"] = [*(row.get("violations") or ()), violation]
                    self._save()
                    return dict(row), False
            rid = "tr-" + secrets.token_hex(4)
            row = {"id": rid, "status": PENDING, "session": session, "tree": tree,
                   "owner": owner, "reason": reason, "node": node, "label": label,
                   "message": message, "scope": scope, "cwd": cwd, "at": _now(),
                   "actions": actions_for(reason),
                   "violations": [violation] if violation else []}
            self.records[rid] = row
            self._save()
            return dict(row), True

    # ------------------------------------------------------------------ #
    # reading
    # ------------------------------------------------------------------ #
    def list(self, *, session: Optional[str] = None, pending_only: bool = True) -> List[dict]:
        with self._lock:
            rows = [dict(r) for r in self.records.values()
                    if (not pending_only or r.get("status") == PENDING)
                    and (session is None or r.get("session") == session)]
        rows.sort(key=lambda r: r.get("at") or "")
        return rows

    def get(self, rid: str) -> Optional[dict]:
        with self._lock:
            row = self.records.get(rid)
            return dict(row) if row else None

    # ------------------------------------------------------------------ #
    # answering
    # ------------------------------------------------------------------ #
    def approve(self, rid: str, *, action: str, decided_by: str) -> dict:
        from . import tree_access

        with self._lock:
            row = self.records.get(rid)
            if row is None or row.get("status") != PENDING:
                raise RequestError(409, "no pending tree request with that id")
            if action not in (row.get("actions") or actions_for(row.get("reason") or "")):
                raise RequestError(400, f"{action!r} cannot settle this request; "
                                        f"it takes {', '.join(row.get('actions') or [])}")
            tree = str(row.get("tree") or "")
            session = str(row.get("session") or "")
            if action == ACTION_TAKE_OVER:
                done = tree_access.take_over(tree, session, by=decided_by)
            else:
                done = tree_access.grant_co_writer(tree, session, by=decided_by)
            if done is None:
                raise RequestError(409, f"{tree} has no tree record any more; "
                                        "nothing to change")
            row.update({"status": APPROVED, "action": action, "decided_by": decided_by,
                        "decided_at": _now()})
            self._save()
            settled = dict(row)
        return self._tell(rid, settled)

    def reject(self, rid: str, *, decided_by: str) -> dict:
        with self._lock:
            row = self.records.get(rid)
            if row is None or row.get("status") != PENDING:
                raise RequestError(409, "no pending tree request with that id")
            row.update({"status": REJECTED, "decided_by": decided_by,
                        "decided_at": _now()})
            self._save()
            settled = dict(row)
        return self._tell(rid, settled)

    def _tell(self, rid: str, row: dict) -> dict:
        """Tell the asking session, and record whether it was told. An exited
        session is not: the record says so instead of claiming a delivery."""
        told = False
        why = ""
        if self._notify is None:
            why = "no delivery wired in this daemon"
        else:
            try:
                told = bool(self._notify(str(row.get("session") or ""), outcome_message(row)))
            except Exception:  # noqa: BLE001 -- the answer stands without the note
                log.exception("could not tell %s about tree request %s",
                              row.get("session"), rid)
            if not told:
                why = "the session has exited or is gone; nobody was told"
        with self._lock:
            live = self.records.get(rid)
            if live is not None:
                live["told"] = told
                live["told_why"] = why
                self._save()
                return dict(live)
        row.update({"told": told, "told_why": why})
        return row


def path(base: Optional[Path] = None) -> Path:
    from . import paths

    return (Path(base) if base is not None else paths.daemon_dir()) / FILE
