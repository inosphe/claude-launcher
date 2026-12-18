"""User favorites on work-board rows and event cards (claunch-7oy1d).

A favorite is a person's explicit mark on one row or on one event card in
the work board. Favorites are kept in one JSON file in the daemon directory
(``paths.work_favorites()``) as ``{"kind": "row"|"event", "row_id": str,
"event_id"?: str, "title"?: str, "at": float}``. The board weights each row
by ``ROW_WEIGHT`` for a row favorite plus ``EVENT_WEIGHT`` for every
favorited event in that row, and sorts rows with favorites first.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, List

from .. import atomic

#: A favorite max length for the row id / event id / label.
MAX_ID = 240
MAX_TITLE = 300
#: Total favorites kept so a runaway client cannot fill the file.
MAX_FAVORITES = 500


class FavoriteError(ValueError):
    """A favorite request that cannot be recorded."""


def _text(value: Any, what: str, limit: int = MAX_ID) -> str:
    text = str(value or "").strip()
    if not text:
        raise FavoriteError(f"{what} is required")
    if len(text) > limit:
        raise FavoriteError(f"{what} is at most {limit} characters")
    return text


class FavoriteStore:
    """``{"version": 1, "favorites": [...]}`` in one JSON file."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def _load(self) -> List[dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        raw = data.get("favorites") if isinstance(data, dict) else data
        if not isinstance(raw, list):
            return []
        out: List[dict] = []
        seen = set()
        for row in raw:
            if not isinstance(row, dict):
                continue
            kind = str(row.get("kind") or "").strip()
            if kind not in ("row", "event"):
                continue
            try:
                row_id = _text(row.get("row_id"), "row_id")
                event_id = _text(row.get("event_id"), "event_id") if kind == "event" else ""
            except FavoriteError:
                continue
            title = " ".join(str(row.get("title") or "").split())[:MAX_TITLE]
            sig = (kind, row_id, event_id)
            if sig in seen:
                continue
            seen.add(sig)
            at = row.get("at")
            out.append({
                "kind": kind, "row_id": row_id, "event_id": event_id,
                "title": title,
                "at": float(at) if isinstance(at, (int, float)) else 0.0,
            })
        return out

    def _save(self, favorites: List[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps({"version": 1, "favorites": favorites},
                          ensure_ascii=False, indent=1)
        with atomic.scratch(self.path) as tmp:
            tmp.write_text(body, encoding="utf-8")
            atomic.replace(tmp, self.path)

    def list(self) -> List[dict]:
        with self._lock:
            return self._load()

    def _add(self, kind: str, row_id: Any, event_id: Any = "",
             title: Any = "", now: float = 0.0) -> dict:
        kind = str(kind or "").strip()
        if kind not in ("row", "event"):
            raise FavoriteError("kind must be 'row' or 'event'")
        row_id = _text(row_id, "row_id")
        event_id = _text(event_id, "event_id") if kind == "event" else ""
        title = " ".join(str(title or "").split())[:MAX_TITLE]
        at = float(now) if now else time.time()
        with self._lock:
            favorites = self._load()
            for row in favorites:
                if (row["kind"] == kind and row["row_id"] == row_id
                        and row["event_id"] == event_id):
                    if title and row.get("title") != title:
                        row["title"] = title
                        self._save(favorites)
                    return dict(row)
            if len(favorites) >= MAX_FAVORITES:
                raise FavoriteError(
                    f"already {len(favorites)} favorites "
                    f"(at most {MAX_FAVORITES}): unfavorite one first")
            row = {"kind": kind, "row_id": row_id, "event_id": event_id,
                   "title": title, "at": at}
            favorites.append(row)
            self._save(favorites)
            return dict(row)

    def add_row(self, row_id: Any, *, now: float = 0.0) -> dict:
        return self._add("row", row_id, now=now)

    def add_event(self, row_id: Any, event_id: Any, title: Any = "",
                  *, now: float = 0.0) -> dict:
        return self._add("event", row_id, event_id, title, now)

    def _remove(self, kind: str, row_id: Any, event_id: Any = "") -> bool:
        kind = str(kind or "").strip()
        if kind not in ("row", "event"):
            raise FavoriteError("kind must be 'row' or 'event'")
        row_id = _text(row_id, "row_id")
        event_id = _text(event_id, "event_id") if kind == "event" else ""
        with self._lock:
            favorites = self._load()
            kept = [r for r in favorites
                    if not (r["kind"] == kind and r["row_id"] == row_id
                            and r["event_id"] == event_id)]
            if len(kept) == len(favorites):
                return False
            self._save(kept)
            return True

    def remove_row(self, row_id: Any) -> bool:
        return self._remove("row", row_id)

    def remove_event(self, row_id: Any, event_id: Any) -> bool:
        return self._remove("event", row_id, event_id)
