"""Threads across daemons (claunch-zh0l8, daemon/shadow_threads.py).

Two daemons in one process, linked over loopback exactly as test_shadow does
it (pcA keeps sa, pcB keeps sb, both members of mesh ``m``), each with its
OWN thread store -- two machines never share one.

A. a person on pcB lists, reads and answers sa's threads on pcA.
B. sb (on pcB) is invited as ``sb@pcB`` into sa's thread on pcA, and
   mentions reach across in each direction.
"""

from __future__ import annotations

import time

from claude_launcher import store
from claude_launcher.daemon import shadow
from claude_launcher.daemon.api import build_app
from claude_launcher.threads import store as thread_store
from claude_launcher.threads.store import ThreadStore

from test_mesh_ops import _linked_pair, _manager, _register_py_harness
from test_shadow import _raw_wiring, _wait_for

BEARER_A = {"Authorization": "Bearer tokA"}
BEARER_B = {"Authorization": "Bearer tokB"}


async def _apps(mgr, mm_a, mm_b, tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    app_a = build_app(mgr, "tokA", started_at=time.monotonic(), mesh=mm_a,
                      threads_store=ThreadStore(tmp_path / "threads_a.db"))
    app_b = build_app(mgr, "tokB", started_at=time.monotonic(), mesh=mm_b,
                      threads_store=ThreadStore(tmp_path / "threads_b.db"))
    client_a = TestClient(TestServer(app_a))
    client_b = TestClient(TestServer(app_b))
    await client_a.start_server()
    await client_b.start_server()
    call, stream = _raw_wiring({"pcA": client_a.port, "pcB": client_b.port})
    for mm in (mm_a, mm_b):
        mm.peer_transport = call
        mm.peer_streamer = stream
    return app_a, app_b, client_a, client_b


def _screen(session) -> str:
    return "\n".join(session.capture())


def _run(coro):
    import asyncio

    asyncio.run(coro)


def _switch(value: bool) -> None:
    store.update(lambda doc: doc.setdefault("daemon", {}).update({"shadow_threads": value}))


def test_mention_regex_takes_a_qualified_name():
    assert thread_store.parse_mentions("see @sb@pcB and @all") == ["sb@pcB", "all"]
    assert thread_store.parse_mentions("mail a@b.c") == []
    assert thread_store.split_remote("sb@pcB") == ("sb", "pcB")
    assert thread_store.split_remote("sb") is None


def test_threads_switch_is_on_unless_false():
    assert shadow.threads_enabled({}) is True
    assert shadow.threads_enabled({"shadow_threads": False}) is False
    assert store.DAEMON_DEFAULTS["shadow_threads"] is True


def test_thread_cut_drops_attachment_paths():
    msg = {"id": "m-1", "images": [{"name": "a.png", "path": "/x/a.png"}],
           "files": [{"id": "f", "name": "b.txt", "path": "/x/b.txt"}],
           "reply_to_message": {"images": [{"name": "c.png", "path": "/x/c.png"}]}}
    out = shadow.thread_cut({"messages": [msg], "message": msg})
    for m in (out["message"], out["messages"][0]):
        assert m["images"] == [{"name": "a.png"}]
        assert m["files"] == [{"id": "f", "name": "b.txt"}]
        assert m["reply_to_message"]["images"] == [{"name": "c.png"}]
    assert msg["images"][0]["path"] == "/x/a.png"  # the input is not changed


def test_person_reads_and_answers_a_remote_members_threads(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm_a, mm_b = await _linked_pair(mgr, tmp_path, [])
        app_a, _app_b, client_a, client_b = await _apps(mgr, mm_a, mm_b, tmp_path)
        try:
            sa = mgr.get("sa")
            assert await _wait_for(lambda: "READY" in _screen(sa))
            threads_a = app_a["threads"]
            tid = threads_a.open("sa", "sa", "build plan", "first note")["thread"]["id"]
            other = threads_a.open(thread_store.USER, "sx", "outsider", "x")["thread"]["id"]

            resp = await client_b.get("/api/shadows/pcA/sa/threads", headers=BEARER_B)
            assert resp.status == 200, await resp.text()
            doc = await resp.json()
            assert [t["id"] for t in doc["threads"]] == [tid]

            resp = await client_b.get(f"/api/shadows/pcA/sa/threads/{tid}", headers=BEARER_B)
            assert resp.status == 200, await resp.text()
            assert [m["body"] for m in (await resp.json())["messages"]] == ["first note"]

            # a thread that is not sa's is refused through sa
            resp = await client_b.get(f"/api/shadows/pcA/sa/threads/{other}", headers=BEARER_B)
            assert resp.status == 400
            assert "not a thread of sa" in (await resp.json())["error"]
            # a session in no shared mesh is not reachable
            resp = await client_b.get("/api/shadows/pcA/sx/threads", headers=BEARER_B)
            assert resp.status == 400

            # the reply: written as the user, marked where it came from, typed into sa
            resp = await client_b.post(f"/api/shadows/pcA/sa/threads/{tid}/messages",
                                       json={"text": "remote-hello"}, headers=BEARER_B)
            assert resp.status == 200, await resp.text()
            res = await resp.json()
            assert res["message"]["author"] == thread_store.USER
            assert res["message"]["data"] == {"via": "peer:pcB"}
            assert res["delivered"] is True
            assert await _wait_for(lambda: "remote-hello" in _screen(sa))
            last = threads_a.read(tid)["messages"][-1]
            assert last["body"] == "remote-hello"
            # the person's read mark on pcA did not move
            assert threads_a.get(tid).get("user_read", 0) in (0, None)

            # the host switches it off
            _switch(False)
            resp = await client_b.get("/api/shadows/pcA/sa/threads", headers=BEARER_B)
            assert resp.status == 400
            assert "shadow_threads is off" in (await resp.json())["error"]
        finally:
            await client_a.close()
            await client_b.close()
            await mm_a.shutdown()
            await mm_b.shutdown()

    _run(run())


def test_remote_guest_invite_mentions_both_ways(home, tmp_path):
    _register_py_harness()

    async def run():
        mgr = _manager()
        mm_a, mm_b = await _linked_pair(mgr, tmp_path, [])
        app_a, app_b, client_a, client_b = await _apps(mgr, mm_a, mm_b, tmp_path)
        try:
            sa, sb = mgr.get("sa"), mgr.get("sb")
            assert await _wait_for(lambda: "READY" in _screen(sa) and "READY" in _screen(sb))
            threads_a, threads_b = app_a["threads"], app_b["threads"]
            tid = threads_a.open("sa", "sa", "review me", "the plan")["thread"]["id"]

            # an unknown remote session is refused with the reason
            resp = await client_a.post(f"/api/threads/{tid}/guests",
                                       json={"guest": "sz@pcB"}, headers=BEARER_A)
            assert resp.status == 404
            assert "not a member" in (await resp.json())["error"]

            # B1: the invite, by the user on pcA
            resp = await client_a.post(f"/api/threads/{tid}/guests",
                                       json={"guest": "sb@pcB"}, headers=BEARER_A)
            assert resp.status == 200, await resp.text()
            res = await resp.json()
            assert res["added"] is True and res["delivered"] is True
            assert threads_a.guests_of(tid) == ["sb@pcB"]
            assert await _wait_for(lambda: tid in _screen(sb))
            pointer = threads_b.remote_guest_get("sb", tid)
            assert pointer and pointer["machine"] == "pcA" and pointer["owner"] == "sa"

            # B2: sb's own thread_list shows it, its thread_read reads it from pcA
            resp = await client_b.get("/api/threads?session=sb", headers=BEARER_B)
            rows = (await resp.json())["guest_threads"]
            assert [(r["id"], r["remote"]) for r in rows] == [(tid, "pcA")]
            resp = await client_b.get(f"/api/threads/{tid}?reader=sb", headers=BEARER_B)
            assert resp.status == 200, await resp.text()
            doc = await resp.json()
            assert doc["remote"] == "pcA"
            assert [m["body"] for m in doc["messages"]] == ["the plan"]

            # B3: sb answers without a mention: written as the guest, typed into sa
            resp = await client_b.post(f"/api/threads/{tid}/messages",
                                       json={"session": "sb", "text": "guest-advice"}, headers=BEARER_B)
            assert resp.status == 200, await resp.text()
            res = await resp.json()
            assert res["message"]["author"] == thread_store.GUEST
            assert res["message"]["guest"] == "sb@pcB"
            assert await _wait_for(lambda: "guest-advice" in _screen(sa))

            # B4: the owner names the remote guest: typed into sb on pcB
            resp = await client_a.post(f"/api/threads/{tid}/messages",
                                       json={"session": "sa", "text": "owner-asks @sb@pcB"},
                                       headers=BEARER_A)
            res = await resp.json()
            assert res["guests_delivered"] == {"sb@pcB": True}
            assert "unknown_mentions" not in res
            assert await _wait_for(lambda: "owner-asks" in _screen(sb))
            # ...and the owner's message that names nobody stays in the thread
            resp = await client_a.post(f"/api/threads/{tid}/messages",
                                       json={"session": "sa", "text": "owner-quiet"}, headers=BEARER_A)
            assert "guests_delivered" not in (await resp.json())

            # B5: the user writes @all: sa and the remote guest both get it
            resp = await client_a.post(f"/api/threads/{tid}/messages",
                                       json={"text": "user-all @all"}, headers=BEARER_A)
            res = await resp.json()
            assert res["guests_delivered"] == {"sb@pcB": True}
            assert await _wait_for(lambda: "user-all" in _screen(sb))
            assert "owner-quiet" not in _screen(sb)

            # B6: the guest names the owner by name from pcB
            resp = await client_b.post(f"/api/threads/{tid}/messages",
                                       json={"session": "sb", "text": "guest-names @sa"}, headers=BEARER_B)
            assert (await resp.json())["delivered"] is True

            # a session that is no guest cannot use the relay for that thread
            resp = await client_b.post(f"/api/threads/{tid}/messages",
                                       json={"session": "sx", "text": "nope"}, headers=BEARER_B)
            assert resp.status in (403, 404)

            # B7: removing the guest tells it and drops its pointer on pcB
            resp = await client_a.post(f"/api/threads/{tid}/guests/sb@pcB/remove",
                                       json={}, headers=BEARER_A)
            assert resp.status == 200, await resp.text()
            assert await _wait_for(lambda: threads_b.remote_guest_get("sb", tid) is None)
            resp = await client_b.get("/api/threads?session=sb", headers=BEARER_B)
            assert (await resp.json())["guest_threads"] == []
        finally:
            await client_a.close()
            await client_b.close()
            await mm_a.shutdown()
            await mm_b.shutdown()

    _run(run())
