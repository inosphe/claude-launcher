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


# --------------------------------------------------------------------------- #
# the clock's tick: /compact goes through deliver_command, once, idle only
# --------------------------------------------------------------------------- #
from types import SimpleNamespace as _NS  # noqa: E402

NOW = 1_800_000_000.0


class _Typed:
    """A session double that records which path typed what."""

    def __init__(self, name="r", status="idle", env=None):
        self.sdef = _NS(name=name, env=dict(env or {}), settings_snapshot=None,
                        window_keepwarm=None, keepwarm_until=None, harness="claude")
        self._status = status
        self.held_at = None
        self.exited = False
        self.delivered = []
        self.commands = []

    def status(self):
        return self._status

    async def deliver(self, text):
        self.delivered.append(text)
        return True

    async def deliver_command(self, text):
        self.commands.append(text)
        return True


def _tick_clock(tmp_path, monkeypatch, sessions, *, age, tokens=450_000,
                rng=(400_000, 600_000)):
    import asyncio  # noqa: F401
    from datetime import datetime, timezone

    from claude_launcher.daemon import ctxsize

    monkeypatch.setattr(ctxsize, "compact_range_of", lambda sdef: rng)
    monkeypatch.setattr(ctxsize, "for_session", lambda sdef: {"tokens": tokens})
    paths = {}
    iso = datetime.fromtimestamp(NOW - age, timezone.utc).isoformat()
    line = ('{"type": "assistant", "timestamp": "%s", "message": {"usage": '
            '{"cache_creation": {"ephemeral_5m_input_tokens": 1, '
            '"ephemeral_1h_input_tokens": 0}}}}' % iso)
    for s in sessions:
        path = tmp_path / f"{s.sdef.name}.jsonl"
        path.write_text(line + "\n", encoding="utf-8")
        paths[s.sdef.name] = path
    manager = _NS(list=lambda: list(sessions))
    window = _NS(session_episodes=lambda: {})
    return keepwarm.KeepWarmClock(manager, window, locate=lambda sdef: paths[sdef.name])


def test_tick_types_compact_as_a_command_once(tmp_path, monkeypatch):
    import asyncio

    s = _Typed()
    clock = _tick_clock(tmp_path, monkeypatch, [s], age=280)
    asyncio.run(clock.tick(now=NOW))
    # deliver would put its time stamp line ahead of /compact (claunch-iod34
    # review): the command must arrive alone, through deliver_command.
    assert s.commands == [keepwarm.COMPACT_TEXT]
    assert s.delivered == []
    asyncio.run(clock.tick(now=NOW + 5))
    assert s.commands == [keepwarm.COMPACT_TEXT]


@pytest.mark.parametrize("age,tokens,status", [
    (100, 450_000, "idle"),     # before the ping interval: still warm
    (400, 450_000, "idle"),     # past the TTL: already cold
    (280, 300_000, "idle"),     # below min
    (280, 450_000, "busy"),     # a turn is running
])
def test_tick_leaves_the_session_alone(tmp_path, monkeypatch, age, tokens, status):
    import asyncio

    s = _Typed(status=status)
    clock = _tick_clock(tmp_path, monkeypatch, [s], age=age, tokens=tokens)
    asyncio.run(clock.tick(now=NOW))
    assert s.commands == [] and s.delivered == []


def test_tick_rechecks_idle_right_before_typing(tmp_path, monkeypatch):
    import asyncio

    s = _Typed()
    clock = _tick_clock(tmp_path, monkeypatch, [s], age=280)
    reads = iter(["idle", "idle", "busy"])
    s.status = lambda: next(reads, "busy")
    asyncio.run(clock.tick(now=NOW))
    assert s.commands == []


def test_a_refused_command_is_tried_again(tmp_path, monkeypatch):
    import asyncio

    s = _Typed()

    async def refuse(text):
        s.commands.append(text)
        return False

    s.deliver_command = refuse
    clock = _tick_clock(tmp_path, monkeypatch, [s], age=280)
    asyncio.run(clock.tick(now=NOW))
    asyncio.run(clock.tick(now=NOW + 5))
    assert s.commands == [keepwarm.COMPACT_TEXT, keepwarm.COMPACT_TEXT]


# --------------------------------------------------------------------------- #
# Session.deliver_command: no stamp, no carried notices
# --------------------------------------------------------------------------- #
def test_deliver_command_pastes_the_bare_command():
    import asyncio

    from claude_launcher.daemon.session import Session

    pasted = []

    class _Fake:
        exited = False
        held_at = None
        sdef = _NS(name="f")

        def __init__(self):
            self._delivery_lock = asyncio.Lock()
            self._bash_mode = False
            self._draft_chars = 0

        async def _await_readable(self):
            return None

        async def await_keyboard_quiet(self, timeout=None):
            return True

        def draft_open(self):
            return False

        async def paste(self, text, *, enter=False):
            pasted.append((text, enter))

    fake = _Fake()
    fake._deliver = Session._deliver.__get__(fake)
    held = []
    fake._attached_notices = _NS(take=lambda: held.append("taken") or ["n"])
    assert asyncio.run(Session.deliver_command(fake, "/compact")) is True
    assert pasted == [("/compact", True)]
    assert held == []          # held notices are left for the next delivery


# --------------------------------------------------------------------------- #
# the context window cuts max, at launch and in the gauge
# --------------------------------------------------------------------------- #
def test_launch_cuts_max_to_the_declared_window(home, tmp_path, monkeypatch, caplog):
    from claude_launcher import profile as profile_mod
    from claude_launcher.daemon import ctxsize, harness as harness_mod
    from claude_launcher.daemon.harness import SessionDef

    profile_mod.create("work")
    monkeypatch.setattr(ctxsize, "declared_context_window", lambda sdef: 500_000)
    sdef = harness_mod.normalize(SessionDef(
        name="x", profile="work", cwd=str(tmp_path),
        env={compact_range.RANGE_ENV: "400000,600000", COMPACT_WINDOW_ENV: "350000"},
    ))
    with caplog.at_level("WARNING"):
        _, env, _ = harness_mod.build_command(sdef)
    assert env[COMPACT_WINDOW_ENV] == "500000"
    assert "above the model's context window" in caplog.text


def test_launch_writes_max_over_the_pinned_window(home, tmp_path, monkeypatch):
    from claude_launcher import profile as profile_mod
    from claude_launcher.daemon import ctxsize, harness as harness_mod
    from claude_launcher.daemon.harness import SessionDef

    profile_mod.create("work")
    monkeypatch.setattr(ctxsize, "declared_context_window", lambda sdef: None)
    sdef = harness_mod.normalize(SessionDef(
        name="x", profile="work", cwd=str(tmp_path),
        env={compact_range.RANGE_ENV: "400000,600000", COMPACT_WINDOW_ENV: "350000"},
    ))
    _, env, _ = harness_mod.build_command(sdef)
    assert env[COMPACT_WINDOW_ENV] == "600000"


# --------------------------------------------------------------------------- #
# spawn and the restart route carry the range
# --------------------------------------------------------------------------- #
_PARENT = {
    "name": "lead", "harness": "claude", "profile": "talk", "cwd": "/tmp/p",
    "args": [], "env": {"A": "1"}, "effort": None,
}


def test_spawn_sets_the_range_and_says_the_window_is_ignored(home):
    from claude_launcher import profile as profile_mod, spawn

    profile_mod.create("talk")
    warnings = []
    child = spawn.check(
        spawn.SpawnPolicy.load(),
        {"auto_compact": {"enabled": True, "window": 300000,
                          "range": [400000, 600000]}},
        parent=_PARENT, depth=0, warnings=warnings,
    )
    assert child["env"][compact_range.RANGE_ENV] == "400000,600000"
    assert any("ignored" in w for w in warnings)
    dropped = spawn.check(
        spawn.SpawnPolicy.load(),
        {"auto_compact": {"enabled": True, "range": None}},
        parent={**_PARENT, "env": {compact_range.RANGE_ENV: "1,2"}}, depth=0,
    )
    assert compact_range.RANGE_ENV not in dropped["env"]
    with pytest.raises(ValueError):
        spawn.check(spawn.SpawnPolicy.load(),
                    {"auto_compact": {"enabled": True, "range": "5,1"}},
                    parent=_PARENT, depth=0)


def test_restart_route_sets_and_drops_the_range(home, tmp_path, monkeypatch):
    import asyncio
    import sys
    import time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher import profile as profile_mod
    from claude_launcher.daemon import harness as harness_mod
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.harness import SessionDef
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    child = "import sys\nprint('READY')\nfor line in sys.stdin:\n    pass\n"
    monkeypatch.setattr(
        harness_mod, "build_command",
        lambda sdef, *, restoring=False, opening="":
            ([sys.executable, "-u", "-c", child], {"CLAUNCH_SESSION": sdef.name}, sdef.cwd))
    profile_mod.create("p1")
    bearer = {"Authorization": "Bearer sekrit"}

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(),
                        mesh=MeshManager(mgr, root=tmp_path / "mesh"))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            mgr.create(SessionDef(name="s1", harness="claude", profile="p1",
                                  cwd=str(tmp_path)))
            url = "/api/sessions/s1/auto-compact"
            resp = await client.post(url, json={"enabled": True, "window": None,
                                                "range": [400000, 600000]},
                                     headers=bearer)
            assert resp.status == 200
            assert (await resp.json())["env"] == {compact_range.RANGE_ENV: "400000,600000"}
            resp = await client.post(url, json={"enabled": True, "range": "9,1"},
                                     headers=bearer)
            assert resp.status == 400
            resp = await client.post(url, json={"enabled": True, "window": None,
                                                "range": None}, headers=bearer)
            assert resp.status == 200
            assert (await resp.json())["env"] == {}
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_deliver_command_refuses_anything_but_one_slash_line():
    import asyncio

    from claude_launcher.daemon.session import Session

    fake = _NS(exited=False, held_at=None)
    for bad in ("compact", "/compact\nmore", "/compact\r"):
        with pytest.raises(ValueError):
            asyncio.run(Session.deliver_command(fake, bad))


# --------------------------------------------------------------------------- #
# codex and pi compact at the range's min (claunch-2cqjp)
# --------------------------------------------------------------------------- #
_DS = {
    "api_key": "sk-ds",
    "endpoints": {"openai": "https://api.example.com"},
    "models": {"default": "flash", "small": "flash", "large": "pro"},
    "context_window": 1_000_000,
}


def _harness_profile(name, harness, auto_compact_at=None):
    """A codex or pi profile on a provider that declares ``auto_compact_at``
    or not -- the second leg of claunch-iod34's order."""
    from claude_launcher import lineage, profile as profile_mod, store

    provider = dict(_DS)
    if auto_compact_at is not None:
        provider["auto_compact_at"] = auto_compact_at
    store.update(lambda doc: doc.setdefault("providers", {}).update({"ds-" + name: provider}))
    p = profile_mod.create(name)
    store.set_profile_field(p.name, "provider", "ds-" + name)
    lineage.set_harness(p, harness)
    return p


def _fallback(monkeypatch, *, harness, env, lineage_env=None):
    from claude_launcher.daemon import ctxsize

    monkeypatch.setattr(ctxsize, "lineage_env_of", lambda sdef: dict(lineage_env or {}))
    monkeypatch.setattr(ctxsize, "declared_context_window", lambda sdef: None)
    return ctxsize.fallback_compact_at(_NS(harness=harness, env=env))


def test_fallback_is_the_range_min_for_codex_and_pi(monkeypatch):
    rng = {compact_range.RANGE_ENV: "400000,600000"}
    assert _fallback(monkeypatch, harness="codex", env=rng) == 400_000
    assert _fallback(monkeypatch, harness="pi", env={}, lineage_env=rng) == 400_000


def test_fallback_is_none_for_claude_without_a_range_or_with_auto_compact_off(monkeypatch):
    rng = {compact_range.RANGE_ENV: "400000,600000"}
    assert _fallback(monkeypatch, harness="claude", env=rng) is None
    assert _fallback(monkeypatch, harness=None, env=rng) is None
    assert _fallback(monkeypatch, harness="codex", env={}) is None
    assert _fallback(monkeypatch, harness="codex",
                     env={**rng, "DISABLE_AUTO_COMPACT": "1"}) is None


def test_fallback_is_none_for_a_harness_whose_translator_has_no_threshold(monkeypatch):
    # A dsh harness (or any declared one) is translated without
    # auto_compact_at, so a min drawn for it would not be where it compacts.
    rng = {compact_range.RANGE_ENV: "400000,600000"}
    assert _fallback(monkeypatch, harness="dsh-tui", env=rng) is None
    assert _fallback(monkeypatch, harness="my-harness", env=rng) is None


def test_the_sessions_own_window_comes_before_the_range_min(monkeypatch):
    # claunch-iod34's order: session window > auto_compact_at > min(range).
    env = {compact_range.RANGE_ENV: "400000,600000", COMPACT_WINDOW_ENV: "500000"}
    assert _fallback(monkeypatch, harness="codex", env=env) is None


def test_codex_translation_takes_the_range_min_only_without_auto_compact_at(home):
    from claude_launcher import harnesses, runner

    entry = harnesses.get("codex")
    kept = _harness_profile("cxa", "codex", auto_compact_at=900_000)
    args = runner.harness_launch_args(kept, entry, [], compact_at=400_000)
    assert "model_auto_compact_token_limit=900000" in args
    assert "model_auto_compact_token_limit=400000" not in args
    bare = _harness_profile("cxb", "codex")
    assert not any("model_auto_compact_token_limit" in a
                   for a in runner.harness_launch_args(bare, entry, []))
    assert "model_auto_compact_token_limit=400000" in runner.harness_launch_args(
        bare, entry, [], compact_at=400_000)


def test_pi_reserve_follows_the_range_min_only_without_auto_compact_at(home):
    import json

    from claude_launcher import credentials, harnesses, runner

    entry = harnesses.get("pi")
    kept = _harness_profile("pwa", "pi", auto_compact_at=900_000)
    credentials.save_token(kept, "stored")
    runner.finalize_harness_env(kept, entry, {}, compact_at=400_000)
    settings = kept.config_dir / "pi" / "settings.json"
    assert json.loads(settings.read_text())["compaction"]["reserveTokens"] == 100_000
    bare = _harness_profile("pwb", "pi")
    credentials.save_token(bare, "stored")
    runner.finalize_harness_env(bare, entry, {}, compact_at=400_000)
    settings = bare.config_dir / "pi" / "settings.json"
    assert json.loads(settings.read_text())["compaction"]["reserveTokens"] == 600_000


def _codex_launch(tmp_path, monkeypatch, profile):
    from claude_launcher.daemon import ctxsize, harness as harness_mod
    from claude_launcher.daemon.harness import SessionDef

    monkeypatch.setattr(ctxsize, "declared_context_window", lambda sdef: None)
    sdef = harness_mod.normalize(SessionDef(
        name="x-" + profile, harness="codex", profile=profile, cwd=str(tmp_path),
        env={compact_range.RANGE_ENV: "400000,600000"},
    ))
    argv, env, _ = harness_mod.build_command(sdef)
    return sdef, argv, env


def test_codex_launch_compacts_at_the_range_min(home, tmp_path, monkeypatch):
    from claude_launcher.daemon import ctxsize

    _harness_profile("cxb", "codex")
    sdef, argv, env = _codex_launch(tmp_path, monkeypatch, "cxb")
    assert "model_auto_compact_token_limit=400000" in argv
    assert COMPACT_WINDOW_ENV not in env       # claude's knob is not written
    assert ctxsize.compact_window_of(sdef) == 400_000


def test_codex_launch_keeps_the_profiles_auto_compact_at(home, tmp_path, monkeypatch):
    from claude_launcher.daemon import ctxsize

    _harness_profile("cxa", "codex", auto_compact_at=900_000)
    sdef, argv, env = _codex_launch(tmp_path, monkeypatch, "cxa")
    assert "model_auto_compact_token_limit=900000" in argv
    assert "model_auto_compact_token_limit=400000" not in argv
    assert ctxsize.compact_window_of(sdef) == 900_000
