"""Backoff retry of the daemon's OpenAI-protocol calls (daemon/llm_retry.py, claunch-ldru5)."""

from __future__ import annotations

import asyncio
import json

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from claude_launcher import store
from claude_launcher.daemon import briefing, llm_retry, observer

CFG = {"llm_retries": 5, "llm_retry_initial": 2.0, "llm_retry_cap": 30.0}


def _run(coro):
    return asyncio.run(coro)


def test_delay_doubles_and_is_capped():
    assert [llm_retry.delay_before(n, None, CFG) for n in range(1, 7)] == [2, 4, 8, 16, 30, 30]


def test_retry_after_wins_when_longer_and_is_capped():
    assert llm_retry.delay_before(1, 10.0, CFG) == 10.0
    assert llm_retry.delay_before(3, 1.0, CFG) == 8.0
    assert llm_retry.delay_before(1, 900.0, CFG) == 30.0


@pytest.mark.parametrize("raw, want", [("7", 7.0), (" 2.5 ", 2.5), ("-1", None),
                                       ("Wed, 21 Oct 2026 07:28:00 GMT", None), (None, None)])
def test_retry_after_parse(raw, want):
    assert llm_retry.parse_retry_after(raw) == want


def test_status_set():
    assert all(llm_retry.status_retryable(c) for c in (429, 500, 502, 503, 504, 529))
    assert not any(llm_retry.status_retryable(c) for c in (400, 401, 403, 404, 408))


def test_run_retries_five_times_then_raises_the_last_error():
    waits, calls = [], []

    async def sleep(seconds):
        waits.append(seconds)

    async def attempt():
        calls.append(1)
        raise llm_retry.Retryable(ValueError(f"boom {len(calls)}"))

    with pytest.raises(ValueError, match="boom 6"):
        _run(llm_retry.run(attempt, label="t", cfg=CFG, sleep=sleep))
    assert len(calls) == 6
    assert waits == [2, 4, 8, 16, 30]


def test_run_stops_at_the_first_success():
    calls = []

    async def sleep(_):
        pass

    async def attempt():
        calls.append(1)
        if len(calls) < 3:
            raise llm_retry.Retryable(ValueError("busy"))
        return "ok"

    assert _run(llm_retry.run(attempt, label="t", cfg=CFG, sleep=sleep)) == "ok"
    assert len(calls) == 3


def test_zero_retries_turns_it_off():
    calls = []

    async def attempt():
        calls.append(1)
        raise llm_retry.Retryable(ValueError("busy"))

    with pytest.raises(ValueError):
        _run(llm_retry.run(attempt, label="t", cfg={**CFG, "llm_retries": 0}))
    assert len(calls) == 1


def test_other_errors_are_not_retried():
    calls = []

    async def attempt():
        calls.append(1)
        raise KeyError("x")

    with pytest.raises(KeyError):
        _run(llm_retry.run(attempt, label="t", cfg=CFG))
    assert len(calls) == 1


@pytest.fixture
def fast_retry():
    store.set_daemon_field("llm_retry_initial", 0.0)
    store.set_daemon_field("llm_retry_cap", 0.0)


def _llm_cfg(server):
    return {"endpoint": str(server.make_url("/chat/completions")), "model": "m",
            "api_key": "k", "provider": "", "max_tokens": 16, "params": {}}


async def _serve(handler):
    app = web.Application()
    app.router.add_post("/chat/completions", handler)
    server = TestServer(app)
    await server.start_server()
    return server


def _ok(content):
    return web.json_response({"choices": [{"message": {"content": content},
                                           "finish_reason": "stop"}]})


@pytest.mark.parametrize("status", [429, 500, 503, 529])
def test_briefing_call_retries_a_busy_endpoint_until_it_answers(fast_retry, status):
    seen = []

    async def scenario():
        async def chat(request):
            seen.append(1)
            if len(seen) < 4:
                return web.json_response({"error": "busy"}, status=status,
                                         headers={"Retry-After": "0"})
            return _ok("hello")

        server = await _serve(chat)
        try:
            return await briefing.call_llm(_llm_cfg(server), "hi")
        finally:
            await server.close()

    assert _run(scenario()).text == "hello"
    assert len(seen) == 4


def test_briefing_call_gives_up_after_five_retries(fast_retry):
    seen = []

    async def scenario():
        async def chat(request):
            seen.append(1)
            return web.json_response({"error": "busy"}, status=529)

        server = await _serve(chat)
        try:
            await briefing.call_llm(_llm_cfg(server), "hi")
        finally:
            await server.close()

    with pytest.raises(briefing.BriefingError, match="answered 529"):
        _run(scenario())
    assert len(seen) == 6


def test_briefing_call_does_not_retry_a_client_error(fast_retry):
    seen = []

    async def scenario():
        async def chat(request):
            seen.append(1)
            return web.json_response({"error": "bad key"}, status=401)

        server = await _serve(chat)
        try:
            await briefing.call_llm(_llm_cfg(server), "hi")
        finally:
            await server.close()

    with pytest.raises(briefing.BriefingError, match="answered 401"):
        _run(scenario())
    assert seen == [1]


def test_briefing_call_does_not_retry_a_timeout(fast_retry):
    seen = []

    async def scenario():
        async def chat(request):
            seen.append(1)
            await asyncio.sleep(5)
            return _ok("late")

        server = await _serve(chat)
        try:
            await briefing.call_llm(_llm_cfg(server), "hi", timeout=0.2)
        finally:
            await server.close()

    with pytest.raises(briefing.BriefingError, match="timed out"):
        _run(scenario())
    assert seen == [1]


def test_briefing_retries_are_each_metered(fast_retry):
    from claude_launcher.daemon import llm_usage

    seen = []

    async def scenario():
        async def chat(request):
            seen.append(1)
            if len(seen) == 1:
                return web.json_response({}, status=529)
            return _ok("fine")

        server = await _serve(chat)
        try:
            await briefing.call_llm(_llm_cfg(server), "hi")
        finally:
            await server.close()

    _run(scenario())
    lines = [json.loads(x) for f in llm_usage.ledger_dir().glob("*.jsonl")
             for x in f.read_text(encoding="utf-8").splitlines() if x]
    assert [(r["feature"], r["ok"]) for r in lines] == [("briefing", False), ("briefing", True)]


def test_observer_call_retries_a_busy_endpoint(fast_retry):
    seen = []
    answer = json.dumps({"events": [], "summary": "s"})

    async def scenario():
        async def chat(request):
            seen.append(1)
            if len(seen) < 3:
                return web.json_response({}, status=529)
            return _ok(answer)

        server = await _serve(chat)
        try:
            return await observer.complete(
                {"endpoint": str(server.make_url("/chat/completions")), "model": "m",
                 "api_key": "k", "provider": ""}, [])
        finally:
            await server.close()

    result, _usage = _run(scenario())
    assert result["summary"] == "s"
    assert len(seen) == 3


def test_observer_call_gives_up_after_five_retries(fast_retry):
    seen = []

    async def scenario():
        async def chat(request):
            seen.append(1)
            return web.json_response({}, status=503)

        server = await _serve(chat)
        try:
            await observer.complete(
                {"endpoint": str(server.make_url("/chat/completions")), "model": "m",
                 "api_key": "k", "provider": ""}, [])
        finally:
            await server.close()

    with pytest.raises(ValueError, match="HTTP 503"):
        _run(scenario())
    assert len(seen) == 6


def _ledger_rows():
    from claude_launcher.daemon import llm_usage

    return [json.loads(x) for f in llm_usage.ledger_dir().glob("*.jsonl")
            for x in f.read_text(encoding="utf-8").splitlines() if x]


def _observer_cfg(server):
    return {"endpoint": str(server.make_url("/chat/completions")), "model": "m",
            "api_key": "k", "provider": ""}


def test_observer_retries_are_each_metered(fast_retry):
    seen = []
    answer = json.dumps({"events": [], "summary": "s"})

    async def scenario():
        async def chat(request):
            seen.append(1)
            if len(seen) == 1:
                return web.json_response({}, status=529)
            return _ok(answer)

        server = await _serve(chat)
        try:
            await observer.complete(_observer_cfg(server), [])
        finally:
            await server.close()

    _run(scenario())
    assert [(r["feature"], r["ok"]) for r in _ledger_rows()] == [("observer", False), ("observer", True)]


def test_observer_connection_failures_are_each_metered_once(fast_retry):
    async def scenario():
        async def chat(request):
            return _ok("unused")

        server = await _serve(chat)
        cfg = _observer_cfg(server)
        await server.close()  # nothing listens any more: every attempt is refused
        await observer.complete(cfg, [])

    with pytest.raises(ValueError, match="연결 또는 응답 형식 오류"):
        _run(scenario())
    rows = _ledger_rows()
    assert len(rows) == 6 and not any(r["ok"] for r in rows)


def test_observer_does_not_retry_a_timeout(fast_retry, monkeypatch):
    seen = []
    real = aiohttp.ClientTimeout
    monkeypatch.setattr(observer.aiohttp, "ClientTimeout", lambda total: real(total=0.2))

    async def scenario():
        async def chat(request):
            seen.append(1)
            await asyncio.sleep(5)
            return _ok("late")

        server = await _serve(chat)
        try:
            await observer.complete(_observer_cfg(server), [])
        finally:
            await server.close()

    with pytest.raises(ValueError, match="연결 또는 응답 형식 오류"):
        _run(scenario())
    assert seen == [1]
    assert [r["ok"] for r in _ledger_rows()] == [False]


def test_observer_does_not_retry_a_non_json_200(fast_retry):
    seen = []

    async def scenario():
        async def chat(request):
            seen.append(1)
            return web.Response(text="<html>gateway</html>", content_type="text/html")

        server = await _serve(chat)
        try:
            await observer.complete(_observer_cfg(server), [])
        finally:
            await server.close()

    with pytest.raises(ValueError, match="연결 또는 응답 형식 오류"):
        _run(scenario())
    assert seen == [1]
    assert [r["ok"] for r in _ledger_rows()] == [False]
