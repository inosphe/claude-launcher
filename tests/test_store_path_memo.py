"""``store.path()`` reuses its answer only while its inputs hold (claunch-ig7tu).

``config.sync_file()`` normalises the home and runs the real-home guards on
every call; ``store.path()`` keeps the last answer keyed on what that answer is
made from, so a changed home (the suite's ``home`` fixture, a CLI instance
switch) lands on the very next call and the guard still refuses a real home.
"""

from __future__ import annotations

import pytest

from claude_launcher import config, store


def _count_sync_file(monkeypatch) -> list:
    calls = []
    real = config.sync_file

    def counted():
        calls.append(1)
        return real()

    monkeypatch.setattr(config, "sync_file", counted)
    return calls


def test_repeat_calls_do_not_recompute(monkeypatch, home):
    calls = _count_sync_file(monkeypatch)
    first = store.path()
    for _ in range(5):
        assert store.path() == first
    assert len(calls) <= 1
    assert first == home / config.CONFIG_NAME or first.name == config.CONFIG_NAME


def test_a_changed_home_lands_on_the_next_call(monkeypatch, tmp_path):
    first = store.path()
    other = tmp_path / "other-home"
    monkeypatch.setenv(config.LAUNCHER_HOME_ENV, str(other))
    assert store.path() == other / config.CONFIG_NAME
    assert store.path() != first


def test_a_patched_launcher_home_is_honoured(monkeypatch, tmp_path):
    store.path()
    patched = tmp_path / "patched"
    monkeypatch.setattr(config, "launcher_home", lambda: patched)
    assert store.path() == patched / config.CONFIG_NAME


def test_the_real_home_guard_still_refuses(monkeypatch):
    store.path()  # an isolated answer is memoised first
    monkeypatch.setenv(config.LAUNCHER_HOME_ENV, str(config._DEFAULT_HOME))
    with pytest.raises(config.RealHomeInTest):
        store.path()
    # A refusal is not stored: it refuses again.
    with pytest.raises(config.RealHomeInTest):
        store.path()
