"""Keep-warm (``daemon/keepwarm.py``, claunch-uz50d).

Pins the decisions the user fixed in thread th-8661f7: a session in a window
episode is kept warm for at most two hours from the episode's start; a keep
timer keeps it warm until it ends; a TTL is 5m or 1h and an unrecorded one
counts as 5m; a session whose last model activity is already older than its
TTL is not pinged (the emergency stop); a ping goes only to an idle session.
Every function takes ``now`` so nothing here reads the host wall clock.
"""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

import pytest

from claude_launcher.daemon import keepwarm as kw
from claude_launcher.daemon.harness import SessionDef

NOW = 1_800_000_000.0


def _sdef(**fields):
    base = {"name": "s", "env": {}, "settings_snapshot": None,
            "window_keepwarm": None, "keepwarm_until": None, "harness": "claude"}
    base.update(fields)
    return SimpleNamespace(**base)


def _eval(**over):
    args = dict(now=NOW, window_on=False, episode_start=None, window_limit=7200.0,
                timer_until=None, last_activity=None, last_ping=None, armed_at=None,
                ttl="5m", idle=True)
    args.update(over)
    return kw.evaluate(**args)


# --------------------------------------------------------------------------- #
# settings: TTL and the window default
# --------------------------------------------------------------------------- #
def test_ping_interval_leaves_a_margin_before_each_ttl():
    assert kw.ping_interval(300.0) == 270.0
    assert kw.ping_interval(3600.0) == 3420.0


def test_ttl_order_is_override_then_transcript_then_harness_env_then_5m():
    assert kw.resolve_ttl(_sdef(), None) == ("5m", "unrecorded (counts as 5m)")
    harness = _sdef(env={kw.HARNESS_TTL_ENV: "1h"})
    assert kw.resolve_ttl(harness, None)[0] == "1h"
    assert kw.resolve_ttl(harness, "5m") == ("5m", "transcript")
    pinned = _sdef(env={kw.TTL_ENV: "1h", kw.HARNESS_TTL_ENV: "5m"})
    assert kw.resolve_ttl(pinned, "5m")[0] == "1h"
    # auto (or junk) defers to the next source.
    assert kw.resolve_ttl(_sdef(env={kw.TTL_ENV: "auto"}), "1h") == ("1h", "transcript")


def test_window_default_follows_session_then_snapshot_env_then_off():
    assert kw.window_setting(_sdef()) == (False, "default")
    snap = {"env": {kw.WINDOW_ENV: "1"}, "sources": {kw.WINDOW_ENV: "template:t1"}}
    assert kw.window_setting(_sdef(settings_snapshot=snap)) == (True, "template:t1")
    assert kw.window_setting(_sdef(settings_snapshot=snap, env={kw.WINDOW_ENV: "off"})) == (
        False, "session")
    explicit = _sdef(settings_snapshot=snap, window_keepwarm=False)
    assert kw.window_setting(explicit) == (False, "session")


# --------------------------------------------------------------------------- #
# reading the transcript
# --------------------------------------------------------------------------- #
def _assistant(ts, five=0, hour=0):
    return json.dumps({"type": "assistant", "timestamp": ts, "message": {"usage": {
        "cache_creation": {"ephemeral_5m_input_tokens": five,
                           "ephemeral_1h_input_tokens": hour}}}})


def test_tail_gives_last_assistant_time_and_newest_cache_class():
    blob = "\n".join([
        _assistant("2026-12-16T00:00:00Z", hour=10),
        _assistant("2026-12-16T00:01:00Z", five=5),
        _assistant("2026-12-16T00:02:00Z"),
        json.dumps({"type": "user", "timestamp": "2026-12-16T00:03:00Z"}),
        "not json",
    ]).encode()
    last, ttl = kw.read_claude_tail(blob)
    assert last == kw._stamp("2026-12-16T00:02:00Z")
    assert ttl == "5m"
    assert kw.read_claude_tail(b"") == (None, None)


def test_reader_keeps_a_ttl_once_seen(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_text(_assistant("2026-12-16T00:00:00Z", hour=3) + "\n", encoding="utf-8")
    reader = kw.TranscriptReader()
    assert reader.read(path)[1] == "1h"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(_assistant("2026-12-16T00:05:00Z") + "\n")
    last, ttl = reader.read(path)
    assert ttl == "1h"
    assert last == kw._stamp("2026-12-16T00:05:00Z")
    assert reader.read(tmp_path / "missing.jsonl") == (None, None)


# --------------------------------------------------------------------------- #
# the decision
# --------------------------------------------------------------------------- #
def test_nothing_asks_for_keep_warm_means_off():
    view = _eval(last_activity=NOW - 280)
    assert view["state"] == "off" and not view["due"]


def test_window_episode_pings_an_idle_session_one_interval_after_activity():
    view = _eval(window_on=True, episode_start=NOW - 600, last_activity=NOW - 271)
    assert view["state"] == "on" and view["due"]
    assert view["next_ping_at"] == NOW - 271 + 270
    assert view["modes"] == ["window"]
    assert not _eval(window_on=True, episode_start=NOW - 600,
                     last_activity=NOW - 260)["due"]


def test_a_busy_session_is_not_pinged():
    view = _eval(window_on=True, episode_start=NOW - 600, last_activity=NOW - 280, idle=False)
    assert view["state"] == "on" and not view["due"]


def test_the_last_ping_restarts_the_interval():
    view = _eval(window_on=True, episode_start=NOW - 900, last_activity=NOW - 290,
                 last_ping=NOW - 20)
    assert not view["due"]
    assert view["next_ping_at"] == NOW - 20 + 270


def test_window_guarantee_ends_two_hours_after_the_episode_start():
    inside = _eval(window_on=True, episode_start=NOW - 7199, last_activity=NOW - 280)
    assert inside["state"] == "on" and inside["window_until"] == NOW + 1
    past = _eval(window_on=True, episode_start=NOW - 7200, last_activity=NOW - 280)
    assert past["state"] == "off" and past["window_expired"]


def test_window_off_ignores_the_episode():
    view = _eval(window_on=False, episode_start=NOW - 60, last_activity=NOW - 280)
    assert view["state"] == "off" and view["window_until"] is None


def test_timer_keeps_warm_until_it_ends_and_uses_the_1h_interval():
    view = _eval(timer_until=NOW + 600, last_activity=NOW - 3430, ttl="1h")
    assert view["modes"] == ["timer"] and view["due"]
    assert _eval(timer_until=NOW, last_activity=NOW - 3430, ttl="1h")["state"] == "off"


def test_cache_estimated_expired_stops_keep_warm():
    view = _eval(timer_until=NOW + 600, last_activity=NOW - 301)
    assert view["state"] == "stopped" and not view["due"]
    # A recent ping still counts as activity that kept the cache.
    view = _eval(timer_until=NOW + 600, last_activity=NOW - 5000, last_ping=NOW - 280)
    assert view["state"] == "on" and view["due"]


def test_unknown_activity_waits_one_interval_from_arming():
    view = _eval(timer_until=NOW + 600, armed_at=NOW - 271)
    assert view["state"] == "on" and view["due"] and view["risk"] is None


def test_risk_is_age_over_ttl():
    assert _eval(last_activity=NOW - 150)["risk"] == 0.5
    assert _eval(last_activity=NOW - 1800, ttl="1h")["risk"] == 0.5


# --------------------------------------------------------------------------- #
# the clock
# --------------------------------------------------------------------------- #
class _Session:
    def __init__(self, sdef, status="idle", held_at=None):
        self.sdef = sdef
        self._status = status
        self.held_at = held_at
        self.exited = False
        self.typed = []

    def status(self):
        return self._status

    async def deliver(self, text):
        self.typed.append(text)
        return True


class _Manager:
    def __init__(self, *sessions):
        self.sessions = list(sessions)

    def list(self):
        return self.sessions


class _Window:
    def __init__(self, episodes):
        self.episodes = episodes

    def session_episodes(self):
        return dict(self.episodes)


def _clock(tmp_path, sessions, episodes, activity):
    paths = {}
    for s in sessions:
        path = tmp_path / f"{s.sdef.name}.jsonl"
        stamp = activity.get(s.sdef.name)
        if stamp is not None:
            from datetime import datetime, timezone
            iso = datetime.fromtimestamp(stamp, timezone.utc).isoformat()
            path.write_text(_assistant(iso, five=1) + "\n", encoding="utf-8")
        paths[s.sdef.name] = path
    return kw.KeepWarmClock(_Manager(*sessions), _Window(episodes),
                            locate=lambda sdef: paths[sdef.name])


def test_clock_pings_due_idle_window_sessions_only(tmp_path):
    on = _Session(_sdef(name="a", window_keepwarm=True))
    busy = _Session(_sdef(name="b", window_keepwarm=True), status="working")
    held = _Session(_sdef(name="c", window_keepwarm=True), held_at=NOW - 10)
    off = _Session(_sdef(name="d"))
    sessions = [on, busy, held, off]
    clock = _clock(tmp_path, sessions, {n: NOW - 600 for n in "abcd"},
                   {n: NOW - 280 for n in "abcd"})
    sent = asyncio.run(clock.tick(now=NOW))
    assert sent == ["a"]
    assert on.typed == [kw.PING_TEXT]
    assert clock.view("a")["last_ping"] == NOW
    assert clock.view("d")["state"] == "off"
    # The ping restarts the interval: the next tick sends nothing.
    assert asyncio.run(clock.tick(now=NOW + 15)) == []


def test_clock_refresh_reflects_a_new_timer_without_a_ping(tmp_path):
    s = _Session(_sdef(name="a"))
    clock = _clock(tmp_path, [s], {}, {"a": NOW - 100})
    asyncio.run(clock.tick(now=NOW))
    assert clock.view("a")["state"] == "off"
    s.sdef.keepwarm_until = NOW + 1800
    view = clock.refresh(s, now=NOW + 1)
    assert view["state"] == "on" and view["timer_active"] and not view["due"]
    assert s.typed == []


# --------------------------------------------------------------------------- #
# the window's episodes and the session definition
# --------------------------------------------------------------------------- #
def test_session_episodes_name_holders_and_waiters(tmp_path):
    from claude_launcher.daemon import window as window_mod

    shape = dict(window_mod.DEFAULT_LIMITS, lane_targeted=0, lane_sweep=0)
    w = window_mod.WindowManager(None, caps=lambda: (1, 0), limits=lambda: shape,
                                 state_path=tmp_path / "window.json", cores=32)

    async def run():
        held = await w.acquire("targeted", session="a", pid=os.getpid())
        assert held["granted"]
        waiter = asyncio.create_task(
            w.acquire("sweep", session="b", pid=os.getpid(), wait=5))
        await asyncio.sleep(0)
        episodes = w.session_episodes()
        assert set(episodes) == {"a", "b"}
        assert all(isinstance(v, float) for v in episodes.values())
        w.release(grant_id=held["grant_id"])
        result = await waiter
        w.release(grant_id=result["grant_id"])
        assert w.session_episodes() == {}
    asyncio.run(run())


def test_session_def_round_trips_the_keep_warm_fields():
    plain = SessionDef.from_dict({"name": "x"})
    assert plain.window_keepwarm is None and plain.keepwarm_until is None
    assert "window_keepwarm" not in plain.to_dict()
    set_ = SessionDef.from_dict({"name": "x", "window_keepwarm": False,
                                 "keepwarm_until": NOW})
    again = SessionDef.from_dict(set_.to_dict())
    assert again.window_keepwarm is False and again.keepwarm_until == NOW


@pytest.mark.parametrize("raw, read", [("on", True), ("0", False), (3, None), ("maybe", None)])
def test_session_def_reads_a_stored_flag_or_drops_it(raw, read):
    assert SessionDef.from_dict({"name": "x", "window_keepwarm": raw}).window_keepwarm is read


@pytest.mark.parametrize("raw", ["soon", [1]])
def test_session_def_drops_an_unreadable_timer_end(raw):
    assert SessionDef.from_dict({"name": "x", "keepwarm_until": raw}).keepwarm_until is None
