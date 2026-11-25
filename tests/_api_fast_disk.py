"""Skip disk flushes in the daemon API tests (claunch-8ejme).

Each ``build_app`` in a fresh test home creates the daemon's SQLite stores
(threads, QA, plan, wrapup, megathread, gate registry, attention log, the
session registry ...): a schema per store, ``journal_mode=WAL`` and a commit,
each flushed to disk. Profiled on this machine: one ``build_app`` took about
2.3 s of which most was those flushes (``SharedConnection.__init__`` 1.4 s
over 10 stores, ``executescript`` 0.8 s), and the API tests build one app
per test, often several. Under the load of a shared test window the same
work took 5 s and more per app.

A test home lives in ``tmp_path`` and is read back by the same process, so a
flush buys it nothing. The fixture changes only whether writes are flushed:
every connection starts with ``synchronous=OFF`` and a store's own
``PRAGMA synchronous=...`` is answered with OFF; the journal mode, the
schema, the transaction boundaries and every other PRAGMA pass through as
the product code sets them. ``os.fsync`` becomes a no-op for the test.

Not autouse: importing this module changes nothing. A module opts in::

    from _api_fast_disk import api_fast_disk  # noqa: F401
    pytestmark = pytest.mark.usefixtures("api_fast_disk")

Both patches go through ``monkeypatch`` at function scope, so ``os.fsync``
and ``sqlite3.connect`` are restored after every test and nothing reaches
the next module in the same worker. Do not use it in a test that checks
durability itself.

The same approach as ``tests/_cflow2_fast_disk.py`` (claunch-3unew), which
covers the cflow2 run store only; this one covers every store the daemon
app opens, because the API tests open all of them.
"""
from __future__ import annotations

import os
import sqlite3

import pytest

_real_connect = sqlite3.connect


class _NoSyncConnection(sqlite3.Connection):
    """An SQLite connection that answers the durability pragmas with OFF."""

    def execute(self, sql, *args, **kwargs):
        text = sql.strip().lower() if isinstance(sql, str) else ""
        if text.startswith("pragma synchronous"):
            if "=" in text:
                sql = "PRAGMA synchronous=OFF"
        elif text.startswith("pragma fullfsync"):
            if "=" in text:
                sql = "PRAGMA fullfsync=OFF"
        return super().execute(sql, *args, **kwargs)


def _connect(*args, **kwargs):
    if "factory" in kwargs:
        # A caller with its own connection class keeps it (and its flushes).
        return _real_connect(*args, **kwargs)
    kwargs["factory"] = _NoSyncConnection
    conn = _real_connect(*args, **kwargs)
    conn.execute("PRAGMA synchronous=OFF")
    return conn


@pytest.fixture
def api_fast_disk(monkeypatch):
    """Run the test with SQLite and ``os.fsync`` flushes skipped."""
    monkeypatch.setattr(sqlite3, "connect", _connect)
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    yield
