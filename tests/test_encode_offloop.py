"""The hot answers are encoded on a worker thread (claunch-ay0vd).

What is pinned here is what can be checked on any interpreter: the encode
happens on a thread that is not the loop's, the bytes and headers are the ones
the route wrote before, and each converted route still answers what it
answered. How much the hop buys depends on the interpreter and is measured
rather than asserted -- the daemon runs a free-threading build, where a worker
encode of 12 MB left the other thread's worst sleep at 1.2 ms; on a GIL build
the same probe measured 51.9 ms, which is why ``claunch-tu9ba`` moved the rail
answer to cooperative slices instead (`$CLAUNCH_SCRATCH/ay0vd_gil_probe.py`).
"""

from __future__ import annotations

import asyncio
import json
import threading

from aiohttp import web

from claude_launcher.daemon import api as api_mod


def _run(coro):
    return asyncio.run(coro)


_PAYLOAD = {
    "task": "세션 상세",
    "rows": {f"s{i}": {"title": "관측 화면", "n": i} for i in range(40)},
}


def test_the_bytes_are_the_ones_json_response_wrote():
    """The daemon's own encoder: same body, same content type, same gzip rule."""

    async def run():
        offloop = await api_mod.json_response_offloop(_PAYLOAD)
        onloop = api_mod.json_response(_PAYLOAD)
        assert offloop.body == onloop.body
        assert offloop.content_type == onloop.content_type
        assert offloop.status == onloop.status
        # Both are past the compression threshold, so both enable it.
        assert offloop.headers.get("Content-Encoding") == onloop.headers.get("Content-Encoding")
        small = {"ok": True}
        assert (await api_mod.json_response_offloop(small)).body == \
            api_mod.json_response(small).body
    _run(run())


def test_a_route_that_used_web_json_response_keeps_its_bytes():
    """``dumps=json.dumps, compress=False`` is aiohttp's answer, not ours.

    Routes converted from ``web.json_response`` must not gain gzip or UTF-8
    encoding in this change: only where the encode runs moves.
    """

    async def run():
        ours = await api_mod.json_response_offloop(
            _PAYLOAD, dumps=json.dumps, compress=False)
        theirs = web.json_response(_PAYLOAD)
        assert ours.body == theirs.body
        assert ours.content_type == theirs.content_type
        assert "Content-Encoding" not in ours.headers
    _run(run())


def test_the_encode_runs_on_a_worker_thread():
    """The frame that stalls is the encoder, so it must not be the loop's."""
    seen = {}

    def probe(payload):
        seen["thread"] = threading.get_ident()
        seen["is_loop"] = threading.current_thread() is threading.main_thread()
        return api_mod._dumps(payload)

    async def run():
        seen["loop"] = threading.get_ident()
        response = await api_mod.json_response_offloop(_PAYLOAD, dumps=probe)
        assert json.loads(response.body) == _PAYLOAD
    _run(run())
    assert seen["thread"] != seen["loop"]
    assert seen["is_loop"] is False


def test_a_failing_encoder_still_raises():
    """A payload the encoder cannot handle is the caller's error, not a hang."""
    class Boom(Exception):
        pass

    def explode(payload):
        raise Boom("nope")

    async def run():
        try:
            await api_mod.json_response_offloop(_PAYLOAD, dumps=explode)
        except Boom:
            return True
        return False
    assert _run(run()) is True
