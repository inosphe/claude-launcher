"""The daemon owns the routing shims (claunch-19liw.2.3).

Outside the daemon a shim is asked for, never started; the daemon starts the
shims its config wants, keeps the ones a live user holds, and retires the
rest once nothing needs them.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import _wallclock
from claude_launcher import daemon_client, routing, store
from claude_launcher.daemon import shims as shims_mod


@pytest.fixture
def owner(home, monkeypatch):
    """This test process stands in for the daemon."""
    monkeypatch.setenv("CLAUNCH_METERING", "1")
    monkeypatch.setattr(routing, "_OWNER", True)
    yield
    routing.stop()


#: A shim is found by its fingerprint's ports, not by the home it was recorded
#: in, so two xdist workers (or two sessions' runs) asking for the same
#: upstream share one shim and one's teardown stops the other's. Upstreams a
#: test starts and retires carry this process's own suffix.
_RUN = os.urandom(3).hex()


def _upstream(name: str) -> str:
    return f"https://{name}-{_RUN}.example/anthropic"


def _providers(**upstreams):
    def _mutate(doc):
        doc["providers"] = {
            name: {"env": {"ANTHROPIC_BASE_URL": url, "ANTHROPIC_AUTH_TOKEN": "sk-x"}}
            for name, url in upstreams.items()
        }

    store.update(_mutate)


# --------------------------------------------------------------------------- #
# outside the daemon: look up, never start
# --------------------------------------------------------------------------- #
def test_outside_the_daemon_a_missing_shim_is_an_error_and_nothing_is_spawned(home, monkeypatch):
    monkeypatch.setattr(routing, "_spawn", lambda *a, **k: pytest.fail("only the daemon spawns"))
    monkeypatch.setattr(daemon_client, "connect", lambda: None)
    with pytest.raises(routing.ShimUnavailable, match="daemon"):
        routing.ensure_shim(_upstream("u"), {})


def test_outside_the_daemon_metering_does_not_fall_back_to_the_upstream(home, monkeypatch):
    monkeypatch.setenv("CLAUNCH_METERING", "1")
    monkeypatch.setattr(routing, "_spawn", lambda *a, **k: pytest.fail("only the daemon spawns"))
    monkeypatch.setattr(daemon_client, "connect", lambda: None)
    _providers(deepseek=_upstream("d"))
    with pytest.raises(routing.ShimUnavailable):
        routing.front(_upstream("d"), "deepseek")


def test_outside_the_daemon_the_shim_is_asked_of_the_daemon(home, monkeypatch):
    calls = []

    class _Client:
        def post(self, path, body, **kw):
            calls.append((path, body))
            return {"url": "http://127.0.0.1:31600/"}

    monkeypatch.setattr(routing, "_spawn", lambda *a, **k: pytest.fail("only the daemon spawns"))
    monkeypatch.setattr(daemon_client, "connect", lambda: _Client())
    assert routing.ensure_shim(_upstream("u"), {"order": ["x"]}, "p") == "http://127.0.0.1:31600/"
    (path, body), = calls
    assert path == routing.ENSURE_API
    assert body["upstream"] == _upstream("u") and body["spec"] == {"order": ["x"]}
    assert body["provider"] == "p" and isinstance(body["pid"], int)


def test_outside_the_daemon_a_running_shim_is_used_when_the_daemon_is_down(owner, monkeypatch):
    url = routing.ensure_shim(_upstream("u"), {})
    monkeypatch.setattr(routing, "_OWNER", False)
    monkeypatch.setattr(daemon_client, "connect", lambda: None)
    monkeypatch.setattr(routing, "_spawn", lambda *a, **k: pytest.fail("only the daemon spawns"))
    assert routing.ensure_shim(_upstream("u"), {}) == url


# --------------------------------------------------------------------------- #
# the daemon: one shim per provider, replaced on a config change
# --------------------------------------------------------------------------- #
def test_reconcile_starts_one_shim_per_provider_and_no_duplicates(owner):
    _providers(a=_upstream("a"), b=_upstream("b"))
    shims_mod.reconcile_once(None)
    shims_mod.reconcile_once(None)
    live = routing.instances()
    assert sorted(i["upstream"] for i in live) == [_upstream("a"), _upstream("b")]


def test_a_config_change_starts_the_new_shim_and_retires_the_old_once_unused(owner):
    _providers(a=_upstream("a"))
    routing.reconcile([])
    (old,) = routing.instances()
    routing.add_user(old["port"], session="s1")

    _providers(a=_upstream("a2"))
    later = time.time() + routing.GRACE_S + 1
    routing.reconcile(["s1"], now=later)
    upstreams = sorted(i["upstream"] for i in routing.instances())
    # the new one is up, the old one stays while s1 (launched against it) lives
    assert upstreams == [_upstream("a"), _upstream("a2")]

    result = routing.reconcile([], now=later)
    assert result["retired"] == [f"{old['fingerprint']}:{old['port']}"]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and routing.health(old["port"]) is not None:
        time.sleep(0.05)
    assert [i["upstream"] for i in routing.instances()] == [_upstream("a2")]


def test_a_new_shim_is_not_retired_within_the_grace(owner):
    url = routing.ensure_shim(_upstream("launch-only"), {})
    assert routing.reconcile([])["retired"] == []
    assert routing.health(int(url.rsplit(":", 1)[1].strip("/"))) is not None


def test_a_session_on_the_shim_is_registered_as_its_user(owner):
    url = routing.ensure_shim(_upstream("u"), {})
    env = {"ANTHROPIC_BASE_URL": url}
    routing.apply_session(env, "s42")
    port = routing._port_of(url)
    assert routing._load_users()[str(port)]["sessions"] == ["s42"]
    # kept while s42 lives, past the grace
    assert routing.reconcile(["s42"], now=time.time() + routing.GRACE_S + 1)["retired"] == []
    assert routing._load_users()[str(port)]["sessions"] == ["s42"]


def test_a_session_registered_during_a_pass_is_kept_and_its_shim_not_retired(owner, monkeypatch):
    # A shim the config does not want (a Pi or dynamic route) that a new
    # session attaches to while a reconcile pass is running: the pass took its
    # users snapshot before the session existed (s1404 review of 723b944c).
    url = routing.ensure_shim(_upstream("launch-only"), {})
    port = routing._port_of(url)
    real_instances = routing.instances

    def _instances_while_a_session_launches():
        rows = real_instances()
        routing.add_user(port, session="late")  # harness.build_command -> apply_session
        return rows

    monkeypatch.setattr(routing, "instances", _instances_while_a_session_launches)
    later = time.time() + routing.GRACE_S + 1
    assert routing.reconcile([], now=later)["retired"] == []
    assert routing._load_users()[str(port)]["sessions"] == ["late"]
    monkeypatch.setattr(routing, "instances", real_instances)
    # the next pass sees "late" alive and keeps it
    assert routing.reconcile(["late"], now=later)["retired"] == []
    assert routing.health(port) is not None
    # and once it has ended, the shim goes
    assert routing.reconcile([], now=later)["retired"] == [f"{routing.fingerprint(_upstream("launch-only"), {})}:{port}"]


def test_a_shim_handed_out_again_is_within_the_grace(owner):
    url = routing.ensure_shim(_upstream("launch-only"), {})
    port = routing._port_of(url)
    fp = routing.fingerprint(_upstream("launch-only"), {})
    record = routing._record_file(fp, port)
    data = routing._read_json(record)
    data["ensured"] = time.time() - routing.GRACE_S - 5  # handed out long ago
    record.write_text(__import__("json").dumps(data), encoding="utf-8")
    routing.ensure_shim(_upstream("launch-only"), {})  # a launch takes it again
    assert routing.reconcile([])["retired"] == []


def test_a_pass_cannot_retire_a_shim_between_its_lookup_and_its_stamp(owner, monkeypatch):
    # s1424 review of fac43725: the reuse path found the shim, a pass retired
    # it on the old "ensured" stamp, and the launch got the URL of a shim
    # that then stopped. The pass runs in its own thread, as in the daemon.
    import threading

    url = routing.ensure_shim(_upstream("launch-only"), {})
    port = routing._port_of(url)
    fp = routing.fingerprint(_upstream("launch-only"), {})
    record = routing._record_file(fp, port)
    data = routing._read_json(record)
    data["ensured"] = time.time() - routing.GRACE_S - 5  # handed out long ago
    record.write_text(__import__("json").dumps(data), encoding="utf-8")

    real_find = routing._find
    result = {}
    pass_ = threading.Thread(target=lambda: result.update(routing.reconcile([])))

    def _find_then_a_pass(fp_):
        found = real_find(fp_)
        if not pass_.is_alive() and not result:
            pass_.start()
            pass_.join(timeout=2)  # long enough for an unguarded pass to retire it
        return found

    monkeypatch.setattr(routing, "_find", _find_then_a_pass)
    assert routing.ensure_shim(_upstream("launch-only"), {}) == url
    routing.apply_session({"ANTHROPIC_BASE_URL": url}, "s-new")
    pass_.join(timeout=10)
    assert result["retired"] == []
    assert routing.health(port) is not None


def test_a_shim_told_to_stop_is_not_handed_out(home, monkeypatch):
    fp = routing.fingerprint(_upstream("u"), {})
    port = routing.candidate_ports(fp)[0]
    monkeypatch.setattr(routing, "_port_free", lambda p: p != port)
    info = {"marker": routing.MARKER, "fingerprint": fp, "inflight": 1}
    monkeypatch.setattr(routing, "health", lambda p, timeout=0.6: dict(info) if p == port else None)
    assert routing._find(fp) == port
    info["stopping"] = True
    assert routing._find(fp) is None


@pytest.mark.skipif(__import__("os").name == "nt", reason="POSIX TIME_WAIT rule")
def test_a_port_left_in_time_wait_by_an_exited_shim_reads_free(home):
    # The shim closes each health probe's connection first, so its port keeps
    # a TIME_WAIT after it exits; tests that start and stop shims back to back
    # ran out of the eight candidate ports that way.
    import socket

    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen()
    port = server.getsockname()[1]
    client = socket.create_connection(("127.0.0.1", port))
    conn, _ = server.accept()
    conn.close()  # the server side closes first -> TIME_WAIT on ``port``
    client.recv(1)
    client.close()
    server.close()
    assert routing._port_free(port)
    # a live listener still reads taken
    live = socket.socket()
    live.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    live.bind(("127.0.0.1", port))
    live.listen()
    try:
        assert not routing._port_free(port)
    finally:
        live.close()


def test_the_ensure_api_registers_the_asking_process(owner):
    url = shims_mod._ensure_for({"upstream": _upstream("u"), "spec": {}, "pid": 4242})
    assert routing._load_users()[str(routing._port_of(url))]["pids"] == [4242]


def test_a_shim_from_an_older_build_is_never_retired(owner, monkeypatch):
    # No ``inflight`` in its health answer: it cannot say whether it is mid-stream.
    assert routing.retire({"port": 31999, "fingerprint": "x"}) is False


def test_an_idle_only_shutdown_waits_for_the_request_in_flight(home):
    import asyncio

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher import routing_shim

    async def run():
        app = routing_shim.build_app("https://u.example/", {}, "fp")
        app["stop"] = asyncio.Event()
        async with TestClient(TestServer(app)) as client:
            assert (await (await client.get(routing.HEALTH_PATH)).json())["stopping"] is False
            app["inflight"] = 1  # a stream still going through
            resp = await client.post(routing.SHUTDOWN_PATH + "?when=idle")
            assert (await resp.json())["inflight"] == 1
            # still serving that stream, but no longer handed out
            assert (await (await client.get(routing.HEALTH_PATH)).json())["stopping"] is True
            await asyncio.sleep(0.1)
            assert not app["stop"].is_set()
            app["inflight"] = 0
            resp = await client.post(routing.SHUTDOWN_PATH + "?when=idle")
            assert "stopped" in await resp.json()
            await asyncio.sleep(0.1)
            assert app["stop"].is_set()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# tests leave no shim behind (claunch-19liw.2.5)
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# the first pass waits for the boot's restore (claunch-esmr3)
# --------------------------------------------------------------------------- #
def test_no_reconcile_pass_runs_before_the_fleet_is_restored(owner, monkeypatch):
    """A pass during restore sees no sessions and retires their shims.

    On 2026-10-24 and again on 2026-10-25 the boot's first pass ran seconds
    ahead of ``adopted ... s1736``, pruned s1736's shim users and stopped the
    shim that session was still talking to. Its process then hung on connect
    (a closed loopback port here times out instead of being refused) and
    retried ``Request timed out.`` until it was restarted (claunch-esmr3).
    """
    import asyncio

    calls = []
    monkeypatch.setattr(shims_mod, "reconcile_once",
                        lambda manager: calls.append(("pass", len(calls))) or
                        {"started": [], "retired": [], "errors": []})
    # the second pass is the one the test would wait RECONCILE_S for
    monkeypatch.setattr(routing, "RECONCILE_S", 0.05)

    async def run():
        app = {"boot": {"phase": "restoring"}, "shims_manager": None}
        task = asyncio.get_running_loop().create_task(shims_mod._loop(app))
        try:
            await asyncio.sleep(0.2)
            assert calls == [], "a pass ran while the boot was still restoring"
            app["boot"]["phase"] = "ready"
            for _ in range(100):
                if len(calls) >= 2:
                    break
                await asyncio.sleep(0.05)
            assert len(calls) >= 2, "the pass never ran after the restore finished"
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run())


def test_the_boot_wait_gives_up_and_reconciles_anyway(owner, monkeypatch):
    """A restore that never finishes must not hold the shims forever."""
    import asyncio

    monkeypatch.setattr(shims_mod, "BOOT_WAIT_S", 0.1)
    calls = []
    monkeypatch.setattr(shims_mod, "reconcile_once",
                        lambda manager: calls.append(1) or
                        {"started": [], "retired": [], "errors": []})
    monkeypatch.setattr(routing, "RECONCILE_S", 0.05)

    async def run():
        app = {"boot": {"phase": "restoring"}, "shims_manager": None}
        task = asyncio.get_running_loop().create_task(shims_mod._loop(app))
        try:
            for _ in range(100):
                if calls:
                    break
                await asyncio.sleep(0.05)
            assert calls, "the pass never ran after the boot wait expired"
            assert app["boot"]["phase"] == "restoring", "the wait must not end the boot"
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run())


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot delete the state directory while the shim holds its log open")
def test_a_shim_a_test_started_is_reaped_even_when_its_record_is_gone(owner, spawned_shims):
    import shutil

    routing.ensure_shim(_upstream("reap"), {})
    (child,) = spawned_shims
    # The temp home the record lived in is gone: routing.stop() is blind,
    # which is how two test shims outlived their run.
    shutil.rmtree(routing.state_dir())
    assert routing.stop() == []
    assert child.poll() is None
    spawned_shims.reap()
    assert child.poll() is not None


# --------------------------------------------------------------------------- #
# idle stop and on-demand start (claunch-k0cs6.2)
# --------------------------------------------------------------------------- #
def _daemon_set(**keys):
    store.update(lambda doc: doc.setdefault("daemon", {}).update(keys))


def _wait_gone(port: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and routing.health(port) is not None:
        time.sleep(0.05)
    return routing.health(port) is None


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


class _Upstream:
    """A throwaway loopback upstream: answers JSON, and holds a stream open
    on ``/slow`` until the test releases it."""

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_POST(self):
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append((self.path, body))
                if self.path.endswith("/slow"):
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.send_header("transfer-encoding", "chunked")
                    self.end_headers()
                    chunk = b"data: 0\n\n"
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    self.wfile.flush()
                    outer.started.set()
                    outer.release.wait(10)
                    chunk = b"data: 1\n\n"
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                    return
                payload = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}/api/"

    def close(self) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def echo_upstream():
    server = _Upstream()
    try:
        yield server
    finally:
        server.close()


def _post(url: str, payload, timeout: float = 20):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        url, data=data, headers={"content-type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read()


def test_the_shim_reports_its_last_request_and_health_probes_do_not_move_it(home, monkeypatch):
    import asyncio

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher import routing_shim

    clock = _wallclock.set_wall_clock(monkeypatch, routing_shim, start=1000.0)

    async def run():
        up = web.Application()
        up.router.add_route(
            "*", "/{tail:.*}", lambda request: web.json_response({"ok": True}))
        async with TestServer(up) as upstream:
            app = routing_shim.build_app(str(upstream.make_url("/")) + "api/", {}, "fp")
            app["stop"] = asyncio.Event()
            async with TestClient(TestServer(app)) as client:
                first = (await (await client.get(routing.HEALTH_PATH)).json())["last_activity"]
                assert first == 1000.0  # stamped when the shim started
                clock.now = 1050.0
                again = (await (await client.get(routing.HEALTH_PATH)).json())["last_activity"]
                assert again == 1000.0  # health polling is not a request
                clock.now = 1100.0
                resp = await client.post("/v1/messages", json={"model": "m"})
                assert resp.status == 200
                after = (await (await client.get(routing.HEALTH_PATH)).json())["last_activity"]
                assert after == 1100.0
                # A status probe and a pending idle-only shutdown are not
                # requests either.
                clock.now = 1200.0
                app["inflight"] = 1
                await client.post(routing.SHUTDOWN_PATH + "?when=idle")
                app["inflight"] = 0
                pending = (await (await client.get(routing.HEALTH_PATH)).json())
                assert pending["stopping"] is True
                assert pending["last_activity"] == 1100.0

    asyncio.run(run())


def test_a_wanted_shim_idles_out_and_reconcile_does_not_restart_it_until_requested(owner):
    _providers(a=_upstream("idle-a"))
    _daemon_set(routing_shim_idle_minutes=0.01)  # 0.6 s
    routing.reconcile([])
    (shim,) = routing.instances()
    fp, port = shim["fingerprint"], shim["port"]
    assert shim["last_activity"] is not None

    later = time.time() + routing.GRACE_S + 30
    result = routing.reconcile([], now=later)
    assert result["idle_stopped"] == [f"{fp}:{port}"]
    assert result["retired"] == [f"{fp}:{port}"]
    assert _wait_gone(port)
    assert routing._idle_file(str(fp)).exists()

    # The config still wants it, yet the next passes leave it down.
    again = routing.reconcile([], now=later + 30)
    assert again["started"] == [] and again["retired"] == []
    assert routing.instances() == []

    # A config change is a new fingerprint and does start its shim.
    _providers(a=_upstream("idle-a2"))
    changed = routing.reconcile([], now=later + 60)
    assert changed["started"] == [routing.fingerprint(_upstream("idle-a2"), {})]
    assert [i["upstream"] for i in routing.instances()] == [_upstream("idle-a2")]


def test_an_idle_stopped_shim_starts_again_on_demand_and_serves_requests(owner, echo_upstream, monkeypatch):
    _providers(a=echo_upstream.url)
    _daemon_set(routing_shim_idle_minutes=0.01)
    routing.reconcile([])
    (first,) = routing.instances()
    fp = first["fingerprint"]

    routing.reconcile([], now=time.time() + routing.GRACE_S + 30)
    assert _wait_gone(first["port"])
    assert routing._idle_file(str(fp)).exists()

    # The daemon's ensure API path a launch goes through.
    url = shims_mod._ensure_for(
        {"upstream": echo_upstream.url, "spec": {}, "pid": os.getpid()})
    assert not routing._idle_file(str(fp)).exists()
    live = routing.health(routing._port_of(url))
    assert live is not None and live["fingerprint"] == fp
    assert live["pid"] != first["pid"]

    # The re-request is served right away.
    status, body = _post(url + "v1/messages", {"model": "m"})
    assert status == 200 and json.loads(body)["ok"] is True

    # While the ensuring process lives the shim is not idle-stopped; once it
    # is gone (and past the idle timeout) it goes again.
    routing.reconcile([], now=time.time() + routing.GRACE_S + 60)
    assert routing.health(routing._port_of(url)) is not None
    monkeypatch.setattr(routing, "_pid_alive", lambda pid: False)
    stopped = routing.reconcile([], now=time.time() + routing.GRACE_S + 120)
    assert stopped["idle_stopped"] == [f"{fp}:{routing._port_of(url)}"]


def test_daemon_unreachable_fallback_registers_the_caller_so_the_shim_is_not_idle_stopped(owner, monkeypatch):
    """A launch whose daemon probe comes back empty still receives a live
    shim URL; that caller must be recorded as a user, or idle stop would close
    the port the live process keeps using."""
    _providers(a=_upstream("idle-fallback"))
    _daemon_set(routing_shim_idle_minutes=0.01)
    routing.reconcile([])
    (shim,) = routing.instances()
    fp, port = shim["fingerprint"], shim["port"]

    monkeypatch.setattr(routing, "_OWNER", False)
    monkeypatch.setattr(daemon_client, "connect", lambda: None)
    url = routing.ensure_shim(_upstream("idle-fallback"), {})
    assert routing._port_of(url) == port
    users = routing._load_users()
    assert os.getpid() in (users.get(str(port)) or {}).get("pids", [])

    result = routing.reconcile([], now=time.time() + routing.GRACE_S + 30)
    assert result["retired"] == []
    assert routing.health(port) is not None

    monkeypatch.setattr(routing, "_pid_alive", lambda pid: False)
    stopped = routing.reconcile([], now=time.time() + routing.GRACE_S + 60)
    assert stopped["idle_stopped"] == [f"{fp}:{port}"]
    assert _wait_gone(port)


def test_idle_stop_keeps_a_live_session_and_live_process_in_use_shim_up(owner, monkeypatch):
    _providers(a=_upstream("idle-c"))
    _daemon_set(routing_shim_idle_minutes=0.01)
    routing.reconcile([])
    (shim,) = routing.instances()
    port = shim["port"]
    later = time.time() + routing.GRACE_S + 30

    routing.add_user(port, session="s9")
    assert routing.reconcile(["s9"], now=later)["retired"] == []
    assert routing.health(port) is not None

    routing.add_user(port, pid=os.getpid())
    assert routing.reconcile([], now=later)["retired"] == []
    assert routing.health(port) is not None

    # Both the session and the process are gone: the shim idles out.
    monkeypatch.setattr(routing, "_pid_alive", lambda pid: False)
    result = routing.reconcile([], now=later)
    assert result["idle_stopped"] == [f"{shim['fingerprint']}:{port}"]
    assert _wait_gone(port)


def test_health_polling_does_not_extend_the_idle_timer(owner):
    _providers(a=_upstream("idle-d"))
    _daemon_set(routing_shim_idle_minutes=0.01)
    routing.reconcile([])
    (shim,) = routing.instances()
    first = routing.health(shim["port"])["last_activity"]
    for _ in range(5):
        assert routing.instances()  # the status view's health probe
        time.sleep(0.02)
    assert routing.health(shim["port"])["last_activity"] == first

    # Even though health was polled just now, the last real request is old.
    later = time.time() + routing.GRACE_S + 30
    assert routing.reconcile([], now=later)["idle_stopped"]


def test_idle_stop_is_off_when_the_setting_is_zero(owner):
    _providers(a=_upstream("idle-e"))
    _daemon_set(routing_shim_idle_minutes=0)
    routing.reconcile([])
    (shim,) = routing.instances()
    result = routing.reconcile([], now=time.time() + routing.GRACE_S + 3600)
    assert result["retired"] == []
    assert routing.health(shim["port"]) is not None


def test_idle_timeout_reads_the_daemon_setting(home):
    assert routing.idle_timeout({}) == 600.0  # the default: 10 minutes
    assert routing.idle_timeout({"daemon": {"routing_shim_idle_minutes": 0}}) == 0.0
    assert routing.idle_timeout({"daemon": {"routing_shim_idle_minutes": 2}}) == 120.0
    assert routing.idle_timeout({"daemon": {"routing_shim_idle_minutes": None}}) == 0.0
    assert routing.idle_timeout({"daemon": {"routing_shim_idle_minutes": "no"}}) == 0.0


def test_a_wanted_shim_that_cannot_report_its_last_request_is_not_idle_stopped(owner, monkeypatch):
    _providers(a=_upstream("idle-f"))
    _daemon_set(routing_shim_idle_minutes=0.01)
    routing.reconcile([])
    (shim,) = routing.instances()
    old_build = {k: v for k, v in shim.items() if k != "last_activity"}
    monkeypatch.setattr(routing, "instances", lambda: [dict(old_build)])
    result = routing.reconcile([], now=time.time() + routing.GRACE_S + 30)
    assert result["retired"] == []
    assert routing.health(shim["port"]) is not None


def test_an_in_flight_stream_keeps_its_shim_and_a_new_request_spins_a_fresh_one(owner, echo_upstream, monkeypatch):
    """The critical path: no stream is cut by idle stop, and a request that
    arrives while the old shim is still draining runs on a new shim without
    colliding on the port."""
    url = routing.ensure_shim(echo_upstream.url, {})
    port = routing._port_of(url)
    fp = routing.fingerprint(echo_upstream.url, {})
    _daemon_set(routing_shim_idle_minutes=0.01)

    box = {}

    def stream():
        req = urllib.request.Request(
            url + "v1/slow", data=b'{"model":"m"}',
            headers={"content-type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                box["status"] = resp.status
                box["body"] = resp.read()
        except Exception as exc:  # noqa: BLE001 - reported in the assertion
            box["error"] = exc

    reader = threading.Thread(target=stream, daemon=True)
    reader.start()
    assert echo_upstream.started.wait(10), "the stream never reached the upstream"
    assert _wait_until(lambda: (routing.health(port) or {}).get("inflight") == 1)

    # 1. reconcile leaves a shim with a request in flight alone.
    later = time.time() + routing.GRACE_S + 30
    assert routing.reconcile([], now=later)["retired"] == []
    assert routing.health(port)["inflight"] == 1

    # 2. Even a retire sent while the stream is in flight is only a request to
    #    stop once idle: the shim stays up and the stream continues.
    inflight_info = dict(routing.health(port), port=port)
    assert routing.retire(inflight_info) is True
    assert routing.health(port)["stopping"] is True
    time.sleep(0.2)
    assert routing.health(port) is not None

    # 3. The shim is idle-stopped (as reconcile would leave it); a demand
    #    arriving now starts a new shim on another port and clears the marker.
    routing._mark_idle(fp, port)
    url2 = routing.ensure_shim(echo_upstream.url, {})
    port2 = routing._port_of(url2)
    assert port2 != port
    assert not routing._idle_file(fp).exists()
    live2 = routing.health(port2)
    assert live2 is not None and live2["fingerprint"] == fp
    assert live2["pid"] != routing.health(port)["pid"]

    # The new shim serves a request now, while the old stream is still running.
    status, body = _post(url2 + "v1/messages", {"model": "m"})
    assert status == 200 and json.loads(body)["ok"] is True

    # 4. The old stream finishes intact and the old shim then exits.
    echo_upstream.release.set()
    reader.join(timeout=10)
    assert "error" not in box, box
    assert box["status"] == 200
    assert box["body"] == b"data: 0\n\ndata: 1\n\n"
    assert _wait_gone(port)

    assert routing.health(port2) is not None
