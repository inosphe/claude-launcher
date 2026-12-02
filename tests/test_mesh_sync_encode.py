"""The peer sync's request body is encoded off the event loop (claunch-q8gbz).

Every guest sync carried the whole roster -- 4,663 members, about 1.8 MB of
JSON for the ``claunch`` mesh -- and the encoding ran inside the relay
transport, on the loop, once per guest per sync. The body is still composed
on the loop (``Member.to_dict`` reads objects other handlers mutate in
place), but the encoding and the transport call now hold no loop time.

What this file pins:

* the encoding runs on a worker thread and the transport receives exactly the
  bytes ``peer_client.encode_body`` produces, with the same headers the dict
  path writes (``Content-Type: application/json`` and the same
  ``Content-Length``);
* a manager without the encoded transport -- most of the suite, and an older
  daemon -- still sends the dict through ``peer_transport``;
* a guest in backoff is not sent at all, and its nudges stay queued for the
  next attempt: skipping a payload is "not sent this attempt", never "lost";
* a failed attempt restores the nudges, so the next one carries them again.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time

from claude_launcher.daemon import peer_client
from claude_launcher.daemon.mesh import Member, MeshManager, PeerUnreachable
from claude_launcher.daemon.manager import SessionManager


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=False)


def _team(tmp_path):
    mm = MeshManager(_manager(), root=tmp_path / "mesh")
    mm.machine = "pcA"
    mesh = mm.create("team")
    mesh.members = {
        "w1": Member("w1", "s1", role="worker"),
        "w2": Member("w2", "s2", role="worker"),
    }
    mesh.links["pcX"] = {"token_in": "tin", "token_out": "tout"}
    mesh.peers = ["pcX"]
    mesh.roster_version = 1
    return mm, mesh


def test_the_body_is_encoded_on_a_worker_thread(tmp_path, monkeypatch):
    mm, _mesh = _team(tmp_path)
    seen = {}
    body = {"members": [{"handle": "w1"}], "messages": []}
    real_encode = peer_client.encode_body

    def spy_encode(got):
        seen["thread"] = threading.current_thread()
        seen["body"] = got
        return real_encode(got)

    monkeypatch.setattr(peer_client, "encode_body", spy_encode)

    async def encoded(machine, path, payload):
        seen["machine"] = machine
        seen["path"] = path
        seen["payload"] = payload
        return {}

    mm.peer_transport_encoded = encoded
    out = asyncio.run(mm._peer_post("pcX", "/peer/mesh/sync", body))

    assert out == {}
    assert seen["thread"] is not threading.main_thread()
    assert seen["body"] is body
    assert seen["machine"] == "pcX"
    assert seen["path"] == "/peer/mesh/sync"
    assert seen["payload"] == real_encode(body)


def test_the_encoded_request_is_the_dict_request_byte_for_byte():
    body = {"mesh": "m", "members": [{"handle": "w1", "role": "worker"}]}
    payload = peer_client.encode_body(body)
    assert payload == b'{"mesh": "m", "members": [{"handle": "w1", "role": "worker"}]}'
    assert (peer_client.build_request("/peer/mesh/sync", body, host="pcX")
            == peer_client.build_request_raw("/peer/mesh/sync", payload, host="pcX"))
    head = peer_client.build_request_raw("/p", payload, host="pcX").split(b"\r\n\r\n")[0]
    assert b"Content-Type: application/json" in head
    assert b"Content-Length: %d" % len(payload) in head


def test_without_the_encoded_transport_the_dict_still_goes_through(tmp_path):
    mm, _mesh = _team(tmp_path)
    seen = {}
    body = {"n": 1}

    async def plain(machine, path, got):
        seen["body"] = got
        return {"ok": True}

    mm.peer_transport = plain
    assert asyncio.run(mm._peer_post("pcX", "/p", body)) == {"ok": True}
    assert seen["body"] is body


def test_a_sync_sends_encoded_bytes_carrying_the_roster(tmp_path):
    mm, mesh = _team(tmp_path)
    seen = {}

    async def encoded(machine, path, payload):
        seen["payload"] = payload
        return {}

    mm.peer_transport_encoded = encoded
    status = {"roster_seen": -1, "roles_seen": mesh.roles_version}
    asyncio.run(mm._sync_guest_once(mesh, "pcX", {"token_out": "tout"},
                                    status, first=True))

    assert "payload" in seen
    body = json.loads(seen["payload"])
    assert [m["handle"] for m in body["members"]] == ["w1", "w2"]
    assert body["base"] == 0


def test_a_guest_in_backoff_is_not_sent_and_keeps_its_nudges(tmp_path):
    mm, mesh = _team(tmp_path)
    called = []

    async def encoded(machine, path, payload):
        called.append(payload)
        return {}

    mm.peer_transport_encoded = encoded
    nudge = {"id": "m1", "text": "hello"}
    mesh.pending_nudges["pcX"] = [nudge]
    mesh.peer_status["pcX"] = {
        "ok": False, "error": "down", "backoff": 30.0,
        "retry_at": time.monotonic() + 60.0, "last_sync": 0.0,
        "roster_seen": 0,
    }

    assert asyncio.run(mm._flush_guest(mesh, "pcX")) is False
    assert called == []                                  # no payload built
    assert mesh.pending_nudges["pcX"] == [nudge]         # nothing lost
    assert mesh.link_cursors.get("pcX", 0) == 0


def test_a_failed_send_restores_the_nudges_for_the_next_attempt(tmp_path):
    mm, mesh = _team(tmp_path)

    async def down(machine, path, payload):
        raise PeerUnreachable("relay down")

    mm.peer_transport_encoded = down
    nudge = {"id": "m1", "text": "hello"}
    mesh.pending_nudges["pcX"] = [nudge]
    status = {"roster_seen": -1, "roles_seen": mesh.roles_version}

    assert asyncio.run(mm._sync_guest_once(mesh, "pcX", {"token_out": "tout"},
                                           status, first=True)) is False
    assert mesh.pending_nudges["pcX"] == [nudge]
    assert mesh.link_cursors.get("pcX", 0) == 0
