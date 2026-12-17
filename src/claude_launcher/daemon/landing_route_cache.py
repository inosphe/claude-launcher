"""The last mesh leader the landing Router found, kept for the next ask.

:meth:`.landing_route.Router.leader` used to search from nothing on every
request, and when the worker's own mesh has no leader that search is the wide
pass over every mesh's leaders -- the cost behind ``GET
/api/cflow2/landing-target`` taking 56-144 s (claunch-9hb8z). Leaders almost
never change in a mesh, so the Router records the answer here and, on the next
ask with the same key, only checks that the record still holds
(claunch-9hb8z.1, user decision th-ddb806 m-9767e394 / m-324b9a4c).

A record is keyed by ``(repo common dir, relation, the asking session's mesh
set)`` and carries the leader, its holder, the mesh it was found in (empty for
the first pass) and the roster print it was found under. What "still holds"
means is the Router's business (:meth:`.landing_route.Router.leader`); this
module only stores, in memory and in one JSON file written atomically, so a
record survives a daemon restart.

A file that cannot be read is an empty store: the Router then searches in
full, which is what it did before records existed.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

from .. import atomic

log = logging.getLogger(__name__)

FILE_NAME = "landing-route-cache.json"

Key = Tuple[str, str, Tuple[str, ...]]


def key_text(key: Key) -> str:
    repo, relation, meshes = key
    return json.dumps([repo, relation, list(meshes)], separators=(",", ":"))


def default_path() -> Path:
    from . import paths

    return paths.daemon_dir() / FILE_NAME


class RouteCache:
    """Records by key, loaded once from ``path`` and written through.

    ``path`` is resolved on every read and write (a callable or None for the
    daemon's directory), so a test's isolated home is the one written to.
    """

    def __init__(self, path: Optional[Callable[[], Path]] = None) -> None:
        self._path = path or default_path
        self._lock = threading.Lock()
        self._records: Optional[Dict[str, Dict[str, Any]]] = None
        self._loaded_from: Optional[Path] = None

    def _file(self) -> Path:
        return Path(self._path())

    def _load(self) -> Dict[str, Dict[str, Any]]:
        f = self._file()
        if self._records is not None and self._loaded_from == f:
            return self._records
        records: Dict[str, Dict[str, Any]] = {}
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and isinstance(doc.get("records"), dict):
                records = {k: v for k, v in doc["records"].items() if isinstance(v, dict)}
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            log.warning("landing route records at %s unreadable, starting empty: %s", f, exc)
        self._records, self._loaded_from = records, f
        return records

    def _save(self, records: Dict[str, Dict[str, Any]]) -> None:
        f = self._file()
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_name(f"{f.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps({"records": records}, indent=1, sort_keys=True),
                           encoding="utf-8")
            atomic.replace(tmp, f)
        except OSError as exc:  # a record is an optimisation, never a failure
            log.warning("landing route records not written to %s: %s", f, exc)

    def get(self, key: Key) -> Optional[Dict[str, Any]]:
        with self._lock:
            rec = self._load().get(key_text(key))
            return dict(rec) if rec is not None else None

    def put(self, key: Key, *, leader: str, holder: Any, found_in: str,
            roster: str) -> None:
        rec = {
            "leader": leader,
            "holder": {"cwd": holder.cwd, "run": holder.run, "main": holder.main,
                       "version": holder.version},
            "found_in": found_in,
            "roster": roster,
            "written_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        with self._lock:
            records = self._load()
            old = records.get(key_text(key))
            if old is not None and {k: v for k, v in old.items() if k != "written_at"} == \
                    {k: v for k, v in rec.items() if k != "written_at"}:
                return
            records[key_text(key)] = rec
            self._save(records)

    def drop(self, key: Key) -> None:
        with self._lock:
            records = self._load()
            if records.pop(key_text(key), None) is not None:
                self._save(records)

    def keys(self) -> Sequence[str]:
        with self._lock:
            return sorted(self._load())


#: The instance the probe (``api._landing_target_answer``) and the push
#: (``cflow2_triggers.push_landing``) share, so both read the same record.
DEFAULT = RouteCache()
