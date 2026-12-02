"""The peer sync's request body is read off the event loop (claunch-noib2).

A sync that carries the roster sends every member -- 1.8 MB for the
4,661-member ``claunch`` mesh -- and the loop was sampled inside the JSON
parse for 1.9 s (02:57:46) and inside ``Member.from_dict`` for 2.8 s
(03:57:11) on 2026-12-02. Both are plain data: parse and build on worker
threads, adopt on the loop.

What this pins is the thread the work runs on, because that is the whole
change -- the handler's answer must stay the same (a body that names no mesh
here is still a 400).
"""

from __future__ import annotations

import asyncio
import json
import threading
import time

from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import api as api_mod
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.mesh import MeshManager
from claude_launcher.daemon.manager import SessionManager


def _manager() -> SessionManager:
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=False)


def test_the_sync_body_and_roster_are_built_off_the_event_loop(tmp_path):
    async def run():
        mgr = _manager()
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm)
        seen = {}
        real_decode, real_members = api_mod._decode_json, api_mod._member_objects

        def record_decode(raw):
            seen["decode"] = threading.current_thread()
            return real_decode(raw)

        def record_members(docs):
            seen["members"] = threading.current_thread()
            return real_members(docs)

        api_mod._decode_json = record_decode
        api_mod._member_objects = record_members
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/peer/mesh/sync",
                data=json.dumps({
                    "mesh": "nosuch", "machine": "pcX", "base": 0,
                    "members": [{"handle": "w1", "machine": "pcX"}],
                }),
                headers={"Content-Type": "application/json"},
            )
            assert resp.status == 400        # no such mesh here; both ran
        finally:
            api_mod._decode_json = real_decode
            api_mod._member_objects = real_members
            await client.close()
        assert seen["decode"] is not threading.main_thread()
        assert seen["members"] is not threading.main_thread()

    asyncio.run(run())
