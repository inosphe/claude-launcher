"""A session mutation answers with the rows it changed (claunch-zfxol).

The client half of the /api/sessions contract keeps a copy of the collection
and patches it from what a POST/PATCH answers. That needs two things from the
server, and only two: the **final state** of every row the operation touched
(not a diff, not a count), and one **version** of the collection it can store
and compare against its next poll.

The version is the ``ETag`` of the collection's own answer -- the hash of its
bytes, computed once when the answer is built (claunch-4kysk, contract rev 2
and rev 3). A counter or a hash of the mutation payload would give a client a
value its next ``If-None-Match`` could never match, so the 304 would never be
served and the cache would stop working without an error anywhere.

Nothing that was in these responses before is changed: the envelope is added
beside them (contract §4, and s7458-i's ``claunch-tu9ba`` byte-identity work
on the shared encoders).
"""

from __future__ import annotations

import asyncio
import sys
import time

from claude_launcher import lineage, profile, store
from claude_launcher.daemon import api as api_mod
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

#: The answer the dashboard polls, and the key whose ETag every session
#: mutation reports as ``changed.sessions.version``.
RAIL = "/api/sessions?view=rail&state=current"
#: The other answer of the same route: different bytes, so a different ETag.
LISTING = "/api/sessions"


def _register_py_harness():
    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")


async def _serve(tmp_path, max_age=4.0):
    from aiohttp.test_utils import TestClient, TestServer

    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    mm = MeshManager(mgr, root=tmp_path / "mesh")
    app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=mm,
                    shared_read_max_age=max_age)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client, mgr


async def _etag(client, path=RAIL):
    resp = await client.get(path, headers=BEARER)
    assert resp.status == 200, await resp.text()
    await resp.text()
    return resp.headers.get("ETag")


def _changed(body):
    """The collection entry of a mutation's envelope, asserts its shape."""
    assert "removed" in body, body
    entry = body["changed"]["sessions"]
    assert "rows" in entry, entry
    return entry


def test_a_create_reports_the_new_row_and_the_collection_version(home, tmp_path):
    _register_py_harness()

    async def run():
        client, mgr = await _serve(tmp_path)
        try:
            resp = await client.post("/api/sessions", headers=BEARER, json={
                "name": "made", "profile": "py", "cwd": str(tmp_path),
                "beads": False,
            })
            body = await resp.json()
            assert resp.status == 201, body
            entry = _changed(body)
            assert [row["name"] for row in entry["rows"]] == ["made"]
            assert body["removed"] == []
            # The row is the one `GET /api/sessions/{name}` answers, so a
            # client that holds a row from either place is holding the same
            # shape.
            single = await (await client.get("/api/sessions/made", headers=BEARER)).json()
            assert set(entry["rows"][0]) == set(single)
            # Cold store: the version is built once, from the same answer a
            # poll would get, so it is a value an If-None-Match can match.
            version = entry["version"]
            resp = await client.get(RAIL, headers={**BEARER,
                                                   "If-None-Match": version})
            assert resp.status in (200, 304), await resp.text()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_published_answer_reports_the_version_it_serves(home, tmp_path):
    """The builder publishes the rail answer; a mutation reports that ETag.

    claunch-j5agx review: ``publish()`` captured the bytes without an ETag,
    so on the live daemon the warmed answer was served with no version, the
    poller never held one, and ``collection_version`` fell back to a cold
    build for every mutation.
    """
    _register_py_harness()

    async def run():
        client, mgr = await _serve(tmp_path)
        try:
            mgr.create(SessionDef(name="held", harness="py", cwd=str(tmp_path)))
            reads = client.app["shared_reads"]
            key = ("sessions", "/api/sessions",
                   (("state", "current"), ("view", "rail")))
            published = reads.publish(
                "sessions", key, api_mod.json_response({"sessions": []}))
            assert published is not None
            version = reads.stored_etag(key)
            assert version, "a published answer carries no ETag"
            # What a dashboard receives is the published bytes.
            served = await client.get(RAIL, headers=BEARER)
            assert served.headers.get("X-Claunch-Shared-Read") == "served"
            assert served.headers.get("ETag") == version
            await served.text()
            resp = await client.post("/api/sessions/held/hold?pin=1",
                                     headers=BEARER)
            body = await resp.json()
            assert resp.status == 200, body
            assert _changed(body)["version"] == version
        finally:
            await client.close()

    asyncio.run(run())


def test_a_hold_reports_the_row_it_changed(home, tmp_path):
    _register_py_harness()

    async def run():
        client, mgr = await _serve(tmp_path)
        try:
            mgr.create(SessionDef(name="held", harness="py", cwd=str(tmp_path)))
            warm = await _etag(client)
            assert warm
            resp = await client.post("/api/sessions/held/hold?pin=1", headers=BEARER)
            body = await resp.json()
            assert resp.status == 200, body
            entry = _changed(body)
            assert [row["name"] for row in entry["rows"]] == ["held"]
            assert body["removed"] == []
            # Everything the route answered before is still there, unchanged.
            assert body["name"] == "held" and body["pinned"] is True
            # The answer the store held when the write landed is the version
            # reported; the next poll rebuilds and moves past it.
            assert entry["version"] == warm
            after = await _etag(client)
            assert after and after != warm
        finally:
            await client.close()

    asyncio.run(run())


def test_a_no_op_hold_still_reports_the_version(home, tmp_path):
    """Already held: no row changed, and the version is still there.

    The client applies nothing from ``rows`` here, but it does need to know
    which version it has -- that is what lets its next poll be conditional.
    """
    _register_py_harness()

    async def run():
        client, mgr = await _serve(tmp_path)
        try:
            mgr.create(SessionDef(name="held", harness="py", cwd=str(tmp_path)))
            first = await client.post("/api/sessions/held/hold?pin=1", headers=BEARER)
            assert first.status == 200, await first.text()
            warm = await _etag(client)
            resp = await client.post("/api/sessions/held/hold?pin=1", headers=BEARER)
            body = await resp.json()
            assert resp.status == 200, body
            assert body.get("already_exited") is True
            entry = _changed(body)
            assert body["removed"] == []
            assert entry["version"] == warm
        finally:
            await client.close()

    asyncio.run(run())


def test_delete_and_archive_name_the_rows_they_removed(home, tmp_path):
    """A row that leaves the collection is named in ``removed``, not sent.

    The collection is ``state=current``: an archived or deleted session is not
    in it any more, so the client's copy drops it rather than replacing it.
    """
    _register_py_harness()

    async def run():
        client, mgr = await _serve(tmp_path)
        try:
            mgr.create(SessionDef(name="gone", harness="py", cwd=str(tmp_path)))
            killed = await client.post("/api/sessions/gone/kill", headers=BEARER)
            assert killed.status == 200, await killed.text()
            resp = await client.delete("/api/sessions/gone", headers=BEARER)
            body = await resp.json()
            assert resp.status == 200, body
            assert body["removed"] == ["gone"]
            assert _changed(body)["rows"] == []
            # The route's own fields are untouched.
            assert "escalated" in body

            mgr.create(SessionDef(name="filed", harness="py", cwd=str(tmp_path)))
            resp = await client.post("/api/sessions/filed/archive", headers=BEARER)
            body = await resp.json()
            assert resp.status == 200, body
            assert body["removed"] == ["filed"]
            assert body["stopped"] is True
        finally:
            await client.close()

    asyncio.run(run())


def test_the_version_is_the_collection_answers_own_etag(home, tmp_path):
    """Not the listing's ETag, and not a counter: the rail answer's own hash."""
    _register_py_harness()

    async def run():
        client, mgr = await _serve(tmp_path)
        try:
            mgr.create(SessionDef(name="held", harness="py", cwd=str(tmp_path)))
            rail_etag = await _etag(client, RAIL)
            listing_etag = await _etag(client, LISTING)
            assert rail_etag and listing_etag and rail_etag != listing_etag
            first = await client.post("/api/sessions/held/hold?pin=1", headers=BEARER)
            assert first.status == 200, await first.text()
            # Both answers stay in the store; the version is the rail key's.
            warm_rail = await _etag(client, RAIL)
            warm_listing = await _etag(client, LISTING)
            assert warm_rail != warm_listing
            resp = await client.post("/api/sessions/held/hold?pin=1", headers=BEARER)
            version = _changed(await resp.json())["version"]
            assert version == warm_rail
        finally:
            await client.close()

    asyncio.run(run())


def test_a_bulk_mutation_reports_every_row_it_touched(home, tmp_path):
    _register_py_harness()

    async def run():
        client, mgr = await _serve(tmp_path)
        try:
            for name in ("one", "two"):
                mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
            resp = await client.post("/api/sessions/pause", headers=BEARER)
            body = await resp.json()
            assert resp.status == 200, body
            entry = _changed(body)
            assert sorted(row["name"] for row in entry["rows"]) == ["one", "two"]
            assert body["removed"] == []
            # Fields the route always answered stay as they were.
            assert sorted(body["paused"]) == ["one", "two"]
        finally:
            await client.close()

    asyncio.run(run())


def test_shared_reads_off_leaves_the_mutation_shape_intact(home, tmp_path):
    """A daemon with shared reads off has no ETag to report, and says so.

    Its GET answers carry no ``ETag`` either -- the 304 path is off with the
    same setting -- so ``version`` is left out rather than filled with
    something a poll could never match.
    """
    _register_py_harness()

    async def run():
        client, mgr = await _serve(tmp_path, max_age=0.0)
        try:
            mgr.create(SessionDef(name="held", harness="py", cwd=str(tmp_path)))
            resp = await client.post("/api/sessions/held/hold?pin=1", headers=BEARER)
            body = await resp.json()
            assert resp.status == 200, body
            entry = _changed(body)
            assert [row["name"] for row in entry["rows"]] == ["held"]
            assert "version" not in entry
        finally:
            await client.close()

    asyncio.run(run())
