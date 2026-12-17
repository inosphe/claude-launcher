"""The compaction range (claunch-iod34): parsing, the spawn threshold and the
keep-warm clock's /compact decision."""

from __future__ import annotations

import pytest

from claude_launcher import compact_range
from claude_launcher.auto_compact import COMPACT_WINDOW_ENV
from claude_launcher.daemon import keepwarm


@pytest.mark.parametrize(
    "raw,expect",
    [
        ("400000,600000", (400000, 600000)),
        ("[400000, 600000]", (400000, 600000)),
        ("400_000;600_000", (400000, 600000)),
        ([400000, 600000], (400000, 600000)),
        (None, None),
        ("", None),
        ("  ", None),
    ],
)
def test_parse_accepts_the_spellings(raw, expect):
    assert compact_range.parse(raw) == expect


@pytest.mark.parametrize("raw", ["400000", "a,b", "600000,400000", "5,5", "0,10", "1,2,3"])
def test_parse_refuses_unusable_ranges(raw):
    with pytest.raises(compact_range.RangeError):
        compact_range.parse(raw)


def test_parse_cuts_max_to_the_context_window():
    assert compact_range.parse("400000,600000", context_window=500000) == (400000, 500000)
    with pytest.raises(compact_range.RangeError):
        compact_range.parse("400000,600000", context_window=300000)


def test_apply_writes_max_over_a_pinned_window():
    env = {compact_range.RANGE_ENV: "400000,600000", COMPACT_WINDOW_ENV: "400000"}
    compact_range.apply(env, claude=True)
    assert env[COMPACT_WINDOW_ENV] == "600000"


def test_auto_compact_off_wins_over_the_range():
    env = {compact_range.RANGE_ENV: "400000,600000", "DISABLE_AUTO_COMPACT": "1"}
    compact_range.apply(env, claude=True)
    assert COMPACT_WINDOW_ENV not in env
    assert compact_range.of_env(env) is None


def test_apply_leaves_other_harnesses_and_unset_ranges_alone():
    env = {compact_range.RANGE_ENV: "400000,600000", COMPACT_WINDOW_ENV: "400000"}
    compact_range.apply(env, claude=False)
    assert env[COMPACT_WINDOW_ENV] == "400000"
    env = {COMPACT_WINDOW_ENV: "400000"}
    compact_range.apply(env, claude=True)
    assert env == {COMPACT_WINDOW_ENV: "400000"}


def test_apply_ignores_a_garbled_range():
    env = {compact_range.RANGE_ENV: "nope", COMPACT_WINDOW_ENV: "400000"}
    compact_range.apply(env, claude=True)
    assert env[COMPACT_WINDOW_ENV] == "400000"


def test_with_range_writes_and_removes():
    env = compact_range.with_range({"X": "1"}, (1, 2))
    assert env[compact_range.RANGE_ENV] == "1,2"
    assert compact_range.RANGE_ENV not in compact_range.with_range(env, None)


# --------------------------------------------------------------------------- #
# the clock's decision
# --------------------------------------------------------------------------- #
def _view(*, age, modes=(), last=1000.0, ttl=300.0):
    return {"modes": list(modes), "last_activity": last, "age": age, "ttl_seconds": ttl}


def _decide(view, **kw):
    args = dict(rng=(400000, 600000), tokens=450000, idle=True, last_compact=None, now=0.0)
    args.update(kw)
    return keepwarm.compact_decision(view, **args)


def test_compacts_an_idle_session_past_min_just_before_expiry():
    assert _decide(_view(age=280.0))


def test_does_not_compact_before_the_ping_point():
    assert _decide(_view(age=100.0)) is None


def test_does_not_compact_a_cold_session():
    assert _decide(_view(age=301.0)) is None


def test_does_not_compact_below_min():
    assert _decide(_view(age=280.0), tokens=399999) is None


def test_keep_warm_keeps_the_cache_while_a_mode_is_active():
    assert _decide(_view(age=280.0, modes=["window"])) is None


def test_does_not_compact_a_busy_session():
    assert _decide(_view(age=280.0), idle=False) is None


def test_does_not_compact_without_a_range_or_a_reading():
    assert _decide(_view(age=280.0), rng=None) is None
    assert _decide(_view(age=280.0), tokens=None) is None


def test_compacts_once_until_activity_follows():
    assert _decide(_view(age=280.0, last=1000.0), last_compact=1010.0) is None
    assert _decide(_view(age=280.0, last=1020.0), last_compact=1010.0)


def test_uses_the_one_hour_ttl():
    assert _decide(_view(age=3500.0, ttl=3600.0))
    assert _decide(_view(age=280.0, ttl=3600.0)) is None


def test_from_request_reads_the_range_key():
    assert compact_range.from_request({"enabled": True}) == (False, None)
    assert compact_range.from_request({"range": None}) == (True, None)
    assert compact_range.from_request({"range": [400000, 600000]}) == (True, (400000, 600000))
    assert compact_range.from_request({"range": "400000,600000"}) == (True, (400000, 600000))
    with pytest.raises(ValueError):
        compact_range.from_request({"range": [600000, 400000]})


def test_context_reading_carries_the_session_range(monkeypatch):
    from types import SimpleNamespace

    from claude_launcher.daemon import ctxsize

    monkeypatch.setattr(ctxsize, "lineage_env_of", lambda sdef: {})
    monkeypatch.setattr(ctxsize, "declared_context_window", lambda sdef: None)
    sdef = SimpleNamespace(
        harness="claude", env={compact_range.RANGE_ENV: "400000,600000"},
        profile="", borrow="", null_token=False,
    )
    ctx = ctxsize.context_of(sdef, {"tokens": 1})
    assert ctx["compact_window"] == 600000
    assert ctx["compact_range"] == [400000, 600000]
    sdef.env["DISABLE_AUTO_COMPACT"] = "1"
    ctx = ctxsize.context_of(sdef, {"tokens": 1})
    assert "compact_range" not in ctx and "compact_window" not in ctx
