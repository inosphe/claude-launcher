"""The daemon's ``/mcp`` route: MCP over HTTP with no stdio proxy (claunch-2tt2r.2).

Required by the issue:

1. an unknown ``Mcp-Session-Id`` answers 404 -- the one status on which
   Claude Code initializes again (claunch-397do.1);
2. (documented in ``daemon/mcp_endpoint.py`` and ``docs/mcp-http-transport.md``:
   behaviour while the daemon is down);
3. MCP sessions nobody uses expire: at most four per claunch session, an
   hour idle, all of them when the session ends.

And the review inputs of claunch-2tt2r: two sessions at once each act as
themselves, a missing or wrong token is refused before anything runs, and a
long wait neither takes a short call's worker nor holds the event loop.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import mcp_forward, mcp_rpc
from claude_launcher import request_context as rc
from claude_launcher.daemon import mcp_endpoint

KEY = "test-daemon-key"


@pytest.fixture
def daemon_mode():
    rc.set_mode(rc.DAEMON)
    try:
        yield
    finally:
        rc.set_mode(rc.PROCESS)


class _Errors(Exception):
    pass


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _whoami(name, args):
    """A tool that answers what the request context says."""
    if name == "whoami":
        return {"session": rc.session(), "cwd": rc.cwd(), "mark": rc.getenv("MARK"),
                "conn": rc.connection_key()[1]}
    if name == "wait":
        cancelled = mcp_rpc.cancel_event().wait(float(args.get("seconds", 5)))
        return {"cancelled": cancelled}
    if name == "block":
        args_event = _BLOCKERS[args["key"]]
        args_event.wait(10)
        return {"released": True}
    raise _Errors(f"unknown {name}")


_BLOCKERS = {}

TOOLS = tuple({"name": n, "description": "", "inputSchema": {"type": "object"}}
              for n in ("whoami", "wait", "block"))


def _server():
    return mcp_rpc.Server(
        name="test", tools=TOOLS, dispatch=_whoami, errors=(_Errors,),
        instructions="static",
        instructions_for=lambda: f"guidance for {rc.session()}")


SESSIONS = {
    "s-a": ({"CLAUNCH_SESSION": "s-a", "MARK": "mark-a"}, "/work/a"),
    "s-b": ({"CLAUNCH_SESSION": "s-b", "MARK": "mark-b"}, "/work/b"),
}


def _endpoint(clock=None, ready=None):
    kw = {"clock": clock} if clock is not None else {}
    return mcp_endpoint.Endpoint(
        KEY, server=_server, workers=4, session_source=SESSIONS.get,
        on_initialized=(ready.append if ready is not None else None), **kw)


def _headers(session, *, token=None, mcp_id=None):
    h = {mcp_endpoint.SESSION_HEADER: session,
         "Authorization": f"Bearer {mcp_forward.session_token(KEY, session) if token is None else token}",
         "Accept": "application/json, text/event-stream"}
    if mcp_id:
        h[mcp_endpoint.MCP_SESSION_HEADER] = mcp_id
    return h


def _rpc(method, msg_id=1, **params):
    msg = {"jsonrpc": "2.0", "method": method, "params": params}
    if msg_id is not None:
        msg["id"] = msg_id
    return msg


def _run(endpoint, fn):
    async def main():
        app = web.Application()
        app["token"] = KEY
        mcp_endpoint.install(app, endpoint)
        async with TestClient(TestServer(app)) as client:
            return await fn(client)
    return asyncio.run(main())


async def _init(client, session):
    resp = await client.post("/mcp", json=_rpc("initialize", protocolVersion="2025-06-18"),
                             headers=_headers(session))
    assert resp.status == 200, await resp.text()
    return resp.headers[mcp_endpoint.MCP_SESSION_HEADER], await resp.json()


async def _call(client, session, mcp_id, tool, msg_id=2, **args):
    resp = await client.post("/mcp", json=_rpc("tools/call", msg_id, name=tool, arguments=args),
                             headers=_headers(session, mcp_id=mcp_id))
    return resp.status, (await resp.json() if resp.status == 200 else await resp.text())


def _payload(answer):
    return json.loads(answer["result"]["content"][0]["text"])


# ------------------------------------------------------------ condition 1: 404

def test_an_unknown_mcp_session_id_answers_404(daemon_mode):
    async def go(client):
        status, body = await _call(client, "s-a", "never-issued", "whoami")
        assert status == 404
        assert "initialize again" in body
        mcp_id, _ = await _init(client, "s-a")
        status, _ = await _call(client, "s-a", mcp_id, "whoami")
        assert status == 200
    _run(_endpoint(), go)


def test_another_sessions_mcp_id_answers_404_like_an_unknown_one(daemon_mode):
    async def go(client):
        mcp_a, _ = await _init(client, "s-a")
        status, _ = await _call(client, "s-b", mcp_a, "whoami")
        assert status == 404
    _run(_endpoint(), go)


def test_a_request_without_mcp_session_id_after_initialize_answers_400(daemon_mode):
    async def go(client):
        await _init(client, "s-a")
        resp = await client.post("/mcp", json=_rpc("tools/list"), headers=_headers("s-a"))
        assert resp.status == 400
    _run(_endpoint(), go)


def test_delete_ends_the_mcp_session(daemon_mode):
    async def go(client):
        mcp_id, _ = await _init(client, "s-a")
        resp = await client.delete("/mcp", headers=_headers("s-a", mcp_id=mcp_id))
        assert resp.status == 200
        status, _ = await _call(client, "s-a", mcp_id, "whoami")
        assert status == 404
    _run(_endpoint(), go)


def test_get_offers_no_stream(daemon_mode):
    async def go(client):
        resp = await client.get("/mcp", headers=_headers("s-a"))
        assert resp.status == 405
    _run(_endpoint(), go)


# ------------------------------------------------------------ who calls

@pytest.mark.parametrize("headers", [
    {},
    {mcp_endpoint.SESSION_HEADER: "s-a"},
    {"Authorization": "Bearer " + mcp_forward.session_token(KEY, "s-a")},
    {mcp_endpoint.SESSION_HEADER: "s-a", "Authorization": "Bearer wrong"},
    # impersonation: s-b's own token, s-a's name
    {mcp_endpoint.SESSION_HEADER: "s-a", "Authorization": "Bearer " + mcp_forward.session_token(KEY, "s-b")},
    # the token without the Bearer scheme
    {mcp_endpoint.SESSION_HEADER: "s-a", "Authorization": mcp_forward.session_token(KEY, "s-a")},
], ids=["none", "no-token", "no-session", "wrong-token", "other-sessions-token", "no-bearer"])
def test_a_missing_or_wrong_token_is_refused_before_anything_runs(daemon_mode, headers):
    ran = []
    ep = _endpoint()
    ep.session_source = lambda s: ran.append(s) or SESSIONS.get(s)

    async def go(client):
        resp = await client.post("/mcp", json=_rpc("initialize"), headers=headers)
        assert resp.status == 403
        body = await resp.json()
        assert "CLAUNCH_SESSION" in body["error"] and "CLAUNCH_MCP_TOKEN" in body["error"]
        for value in headers.values():
            if value.startswith("Bearer ") and len(value) > 20:
                assert value[7:] not in body["error"]
    _run(ep, go)
    assert ran == [] and ep.mcp_session_count() == 0


def test_a_session_the_daemon_is_not_running_is_refused(daemon_mode):
    async def go(client):
        resp = await client.post("/mcp", json=_rpc("initialize"), headers=_headers("s-ghost"))
        assert resp.status == 403
    ep = _endpoint()
    _run(ep, go)
    assert ep.mcp_session_count() == 0


# ------------------------------------------------------------ the request context

def test_a_call_runs_with_the_sessions_spawn_env_and_cwd(daemon_mode):
    async def go(client):
        mcp_id, init = await _init(client, "s-a")
        status, answer = await _call(client, "s-a", mcp_id, "whoami")
        assert status == 200
        assert _payload(answer) == {"session": "s-a", "cwd": "/work/a", "mark": "mark-a", "conn": mcp_id}
        assert init["result"]["instructions"] == "guidance for s-a"
    _run(_endpoint(), go)


def test_two_sessions_at_once_each_act_as_themselves(daemon_mode):
    async def go(client):
        (mcp_a, init_a), (mcp_b, init_b) = await asyncio.gather(_init(client, "s-a"), _init(client, "s-b"))
        assert init_a["result"]["instructions"] == "guidance for s-a"
        assert init_b["result"]["instructions"] == "guidance for s-b"
        answers = await asyncio.gather(*[
            _call(client, s, m, "whoami", msg_id=i)
            for i in range(20) for s, m in (("s-a", mcp_a), ("s-b", mcp_b))])
        seen = {(_payload(a)["session"], _payload(a)["mark"], _payload(a)["cwd"]) for _, a in answers}
        assert seen == {("s-a", "mark-a", "/work/a"), ("s-b", "mark-b", "/work/b")}
    _run(_endpoint(), go)


def test_initialized_notes_the_session_ready_and_answers_202(daemon_mode):
    ready = []

    async def go(client):
        mcp_id, _ = await _init(client, "s-a")
        resp = await client.post("/mcp", json=_rpc("notifications/initialized", None),
                                 headers=_headers("s-a", mcp_id=mcp_id))
        assert resp.status == 202
        assert await resp.read() == b""
    _run(_endpoint(ready=ready), go)
    assert ready == ["s-a"]


def test_tools_list_and_a_tool_error_keep_the_jsonrpc_shape(daemon_mode):
    async def go(client):
        mcp_id, _ = await _init(client, "s-a")
        resp = await client.post("/mcp", json=_rpc("tools/list"), headers=_headers("s-a", mcp_id=mcp_id))
        names = [t["name"] for t in (await resp.json())["result"]["tools"]]
        assert names == ["whoami", "wait", "block"]
        status, answer = await _call(client, "s-a", mcp_id, "nope")
        assert status == 200 and answer["result"]["isError"] is True
    _run(_endpoint(), go)


# ------------------------------------------------------------ condition 3: expiry

def test_the_expiry_constants_are_the_decided_ones():
    # plan decision d-expiry: four per session, one hour idle.
    assert mcp_endpoint.MAX_MCP_SESSIONS == 4
    assert mcp_endpoint.MCP_SESSION_IDLE == 3600.0


def test_an_mcp_session_idle_past_the_limit_answers_404(daemon_mode):
    clock = _Clock()

    async def go(client):
        mcp_id, _ = await _init(client, "s-a")
        clock.now += mcp_endpoint.MCP_SESSION_IDLE - 1
        assert (await _call(client, "s-a", mcp_id, "whoami"))[0] == 200  # use renews it
        clock.now += mcp_endpoint.MCP_SESSION_IDLE - 1
        assert (await _call(client, "s-a", mcp_id, "whoami"))[0] == 200
        clock.now += mcp_endpoint.MCP_SESSION_IDLE + 1
        assert (await _call(client, "s-a", mcp_id, "whoami"))[0] == 404
    _run(_endpoint(clock), go)


def test_the_sweep_drops_idle_mcp_sessions(daemon_mode):
    clock = _Clock()
    ep = _endpoint(clock)
    old = ep.open_mcp_session("s-a")
    clock.now += mcp_endpoint.MCP_SESSION_IDLE / 2
    fresh = ep.open_mcp_session("s-a")
    clock.now += mcp_endpoint.MCP_SESSION_IDLE / 2 + 1
    assert ep.sweep_mcp() == 1
    with pytest.raises(mcp_endpoint.EndpointError) as err:
        ep.mcp_session("s-a", old)
    assert err.value.status == 404
    assert ep.mcp_session("s-a", fresh).id == fresh


def test_mcp_idle_seconds_reads_the_last_use_and_none_without_one(daemon_mode):
    """The cflow2 clock's MCP liveness signal (claunch-5qb5u): the age of a
    session's last /mcp call, and None when this daemon holds no MCP session
    for it (never initialized, or swept past MCP_SESSION_IDLE)."""
    clock = _Clock()
    ep = _endpoint(clock)
    assert ep.mcp_idle_seconds("s-a") is None
    mcp_id = ep.open_mcp_session("s-a")
    clock.now += 120.0
    ep.open_mcp_session("s-b")        # another session's use does not renew it
    assert ep.mcp_idle_seconds("s-a") == 120.0
    clock.now += 30.0
    ep.mcp_session("s-a", mcp_id)     # a call renews it
    assert ep.mcp_idle_seconds("s-a") == 0.0
    clock.now += mcp_endpoint.MCP_SESSION_IDLE + 1
    assert ep.sweep_mcp() == 2
    assert ep.mcp_idle_seconds("s-a") is None


def test_a_fifth_mcp_session_drops_the_least_recently_used(daemon_mode):
    clock = _Clock()
    ep = _endpoint(clock)
    ids = []
    for _ in range(mcp_endpoint.MAX_MCP_SESSIONS):
        ids.append(ep.open_mcp_session("s-a"))
        clock.now += 1
    ep.mcp_session("s-a", ids[0])  # the oldest is used again; ids[1] is now the LRU
    clock.now += 1
    ep.open_mcp_session("s-b")      # another session's do not count
    newest = ep.open_mcp_session("s-a")
    assert ep.mcp_session_count("s-a") == mcp_endpoint.MAX_MCP_SESSIONS
    with pytest.raises(mcp_endpoint.EndpointError):
        ep.mcp_session("s-a", ids[1])
    for kept in (ids[0], ids[2], ids[3], newest):
        ep.mcp_session("s-a", kept)
    assert ep.mcp_session_count("s-b") == 1


def test_a_session_that_ends_takes_its_mcp_sessions(daemon_mode):
    ep = _endpoint()
    a1, a2 = ep.open_mcp_session("s-a"), ep.open_mcp_session("s-a")
    b1 = ep.open_mcp_session("s-b")
    ep.forget_session("s-a")
    assert ep.mcp_session_count("s-a") == 0
    for gone in (a1, a2):
        with pytest.raises(mcp_endpoint.EndpointError):
            ep.mcp_session("s-a", gone)
    assert ep.mcp_session("s-b", b1).id == b1


def test_a_dropped_mcp_session_cancels_its_calls(daemon_mode):
    ep = _endpoint()
    mcp_id = ep.open_mcp_session("s-a")
    event = threading.Event()
    ep._mcp[mcp_id].calls[7] = event
    ep.forget_session("s-a")
    assert event.is_set()


# ------------------------------------------------------------ long waits

def test_long_waits_run_on_a_bounded_pool_of_their_own():
    assert {"wait", "await_connect", "timer", "await_daemon_restart", "flow_report"} <= mcp_endpoint.LONG_TOOLS
    ep = _endpoint()
    assert ep.long_pool._max_workers == mcp_endpoint.LONG_POOL_SIZE
    assert ep.pool._max_workers == 4


def test_a_long_wait_holds_neither_a_short_workers_slot_nor_the_loop(daemon_mode, monkeypatch):
    """The measurement asked in the parent's accept note: while a session's
    long waits fill their slots, its short calls answer and the event loop
    keeps its timing."""
    monkeypatch.setattr(mcp_endpoint, "LONG_TOOLS", frozenset({"wait", "block"}))
    key = f"k-{time.monotonic_ns()}"
    _BLOCKERS[key] = threading.Event()

    async def go(client):
        mcp_id, _ = await _init(client, "s-a")
        blocked = [asyncio.ensure_future(_call(client, "s-a", mcp_id, "block", msg_id=100 + i, key=key))
                   for i in range(mcp_endpoint.PER_SESSION_LONG)]
        await asyncio.sleep(0.2)
        assert not any(t.done() for t in blocked)
        # short calls of the same session still answer
        started = time.monotonic()
        answers = await asyncio.gather(*[_call(client, "s-a", mcp_id, "whoami", msg_id=i)
                                         for i in range(8)])
        short_elapsed = time.monotonic() - started
        assert all(status == 200 for status, _ in answers)
        # the loop's own timing: 50 sleeps of 10 ms while the waits hold
        lag = 0.0
        for _ in range(50):
            t0 = time.monotonic()
            await asyncio.sleep(0.01)
            lag = max(lag, time.monotonic() - t0 - 0.01)
        _BLOCKERS[key].set()
        results = await asyncio.gather(*blocked)
        assert all(status == 200 and _payload(a) == {"released": True} for status, a in results)
        return short_elapsed, lag
    short_elapsed, lag = _run(_endpoint(), go)
    print(f"short calls under {mcp_endpoint.PER_SESSION_LONG} held long waits: "
          f"{short_elapsed:.3f}s for 8; worst loop lag {lag * 1000:.1f} ms")
    assert short_elapsed < 5.0
    assert lag < 0.25


def test_a_cancelled_notification_ends_a_long_wait(daemon_mode):
    async def go(client):
        mcp_id, _ = await _init(client, "s-a")
        started = time.monotonic()
        waiting = asyncio.ensure_future(_call(client, "s-a", mcp_id, "wait", msg_id=41, seconds=30))
        await asyncio.sleep(0.3)
        resp = await client.post("/mcp", json=_rpc("notifications/cancelled", None, requestId=41),
                                 headers=_headers("s-a", mcp_id=mcp_id))
        assert resp.status == 202
        status, answer = await waiting
        assert status == 200 and _payload(answer) == {"cancelled": True}
        assert time.monotonic() - started < 10
    _run(_endpoint(), go)


def test_a_session_beyond_its_long_wait_slots_is_answered_busy(daemon_mode, monkeypatch):
    monkeypatch.setattr(mcp_endpoint, "LONG_TOOLS", frozenset({"block"}))
    monkeypatch.setattr(mcp_endpoint, "QUEUE_TIMEOUT", 0.3)
    key = f"k-{time.monotonic_ns()}"
    _BLOCKERS[key] = threading.Event()

    async def go(client):
        mcp_id, _ = await _init(client, "s-a")
        held = [asyncio.ensure_future(_call(client, "s-a", mcp_id, "block", msg_id=i, key=key))
                for i in range(mcp_endpoint.PER_SESSION_LONG)]
        await asyncio.sleep(0.1)
        status, answer = await _call(client, "s-a", mcp_id, "block", msg_id=99, key=key)
        _BLOCKERS[key].set()
        await asyncio.gather(*held)
        assert status == 200 and answer["error"]["code"] == -32000
        assert "long waits" in answer["error"]["message"]
    _run(_endpoint(), go)


# ------------------------------------------------------------ the real server, per session

def test_the_merged_server_hides_and_instructs_per_session(daemon_mode):
    """One daemon server answers every session: CLAUNCH_MCP_TOOLS and the
    operator variables of each session decide its own tools/list and its own
    instructions (claunch-2tt2r.2 s3)."""
    from claude_launcher import mcp_server, qa_mcp, session_env

    sources = {
        "s-narrow": ({"CLAUNCH_SESSION": "s-narrow", mcp_server.TOOLS_ENV: "flow_status,flow_select"}, "/w"),
        "s-op": ({"CLAUNCH_SESSION": "s-op", session_env.OPERATOR_ENV: "op-1"}, "/w"),
        "s-full": ({"CLAUNCH_SESSION": "s-full"}, "/w"),
    }
    ep = mcp_endpoint.Endpoint(KEY, server=lambda: mcp_server.SERVER, workers=4,
                               session_source=sources.get)

    async def listing(client, session):
        mcp_id, init = await _init(client, session)
        resp = await client.post("/mcp", json=_rpc("tools/list"), headers=_headers(session, mcp_id=mcp_id))
        names = {t["name"] for t in (await resp.json())["result"]["tools"]}
        return names, init["result"].get("instructions", "")

    async def go(client):
        return await asyncio.gather(*(listing(client, s) for s in ("s-narrow", "s-op", "s-full")))
    (narrow, _), (op, op_text), (full, full_text) = _run(ep, go)
    assert narrow == {"flow_status", "flow_select"}
    assert not (set(qa_mcp.TOOL_NAMES) & op)
    assert set(qa_mcp.TOOL_NAMES) <= full
    assert qa_mcp.INSTRUCTIONS in full_text and qa_mcp.INSTRUCTIONS not in op_text

# ------------------------------------------------------------ the boot restore window

def test_a_request_for_a_session_still_being_restored_waits_for_it():
    """The daemon binds its port before its fleet is restored (claunch-164hi).

    A request that lands in that window names a session the manager does not
    hold yet. It waits for that one session instead of being refused with the
    403 a wrong token gets -- a permanent-looking auth failure for a
    transient state."""
    adopted = {}

    def source(name):
        return adopted.get(name)

    ep = mcp_endpoint.Endpoint(KEY, server=_server, workers=4,
                               session_source=source, restoring=lambda: True,
                               restore_wait=5.0)

    async def go(client):
        async def adopt_later():
            await asyncio.sleep(0.5)
            adopted["s-a"] = SESSIONS["s-a"]
        task = asyncio.create_task(adopt_later())
        try:
            return await _init(client, "s-a")
        finally:
            await task

    mcp_id, init = _run(ep, go)
    assert init["result"]["serverInfo"]["name"] == "test" and mcp_id


def test_a_session_never_restored_gets_a_retryable_503():
    """When the wait runs out the answer is a retryable 503, never the 403."""
    ep = mcp_endpoint.Endpoint(KEY, server=_server, workers=4,
                               session_source=lambda name: None,
                               restoring=lambda: True, restore_wait=0.4)

    async def go(client):
        resp = await client.post("/mcp", json=_rpc("initialize", protocolVersion="2025-06-18"),
                                 headers=_headers("s-a"))
        return resp.status, await resp.json()

    status, body = _run(ep, go)
    assert status == 503 and body["code"] == "restoring"
    assert "s-a" in body["error"] and "token" not in body["code"]


def test_a_session_with_no_restore_running_is_refused_at_once():
    """Outside the restore window the refusal is unchanged and immediate."""
    ep = mcp_endpoint.Endpoint(KEY, server=_server, workers=4,
                               session_source=lambda name: None,
                               restoring=lambda: False, restore_wait=5.0)

    async def go(client):
        loop = asyncio.get_running_loop()
        started = loop.time()
        resp = await client.post("/mcp", json=_rpc("initialize", protocolVersion="2025-06-18"),
                                 headers=_headers("s-a"))
        return resp.status, await resp.json(), loop.time() - started

    status, body, seconds = _run(ep, go)
    assert status == 403 and seconds < 1.0
