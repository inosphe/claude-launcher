"""Skip the disk flushes of the cflow2 run store in engine-driving tests.

Every ``runtime.start``/``report``/``wait_tick`` commits the run through
``store.commit``: an SQLite checkpoint opened with ``synchronous=EXTRA`` and
``fullfsync=ON`` plus JSON files written with ``os.fsync``. Those flushes are
the crash-durability guarantee of a live run; a test's run lives in
``tmp_path`` and is read back by the same process, so the flush buys nothing
there. Profiled on this machine (claunch-3unew): one
``test_coding_approval_once_asks_again_on_the_next_item`` spent ~8 s of 13.4 s
in those flushes (SQLite commit 5.6 s, 61 ``os.fsync`` 2.6 s).

The fixture changes only whether writes are flushed to disk: what is
written, the transaction boundaries and the rollback journal stay as the
product code sets them, and every other PRAGMA (``journal_mode``,
``user_version``, ``quick_check``) passes through unchanged. The fixture is not
autouse: importing this module changes nothing. A module opts in by importing
the fixture and naming it (the suite-wide ``conftest.py`` is not touched)::

    from _cflow2_fast_disk import cflow2_fast_disk  # noqa: F401
    pytestmark = pytest.mark.usefixtures("cflow2_fast_disk")

Both patches go through ``monkeypatch`` at function scope, so ``os.fsync`` and
``checkpoint.sqlite3`` are restored after every test and nothing reaches the
next module in the same worker.

Do not use it in a test that checks durability itself (the checkpoint/store
tests).
"""
from __future__ import annotations

import os
import sqlite3

import pytest

from claude_launcher.cflow2 import checkpoint


class _NoSyncConnection(sqlite3.Connection):
    """An SQLite connection that answers the durability pragmas with OFF."""

    def execute(self, sql, *args, **kwargs):
        text = sql.strip().lower() if isinstance(sql, str) else ""
        if text.startswith("pragma synchronous="):
            sql = "PRAGMA synchronous=OFF"
        elif text.startswith("pragma fullfsync="):
            sql = "PRAGMA fullfsync=OFF"
        return super().execute(sql, *args, **kwargs)


class _Sqlite3:
    """``checkpoint``'s view of the sqlite3 module, connecting without sync."""

    def __getattr__(self, name):
        return getattr(sqlite3, name)

    @staticmethod
    def connect(*args, **kwargs):
        kwargs.setdefault("factory", _NoSyncConnection)
        return sqlite3.connect(*args, **kwargs)


@pytest.fixture
def cflow2_fast_disk(monkeypatch):
    """Run the test with the run store's disk flushes skipped."""
    monkeypatch.setattr(checkpoint, "sqlite3", _Sqlite3())
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    yield
