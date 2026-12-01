"""A carried read can be conditional, and still keep its row digests.

claunch-j5agx re-judgement. The control socket has no per-path HTTP headers,
so a read frame names the collection version it holds beside the path
(``args.<path>.etag``); :func:`api._batch_one` turns it into the request's
``If-None-Match`` and the route answers 304, which the reply names in
``not_modified`` with no body. The same frame still carries the rail's row
digests (``read_args.rows``), so a poll that changed nothing costs neither
the delta nor the full answer, and a poll that changed something gets the
delta -- not the whole row set.

The regression this covers: moving the conditional poll to HTTP to keep its
header dropped the row digests (a direct GET has no ``read_args``), so every
changed poll after the first was the full rail.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time

from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import lineage, profile, store
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)

BEARER = {"Authorization": "Bearer sekrit"}

#: The answer the dashboard polls, and the key every conditional read names.
RAIL = "/api/sessions?view=rail&state=current"


def _register_py_harness():
    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")


async def _serve(tmp_path):
    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    mm = MeshManager(mgr, root=tmp_path / "mesh")
    app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm,
                    shared_read_max_age=4.0)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client, mgr


async def _read(ws, frame):
    await ws.send_json(frame)
    while True:
        msg = await asyncio.wait_for(ws.receive(), 10)
        data = json.loads(msg.data)
        if data.get("type") == "read_result":
            return data


def _warm_etag(client):
    async def run():
        resp = await client.get(RAIL, headers=BEARER)
        assert resp.status == 200, await resp.text()
        await resp.text()
        return resp.headers.get("ETag")
    return run()


def test_a_read_carrying_its_version_is_answered_not_modified(home, tmp_path):
    _register_py_harness()

    async def run():
        client, mgr = await _serve(tmp_path)
        try:
            mgr.create(SessionDef(name="seen", harness="py", cwd=str(tmp_path)))
            etag = await _warm_etag(client)
            assert etag
            async with client.ws_connect("/api/control/ws",
                                         headers=BEARER) as ws:
                await ws.receive()          # init
                data = await _read(ws, {
                    "type": "read", "id": 1, "paths": [RAIL],
                    "args": {RAIL: {"rows": {}, "etag": etag}},
                })
            assert data.get("not_modified") == [RAIL], data
            assert RAIL not in (data.get("answers") or {}), data
            assert data.get("etags", {}).get(RAIL) == etag, data
        finally:
            await client.close()

    asyncio.run(run())


def test_a_stale_version_still_gets_the_row_delta(home, tmp_path):
    """The version and the row digests ride the same read: a stale version
    falls through to the delta the digests cut, and the answer still carries
    the version it was built from."""
    _register_py_harness()

    async def run():
        client, mgr = await _serve(tmp_path)
        try:
            mgr.create(SessionDef(name="seen", harness="py", cwd=str(tmp_path)))
            etag = await _warm_etag(client)
            async with client.ws_connect("/api/control/ws",
                                         headers=BEARER) as ws:
                await ws.receive()          # init
                data = await _read(ws, {
                    "type": "read", "id": 2, "paths": [RAIL],
                    "args": {RAIL: {"rows": {"seen": "not-the-digest"},
                                    "etag": '"stale"'}},
                })
            assert RAIL not in (data.get("not_modified") or []), data
            answer = data["answers"][RAIL]
            assert answer.get("delta") is True, answer
            assert [row["name"] for row in answer["sessions"]] == ["seen"]
            assert data.get("etags", {}).get(RAIL) == etag, data
        finally:
            await client.close()

    asyncio.run(run())


def test_a_matching_version_wins_over_the_row_digests(home, tmp_path):
    """Both conditions can hold at once; the version is checked first, so
    the answer is the empty 304 and not a delta with an empty row list."""
    _register_py_harness()

    async def run():
        client, mgr = await _serve(tmp_path)
        try:
            mgr.create(SessionDef(name="seen", harness="py", cwd=str(tmp_path)))
            etag = await _warm_etag(client)
            async with client.ws_connect("/api/control/ws",
                                         headers=BEARER) as ws:
                await ws.receive()          # init
                first = await _read(ws, {
                    "type": "read", "id": 3, "paths": [RAIL],
                    "args": {RAIL: {"rows": {}, "etag": '"stale"'}},
                })
                digests = first["answers"][RAIL]["row_hashes"]
                second = await _read(ws, {
                    "type": "read", "id": 4, "paths": [RAIL],
                    "args": {RAIL: {"rows": digests, "etag": etag}},
                })
            assert second.get("not_modified") == [RAIL], second
            assert RAIL not in (second.get("answers") or {}), second
        finally:
            await client.close()

    asyncio.run(run())
