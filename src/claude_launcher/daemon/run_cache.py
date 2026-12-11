"""What the daemon worked out about cflow2 runs, kept across restarts
(claunch-l2jh0.1).

Two things were recomputed from nothing on every daemon start:

* the run index (:class:`cflow_clock._V2Index`): every run of every scanned
  directory had its state read on the first pass (gq6pq measured the cold
  leader lookup at 0.97 s CPU against 0.14 s warm);
* the definition sweep (:mod:`.cflow2_definition`): every live run's
  definition recompiled to ask "did it change?" -- 66.3 s and 135.7 s of CPU
  on the two starts of 2026-12-11.

This store keeps both answers on disk. The run files stay the record: a kept
row is used only while the run's identity (:func:`cflow_clock._v2_identity`,
the checkpoint's stat) is the one it was written with, and a definition
verdict only while the definition files and the compiler code are unchanged
too (:func:`definition_stamp`). Anything else is read again, as before.

Identities are stored as ``repr`` of their tuple (ints, strings and the
checkpoint header bytes) and read back with :func:`ast.literal_eval`.
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .. import sqlite_shared

log = logging.getLogger(__name__)

#: Rows no pass or sweep has written in this long are dropped at open: the
#: directory is gone or no session there is asked about any more.
ROW_TTL = 30 * 86400.0

#: Bounds the WAL file after a checkpoint (claunch-l2jh0.2 saw a 229 MB WAL
#: on the session registry, which sets no limit).
PRAGMAS = sqlite_shared.WAL_PRAGMAS + ("PRAGMA journal_size_limit=8388608",)

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS index_slots (
        dir TEXT NOT NULL, scope TEXT NOT NULL, ident TEXT NOT NULL,
        fields TEXT NOT NULL, at REAL NOT NULL, code TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (dir, scope))""",
    """CREATE TABLE IF NOT EXISTS definition_verdicts (
        cwd TEXT NOT NULL, scope TEXT NOT NULL, ident TEXT NOT NULL,
        refs TEXT NOT NULL, stamp TEXT NOT NULL, verdict TEXT NOT NULL,
        at REAL NOT NULL,
        PRIMARY KEY (cwd, scope))""",
)


def _add_code_column(conn) -> None:
    """A file made before ``index_slots.code`` existed gets the column; its
    rows carry ``''``, which no build's stamp equals, so none is reused."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(index_slots)")}
    if "code" not in have:
        conn.execute("ALTER TABLE index_slots ADD COLUMN code TEXT NOT NULL DEFAULT ''")


def encode_ident(ident: tuple) -> str:
    return repr(tuple(ident))


def decode_ident(text: str) -> Optional[tuple]:
    try:
        value = ast.literal_eval(text)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return None
    return value if isinstance(value, tuple) else None


class RunCache:
    """One SQLite file under the daemon directory (``run-cache.sqlite3``)."""

    def __init__(self, path: Any, *, clock=time.time) -> None:
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite_shared.SharedConnection(self.path, pragmas=PRAGMAS)
        with self._db.write() as conn:
            for stmt in _SCHEMA:
                conn.execute(stmt)
            _add_code_column(conn)
            cut = self.clock() - ROW_TTL
            conn.execute("DELETE FROM index_slots WHERE at < ?", (cut,))
            conn.execute("DELETE FROM definition_verdicts WHERE at < ?", (cut,))

    def close(self) -> None:
        self._db.close()

    # -- run index ---------------------------------------------------------

    def index_rows(self) -> Dict[Tuple[str, str], Tuple[tuple, Dict[str, Any]]]:
        """``(dir, scope) -> (identity, fields)`` for every kept slot written
        by the slot code this process runs (:func:`slot_code_stamp`).

        A slot's ``settle``, ``driver`` and ``driver_parent_remote`` are
        computed from the run's state, so a row another build wrote is no
        evidence of what this build computes from the same file: those rows
        are not offered, and the run is read again (claunch-l2jh0.1 review).
        """
        out: Dict[Tuple[str, str], Tuple[tuple, Dict[str, Any]]] = {}
        with self._db.use() as conn:
            rows = conn.execute(
                "SELECT dir, scope, ident, fields FROM index_slots WHERE code = ?",
                (slot_code_stamp(),)).fetchall()
        for d, scope, ident, fields in rows:
            key = decode_ident(ident)
            try:
                value = json.loads(fields)
            except ValueError:
                continue
            if key is not None and isinstance(value, dict):
                out[(d, scope)] = (key, value)
        return out

    def put_index(self, rows: Iterable[Tuple[str, str, tuple, Dict[str, Any]]],
                  drop: Iterable[Tuple[str, str]] = ()) -> None:
        now = self.clock()
        code = slot_code_stamp()
        put = [(d, s, encode_ident(i), json.dumps(f, sort_keys=True), now, code)
               for d, s, i, f in rows]
        drop = list(drop)
        if not put and not drop:
            return
        with self._db.write() as conn:
            if put:
                conn.executemany(
                    "INSERT OR REPLACE INTO index_slots (dir, scope, ident, fields, at, code) "
                    "VALUES (?, ?, ?, ?, ?, ?)", put)
            if drop:
                conn.executemany("DELETE FROM index_slots WHERE dir = ? AND scope = ?", drop)

    # -- definition verdicts ----------------------------------------------

    def verdict(self, cwd: str, scope: str, ident: Optional[tuple]
                ) -> Optional[Tuple[List[str], str, Optional[Dict[str, Any]]]]:
        """``(refs, stamp, verdict)`` kept for this slot while its run has
        identity ``ident``, else None. ``refs`` are the definition refs the
        run named (its state is unchanged, so they still are); the caller
        compares ``stamp`` with :func:`definition_stamp` of those refs.
        ``verdict`` None means the run was not live."""
        if ident is None:
            return None
        with self._db.use() as conn:
            row = conn.execute(
                "SELECT ident, refs, stamp, verdict FROM definition_verdicts "
                "WHERE cwd = ? AND scope = ?", (cwd, scope)).fetchone()
        if row is None or decode_ident(row[0]) != tuple(ident):
            return None
        try:
            refs = json.loads(row[1])
            verdict = json.loads(row[3])
        except ValueError:
            return None
        if not isinstance(refs, list) or not (verdict is None or isinstance(verdict, dict)):
            return None
        return [str(r) for r in refs], row[2], verdict

    def put_verdict(self, cwd: str, scope: str, ident: Optional[tuple], refs: List[str],
                    stamp: str, verdict: Optional[Dict[str, Any]]) -> None:
        if ident is None:
            return
        with self._db.write() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO definition_verdicts "
                "(cwd, scope, ident, refs, stamp, verdict, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (cwd, scope, encode_ident(ident), json.dumps(list(refs)), stamp,
                 json.dumps(verdict, sort_keys=True, default=str), self.clock()))


_code_stamp: Optional[str] = None
_slot_code_stamp: Optional[str] = None


def _stat_stamp(paths: Iterable[Path]) -> str:
    parts: List[tuple] = []
    for path in sorted(paths):
        try:
            s = os.stat(path)
        except OSError:
            continue
        parts.append((path.name, s.st_mtime_ns, s.st_size))
    return hashlib.sha256(repr(parts).encode()).hexdigest()


def code_stamp() -> str:
    """The compiler code this process runs: ``(name, mtime, size)`` of the
    cflow2 package's modules, taken once (the loaded code does not change
    while the process runs). A daemon on other code compiles differently,
    so its verdicts are not reused."""
    global _code_stamp
    if _code_stamp is None:
        from .. import cflow2

        _code_stamp = _stat_stamp(Path(cflow2.__file__).parent.glob("*.py"))
    return _code_stamp


def slot_code_stamp() -> str:
    """The code that computes a kept run-index slot's fields, taken once:
    ``daemon/cflow_clock.py`` (``_V2Slot``, ``settle_signalled``),
    ``parent_ref.py`` (``remote_of_state``) and the cflow2 package
    (``driver_of``, the state loader). A daemon on other code may compute
    other values from the same run file, so its rows are not reused."""
    global _slot_code_stamp
    if _slot_code_stamp is None:
        from .. import cflow2, parent_ref
        from . import cflow_clock

        paths = list(Path(cflow2.__file__).parent.glob("*.py"))
        paths += [Path(cflow_clock.__file__), Path(parent_ref.__file__)]
        _slot_code_stamp = _stat_stamp(paths)
    return _slot_code_stamp


def definition_stamp(refs: List[str], cwd: str,
                     layer_stamps: Optional[Dict[str, tuple]] = None) -> str:
    """What a definition verdict depends on beyond the run itself: every
    layer file visible from ``cwd`` (``layers.layer_stamp`` -- workflows,
    layouts and prompt packs, so an ``extends`` base and an include are in
    it), the stat of a generated definition the run names by path, and the
    compiler code (:func:`code_stamp`). ``refs`` are the run's definition
    refs (``runtime._definition_refs``). ``layer_stamps`` caches the layer
    stamp per directory over one sweep."""
    from ..cflow2 import layers
    from ..cflow2 import store as store_mod

    if layer_stamps is not None and cwd in layer_stamps:
        stamp = layer_stamps[cwd]
    else:
        stamp = layers.layer_stamp(cwd)
        if layer_stamps is not None:
            layer_stamps[cwd] = stamp
    paths: List[tuple] = []
    for ref in refs:
        if layers.is_name(ref):
            continue
        p = Path(os.path.expanduser(ref))
        if not p.is_absolute():
            p = store_mod.resolve_cwd(cwd) / p
        try:
            s = os.stat(p)
            paths.append((str(p), s.st_mtime_ns, s.st_size))
        except OSError:
            paths.append((str(p), "absent"))
    return hashlib.sha256(repr((stamp, tuple(paths), code_stamp())).encode()).hexdigest()


_cache: Optional[RunCache] = None


def install(path: Any) -> Optional[RunCache]:
    """Open the daemon's store; None (and a warning) when it cannot be
    opened -- the readers then work as they did without it."""
    global _cache
    uninstall()
    try:
        _cache = RunCache(path)
    except Exception as exc:  # noqa: BLE001 -- the cache is an optimisation
        log.warning("run cache unavailable at %s: %s", path, exc)
        _cache = None
    return _cache


def uninstall() -> None:
    global _cache
    if _cache is not None:
        try:
            _cache.close()
        except Exception:  # noqa: BLE001
            pass
    _cache = None


def current() -> Optional[RunCache]:
    return _cache
