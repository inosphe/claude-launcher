"""Skip the disk flushes of every SQLite store and ``os.fsync`` in a test.

The app's stores (QA, wrapup, threads, megathread, attention log, plan, gate
registry, the manager db, search records, the cflow2 checkpoint ...) open
SQLite connections whose commits wait for the disk: ``synchronous=NORMAL``
in WAL mode flushes at checkpoints, the default ``FULL`` and the checkpoint's
``EXTRA`` flush on every commit, and a few writers call ``os.fsync`` on
their JSON files. A test's stores live in ``tmp_path`` and are read back by
the same process, so the flush buys a test nothing. Measured on this machine
(claunch-23thk): a commit with ``synchronous=FULL`` on ext4 has a median of
~120 ms against ~0.01 ms with ``OFF``, and ``test_bulk_stop_resume_delete``
went from 12.8 s to 1.8 s with the flushes skipped (claunch-brr7b).

What changes, for the duration of one test:

* ``sqlite3.connect`` opens connections whose class runs
  ``PRAGMA synchronous=OFF`` right after opening (a store that never sets
  the pragma would otherwise run with the default ``FULL``), and rewrites
  every ``PRAGMA [schema.]synchronous|fullfsync|checkpoint_fullfsync = ...``
  the code sends through ``execute``, ``executescript`` or a cursor to
  ``OFF``. A query of the pragma (no ``=``) and every other PRAGMA
  (``journal_mode``, ``busy_timeout``, ``user_version`` ...) pass through
  unchanged, and so do the schema, the transaction boundaries and the
  journal. A caller's own ``factory=`` is kept: the class is a subclass of
  it with the rewrite on top.
* ``os.fsync`` (and ``os.fdatasync`` where the platform has it) does nothing.

The code is the same on Windows and POSIX: ``os.fsync`` and the
``synchronous`` pragma exist on both, ``fullfsync`` only acts on macOS and is
harmless elsewhere, and ``os.fdatasync`` (POSIX only) is patched only when
present.

Only this process: a daemon or CLI the test starts with ``subprocess`` keeps
its flushes. Every patch goes through ``monkeypatch`` and is undone after the
test. A test that checks durability itself (the pragma values, fsync calls,
crash recovery) carries ``@pytest.mark.durable_disk`` and runs without it.
"""
from __future__ import annotations

import os
import re
import sqlite3
from typing import Dict, Tuple

#: The marker that keeps a test on real disk flushes.
MARKER = "durable_disk"

#: The pragmas that decide whether SQLite waits for the disk.
_SYNC_PRAGMA = re.compile(
    r"(\bpragma\s+(?:[\w\"`\[\]]+\s*\.\s*)?"
    r"(?:synchronous|fullfsync|checkpoint_fullfsync)\s*(?:=|\())\s*([^;)\s]+)",
    re.IGNORECASE,
)


def rewrite(sql):
    """``sql`` with every flush-setting pragma set to OFF; anything else as is."""
    if not isinstance(sql, str) or "pragma" not in sql.lower():
        return sql
    return _SYNC_PRAGMA.sub(lambda m: m.group(1) + "OFF", sql)


class _NoSyncCursor(sqlite3.Cursor):
    def execute(self, sql, *args, **kwargs):
        return super().execute(rewrite(sql), *args, **kwargs)

    def executescript(self, script):
        return super().executescript(rewrite(script))


class _NoSyncConnection(sqlite3.Connection):
    def execute(self, sql, *args, **kwargs):
        return super().execute(rewrite(sql), *args, **kwargs)

    def executescript(self, script):
        return super().executescript(rewrite(script))

    def cursor(self, factory=None):
        return super().cursor(_cursor_class(factory or sqlite3.Cursor))


_CLASSES: Dict[Tuple[str, type], type] = {}


def _derived(kind: str, base: type, mixin: type) -> type:
    if issubclass(base, mixin):
        return base
    key = (kind, base)
    if key not in _CLASSES:
        _CLASSES[key] = type(f"NoSync{base.__name__}", (mixin, base), {})
    return _CLASSES[key]


def _cursor_class(factory):
    if isinstance(factory, type) and issubclass(factory, sqlite3.Cursor):
        return _derived("cursor", factory, _NoSyncCursor)
    return factory  # a plain callable: left as the caller wrote it


def make_connect(real_connect):
    """A ``sqlite3.connect`` that opens no-sync connections through ``real_connect``."""

    def connect(*args, **kwargs):
        if len(args) > 5:  # factory given positionally: keep the call as is
            conn = real_connect(*args, **kwargs)
        else:
            factory = kwargs.get("factory") or sqlite3.Connection
            if isinstance(factory, type) and issubclass(factory, sqlite3.Connection):
                kwargs["factory"] = _derived("connection", factory, _NoSyncConnection)
            conn = real_connect(*args, **kwargs)
        sqlite3.Connection.execute(conn, "PRAGMA synchronous=OFF")
        return conn

    connect.no_disk_sync = True
    return connect


def _no_flush(fd):
    return None


def apply(monkeypatch) -> None:
    """Turn the flushes off until ``monkeypatch`` is undone."""
    if not getattr(sqlite3.connect, "no_disk_sync", False):
        monkeypatch.setattr(sqlite3, "connect", make_connect(sqlite3.connect))
    monkeypatch.setattr(os, "fsync", _no_flush)
    if hasattr(os, "fdatasync"):
        monkeypatch.setattr(os, "fdatasync", _no_flush)
