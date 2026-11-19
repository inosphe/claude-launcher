"""The context ledger's change frames on the control socket (claunch-5cijd.19).

The attention path panel re-reads what changed: the stores it draws from
call ``ledger_push.bump`` after a write that filed something, and every open
control socket gets one ``{"type":"ledger","seq","parts"}`` frame for the
bumps of one debounce window. Pinned here: nothing happens before install
(the CLI and tests write the stores with no loop), bumps from any thread
fold into one frame, a write that filed nothing says nothing, and the frame
reaches a real /api/control/ws client.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import attention_log, ctxsum_store, ledger_push
from claude_launcher.daemon import refgraph_store as rs
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

BEARER = {"Authorization": "Bearer sekrit"}


@pytest.fixture(autouse=True)
def _no_pusher():
    ledger_push.uninstall()
    yield
    ledger_push.uninstall()


class _Carrier:
    def __init__(self):
        self.sent = []

    async def send_soon(self, data):
        self.sent.append(json.loads(data))


def test_a_bump_before_install_does_nothing():
    assert ledger_push.current() is None
    ledger_push.bump("events")          # no loop, no error


def test_bumps_of_one_window_are_one_frame_from_any_thread():
    async def run():
        p = ledger_push.install(debounce=0.05)
        c = _Carrier()
        p.register(c)
        t = threading.Thread(target=lambda: [ledger_push.bump("edges") for _ in range(50)])
        t.start()
        t.join()
        ledger_push.bump("events")
        await asyncio.sleep(0.2)
        assert c.sent == [{"type": "ledger", "seq": 1, "parts": ["edges", "events"]}]
        ledger_push.bump("ledger")
        await asyncio.sleep(0.2)
        assert c.sent[1] == {"type": "ledger", "seq": 2, "parts": ["ledger"]}
        p.unregister(c)
        ledger_push.bump("events")
        await asyncio.sleep(0.2)
        assert len(c.sent) == 2, "an unregistered socket hears nothing"

    asyncio.run(run())


def test_an_unknown_part_is_refused():
    async def run():
        ledger_push.install(debounce=0.05)
        with pytest.raises(ValueError):
            ledger_push.bump("nothing")

    asyncio.run(run())


def test_the_stores_bump_only_when_they_filed_something(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(ledger_push, "bump", seen.append)
    log_ = attention_log.AttentionLog(tmp_path / "a.sqlite")
    row = {"at": 5.0, "kind": "session.spawn", "session": "s1", "key": "life:s1:x"}
    assert log_.append([row]) == 1
    assert log_.append([row]) == 0
    log_.close()
    assert seen == ["events"]

    seen.clear()
    g = rs.Graph(tmp_path / "rg" / "refgraph.sqlite")
    edge = {"at": 1.0, "from": "session:a", "rel": "spawned", "to": "session:b", "src": "code", "evidence": "e"}
    assert g.add([edge]) == 1
    assert g.add([edge]) == 0
    g.close()
    assert seen == ["edges"]

    seen.clear()
    led = ctxsum_store.Ledger(tmp_path / "ledger" / "ctxsum.sqlite")
    assert led.add_touch("s1", "open", "r", 1.0, now=1.0) is not None
    assert led.add_touch("s1", "open", "r", 1.0, now=1.0) is None
    assert led.add_touches([], now=1.0) == 0
    seg = led.new_segment("s1", "transcript", 0, "2026-11-19T00:00:00Z", 2.0)
    led.add_segment_summary(seg, "s1", fmt=1, ok=True, now=3.0, title="t", body="b")
    led.close()
    assert seen == ["ledger", "ledger", "ledger"]


def test_an_event_bumps_when_it_is_new_or_updated_and_not_when_it_is_the_same(
        tmp_path, monkeypatch):
    """ctxsum_events.collect upserts every event it reads on every pass and
    most of them come back "same": a bump on "same" would send a ledger frame,
    and make the panel read again, on every pass with nothing changed."""
    seen = []
    monkeypatch.setattr(ledger_push, "bump", seen.append)
    led = ctxsum_store.Ledger(tmp_path / "ledger" / "ctxsum.sqlite")
    try:
        event = {"kind": "qa", "key": "qa-1", "ref": "qa-1", "author": "agent", "ts": 100.0,
                 "quote": "어느 안인가", "needs_answer": True, "status": "open"}
        assert led.upsert_event("s1", event, now=200.0) == "new"
        assert seen == ["ledger"], "a new event bumps once"
        assert led.upsert_event("s1", dict(event), now=201.0) == "same"
        assert led.upsert_event("s1", dict(event), now=202.0) == "same"
        assert seen == ["ledger"], "an event filed as it was says nothing"
        answered = {**event, "status": "answered", "answer": "A",
                    "answered_by": "user", "answered_at": 300.0}
        assert led.upsert_event("s1", answered, now=301.0) == "updated"
        assert seen == ["ledger", "ledger"], "an event that changed bumps once"
    finally:
        led.close()


def test_the_frame_reaches_a_control_socket(home, tmp_path):
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            async with client.ws_connect("/api/control/ws", headers=BEARER) as ws:
                hello = await asyncio.wait_for(ws.receive_json(), 5)
                assert hello["type"] == "init"
                assert hello["ledger"] is True, "the page knows this daemon sends ledger frames"
                p = ledger_push.current()
                assert p is not None and len(p.carriers) == 1
                ledger_push.bump("events")
                ledger_push.bump("edges")
                while True:
                    frame = await asyncio.wait_for(ws.receive_json(), 5)
                    if frame.get("type") == "ledger":
                        break
                assert frame["parts"] == ["edges", "events"] and frame["seq"] >= 1
            for _ in range(50):
                if not p.carriers:
                    break
                await asyncio.sleep(0.02)
            assert not p.carriers, "a closed socket is taken off"
        finally:
            await client.close()

    asyncio.run(run())
