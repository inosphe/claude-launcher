"""The suite-wide fixture that skips disk flushes (tests/_no_disk_sync.py, claunch-brr7b)."""
from __future__ import annotations

import os
import sqlite3

import pytest

import _no_disk_sync
from claude_launcher import sqlite_shared
from claude_launcher.cflow2 import checkpoint

# Read at import, outside any test: the functions the fixture replaces.
_REAL_CONNECT = sqlite3.connect
_REAL_FSYNC = os.fsync


def _sync(conn) -> int:
    return conn.execute("PRAGMA synchronous").fetchone()[0]


def test_every_test_runs_with_the_fixture_applied():
    assert getattr(sqlite3.connect, "no_disk_sync", False)
    assert os.fsync is _no_disk_sync._no_flush
    if hasattr(os, "fdatasync"):
        assert os.fdatasync is _no_disk_sync._no_flush


def test_a_connection_that_sets_no_pragma_opens_with_synchronous_off(tmp_path):
    with sqlite3.connect(str(tmp_path / "a.db")) as conn:
        assert _sync(conn) == 0


@pytest.mark.parametrize("sql", [
    "PRAGMA synchronous=EXTRA",
    "pragma synchronous = NORMAL",
    "PRAGMA main.synchronous=2",
    "PRAGMA synchronous(FULL)",
])
def test_the_code_setting_synchronous_gets_off(tmp_path, sql):
    conn = sqlite3.connect(str(tmp_path / "a.db"))
    conn.execute(sql)
    assert _sync(conn) == 0
    conn.cursor().execute(sql)
    assert _sync(conn) == 0
    conn.executescript(sql + ";")
    assert _sync(conn) == 0
    conn.close()


def test_fullfsync_is_rewritten_and_other_pragmas_pass_through(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "a.db"))
    conn.executescript("PRAGMA journal_mode=WAL; PRAGMA fullfsync=ON;"
                       " PRAGMA checkpoint_fullfsync=ON; PRAGMA user_version=7;"
                       " PRAGMA busy_timeout=1234;")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA fullfsync").fetchone()[0] == 0
    assert conn.execute("PRAGMA checkpoint_fullfsync").fetchone()[0] == 0
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 1234
    conn.close()


def test_rewrite_leaves_queries_and_other_text_alone():
    assert _no_disk_sync.rewrite("PRAGMA synchronous") == "PRAGMA synchronous"
    assert _no_disk_sync.rewrite("SELECT 1") == "SELECT 1"
    assert _no_disk_sync.rewrite(b"PRAGMA synchronous=FULL") == b"PRAGMA synchronous=FULL"
    assert (_no_disk_sync.rewrite("PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL")
            == "PRAGMA journal_mode=WAL; PRAGMA synchronous=OFF")


def test_product_stores_open_without_sync(tmp_path):
    shared = sqlite_shared.SharedConnection(tmp_path / "s.db", row_factory=sqlite3.Row)
    with shared.use() as conn:
        assert _sync(conn) == 0
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    shared.close()
    with checkpoint.connect(tmp_path / "c.db", create=True) as conn:
        assert _sync(conn) == 0
        assert conn.execute("PRAGMA fullfsync").fetchone()[0] == 0
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"


def test_a_caller_factory_is_kept_under_the_rewrite(tmp_path):
    class Mine(sqlite3.Connection):
        marker = "mine"

    conn = sqlite3.connect(str(tmp_path / "a.db"), factory=Mine)
    assert isinstance(conn, Mine) and conn.marker == "mine"
    conn.execute("PRAGMA synchronous=FULL")
    assert _sync(conn) == 0
    conn.close()


def test_isinstance_connection_still_holds(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "a.db"))
    assert isinstance(conn, sqlite3.Connection)
    assert isinstance(conn.cursor(), sqlite3.Cursor)
    conn.close()


def test_it_works_under_a_module_opt_in_of_the_cflow2_shape(tmp_path, monkeypatch):
    """The shape of the former tests/_cflow2_fast_disk.py (claunch-3unew,
    removed in claunch-y7dd5): a factory
    connection passed to whatever ``sqlite3.connect`` is, plus its own
    ``os.fsync`` patch."""

    class EngConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            text = sql.strip().lower() if isinstance(sql, str) else ""
            if text.startswith("pragma synchronous="):
                sql = "PRAGMA synchronous=OFF"
            return super().execute(sql, *args, **kwargs)

    class Facade:
        def __getattr__(self, name):
            return getattr(sqlite3, name)

        @staticmethod
        def connect(*args, **kwargs):
            kwargs.setdefault("factory", EngConnection)
            return sqlite3.connect(*args, **kwargs)

    monkeypatch.setattr(checkpoint, "sqlite3", Facade())
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    conn = checkpoint.sqlite3.connect(str(tmp_path / "a.db"))
    assert isinstance(conn, EngConnection)
    conn.execute("PRAGMA synchronous=EXTRA")
    assert _sync(conn) == 0
    conn.close()


def test_it_works_under_a_module_opt_in_of_the_api_shape(tmp_path, monkeypatch):
    """The shape of the former tests/_api_fast_disk.py (claunch-8ejme, removed
    in claunch-y7dd5): ``sqlite3.connect``
    replaced by a wrapper around the connect captured at its import."""
    real = sqlite3.connect

    def api_connect(*args, **kwargs):
        conn = real(*args, **kwargs)
        conn.execute("PRAGMA synchronous=OFF")
        return conn

    monkeypatch.setattr(sqlite3, "connect", api_connect)
    conn = sqlite3.connect(str(tmp_path / "a.db"))
    conn.execute("PRAGMA synchronous=FULL")
    assert _sync(conn) == 0
    conn.close()


def test_apply_twice_does_not_wrap_twice(monkeypatch):
    before = sqlite3.connect
    _no_disk_sync.apply(monkeypatch)
    assert sqlite3.connect is before


def test_undo_restores_the_real_functions():
    outer = pytest.MonkeyPatch()
    outer.setattr(sqlite3, "connect", _REAL_CONNECT)
    outer.setattr(os, "fsync", _REAL_FSYNC)
    try:
        inner = pytest.MonkeyPatch()
        _no_disk_sync.apply(inner)
        assert sqlite3.connect is not _REAL_CONNECT and os.fsync is not _REAL_FSYNC
        inner.undo()
        assert sqlite3.connect is _REAL_CONNECT and os.fsync is _REAL_FSYNC
    finally:
        outer.undo()


@pytest.mark.durable_disk
def test_a_durable_disk_test_keeps_the_real_flushes(tmp_path):
    assert not getattr(sqlite3.connect, "no_disk_sync", False)
    assert os.fsync is not _no_disk_sync._no_flush
    with sqlite3.connect(str(tmp_path / "a.db")) as conn:
        conn.execute("PRAGMA synchronous=EXTRA")
        assert _sync(conn) == 3
