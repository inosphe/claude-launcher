"""A restart changes the auth answer and the model — and nothing else.

The detail panel's Restart settings used to change only *whose token* a
session spends (``borrow`` / ``--null``). claunch-nt1u0 added a profile row
and a model row beside it, so one stop could answer three questions.

claunch-credy took the profile row back out. A conversation is filed under the
profile's ``CLAUDE_CONFIG_DIR``; a restart that changed the profile left the
pinned transcript in the old directory, ``harness.restores_blank`` said the
new profile had no such transcript, and claude came back on a *fresh*
conversation — the session lost everything above it (measured on the live
daemon: s7431-g, s7431 and s15, three blank restores on 2026-11-23). The model
and the auth answer keep the profile, so they keep the conversation.

The negative half is enforced at two doors: the manager has no ``profile``
parameter at all, and the route refuses the key with a 400 — the same shape
``harness`` has, and for the same reason: a client that believes it moved the
session must not read the unchanged session as a successful swap.

Everything here measures a refusal *before* the stop, which is the property
the whole reborrow path is built around: a wrong pick costs a 400, never a
stopped session.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import sys
import time
from typing import List

import pytest

from claude_launcher import profile as profile_mod
from claude_launcher.daemon import harness as harness_mod
from claude_launcher.daemon import manager as manager_mod
from claude_launcher.daemon import resume as resume_mod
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
BEARER = {"Authorization": "Bearer sekrit"}


def _fake_build_command(sdef, *, restoring=False, opening=""):
    return [sys.executable, "-u", "-c", CHILD], {"CLAUNCH_SESSION": sdef.name}, sdef.cwd


class _Recorder:
    """Collects the restart notices a manager sends, without a terminal.

    The real path types into the relaunched PTY (:meth:`Session.deliver`),
    which needs a TUI that has taken the keyboard — a fake child never does,
    and waiting 30 s for it would make these tests about the readiness
    timeout. Patching ``deliver`` keeps the measured half — *which* block,
    for *which* session, with *which* settings named — and drops the half
    that has its own tests (``tests/test_delivery_contract.py``).
    """

    def __init__(self, monkeypatch):
        self.sent: List[tuple] = []
        recorder = self

        async def deliver(self_session, text, **_kwargs):
            recorder.sent.append((self_session.sdef.name, text))
            return True

        monkeypatch.setattr(
            manager_mod.Session, "deliver", deliver, raising=True
        )

    def blocks(self, name: str) -> List[str]:
        return [text for who, text in self.sent if who == name]


async def _settle_notices(mgr) -> None:
    """Let the fire-and-forget restart notices run."""
    for _ in range(50):
        pending = [t for t in list(mgr._restart_notices) if not t.done()]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)
        await asyncio.sleep(0)


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


async def _serve(mgr, tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    mm = MeshManager(mgr, root=tmp_path / "mesh")
    app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


# --------------------------------------------------------------------------- #
# the profile is not a restart setting
# --------------------------------------------------------------------------- #
def test_reborrow_has_no_profile_parameter():
    """The manager cannot change the profile at all (claunch-credy).

    A parameter left in place with a refusal inside would still be a promise
    in the signature; the conversation-filed-under-the-profile rule means the
    answer must not exist. This pins the shape so a later change has to be
    deliberate.
    """
    params = inspect.signature(SessionManager.reborrow).parameters
    assert "profile" not in params
    assert "model" in params


def test_reborrow_keeps_the_profile_when_auth_and_model_move(
    home, tmp_path, monkeypatch
):
    """Auth + model in one stop, on the profile the session already reads."""
    profile_mod.create("p1")
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        session = mgr.create(
            SessionDef(name="s1", harness="claude", profile="p1", cwd=str(tmp_path))
        )
        relaunched = await mgr.reborrow("s1", None, model="haiku")
        assert relaunched.sdef.profile == "p1:claude"
        assert relaunched.sdef.model == "haiku"
        assert not relaunched.exited
        # Exactly one relaunch, not one per half.
        assert session.sdef.conversation_id == relaunched.sdef.conversation_id
        await mgr.shutdown_all()

    asyncio.run(run())


def test_reborrow_changes_the_model_in_the_same_restart(home, tmp_path, monkeypatch):
    profile_mod.create("p1")
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        mgr.create(SessionDef(name="s1", harness="claude", profile="p1", cwd=str(tmp_path)))
        relaunched = await mgr.reborrow("s1", None, model="opus")
        assert relaunched.sdef.model == "opus"
        # "" is the harness default, and it is a change, not "leave it"
        cleared = await mgr.reborrow("s1", None, model="")
        assert cleared.sdef.model is None
        await mgr.shutdown_all()

    asyncio.run(run())


def test_reborrow_keeps_the_model_when_the_key_is_absent(home, tmp_path, monkeypatch):
    """``None`` is "leave it alone": a body that omits ``model`` must not
    silently clear a choice the person made at creation."""
    profile_mod.create("p1")
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        mgr.create(
            SessionDef(
                name="s1", harness="claude", profile="p1",
                cwd=str(tmp_path), model="sonnet",
            )
        )
        relaunched = await mgr.reborrow("s1", None, null_token=True)
        assert relaunched.sdef.model == "sonnet"
        await mgr.shutdown_all()

    asyncio.run(run())


def test_reborrow_refuses_a_stale_stored_model_before_stopping(
    home, tmp_path, monkeypatch,
):
    """A stored model the harness stopped declaring is refused *before* the
    stop (claunch-k3m8i).

    The panel draws such a value as ``(current — …)``, so a person can keep it
    on purpose — and keeping it asks for no model key at all, which is the
    ``None`` branch of ``_checked_model_for``. That branch used to return the
    stored value unchecked, so the refusal came from ``harness.normalize``
    *after* :meth:`redefine` had stopped the session: exactly the "a wrong pick
    costs a stopped session" failure this module exists to prevent. The check
    now lives with the other pre-stop ones.
    """
    profile_mod.create("p1")
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        session = mgr.create(
            SessionDef(
                name="s1", harness="claude", profile="p1",
                cwd=str(tmp_path), model="haiku",
            )
        )
        # The harness's declaration moves: the model this session stores is
        # no longer among them. Written on the definition, the way a config
        # edit lands on a live session's stored choice.
        session.sdef = dataclasses.replace(session.sdef, model="gpt-old")
        with pytest.raises(ManagerError, match="stored model"):
            # No `model` key: "leave it alone" — the path the new row takes.
            await mgr.reborrow("s1", None, null_token=True)
        assert not session.exited, (
            "a stale stored model must cost a 400, not a stopped session"
        )
        # And the way out is allowed: asking for a declared model in the same
        # restart, or for the harness default.
        relaunched = await mgr.reborrow("s1", None, model="sonnet")
        assert relaunched.sdef.model == "sonnet"
        await mgr.shutdown_all()

    asyncio.run(run())


def test_reborrow_refuses_an_unknown_model(home, tmp_path, monkeypatch):
    profile_mod.create("p1")
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        session = mgr.create(
            SessionDef(name="s1", harness="claude", profile="p1", cwd=str(tmp_path))
        )
        with pytest.raises(ManagerError, match="unknown model"):
            await mgr.reborrow("s1", None, model="gpt-9000")
        assert not session.exited
        await mgr.shutdown_all()

    asyncio.run(run())


def test_reborrow_keeps_the_key_pin_when_only_the_model_moves(home, tmp_path, monkeypatch):
    """A model lives on the same backend, so the key that authenticates it
    stays: only an auth change re-reads a pool."""
    import dataclasses as dc

    profile_mod.create("p1")
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        session = mgr.create(
            SessionDef(name="s1", harness="claude", profile="p1", cwd=str(tmp_path))
        )
        session.sdef = dc.replace(session.sdef, key_id="k1")
        relaunched = await mgr.reborrow("s1", None, model="opus")
        assert relaunched.sdef.key_id == "k1"
        await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the API
# --------------------------------------------------------------------------- #
def test_api_reborrow_takes_model_in_the_same_call(home, tmp_path, monkeypatch):
    profile_mod.create("p1")
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        client = await _serve(mgr, tmp_path)
        try:
            mgr.create(
                SessionDef(name="s1", harness="claude", profile="p1", cwd=str(tmp_path))
            )
            resp = await client.post(
                "/api/sessions/s1/reborrow",
                json={"model": "opus"},
                headers=BEARER,
            )
            assert resp.status == 200
            body = await resp.json()
            assert body["profile"] == "p1:claude"  # unchanged, by rule
            assert body["model"] == "opus"
            assert body["harness"] == "claude"  # unchanged, by rule
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_api_reborrow_refuses_a_harness_field(home, tmp_path, monkeypatch):
    """Not ignored — 400. A client that believes it swapped the harness must
    not read the unchanged session as a successful swap."""
    profile_mod.create("p1")
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        client = await _serve(mgr, tmp_path)
        try:
            session = mgr.create(
                SessionDef(name="s1", harness="claude", profile="p1", cwd=str(tmp_path))
            )
            resp = await client.post(
                "/api/sessions/s1/reborrow", json={"harness": "pi"}, headers=BEARER
            )
            assert resp.status == 400
            doc = await resp.json()
            assert "harness" in (doc.get("error") or "")
            assert not session.exited
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_api_reborrow_refuses_a_profile_field(home, tmp_path, monkeypatch):
    """The profile is out for the reason ``harness`` is, and more concretely:
    the conversation is filed under the profile's config directory. A 400
    names the reason, leaves the session running and changes nothing."""
    profile_mod.create("p1")
    profile_mod.create("p2")
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        client = await _serve(mgr, tmp_path)
        try:
            session = mgr.create(
                SessionDef(name="s1", harness="claude", profile="p1", cwd=str(tmp_path))
            )
            # even the session's own profile: the key is not a no-op, it is
            # not a field of this route at all
            for value in ("p2", "p1", "p1:claude"):
                resp = await client.post(
                    "/api/sessions/s1/reborrow",
                    json={"profile": value},
                    headers=BEARER,
                )
                assert resp.status == 400, value
                assert "profile" in (await resp.json())["error"], value
            assert not session.exited
            assert session.sdef.profile == "p1:claude"
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_api_reborrow_field_types(home, tmp_path, monkeypatch):
    profile_mod.create("p1")
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        client = await _serve(mgr, tmp_path)
        try:
            mgr.create(
                SessionDef(name="s1", harness="claude", profile="p1", cwd=str(tmp_path))
            )
            resp = await client.post(
                "/api/sessions/s1/reborrow", json={"model": ["opus"]}, headers=BEARER
            )
            assert resp.status == 400
            # nothing in the body names a setting this route knows
            resp = await client.post(
                "/api/sessions/s1/reborrow", json={"nonsense": 1}, headers=BEARER
            )
            assert resp.status == 400
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the Stats page's switch list reads the axis when it is present
# --------------------------------------------------------------------------- #
def test_a_profile_change_row_is_a_switch_on_the_stats_page():
    """``statsboard.profile_switches`` still reads a profile pair if one ever
    appears in the ledger (older rows written before claunch-credy). The
    restart route no longer writes one; this pins the reader so old rows keep
    rendering and a model-only restart is not mistaken for a profile switch."""
    from claude_launcher.daemon import statsboard

    rows = [
        {"kind": "restart-settings", "at": "2026-11-22T05:00:00+00:00",
         "details": {"previous_profile": "p1:claude", "profile": "p2:claude",
                     "previous_model": None, "model": "opus"}},
        # An Artifact-tool-only restart carries no profile pair: no switch.
        {"kind": "restart-settings", "at": "2026-11-22T05:01:00+00:00",
         "details": {"previous_disable_artifact_tool": False,
                     "disable_artifact_tool": True}},
        # A model-only restart is not a *profile* switch either.
        {"kind": "restart-settings", "at": "2026-11-22T05:02:00+00:00",
         "details": {"previous_profile": "p2:claude", "profile": "p2:claude",
                     "previous_model": "opus", "model": "sonnet"}},
    ]
    switches = statsboard.profile_switches(rows)
    assert [(s["from"], s["to"], s["kind"]) for s in switches] == [
        ("p1", "p2", "profile"),
    ]


# --------------------------------------------------------------------------- #
# the restart notice (claunch-nt1u0.1)
# --------------------------------------------------------------------------- #
def test_a_restart_that_changes_a_setting_tells_the_session(
    home, tmp_path, monkeypatch
):
    """The operator's report, as a test: a restart with no message reads as
    a stuck harness. The block says a restart happened and what moved."""
    recorder = _Recorder(monkeypatch)
    profile_mod.create("p1")
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        mgr.create(SessionDef(name="s1", harness="claude", profile="p1",
                              cwd=str(tmp_path), model="opus"))
        await mgr.reborrow("s1", None, null_token=True, model="sonnet")
        await _settle_notices(mgr)
        blocks = recorder.blocks("s1")
        assert len(blocks) == 1, recorder.sent
        block = blocks[0]
        # machine-generated, as every automated delivery must be
        assert "machine-generated, not typed by the user" in block
        assert "session restarted" in block
        # the setting that moved is named, with its before and after
        assert "model: 'opus' -> 'sonnet'" in block
        assert "profile:" not in block
        await mgr.shutdown_all()

    asyncio.run(run())


def test_a_restart_is_announced_to_the_relaunched_session_only(
    home, tmp_path, monkeypatch
):
    """One block, to the restarted session — not to its neighbours. A restart
    that typed a message into somebody else's terminal would be inventing a
    turn for a session nobody touched."""
    recorder = _Recorder(monkeypatch)
    profile_mod.create("p1")
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        mgr.create(SessionDef(name="moved", harness="claude", profile="p1",
                              cwd=str(tmp_path)))
        mgr.create(SessionDef(name="still", harness="claude", profile="p1",
                              cwd=str(tmp_path)))
        await mgr.reborrow("moved", None, null_token=True)
        await _settle_notices(mgr)
        assert len(recorder.blocks("moved")) == 1
        assert recorder.blocks("still") == [], recorder.sent
        await mgr.shutdown_all()

    asyncio.run(run())


def test_a_setting_that_did_not_move_is_not_named(home, tmp_path, monkeypatch):
    """Only changed settings are listed. A model-only restart that also keeps
    the same profile must not claim the profile moved."""
    recorder = _Recorder(monkeypatch)
    profile_mod.create("p1")
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        mgr.create(SessionDef(name="s1", harness="claude", profile="p1",
                              cwd=str(tmp_path), model="opus"))
        await mgr.reborrow("s1", None, model="haiku")
        await _settle_notices(mgr)
        block = recorder.blocks("s1")[0]
        assert "model: 'opus' -> 'haiku'" in block
        assert "profile:" not in block
        await mgr.shutdown_all()

    asyncio.run(run())


def test_no_restart_is_announced_for_a_refused_change(
    home, tmp_path, monkeypatch
):
    """Nothing was stopped, so nothing is announced. The refusal is the
    whole point of the check happening before the stop."""
    recorder = _Recorder(monkeypatch)
    profile_mod.create("p1")
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        mgr.create(SessionDef(name="s1", harness="claude", profile="p1",
                              cwd=str(tmp_path)))
        with pytest.raises(ManagerError, match="unknown model"):
            await mgr.reborrow("s1", None, model="gpt-9000")
        await _settle_notices(mgr)
        assert recorder.sent == [], recorder.sent
        await mgr.shutdown_all()

    asyncio.run(run())


def test_the_notice_survives_a_session_that_cannot_be_typed_into(
    home, tmp_path, monkeypatch
):
    """A delivery that fails must not fail the restart: the definition
    changed and the session is up, which is what the caller asked for."""
    profile_mod.create("p1")

    async def undeliverable(self_session, text, **_kwargs):
        return False

    monkeypatch.setattr(
        manager_mod.Session, "deliver", undeliverable, raising=True
    )
    monkeypatch.setattr(harness_mod, "build_command", _fake_build_command)

    async def run():
        mgr = _manager()
        mgr.create(SessionDef(name="s1", harness="claude", profile="p1",
                              cwd=str(tmp_path)))
        relaunched = await mgr.reborrow("s1", None, model="opus")
        await _settle_notices(mgr)
        assert relaunched.sdef.model == "opus"
        assert not relaunched.exited
        await mgr.shutdown_all()

    asyncio.run(run())


def test_the_setting_changes_helper_names_only_restart_settings():
    """The pair a person reads is a separate contract from the sentences
    around it, so it is pinned on its own."""
    old = SessionDef(name="s", profile="p1:claude", model="opus")
    new = SessionDef(name="s", profile="p2:claude", model="opus", borrow="lender")
    assert manager_mod._setting_changes(old, new) == {
        # Not reachable from the restart route any more (claunch-credy) — the
        # helper still describes whatever two definitions differ in, which is
        # what a migrate's announcement needs.
        "profile": ("p1:claude", "p2:claude"),
        "borrow": (None, "lender"),
    }
    # nothing moved
    assert manager_mod._setting_changes(old, old) == {}


def test_the_gate_that_decides_the_block_is_the_one_the_docstrings_describe():
    """Three places describe when a restarted session hears about it, and the
    review that found them disagreeing found no test holding any of them.

    The contract, now that they agree: the block is sent when a *panel answer*
    moved (``_setting_changes`` non-empty), and a restart that moves only
    ``args``/``env`` gets nothing. That second half is the gap the user chose
    to keep, so it is pinned here rather than left to prose — a future widening
    has to change this test on purpose.
    """
    old = SessionDef(name="s", profile="p1:claude", model="sonnet")
    # A skip-permissions restart: the process relaunches, no answer moved.
    args_only = dataclasses.replace(old, args=("--dangerously-skip-permissions",))
    assert args_only != old, "the process does relaunch — this is not a no-op"
    assert manager_mod._setting_changes(old, args_only) == {}
    # ...and with nothing to name, the caller sends nothing. The block builder
    # is never asked for an empty pair, which is why it no longer carries a
    # "no single setting was named" fallback line: that line was unreachable.
    block = resume_mod.session_restarted_block("s", {"model": ("sonnet", "opus")})
    assert "no single setting was named" not in block
    # The docstring's promise is the code's behaviour, not the reverse.
    doc = manager_mod._setting_changes.__doc__ or ""
    assert "still sends the block" not in doc
    assert "known gap" in doc


def test_the_restart_block_is_marked_machine_generated():
    """An agent must never read this as its user speaking — the same rule
    every automated delivery follows (delivery_stamp, thread notices)."""
    block = resume_mod.session_restarted_block(
        "s", {"model": ("opus", "haiku")}
    )
    assert "machine-generated, not typed by the user" in block
    assert "model: 'opus' -> 'haiku'" in block
