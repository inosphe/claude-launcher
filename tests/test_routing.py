"""Body routing: the spec merge, the config surface, and a real shim process.

The pure parts (:func:`routing.merge_body`, fingerprints) are cheap to assert.
The part that actually earns the tests is the process: a shim is spawned for
real, in front of a throwaway upstream, and asked to prove that the routing
field reaches that upstream — because the whole feature exists to stop a pin
from being silently dropped, and only an end-to-end request can show it isn't.
"""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from claude_launcher import credentials, profile, routing, runner, store

SPEC = {"order": ["coreweave"], "allow_fallbacks": False}


# --------------------------------------------------------------------------- #
# the pure merge
# --------------------------------------------------------------------------- #
def test_merge_adds_the_routing_field():
    out = json.loads(routing.merge_body(b'{"model":"m","max_tokens":1}', SPEC))
    assert out["provider"] == SPEC
    assert out["model"] == "m"  # and leaves everything else alone


def test_merge_keeps_an_explicit_choice():
    raw = b'{"model":"m","provider":{"order":["together"]}}'
    assert json.loads(routing.merge_body(raw, SPEC))["provider"] == {
        "order": ["together"]
    }


@pytest.mark.parametrize(
    "raw", [b"", b"not json at all", b"[1,2,3]", b'"a string"', b"\xff\xfe binary"]
)
def test_merge_passes_through_anything_that_is_not_a_json_object(raw):
    assert routing.merge_body(raw, SPEC) == raw


def test_fingerprint_ignores_key_order_but_not_content():
    a = routing.fingerprint("https://u/", {"order": ["cw"], "allow_fallbacks": False})
    b = routing.fingerprint("https://u/", {"allow_fallbacks": False, "order": ["cw"]})
    assert a == b
    assert a != routing.fingerprint("https://u/", {"order": ["other"]})
    assert a != routing.fingerprint("https://other/", {"order": ["cw"]})


def test_fingerprint_changes_with_the_shim_protocol(monkeypatch):
    """A shim keeps the code it was started with across an upgrade, so the
    protocol it speaks is part of its identity (claunch-g1m1t)."""
    now = routing.fingerprint("https://u/", SPEC)
    monkeypatch.setattr(routing, "SHIM_PROTOCOL", routing.SHIM_PROTOCOL - 1)
    assert routing.fingerprint("https://u/", SPEC) != now


def test_ports_are_derived_from_the_fingerprint(home):
    fp = routing.fingerprint("https://u/", SPEC)
    ports = routing.candidate_ports(fp)
    assert ports == routing.candidate_ports(fp)  # stable across calls
    assert len(set(ports)) == len(ports)
    assert all(1024 < p < 49152 for p in ports)  # clear of the ephemeral range


# --------------------------------------------------------------------------- #
# the config surface
# --------------------------------------------------------------------------- #
def _write_provider(routing_block=None):
    def _mutate(doc: dict) -> None:
        entry = {"env": {"ANTHROPIC_BASE_URL": "https://openrouter.ai/api/"}}
        if routing_block is not None:
            entry["routing"] = routing_block
        doc["providers"] = {"openrouter": entry}

    store.update(_mutate)


def test_spec_reads_the_provider_block(home):
    _write_provider(SPEC)
    assert routing.spec("openrouter") == SPEC
    assert routing.configured() == {"openrouter": SPEC}


def test_no_routing_block_is_not_an_error(home):
    _write_provider()
    assert routing.spec("openrouter") is None
    assert routing.configured() == {}
    assert routing.spec("nonexistent") is None


@pytest.mark.parametrize("bad", ["coreweave", [], {}, 3])
def test_a_malformed_routing_block_is_rejected(home, bad):
    _write_provider(bad)
    with pytest.raises(routing.RoutingError):
        routing.spec("openrouter")


def test_set_and_clear_round_trip(home):
    _write_provider()
    routing.set_spec("openrouter", SPEC)
    assert routing.spec("openrouter") == SPEC
    routing.set_spec("openrouter", None)
    assert routing.spec("openrouter") is None
    # and the rest of the provider survived the edit
    assert store.load()["providers"]["openrouter"]["env"]["ANTHROPIC_BASE_URL"]


def test_set_on_an_unknown_provider_is_refused(home):
    _write_provider()
    with pytest.raises(routing.RoutingError):
        routing.set_spec("nope", SPEC)


def test_routing_without_a_base_url_is_refused(home):
    with pytest.raises(routing.RoutingError):
        routing.apply({}, "openrouter", {"providers": {"openrouter": {"routing": SPEC}}})


# --------------------------------------------------------------------------- #
# sticky session affinity
# --------------------------------------------------------------------------- #
def test_affinity_is_off_by_default_and_reads_the_provider_block(home):
    _write_provider()
    assert routing.session_affinity("openrouter") is False
    store.update(lambda doc: doc["providers"]["openrouter"].update(
        {"session_affinity": True}))
    assert routing.session_affinity("openrouter") is True
    assert routing.session_affinity("nonexistent") is False


@pytest.mark.parametrize("bad", ["true", 1, [], {}])
def test_a_malformed_affinity_flag_is_rejected(home, bad):
    _write_provider()
    store.update(lambda doc: doc["providers"]["openrouter"].update(
        {"session_affinity": bad}))
    with pytest.raises(routing.RoutingError):
        routing.session_affinity("openrouter")


def test_fingerprint_ignores_the_affinity_flag(home):
    # one shim serves a provider in both flag states — the shim reads the
    # flag live, so the identity must not depend on it
    _write_provider()
    store.update(lambda doc: doc["providers"]["openrouter"].update(
        {"session_affinity": True}))
    assert routing.fingerprint("https://u/", SPEC) == routing.fingerprint(
        "https://u/", SPEC)


def test_front_passes_the_provider_to_the_shim(home, monkeypatch):
    monkeypatch.setenv("CLAUNCH_METERING", "1")  # conftest switches it off
    store.update(lambda doc: doc.setdefault("providers", {}).update({
        "fw": {"env": {"ANTHROPIC_BASE_URL": "https://api.fireworks.ai/inference"},
               "session_affinity": True}}))
    seen = {}

    def _fake_ensure(upstream, block, provider=None):
        seen["args"] = (upstream, block, provider)
        return "http://127.0.0.1:1/"

    monkeypatch.setattr(routing, "ensure_shim", _fake_ensure)
    assert routing.front("https://api.fireworks.ai/inference", "fw") == \
        "http://127.0.0.1:1/"
    assert seen["args"] == ("https://api.fireworks.ai/inference", {}, "fw")


# --------------------------------------------------------------------------- #
# a header the upstream requires to carry a session id (OpenCode Go)
# --------------------------------------------------------------------------- #
def test_session_header_is_off_by_default_and_reads_the_provider_block(home):
    _write_provider()
    assert routing.session_header("openrouter") is None
    store.update(lambda doc: doc["providers"]["openrouter"].update(
        {"session_header": "x-opencode-session"}))
    assert routing.session_header("openrouter") == "x-opencode-session"
    assert routing.session_header("nonexistent") is None


@pytest.mark.parametrize("bad", [True, "", "x opencode", "x:y", 1, []])
def test_a_malformed_session_header_is_rejected(home, bad):
    _write_provider()
    store.update(lambda doc: doc["providers"]["openrouter"].update(
        {"session_header": bad}))
    with pytest.raises(routing.RoutingError):
        routing.session_header("openrouter")


def test_anthropic_auth_header_reads_the_provider_block(home):
    _write_provider()
    assert routing.anthropic_auth_header("openrouter") is None
    store.update(lambda doc: doc["providers"]["openrouter"].update(
        {"anthropic_auth_header": "x-api-key"}))
    assert routing.anthropic_auth_header("openrouter") == "x-api-key"
    assert routing.requires_shim("openrouter") is True
    # the default spelled out is the same as absent
    store.update(lambda doc: doc["providers"]["openrouter"].update(
        {"anthropic_auth_header": "authorization"}))
    assert routing.anthropic_auth_header("openrouter") is None
    assert routing.requires_shim("openrouter") is False


@pytest.mark.parametrize("bad", [True, "", "api-key", 1])
def test_a_malformed_anthropic_auth_header_is_rejected(home, bad):
    _write_provider()
    store.update(lambda doc: doc["providers"]["openrouter"].update(
        {"anthropic_auth_header": bad}))
    with pytest.raises(routing.RoutingError):
        routing.anthropic_auth_header("openrouter")


# --------------------------------------------------------------------------- #
# the shared application of those rules (the shim and the daemon both call it)
# --------------------------------------------------------------------------- #
def _ocgo_provider(**extra):
    store.update(lambda doc: doc.setdefault("providers", {}).update({
        "ocgo": {
            "endpoints": {"openai": "https://opencode.ai/zen/go/v1"},
            "models": {"default": "deepseek-flash"},
            "session_header": "x-opencode-session",
            **extra,
        }
    }))


def test_apply_session_header_sends_the_callers_id_and_the_fallback(home):
    """The rule is one function so the shim and the daemon cannot disagree.

    The daemon's own LLM calls (:mod:`claude_launcher.daemon.briefing`) reach
    the same upstreams without a shim, so a rule that lives only in the shim
    leaves those calls rejected with the provider's own 400.
    """
    _ocgo_provider()
    headers = {"Authorization": "Bearer sk-test"}
    routing.apply_session_header(headers, "ocgo", session="s1404")
    assert headers["x-opencode-session"] == "s1404"
    # no caller id (a plain `claunch run`): the shared fallback, still sent
    other = {"Authorization": "Bearer sk-test"}
    routing.apply_session_header(other, "ocgo")
    assert other["x-opencode-session"] == routing.SESSION_HEADER_FALLBACK
    # a caller that set the header itself keeps its value
    own = {"x-opencode-session": "caller-own"}
    routing.apply_session_header(own, "ocgo", session="s1404")
    assert own["x-opencode-session"] == "caller-own"


def test_apply_session_header_is_a_no_op_without_the_rule(home):
    _write_provider()  # no session_header
    headers = {"Authorization": "Bearer sk-test"}
    routing.apply_session_header(headers, "openrouter", session="s1404")
    assert headers == {"Authorization": "Bearer sk-test"}
    # and without a provider name at all
    routing.apply_session_header(headers, "", session="s1404")
    assert headers == {"Authorization": "Bearer sk-test"}


def test_apply_anthropic_auth_moves_the_bearer_on_messages_paths_only(home):
    _ocgo_provider(anthropic_auth_header="x-api-key")
    messages = {"Authorization": "Bearer sk-test"}
    routing.apply_anthropic_auth(messages, "ocgo", path="/s/x/v1/messages")
    assert "Authorization" not in messages
    assert messages["x-api-key"] == "sk-test"
    # the OpenAI protocol keeps the bearer — this is the briefing's own path
    chat = {"Authorization": "Bearer sk-test"}
    routing.apply_anthropic_auth(chat, "ocgo", path="/v1/chat/completions")
    assert chat == {"Authorization": "Bearer sk-test"}


def test_the_two_rules_compose_for_a_messages_request(home):
    """Both rules on one request, which is what OpenCode Go needs.

    The shim and the briefing call each run them; nothing composes them for
    them, so this pins that running both in order leaves both headers.
    """
    _ocgo_provider(anthropic_auth_header="x-api-key")
    headers = {"Authorization": "Bearer sk-test"}
    routing.apply_session_header(headers, "ocgo", session="s1")
    routing.apply_anthropic_auth(headers, "ocgo", path="/v1/messages")
    assert headers["x-opencode-session"] == "s1"
    assert headers["x-api-key"] == "sk-test"


def test_apply_session_header_reads_the_live_config(home):
    """An edit reaches the very next call — the shim's live read, shared."""
    _ocgo_provider()
    headers = {}
    routing.apply_session_header(headers, "ocgo", session="s1")
    assert headers["x-opencode-session"] == "s1"
    store.update(lambda doc: doc["providers"]["ocgo"].update(
        {"session_header": "x-other-session"}))
    again = {}
    routing.apply_session_header(again, "ocgo", session="s1")
    assert again == {"x-other-session": "s1"}


def test_the_rules_raise_on_a_malformed_value(home):
    """Whoever calls them decides what a typo costs; the rules just refuse."""
    _ocgo_provider(session_header="x opencode")
    with pytest.raises(routing.RoutingError):
        routing.apply_session_header({}, "ocgo", session="s1")
    _ocgo_provider(anthropic_auth_header="api-key")
    with pytest.raises(routing.RoutingError):
        routing.apply_anthropic_auth({}, "ocgo", path="/v1/messages")


def test_the_rules_accept_a_plain_dict_as_well_as_a_cimultidict(home):
    """The shim passes ``CIMultiDict``, the briefing call a dict; both work."""
    from multidict import CIMultiDict

    _ocgo_provider(anthropic_auth_header="x-api-key")
    plain = {"Authorization": "Bearer sk-test"}
    routing.apply_session_header(plain, "ocgo", session="s1")
    routing.apply_anthropic_auth(plain, "ocgo", path="/v1/messages")
    assert plain == {"x-opencode-session": "s1", "x-api-key": "sk-test"}

    multi = CIMultiDict({"Authorization": "Bearer sk-test"})
    routing.apply_session_header(multi, "ocgo", session="s1")
    routing.apply_anthropic_auth(multi, "ocgo", path="/v1/messages")
    assert multi["x-opencode-session"] == "s1"
    assert multi["x-api-key"] == "sk-test"
    assert "Authorization" not in multi


def test_a_session_header_provider_is_fronted_with_metering_off(home, monkeypatch):
    # conftest switches metering off; the header is mandatory for the
    # upstream, so the shim must front the provider anyway
    store.update(lambda doc: doc.setdefault("providers", {}).update({
        "ocgo": {"env": {"ANTHROPIC_BASE_URL": "https://opencode.ai/zen/go"},
                 "session_header": "x-opencode-session"}}))
    seen = {}

    def _fake_ensure(upstream, block, provider=None):
        seen["args"] = (upstream, block, provider)
        return "http://127.0.0.1:1/"

    monkeypatch.setattr(routing, "ensure_shim", _fake_ensure)
    env = {"ANTHROPIC_BASE_URL": "https://opencode.ai/zen/go"}
    routing.apply(env, "ocgo")
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:1/"
    assert seen["args"] == ("https://opencode.ai/zen/go", {}, "ocgo")


# --------------------------------------------------------------------------- #
# a real shim in front of a real (throwaway) upstream
# --------------------------------------------------------------------------- #
class _Upstream:
    """Records what it was asked, answers what the test told it to."""

    def __init__(self):
        self.requests = []
        handler = self._handler()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}/api/"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _handler(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):  # keep pytest output clean
                pass

            def _record(self):
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "body": body,
                        "headers": dict(self.headers),
                    }
                )
                return body

            def do_GET(self):
                self._record()
                payload = json.dumps({"ok": True, "path": self.path}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):
                self._record()
                if self.path.endswith("/stream"):
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.send_header("transfer-encoding", "chunked")
                    self.end_headers()
                    for i in range(3):
                        chunk = f"data: {i}\n\n".encode()
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    return
                payload = json.dumps({"seen": len(outer.requests)}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        return Handler


@pytest.fixture
def upstream():
    server = _Upstream()
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def shims(home, monkeypatch):
    """Stop whatever a test started — the shim outlives the process that spawns it."""
    # Only the daemon starts shims; this test stands in for it.
    monkeypatch.setattr(routing, "_OWNER", True)
    yield
    routing.stop()


def _post(url: str, payload, content_type="application/json", timeout=20):
    data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    req = urllib.request.Request(
        url, data=data, headers={"content-type": content_type}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read()


@pytest.mark.slow_shim
def test_shim_merges_the_spec_into_what_the_upstream_receives(upstream, shims):
    base = routing.ensure_shim(upstream.url, SPEC)
    status, _ = _post(base + "v1/messages", {"model": "m", "max_tokens": 1})
    assert status == 200
    seen = upstream.requests[-1]
    assert seen["path"] == "/api/v1/messages"  # upstream path prefix preserved
    assert json.loads(seen["body"])["provider"] == SPEC


def _post_with_headers(url: str, payload: dict, headers: dict, timeout=20):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"content-type": "application/json", **headers},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read()


def _header(headers: dict, name: str):
    """Case-insensitive lookup — the upstream sees whatever case aiohttp sent."""
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None


def _write_fw_provider(affinity=None):
    def _mutate(doc: dict) -> None:
        entry = {"env": {"ANTHROPIC_BASE_URL": "https://api.fireworks.ai/"}}
        if affinity is not None:
            entry["session_affinity"] = affinity
        doc["providers"] = {"fw": entry}

    store.update(_mutate)


@pytest.mark.slow_shim
def test_shim_forwards_the_session_as_affinity_when_enabled(upstream, shims):
    _write_fw_provider(affinity=True)
    base = routing.ensure_shim(upstream.url, {}, provider="fw")
    _post_with_headers(
        base + "v1/chat/completions", {"model": "m"},
        {"X-Claunch-Session": "s1221"},
    )
    seen = upstream.requests[-1]
    # the private header is still stripped; the affinity name carries it on
    assert _header(seen["headers"], "x-claunch-session") is None
    assert _header(seen["headers"], "x-session-affinity") == "s1221"


@pytest.mark.slow_shim
def test_shim_reads_the_session_off_the_url_path_for_affinity(upstream, shims):
    _write_fw_provider(affinity=True)
    base = routing.session_url(routing.ensure_shim(upstream.url, {}, provider="fw"), "s1221")
    _post_with_headers(base + "v1/chat/completions", {"model": "m"}, {})
    seen = upstream.requests[-1]
    assert seen["path"] == "/api/v1/chat/completions"
    assert _header(seen["headers"], "x-session-affinity") == "s1221"
    # the path names the session even when a stale header says otherwise
    _post_with_headers(base + "v1/chat/completions", {"model": "m"},
                       {"X-Claunch-Session": "s1388"})
    seen = upstream.requests[-1]
    assert _header(seen["headers"], "x-claunch-session") is None
    assert _header(seen["headers"], "x-session-affinity") == "s1221"


@pytest.mark.slow_shim
def test_fork_route_shares_affinity_preserves_body_and_keeps_actual_caller(upstream, shims):
    _write_fw_provider(affinity=True)
    store.update(lambda doc: doc["providers"]["fw"].update({"session_header": "x-owner"}))
    base = routing.ensure_shim(upstream.url, {}, provider="fw")
    body = {"model": "m", "messages": [{"role": "user", "content": "common prefix"}]}
    for caller, affinity in [("parent", None), ("fork", "parent"), ("nested", "parent"),
                             ("unrelated", None)]:
        url = routing.session_url(base, caller, affinity=affinity)
        _post_with_headers(url + "v1/chat/completions", body, {})
        seen = upstream.requests[-1]
        assert seen["path"] == "/api/v1/chat/completions"
        assert json.loads(seen["body"]) == body
        assert _header(seen["headers"], "x-session-affinity") == (affinity or caller)
        assert _header(seen["headers"], "x-owner") == caller
    url = routing.session_url(base, "fork", affinity="parent")
    _post_with_headers(url + "v1/chat/completions", body, {"x-session-affinity": "explicit"})
    assert _header(upstream.requests[-1]["headers"], "x-session-affinity") == "explicit"


@pytest.mark.slow_shim
def test_spawned_forks_launch_with_family_routing_and_keep_it_on_restore(upstream, shims, tmp_path):
    from claude_launcher import spawn, transcripts
    from claude_launcher.daemon import harness

    _write_fw_provider(affinity=True)
    store.update(lambda doc: doc["providers"]["fw"].update({
        "env": {"ANTHROPIC_BASE_URL": upstream.url}, "session_header": "x-owner"}))
    prof = profile.create("family")
    store.set_profile_field("family", "provider", "fw")
    credentials.save_token(prof, "synthetic-token")
    parent = harness.normalize(harness.SessionDef(name="root", profile="family", cwd=str(tmp_path)))
    project = transcripts.project_dir(prof.config_dir, parent.cwd)
    project.mkdir(parents=True, exist_ok=True)
    (project / f"{parent.conversation_id}.jsonl").write_text("{}")
    policy = spawn.SpawnPolicy.load()
    child = spawn.check(policy, {"fork": True}, parent=parent.to_dict(), depth=0, children=0)
    child = harness.normalize(harness.SessionDef.from_dict({**child, "name": "copy"}))
    argv, env, _ = harness.build_command(child)
    assert "--fork-session" in argv
    assert child.fork_affinity == "root"
    payload = {"model": "m", "messages": [{"role": "user", "content": "common prefix"}]}
    _post_with_headers(env["ANTHROPIC_BASE_URL"] + "v1/chat/completions", payload, {})
    seen = upstream.requests[-1]
    assert _header(seen["headers"], "x-session-affinity") == "root"
    assert _header(seen["headers"], "x-owner") == "copy"
    assert json.loads(seen["body"]) == payload
    (project / f"{child.conversation_id}.jsonl").write_text("{}")
    restored = harness.SessionDef.from_dict(child.to_dict())
    _, again, _ = harness.build_command(restored, restoring=True)
    assert again["ANTHROPIC_BASE_URL"] == env["ANTHROPIC_BASE_URL"]


@pytest.mark.slow_shim
def test_shim_without_affinity_adds_no_header(upstream, shims):
    _write_fw_provider()
    base = routing.ensure_shim(upstream.url, {}, provider="fw")
    _post_with_headers(
        base + "v1/chat/completions", {"model": "m"},
        {"X-Claunch-Session": "s1221"},
    )
    seen = upstream.requests[-1]
    assert _header(seen["headers"], "x-session-affinity") is None


@pytest.mark.slow_shim
def test_shim_picks_up_a_toggle_without_a_restart(upstream, shims):
    """The point of the live read: one running shim follows the flag both ways.

    The shim caches the parsed config for ``store._DISK_TTL`` (100ms), so the
    pause after each toggle is the documented staleness bound, not a race.
    """
    _write_fw_provider()
    base = routing.ensure_shim(upstream.url, {}, provider="fw")

    def _affinity_seen():
        _post_with_headers(
            base + "v1/chat/completions", {"model": "m"},
            {"X-Claunch-Session": "s1221"},
        )
        return _header(upstream.requests[-1]["headers"], "x-session-affinity")

    assert _affinity_seen() is None
    store.update(lambda doc: doc["providers"]["fw"].update(
        {"session_affinity": True}))
    time.sleep(0.15)
    assert _affinity_seen() == "s1221"
    store.update(lambda doc: doc["providers"]["fw"].pop("session_affinity"))
    time.sleep(0.15)
    assert _affinity_seen() is None


@pytest.mark.slow_shim
def test_shim_treats_a_malformed_flag_as_off_and_keeps_serving(upstream, shims):
    _write_fw_provider(affinity="yes")
    base = routing.ensure_shim(upstream.url, {}, provider="fw")
    status, _ = _post_with_headers(
        base + "v1/chat/completions", {"model": "m"},
        {"X-Claunch-Session": "s1221"},
    )
    seen = upstream.requests[-1]
    assert status == 200  # traffic survives the config error
    assert _header(seen["headers"], "x-session-affinity") is None


@pytest.mark.slow_shim
def test_shim_respects_a_caller_supplied_affinity_header(upstream, shims):
    _write_fw_provider(affinity=True)
    base = routing.ensure_shim(upstream.url, {}, provider="fw")
    _post_with_headers(
        base + "v1/chat/completions", {"model": "m"},
        {"X-Claunch-Session": "s1221", "X-Session-Affinity": "caller-own"},
    )
    seen = upstream.requests[-1]
    assert _header(seen["headers"], "x-session-affinity") == "caller-own"


@pytest.mark.slow_shim
def test_a_legacy_static_affinity_shim_keeps_its_spawn_time_choice(
        upstream, shims):
    # --session-affinity without --provider: what an older build started. The
    # static choice stands for the shim's whole life even if config changes.
    import subprocess
    import sys

    fp = routing.fingerprint(upstream.url, {})
    port = routing.candidate_ports(fp)[3]
    routing.state_dir().mkdir(parents=True, exist_ok=True)
    log = open(routing.log_file(fp), "ab")
    child = subprocess.Popen(
        [sys.executable, "-m", "claude_launcher.routing_shim",
         "--upstream", upstream.url, "--spec", "{}", "--port", str(port),
         "--fingerprint", fp, "--session-affinity"],
        stdin=subprocess.DEVNULL, stdout=log, stderr=log,
        env=routing._shim_env(), start_new_session=True,
    )
    log.close()
    try:
        for _ in range(100):
            info = routing.health(port, timeout=0.5)
            if info is not None:
                break
            time.sleep(0.1)
        else:
            pytest.fail("the legacy shim never came up")
        _write_fw_provider()  # flag stays off in config
        _post_with_headers(
            routing.local_url(port) + "v1/chat/completions", {"model": "m"},
            {"X-Claunch-Session": "s1221"},
        )
        seen = upstream.requests[-1]
        assert _header(seen["headers"], "x-session-affinity") == "s1221"
    finally:
        child.terminate()
        child.wait(timeout=10)


@pytest.mark.slow_shim
def test_shim_leaves_non_json_and_reads_headers_through(upstream, shims):
    base = routing.ensure_shim(upstream.url, SPEC)
    _post(base + "v1/upload", b"raw-bytes", content_type="application/octet-stream")
    seen = upstream.requests[-1]
    assert seen["body"] == b"raw-bytes"

    with urllib.request.urlopen(base + "v1/models?limit=2", timeout=20) as resp:
        assert json.loads(resp.read())["path"] == "/api/v1/models?limit=2"


@pytest.mark.slow_shim
def test_shim_streams_a_response_instead_of_buffering_it(upstream, shims):
    base = routing.ensure_shim(upstream.url, SPEC)
    req = urllib.request.Request(
        base + "v1/stream",
        data=b'{"model":"m"}',
        headers={"content-type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        assert resp.headers.get("content-type") == "text/event-stream"
        assert resp.read() == b"data: 0\n\ndata: 1\n\ndata: 2\n\n"


@pytest.mark.slow_shim
def test_one_shim_serves_every_caller_of_the_same_pair(upstream, shims):
    first = routing.ensure_shim(upstream.url, SPEC)
    second = routing.ensure_shim(upstream.url, dict(reversed(list(SPEC.items()))))
    assert first == second  # same pair, same port — key order is not identity
    assert len(routing.instances()) == 1


@pytest.mark.slow_shim
def test_simultaneous_launches_converge_on_one_shim(upstream, shims):
    """The start race is the reason the port is derived rather than allocated.

    Two sessions launching at the same moment both aim at the same port; one
    wins the bind and the loser must find the winner rather than fail.
    """
    results: list = []
    barrier = threading.Barrier(4)

    def _go():
        barrier.wait()
        try:
            results.append(routing.ensure_shim(upstream.url, SPEC))
        except Exception as exc:  # recorded, so a loser's failure is visible
            results.append(exc)

    threads = [threading.Thread(target=_go) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert len(results) == 4
    assert all(isinstance(r, str) for r in results), results
    assert len(set(results)) == 1  # everyone got the same shim
    assert len(routing.instances()) == 1


@pytest.mark.slow_shim
def test_a_changed_spec_gets_its_own_shim(upstream, shims):
    first = routing.ensure_shim(upstream.url, SPEC)
    second = routing.ensure_shim(upstream.url, {"order": ["together"]})
    assert first != second
    assert len(routing.instances()) == 2


def test_a_listener_speaking_non_http_is_not_a_shim():
    """A stranger on a probed port answering raw bytes (sweep 5d86b26f:
    BadStatusLine 'J\\x00\\x00\\x00') reads as "not a shim", not as a crash."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]

    def serve():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            try:
                conn.recv(1024)
                conn.sendall(b"J\x00\x00\x00")
            finally:
                conn.close()

    threading.Thread(target=serve, daemon=True).start()
    try:
        assert routing.health(port, timeout=2.0) is None
    finally:
        srv.close()


def test_find_goes_on_past_a_non_http_listener(monkeypatch):
    """``_find`` walks the candidate ports; a stranger answering raw bytes on
    an earlier one must not stop it from reaching the shim on a later one."""
    fp = "f" * 16
    stranger = socket.socket()
    stranger.bind(("127.0.0.1", 0))
    stranger.listen(5)

    def serve():
        while True:
            try:
                conn, _ = stranger.accept()
            except OSError:
                return
            try:
                conn.recv(1024)
                conn.sendall(b"J\x00\x00\x00")
            finally:
                conn.close()

    class Shim(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"marker": routing.MARKER, "fingerprint": fp}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    shim = ThreadingHTTPServer(("127.0.0.1", 0), Shim)
    threading.Thread(target=serve, daemon=True).start()
    threading.Thread(target=shim.serve_forever, daemon=True).start()
    ports = [stranger.getsockname()[1], shim.server_address[1]]
    monkeypatch.setattr(routing, "candidate_ports", lambda _fp: ports)
    try:
        assert routing._find(fp) == ports[1]
    finally:
        shim.shutdown()
        shim.server_close()
        stranger.close()


@pytest.mark.slow_shim
def test_a_shim_from_an_older_protocol_is_not_reused(upstream, shims, monkeypatch):
    """claunch-g1m1t: after an upgrade the shim still running the old code
    answered health for the same (upstream, spec) and was handed to new
    launches, which it then answered 404 on the ``/s/<session>/`` path."""
    current = routing.SHIM_PROTOCOL
    monkeypatch.setattr(routing, "SHIM_PROTOCOL", current - 1)
    old = routing.ensure_shim(upstream.url, SPEC)
    monkeypatch.setattr(routing, "SHIM_PROTOCOL", current)

    new = routing.ensure_shim(upstream.url, SPEC)

    assert new != old
    assert len(routing.instances()) == 2
    port = int(new.rstrip("/").rsplit(":", 1)[1])
    assert routing.health(port)["protocol"] == current


@pytest.mark.slow_shim
def test_stop_reaches_a_second_shim_serving_the_same_pair(upstream, shims):
    """Records are per shim, so a duplicate cannot hide from ``stop``.

    Duplicates should no longer happen (the start claim prevents them), but one
    left behind by a crash or an older build is a loopback proxy holding a port,
    and `claunch routing` has to be able to see and end it.
    """
    routing.ensure_shim(upstream.url, SPEC)
    fp = routing.fingerprint(upstream.url, SPEC)
    stray = routing.candidate_ports(fp)[3]
    routing._spawn(upstream.url, SPEC, stray, fp, None)
    for _ in range(150):
        info = routing.health(stray, timeout=0.5)
        if info is not None:
            routing._record(fp, stray, upstream.url, SPEC, info.get("pid"))
            break
        time.sleep(0.1)
    else:
        pytest.fail("the second shim never came up")

    assert len(routing.instances()) == 2
    assert routing.stop() == [fp, fp]
    assert routing.instances() == []
    assert routing.health(stray) is None


@pytest.mark.slow_shim
def test_stop_takes_the_shim_down_and_forgets_it(upstream, shims):
    base = routing.ensure_shim(upstream.url, SPEC)
    port = int(base.rstrip("/").rsplit(":", 1)[1])
    assert routing.health(port) is not None
    assert routing.stop() == [routing.fingerprint(upstream.url, SPEC)]
    assert routing.health(port) is None
    assert routing.instances() == []


@pytest.mark.slow_shim
def test_child_env_points_claude_at_the_shim(home, upstream, shims, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    # A run outside a managed session: no session name in the base URL. The
    # suite itself often runs inside one.
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)

    def _mutate(doc: dict) -> None:
        doc["providers"] = {
            "openrouter": {
                "env": {
                    "ANTHROPIC_BASE_URL": upstream.url,
                    "ANTHROPIC_AUTH_TOKEN": "sk-or-test",
                },
                "routing": SPEC,
            }
        }

    store.update(_mutate)
    p = profile.create("work")
    credentials.save_token(p, "sk-or-stored")
    store.set_profile_field("work", "provider", "openrouter")

    env = runner.child_env(p, with_token=True)
    assert env["ANTHROPIC_BASE_URL"] == routing.ensure_shim(upstream.url, SPEC)
    assert env["ANTHROPIC_BASE_URL"].startswith("http://127.0.0.1:")
    # the auth route is untouched by routing
    assert env["ANTHROPIC_AUTH_TOKEN"] == "sk-or-stored"

    # and a request through that URL really carries the pin
    _post(env["ANTHROPIC_BASE_URL"] + "v1/messages", {"model": "m"})
    assert json.loads(upstream.requests[-1]["body"])["provider"] == SPEC


def test_child_env_leaves_a_provider_without_routing_alone(home, monkeypatch):
    """No routing block and metering switched off: the base URL is the config's.

    (With metering on — the default — every API-key provider is fronted by a
    metering shim instead; see ``test_metering``.)
    """
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    _write_provider()
    store.update(lambda doc: doc.__setitem__("metering", False))
    p = profile.create("work")
    credentials.save_token(p, "sk-or-stored")
    store.set_profile_field("work", "provider", "openrouter")
    env = runner.child_env(p, with_token=True)
    assert env["ANTHROPIC_BASE_URL"] == "https://openrouter.ai/api/"


def _write_ocgo_provider(header="x-opencode-session"):
    store.update(lambda doc: doc.__setitem__("providers", {"ocgo": {
        "env": {"ANTHROPIC_BASE_URL": "https://opencode.ai/zen/go"},
        "session_header": header}}))


@pytest.mark.slow_shim
def test_shim_sends_the_session_under_the_required_header(upstream, shims):
    _write_ocgo_provider()
    base = routing.ensure_shim(upstream.url, {}, provider="ocgo")
    _post_with_headers(base + "v1/messages", {"model": "m"},
                       {"X-Claunch-Session": "s1404"})
    seen = upstream.requests[-1]
    assert _header(seen["headers"], "x-claunch-session") is None
    assert _header(seen["headers"], "x-opencode-session") == "s1404"
    # without a session name (claunch run / validate outside the daemon) the
    # header still goes out, since the upstream refuses a request without it
    _post_with_headers(base + "v1/messages", {"model": "m"}, {})
    assert _header(upstream.requests[-1]["headers"], "x-opencode-session") == \
        routing.SESSION_HEADER_FALLBACK
    # a caller that set the header itself wins
    _post_with_headers(base + "v1/messages", {"model": "m"},
                       {"X-Claunch-Session": "s1404",
                        "X-Opencode-Session": "caller-own"})
    assert _header(upstream.requests[-1]["headers"], "x-opencode-session") == \
        "caller-own"


@pytest.mark.slow_shim
def test_shim_sends_the_url_path_session_under_the_required_header(upstream, shims):
    store.update(lambda doc: doc.__setitem__("providers", {"ocgo": {
        "env": {"ANTHROPIC_BASE_URL": "https://opencode.ai/zen/go"},
        "session_header": "x-opencode-session",
        "anthropic_auth_header": "x-api-key"}}))
    base = routing.session_url(routing.ensure_shim(upstream.url, {}, provider="ocgo"), "s1404")
    _post_with_headers(base + "v1/messages", {"model": "m"},
                       {"Authorization": "Bearer sk-test"})
    seen = upstream.requests[-1]
    assert seen["path"] == "/api/v1/messages"
    assert _header(seen["headers"], "x-opencode-session") == "s1404"
    # the Messages-only auth move still sees a Messages path under the prefix
    assert _header(seen["headers"], "x-api-key") == "sk-test"


@pytest.mark.slow_shim
def test_shim_treats_a_malformed_session_header_as_off(upstream, shims):
    _write_ocgo_provider(header="x opencode")
    base = routing.ensure_shim(upstream.url, {}, provider="ocgo")
    status, _ = _post_with_headers(base + "v1/messages", {"model": "m"},
                                   {"X-Claunch-Session": "s1404"})
    assert status == 200
    assert _header(upstream.requests[-1]["headers"], "x-opencode-session") is None


def _post_as(url: str, headers: dict):
    req = urllib.request.Request(
        url, data=b'{"model":"m"}',
        headers={"content-type": "application/json", **headers}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.status


@pytest.mark.slow_shim
def test_shim_moves_the_bearer_to_x_api_key_on_messages_only(upstream, shims):
    store.update(lambda doc: doc.__setitem__("providers", {"ocgo": {
        "env": {"ANTHROPIC_BASE_URL": "https://opencode.ai/zen/go"},
        "anthropic_auth_header": "x-api-key"}}))
    base = routing.ensure_shim(upstream.url, {}, provider="ocgo")
    bearer = {"Authorization": "Bearer sk-test"}
    # Claude Code: Anthropic Messages (and its count_tokens) read x-api-key
    for path in ("v1/messages", "v1/messages/count_tokens"):
        assert _post_as(base + path, bearer) == 200
        seen = upstream.requests[-1]["headers"]
        assert _header(seen, "authorization") is None
        assert _header(seen, "x-api-key") == "sk-test"
    # pi: chat completions keeps the bearer, which is what that path reads
    _post_as(base + "v1/chat/completions", bearer)
    seen = upstream.requests[-1]["headers"]
    assert _header(seen, "authorization") == "Bearer sk-test"
    assert _header(seen, "x-api-key") is None
