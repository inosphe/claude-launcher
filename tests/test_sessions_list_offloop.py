"""``GET /api/sessions`` encodes its answer off the event loop (claunch-4p0st).

After the mesh tables moved to a worker (claunch-qfjsn), the stall sampler's
remaining frames on the loop were this route's tail: the rail's field cut,
``_rail_slim_rows``, one ``_dumps`` per row and the row digests, or the whole
list's ``_dumps`` for the non-rail answer. That tail now runs in
``asyncio.to_thread``. These tests pin that both answers are built on a
thread that is not the loop's, that what they carry is unchanged, and that a
worker that trips over a value changing under it costs one slow poll on the
loop rather than a 500.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from claude_launcher.daemon import api as api_mod
from claude_launcher.daemon import session_listing
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager
from claude_launcher.daemon.session import DeadSession

from test_api_wire import BEARER, _register_py_harness, _serve

RAIL = "/api/sessions?view=rail&state=current"


def _spy(monkeypatch):
    """Record the thread every rail cut and every whole-list encode ran on."""
    seen = {"rail": [], "whole": []}
    real_slim = api_mod._rail_slim_rows
    real_dumps = api_mod._dumps

    def slim(rows):
        seen["rail"].append(threading.get_ident())
        return real_slim(rows)

    def dumps(obj, *args, **kwargs):
        if isinstance(obj, dict) and "sessions" in obj and "llm_configured" in obj:
            seen["whole"].append(threading.get_ident())
        return real_dumps(obj, *args, **kwargs)

    monkeypatch.setattr(api_mod, "_rail_slim_rows", slim)
    monkeypatch.setattr(api_mod, "_dumps", dumps)
    return seen


def test_both_session_lists_are_encoded_off_the_loop(home, tmp_path, monkeypatch):
    _register_py_harness()
    seen = _spy(monkeypatch)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        loop_thread = threading.get_ident()
        try:
            for name in ("a1", "a2"):
                mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))

            resp = await client.get(RAIL, headers=BEARER)
            assert resp.status == 200, await resp.text()
            rail = await resp.json()
            assert sorted(r["name"] for r in rail["sessions"]) == ["a1", "a2"]
            assert "llm_configured" in rail and "rag_configured" in rail
            # Only the rail's fields: the detail-only keys stay out.
            assert all(set(r) <= api_mod.RAIL_FIELDS for r in rail["sessions"])
            assert seen["rail"] and loop_thread not in seen["rail"], (
                "the rail cut ran on the event loop's thread"
            )

            resp = await client.get("/api/sessions", headers=BEARER)
            assert resp.status == 200, await resp.text()
            whole = await resp.json()
            assert sorted(r["name"] for r in whole["sessions"]) == ["a1", "a2"]
            assert list(whole)[0] == "sessions"
            assert seen["whole"] and loop_thread not in seen["whole"], (
                "the whole list was encoded on the event loop's thread"
            )
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_prebuilt_rail_learns_its_branches_through_the_builder(
    home, tmp_path, monkeypatch
):
    """The builder answers every rail poll, so the route never runs to fill
    the branch cache. Its reads must still start -- from the builder thread,
    scheduled on the daemon's loop -- or a cold daemon serves ``branch: ""``
    for every row until something else reads that directory
    (claunch-0ephi.10)."""
    import time

    _register_py_harness()
    monkeypatch.setattr(api_mod.worktree_mod, "current_branch", lambda p: "feat-x")
    api_mod._branch_cache.clear()
    api_mod._branch_reading.clear()

    async def run():
        from aiohttp.test_utils import TestClient, TestServer

        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        app = api_mod.build_app(mgr, "sekrit", started_at=time.monotonic(),
                                mesh=mm, shared_read_max_age=4.0)
        client = TestClient(TestServer(app))
        await client.start_server()
        reads = client.app["shared_reads"]
        try:
            mgr.create(SessionDef(name="a1", harness="py", cwd=str(tmp_path)))
            reads.start_builder(client.app)
            end = time.monotonic() + 20
            while (time.monotonic() < end
                   and reads.stats()["routes"]["sessions"]["prebuilds"] < 1):
                await asyncio.sleep(0.02)
            assert reads.stats()["routes"]["sessions"]["prebuilds"] >= 1

            branch = None
            while time.monotonic() < end:
                resp = await client.get(RAIL, headers=BEARER)
                assert resp.status == 200, await resp.text()
                branch = (await resp.json())["sessions"][0]["branch"]
                if branch == "feat-x":
                    break
                await asyncio.sleep(0.1)
            assert branch == "feat-x", "the prebuilt rail never learned its branch"
            # Every poll above was answered by the builder (no request ran the
            # route), so only the builder's own schedule could have read it.
            assert reads.stats()["routes"]["sessions"]["computes"] == 0
        finally:
            reads.stop_builder()
            await mgr.shutdown_all()
            await client.close()

    try:
        asyncio.run(run())
    finally:
        api_mod._branch_cache.clear()
        api_mod._branch_reading.clear()


def test_a_worker_that_trips_falls_back_to_the_loop(home, tmp_path, monkeypatch):
    """A ``RuntimeError`` in the worker (a shared value changed size while it
    was walked) is encoded again on the loop: the poll still answers."""
    _register_py_harness()
    real_slim = api_mod._rail_slim_rows
    calls = []

    def slim(rows):
        calls.append(threading.get_ident())
        if len(calls) == 1:
            raise RuntimeError("dictionary changed size during iteration")
        return real_slim(rows)

    monkeypatch.setattr(api_mod, "_rail_slim_rows", slim)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        loop_thread = threading.get_ident()
        try:
            mgr.create(SessionDef(name="a1", harness="py", cwd=str(tmp_path)))
            resp = await client.get(RAIL, headers=BEARER)
            assert resp.status == 200, await resp.text()
            rail = await resp.json()
            assert [r["name"] for r in rail["sessions"]] == ["a1"]
            assert len(calls) == 2
            assert calls[0] != loop_thread and calls[1] == loop_thread
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("preset", ["timeline", "picker"])
def test_a_preset_answer_is_built_and_encoded_off_the_loop(
    home, tmp_path, monkeypatch, preset
):
    """``fields=<preset>`` builds its rows and encodes its answer in a worker.

    claunch-0ephi.15: a cold ``fields=timeline&state=all`` answer was 5.9 MB.
    Its row loop (``_preset_info`` and ``_branch_of`` included) and its
    ``_dumps`` ran on the event loop, and three of six loop-stall samples
    landed inside ``json.iterencode``. Both now run in
    ``asyncio.to_thread``; the answer itself must not change, so the bytes
    are compared with the projection master's code emitted for the same
    fixture (``_dumps({"sessions": rows, **paging})``) -- keys and sizes
    alone would miss a serialization difference.

    Mutation: calling ``preset_payload()`` without ``asyncio.to_thread``
    makes the thread assertions red.
    """
    keys = session_listing.FIELD_PRESETS[preset]
    real_dumps = api_mod._dumps
    real_branch = api_mod._branch_of
    encoded, branched = [], []

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        loop_thread = threading.get_ident()
        try:
            # Ended and archived rows: their values do not move between the
            # two reads the byte comparison needs.
            # Names of this test's own: ``exited_rows._rows`` is a module
            # global keyed by session name, and a full list read keeps a row
            # for an exited session. Reusing another test's names ("ended")
            # left that test reading this one's kept row (claunch-0ephi.15
            # review: the preset occupancy case went red on exactly that).
            for name, archived_at in (
                ("offloop-ended", None),
                ("offloop-retired", "2026-11-01T00:00:00+00:00"),
            ):
                mgr._sessions[name] = DeadSession(
                    SessionDef(name=name, harness="claude", cwd="/w"),
                    exit_code=0, archived_at=archived_at,
                )
            full_resp = await client.get(
                "/api/sessions?fields=all&state=all", headers=BEARER
            )
            assert full_resp.status == 200, await full_resp.text()
            full = {r["name"]: r for r in (await full_resp.json())["sessions"]}

            def dumps(obj, *args, **kwargs):
                if isinstance(obj, dict) and obj.get("fields") == preset:
                    encoded.append(threading.get_ident())
                return real_dumps(obj, *args, **kwargs)

            def branch_of(cwd, **kwargs):
                branched.append(threading.get_ident())
                return real_branch(cwd, **kwargs)

            monkeypatch.setattr(api_mod, "_dumps", dumps)
            monkeypatch.setattr(api_mod, "_branch_of", branch_of)

            resp = await client.get(
                f"/api/sessions?fields={preset}&state=all", headers=BEARER
            )
            assert resp.status == 200, await resp.text()
            text = await resp.text()
            doc = await resp.json()
        finally:
            await mgr.shutdown_all()
            await client.close()
        return loop_thread, full, text, doc

    loop_thread, full, text, doc = asyncio.run(run())

    assert sorted(r["name"] for r in doc["sessions"]) == ["offloop-ended", "offloop-retired"]
    assert encoded and loop_thread not in encoded, (
        "the preset answer was encoded on the event loop's thread"
    )
    if "branch" in keys:
        assert branched and loop_thread not in branched, (
            "the preset's branch reads ran on the event loop's thread"
        )

    # The answer master's code produced for the same rows: the full row cut
    # to the preset's keys, with ``task_line`` as its cut of ``task``.
    rows = []
    for row in doc["sessions"]:
        source = full[row["name"]]
        expected = {k: source.get(k) for k in keys}
        if "task_line" in expected:
            expected["task_line"] = session_listing.task_line(source.get("task"))
        rows.append(expected)
    paging = {"total": doc["total"], "counts": doc["counts"], "fields": doc["fields"]}
    # Every projection carries this boot's reading (claunch-fa83c.1): a
    # caller of any preset needs the same "not the whole fleet yet" fact.
    assert doc["boot"] == {"phase": "ready", "done": 0, "total": 0}
    assert text == real_dumps({"sessions": rows, **paging, "boot": doc["boot"]})
