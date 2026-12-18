"""A desk controller drives one dashboard tab (claunch-h2fou, daemon/ui_remote.py).

Tabs say ``ui_hello`` on their control socket; ``POST /api/ui/command`` hands
a command to one of them -- ``auto`` to a local browser only -- and
``GET /api/ui/clients`` lists the browsers with a tab open.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import thread_push, ui_remote
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

BEARER = {"Authorization": "Bearer sekrit"}


@pytest.fixture(autouse=True)
def _no_pusher():
    thread_push.uninstall()
    yield
    thread_push.uninstall()


class _Carrier:
    def __init__(self):
        self.sent = []

    async def send_soon(self, data):
        self.sent.append(json.loads(data))


def _req(remote="127.0.0.1", host="127.0.0.1:8378", origin="http://127.0.0.1:8378"):
    headers = {"User-Agent": "test"}
    if origin is not None:
        headers["Origin"] = origin
    return SimpleNamespace(remote=remote, host=host, headers=headers)


@pytest.mark.parametrize("req, bridge, want", [
    (_req(), False, True),
    (_req(host="localhost:8378", origin="http://localhost:8378"), False, True),
    (_req(origin=None), False, True),
    (_req(remote="::ffff:127.0.0.1"), False, True),
    # the relay uplink dials loopback; the page's origin is the relay's
    (_req(origin="https://relay.example"), False, False),
    (_req(host="relay.example", origin="https://relay.example"), False, False),
    # a LAN browser
    (_req(remote="192.168.0.7", host="192.168.0.3:8378", origin="http://192.168.0.3:8378"),
     False, False),
    # a P2P bridge socket is loopback in every header and still remote
    (_req(origin=None), True, False),
])
def test_local_means_loaded_on_this_machine(req, bridge, want):
    assert ui_remote.is_local(req, bridge) is want


def test_auto_picks_the_local_browser_focused_last_and_never_a_remote_one():
    async def run():
        reg = ui_remote.Registry()
        local_a, local_b, remote = _Carrier(), _Carrier(), _Carrier()
        assert reg.hello(local_a, _req(), {"client_id": "browserA", "label": "A"}, True)
        assert reg.hello(local_b, _req(), {"client_id": "browserB", "label": "B"}, True)
        assert reg.hello(remote, _req(), {"client_id": "remoteR", "label": "R"}, False)
        reg.state(remote, {"focused": True})
        reg.state(local_a, {"focused": True})
        reg.state(local_a, {"focused": False})
        reg.state(local_b, {"focused": True})
        reg.state(local_b, {"focused": False})
        res = await reg.command("auto", "open_session", {"session": "s1"})
        assert res["delivered"] and res["client_id"] == "browserB"
        assert local_b.sent[0]["type"] == "ui_command"
        assert local_b.sent[0]["action"] == "open_session"
        assert local_b.sent[0]["args"] == {"session": "s1"}
        assert remote.sent == [], "auto never moves a remote screen"
        # a named browser is reached even when it is remote
        res = await reg.command("remoteR", "session_prev", {})
        assert res["delivered"] and remote.sent[0]["action"] == "session_prev"
        # no local tab: auto delivers nothing
        reg.gone(local_a)
        reg.gone(local_b)
        res = await reg.command("auto", "open_session", {})
        assert res == {"delivered": False, "client_id": None,
                       "reason": "no local browser has the dashboard open"}

    asyncio.run(run())


def test_the_focused_tab_of_one_browser_gets_the_command():
    async def run():
        reg = ui_remote.Registry()
        t1, t2 = _Carrier(), _Carrier()
        reg.hello(t1, _req(), {"client_id": "same", "label": "x"}, True)
        reg.hello(t2, _req(), {"client_id": "same", "label": "x"}, True)
        reg.state(t1, {"focused": True, "session": "s-one", "prev": "s-zero", "panes": ["threads", "run", 3]})
        res = await reg.command("same", "open_pane", {"pane": "run"})
        assert res["delivered"] and t1.sent and not t2.sent
        rows = reg.clients()
        assert len(rows) == 1 and rows[0]["tabs"] == 2
        assert rows[0]["session"] == "s-one" and rows[0]["prev"] == "s-zero"
        assert rows[0]["panes"] == ["threads", "run"], "non-strings are dropped"

    asyncio.run(run())


def test_hello_without_a_usable_client_id_is_ignored_and_state_needs_a_hello():
    reg = ui_remote.Registry()
    c = _Carrier()
    assert not reg.hello(c, _req(), {"client_id": "has space"}, True)
    assert not reg.hello(c, _req(), {}, True)
    assert not reg.state(c, {"focused": True})
    assert reg.clients() == []


@pytest.mark.parametrize("body, err", [
    ([], "body must be a JSON object"),
    ({"action": "Open"}, "action must match"),
    ({"action": "open_session", "target": "../x"}, "target must be"),
    ({"action": "open_session", "args": [1]}, "args must be a JSON object"),
    ({"action": "open_session", "args": {"x": "y" * 5000}}, "args larger than"),
])
def test_command_bodies_are_checked(body, err):
    parsed, message = ui_remote.parse_command(body)
    assert parsed is None and message.startswith(err)


def test_command_defaults():
    parsed, err = ui_remote.parse_command({"action": "session_next"})
    assert err is None and parsed == {"target": "auto", "action": "session_next", "args": {}}


def test_the_routes_and_the_control_socket(home, tmp_path):
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
        client = TestClient(TestServer(app, host="127.0.0.1"))
        await client.start_server()
        try:
            # no tab yet
            r = await client.get("/api/ui/clients", headers=BEARER)
            assert r.status == 200 and await r.json() == {"clients": [], "auto": None}
            r = await client.post("/api/ui/command", headers=BEARER,
                                  json={"action": "open_session", "args": {"session": "s1"}})
            assert (await r.json())["delivered"] is False

            relay_hdr = {**BEARER, "Origin": "https://relay.example"}
            session_hdr = {**BEARER, "X-Claunch-Session": "s-agent"}
            async with client.ws_connect("/api/control/ws", headers=BEARER) as ws, \
                    client.ws_connect("/api/control/ws", headers=relay_hdr) as relay, \
                    client.ws_connect("/api/control/ws", headers=session_hdr) as agent:
                for sock in (ws, relay, agent):
                    assert (await asyncio.wait_for(sock.receive_json(), 5))["type"] == "init"
                await ws.send_json({"type": "ui_hello", "client_id": "local1", "label": "desk"})
                await ws.send_json({"type": "ui_state", "focused": True, "session": "s-a"})
                await relay.send_json({"type": "ui_hello", "client_id": "far1", "label": "far"})
                await agent.send_json({"type": "ui_hello", "client_id": "agent1", "label": "no"})
                for _ in range(50):
                    rows = (await (await client.get("/api/ui/clients", headers=BEARER)).json())
                    if len(rows["clients"]) == 2 and rows["clients"][0].get("session") == "s-a":
                        break
                    await asyncio.sleep(0.05)
                assert [c["client_id"] for c in rows["clients"]] == ["local1", "far1"]
                assert [c["local"] for c in rows["clients"]] == [True, False]
                assert rows["auto"] == "local1"

                r = await client.post("/api/ui/command", headers=BEARER,
                                      json={"action": "open_pane", "args": {"pane": "threads"}})
                res = await r.json()
                assert res["delivered"] and res["client_id"] == "local1"
                while True:
                    frame = json.loads(await asyncio.wait_for(ws.receive_str(), 5))
                    if frame.get("type") == "ui_command":
                        break
                assert frame["action"] == "open_pane" and frame["args"] == {"pane": "threads"}

                # a session may not move the person's screen
                r = await client.post("/api/ui/command", headers=session_hdr,
                                      json={"action": "open_session"})
                assert r.status == 403
                r = await client.post("/api/ui/command", headers=BEARER, json={"action": "BAD"})
                assert r.status == 400

            for _ in range(50):
                if not (await (await client.get("/api/ui/clients", headers=BEARER)).json())["clients"]:
                    break
                await asyncio.sleep(0.05)
            r = await client.get("/api/ui/clients", headers=BEARER)
            assert (await r.json())["clients"] == [], "a closed socket leaves the registry"
            r = await client.get("/api/ui/clients")
            assert r.status == 401
        finally:
            await client.close()

    asyncio.run(run())
