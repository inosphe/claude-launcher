"""The slow-request log (claunch-lrt95.4): daemon/slow_requests.py and its setting.

S1 a request over the threshold writes one "slow request" line: method, path,
   the query's key names, status, start time, duration, loop/worker split
S2 a request under the threshold writes nothing
S3 no query value, Authorization token, cookie or body reaches the log
S4 repeats of one route within the window are counted and summarised once
S5 the pool share is counted per request when the pools are metered, and the
   line says "unmetered" (not zero) when they are not
S6 WebSockets/streams and the long-poll routes are not measured; the long-poll
   list is pinned and names only routes the daemon has
S7 a shared-reads prebuild calls the handler without the middleware
S9 a slow POST /mcp line names the JSON-RPC method, the tool and the session
   (claunch-lrt95.12): never the arguments; a batch names every message; a
   wait tool is marked [long]; long values are cut; a window summary lists
   the slowest tools; [long] comes from the one LONG_TOOLS list
S8 GET/PUT /api/slow-request-setting saves daemon.slow_request_log_s and
   applies it to the running middleware; 0 turns the log off; bad input is 400
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import types

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import mcp_forward, mcp_rpc, store
from claude_launcher import request_context as rc
from claude_launcher.daemon import executor_meter, mcp_endpoint, pools, shared_reads, slow_requests
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.mesh import MeshManager

TOKEN = "sekrit-token-value"
BEARER = {"Authorization": f"Bearer {TOKEN}"}
LOGGER = "claunch.daemon.slow_requests"


def _with_client(body, *, routes=(), threshold=None):
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, TOKEN, started_at=time.monotonic(), mesh=MeshManager(mgr))
        for method, path, handler in routes:
            app.router.add_route(method, path, handler)
        if threshold is not None:
            app["slow_requests"].threshold = threshold
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await body(client, app)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def _bare_client(body, *, routes, threshold=0.05):
    """Only the slow-request middleware, for what the full app cannot isolate."""

    async def run():
        app = web.Application(middlewares=[slow_requests.build_middleware()])
        app["slow_requests"] = slow_requests.SlowRequests(threshold)
        for method, path, handler in routes:
            app.router.add_route(method, path, handler)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await body(client)
        finally:
            await client.close()

    asyncio.run(run())


def _lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == LOGGER]


async def _sleepy(request):
    await asyncio.sleep(0.12)
    return web.json_response({"ok": True})


async def _quick(request):
    return web.json_response({"ok": True})


def test_slow_request_writes_one_line(home, caplog, monkeypatch):
    monkeypatch.setattr(executor_meter, "_METERS", {})

    async def body(client, app):
        before = time.time()
        resp = await client.get("/api/x-slow/abc?zeta=secret-value&alpha=1&alpha=2",
                                headers={**BEARER, "Cookie": "c=cookie-value"})
        assert resp.status == 200
        lines = _lines(caplog)
        assert len(lines) == 1, lines
        line = lines[0]
        assert line.startswith("slow request: GET /api/x-slow/abc?alpha,zeta 200 ")
        assert "started=" + time.strftime("%H:%M:", time.localtime(before)) in line
        assert " thread=unknown worker=unmetered " in line
        assert line.endswith(" shared=-")
        seconds = float(line.split(" 200 ")[1].split("s ")[0])
        assert seconds >= 0.1
        for secret in ("secret-value", TOKEN, "cookie-value", "Bearer"):
            assert secret not in line

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _with_client(body, routes=[("GET", "/api/x-slow/{id}", _sleepy)], threshold=0.05)


def test_normal_requests_write_nothing(home, caplog):
    async def body(client, app):
        for _ in range(3):
            resp = await client.get("/api/x-quick?token=abc", headers=BEARER)
            assert resp.status == 200
        resp = await client.get("/api/x-slow", headers=BEARER)  # under the 1 s default
        assert resp.status == 200
        assert _lines(caplog) == []

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        _with_client(body, routes=[("GET", "/api/x-quick", _quick),
                                   ("GET", "/api/x-slow", _sleepy)])


def test_a_refused_request_is_measured_without_its_credential(home, caplog):
    async def slow_refusal(request):
        await asyncio.sleep(0.12)
        raise web.HTTPForbidden()

    async def body(client, app):
        resp = await client.post("/api/x-refuse?key=v", headers=BEARER,
                                 data=b'{"password": "body-secret"}')
        assert resp.status == 403
        (line,) = _lines(caplog)
        assert line.startswith("slow request: POST /api/x-refuse?key 403 ")
        assert "body-secret" not in line and TOKEN not in line and "=v" not in line

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _with_client(body, routes=[("POST", "/api/x-refuse", slow_refusal)], threshold=0.05)


class _Log:
    def __init__(self):
        self.lines = []

    def warning(self, fmt, *args):
        self.lines.append(fmt % args)


def _observe(slow, seconds, path="/api/sessions/s1/meta"):
    slow.observe(method="GET", route="/api/sessions/{name}/meta", path=path, query="",
                 status=200, started_wall=time.time(), seconds=seconds, work=None,
                 metered=False, shared="")


def test_repeats_fold_into_one_summary_per_window():
    now = [100.0]
    log = _Log()
    slow = slow_requests.SlowRequests(1.0, window=60.0, clock=lambda: now[0], log=log)
    _observe(slow, 2.0)
    now[0] += 10
    _observe(slow, 5.5, path="/api/sessions/s2/meta")
    now[0] += 10
    _observe(slow, 3.0)
    _observe(slow, 0.5)  # under the threshold: not counted
    assert len(log.lines) == 1  # one line, two counted
    now[0] += 50  # past the window: the next slow one flushes, then logs afresh
    _observe(slow, 1.5)
    assert len(log.lines) == 3
    summary = log.lines[1]
    assert summary.startswith("slow requests: GET /api/sessions/{name}/meta 2 more in 60s")
    assert "max 5.500s (/api/sessions/s2/meta)" in summary and "total 8.500s" in summary
    assert log.lines[2].startswith("slow request: GET /api/sessions/s1/meta 200 1.500s")
    slow.flush_all()
    assert len(log.lines) == 3  # the fresh window counted nothing


def test_threshold_zero_is_off():
    log = _Log()
    slow = slow_requests.SlowRequests(0.0, log=log)
    _observe(slow, 30.0)
    assert not slow.enabled and log.lines == []


def test_pool_time_is_counted_per_request(home, caplog, monkeypatch):
    monkeypatch.delenv(executor_meter.ENV, raising=False)

    async def pooled(request):
        await asyncio.to_thread(time.sleep, 0.15)
        return web.json_response({})

    async def body(client, app):
        pools.install(asyncio.get_running_loop(), {})
        resp = await client.get("/api/x-pooled", headers=BEARER)
        assert resp.status == 200
        (line,) = _lines(caplog)
        assert " thread=worker worker=" in line
        worker = line.split(" worker=")[1].split("s/")[0]
        assert float(worker) >= 0.14
        assert "s/1 queue=" in line

    try:
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            _with_client(body, routes=[("GET", "/api/x-pooled", pooled)], threshold=0.05)
    finally:
        pools.shutdown()


def test_sessions_assemble_is_its_own_one_thread_metered_pool(monkeypatch):
    monkeypatch.delenv(executor_meter.ENV, raising=False)

    async def main():
        pools.install(asyncio.get_running_loop(), {})
        pool = pools.sessions_assemble()
        default = asyncio.get_running_loop()._default_executor
        work = executor_meter.RequestWork()
        token = executor_meter.REQUEST_WORK.set(work)
        try:
            await asyncio.get_running_loop().run_in_executor(pool, time.sleep, 0.02)
        finally:
            executor_meter.REQUEST_WORK.reset(token)
        return pool, default, work.totals()

    try:
        pool, default, (run_s, _queue_s, jobs) = asyncio.run(main())
    finally:
        pools.shutdown()
    assert pool is not default and pool._max_workers == 1
    assert pools.SESSIONS_ASSEMBLE in executor_meter.meters()
    assert jobs == 1 and run_s >= 0.015


def test_long_poll_routes_are_pinned_and_real(home):
    assert slow_requests.LONG_POLL_ROUTES == frozenset({
        "/api/window/acquire",
        "/api/window/await",
        "/api/sessions/{name}/wait",
        "/pool/lease",
    })

    async def body(client, app):
        canon = {getattr(r.resource, "canonical", None) for r in app.router.routes()}
        missing = slow_requests.LONG_POLL_ROUTES - canon
        # /pool/lease is the worker pool's own listener (daemon/worker_pool.py).
        assert missing <= {"/pool/lease"}, missing

    _with_client(body)


def test_streams_are_not_measured(caplog):
    async def ws(request):
        sock = web.WebSocketResponse()
        await sock.prepare(request)
        await asyncio.sleep(0.12)
        await sock.close()
        return sock

    async def stream(request):
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await asyncio.sleep(0.12)
        await resp.write(b"data: x\n\n")
        await resp.write_eof()
        return resp

    async def body(client):
        async with client.ws_connect("/x-ws") as sock:
            await sock.receive()
        resp = await client.get("/x-stream")
        assert resp.status == 200
        await resp.read()
        assert _lines(caplog) == []

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _bare_client(body, routes=[("GET", "/x-ws", ws), ("GET", "/x-stream", stream)])


def test_long_poll_route_is_skipped(caplog):
    async def body(client):
        assert (await client.get("/api/sessions/s1/wait")).status == 200
        assert _lines(caplog) == []
        assert (await client.get("/api/sessions/s1/other")).status == 200
        assert len(_lines(caplog)) == 1

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _bare_client(body, routes=[("GET", "/api/sessions/{name}/wait", _sleepy),
                                   ("GET", "/api/sessions/{name}/other", _sleepy)])


def test_shared_read_provenance_is_on_the_line(caplog):
    async def served(request):
        await asyncio.sleep(0.12)
        resp = web.json_response({})
        resp.headers[shared_reads.PROVENANCE_HEADER] = "computed"
        return resp

    async def body(client):
        await client.get("/api/x")

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _bare_client(body, routes=[("GET", "/api/x", served)])
    (line,) = _lines(caplog)
    assert line.endswith(" shared=computed")


def test_a_prebuild_does_not_pass_through_the_middleware(caplog):
    """The builder awaits the route handler with a _PrebuildRequest directly."""
    app = web.Application(middlewares=[slow_requests.build_middleware()])
    app["slow_requests"] = slow_requests.SlowRequests(0.01)
    seen = []

    async def handler(request):
        seen.append(type(request).__name__)
        await asyncio.sleep(0.05)
        return web.json_response({})

    owner = types.SimpleNamespace(
        _app=app, publish=lambda name, key, response: types.SimpleNamespace(body=b"{}"))
    target = types.SimpleNamespace(handler=handler)
    spec = types.SimpleNamespace(path="/api/sessions", query=(), name="sessions",
                                 key=lambda: ("sessions",))
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        body = asyncio.run(shared_reads.SharedReads._build_one(owner, target, spec))
    assert body == b"{}" and seen == ["_PrebuildRequest"]
    assert _lines(caplog) == []


URL = "/api/slow-request-setting"


def test_setting_get_put_applies_live(home, caplog):
    async def body(client, app):
        resp = await client.get(URL, headers=BEARER)
        assert resp.status == 200
        assert await resp.json() == {"log_s": 1.0, "default": 1.0, "running": 1.0,
                                     "summary_window_s": slow_requests.SUMMARY_WINDOW}
        resp = await client.put(URL, json={"log_s": 0.05}, headers=BEARER)
        assert resp.status == 200
        data = await resp.json()
        assert (data["log_s"], data["running"]) == (0.05, 0.05)
        assert (store.load().get("daemon") or {})["slow_request_log_s"] == 0.05
        await client.get("/api/x-slow", headers=BEARER)
        assert len(_lines(caplog)) == 1  # applied without a restart
        resp = await client.put(URL, json={"log_s": 0}, headers=BEARER)
        assert (await resp.json())["running"] == 0.0
        await client.get("/api/x-slow", headers=BEARER)
        assert len(_lines(caplog)) == 1  # off
        for bad in ('{"log_s": -1}', '{"log_s": true}', '{"log_s": "2"}', '{}',
                    '{"log_s": Infinity}'):
            resp = await client.put(URL, data=bad,
                                    headers={**BEARER, "Content-Type": "application/json"})
            assert resp.status == 400, bad
        assert (store.load().get("daemon") or {})["slow_request_log_s"] == 0.0

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _with_client(body, routes=[("GET", "/api/x-slow", _sleepy)])


def test_build_app_reads_the_saved_threshold(home):
    store.update(lambda doc: doc.setdefault("daemon", {}).update(slow_request_log_s=2.5))

    async def body(client, app):
        assert app["slow_requests"].threshold == 2.5

    _with_client(body)


# ---------------------------------------------------------------- S9: /mcp (claunch-lrt95.12)

MCP_KEY = "slow-note-key"


class _McpErrors(Exception):
    pass


def _mcp_tool(name, args):
    time.sleep(0.12)
    return {"ok": name}


def _mcp_server():
    names = ("whoami", "wait", "flow_report")
    return mcp_rpc.Server(
        name="test", tools=tuple({"name": n, "description": "", "inputSchema": {"type": "object"}}
                                 for n in names),
        dispatch=_mcp_tool, errors=(_McpErrors,), instructions="static")


def _mcp_headers(session="s-a", mcp_id=None):
    h = {mcp_endpoint.SESSION_HEADER: session,
         "Authorization": f"Bearer {mcp_forward.session_token(MCP_KEY, session)}"}
    if mcp_id:
        h[mcp_endpoint.MCP_SESSION_HEADER] = mcp_id
    return h


def _mcp_client(body, *, threshold=0.05, window=60.0):
    async def run():
        rc.set_mode(rc.DAEMON)
        try:
            app = web.Application(middlewares=[slow_requests.build_middleware()])
            app["token"] = MCP_KEY
            app["slow_requests"] = slow_requests.SlowRequests(threshold, window=window)
            endpoint = mcp_endpoint.Endpoint(
                MCP_KEY, server=_mcp_server, workers=4,
                session_source=lambda s: ({"CLAUNCH_SESSION": s}, "/w"))
            mcp_endpoint.install(app, endpoint)
            async with TestClient(TestServer(app)) as client:
                resp = await client.post(
                    "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                  "params": {"protocolVersion": "2025-06-18"}},
                    headers=_mcp_headers())
                mcp_id = resp.headers[mcp_endpoint.MCP_SESSION_HEADER]
                await body(client, mcp_id, app)
        finally:
            rc.set_mode(rc.PROCESS)

    asyncio.run(run())


def _tool_call(name, msg_id=2, arguments=None):
    return {"jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}}}


def _mcp_lines(caplog):
    return [l for l in _lines(caplog) if " /mcp " in l]


def test_a_slow_mcp_tool_call_names_the_tool_and_session_not_the_arguments(caplog):
    async def body(client, mcp_id, app):
        resp = await client.post(
            "/mcp", json=_tool_call("whoami", arguments={"secret": "argument-value"}),
            headers=_mcp_headers(mcp_id=mcp_id))
        assert resp.status == 200
        (line,) = _mcp_lines(caplog)
        assert line.startswith("slow request: POST /mcp 200 ")
        assert line.endswith(" mcp=tools/call:whoami session=s-a")
        for leaked in ("argument-value", "secret", MCP_KEY):
            assert leaked not in line

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _mcp_client(body)


def test_a_slow_mcp_wait_tool_is_marked_long_and_other_methods_are_named(caplog):
    async def body(client, mcp_id, app):
        await client.post("/mcp", json=_tool_call("wait"), headers=_mcp_headers(mcp_id=mcp_id))
        (line,) = _mcp_lines(caplog)
        assert line.endswith(" mcp=tools/call:wait[long] session=s-a")

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _mcp_client(body)


def test_a_batch_names_every_message_and_the_rest_are_counted(caplog):
    async def body(client, mcp_id, app):
        batch = [_tool_call("whoami", i) for i in range(1, 11)] + [
            {"jsonrpc": "2.0", "id": 99, "method": "tools/list"}]
        await client.post("/mcp", json=batch, headers=_mcp_headers(mcp_id=mcp_id))
        (line,) = _mcp_lines(caplog)
        assert " mcp=batch(11)[" + ",".join(["tools/call:whoami"] * 8) + ",+3] session=s-a" in line

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _mcp_client(body)


def test_slow_note_reads_only_method_and_tool_name_and_cuts_long_values():
    long_name = "t" * 500
    note = mcp_endpoint.slow_note(
        {mcp_endpoint.SESSION_HEADER: "s" * 500},
        {"method": "tools/call", "params": {"name": long_name, "arguments": {"k": "v"}}})
    assert len(note) <= mcp_endpoint.NOTE_MAX
    assert "t" * (mcp_endpoint.NOTE_NAME_MAX - 1) + "~" in note and "t" * mcp_endpoint.NOTE_NAME_MAX not in note
    assert "s" * (mcp_endpoint.NOTE_NAME_MAX - 1) + "~" in note
    assert "arguments" not in note and "{" not in note
    wide = mcp_endpoint.slow_note({}, [{"method": "m" * 64}] * 50)
    assert len(wide) <= mcp_endpoint.NOTE_MAX
    odd = mcp_endpoint.slow_note({}, {"method": "tools/call", "params": "not-a-mapping"})
    assert odd == "mcp=tools/call:? session=-"
    assert mcp_endpoint.slow_note({}, ["x"]) == "mcp=batch(1)[?] session=-"


def test_long_tools_are_registered_tools():
    from claude_launcher import mcp_server

    registered = {t["name"] for t in mcp_server.SERVER.tools}
    assert mcp_endpoint.LONG_TOOLS <= registered, sorted(mcp_endpoint.LONG_TOOLS - registered)


def test_window_summary_lists_the_slowest_tools():
    now = [100.0]
    log = _Log()
    slow = slow_requests.SlowRequests(1.0, window=60.0, clock=lambda: now[0], log=log)

    def post(seconds, note):
        slow.observe(method="POST", route="/mcp", path="/mcp", query="", status=200,
                     started_wall=time.time(), seconds=seconds, work=None, metered=False,
                     shared="", note=note)

    post(2.0, "mcp=tools/call:wait[long] session=s1")  # the line itself, not counted
    for seconds, tool in ((5.0, "wait[long]"), (9.5, "flow_report"), (3.0, "wait[long]"),
                          (1.5, "members"), (2.5, "send")):
        now[0] += 1
        post(seconds, f"mcp=tools/call:{tool} session=s1")
    slow.flush_all()
    summary = log.lines[1]
    assert summary.startswith("slow requests: POST /mcp 5 more in 60s")
    assert summary.endswith(" by tool: tools/call:flow_report x1 max 9.500s, "
                            "tools/call:wait[long] x2 max 5.000s, tools/call:send x1 max 2.500s")


def test_lines_without_a_note_keep_their_format():
    log = _Log()
    slow = slow_requests.SlowRequests(1.0, log=log)
    _observe(slow, 2.0)
    assert log.lines[0].endswith(" shared=-")
