"""The claunch MCP surface: legacy tools, eco dispatcher/help, and per-session
observation of what tools/list offered (claunch-445ge.1).

- One tool metadata source: the eco help catalog and dispatcher read the same
  server tools the legacy list publishes, and hidden families stay hidden.
- CLAUNCH_MCP_SURFACE=legacy|eco wins in both directions; otherwise
  ENABLE_TOOL_SEARCH chooses the surface: false selects eco and
  unset/true/auto keeps legacy.
- The daemon's /mcp endpoint records per-session mode, tool count, character
  and estimated token size, and the number of surface fingerprint changes
  (invalidations) from the claunch session in X-Claunch-Session.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from claude_launcher import mcp_forward, mcp_rpc, mcp_surface
from claude_launcher import request_context as rc
from claude_launcher.daemon import mcp_endpoint

KEY = "test-daemon-key"


class _Errors(Exception):
    pass


def _make_server(surface="legacy", hide=()):
    def alpha(args):
        return {"tool": "alpha", "args": args}

    def secret(args):
        return {"tool": "secret", "args": args}

    def whoami(args):
        return {"session": rc.session(), "mark": rc.getenv("MARK")}

    servers = [
        mcp_rpc.Server(
            name="fam-a",
            tools=(
                {"name": "alpha", "description": "alpha does A",
                 "inputSchema": {"type": "object", "properties": {"x": {"type": "integer"}},
                                 "required": ["x"]}},
                {"name": "secret", "description": "hidden from some sessions",
                 "inputSchema": {"type": "object", "properties": {}}},
            ),
            dispatch=lambda name, args: alpha(args) if name == "alpha" else secret(args),
            errors=(_Errors,),
        ),
        mcp_rpc.Server(
            name="fam-b",
            tools=(
                {"name": "whoami", "description": "who answers",
                 "inputSchema": {"type": "object", "properties": {}}},
            ),
            dispatch=lambda name, args: whoami(args),
            errors=(_Errors,),
        ),
    ]
    return mcp_rpc.merge(
        "test",
        servers,
        hide=lambda: tuple(hide),
        surface_for=lambda: surface,
    )


def _result(answer):
    return answer["result"]


def _tool_names(answer):
    return [t["name"] for t in answer["result"]["tools"]]


def _payload(answer):
    return json.loads(answer["result"]["content"][0]["text"])


# --------------------------------------------------------------------------- #
# the env setting and mode selection
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("env, surface", [
    ({}, mcp_surface.LEGACY),
    ({mcp_surface.TOOL_SEARCH_ENV: ""}, mcp_surface.LEGACY),
    ({mcp_surface.TOOL_SEARCH_ENV: "true"}, mcp_surface.LEGACY),
    ({mcp_surface.TOOL_SEARCH_ENV: "auto"}, mcp_surface.LEGACY),
    ({mcp_surface.TOOL_SEARCH_ENV: "auto:5"}, mcp_surface.LEGACY),
    ({mcp_surface.TOOL_SEARCH_ENV: "false"}, mcp_surface.ECO),
    ({mcp_surface.TOOL_SEARCH_ENV: "FALSE"}, mcp_surface.ECO),
    ({mcp_surface.TOOL_SEARCH_ENV: "0"}, mcp_surface.ECO),
    ({mcp_surface.TOOL_SEARCH_ENV: "off"}, mcp_surface.ECO),
    ({mcp_surface.TOOL_SEARCH_ENV: "true", mcp_surface.SURFACE_ENV: "eco"}, mcp_surface.ECO),
    ({mcp_surface.TOOL_SEARCH_ENV: "false", mcp_surface.SURFACE_ENV: "legacy"}, mcp_surface.LEGACY),
    ({mcp_surface.TOOL_SEARCH_ENV: "auto:5", mcp_surface.SURFACE_ENV: "eco"}, mcp_surface.ECO),
    ({mcp_surface.TOOL_SEARCH_ENV: "false", mcp_surface.SURFACE_ENV: "ECO"}, mcp_surface.ECO),
    ({mcp_surface.TOOL_SEARCH_ENV: "false", mcp_surface.SURFACE_ENV: "LEGACY"}, mcp_surface.LEGACY),
    ({mcp_surface.TOOL_SEARCH_ENV: "false", mcp_surface.SURFACE_ENV: "bogus"}, mcp_surface.ECO),
    ({mcp_surface.SURFACE_ENV: "eco"}, mcp_surface.ECO),
    ({mcp_surface.SURFACE_ENV: "legacy"}, mcp_surface.LEGACY),
    ({mcp_surface.SURFACE_ENV: "bogus"}, mcp_surface.LEGACY),
])
def test_resolve_surface(env, surface):
    assert mcp_surface.resolve_surface(env) == surface


def test_resolve_surface_accepts_a_getter_like_request_context():
    env = {mcp_surface.TOOL_SEARCH_ENV: "false"}
    assert mcp_surface.resolve_surface(lambda name: env.get(name)) == mcp_surface.ECO


def test_call_tool_name_unwraps_the_eco_dispatcher():
    assert mcp_surface.call_tool_name(
        {"params": {"name": "call", "arguments": {"tool": " wait ", "arguments": {}}}}) == "wait"
    assert mcp_surface.call_tool_name({"params": {"name": "call", "arguments": {}}}) == "call"
    assert mcp_surface.call_tool_name({"params": {"name": "members"}}) == "members"
    assert mcp_surface.call_tool_name({}) == ""


def test_slow_note_names_the_inner_eco_tool_and_marks_long_waits():
    headers = {mcp_endpoint.SESSION_HEADER: "s-eco"}
    wait_call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                 "params": {"name": "call", "arguments": {"tool": "wait"}}}
    note = mcp_endpoint.slow_note(headers, wait_call)
    assert "mcp=tools/call:wait[long] session=s-eco" == note
    members_call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "call", "arguments": {"tool": "members"}}}
    note = mcp_endpoint.slow_note(headers, members_call)
    assert "mcp=tools/call:members session=s-eco" == note



@pytest.mark.parametrize("value, normalized", [
    (None, None),
    ("", None),
    ("  ", None),
    (True, "true"),
    (False, "false"),
    ("TRUE", "true"),
    ("False", "false"),
    ("auto", "auto"),
    ("auto:5", "auto:5"),
])
def test_normalize_tool_search(value, normalized):
    assert mcp_surface.normalize_tool_search(value) == normalized


@pytest.mark.parametrize("value", ["yes", "1", "auto:x", "auto:-1", [], {}])
def test_normalize_tool_search_refuses_unknown_spellings(value):
    with pytest.raises(ValueError):
        mcp_surface.normalize_tool_search(value)


@pytest.mark.parametrize("value, normalized", [
    (None, None),
    ("", None),
    ("  ", None),
    ("legacy", "legacy"),
    ("ECO", "eco"),
    (" Legacy ", "legacy"),
])
def test_normalize_surface(value, normalized):
    assert mcp_surface.normalize_surface(value) == normalized


@pytest.mark.parametrize("value", [True, False, "1", "both", [], {}])
def test_normalize_surface_refuses_unknown_spellings(value):
    with pytest.raises(ValueError):
        mcp_surface.normalize_surface(value)


def test_parse_surface_route_body():
    assert mcp_surface.parse_surface({"value": "eco"}) == "eco"
    assert mcp_surface.parse_surface({"value": None}) is None
    with pytest.raises(ValueError):
        mcp_surface.parse_surface({})
    with pytest.raises(ValueError):
        mcp_surface.parse_surface({"value": "both"})
    with pytest.raises(ValueError):
        mcp_surface.parse_surface(None)


def test_parse_mcp_settings_route_body_accepts_either_or_both():
    assert mcp_surface.parse_mcp_settings({"value": "false"}) == {
        "tool_search": "false"}
    assert mcp_surface.parse_mcp_settings({"surface": "eco"}) == {
        "surface": "eco"}
    assert mcp_surface.parse_mcp_settings(
        {"value": None, "surface": "legacy"}) == {
        "tool_search": None, "surface": "legacy"}
    for bad in ({}, {"value": "maybe"}, {"surface": "both"}, None, []):
        with pytest.raises(ValueError):
            mcp_surface.parse_mcp_settings(bad)


def test_with_surface_sets_and_removes_only_its_key():
    base = {"A": "1"}
    set_ = mcp_surface.with_surface(base, value="eco")
    assert set_ == {"A": "1", mcp_surface.SURFACE_ENV: "eco"}
    assert base == {"A": "1"}
    assert mcp_surface.with_surface(set_, value=None) == {"A": "1"}
    assert mcp_surface.with_surface(set_, value="LEGACY") == {
        "A": "1", mcp_surface.SURFACE_ENV: "legacy"}
    with pytest.raises(ValueError):
        mcp_surface.with_surface(base, value="both")


def test_effective_surface_setting_prefers_session_then_profile_then_rule():
    se = mcp_surface.SURFACE_ENV
    assert mcp_surface.effective_surface_setting(
        {se: "legacy"}, {se: "eco"}) == ("legacy", "session")
    assert mcp_surface.effective_surface_setting({}, {se: "eco"}) == (
        "eco", "profile")
    assert mcp_surface.effective_surface_setting({se: ""}, {se: "eco"}) == (
        "eco", "profile")
    assert mcp_surface.effective_surface_setting({}, {}) == (
        None, "tool-search")
    assert mcp_surface.effective_surface_setting({se: "bogus"}, {se: "eco"}) == (
        None, "tool-search")
    assert mcp_surface.effective_surface_setting(
        {}, {}, {se: "legacy"}) == ("legacy", "template")
    assert mcp_surface.effective_surface_setting(
        {}, {se: "eco"}, {se: "legacy"}) == ("eco", "profile")
    assert mcp_surface.effective_surface_setting(
        {se: "legacy"}, {se: "eco"}, {se: "eco"}) == ("legacy", "session")
    assert mcp_surface.effective_surface_setting(
        {se: ""}, {se: ""}, {se: "eco"}) == ("eco", "template")


def test_parse_tool_search_route_body():
    assert mcp_surface.parse_tool_search({"value": "false"}) == "false"
    assert mcp_surface.parse_tool_search({"value": None}) is None
    with pytest.raises(ValueError):
        mcp_surface.parse_tool_search({})
    with pytest.raises(ValueError):
        mcp_surface.parse_tool_search({"value": "maybe"})
    with pytest.raises(ValueError):
        mcp_surface.parse_tool_search(None)


def test_with_tool_search_sets_and_removes_only_its_key():
    base = {"A": "1"}
    set_ = mcp_surface.with_tool_search(base, value="false")
    assert set_ == {"A": "1", mcp_surface.TOOL_SEARCH_ENV: "false"}
    assert base == {"A": "1"}
    assert mcp_surface.with_tool_search(set_, value=None) == {"A": "1"}
    assert mcp_surface.with_tool_search(set_, value="true") == {
        "A": "1", mcp_surface.TOOL_SEARCH_ENV: "true"}


def test_effective_setting_prefers_session_then_profile_then_default():
    ts = mcp_surface.TOOL_SEARCH_ENV
    assert mcp_surface.effective_setting({ts: "false"}, {ts: "true"}) == ("false", "session")
    assert mcp_surface.effective_setting({}, {ts: "true"}) == ("true", "profile")
    assert mcp_surface.effective_setting({ts: ""}, {ts: "false"}) == ("false", "profile")
    assert mcp_surface.effective_setting({}, {}) == (None, "default")
    assert mcp_surface.effective_setting(
        {}, {}, {ts: "false"}) == ("false", "template")
    assert mcp_surface.effective_setting(
        {}, {ts: "true"}, {ts: "false"}) == ("true", "profile")
    assert mcp_surface.effective_setting(
        {ts: "false"}, {ts: "true"}, {ts: "true"}) == ("false", "session")
    assert mcp_surface.effective_setting(
        {ts: ""}, {ts: ""}, {ts: "false"}) == ("false", "template")


# --------------------------------------------------------------------------- #
# the two surfaces from one metadata source
# --------------------------------------------------------------------------- #
def test_legacy_list_is_unchanged():
    server = _make_server()
    listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert _tool_names(listed) == ["alpha", "secret", "whoami"]
    assert listed["result"]["tools"] == list(server.tools)


def test_eco_list_is_help_and_call_only():
    server = _make_server(surface=mcp_surface.ECO)
    listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert _tool_names(listed) == ["help", "call"]
    payload = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
               "params": {"name": "help", "arguments": {}}}
    catalog = _payload(server.handle(payload))
    assert catalog["surface"] == "eco"
    assert catalog["tool_count"] == 3
    families = {f["family"]: f for f in catalog["families"]}
    assert families["fam-a"]["tools"] == ["alpha", "secret"]
    assert families["fam-b"]["tools"] == ["whoami"]
    # The tool metadata read through help is the one the legacy list holds.
    tool = _payload(server.handle({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "help", "arguments": {"tool": "alpha"}},
    }))
    legacy = next(t for t in server.tools if t["name"] == "alpha")
    assert tool["description"] == legacy["description"]
    assert tool["inputSchema"] == legacy["inputSchema"]
    family = _payload(server.handle({
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": "help", "arguments": {"family": "fam-a"}},
    }))
    assert {t["name"]: t["required"] for t in family["tools"]} == {
        "alpha": ["x"], "secret": []}


def test_eco_call_dispatches_the_legacy_tool():
    server = _make_server(surface=mcp_surface.ECO)
    answer = server.handle({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": "call", "arguments": {"tool": "alpha", "arguments": {"x": 7}}},
    })
    assert _payload(answer) == {"tool": "alpha", "args": {"x": 7}}
    assert answer["result"]["isError"] is False


def test_eco_surface_refuses_unknown_and_direct_legacy_names():
    server = _make_server(surface=mcp_surface.ECO)
    for name, args in (
        ("alpha", {"x": 1}),                    # not a dispatcher call
        ("call", {"tool": "nope", "arguments": {}}),
        ("call", {"tool": "help"}),
        ("call", {"arguments": {}}),            # no tool named
        ("call", {"tool": "alpha", "arguments": "nope"}),
    ):
        answer = server.handle({
            "jsonrpc": "2.0", "id": 6, "method": "tools/call",
            "params": {"name": name, "arguments": args},
        })
        assert answer["result"]["isError"] is True, (name, args)
    # An unknown name in help is an ordinary answer payload naming the miss.
    unknown = _payload(server.handle({
        "jsonrpc": "2.0", "id": 7, "method": "tools/call",
        "params": {"name": "help", "arguments": {"tool": "nope"}},
    }))
    assert "unknown tool 'nope'" in unknown["error"]


def test_hidden_tools_stay_hidden_on_both_surfaces():
    legacy = _make_server(hide=("secret",))
    assert _tool_names(legacy.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})) == [
        "alpha", "whoami"]
    eco = _make_server(surface=mcp_surface.ECO, hide=("secret",))
    catalog = _payload(eco.handle({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "help", "arguments": {}},
    }))
    families = {f["family"]: f for f in catalog["families"]}
    assert "secret" not in families["fam-a"]["tools"]
    assert catalog["tool_count"] == 2
    refused = eco.handle({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "call", "arguments": {"tool": "secret", "arguments": {}}},
    })
    assert refused["result"]["isError"] is True


def test_eco_description_is_much_smaller_than_legacy():
    from claude_launcher import mcp_server

    legacy = mcp_surface.metrics(mcp_server.SERVER.tools_for(mcp_surface.LEGACY))
    eco = mcp_surface.metrics(mcp_server.SERVER.tools_for(mcp_surface.ECO))
    # Legacy tools grow whenever a tool is added, so no exact total is pinned.
    # 100 (~half of the current catalogue) catches an accidentally empty
    # surface while leaving room for growth; exact membership is checked by
    # name elsewhere.
    assert legacy["tools"] >= 100 and eco["tools"] == 2
    assert eco["chars"] < legacy["chars"] / 10
    assert eco["tokens"] < legacy["tokens"] / 10


def test_merged_server_eco_names_do_not_collide_with_legacy_tools():
    from claude_launcher import mcp_server

    names = {t["name"] for t in mcp_server.TOOLS}
    assert mcp_surface.HELP_TOOL not in names
    assert mcp_surface.CALL_TOOL not in names


def test_merged_server_reads_tool_search_from_the_process_env(monkeypatch):
    from claude_launcher import mcp_server

    monkeypatch.setenv(mcp_surface.TOOL_SEARCH_ENV, "false")
    assert mcp_server.SERVER.current_surface() == mcp_surface.ECO
    listed = mcp_server.SERVER.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert [t["name"] for t in listed["result"]["tools"]] == ["help", "call"]
    monkeypatch.setenv(mcp_surface.TOOL_SEARCH_ENV, "true")
    assert mcp_server.SERVER.current_surface() == mcp_surface.LEGACY


# --------------------------------------------------------------------------- #
# the HTTP endpoint records the session's surface by claunch session id
# --------------------------------------------------------------------------- #
SESSIONS = {
    "s-eco": ({"CLAUNCH_SESSION": "s-eco", mcp_surface.TOOL_SEARCH_ENV: "false"}, "/work/eco"),
    "s-legacy": ({"CLAUNCH_SESSION": "s-legacy", mcp_surface.TOOL_SEARCH_ENV: "true"}, "/work/legacy"),
}


def _headers(session, *, mcp_id=None):
    h = {mcp_endpoint.SESSION_HEADER: session,
         "Authorization": f"Bearer {mcp_forward.session_token(KEY, session)}",
         "Accept": "application/json, text/event-stream"}
    if mcp_id:
        h[mcp_endpoint.MCP_SESSION_HEADER] = mcp_id
    return h


def _surface_server():
    def alpha(args):
        return {"tool": "alpha", "args": args}

    def whoami(args):
        return {"session": rc.session()}

    servers = [
        mcp_rpc.Server(
            name="fam-a",
            tools=({"name": "alpha", "description": "alpha does A",
                    "inputSchema": {"type": "object", "properties": {}}},),
            dispatch=lambda name, args: alpha(args),
            errors=(_Errors,),
        ),
        mcp_rpc.Server(
            name="fam-b",
            tools=({"name": "whoami", "description": "who answers",
                    "inputSchema": {"type": "object", "properties": {}}},),
            dispatch=lambda name, args: whoami(args),
            errors=(_Errors,),
        ),
    ]
    return mcp_rpc.merge(
        "test", servers,
        surface_for=lambda: mcp_surface.resolve_surface(lambda name: rc.getenv(name)),
    )


def _rpc(method, msg_id=1, **params):
    return {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params}


def test_endpoint_surfaces_and_stats_by_session_id():
    rc.set_mode(rc.DAEMON)
    try:
        endpoint = mcp_endpoint.Endpoint(
            KEY, server=_surface_server, workers=2, session_source=SESSIONS.get)
        headers = _headers("s-eco")
        status, answer, extra = asyncio.run(
            endpoint.http_post(headers, _rpc("initialize", protocolVersion="2025-06-18")))
        assert status == 200
        eco_id = extra[mcp_endpoint.MCP_SESSION_HEADER]
        status, listed, _ = asyncio.run(endpoint.http_post(
            _headers("s-eco", mcp_id=eco_id), _rpc("tools/list", 2)))
        assert status == 200
        assert [t["name"] for t in listed["result"]["tools"]] == ["help", "call"]
        eco = endpoint.surface_stats("s-eco")
        assert eco["mode"] == mcp_surface.ECO
        assert eco["tools"] == 2 and eco["listings"] == 1 and eco["invalidations"] == 0
        assert eco["connected"] is True
        eco_metrics = mcp_surface.metrics(listed["result"]["tools"])
        assert eco["chars"] == eco_metrics["chars"]
        assert eco["tokens"] == eco_metrics["tokens"]

        status, answer, extra = asyncio.run(endpoint.http_post(
            _headers("s-legacy"), _rpc("initialize", protocolVersion="2025-06-18")))
        assert status == 200
        legacy_id = extra[mcp_endpoint.MCP_SESSION_HEADER]
        status, listed, _ = asyncio.run(endpoint.http_post(
            _headers("s-legacy", mcp_id=legacy_id), _rpc("tools/list", 2)))
        legacy = endpoint.surface_stats("s-legacy")
        assert legacy["mode"] == mcp_surface.LEGACY
        assert legacy["tools"] == 2 and legacy["invalidations"] == 0
        # Another session's list never mixes into this one.
        assert endpoint.surface_stats("s-eco")["mode"] == mcp_surface.ECO

        # Re-listing an unchanged surface is not an invalidation; changing
        # the session's env changes the surface and counts once.
        asyncio.run(endpoint.http_post(
            _headers("s-eco", mcp_id=eco_id), _rpc("tools/list", 3)))
        same = endpoint.surface_stats("s-eco")
        assert same["listings"] == 2 and same["invalidations"] == 0
        SESSIONS["s-eco"] = (
            {"CLAUNCH_SESSION": "s-eco", mcp_surface.TOOL_SEARCH_ENV: "true"}, "/work/eco")
        try:
            status, listed, _ = asyncio.run(endpoint.http_post(
                _headers("s-eco", mcp_id=eco_id), _rpc("tools/list", 4)))
            assert status == 200
            assert [t["name"] for t in listed["result"]["tools"]] == ["alpha", "whoami"]
            changed = endpoint.surface_stats("s-eco")
            assert changed["mode"] == mcp_surface.LEGACY
            assert changed["tools"] == 2 and changed["listings"] == 3
            assert changed["invalidations"] == 1
        finally:
            SESSIONS["s-eco"] = (
                {"CLAUNCH_SESSION": "s-eco", mcp_surface.TOOL_SEARCH_ENV: "false"}, "/work/eco")

        endpoint.forget_session("s-eco")
        assert endpoint.surface_stats("s-eco") is None
    finally:
        rc.set_mode(rc.PROCESS)


def test_eco_call_through_http_uses_the_session_tool_surface():
    rc.set_mode(rc.DAEMON)
    try:
        endpoint = mcp_endpoint.Endpoint(
            KEY, server=_surface_server, workers=2, session_source=SESSIONS.get)
        _, _, extra = asyncio.run(endpoint.http_post(
            _headers("s-eco"), _rpc("initialize", protocolVersion="2025-06-18")))
        eco_id = extra[mcp_endpoint.MCP_SESSION_HEADER]
        status, answer, _ = asyncio.run(endpoint.http_post(
            _headers("s-eco", mcp_id=eco_id),
            _rpc("tools/call", 5, name="call", arguments={"tool": "whoami", "arguments": {}})))
        assert status == 200
        assert _payload(answer) == {"session": "s-eco"}
    finally:
        rc.set_mode(rc.PROCESS)


class _RecordingPool:
    """Stand-in for a ThreadPoolExecutor that records which pool ran a call."""

    def __init__(self, label, seen):
        self.label = label
        self.seen = seen

    def submit(self, fn, *args, **kwargs):
        from concurrent.futures import Future

        self.seen.append((self.label, args[-1] if args else None))
        future = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as exc:  # noqa: BLE001 -- handed to the awaiting caller
            future.set_exception(exc)
        return future


def test_eco_call_uses_the_inner_tools_long_pool_and_name():
    from types import SimpleNamespace

    def dispatch(name, args):
        return {"tool": name, "args": args}

    def server():
        return mcp_rpc.Server(
            name="test",
            tools=(
                {"name": "wait", "description": "a long wait",
                 "inputSchema": {"type": "object", "properties": {}}},
                {"name": "whoami", "description": "a short call",
                 "inputSchema": {"type": "object", "properties": {}}},
            ),
            dispatch=dispatch,
            errors=(_Errors,),
            surface_for=lambda: mcp_surface.resolve_surface(lambda name: rc.getenv(name)),
        )

    rc.set_mode(rc.DAEMON)
    try:
        endpoint = mcp_endpoint.Endpoint(KEY, server=server, workers=1)
        seen = []
        endpoint.pool = _RecordingPool("short", seen)
        endpoint.long_pool = _RecordingPool("long", seen)
        ctx = rc.RequestContext(
            session="s-eco", cwd="/work/eco",
            env={"CLAUNCH_SESSION": "s-eco", mcp_surface.TOOL_SEARCH_ENV: "false"})
        entry = SimpleNamespace(session="s-eco", calls={})
        wait_msg = _rpc("tools/call", 1, name="call",
                        arguments={"tool": "wait", "arguments": {"seconds": 1}})
        answer = asyncio.run(endpoint._http_one(entry, ctx, wait_msg))
        assert _payload(answer) == {"tool": "wait", "args": {"seconds": 1}}
        short_msg = _rpc("tools/call", 2, name="call",
                         arguments={"tool": "whoami", "arguments": {}})
        answer = asyncio.run(endpoint._http_one(entry, ctx, short_msg))
        assert _payload(answer) == {"tool": "whoami", "args": {}}
        assert seen == [("long", "wait"), ("short", "whoami")]
    finally:
        rc.set_mode(rc.PROCESS)


def test_eco_call_envelope_checks_and_records_the_inner_tool():
    endpoint = mcp_endpoint.Endpoint(KEY, server=_surface_server, workers=1,
                                     daemon_env=lambda: {})
    token = mcp_forward.session_token(KEY, "s-eco")
    env_id = endpoint.put_env({
        "protocol": mcp_forward.PROTOCOL, "session": "s-eco", "token": token,
        "env": {"CLAUNCH_SESSION": "s-eco"},
    })["env_id"]
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "call", "arguments": {"tool": "members", "arguments": {}}}}
    body = {"protocol": mcp_forward.PROTOCOL, "session": "s-eco", "token": token,
            "env_id": env_id, "cwd": "/work/eco", "call_id": "1", "msg": msg}
    prepared = endpoint.prepare(body)
    assert prepared["tool"] == "members"
    bad = json.loads(json.dumps(body))
    bad["msg"]["params"]["arguments"]["tool"] = "wait"
    with pytest.raises(mcp_endpoint.EndpointError) as err:
        endpoint.prepare(bad)
    assert err.value.code == "not-forwarded" and "wait" in str(err.value)
