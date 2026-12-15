"""Forwarded MCP calls: the daemon endpoint and the stdio proxy (claunch-2tt2r.1).

Stage 2 of claunch-2tt2r. The stdio server forwards mcp_forward.FORWARD to
daemon/mcp_endpoint.py, which runs each call bound to the caller's session,
cwd and environment snapshot. The tests below follow the bundle the stage
had to carry:

* the envelope checks -- token (A5), protocol, the forward list, the
  snapshot owner (A6), the launcher home and instance (STAGE 2 INPUT 1-2);
* snapshots never in an answer, a log or mcp-server.log, and gone when the
  session's last connection goes (REVIEW INPUT 6 / A6);
* a lapsed connection cancels its calls, and the proxy never repeats a write
  (REVIEW INPUT 4 / A4);
* A7 (a) actor per session through a forwarded write (mesh send, the
  receiver's record), A7 (b) a subprocess gets the caller's environment and
  the daemon's stays clean, A7 (d) a request from inside a call without an
  actor is refused;
* A7 (e): on a free-threaded build the GIL is asserted off;
* d-scope: inside a call, work handed to an executor with copy_context reads
  the caller; the daemon's own threads keep reading the daemon.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from claude_launcher import daemon_client, mcp_forward, mcp_proxy, mcp_rpc
from claude_launcher import request_context as rc
from claude_launcher import session_env, worktree
from claude_launcher.daemon import actors, mcp_endpoint
from claude_launcher.daemon.mesh import MeshManager

KEY = "test-daemon-key"
MARK = "SNAPSHOT-MARK-7f3e"  # a value that must never leave the snapshot


@pytest.fixture
def daemon_mode():
    rc.set_mode(rc.DAEMON)
    try:
        yield
    finally:
        rc.set_mode(rc.PROCESS)


class _Errors(Exception):
    pass


def _server(dispatch, name="test-mcp"):
    tools = tuple({"name": n, "description": "", "inputSchema": {"type": "object"}}
                  for n in sorted(mcp_forward.FORWARD))
    return mcp_rpc.Server(name=name, tools=tools, dispatch=dispatch, errors=(_Errors,))


def _endpoint(dispatch=None, *, daemon_env=None, clock=None, server=None, workers=4):
    srv = server or _server(dispatch or (lambda name, args: {"ok": True}))
    kw = {"clock": clock} if clock else {}
    return mcp_endpoint.Endpoint(KEY, daemon_env=lambda: daemon_env if daemon_env is not None else {},
                                 server=lambda: srv, workers=workers, **kw)


def _base(session, *, token=None, conn=None):
    return {"protocol": mcp_forward.PROTOCOL, "session": session,
            "token": mcp_forward.session_token(KEY, session) if token is None else token,
            "connection_id": conn or f"conn-{session}"}


def _env_of(session, **extra):
    return {"CLAUNCH_SESSION": session, "SECRETISH": MARK, **extra}


def _call(ep, session, tool, args=None, *, env_id=None, cwd="/w", call_id="1", conn=None, **env):
    if env_id is None:
        env_id = ep.put_env({**_base(session, conn=conn), "env": _env_of(session, **env)})["env_id"]
    body = {**_base(session, conn=conn), "env_id": env_id, "cwd": cwd, "call_id": call_id,
            "msg": {"jsonrpc": "2.0", "id": call_id, "method": "tools/call",
                    "params": {"name": tool, "arguments": args or {}}}}
    return body


def _text(response):
    return json.loads(response["result"]["content"][0]["text"])


# ------------------------------------------------------------ envelope checks

def test_a_token_of_another_session_is_refused_and_not_repeated(daemon_mode):
    ep = _endpoint()
    foreign = mcp_forward.session_token(KEY, "s-b")
    with pytest.raises(mcp_endpoint.EndpointError) as err:
        ep.put_env({**_base("s-a", token=foreign), "env": {}})
    assert err.value.status == 403 and err.value.code == "token"
    assert foreign not in str(err.value)
    assert mcp_forward.session_token(KEY, "s-a") not in str(err.value)
    with pytest.raises(mcp_endpoint.EndpointError):
        ep.prepare({**_call(ep, "s-b", "members"), "session": "s-a"})


def test_the_token_is_keyed_by_the_daemon_and_by_the_session():
    assert mcp_forward.token_matches(KEY, "s-a", mcp_forward.session_token(KEY, "s-a"))
    assert not mcp_forward.token_matches("other-key", "s-a", mcp_forward.session_token(KEY, "s-a"))
    assert not mcp_forward.token_matches(KEY, "", "")


def test_an_unknown_protocol_is_refused_before_anything_runs(daemon_mode):
    ep = _endpoint()
    with pytest.raises(mcp_endpoint.EndpointError) as err:
        ep.prepare({**_call(ep, "s-a", "members"), "protocol": 99})
    assert err.value.status == 409 and err.value.code == "protocol"


def test_a_tool_outside_the_forward_list_is_not_run(daemon_mode):
    ep = _endpoint()
    with pytest.raises(mcp_endpoint.EndpointError) as err:
        ep.prepare(_call(ep, "s-a", "wait"))
    assert err.value.code == "not-forwarded"


def test_another_sessions_snapshot_reads_as_a_missing_one(daemon_mode):
    # A6: looking up s-b's hash as s-a gets the same answer as a hash that was
    # never uploaded, so the refusal does not tell s-a the snapshot exists.
    ep = _endpoint()
    theirs = ep.put_env({**_base("s-b"), "env": _env_of("s-b")})["env_id"]
    errors = []
    for env_id in (theirs, "0" * 64):
        with pytest.raises(mcp_endpoint.EndpointError) as err:
            ep.prepare(_call(ep, "s-a", "members", env_id=env_id))
        errors.append((err.value.status, err.value.code))
        assert MARK not in str(err.value) and theirs not in str(err.value)
    assert errors == [(409, "env"), (409, "env")]


@pytest.mark.parametrize("name", mcp_forward.INSTANCE_ENV)
def test_a_caller_in_another_home_or_instance_is_refused(daemon_mode, name):
    # STAGE 2 INPUT 1-2: a test's isolated home calling the live daemon would
    # write into the daemon's (the real) home; another instance likewise.
    ep = _endpoint(daemon_env={name: "/daemon/value"})
    with pytest.raises(mcp_endpoint.EndpointError) as err:
        ep.prepare(_call(ep, "s-a", "members", **{name: "/caller/value"}))
    assert err.value.status == 409 and err.value.code == "instance"
    assert name in str(err.value) and "/caller/value" not in str(err.value)
    # the same values on both sides pass
    ep2 = _endpoint(daemon_env={name: "/same"})
    assert ep2.prepare(_call(ep2, "s-a", "members", **{name: "/same"}))["session"] == "s-a"


# ------------------------------------------------------------ snapshots (A6)

def test_snapshot_values_stay_out_of_errors_and_logs(daemon_mode, caplog, monkeypatch):
    def boom(name, args):
        raise RuntimeError("tool bug")

    ep = _endpoint(boom)
    body = _call(ep, "s-a", "members")
    response = ep.run(ep.prepare(body))
    assert response["error"]["code"] == -32603  # one call's error, the daemon stays
    log_file = mcp_rpc.log_path  # resolved under the caller's session
    with rc.bind(rc.RequestContext(session="s-a", cwd="/w", env={"CLAUNCH_SESSION": "s-a"})):
        written = log_file().read_text(encoding="utf-8")
    assert '"crash"' in written
    for text in (json.dumps(response), caplog.text, written):
        assert MARK not in text and "SECRETISH" not in text


def test_snapshots_go_with_the_sessions_last_connection(daemon_mode):
    ep = _endpoint()
    ep.beat(_base("s-a", conn="c1"))
    ep.beat(_base("s-a", conn="c2"))
    ep.put_env({**_base("s-a", conn="c1"), "env": _env_of("s-a")})
    ep.close(_base("s-a", conn="c1"))
    assert ep.snapshot_count("s-a") == 1  # c2 still holds the session
    ep.close(_base("s-a", conn="c2"))
    assert ep.snapshot_count("s-a") == 0
    ep.put_env({**_base("s-a"), "env": _env_of("s-a")})
    ep.forget_session("s-a")  # the session's exit hook
    assert ep.snapshot_count() == 0


def test_a_session_holds_a_bounded_number_of_snapshots(daemon_mode):
    ep = _endpoint()
    for i in range(mcp_endpoint.MAX_SNAPSHOTS_PER_SESSION + 3):
        ep.put_env({**_base("s-a"), "env": {"N": str(i)}})
    assert ep.snapshot_count("s-a") == mcp_endpoint.MAX_SNAPSHOTS_PER_SESSION


# ------------------------------------------------------------ call lifetime (A4)

def test_a_lapsed_connection_cancels_its_calls(daemon_mode):
    now = [1000.0]
    started, seen = threading.Event(), {}

    def slow(name, args):
        started.set()
        seen["cancelled"] = mcp_rpc.cancel_event().wait(10)
        return {"cancelled": seen["cancelled"]}

    ep = _endpoint(slow, clock=lambda: now[0])
    ep.beat(_base("s-a", conn="c1"))
    call = ep.prepare(_call(ep, "s-a", "members", conn="c1"))
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("r", ep.run(call)))
    t.start()
    assert started.wait(5)
    now[0] += mcp_forward.HEARTBEAT_GRACE - 1
    assert ep.sweep() == 0 and ep.in_flight() == 1  # inside the grace
    now[0] += 2
    assert ep.sweep() == 1
    t.join(5)
    assert seen["cancelled"] is True and ep.in_flight() == 0


def test_a_cancel_reaches_the_call_it_names_only(daemon_mode):
    started = threading.Event()

    def slow(name, args):
        started.set()
        return {"cancelled": mcp_rpc.cancel_event().wait(10)}

    ep = _endpoint(slow)
    call = ep.prepare(_call(ep, "s-a", "members", call_id="7"))
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("r", ep.run(call)))
    t.start()
    assert started.wait(5)
    assert ep.cancel({**_base("s-b", conn="conn-s-a"), "call_id": "7"}) == {"cancelled": False}
    assert ep.cancel({**_base("s-a"), "call_id": "7"}) == {"cancelled": True}
    t.join(5)
    assert _text(out["r"]) == {"cancelled": True}


class _FakeTransport:
    """The daemon as the proxy sees it: scripted answers per path."""

    def __init__(self, call_answers):
        self.call_answers = list(call_answers)
        self.calls = []

    def __call__(self, path, body, timeout):
        self.calls.append((path, body))
        if path == "/api/mcp/env":
            return 200, {"env_id": "e" * 64}
        if path in ("/api/mcp/beat", "/api/mcp/close", "/api/mcp/cancel"):
            return 200, {"ok": True}
        answer = self.call_answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def sent(self, path="/api/mcp/call"):
        return [b for p, b in self.calls if p == path]


@pytest.fixture
def session_with_token(monkeypatch):
    monkeypatch.setenv("CLAUNCH_SESSION", "s-a")
    monkeypatch.setenv(mcp_forward.TOKEN_ENV, mcp_forward.session_token(KEY, "s-a"))
    monkeypatch.delenv(mcp_forward.LOCAL_ENV, raising=False)


def _proxy(transport):
    return mcp_proxy.Proxy(transport=lambda: transport, heartbeat=False)


def _msg(tool, i=1):
    return {"jsonrpc": "2.0", "id": i, "method": "tools/call",
            "params": {"name": tool, "arguments": {}}}


def test_a_write_cut_off_mid_call_is_not_sent_again(session_with_token):
    # REVIEW INPUT 4 (b): the daemon may have delivered the send already.
    t = _FakeTransport([mcp_proxy.Lost("reset"), (200, {"never": "reached"})])
    out = _proxy(t).forward(_msg("send"))
    assert len(t.sent()) == 1
    assert out["result"]["isError"] is True
    assert mcp_forward.LOST_MESSAGE in out["result"]["content"][0]["text"]


@pytest.mark.parametrize("tool", sorted(mcp_forward.RETRY_ON_DISCONNECT))
def test_a_listed_read_is_sent_once_more(session_with_token, tool):
    ok = {"jsonrpc": "2.0", "id": 1, "result": {"content": [], "isError": False}}
    t = _FakeTransport([mcp_proxy.Lost("reset"), (200, ok)])
    assert _proxy(t).forward(_msg(tool)) == ok
    assert len(t.sent()) == 2


def test_the_retry_list_holds_reads_only():
    # Tools whose second call can change something stay off the list
    # (m-1a7b44a1): writes, and reads that tick or mark.
    assert mcp_forward.RETRY_ON_DISCONNECT <= mcp_forward.FORWARD
    assert not {"send", "flow_status", "plan_get", "thread_read",
                "thread_reply", "flow_report"} & mcp_forward.RETRY_ON_DISCONNECT


@pytest.mark.parametrize("answer", [
    (403, {"code": "token"}), (409, {"code": "instance"}), (409, {"code": "protocol"}),
    (400, {"code": "not-forwarded"}), (404, {}), (503, {"code": "busy"}),
    mcp_proxy.NotSent("refused"),
])
def test_a_call_the_daemon_did_not_run_runs_locally(session_with_token, answer):
    t = _FakeTransport([answer])
    assert _proxy(t).forward(_msg("send")) is None
    assert len(t.sent()) == 1


def test_a_lost_snapshot_is_uploaded_again_once(session_with_token):
    ok = {"jsonrpc": "2.0", "id": 1, "result": {"content": [], "isError": False}}
    t = _FakeTransport([(409, {"code": "env"}), (200, ok)])
    assert _proxy(t).forward(_msg("send")) == ok
    assert len(t.sent("/api/mcp/env")) == 2 and len(t.sent()) == 2


def test_no_token_or_the_local_switch_forwards_nothing(monkeypatch, session_with_token):
    t = _FakeTransport([])
    monkeypatch.setenv(mcp_forward.LOCAL_ENV, "1")
    assert _proxy(t).forward(_msg("send")) is None
    monkeypatch.delenv(mcp_forward.LOCAL_ENV)
    monkeypatch.delenv(mcp_forward.TOKEN_ENV)
    assert _proxy(t).forward(_msg("send")) is None
    assert _proxy(t).forward(_msg("wait")) is None
    assert t.calls == []


def test_the_envelope_carries_this_session_and_its_cwd(session_with_token, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ok = {"jsonrpc": "2.0", "id": 1, "result": {"content": [], "isError": False}}
    t = _FakeTransport([(200, ok)])
    _proxy(t).forward(_msg("members"))
    body = t.sent()[0]
    assert body["session"] == "s-a" and body["cwd"] == str(tmp_path)
    assert body["token"] == mcp_forward.session_token(KEY, "s-a")
    snapshot = t.sent("/api/mcp/env")[0]["env"]
    assert snapshot["CLAUNCH_SESSION"] == "s-a"


def test_an_eco_call_forwards_by_its_inner_tool(session_with_token):
    ok = {"jsonrpc": "2.0", "id": 1, "result": {"content": [], "isError": False}}
    t = _FakeTransport([(200, ok)])
    eco = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "call", "arguments": {"tool": "send",
                                                      "arguments": {"to": "x"}}}}
    assert _proxy(t).forward(eco) == ok
    body = t.sent()[0]
    assert body["msg"]["params"]["name"] == "call"
    assert body["msg"]["params"]["arguments"]["tool"] == "send"
    assert len(t.sent()) == 1


def test_an_eco_call_for_a_local_tool_is_not_forwarded(session_with_token):
    t = _FakeTransport([])
    eco = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "call", "arguments": {"tool": "wait", "arguments": {}}}}
    assert _proxy(t).forward(eco) is None
    assert t.calls == []


# ------------------------------------------------------------ the session token in the env

def test_the_token_is_scrubbed_from_what_a_session_starts():
    # Parent review 1: a child that kept its parent's token would act under
    # the parent's name -- the attribution error the token exists to stop.
    env = {"CLAUNCH_SESSION": "s-parent", mcp_forward.TOKEN_ENV: "t", "PATH": "/bin"}
    clean = session_env.scrub(env)
    assert mcp_forward.TOKEN_ENV not in clean and "CLAUNCH_SESSION" not in clean
    assert clean["PATH"] == "/bin"


def test_the_daemon_mints_the_token_from_its_key_without_creating_it(home):
    from claude_launcher.daemon import paths

    assert not paths.token_file().exists()
    assert mcp_endpoint.token_for("s-a") == ""
    assert not paths.token_file().exists()  # building an env creates nothing
    paths.token_file().parent.mkdir(parents=True, exist_ok=True)
    paths.token_file().write_text("disk-key\n", encoding="utf-8")
    assert mcp_endpoint.token_for("s-a") == mcp_forward.session_token("disk-key", "s-a")


# ------------------------------------------------------------ A7 (a): actors per session

class _Recorder:
    """Stands in for the daemon's HTTP routes seen from inside a call."""

    def __init__(self):
        self.lock = threading.Lock()
        self.requests = []

    def request(self, client, method, path, body=None, **kw):
        with self.lock:
            self.requests.append({"actor": client.actor, "mcp": rc.in_call_scope(),
                                  "session": rc.session(), "path": path, "body": body})
        if path.endswith("/messages"):
            return {"id": f"m-{len(self.requests)}", "recipients": [], "relay": None}
        return {}


def test_a_free_threaded_build_runs_these_tests_without_the_gil():
    """A7 (e): the concurrency tests here and in test_request_context are
    meant to run on the daemon's interpreter (3.14t). On a free-threaded
    build, assert the GIL really is off, so a run with ``PYTHON_GIL=1`` or a
    C extension that re-enabled it cannot pass as the free-threaded one."""
    import sysconfig

    if not sysconfig.get_config_var("Py_GIL_DISABLED"):
        pytest.skip("not a free-threaded build")
    assert sys._is_gil_enabled() is False


def test_two_sessions_sending_at_once_are_each_recorded_as_themselves(daemon_mode, monkeypatch):
    """A7 (a) through a forwarded write. The daemon runs the real mesh
    ``send`` tool for two sessions at once; each request it makes declares
    its own session, and the receiver's record (MeshManager, what the
    recipient reads) names the sender's own member -- parent review
    m-ab0a6eee: the daemon's own log cannot show a mix-up."""
    from claude_launcher import mcp_server

    rec = _Recorder()
    monkeypatch.setattr(daemon_client, "connect_with_diagnosis",
                        lambda *a, **k: (daemon_client.DaemonClient("http://fake", "tok"), {}))
    monkeypatch.setattr(daemon_client.DaemonClient, "request",
                        lambda self, method, path, body=None, **kw: rec.request(self, method, path, body))
    ep = mcp_endpoint.Endpoint(KEY, daemon_env=lambda: {}, server=lambda: mcp_server.SERVER, workers=8)
    n = 40
    env_ids = {s: ep.put_env({**_base(s), "env": _env_of(s)})["env_id"] for s in ("s-a", "s-b")}

    async def go():
        calls = [ep.call(_call(ep, s, "send", {"mesh": "m", "to": "peer", "body": f"{s} {i}"},
                               env_id=env_ids[s], call_id=f"{s}-{i}"))
                 for i in range(n) for s in ("s-a", "s-b")]
        return await asyncio.gather(*calls)

    answers = asyncio.run(go())
    assert all(not a["result"]["isError"] for a in answers), answers[:2]
    sends = [r for r in rec.requests if r["path"].endswith("/messages")]
    assert len(sends) == 2 * n
    for r in sends:
        session = r["body"]["body"].split()[0]
        assert r["actor"] == f"agent:{session}" and r["session"] == session and r["mcp"]
        assert r["body"]["from"] == session

    # The receiver's side: replay what the daemon was sent into a mesh.
    from test_mesh_wire import _Manager, _connect, _member, _mesh

    mgr = _Manager()
    for s in ("s-a", "s-b", "s-peer"):
        mgr.add(s)
    mm, mesh = _mesh(mgr)
    _member(mesh, "a", "s-a", role="worker")
    _member(mesh, "b", "s-b", role="worker")
    _member(mesh, "peer", "s-peer", role="worker")
    _connect(mesh, "a", "peer")
    _connect(mesh, "b", "peer")

    # Two per sender: the mesh refuses a fifth unread message to one
    # receiver (its congestion cap), which is not what this measures.
    picked = [r for s in ("s-a", "s-b")
              for r in [x for x in sends if x["body"]["from"] == s][:2]]

    async def replay():
        return [await mm.send("m", r["body"]["from"], r["body"]["to"], r["body"]["body"])
                for r in picked]

    asyncio.run(replay())
    got = [(m["from"], m["body"].split()[0]) for m in mesh.messages]
    assert len(got) == 4 and set(got) == {("a", "s-a"), ("b", "s-b")}


# ------------------------------------------------------------ A7 (b): subprocess env

def test_a_subprocess_gets_the_callers_env_and_the_daemon_keeps_its_own(daemon_mode, tmp_path,
                                                                     monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    before = dict(os.environ)
    script = ("import os, sys; open(os.environ['OUT'], 'w').write("
              "os.environ.get('CLAUNCH_SESSION', '') + '|' + os.environ.get('SECRETISH', '')); "
              "sys.exit(1)")

    def hook_tool(name, args):
        out = tmp_path / f"{rc.session()}.txt"
        hook = worktree.CreateHook(command=[sys.executable, "-c", script], timeout=30)
        rc_env = dict(rc.environ_view())
        assert rc_env["OUT"] == str(out)
        try:
            worktree._run_create_hook(tmp_path, hook, tmp_path / "wt", "x",
                                      new_branch=True, start="")
        except worktree.WorktreeError:
            pass
        return {"read": out.read_text()}

    ep = _endpoint(hook_tool)
    calls = [ep.prepare(_call(ep, s, "members", call_id=s, OUT=str(tmp_path / f"{s}.txt"),
                              SECRETISH=f"{MARK}-{s}"))
             for s in ("s-a", "s-b")]
    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(ep.run, calls))
    assert [_text(a)["read"] for a in answers] == [f"s-a|{MARK}-s-a", f"s-b|{MARK}-s-b"]
    assert dict(os.environ) == before  # nothing of either caller stayed in the daemon


# ------------------------------------------------------------ A7 (d): actor header

class _Headers(dict):
    def get(self, key, default=None):
        return super().get(key, default)


def test_a_request_from_inside_a_call_must_name_its_session():
    assert actors.mcp_call_refusal(_Headers()) is None  # a person's shell: unchanged
    assert actors.mcp_call_refusal(_Headers({actors.MCP_CALL_HEADER: "1"}))
    assert actors.mcp_call_refusal(_Headers({actors.MCP_CALL_HEADER: "1",
                                             actors.HEADER: "user"}))
    assert actors.mcp_call_refusal(_Headers({actors.MCP_CALL_HEADER: "1",
                                             actors.HEADER: "cflow:s-a"}))
    assert actors.mcp_call_refusal(_Headers({actors.MCP_CALL_HEADER: "1",
                                             actors.HEADER: "agent:s-a"})) is None


def test_the_auth_middleware_refuses_an_actorless_call_request(daemon_mode):
    from aiohttp import web
    from aiohttp.test_utils import make_mocked_request

    from claude_launcher.daemon import api

    middleware = api.build_auth_middleware("tok", set())
    reached = []

    async def handler(request):
        reached.append(request.path)
        return web.json_response({})

    async def ask(headers):
        req = make_mocked_request("GET", "/api/sessions", headers={"Authorization": "Bearer tok",
                                                                   **headers})
        return await middleware(req, handler)

    refused = asyncio.run(ask({actors.MCP_CALL_HEADER: "1"}))
    assert refused.status == 403 and reached == []
    assert asyncio.run(ask({actors.MCP_CALL_HEADER: "1", actors.HEADER: "agent:s-a"})).status == 200
    assert asyncio.run(ask({})).status == 200  # a person's shell, as before


def test_a_client_inside_a_call_marks_its_requests(daemon_mode, monkeypatch):
    seen = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"{}"

    def urlopen(req, timeout=None):
        seen.append({k.lower(): v for k, v in req.header_items()})
        return _Resp()

    monkeypatch.setattr(daemon_client.urllib.request, "urlopen", urlopen)
    ctx = rc.RequestContext(session="s-a", cwd="/w", env={"CLAUNCH_SESSION": "s-a"})
    with rc.call_scope(), rc.bind(ctx):
        daemon_client.DaemonClient("http://x", "t").get("/api/x")
    daemon_client.DaemonClient("http://x", "t").get("/api/x")
    assert seen[0][actors.MCP_CALL_HEADER.lower()] == "1"
    assert seen[0][actors.HEADER.lower()] == "agent:s-a"
    assert actors.MCP_CALL_HEADER.lower() not in seen[1]


# ------------------------------------------------------------ d-scope

def test_copy_context_carries_the_caller_and_the_daemons_threads_read_the_daemon(daemon_mode,
                                                                               monkeypatch,
                                                                               tmp_path):
    """Parent review 4, the risk of plan decision d-scope: inside a call, a
    function handed to an executor with copy_context reads the caller; at
    the same moment a daemon thread outside any call reads the daemon's own
    environment, and a worker of a pool started before the call (no
    context of its own) raises instead of reading the daemon.

    A thread *started* inside the call depends on the interpreter: with
    ``sys.flags.thread_inherit_context`` (on by default in free-threaded
    3.14, the daemon's build) it starts with a copy of the caller's context
    and reads the caller; without it, it starts empty and raises. Either way
    it never reads another session."""
    monkeypatch.setenv("CLAUNCH_SESSION", "")
    monkeypatch.setenv("DAEMON_ONLY", "daemon-value")
    inside, clock = {}, {}
    go = threading.Event()

    def clock_thread():
        go.wait(5)
        clock["session"] = rc.session()
        clock["value"] = rc.getenv("DAEMON_ONLY")

    def probe():
        with rc.call_scope():
            try:
                return rc.session()
            except rc.NoRequestContext:
                return "raised"

    early = ThreadPoolExecutor(1)
    early.submit(lambda: None).result()  # its worker exists before the call

    def tool(name, args):
        go.set()
        ctx = contextvars.copy_context()
        inside["copied"] = early.submit(ctx.run, rc.session).result()
        inside["bare"] = early.submit(probe).result()
        started = {}
        t = threading.Thread(target=lambda: started.update(v=probe()))
        t.start()
        t.join(5)
        inside["started"] = started["v"]
        return {}

    t = threading.Thread(target=clock_thread)
    t.start()
    ep = _endpoint(tool)
    try:
        ep.run(ep.prepare(_call(ep, "s-a", "members")))
    finally:
        early.shutdown()
    t.join(5)
    inherits = bool(getattr(sys.flags, "thread_inherit_context", 0))
    assert inside == {"copied": "s-a", "bare": "raised",
                      "started": "s-a" if inherits else "raised"}
    assert clock == {"session": "", "value": "daemon-value"}
