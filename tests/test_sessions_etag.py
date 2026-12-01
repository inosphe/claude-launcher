"""The session list carries a collection version, and answers 304 for it.

claunch-4kysk, contract rev 2/rev 3: the version of ``/api/sessions`` is the
hash of the answer's own bytes, computed once when the answer is built and
kept beside it (``shared_reads.ETAG_READS``). A poller sends it back as
``If-None-Match`` and, when nothing changed, is answered with a 304 and no
body. A delta answer carries the version of the full answer it was cut from.

The properties this file holds: the hash is the answer's bytes (so the same
state hashes the same, a changed one does not, and nothing counts change
points); a read outside ``ETAG_READS`` gets no ETag; the handler answers 304
on a match and 200 otherwise; the delta carries the full answer's ETag.
"""

from __future__ import annotations

import hashlib

from aiohttp import web

from claude_launcher.daemon import api as api_mod
from claude_launcher.daemon import shared_reads


def _etag_of(body: bytes) -> str:
    return '"%s"' % hashlib.blake2b(body, digest_size=16).hexdigest()


def test_the_version_is_the_hash_of_the_answer_bytes():
    first = shared_reads._capture(api_mod.json_response({"rows": [1, 2]}), 0, 0.0,
                                  etag=True)
    again = shared_reads._capture(api_mod.json_response({"rows": [1, 2]}), 1, 1.0,
                                  etag=True)
    other = shared_reads._capture(api_mod.json_response({"rows": [1, 3]}), 2, 2.0,
                                  etag=True)
    assert dict(first.headers)["ETag"] == _etag_of(first.body)
    # The same state hashes the same, however many times it is built.
    assert dict(again.headers)["ETag"] == dict(first.headers)["ETag"]
    assert dict(other.headers)["ETag"] != dict(first.headers)["ETag"]


def test_a_read_outside_etag_reads_carries_no_version():
    stored = shared_reads._capture(api_mod.json_response({"ok": True}), 0, 0.0)
    assert "ETag" not in dict(stored.headers)


class _Request:
    """Enough of a request for the handler: headers and ``read_args``."""

    def __init__(self, if_none_match: str | None = None) -> None:
        self.headers = {}
        if if_none_match is not None:
            self.headers["If-None-Match"] = if_none_match

    def get(self, key, default=None):
        return default


def _answer(monkeypatch, *, etag='"abc"', rows=None):
    async def fake_list(request):
        response = web.Response(text='{"sessions": []}', content_type="application/json")
        if etag:
            response.headers["ETag"] = etag
        if rows is not None:
            response["rail_rows"] = rows
        return response

    monkeypatch.setattr(api_mod, "_sessions_list", fake_list)
    return fake_list


def test_the_handler_answers_304_when_the_version_matches(monkeypatch):
    _answer(monkeypatch)

    import asyncio

    async def run():
        matched = await api_mod.h_sessions_list(_Request('"abc"'))
        fresh = await api_mod.h_sessions_list(_Request('"other"'))
        plain = await api_mod.h_sessions_list(_Request())
        return matched, fresh, plain

    matched, fresh, plain = asyncio.run(run())
    assert matched.status == 304
    assert matched.headers.get("ETag") == '"abc"'
    assert not matched.body
    assert fresh.status == 200
    assert fresh.headers.get("ETag") == '"abc"'
    assert plain.status == 200
    assert plain.headers.get("ETag") == '"abc"'


def test_a_delta_carries_the_full_answer_version(monkeypatch):
    rows = {"names": ["s1"], "digests": ["d1"], "texts": ['{"name": "s1"}'],
            "head": {"names": ["s1"]}}
    _answer(monkeypatch, rows=rows)

    import asyncio

    class _DeltaRequest(_Request):
        def __init__(self):
            super().__init__()
            self._args = {"rows": {"s1": "old"}}

        def get(self, key, default=None):
            return self._args if key == "read_args" else default

    async def run():
        return await api_mod.h_sessions_list(_DeltaRequest())

    delta = asyncio.run(run())
    assert delta.status == 200
    assert delta.headers.get("ETag") == '"abc"'


def test_a_read_without_a_version_is_served_as_before(monkeypatch):
    _answer(monkeypatch, etag=None)

    import asyncio

    async def run():
        return await api_mod.h_sessions_list(_Request('"abc"'))

    response = asyncio.run(run())
    assert response.status == 200
    assert response.headers.get("ETag") is None


def test_a_published_answer_carries_the_version_of_its_own_bytes():
    """The builder's answer is served instead of the route's own, so it must
    carry what the request path would put on it.

    claunch-j5agx review: ``publish`` captured the bytes without an ``ETag``,
    so on the live daemon the warmed rail answer came back
    ``X-Claunch-Shared-Read: served`` with no version at all -- a poller's
    ``If-None-Match`` could never match and a mutation had no version to
    report.
    """
    reads = shared_reads.SharedReads(max_age=4.0)
    key = ("sessions", "/api/sessions", (("state", "current"), ("view", "rail")))
    published = reads.publish("sessions", key,
                              api_mod.json_response({"sessions": []}))
    assert published is not None
    assert reads.stored_etag(key) == _etag_of(published.body)

    # A name outside ETAG_READS is still published without one.
    other = reads.publish("counted", ("counted", "/api/_test/counted", ()),
                          api_mod.json_response({"ok": True}))
    assert other is not None
    assert reads.stored_etag(("counted", "/api/_test/counted", ())) is None
