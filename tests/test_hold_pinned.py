"""Pinned hold (claunch-oq0a8): a hold no automatic wake ends.

On 2026-11-20 the 185 sessions an agent's broadcast had woken were put back on
hold in the registry, and the boot kept them held -- then the broadcast, still
pending for every one of them, woke them again through the mesh delivery pass.
A pinned hold is the hold that pass (and every other daemon clock, a viewer's
attach and typing) leaves alone; only the wake route or a respawn ends it.
"""

from __future__ import annotations

import asyncio
import json

from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import cli_sessions
from claude_launcher.daemon import mesh as mesh_mod
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import is_manual_wake
from claude_launcher.daemon.mesh import MeshManager
from claude_launcher.daemon.session import DeadSession
from test_daemon_e2e import _manager, _register_py_harness, _wait_screen

HELD_AT = "2026-11-20T00:49:17+00:00"


def add_dead(mgr, name: str, **markers) -> DeadSession:
    record = DeadSession(SessionDef(name=name, harness="claude", cwd="C:/work"),
                         exit_code=0, **markers)
    mgr._sessions[name] = record
    return record


def test_only_the_wake_route_is_a_manual_wake():
    assert is_manual_wake("api")
    for by in ("mesh", "attach", "input", "cflow2", "notice", "restore-queue",
               "thread", "qa", "timer", "message", ""):
        assert not is_manual_wake(by), by


def test_the_pin_survives_a_restart_and_needs_a_hold(home):
    mgr = _manager()
    add_dead(mgr, "pinned", held_at=HELD_AT, hold_pinned_at=HELD_AT)
    # a pin without a hold is no pin
    add_dead(mgr, "killed", hold_pinned_at=HELD_AT)
    mgr.persist()

    restarted = _manager()
    assert restarted.restore_all() == []
    assert restarted.get("pinned").hold_pinned_at == HELD_AT
    assert restarted.hold_pinned("pinned")
    assert restarted.get("killed").hold_pinned_at is None
    assert not restarted.hold_pinned("killed")


def test_no_automatic_wake_ends_a_pinned_hold(home):
    async def run():
        mgr = _manager()
        add_dead(mgr, "p", held_at=HELD_AT, hold_pinned_at=HELD_AT)
        relaunched = []

        async def fake_respawn(name):
            relaunched.append(name)
            return mgr.get(name)

        mgr.respawn_async = fake_respawn
        for by in ("mesh", "attach", "input", "cflow2", "restore-queue"):
            assert (await mgr.wake_async("p", by=by)).exited
            assert mgr.wake_soon("p", by=by) is False
            assert mgr.wake_soon("p", by=by, deliver="hello") is False
            assert mgr.queue_message("p", "hello", by=by) is False
        await asyncio.sleep(0)
        assert relaunched == []
        assert "p" not in mgr._wake_messages
        await mgr.wake_async("p", by="api")
        assert relaunched == ["p"]

    asyncio.run(run())


def test_the_mesh_pass_leaves_a_pinned_recipient_held(home, tmp_path):
    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "meshes")
        mesh = mm.create("sleepy")
        for handle in ("carol", "bob"):
            mesh.members[handle] = mesh_mod.Member(handle, handle)
        add_dead(mgr, "bob", held_at=HELD_AT, hold_pinned_at=HELD_AT)
        woken = []
        real = mgr.wake_async

        async def spy(name, **kw):
            woken.append(kw.get("by"))
            return await real(name, **kw)

        mgr.wake_async = spy
        mm._send_core(mesh, "carol", "bob", "are you there", type="ask")
        await mm._deliver_to(mesh, mesh.members["bob"])
        await asyncio.sleep(0.05)
        assert woken == []
        assert mgr.get("bob").exited and mgr.get("bob").held_at
        assert len(mesh.pending("bob")) == 1  # kept for after a manual wake

    asyncio.run(run())


def test_pin_by_api_single_and_bulk(home, tmp_path):
    """The py harness cannot reopen its conversation, so a plain hold is
    refused (400); a pinned hold skips that check. Exited held and delayed
    records are pinned in place; killed ones are skipped."""
    _register_py_harness()

    async def run():
        mgr = _manager()
        app = build_app(mgr, "sekrit", started_at=0.0)
        client = TestClient(TestServer(app))
        await client.start_server()
        headers = {"Authorization": "Bearer sekrit"}
        try:
            for name in ("a0", "a1", "a2"):
                s = mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
                await _wait_screen(s, "READY")
            add_dead(mgr, "held", held_at=HELD_AT)
            add_dead(mgr, "queued", held_at=HELD_AT, delayed_at=HELD_AT)
            mgr.restore_queue.append("queued")
            add_dead(mgr, "killed")

            r = await client.post("/api/sessions/a0/hold", headers=headers)
            assert r.status == 400
            r = await client.post("/api/sessions/a0/hold?pin=1", headers=headers)
            assert r.status == 200, await r.text()
            assert (await r.json())["pinned"] is True
            await mgr.get("a0").wait_for("exited", timeout=10.0, threshold=0.5)
            assert mgr.hold_pinned("a0")

            r = await client.post("/api/sessions/hold-pinned", headers=headers, json={
                "names": ["a1", "a2", "held", "queued", "killed", "nobody", "a1"]})
            assert r.status == 200, await r.text()
            body = await r.json()
            assert {key: body[key] for key in
                    ("held", "pinned", "skipped", "missing", "errors")} == {
                "held": ["a1", "a2"], "pinned": ["held", "queued"],
                "skipped": ["killed"], "missing": ["nobody"], "errors": []}
            for name in ("a1", "a2"):
                await mgr.get(name).wait_for("exited", timeout=10.0, threshold=0.5)
                assert mgr.hold_pinned(name)
            assert mgr.get("queued").delayed_at is None
            assert "queued" not in mgr.restore_queue
            assert mgr.get("killed").held_at is None

            # a viewer attaching does not wake it
            ws = await client.ws_connect("/api/sessions/a1/ws", headers=headers)
            try:
                init = json.loads((await ws.receive()).data)
                assert init["type"] == "init" and init["exited"] is True
            finally:
                await ws.close()
            assert mgr.get("a1").exited

            # the wake route does, and the new incarnation carries no pin
            r = await client.post("/api/sessions/a1/wake", headers=headers)
            body = await r.json()
            assert body["woken"] is True and body["status"] != "exited"
            assert mgr.get("a1").hold_pinned_at is None
            assert not mgr.hold_pinned("a1")

            r = await client.post("/api/sessions/hold-pinned", headers=headers,
                                  json={"names": "a2"})
            assert r.status == 400
        finally:
            for s in list(mgr.list()):
                await s.shutdown()
            await client.close()

    asyncio.run(run())


class _Client:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def post(self, path, body=None, **kw):
        self.calls.append((path, body))
        return self.reply


def test_cli_hold_pin_and_names_file(monkeypatch, capsys, tmp_path):
    client = _Client({"name": "s1", "held_at": HELD_AT, "pinned": True})
    monkeypatch.setattr(cli_sessions.daemon_client, "ensure_running", lambda: client)
    ns = cli_sessions.argparse.Namespace(session="s1", session_t=None, force=False,
                                         pin=True, names_file=None, wake=False)
    assert cli_sessions._cmd_hold_dispatch(ns) == 0
    assert client.calls == [("/api/sessions/s1/hold?pin=1", None)]
    assert "pinned hold" in capsys.readouterr().out

    names = tmp_path / "names.txt"
    names.write_text("# woken\ns1\n\ns2\n", encoding="utf-8")
    client = _Client({"held": ["s1"], "pinned": ["s2"], "skipped": [], "missing": [],
                      "errors": []})
    monkeypatch.setattr(cli_sessions.daemon_client, "ensure_running", lambda: client)
    ns = cli_sessions.argparse.Namespace(session=None, session_t=None, force=False,
                                         pin=True, names_file=str(names), wake=False)
    assert cli_sessions._cmd_hold_dispatch(ns) == 0
    assert client.calls == [("/api/sessions/hold-pinned",
                             {"names": ["s1", "s2"], "force": False})]
    out = capsys.readouterr().out
    assert "held: 1" in out and "pinned: 1" in out

    ns.pin = False
    assert cli_sessions._cmd_hold_dispatch(ns) == 2
