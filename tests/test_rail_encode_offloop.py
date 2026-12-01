"""The big answers are encoded in slices the event loop can breathe between
(claunch-tu9ba).

The stall sampler put ``_dumps -> iterencode`` at 4.98 s and 2.83 s as the
innermost frames under ``h_mesh_list`` and ``h_cflow2_rail``. Moving that to
a worker thread does not help on a GIL build: the C encoder holds the GIL for
the whole call, which is measured here rather than assumed
(``test_a_worker_encode_starves_other_threads``) -- 46-142 ms of starvation
across four runs, beat thread got 4-5 samples (claunch-5br7x; the older
single figure from claunch-tu9ba was 218 of 233 ms). The daemon runs a
free-threading build instead, where the same probe's worst wait was
1.2-4.7 ms with 105-134 samples, so that test skips there. What helps on a
GIL build is never holding it that long, so the answers are encoded in slices
with ``await asyncio.sleep(0)`` between them.

These tests pin four things and nothing more: the slices join to exactly the
bytes one ``_dumps`` produced, the loop runs between slices, the rail handler
still sends the answer it sent before, and no thread hop is added -- the
encode runs on the loop.

Scope: ``/api/cflow2/rail`` only. The ``/api/mesh`` half of this round was
retired when master replaced that answer with ``_mesh_index_answer`` (stored
values + ETag, claunch-wj2xp); this branch keeps master's handler untouched.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time

import pytest

from claude_launcher.daemon import api as api_mod
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

from test_api_wire import BEARER, _register_py_harness, _serve


#: The starvation ``test_a_worker_encode_starves_other_threads`` pins is a
#: GIL-build fact. On a free-threading build the same worker encode lets the
#: other thread run (1.2-4.7 ms worst wait, 105-134 beat samples, measured in
#: claunch-5br7x), so the assertion would fail there and the test is skipped.
#: ``sys._is_gil_enabled`` is absent before 3.13, and an interpreter without
#: it is a GIL build -- the fallback reads True so collection cannot break.
_GIL_ENABLED = getattr(sys, "_is_gil_enabled", lambda: True)()


#: A payload with the two shapes the answers carry: Korean text, and a lone
#: surrogate (a filename decoded with surrogateescape), which forces
#: ``_dumps``' escaped fallback.
_PAYLOAD = {
    "task": "세션 목록",
    "path": "bad\udcff",
    "rows": {f"s{i}": {"n": i, "title": "큰 응답"} for i in range(25)},
}


async def _joined(mapping, per_slice=api_mod.ENCODE_SLICE):
    parts = [p async for p in api_mod._mapping_pieces(mapping, per_slice=per_slice)]
    return ", ".join(part for part in parts if part)


def test_the_slices_join_to_the_bytes_dumps_would_produce():
    """Byte identity, including the surrogate fallback: the joined pieces of a
    sliced encode are the inner text of ``_dumps`` of the whole mapping."""

    async def run():
        for per_slice in (1, 3, 200):
            for mapping in (
                {f"s{i}": {"n": i, "title": "큰 응답"} for i in range(25)},
                {"only": {"x": 1}},
                {},
            ):
                got = await _joined(mapping, per_slice)
                assert got == api_mod._dumps(mapping)[1:-1]
        with_surrogate = {"path": "bad\udcff"}
        assert await _joined(with_surrogate) == (
            api_mod._dumps(with_surrogate)[1:-1]
        )

    asyncio.run(run())


def test_the_rail_answer_is_the_bytes_json_response_would_send():
    """The assembled answer -- rows sliced, the keys beside them not -- is
    exactly ``_dumps(body)``."""

    async def run():
        body = {
            "rows": {f"s{i}": {"n": i, "title": "큰 응답"} for i in range(450)},
            "now": 1796036886.1487753,
        }
        assert await api_mod._sliced_rail_answer(body) == api_mod._dumps(body)
        body["next_cursor"] = "1796036886.1/s7458-i"
        body["partial"] = True
        assert await api_mod._sliced_rail_answer(body) == api_mod._dumps(body)
        assert await api_mod._sliced_rail_answer({"rows": {}, "now": 1.0}) == (
            api_mod._dumps({"rows": {}, "now": 1.0})
        )

    asyncio.run(run())


def test_the_loop_runs_between_slices(monkeypatch):
    """The point of slicing: other connections get the loop while the answer
    is being encoded. A heartbeat counts the turns it got."""
    monkeypatch.setattr(api_mod, "ENCODE_SLICE", 5)
    mapping = {f"s{i}": {"n": i, "title": "큰 응답"} for i in range(200)}

    async def run():
        ticks = 0
        stop = False

        async def heartbeat():
            nonlocal ticks
            while not stop:
                await asyncio.sleep(0)
                ticks += 1

        beat = asyncio.ensure_future(heartbeat())
        await asyncio.sleep(0)
        inner = await _joined(mapping, per_slice=5)
        stop = True
        await asyncio.sleep(0)
        beat.cancel()
        assert inner == api_mod._dumps(mapping)[1:-1]
        assert ticks >= 40, (
            f"the loop only ran {ticks} times while 40 slices were encoded"
        )

    asyncio.run(run())


@pytest.mark.skipif(
    not _GIL_ENABLED,
    reason=(
        "GIL-build measurement: on a free-threading build a worker encode "
        "does not starve another thread (1.2-4.7 ms worst wait, 105-134 "
        "samples against 46-142 ms and 4-5 here; claunch-5br7x)"
    ),
)
def test_a_worker_encode_starves_other_threads():
    """A GIL-build fact, and only pinning that build: the C encoder holds the
    GIL for the whole call, so a worker ``json.dumps`` starves another thread
    -- 46-142 ms of worst wait across four runs, with the counting thread
    getting only 4-5 samples. On the free-threading build the daemon runs,
    the same probe measured 1.2-4.7 ms and 105-134 samples, so there a worker
    encode lets the counter run and this test skips instead of failing. The
    sample count is the stable indicator across runs; the worst wait varies
    several-fold, and a counting thread stands in for the loop -- if a worker
    ``json.dumps`` let it run, the gap would be small."""
    row = {"n": 0, "title": "큰 응답의 JSON 인코딩", "tags": ["a", "b"]}
    rows = {f"s{i}": {**row, "n": i} for i in range(120000)}
    body = {"rows": rows, "now": 1.0}

    gaps = []
    state = {"stop": False}

    def counter():
        last = time.perf_counter()
        while not state["stop"]:
            now = time.perf_counter()
            gaps.append(now - last)
            last = now
            time.sleep(0)

    watcher = threading.Thread(target=counter, daemon=True)
    watcher.start()
    time.sleep(0.05)
    encoded = {}
    worker = threading.Thread(
        target=lambda: encoded.update(text=json.dumps(body, ensure_ascii=False))
    )
    worker.start()
    worker.join()
    time.sleep(0.02)
    state["stop"] = True
    watcher.join(2)

    assert encoded["text"]
    # Not a timing assertion about this machine's speed: the counter's worst
    # gap covers most of the encode, which is what a GIL-holding C call does.
    assert max(gaps) > 0.005, (
        "a worker json.dumps did not starve the other thread; the GIL "
        "behaviour this change is built on no longer holds"
    )


def test_the_rail_answer_is_encoded_on_the_loop_and_no_other_thread(
    home, tmp_path, monkeypatch
):
    """No thread hop for the encode (claunch-tu9ba): every ``_dumps`` a rail
    request makes runs on the loop thread. The sliced helper is driven from
    the handler coroutine; a second thread here would be the double hop this
    change exists to avoid."""
    _register_py_harness()
    seen = []
    real_dumps = api_mod._dumps

    def recording_dumps(value):
        seen.append(threading.get_ident())
        return real_dumps(value)

    monkeypatch.setattr(api_mod, "_dumps", recording_dumps)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            resp = await client.get("/api/cflow2/rail?include=all", headers=BEARER)
            assert resp.status == 200, await resp.text()
            loop_thread = threading.get_ident()
            assert seen, "the rail answer made no encode at all"
            assert set(seen) == {loop_thread}, seen
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_rail_answer_still_carries_what_it_carried(home, tmp_path):
    """The handler answers as before: ``rows`` and ``now``, with ``rows`` the
    dict the page walks (rows exist only for sessions driving a v2 run; these
    drive none, so the shape is what is pinned, not the membership)."""
    _register_py_harness()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mm = MeshManager(mgr, root=tmp_path / "mesh")
        client = await _serve(mgr, mm)
        try:
            mm.create("team")
            for name in ("lead", "dev"):
                mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
                await mm.join("team", name)

            resp = await client.get("/api/cflow2/rail?include=all", headers=BEARER)
            assert resp.status == 200, await resp.text()
            rail = await resp.json()
            assert "rows" in rail and "now" in rail
            # Rows exist only for sessions driving a v2 run; these drive none,
            # so the shape is what is pinned here, not the membership.
            assert isinstance(rail["rows"], dict)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())
