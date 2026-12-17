"""``daemon.pool_push_remote`` moves to ``daemon.pool_remotes["*"]``
(claunch-r1u0c, ``store.migrate_pool_remotes``). The config file is the one
the autouse ``home`` fixture isolates under ``tmp_path``."""

from __future__ import annotations

from claude_launcher import store
from claude_launcher.daemon import pool_scheduler


def _daemon(**block) -> None:
    doc = store.load()
    doc["daemon"] = dict(block)
    store.save(doc)


def test_an_old_string_becomes_star_and_the_old_key_is_gone():
    _daemon(pool_push_remote="github.ncsoft.com", pool_heartbeat=30)
    out = store.migrate_pool_remotes()
    assert out == {"ran": True, "old": "github.ncsoft.com", "moved": True, "kept": None}
    block = store.load()["daemon"]
    assert block == {"pool_remotes": {"*": "github.ncsoft.com"}, "pool_heartbeat": 30}
    assert pool_scheduler.settings()["remotes"] == {"*": "github.ncsoft.com"}


def test_a_star_already_there_is_kept_and_the_old_value_dropped():
    _daemon(pool_push_remote="upstream",
            pool_remotes={"*": "origin", "claude-launcher": "github.ncsoft.com"})
    out = store.migrate_pool_remotes()
    assert out["moved"] is False and out["kept"] == "origin"
    assert store.load()["daemon"] == {
        "pool_remotes": {"*": "origin", "claude-launcher": "github.ncsoft.com"}}


def test_workspace_entries_stay_beside_the_moved_star():
    _daemon(pool_push_remote="origin", pool_remotes={"claude-launcher": "github.ncsoft.com"})
    store.migrate_pool_remotes()
    remotes = pool_scheduler.settings()["remotes"]
    assert remotes == {"claude-launcher": "github.ncsoft.com", "*": "origin"}
    assert pool_scheduler.remote_of(remotes, "claude-launcher") == "github.ncsoft.com"
    assert pool_scheduler.remote_of(remotes, "shelter-zero-2") == "origin"


def test_no_old_key_rewrites_nothing(monkeypatch):
    _daemon(pool_remotes={"*": "origin"})
    saves = []
    monkeypatch.setattr(store, "save", lambda doc: saves.append(doc))
    assert store.migrate_pool_remotes()["ran"] is False
    assert saves == []


def test_a_value_that_names_no_remote_is_dropped():
    _daemon(pool_push_remote="", pool_heartbeat=30)
    out = store.migrate_pool_remotes()
    assert out["ran"] is True and out["moved"] is False
    assert store.load()["daemon"] == {"pool_heartbeat": 30}


def test_the_code_reads_no_old_key():
    _daemon(pool_push_remote="github.ncsoft.com")  # not migrated yet
    assert pool_scheduler.settings()["remotes"] == {}
    assert pool_scheduler.remote_of({}, "claude-launcher") == "origin"
