"""A resume spawn re-reads the profile's token (claunch-76qw2).

The question this pins: a session is paused, the operator changes the
profile's token while it is down, and the session is resumed. Does the new
process come up on the new token?

It does, because the token is never carried on the session: ``_prepare_launch``
calls ``harness.build_command`` on every launch (a restore included), and
``build_command`` calls ``runner.child_env(..., with_token=True)``, which reads
the profile's token file (``credentials.stored_token``) afresh. A pause kills
the process and keeps the record; ``respawn`` rebuilds the command from the
definition, so the token it reads is whatever the file holds *now*.

These tests hold that. The build-command half covers each answer to "whose
token" (own, pooled, pinned, provider, borrow, none) because the launch is the
one seam they all pass through; the manager half runs a real pause -> change ->
resume and reads the env the spawn was handed, which is what the question
actually asks.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from claude_launcher import credentials, profile, profile_keys, store
from claude_launcher import metering
from claude_launcher.daemon import harness as harness_mod
from claude_launcher.daemon import pty_backend
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager

OAUTH = "CLAUDE_CODE_OAUTH_TOKEN"


def _provider_free(monkeypatch) -> None:
    """Keep the launch off the routing shim: a provider override would
    otherwise need a running shim to resolve its base URL (routing.apply)."""
    monkeypatch.setattr(metering, "provider_enabled", lambda name, doc=None: False)


# --------------------------------------------------------------------------- #
# the seam every launch passes: build_command re-reads the token file
# --------------------------------------------------------------------------- #
def test_a_restore_re_reads_a_single_profile_token(home, tmp_path):
    p = profile.create("work")
    credentials.save_token(p, "token-v1")
    sdef = harness_mod.normalize(
        SessionDef(name="x", profile="work", cwd=str(tmp_path))
    )
    _, fresh, _ = harness_mod.build_command(sdef)
    assert fresh[OAUTH] == "token-v1"

    credentials.save_token(p, "token-v2")
    restored = harness_mod.normalize(
        SessionDef.from_dict(sdef.to_dict()), restoring=True
    )
    _, env, _ = harness_mod.build_command(restored, restoring=True)
    assert env[OAUTH] == "token-v2"


def test_a_restore_materializes_the_pinned_key_s_new_value(home, tmp_path):
    """A pinned key is re-written on every launch. When the operator rotates
    that key's *value*, the restore must hand the child the rotated one."""
    p = profile.create("work")
    k1 = profile_keys.add(p, "pin-v1", "one")
    profile_keys.add(p, "other", "two")
    sdef = harness_mod.normalize(
        SessionDef(name="x", profile="work", cwd=str(tmp_path), key_id=k1.id)
    )
    _, fresh, _ = harness_mod.build_command(sdef)
    assert fresh[OAUTH] == "pin-v1"

    profile_keys.replace(p, "pin-v2", k1.id)
    restored = harness_mod.normalize(
        SessionDef.from_dict(sdef.to_dict()), restoring=True
    )
    _, env, _ = harness_mod.build_command(restored, restoring=True)
    assert env[OAUTH] == "pin-v2"


def test_a_restore_on_a_provider_re_reads_the_bearer(home, tmp_path, monkeypatch):
    _provider_free(monkeypatch)
    store.update(lambda doc: doc.setdefault("providers", {}).update({"ds": {
        "endpoints": {"anthropic": "https://api.example.com/anthropic"},
        "models": {"default": "m", "small": "s", "large": "l"},
    }}))
    p = profile.create("work")
    store.set_profile_field(p.name, "provider", "ds")
    credentials.save_token(p, "prov-v1")
    sdef = harness_mod.normalize(
        SessionDef(name="x", profile="work", cwd=str(tmp_path))
    )
    _, fresh, _ = harness_mod.build_command(sdef)
    assert fresh["ANTHROPIC_AUTH_TOKEN"] == "prov-v1"

    credentials.save_token(p, "prov-v2")
    restored = harness_mod.normalize(
        SessionDef.from_dict(sdef.to_dict()), restoring=True
    )
    _, env, _ = harness_mod.build_command(restored, restoring=True)
    assert env["ANTHROPIC_AUTH_TOKEN"] == "prov-v2"


def test_a_restore_re_reads_the_lender_s_token(home, tmp_path):
    p = profile.create("work")
    credentials.save_token(p, "own-secret")
    lender = profile.create("lender")
    credentials.save_token(lender, "lend-v1")
    sdef = harness_mod.normalize(
        SessionDef(name="x", profile="work", cwd=str(tmp_path), borrow="lender")
    )
    _, fresh, _ = harness_mod.build_command(sdef)
    assert fresh[OAUTH] == "lend-v1"

    credentials.save_token(lender, "lend-v2")
    restored = harness_mod.normalize(
        SessionDef.from_dict(sdef.to_dict()), restoring=True
    )
    _, env, _ = harness_mod.build_command(restored, restoring=True)
    assert env[OAUTH] == "lend-v2"


def test_a_null_session_stays_tokenless_when_the_profile_gains_one(home, tmp_path):
    """``--null`` is the session's own answer, not "whatever the file holds"."""
    p = profile.create("work")
    credentials.save_token(p, "first")
    sdef = harness_mod.normalize(
        SessionDef(name="x", profile="work", cwd=str(tmp_path), null_token=True)
    )
    _, fresh, _ = harness_mod.build_command(sdef)
    assert OAUTH not in fresh

    credentials.save_token(p, "second")
    restored = harness_mod.normalize(
        SessionDef.from_dict(sdef.to_dict()), restoring=True
    )
    _, env, _ = harness_mod.build_command(restored, restoring=True)
    assert OAUTH not in env


def test_a_restore_after_the_token_was_cleared_carries_none(home, tmp_path):
    p = profile.create("work")
    credentials.save_token(p, "gone")
    sdef = harness_mod.normalize(
        SessionDef(name="x", profile="work", cwd=str(tmp_path))
    )
    _, fresh, _ = harness_mod.build_command(sdef)
    assert fresh[OAUTH] == "gone"

    credentials.clear_token(p)
    restored = harness_mod.normalize(
        SessionDef.from_dict(sdef.to_dict()), restoring=True
    )
    _, env, _ = harness_mod.build_command(restored, restoring=True)
    assert OAUTH not in env


# --------------------------------------------------------------------------- #
# the whole round: real pause, real token change, real resume
# --------------------------------------------------------------------------- #
class _Pty:
    pid = 4242

    def __init__(self):
        self._done = threading.Event()

    def read(self):
        self._done.wait()
        return b""

    def exit_code(self):
        return 0

    def close(self):
        pass

    def isalive(self):
        return not self._done.is_set()

    def terminate(self, force=False):
        self._done.set()

    def resize(self, cols, rows):
        pass

    def write(self, data, writer=None):
        pass

    def forget_writer(self, writer):
        pass


def _capture_every_spawn(monkeypatch) -> list:
    seen = []

    def fake_spawn(argv, *, env, cwd, cols, rows, name):
        seen.append(dict(env))
        return _Pty()

    monkeypatch.setattr(pty_backend, "spawn", fake_spawn)
    return seen


def test_a_paused_session_resumes_on_the_token_changed_while_it_was_down(
    home, tmp_path, monkeypatch
):
    """The question, end to end: pause s, change the token, resume s, and read
    the env the relaunched process was actually given."""
    seen = _capture_every_spawn(monkeypatch)
    p = profile.create("work")
    credentials.save_token(p, "before-pause")

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=True)
        s = await mgr.launch_async(
            mgr.stage(SessionDef(name="s1", profile="work", cwd=str(tmp_path)))
        )
        assert seen[-1][OAUTH] == "before-pause"
        old_conversation = s.sdef.conversation_id

        # A pause kills the process and keeps the record (manager.pause does
        # both); the marker is what a resume is filed under.
        s.exited = True
        s.paused_at = "2026-12-11T00:00:00+00:00"

        credentials.save_token(p, "after-pause")
        back = await mgr.respawn_async("s1")

        assert seen[-1][OAUTH] == "after-pause"
        # the resume is the same conversation and the same session name
        assert back.sdef.conversation_id == old_conversation
        assert back.sdef.name == "s1"
        back.pty.terminate()

    asyncio.run(run())


def test_a_paused_pool_session_resumes_on_the_rotated_value(home, tmp_path, monkeypatch):
    """A pool profile: the operator replaces the value of the key the session
    is on while it is paused; the resume hands the child the new value."""
    seen = _capture_every_spawn(monkeypatch)
    p = profile.create("work")
    profile_keys.add(p, "pool-one", "one")
    profile_keys.add(p, "pool-two", "two")

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=True)
        s = await mgr.launch_async(
            mgr.stage(SessionDef(name="s2", profile="work", cwd=str(tmp_path)))
        )
        on_key = seen[-1][OAUTH]
        assert on_key in {"pool-one", "pool-two"}
        s.exited = True
        s.paused_at = "2026-12-11T00:00:00+00:00"

        ident = profile_keys.identify(p, on_key)
        assert ident is not None
        profile_keys.replace(p, "rotated-value", ident)

        back = await mgr.respawn_async("s2")
        assert seen[-1][OAUTH] == "rotated-value"
        back.pty.terminate()

    asyncio.run(run())
