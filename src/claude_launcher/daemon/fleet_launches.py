"""The Fleet launch record (claunch-85vet): one line per launch.

``POST /api/fleet/launch`` used to answer with the import's log and keep
nothing, so what a fleet was started with -- the preset, the inputs, the work
spec's name, the mesh, the sessions, the workspace -- lived only in the
browser tab that pressed the button. Every launch that reaches the import
now appends one record to ``<launcher home>/fleet/launches.jsonl``, whether
it finished, stopped part-way (``ok: false`` with the sessions that did
start) or was refused before anything ran by a failed preflight.
``GET /api/fleet/launches`` reads them back, newest first.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import List, Optional

_LOCK = threading.Lock()
#: Records ``list`` answers at most.
MAX_LIST = 200


def path() -> Path:
    from .. import config
    return config.launcher_home() / "fleet" / "launches.jsonl"


def record(*, preset: str, launch: dict, name: str, mesh: str, workspace: str,
           board: str, sessions: List[str], ok: bool, by: str,
           error: str = "", proposal: str = "", preflight: Optional[list] = None,
           at: Optional[float] = None) -> dict:
    """Append one launch and answer the record (with its ``id``)."""
    rec = {"id": "fl-" + uuid.uuid4().hex[:10],
           "at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(at)),
           "by": by, "preset": preset,
           "launch": {k: v for k, v in (launch or {}).items() if k != "mesh_exists"},
           "inputs": dict((launch or {}).get("inputs") or {}),
           "spec": name, "mesh": mesh, "workspace": workspace, "board": board,
           "sessions": list(sessions or []), "ok": bool(ok)}
    if error:
        rec["error"] = error
    if proposal:
        rec["proposal"] = proposal
    if preflight is not None:
        rec["preflight"] = preflight
    p = path()
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    with _LOCK:
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(line)
    return rec


def list_records(limit: int = 50) -> List[dict]:
    """The latest ``limit`` records, newest first. A line that does not
    parse is skipped (a torn write never hides the rest)."""
    p = path()
    if not p.is_file():
        return []
    rows: List[dict] = []
    with _LOCK:
        text = p.read_text(encoding="utf-8", errors="replace")
    for ln in text.splitlines():
        try:
            row = json.loads(ln)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    limit = max(1, min(int(limit or 50), MAX_LIST))
    return list(reversed(rows))[:limit]


def get(rid: str) -> Optional[dict]:
    """The record ``rid`` (``fl-…``), or None. Reads the whole log: a launch
    is rare and the file small next to a status request's board reads."""
    p = path()
    if not rid or not p.is_file():
        return None
    with _LOCK:
        text = p.read_text(encoding="utf-8", errors="replace")
    for ln in reversed(text.splitlines()):
        try:
            row = json.loads(ln)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("id") == rid:
            return row
    return None
