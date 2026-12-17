"""Switching a session's launcher key from the web UI (claunch-wllke.1).

A profile that holds a key pool picks one key per launch. This is the other
direction: a *session* pinned to one key of that pool, from the session rail,
with the harness restarted on it. Three pieces are held here —

* the pin itself (:attr:`SessionDef.key_id`), which must survive a daemon
  restart like the rest of the definition;
* the launch (:func:`daemon.harness.build_command`), which must write the
  pinned key on every launch — a restore included — and must *not* advance the
  rotation, so pinning one session does not steal another session's turn;
* the two routes: the masked key list the modal draws, and the pin-and-restart.

Nothing here starts a real ``claude``: the harness is a python child, the same
stand-in ``tests/test_reborrow.py`` uses for the restart skeleton.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time

import pytest

from claude_launcher import credentials, profile as profile_mod, profile_keys, usage
from claude_launcher.daemon import harness as harness_mod
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import ManagerError, SessionManager
from claude_launcher.daemon.mesh import MeshManager

CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)

TOKENS = ("sk-AAAA1111BBBB", "sk-CCCC2222DDDD")


def _register_py_harness() -> None:
    from claude_launcher import store

    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )


def _pooled_profile(name: str = "p1"):
    """A profile holding a two-key pool; returns ``(profile, [key ids])``."""
    prof = profile_mod.create(name)
    credentials.save_token(prof, TOKENS[0])
    profile_keys.add(prof, TOKENS[1], label="second")
    pool = profile_keys.load(prof)
    return prof, [key.id for key in pool.keys]


def _borrowing_pair():
    """A keyed-harness profile that borrows a pooled lender (claunch-e48es).

    Returns ``(runtime, lender, [lender key ids])``. The runtime profile holds
    a token of its own, so a launch that read *its* file instead of the
    lender's pool would be told apart.
    """
    from claude_launcher import lineage, store

    store.update(
        lambda doc: doc.setdefault("harnesses", {}).update(
            {"keyed": {"command": sys.executable, "auth": "api-key",
                       "token_env": "KEYED_API_KEY"}}
        )
    )
    runtime = profile_mod.create("work")
    lineage.set_harness(runtime, "keyed")
    credentials.save_token(runtime, "own-secret")
    lender, ids = _pooled_profile("lender")
    lineage.set_harness(lender, "claude")
    return runtime, lender, ids


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


def _fake_build_command(sdef, *, restoring=False, opening=""):
    return [sys.executable, "-u", "-c", CHILD], {"CLAUNCH_SESSION": sdef.name}, sdef.cwd


async def _serve(mgr, tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    mm = MeshManager(mgr, root=tmp_path / "mesh")
    app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


# --------------------------------------------------------------------------- #
# the launch: a pinned key is written, and the rotation is not advanced
# --------------------------------------------------------------------------- #
def test_a_pinned_launch_writes_that_key(home, tmp_path):
    prof, ids = _pooled_profile()
    _register_py_harness()

    selection = profile_keys.materialize(prof, ids[0])

    assert selection is not None
    assert selection.key.id == ids[0]
    assert credentials.stored_token(prof) == TOKENS[0]


def test_a_pinned_launch_does_not_advance_the_rotation(home):
    prof, ids = _pooled_profile()
    before = profile_keys.load(prof)
    assert before.cursor == ids[1]  # `add` left the cursor on the new key

    profile_keys.materialize(prof, ids[0])

    after = profile_keys.load(prof)
    # The cursor is the *strategy's* place in the list, not "what ran last":
    # pinning must not move it, or unpinning would resume from the pinned key
    # instead of from where the rotation really stood.
    assert after.cursor == before.cursor


def test_a_pinned_launch_counts_as_a_use(home):
    prof, ids = _pooled_profile()

    profile_keys.materialize(prof, ids[0])

    pool = profile_keys.load(prof)
    used = next(key for key in pool.keys if key.id == ids[0])
    assert used.use_count == 1
    assert used.last_used_at


def test_materialize_reports_a_key_the_pool_no_longer_holds(home):
    prof, ids = _pooled_profile()
    profile_keys.remove(prof, ids[0])

    assert profile_keys.materialize(prof, ids[0]) is None


def test_materialize_is_inert_without_a_pool(home):
    plain = profile_mod.create("plain")
    credentials.save_token(plain, TOKENS[0])

    assert profile_keys.materialize(plain, "k-whatever") is None
    assert credentials.stored_token(plain) == TOKENS[0]


def test_build_command_materializes_the_pinned_key_on_a_restore(home, tmp_path):
    """The point of the pin: another launch's rotation cannot move it."""
    prof, ids = _pooled_profile()
    _register_py_harness()

    # Somebody else's launch rotated the shared token file in between: the
    # pool's cursor sat on the second key, so rotation moved it to the first.
    profile_keys.select_for_launch(prof)
    assert credentials.stored_token(prof) == TOKENS[0]

    sdef = SessionDef(
        name="pinned", harness="py", profile=prof.selector, cwd=str(tmp_path),
        key_id=ids[1],
    )
    harness_mod.build_command(sdef, restoring=True)

    assert credentials.stored_token(prof) == TOKENS[1]


def test_build_command_leaves_a_stale_pin_to_the_strategy(home, tmp_path):
    """A key removed while a session was pinned to it must not kill the launch."""
    prof, ids = _pooled_profile()
    _register_py_harness()
    profile_keys.remove(prof, ids[0])

    sdef = SessionDef(
        name="stale", harness="py", profile=prof.selector, cwd=str(tmp_path),
        key_id=ids[0],
    )
    harness_mod.build_command(sdef)  # a new launch: falls back, does not raise

    assert credentials.stored_token(prof) in TOKENS


# --------------------------------------------------------------------------- #
# which key a launch was given (claunch-i985h)
# --------------------------------------------------------------------------- #
def test_launch_key_reads_the_key_out_of_the_childs_environment(home, tmp_path):
    """The one exact answer to "which key is this session on".

    The profile's token file is written by every launch of the pool, so after
    the spawn it can name another session's key. The token the child was given
    is in its environment, and that is what ``launch_key`` matches back.
    """
    prof, ids = _pooled_profile()
    _register_py_harness()
    sdef = SessionDef(
        name="s", harness="py", profile=prof.selector, cwd=str(tmp_path)
    )

    assert harness_mod.launch_key(sdef, {"CLAUDE_CODE_OAUTH_TOKEN": TOKENS[1]}) == ids[1]
    # A token from outside the pool names no key of it.
    assert harness_mod.launch_key(sdef, {"CLAUDE_CODE_OAUTH_TOKEN": "sk-nobody"}) is None
    assert harness_mod.launch_key(sdef, {}) is None


def test_launch_key_answers_none_for_a_launch_that_takes_no_key(home, tmp_path):
    """A null-token session injects no token, so it names no key."""
    prof, ids = _pooled_profile()
    _register_py_harness()
    env = {"CLAUDE_CODE_OAUTH_TOKEN": TOKENS[0]}

    sdef = SessionDef(name="n", harness="py", profile=prof.selector, cwd=str(tmp_path),
                      null_token=True)
    assert harness_mod.launch_key(sdef, env) is None


def test_launch_key_of_a_borrow_names_the_lenders_key(home, tmp_path):
    """A borrow spends the lender's token, so the key is the lender's (claunch-e48es)."""
    plain = profile_mod.create("plain")
    lender, ids = _pooled_profile("lender")
    _register_py_harness()
    sdef = SessionDef(name="b", harness="py", profile=plain.selector, cwd=str(tmp_path),
                      borrow=lender.name)

    assert harness_mod.key_pool_profile(sdef).name == lender.name
    assert harness_mod.launch_key(sdef, {"CLAUDE_CODE_OAUTH_TOKEN": TOKENS[1]}) == ids[1]


def test_a_borrowed_launch_writes_the_pinned_lender_key(home, tmp_path):
    """The pin of a borrowing session names a lender key, and the launch uses it."""
    runtime, lender, ids = _borrowing_pair()
    # Another launch of the lender's pool left its token file on the first key.
    profile_keys.select_for_launch(lender)
    assert credentials.stored_token(lender) == TOKENS[0]

    sdef = harness_mod.normalize(SessionDef(
        name="b", profile=runtime.name, cwd=str(tmp_path), borrow=lender.name,
        key_id=ids[1],
    ))
    _, env, _ = harness_mod.build_command(sdef, restoring=True)

    assert env["KEYED_API_KEY"] == TOKENS[1]
    assert credentials.stored_token(runtime) == "own-secret"
    assert harness_mod.launch_key(sdef, env) == ids[1]


def test_an_unpinned_borrowed_launch_advances_the_lenders_strategy(home, tmp_path):
    runtime, lender, ids = _borrowing_pair()
    before = profile_keys.load(lender).cursor

    sdef = harness_mod.normalize(SessionDef(
        name="b", profile=runtime.name, cwd=str(tmp_path), borrow=lender.name,
    ))
    _, env, _ = harness_mod.build_command(sdef)

    assert profile_keys.load(lender).cursor != before
    assert env["KEYED_API_KEY"] in TOKENS


# --------------------------------------------------------------------------- #
# the definition
# --------------------------------------------------------------------------- #
def test_the_pin_round_trips_through_the_record(home):
    sdef = SessionDef(name="s", key_id="k-abc123")

    assert sdef.to_dict()["key_id"] == "k-abc123"
    assert SessionDef.from_dict(sdef.to_dict()).key_id == "k-abc123"


def test_an_unpinned_session_writes_no_key_field(home):
    """The common record on disk stays byte-for-byte what it was."""
    assert "key_id" not in SessionDef(name="s").to_dict()


# --------------------------------------------------------------------------- #
# the manager's restart
# --------------------------------------------------------------------------- #
def test_set_key_pins_and_relaunches(home, tmp_path, monkeypatch):
    prof, ids = _pooled_profile()
    _register_py_harness()
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        session = mgr.create(
            SessionDef(name="s1", harness="py", profile=prof.selector, cwd=str(tmp_path))
        )
        relaunched = await mgr.set_key("s1", ids[0])

        assert relaunched.sdef.key_id == ids[0]
        assert not relaunched.exited
        assert relaunched.sdef.conversation_id == session.sdef.conversation_id
        assert mgr.get("s1") is relaunched
        event = mgr.events.rows(relaunched)[-1]
        assert event["kind"] == "key"
        assert event["details"]["current"] == ids[0]
        assert event["details"]["profile"] == prof.name
        await mgr.shutdown_all()

    asyncio.run(run())


def test_set_key_none_unpins(home, tmp_path, monkeypatch):
    prof, ids = _pooled_profile()
    _register_py_harness()
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        mgr.create(
            SessionDef(
                name="s1", harness="py", profile=prof.selector, cwd=str(tmp_path),
                key_id=ids[0],
            )
        )
        relaunched = await mgr.set_key("s1", None)
        assert relaunched.sdef.key_id is None
        await mgr.shutdown_all()

    asyncio.run(run())


def test_set_key_none_restarts_on_the_key_the_strategy_picks(home, tmp_path, monkeypatch):
    """claunch-hego3: "No pin" is a launch, not a restore.

    The relaunch a pin change costs goes through the restore path, which keeps
    the key already in the token file — the pinned key, which may be the one
    that just hit its usage limit. Clearing the pin has to run the strategy
    before that, so the session comes back on the key the pick chose.
    """
    prof, ids = _pooled_profile()
    _register_py_harness()
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)
    profile_keys.set_strategy(prof, "usage-min")
    health_by_token = {
        # The key the session is pinned to is the spent one; the other key
        # still has a window left.
        TOKENS[0]: usage.KeyHealth(peak=10.0, blocked="seven_day"),
        TOKENS[1]: usage.KeyHealth(peak=30.0),
    }
    monkeypatch.setattr(
        usage, "health_for_token", lambda prof, token: health_by_token[token]
    )
    # What a pinned launch leaves in the shared token file: the pinned key.
    credentials.save_token(prof, TOKENS[0])
    assert credentials.stored_token(prof) == TOKENS[0]

    async def run():
        mgr = _manager()
        mgr.create(
            SessionDef(
                name="s1", harness="py", profile=prof.selector, cwd=str(tmp_path),
                key_id=ids[0],
            )
        )
        relaunched = await mgr.set_key("s1", None)

        assert relaunched.sdef.key_id is None
        assert credentials.stored_token(prof) == TOKENS[1]
        await mgr.shutdown_all()

    asyncio.run(run())


def test_pinning_a_key_does_not_consume_a_strategy_pick(home, tmp_path, monkeypatch):
    prof, ids = _pooled_profile()
    _register_py_harness()
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)
    monkeypatch.setattr(
        profile_keys, "select_for_launch",
        lambda *a, **k: pytest.fail("pinning a key must not run the pool strategy"),
    )

    async def run():
        mgr = _manager()
        mgr.create(
            SessionDef(name="s1", harness="py", profile=prof.selector, cwd=str(tmp_path))
        )
        relaunched = await mgr.set_key("s1", ids[0])

        assert relaunched.sdef.key_id == ids[0]
        await mgr.shutdown_all()

    asyncio.run(run())


def test_set_key_refusals_touch_nothing(home, tmp_path, monkeypatch):
    prof, ids = _pooled_profile()
    plain = profile_mod.create("plain")
    _register_py_harness()
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        mgr.create(
            SessionDef(name="s1", harness="py", profile=prof.selector, cwd=str(tmp_path))
        )
        cases = [
            ("s1", "k-nope"),          # unknown key
            ("s1", None),              # nothing to clear
        ]
        for name, key_id in cases:
            with pytest.raises(ManagerError):
                await mgr.set_key(name, key_id)
        assert mgr.get("s1").sdef.key_id is None
        assert not mgr.get("s1").exited

        # No pool in the chain.
        mgr.create(
            SessionDef(name="s2", harness="py", profile=plain.selector, cwd=str(tmp_path))
        )
        with pytest.raises(ManagerError):
            await mgr.set_key("s2", ids[0])

        # A --null session has no token to switch.
        mgr.create(
            SessionDef(
                name="s3", harness="py", profile=prof.selector, cwd=str(tmp_path),
                null_token=True,
            )
        )
        with pytest.raises(ManagerError):
            await mgr.set_key("s3", ids[0])

        # A borrowing session pins a key of the lender's pool, not its own.
        lender, lender_ids = _pooled_profile("lender")
        mgr.create(
            SessionDef(
                name="s4", harness="py", profile=prof.selector, cwd=str(tmp_path),
                borrow=lender.name,
            )
        )
        with pytest.raises(ManagerError):
            await mgr.set_key("s4", ids[0])
        assert mgr.get("s4").sdef.key_id is None
        await mgr.shutdown_all()

    asyncio.run(run())


def test_set_key_on_a_borrowing_session_pins_a_lender_key(home, tmp_path, monkeypatch):
    """claunch-e48es: the lender's token is what it runs on, so its keys are offered."""
    plain = profile_mod.create("plain")
    lender, ids = _pooled_profile("lender")
    _register_py_harness()
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        mgr.create(
            SessionDef(name="s1", harness="py", profile=plain.selector,
                       cwd=str(tmp_path), borrow=lender.name)
        )
        relaunched = await mgr.set_key("s1", ids[1])

        assert relaunched.sdef.key_id == ids[1]
        assert relaunched.sdef.borrow == lender.name
        event = mgr.events.rows(relaunched)[-1]
        assert event["details"]["profile"] == lender.name
        await mgr.shutdown_all()

    asyncio.run(run())


def test_set_key_pin_saves_without_restarting(home, tmp_path, monkeypatch):
    """The next-launch pin is a definition edit: the process is not touched."""
    prof, ids = _pooled_profile()
    _register_py_harness()
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)
    monkeypatch.setattr(
        SessionManager, "redefine",
        lambda *a, **k: pytest.fail("set_key_pin must not restart the session"),
    )

    async def run():
        mgr = _manager()
        session = mgr.create(
            SessionDef(name="s1", harness="py", profile=prof.selector, cwd=str(tmp_path))
        )
        kept = mgr.set_key_pin("s1", ids[0])

        assert kept is session
        assert mgr.get("s1") is session
        assert session.sdef.key_id == ids[0]
        assert not session.exited
        assert SessionDef.from_dict(session.sdef.to_dict()).key_id == ids[0]
        event = mgr.events.rows(session)[-1]
        assert event["kind"] == "key-pin"
        assert event["details"]["current"] == ids[0]
        assert event["details"]["profile"] == prof.name

        kept = mgr.set_key_pin("s1", None)
        assert kept is session
        assert session.sdef.key_id is None
        assert not session.exited
        await mgr.shutdown_all()

    asyncio.run(run())


def test_set_key_pin_none_runs_the_pool_strategy_without_restarting(
    home, tmp_path, monkeypatch
):
    """Clearing the pin writes the strategy's pick to the token file, so the
    next restore is not handed the spent key that was pinned (claunch-hego3)."""
    prof, ids = _pooled_profile()
    _register_py_harness()
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)
    profile_keys.set_strategy(prof, "usage-min")
    health_by_token = {
        TOKENS[0]: usage.KeyHealth(peak=10.0, blocked="seven_day"),
        TOKENS[1]: usage.KeyHealth(peak=30.0),
    }
    monkeypatch.setattr(
        usage, "health_for_token", lambda prof, token: health_by_token[token]
    )
    credentials.save_token(prof, TOKENS[0])
    monkeypatch.setattr(
        SessionManager, "redefine",
        lambda *a, **k: pytest.fail("set_key_pin must not restart the session"),
    )

    async def run():
        mgr = _manager()
        session = mgr.create(
            SessionDef(
                name="s1", harness="py", profile=prof.selector, cwd=str(tmp_path),
                key_id=ids[0],
            )
        )
        kept = mgr.set_key_pin("s1", None)

        assert kept is session
        assert session.sdef.key_id is None
        assert not session.exited
        assert credentials.stored_token(prof) == TOKENS[1]
        await mgr.shutdown_all()

    asyncio.run(run())


def test_set_key_pin_refusals_touch_nothing(home, tmp_path, monkeypatch):
    prof, ids = _pooled_profile()
    plain = profile_mod.create("plain")
    _register_py_harness()
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        session = mgr.create(
            SessionDef(name="s1", harness="py", profile=prof.selector, cwd=str(tmp_path))
        )
        with pytest.raises(ManagerError):
            mgr.set_key_pin("s1", "k-nope")
        with pytest.raises(ManagerError):
            mgr.set_key_pin("s1", None)      # already unpinned
        assert session.sdef.key_id is None
        assert not session.exited

        mgr.create(
            SessionDef(name="s2", harness="py", profile=plain.selector, cwd=str(tmp_path))
        )
        with pytest.raises(ManagerError):
            mgr.set_key_pin("s2", ids[0])

        mgr.create(
            SessionDef(
                name="s3", harness="py", profile=prof.selector, cwd=str(tmp_path),
                null_token=True,
            )
        )
        with pytest.raises(ManagerError):
            mgr.set_key_pin("s3", ids[0])
        await mgr.shutdown_all()

    asyncio.run(run())


def test_reborrow_drops_the_pin_of_the_previous_pool(home, tmp_path, monkeypatch):
    """A pin names a key of the pool the old auth read; a new auth reads another."""
    prof, ids = _pooled_profile()
    lender, _lender_ids = _pooled_profile("lender")
    _register_py_harness()
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)
    from claude_launcher import harnesses as harness_registry

    entry = harness_registry.get("py")
    monkeypatch.setattr(type(entry), "borrowable", property(lambda self: True),
                        raising=False)
    monkeypatch.setattr(
        "claude_launcher.borrowing.require_allowed",
        lambda runtime, value, **kw: (profile_mod.require(value), None),
    )

    async def run():
        mgr = _manager()
        mgr.create(
            SessionDef(name="s1", harness="py", profile=prof.selector,
                       cwd=str(tmp_path), key_id=ids[0])
        )
        relaunched = await mgr.reborrow("s1", lender.name)

        assert relaunched.sdef.borrow == lender.name
        assert relaunched.sdef.key_id is None
        await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the routes
# --------------------------------------------------------------------------- #
def test_the_keys_route_masks_every_token(home):
    prof, ids = _pooled_profile()

    class _Req:
        match_info = {"profile": prof.selector}
        app = {}

    body = json.loads(asyncio.run(_api_profile_keys(_Req())).text)

    assert body["pooled"] is True
    assert body["owner"] == prof.name
    assert [row["id"] for row in body["keys"]] == ids
    text = json.dumps(body)
    for token in TOKENS:
        assert token not in text  # masks only, never the plaintext
    assert body["keys"][1]["label"] == "second"


async def _api_profile_keys(request):
    from claude_launcher.daemon import api

    return await api.h_profile_keys(request)


def test_the_keys_route_of_an_inheriting_child_names_the_owner(home):
    """A child with no token of its own rotates its nearest ancestor's pool."""
    from claude_launcher import lineage

    parent, ids = _pooled_profile("parent")
    child = profile_mod.create("child")
    lineage.set_parent(child, "parent")

    class _Req:
        match_info = {"profile": child.selector}
        app = {}

    body = json.loads(asyncio.run(_api_profile_keys(_Req())).text)

    assert body["owner"] == parent.name
    assert body["profile"] == child.name
    assert [row["id"] for row in body["keys"]] == ids


def test_the_keys_route_answers_an_unpooled_profile(home):
    plain = profile_mod.create("plain")

    class _Req:
        match_info = {"profile": plain.selector}
        app = {}

    body = json.loads(asyncio.run(_api_profile_keys(_Req())).text)

    assert body["pooled"] is False
    assert body["owner"] is None
    assert body["keys"] == []


def test_the_session_key_route_pins(home, tmp_path, monkeypatch):
    prof, ids = _pooled_profile()
    _register_py_harness()
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        mgr.create(
            SessionDef(name="s1", harness="py", profile=prof.selector, cwd=str(tmp_path))
        )
        client = await _serve(mgr, tmp_path)
        auth = {"Authorization": "Bearer sekrit"}
        try:
            resp = await client.post(
                "/api/sessions/s1/key", json={"key_id": ids[0]}, headers=auth
            )
            assert resp.status == 200
            body = await resp.json()
            assert body["key_id"] == ids[0]
            assert mgr.get("s1").sdef.key_id == ids[0]
            # 400s the modal can show: an unknown key and a missing field.
            bad = await client.post(
                "/api/sessions/s1/key", json={"key_id": "k-nope"}, headers=auth
            )
            assert bad.status == 400
            missing = await client.post("/api/sessions/s1/key", json={}, headers=auth)
            assert missing.status == 400
            listed = await client.get(f"/api/profiles/{prof.name}/keys", headers=auth)
            assert listed.status == 200
            assert (await listed.json())["owner"] == prof.name
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_the_session_key_pin_route_saves_without_restarting(home, tmp_path, monkeypatch):
    prof, ids = _pooled_profile()
    _register_py_harness()
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)
    monkeypatch.setattr(
        SessionManager, "redefine",
        lambda *a, **k: pytest.fail("key-pin route must not restart the session"),
    )

    async def run():
        mgr = _manager()
        session = mgr.create(
            SessionDef(name="s1", harness="py", profile=prof.selector, cwd=str(tmp_path))
        )
        client = await _serve(mgr, tmp_path)
        auth = {"Authorization": "Bearer sekrit"}
        try:
            resp = await client.post(
                "/api/sessions/s1/key-pin", json={"key_id": ids[0]}, headers=auth
            )
            assert resp.status == 200
            body = await resp.json()
            assert body["key_id"] == ids[0]
            assert mgr.get("s1") is session
            assert not session.exited
            bad = await client.post(
                "/api/sessions/s1/key-pin", json={"key_id": "k-nope"}, headers=auth
            )
            assert bad.status == 400
            missing = await client.post(
                "/api/sessions/s1/key-pin", json={}, headers=auth
            )
            assert missing.status == 400
            cleared = await client.post(
                "/api/sessions/s1/key-pin", json={"key_id": None}, headers=auth
            )
            assert cleared.status == 200
            assert (await cleared.json()).get("key_id") is None
            assert mgr.get("s1").sdef.key_id is None
            assert mgr.get("s1") is session
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_the_session_key_route_types_continue(home, tmp_path, monkeypatch):
    """The manual switch tells the relaunched session 'continue' — the same
    line the automatic key switch types (key_switch.CONTINUE)."""
    from claude_launcher.daemon import key_switch, session_input

    prof, ids = _pooled_profile()
    _register_py_harness()
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)
    typed = []

    async def fake_type_line(session, text, **_kwargs):
        typed.append((session.sdef.name, text))
        return b""

    monkeypatch.setattr(session_input, "type_line", fake_type_line)

    async def run():
        mgr = _manager()
        mgr.create(
            SessionDef(name="s1", harness="py", profile=prof.selector, cwd=str(tmp_path))
        )
        client = await _serve(mgr, tmp_path)
        auth = {"Authorization": "Bearer sekrit"}
        try:
            resp = await client.post(
                "/api/sessions/s1/key", json={"key_id": ids[0]}, headers=auth
            )
            assert resp.status == 200
            assert typed == [("s1", key_switch.CONTINUE)]
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_a_continue_that_does_not_go_in_leaves_the_switch_done(
    home, tmp_path, monkeypatch
):
    """The relaunch already happened; a session that cannot be told is still
    switched."""
    from claude_launcher.daemon import session_input

    prof, ids = _pooled_profile()
    _register_py_harness()
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def failing_type_line(session, text, **_kwargs):
        raise RuntimeError("no input")

    monkeypatch.setattr(session_input, "type_line", failing_type_line)

    async def run():
        mgr = _manager()
        mgr.create(
            SessionDef(name="s1", harness="py", profile=prof.selector, cwd=str(tmp_path))
        )
        client = await _serve(mgr, tmp_path)
        auth = {"Authorization": "Bearer sekrit"}
        try:
            resp = await client.post(
                "/api/sessions/s1/key", json={"key_id": ids[0]}, headers=auth
            )
            assert resp.status == 200
            assert mgr.get("s1").sdef.key_id == ids[0]
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# end to end: the process that comes up carries the chosen key in its env
# --------------------------------------------------------------------------- #
def _register_env_recording_harness(marker):
    """A declared api-key harness that records the token it was launched with.

    The file is written by the child, from its own environment, before it
    waits for input -- so what the test reads is the environment the harness
    actually received, not the token file the daemon wrote a line earlier.
    """
    from claude_launcher import store

    script = (
        "import os, sys\n"
        f"with open({str(marker)!r}, 'w', encoding='utf-8') as fh:\n"
        "    fh.write(str(os.getpid()) + ' ' + (os.environ.get('KEYED_API_KEY') or ''))\n"
        "print('READY')\n"
        "for line in sys.stdin:\n"
        "    pass\n"
    )
    store.update(
        lambda doc: doc.update(
            {
                "harnesses": {
                    "keyed": {
                        "command": [sys.executable, "-u", "-c", script],
                        "auth": "api-key",
                        "token_env": "KEYED_API_KEY",
                    }
                }
            }
        )
    )


def _recorded(marker):
    try:
        text = marker.read_text(encoding="utf-8").strip()
    except (FileNotFoundError, ValueError):
        return None
    if not text:
        return None
    pid, _, token = text.partition(" ")
    return int(pid), token


async def _await_record(marker, *, not_pid=None, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = _recorded(marker)
        if found and (not_pid is None or found[0] != not_pid):
            return found
        await asyncio.sleep(0.05)
    raise AssertionError(f"no launch was recorded in {marker} within {timeout}s")


def test_switching_the_key_restarts_the_harness_on_that_key(home, tmp_path):
    """The end-to-end reading claunch-wllke.1 asks for.

    A real child process is launched for the session and writes its own pid
    and the value of its declared ``token_env``. Switching the key must leave
    a *different* process on the *other* key under the same session name, and
    that process's environment is what the assertions read. This is the daemon
    path a ``claunch sessions`` row walks: same name, new harness, the key the
    operator picked.
    """
    from claude_launcher import store

    prof, ids = _pooled_profile()
    marker = tmp_path / "harness.env"
    _register_env_recording_harness(marker)
    # The profile's declared harness is what the daemon launches; the
    # definition alone does not win over it (tests/test_reborrow.py).
    store.set_profile_field(prof.name, "harness", "keyed")

    async def run():
        mgr = _manager()
        try:
            session = mgr.create(
                SessionDef(name="s1", harness="keyed", profile=prof.selector,
                           cwd=str(tmp_path))
            )
            # No pin: the launch takes the pool's strategy, whose cursor
            # `add` left on the second key, so the rotation lands on the first.
            first_pid, first_token = await _await_record(marker)
            assert first_token == TOKENS[0]
            # The session says which key it is on, from the token it was given
            # (claunch-i985h) — the token file cannot say this later.
            assert mgr.get("s1").info()["launched_key"] == ids[0]

            relaunched = await mgr.set_key("s1", ids[1])

            second_pid, second_token = await _await_record(marker, not_pid=first_pid)
            assert second_pid != first_pid, "the harness was relaunched, not edited"
            assert second_token == TOKENS[1], "the new process runs on the chosen key"
            assert credentials.stored_token(prof) == TOKENS[1]
            assert relaunched.sdef.key_id == ids[1]
            assert relaunched.info()["launched_key"] == ids[1]
            assert relaunched.sdef.conversation_id == session.sdef.conversation_id
            assert not relaunched.exited
            assert mgr.get("s1") is relaunched
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the create form's "use this key" (claunch-i985h)
# --------------------------------------------------------------------------- #
def test_a_session_created_pinned_runs_on_that_key_and_keeps_it(home, tmp_path):
    """The pin travels with the create request and holds across launches.

    This is the rail modal's guarantee applied at creation: the key the
    operator presses in the Runs-as block is written into the definition, so
    every launch of that session puts exactly that key in the harness's
    environment — a restore included, and even though the pool's strategy and
    some other session's launch point elsewhere.
    """
    from claude_launcher import store

    prof, ids = _pooled_profile()
    marker = tmp_path / "harness.env"
    _register_env_recording_harness(marker)
    store.set_profile_field(prof.name, "harness", "keyed")
    # The pool's own answer is the OTHER key: an unpinned launch takes ids[1].
    profile_keys.set_strategy(prof, "manual", ids[1])

    async def run():
        mgr = _manager()
        try:
            pinned = mgr.create(
                SessionDef(
                    name="s1", harness="keyed", profile=prof.selector,
                    cwd=str(tmp_path), key_id=ids[0],
                )
            )
            first_pid, first_token = await _await_record(marker)
            assert first_token == TOKENS[0], "the created session runs on its pin"
            assert pinned.sdef.key_id == ids[0]
            assert pinned.info()["launched_key"] == ids[0]

            # Somebody else's launch moves the profile's token file.
            other = mgr.create(
                SessionDef(name="s2", harness="keyed", profile=prof.selector,
                           cwd=str(tmp_path))
            )
            other_pid, other_token = await _await_record(marker, not_pid=first_pid)
            assert other_token == TOKENS[1]
            # Each session reports its own key, though both share one token
            # file: this is the fact the rail's modal draws (claunch-i985h).
            assert other.info()["launched_key"] == ids[1]
            assert mgr.get("s1").info()["launched_key"] == ids[0]

            # A relaunch through the restore path writes the pin back. Wait on
            # the LAST record, not the first: the other session's launch is in
            # the file and satisfies "not the first pid".
            restored = await mgr.redefine("s1", cols=100)
            assert restored.sdef.key_id == ids[0]
            restored_pid, restored_token = await _await_record(
                marker, not_pid=other_pid
            )
            assert restored_token == TOKENS[0]
            assert restored_pid != first_pid
            assert restored.info()["launched_key"] == ids[0]
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


def test_creating_a_pinned_session_refuses_a_key_the_pool_does_not_hold(
    home, tmp_path
):
    """A create naming a key the pool has no business holding is a 400.

    Without this the bad id would be stored on the definition and only surface
    at the first launch, as a warning and a silent fall back to the strategy.
    """
    from claude_launcher import store

    prof, _ids = _pooled_profile()
    _register_env_recording_harness(tmp_path / "harness.env")
    store.set_profile_field(prof.name, "harness", "keyed")

    async def run():
        mgr = _manager()
        try:
            client = await _serve(mgr, tmp_path)
            auth = {"Authorization": "Bearer sekrit"}
            try:
                resp = await client.post(
                    "/api/sessions",
                    json={
                        "name": "s9", "profile": prof.selector,
                        "cwd": str(tmp_path), "key_id": "k-nope",
                    },
                    headers=auth,
                )
                assert resp.status == 400
                assert "not in the key pool" in (await resp.json())["error"]
            finally:
                await client.close()
        finally:
            await mgr.shutdown_all()

    asyncio.run(run())


def test_a_create_that_borrows_pins_a_key_of_the_lenders_pool(home):
    """claunch-e48es: the create form offers the lender's keys under a borrow."""
    from claude_launcher.daemon import api

    prof, own_ids = _pooled_profile()
    lender, lender_ids = _pooled_profile("lender")

    def check(**body):
        return asyncio.run(api._checked_key_pin({"profile": prof.selector, **body}))

    assert check(borrow=lender.name, key_id=lender_ids[1]) is None
    refused = check(borrow=lender.name, key_id="k-nope")
    assert refused and repr(lender.name) in refused
    # Without a borrow the profile's own pool is still the one checked.
    assert check(key_id=own_ids[0]) is None
