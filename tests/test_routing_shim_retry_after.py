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


# --------------------------------------------------------------------------- #
# a dynamic route shim reads the provider its route resolves to
# (review of d5533e2ae: the route token was looked up as a provider name)
# --------------------------------------------------------------------------- #
def _route_answer(upstream: _Upstream, entry: dict, route_for) -> "tuple":
    """``(status, headers)`` through a route shim whose provider ``od`` points
    at ``upstream``; ``route_for()`` names the route once ``od`` is written."""

    async def go():
        server = TestServer(upstream.app)
        await server.start_server()
        try:
            base = str(server.make_url("/"))
            endpoints = ({"openai": base + "v1"}
                         if entry.get("anthropic_translation")
                         else {"anthropic": base})
            _write({**entry, "endpoints": endpoints})
            shim = routing_shim.build_app("http://unused.invalid/", {},
                                          "fp-test", route=route_for())
            async with TestClient(TestServer(shim)) as client:
                resp = await client.post("/v1/messages", json={
                    "model": "m", "max_tokens": 1,
                    "messages": [{"role": "user", "content": "hi"}]})
                await resp.read()
                return resp.status, resp.headers
        finally:
            await server.close()

    return asyncio.run(go())


def _provider_route() -> str:
    return "provider:od"


def _profile_route() -> str:
    from claude_launcher.profile import create as create_profile

    prof = create_profile("retry-seat")
    store.set_profile_field(prof.name, "provider", "od")
    return f"profile:{prof.name}"


ROUTES = [pytest.param(_provider_route, id="provider-route"),
          pytest.param(_profile_route, id="profile-route")]


@pytest.mark.parametrize("entry", PATHS)
@pytest.mark.parametrize("route_for", ROUTES)
def test_a_route_shim_reads_its_providers_seconds(home, entry, route_for):
    status, headers = _route_answer(
        _Upstream(529), {**entry, "overloaded_retry_after": 3}, route_for)
    assert status == 529
    assert headers.get("retry-after") == "3"


@pytest.mark.parametrize("route_for", ROUTES)
def test_a_route_shim_turns_it_off_with_zero(home, route_for):
    status, headers = _route_answer(
        _Upstream(529), {**PLAIN, "overloaded_retry_after": 0}, route_for)
    assert status == 529
    assert "retry-after" not in headers


def test_the_reader_resolves_a_route_like_the_other_route_readers(home):
    _write({**PLAIN, "overloaded_retry_after": 0})
    assert routing.overloaded_retry_after(None, route="provider:od") == 0
    assert routing.overloaded_retry_after("od") == 0
    with pytest.raises(routing.RoutingError):
        routing.overloaded_retry_after(None, route="provider:missing")


def test_an_unknown_route_is_logged_once_and_read_as_the_default(home, capsys):
    """``_split_route`` raises for a provider or profile that is gone; the
    shim keeps the request-header error policy: one log line, the default."""
    app = routing_shim.build_app("http://unused.invalid/", {}, "fp-test",
                                 route="provider:missing")
    first = routing_shim._overloaded_retry_after(app, 529, {})
    second = routing_shim._overloaded_retry_after(app, 529, {})
    assert first == second == str(routing.DEFAULT_OVERLOADED_RETRY_AFTER)
    err = capsys.readouterr().err
    assert err.count("overloaded_retry_after config error") == 1
    assert "missing" in err
