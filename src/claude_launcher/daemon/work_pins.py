"""Session interest pins on beads issues (claunch-7oy1d).

A session pins an issue when the work it is doing belongs to that issue's
progress even though the issue is not its own ``sdef.issue`` -- a related
follow-up, an epic it contributes to, an issue it watches. The work board
(``daemon/workboard.py``) reads these pins to highlight a row or an event.
A pin is a weak relation: it does not change ``assignee``, does not create
parent-child edges, and a session may hold several.

One JSON file in the daemon directory (``paths.work_pins()``) holds every
pin as ``{"session": str, "issue": str, "note": str, "at": float}``. The
first pin of ``(session, issue)`` wins its ``at``; pinning again refreshes
the note.
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any, List

from .. import atomic

#: An issue id is opaque to the daemon (it does not have to be on a board the
#: daemon can read right now), but it has to look like an id -- the same shape
#: the thread work reports accept.
ISSUE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,79}")
#: A note is a one-line reason the pin exists.
MAX_NOTE = 200
#: One session's pins are capped so a runaway session cannot flood the board.
MAX_PINS_PER_SESSION = 50


class PinError(ValueError):
    """A pin request that cannot be recorded."""


def _session(value: Any) -> str:
    name = str(value or "").strip()
    if not name or len(name) > 120:
        raise PinError("session is required")
    return name


def _issue(value: Any) -> str:
    iid = str(value or "").strip()
    if not ISSUE_RE.fullmatch(iid):
        raise PinError(f"issue {value!r} is not an issue id")
    return iid


def _note(value: Any) -> str:
    note = " ".join(str(value or "").split())
    return note[:MAX_NOTE]


class PinStore:
    """``{"version": 1, "pins": [...]}`` in one JSON file."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def _load(self) -> List[dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        raw = data.get("pins") if isinstance(data, dict) else data
        if not isinstance(raw, list):
            return []
        out = []
        for row in raw:
            if not isinstance(row, dict):
                continue
            try:
                session = _session(row.get("session"))
                issue = _issue(row.get("issue"))
            except PinError:
                continue
            at = row.get("at")
            out.append({
                "session": session, "issue": issue,
                "note": _note(row.get("note")),
                "at": float(at) if isinstance(at, (int, float)) else 0.0,
            })
        return out

    def _save(self, pins: List[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps({"version": 1, "pins": pins}, ensure_ascii=False, indent=1)
        with atomic.scratch(self.path) as tmp:
            tmp.write_text(body, encoding="utf-8")
            atomic.replace(tmp, self.path)

    def list(self) -> List[dict]:
        with self._lock:
            return self._load()

    def pin(self, session: Any, issue: Any, note: Any = "", *, now: float = 0.0) -> dict:
        session = _session(session)
        issue = _issue(issue)
        note = _note(note)
        at = float(now) if now else time.time()
        with self._lock:
            pins = self._load()
            for row in pins:
                if row["session"] == session and row["issue"] == issue:
                    row["note"] = note
                    self._save(pins)
                    return dict(row)
            mine = sum(1 for row in pins if row["session"] == session)
            if mine >= MAX_PINS_PER_SESSION:
                raise PinError(
                    f"session {session} already holds {mine} pins "
                    f"(at most {MAX_PINS_PER_SESSION}): unpin one first")
            row = {"session": session, "issue": issue, "note": note, "at": at}
            pins.append(row)
            self._save(pins)
            return dict(row)

    def unpin(self, session: Any, issue: Any) -> bool:
        session = _session(session)
        issue = _issue(issue)
        with self._lock:
            pins = self._load()
            kept = [r for r in pins if not (r["session"] == session and r["issue"] == issue)]
            if len(kept) == len(pins):
                return False
            self._save(kept)
            return True

    def for_session(self, session: Any) -> List[dict]:
        name = str(session or "")
        return [row for row in self.list() if row["session"] == name]
