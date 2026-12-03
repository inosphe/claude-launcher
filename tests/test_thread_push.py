"""A thread's new-seq frame on the control socket (claunch-b3038).

The store tells ``thread_push`` after a write that stored messages has
committed; every control socket allowed to see the thread gets
``{"type":"thread","id","seq"}`` -- the id and seq only, never the text.
A socket that declares a session hears only the threads it owns or is a
guest of; the person's socket hears every thread.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import thread_push
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager
from claude_launcher.threads import store as S

BEARER = {"Authorization": "Bearer sekrit"}
SECRET = "the body text that must not travel"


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


def test_the_store_tells_after_commit_with_id_seq_owner_and_guests(tmp_path):
    seen = []
    st = S.ThreadStore(tmp_path / "threads.sqlite3")
    S.listen(lambda *a: seen.append(a))
    try:
        t = st.open(S.USER, "s1", "t", SECRET, guest="s2")["thread"]
        st.post(S.USER, t["id"], "two")
        with pytest.raises(S.ThreadError):
            st.post(S.USER, t["id"], "")          # refused: stores nothing, tells nothing
        st.set_status(S.USER, t["id"], "closed")   # no message: tells nothing
    finally:
        S.listen(None)
    assert seen == [(t["id"], 1, "s1", ("s2",)), (t["id"], 2, "s1", ("s2",))]


def test_a_write_without_a_listener_tells_nobody(tmp_path):
    st = S.ThreadStore(tmp_path / "threads.sqlite3")
    t = st.open(S.USER, "s1", "t", "hi")["thread"]
    assert st.post(S.USER, t["id"], "again")["message"]["seq"] == 2


def test_frames_carry_id_and_seq_only_and_reach_only_who_may_see():
    async def run():
        p = thread_push.install()
        person, owner, guest, other = _Carrier(), _Carrier(), _Carrier(), _Carrier()
        p.register(person)
        p.register(owner, "s1")
        p.register(guest, "s2")
        p.register(other, "s3")
        t = threading.Thread(target=lambda: [p.posted("th-a", n, "s1", ("s2",)) for n in (1, 2, 3)])
        t.start()
        t.join()
        p.posted("th-b", 7, "s3", ())
        await asyncio.sleep(0.05)
        a = {"type": "thread", "id": "th-a", "seq": 3}
        b = {"type": "thread", "id": "th-b", "seq": 7}
        assert person.sent == [a, b], "the person hears every thread; one frame per thread, the latest seq"
        assert owner.sent == [a]
        assert guest.sent == [a]
        assert other.sent == [b], "another session's thread never reaches s3"
        p.unregister(person)
        p.posted("th-a", 4, "s1", ())
        await asyncio.sleep(0.05)
        assert len(person.sent) == 2, "an unregistered socket hears nothing"

    asyncio.run(run())


def test_the_frame_reaches_a_control_socket_and_not_another_sessions(home, tmp_path):
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            st = app["threads"]
            other_hdr = {**BEARER, "X-Claunch-Session": "s-other"}
            async with client.ws_connect("/api/control/ws", headers=BEARER) as ws, \
                    client.ws_connect("/api/control/ws", headers=other_hdr) as other:
                for sock in (ws, other):
                    assert (await asyncio.wait_for(sock.receive_json(), 5))["type"] == "init"
                p = thread_push.current()
                assert p is not None and sorted(map(str, p.carriers.values())) == ["None", "s-other"]
                tid = (await asyncio.to_thread(st.open, S.USER, "s-own", "t", SECRET))["thread"]["id"]
                while True:
                    raw = await asyncio.wait_for(ws.receive_str(), 5)
                    frame = json.loads(raw)
                    if frame.get("type") == "thread":
                        break
                assert frame == {"type": "thread", "id": tid, "seq": 1}
                assert SECRET not in raw
                # the other session's socket: its own thread arrives, s-own's never did
                mine = (await asyncio.to_thread(st.open, S.USER, "s-other", "u", "x"))["thread"]["id"]
                while True:
                    frame = json.loads(await asyncio.wait_for(other.receive_str(), 5))
                    if frame.get("type") == "thread":
                        break
                # seq is the store's message seq (one counter for all threads)
                assert frame["id"] == mine and frame["seq"] > 1 and set(frame) == {"type", "id", "seq"}
            for _ in range(50):
                if not p.carriers:
                    break
                await asyncio.sleep(0.02)
            assert not p.carriers, "a closed socket is taken off"
        finally:
            await client.close()

    asyncio.run(run())
