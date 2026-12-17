"""The pool settings the scheduler reads (claunch-i5bqz.15): each of its keys
is a row of ``POOL_SETTING_KEYS``, is saved and restored through
``set_settings``, and is read back by ``pool_scheduler.settings`` as written."""

from __future__ import annotations

import pytest

from claude_launcher import store
from claude_launcher.daemon import pool_scheduler, worker_pool
from claude_launcher.daemon.worker_pool import POOL_SETTING_KEYS, PoolError

SCHEDULER_FIELDS = ("schedule", "dispatch_order", "max_attempts", "claim_timeout", "remotes",
                    "push_protected", "push_timeout", "require_platform", "ref_grace", "ref_sweep",
                    "snapshot_untracked")


@pytest.fixture()
def saved(monkeypatch):
    doc = {}

    def _set(key, value):
        if value is None:
            doc.pop(key, None)
        else:
            doc[key] = value

    monkeypatch.setattr(store, "set_daemon_field", _set)
    monkeypatch.setattr(store, "daemon_config", lambda d=None: {**store.DAEMON_DEFAULTS, **doc})
    return doc


def test_every_scheduler_key_is_a_row_with_the_scheduler_default():
    for field in SCHEDULER_FIELDS:
        key, _kind, _lo, _hi = POOL_SETTING_KEYS[field]
        assert key == f"pool_{field}"
        assert store.DAEMON_DEFAULTS[key] == pool_scheduler.DEFAULTS[field]
    state = worker_pool.setting_state()
    assert set(state["kinds"]) == set(POOL_SETTING_KEYS)
    assert state["kinds"]["push_protected"] == "list"
    assert state["kinds"]["require_platform"] == "platform"
    assert state["kinds"]["dispatch_order"] == "order"
    assert "targeted_after" not in POOL_SETTING_KEYS
    assert state["kinds"]["remotes"] == "remotes"
    assert "remotes" not in state["limits"] and "max_attempts" in state["limits"]
    assert "pool_push_remote" not in store.DAEMON_DEFAULTS  # moved to pool_remotes["*"]


def test_the_scheduler_reads_what_was_saved_at_the_ends_of_each_range(saved):
    for field in ("max_attempts", "claim_timeout", "push_timeout",
                  "ref_grace", "ref_sweep"):
        _key, _kind, lo, hi = POOL_SETTING_KEYS[field]
        for value in (lo, hi):
            worker_pool.set_settings({field: value})
            assert pool_scheduler.settings()[field] == value, (field, value)


def test_each_key_is_saved_and_restored(saved):
    good = {"schedule": False, "dispatch_order": ["w-1", "local", "w-2"], "max_attempts": 5, "claim_timeout": 30,
            "remotes": {"claude-launcher": "github.ncsoft.com", "*": "upstream"},
            "push_protected": ["release", "main"], "push_timeout": 90,
            "ref_grace": 120, "ref_sweep": 60, "snapshot_untracked": False,
            "require_platform": {"os": "linux", "wsl": True, "python": "3.12"}}
    out = worker_pool.set_settings(good)
    for field, value in good.items():
        assert out["values"][field] == value
        assert pool_scheduler.settings()[field] == value
    worker_pool.set_settings({"push_protected": []})
    assert pool_scheduler.settings()["push_protected"] == []
    for field in good:
        out = worker_pool.set_settings({field: None})
        assert out["values"][field] == store.DAEMON_DEFAULTS[f"pool_{field}"]
    assert saved == {}


@pytest.mark.parametrize("bad", [
    {"schedule": 1}, {"dispatch_order": "local"}, {"dispatch_order": ["local", "local"]},
    {"dispatch_order": ["a b"]}, {"dispatch_order": [""]}, {"dispatch_order": [3]},
    {"dispatch_order": ["w"] * 51}, {"max_attempts": 0},
    {"max_attempts": 2.5}, {"max_attempts": 21}, {"max_attempts": True}, {"claim_timeout": 0},
    {"push_timeout": 3601}, {"remotes": "origin"}, {"remotes": {"ws": ""}}, {"remotes": {"ws": "two words"}},
    {"remotes": {"": "origin"}}, {"remotes": {"ws": 3}}, {"remotes": ["origin"]},
    {"push_protected": "master"}, {"push_protected": ["a b"]}, {"push_protected": [""]},
    {"require_platform": "linux"}, {"require_platform": {"os": "beos"}},
    {"require_platform": {"wsl": "yes"}}, {"require_platform": {"python": "3"}},
    {"require_platform": {"arch": "arm64"}},
])
def test_a_refused_value_writes_nothing(saved, bad):
    with pytest.raises(PoolError) as exc:
        worker_pool.set_settings({"heartbeat": 30, **bad})
    assert exc.value.status == 400
    assert saved == {}


def test_an_empty_platform_object_is_no_condition(saved):
    worker_pool.set_settings({"require_platform": {}})
    assert pool_scheduler.settings()["require_platform"] == {}
    assert worker_pool.platform_matches({"os": "linux"}, {}) is True


INT_FIELDS = [f for f, (_k, kind, _lo, _hi) in POOL_SETTING_KEYS.items() if kind == "int"]


def test_the_row_set_has_an_int_kind():
    assert "max_attempts" in INT_FIELDS


@pytest.mark.parametrize("field", INT_FIELDS)
def test_a_whole_float_is_saved_as_an_int(saved, field):
    key, _kind, lo, _hi = POOL_SETTING_KEYS[field]
    out = worker_pool.set_settings({field: float(lo + 1)})
    assert saved[key] == lo + 1 and type(saved[key]) is int
    assert type(out["values"][field]) is int


@pytest.mark.parametrize("field", INT_FIELDS)
def test_a_float_already_stored_is_read_not_refused(saved, field):
    key, _kind, lo, _hi = POOL_SETTING_KEYS[field]
    saved[key] = float(lo + 1)  # written before the whole float was narrowed on save
    assert worker_pool.setting_state()["values"][field] == lo + 1
    assert pool_scheduler.settings()[field] == lo + 1
    assert type(pool_scheduler.settings()[field]) is int


def test_the_stall_and_baseline_retry_keys_are_defaults_settings_and_api_fields(saved):
    """claunch-i5bqz.23: the three keys exist in the store defaults, are rows of
    ``POOL_SETTING_KEYS`` and appear in what ``/api/pool-setting`` answers."""
    for field, key, default in (("stall_timeout", "pool_stall_timeout", 1800),
                                ("stall_timeout_testing", "pool_stall_timeout_testing", 7200),
                                ("baseline_retry_interval", "pool_baseline_retry_interval", 300)):
        assert POOL_SETTING_KEYS[field][0] == key
        assert store.DAEMON_DEFAULTS[key] == default
        state = worker_pool.setting_state()
        assert state["defaults"][field] == default and state["values"][field] == default
        assert field in state["limits"]


def test_a_saved_dispatch_order_is_read_as_distinct_words_and_an_old_key_is_ignored(saved):
    """claunch-i5bqz.24: a value that is no list reads as empty; a stored
    ``pool_targeted_after`` changes nothing."""
    saved["pool_targeted_after"] = 30
    saved["pool_dispatch_order"] = "local"
    assert pool_scheduler.settings()["dispatch_order"] == []
    saved["pool_dispatch_order"] = ["w-1", "local", "w-1", "", 3]
    assert pool_scheduler.settings()["dispatch_order"] == ["w-1", "local"]
    assert "targeted_after" not in pool_scheduler.settings()


def test_the_lease_limit_is_a_default_a_row_and_an_api_field_apart_from_the_lease_timeout(saved):
    """claunch-i5bqz.48: ``pool_lease_limit`` (how long a lease may run) is its
    own key beside ``pool_lease_timeout`` (when a silent lease is reclaimed)."""
    assert POOL_SETTING_KEYS["lease_limit"] == ("pool_lease_limit", "number", 60, 604800)
    assert POOL_SETTING_KEYS["lease_timeout"][0] == "pool_lease_timeout"
    assert store.DAEMON_DEFAULTS["pool_lease_limit"] == 10800
    state = worker_pool.setting_state()
    assert state["defaults"]["lease_limit"] == 10800 and state["values"]["lease_limit"] == 10800
    assert "lease_limit" in state["limits"]
    out = worker_pool.set_settings({"lease_limit": 3600})
    assert saved["pool_lease_limit"] == 3600 and out["values"]["lease_limit"] == 3600
    assert worker_pool.settings()["lease_limit"] == 3600.0
    with pytest.raises(PoolError):
        worker_pool.set_settings({"lease_limit": 59})
