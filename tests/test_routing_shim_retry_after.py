"""The shim adds ``Retry-After`` to an upstream 529 that came without one.

claunch-awd75: open-design answers a busy backend with 529
``overloaded_error`` and no ``Retry-After``. The shim (in-process, in front of
a fake upstream) adds ``providers.<name>.overloaded_retry_after`` seconds, on
both the pass-through path and the OpenAI-translation path, and leaves an
upstream's own header and every other status alone.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import routing, routing_shim, store

OVERLOADED = {"type": "error", "error": {
    "type": "overloaded_error",
    "message": "The service is temporarily busy. Please retry later."}}

PLAIN = {"endpoints": {"anthropic": "https://amr-link.example/"}}
TRANSLATING = {
    "endpoints": {"openai": "https://api.example/provider/v1"},
    "models": {"default": "m"},
    "anthropic_translation": "openai",
}


class _Upstream:
    """Answers every request with the status and headers the test set."""

    def __init__(self, status: int, headers: dict | None = None):
        self.status = status
        self.headers = headers or {}
        self.app = web.Application()
        self.app.router.add_route("*", "/{tail:.*}", self._handle)

    async def _handle(self, request: web.Request):
        await request.read()
        if self.status >= 400:
            return web.json_response(OVERLOADED, status=self.status,
                                     headers=self.headers)
        return web.json_response({
            "id": "c1", "model": "m",
            "choices": [{"finish_reason": "stop",
                         "message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }, headers=self.headers)


def _write(entry: dict) -> None:
    store.update(lambda doc: doc.setdefault("providers", {}).update(
        {"od": dict(entry)}))


def _answer(upstream: _Upstream, provider: "str | None" = "od", *,
            stream: bool = False):
    """``(status, headers)`` of one Messages request through the shim."""

    async def go():
        server = TestServer(upstream.app)
        await server.start_server()
        try:
            shim = routing_shim.build_app(str(server.make_url("/v1")), {},
                                          "fp-test", provider=provider)
            async with TestClient(TestServer(shim)) as client:
                resp = await client.post("/v1/messages", json={
                    "model": "m", "max_tokens": 1, "stream": stream,
                    "messages": [{"role": "user", "content": "hi"}]})
                await resp.read()
                return resp.status, resp.headers
        finally:
            await server.close()

    return asyncio.run(go())


PATHS = [pytest.param(PLAIN, id="passthrough"),
         pytest.param(TRANSLATING, id="translated")]


@pytest.mark.parametrize("entry", PATHS)
def test_a_529_without_retry_after_gets_the_default(home, entry):
    _write(entry)
    status, headers = _answer(_Upstream(529))
    assert status == 529
    assert headers.get("retry-after") == str(routing.DEFAULT_OVERLOADED_RETRY_AFTER)


@pytest.mark.parametrize("entry", PATHS)
def test_an_upstream_retry_after_is_kept(home, entry):
    _write(entry)
    status, headers = _answer(_Upstream(529, {"Retry-After": "42"}))
    assert status == 529
    assert headers.getall("retry-after") == ["42"]


@pytest.mark.parametrize("entry", PATHS)
@pytest.mark.parametrize("code", [200, 429, 500, 503])
def test_other_statuses_get_no_retry_after(home, entry, code):
    _write(entry)
    status, headers = _answer(_Upstream(code))
    assert status == code
    assert "retry-after" not in headers


@pytest.mark.parametrize("entry", PATHS)
def test_the_provider_sets_the_seconds_and_zero_turns_it_off(home, entry):
    _write({**entry, "overloaded_retry_after": 3})
    assert _answer(_Upstream(529))[1].get("retry-after") == "3"
    _write({**entry, "overloaded_retry_after": 0})
    assert "retry-after" not in _answer(_Upstream(529))[1]


def test_a_streamed_request_gets_it_too(home):
    _write(PLAIN)
    status, headers = _answer(_Upstream(529), stream=True)
    assert status == 529
    assert headers.get("retry-after") == str(routing.DEFAULT_OVERLOADED_RETRY_AFTER)


def test_a_shim_without_a_provider_uses_the_default(home):
    status, headers = _answer(_Upstream(529), provider=None)
    assert status == 529
    assert headers.get("retry-after") == str(routing.DEFAULT_OVERLOADED_RETRY_AFTER)


def test_a_malformed_value_keeps_serving_with_the_default(home, capsys):
    _write({**PLAIN, "overloaded_retry_after": "soon"})
    status, headers = _answer(_Upstream(529))
    assert status == 529
    assert headers.get("retry-after") == str(routing.DEFAULT_OVERLOADED_RETRY_AFTER)
    assert "overloaded_retry_after config error" in capsys.readouterr().err


def test_the_first_header_less_529_logs_its_headers_once(home, capsys):
    _write(PLAIN)
    upstream = _Upstream(529, {"X-Request-Id": "r1", "Set-Cookie": "sid=secret"})

    async def go():
        server = TestServer(upstream.app)
        await server.start_server()
        try:
            shim = routing_shim.build_app(str(server.make_url("/v1")), {},
                                          "fp-test", provider="od")
            async with TestClient(TestServer(shim)) as client:
                for _ in range(2):
                    resp = await client.post("/v1/messages", json={"model": "m"})
                    await resp.read()
        finally:
            await server.close()

    asyncio.run(go())
    err = capsys.readouterr().err
    assert err.count("upstream 529 without retry-after") == 1
    assert "r1" in err and "secret" not in err


@pytest.mark.parametrize("value", [-1, 1.5, True, "10"])
def test_the_reader_refuses_a_malformed_value(home, value):
    _write({**PLAIN, "overloaded_retry_after": value})
    with pytest.raises(routing.RoutingError):
        routing.overloaded_retry_after("od")


def test_the_reader_defaults_when_absent(home):
    _write(PLAIN)
    assert routing.overloaded_retry_after("od") == routing.DEFAULT_OVERLOADED_RETRY_AFTER
    assert routing.overloaded_retry_after(None) == routing.DEFAULT_OVERLOADED_RETRY_AFTER
    assert routing.overloaded_retry_after("missing") == \
        routing.DEFAULT_OVERLOADED_RETRY_AFTER


def test_the_install_form_rejects_a_malformed_value(home):
    from claude_launcher import provider_install

    problems = provider_install.validate("od", {
        **PLAIN, "models": {"default": "m"}, "overloaded_retry_after": -5})
    assert any("overloaded_retry_after" in p for p in problems)
    assert json.dumps(problems)  # plain strings
