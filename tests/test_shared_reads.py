"""One answer per read, however many dashboards ask (claunch-jkvpv).

What :mod:`daemon.shared_reads` promises: reads of the same path and query
that arrive together run the route once, a finished answer is served again
for ``max_age`` seconds, an accepted write the route's rule names drops it at
once (and one it does not name leaves it), a failure is never kept, and with
``max_age`` 0 -- an app built without the daemon's configuration -- every
read runs the route as before.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import store
from claude_launcher.daemon import api as api_mod
from claude_launcher.daemon import shared_reads
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.shared_reads import Invalidation, SharedReads

BEARER = {"Authorization": "Bearer sekrit"}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Counted:
    """A test route that counts its runs and can be held open."""

    def __init__(self) -> None:
        self.runs = 0
        self.status = 200
        self.gate: asyncio.Event | None = None
        self.started = asyncio.Event()

    async def __call__(self, request):
        self.runs += 1
        run = self.runs
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.status != 200:
            return api_mod.json_error(self.status, "refused")
        return api_mod.json_response({"run": run, "q": dict(request.query)})


async def _ok(request):
    return api_mod.json_response({"ok": True})


async def _refuse(request):
    return api_mod.json_error(409, "no")


RULES = {
    "counted": Invalidation(
        prefixes=("/api/_test/w",), excluded=frozenset({"/api/_test/w/typing"}),
    ),
}


async def _serve(max_age=4.0, clock=None, routes=None):
    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    app = build_app(mgr, "sekrit", started_at=time.monotonic(),
                    shared_read_max_age=max_age)
    if clock is not None:
        app["shared_reads"] = SharedReads(max_age, clock=clock, rules=RULES)
    counted = Counted()
    app.router.add_get("/api/_test/counted", shared_reads.shared("counted")(counted))
    # Before the variable route, which would otherwise answer it.
    app.router.add_post("/api/_test/w/typing", _ok)
    app.router.add_post("/api/_test/w/{x}", _ok)
    app.router.add_post("/api/_test/w/{x}/refuse", _refuse)
    app.router.add_post("/api/_test/elsewhere", _ok)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client, counted


async def _get(client, path):
    resp = await client.get(path, headers=BEARER)
    return resp.status, await resp.json()


def test_reads_that_arrive_together_run_the_route_once(home):
    async def run():
        client, counted = await _serve(clock=Clock())
        try:
            counted.gate = asyncio.Event()
            reads = [asyncio.ensure_future(_get(client, "/api/_test/counted"))
                     for _ in range(5)]
            await counted.started.wait()
            await asyncio.sleep(0.05)
            counted.gate.set()
            answers = await asyncio.gather(*reads)
            assert counted.runs == 1
            assert all(a == (200, {"run": 1, "q": {}}) for a in answers)
            stats = client.app["shared_reads"].stats()["routes"]["counted"]
            assert stats["computes"] == 1 and stats["joins"] == 4
        finally:
            await client.close()

    asyncio.run(run())


def test_a_finished_answer_is_served_until_max_age_then_built_again(home):
    async def run():
        clock = Clock()
        client, counted = await _serve(clock=clock)
        try:
            assert (await _get(client, "/api/_test/counted"))[1]["run"] == 1
            clock.now += 3.9
            assert (await _get(client, "/api/_test/counted"))[1]["run"] == 1
            clock.now += 0.2
            assert (await _get(client, "/api/_test/counted"))[1]["run"] == 2
            assert counted.runs == 2
            assert client.app["shared_reads"].stats()["routes"]["counted"]["hits"] == 1
        finally:
            await client.close()

    asyncio.run(run())


def test_the_key_is_path_and_query_in_any_order(home):
    async def run():
        client, counted = await _serve(clock=Clock())
        try:
            await _get(client, "/api/_test/counted?a=1&b=2")
            await _get(client, "/api/_test/counted?b=2&a=1")
            assert counted.runs == 1
            _, other = await _get(client, "/api/_test/counted?a=2&b=2")
            assert counted.runs == 2 and other["q"] == {"a": "2", "b": "2"}
        finally:
            await client.close()

    asyncio.run(run())


def test_a_named_write_drops_the_answer_and_others_leave_it(home):
    async def run():
        client, counted = await _serve(clock=Clock())
        try:
            await _get(client, "/api/_test/counted")
            # Not named by the rule, a refused write, and the typing route the
            # rule excludes: the stored answer stays.
            for path in ("/api/_test/elsewhere", "/api/_test/w/x/refuse",
                         "/api/_test/w/typing"):
                await client.post(path, headers=BEARER)
                await _get(client, "/api/_test/counted")
            assert counted.runs == 1
            # A batch is a POST too, and only ever a read.
            await client.post("/api/batch", headers=BEARER,
                              json={"paths": ["/api/health"]})
            await _get(client, "/api/_test/counted")
            assert counted.runs == 1
            resp = await client.post("/api/_test/w/x", headers=BEARER)
            assert resp.status == 200
            assert (await _get(client, "/api/_test/counted"))[1]["run"] == 2
            stats = client.app["shared_reads"].stats()["routes"]["counted"]
            assert stats["invalidations"] == 1
            assert stats["invalidated_by"] == {"/api/_test/w/{x}": 1}
        finally:
            await client.close()

    asyncio.run(run())


def test_a_failed_answer_is_not_kept(home):
    async def run():
        client, counted = await _serve(clock=Clock())
        try:
            counted.status = 503
            assert (await _get(client, "/api/_test/counted"))[0] == 503
            assert (await _get(client, "/api/_test/counted"))[0] == 503
            counted.status = 200
            assert (await _get(client, "/api/_test/counted"))[0] == 200
            assert counted.runs == 3
        finally:
            await client.close()

    asyncio.run(run())


def test_a_write_during_the_build_keeps_the_answer_out_of_the_store(home):
    """The readers already waiting get the answer they waited for; the next
    reader does not join that build, and nothing built before the write is
    served after it."""

    async def run():
        client, counted = await _serve(clock=Clock())
        try:
            counted.gate = asyncio.Event()
            first = asyncio.ensure_future(_get(client, "/api/_test/counted"))
            await counted.started.wait()
            await client.post("/api/_test/w/x", headers=BEARER)
            second = asyncio.ensure_future(_get(client, "/api/_test/counted"))
            await asyncio.sleep(0.05)
            counted.gate.set()
            assert (await first)[1]["run"] == 1
            assert (await second)[1]["run"] == 2
            assert (await _get(client, "/api/_test/counted"))[1]["run"] == 2
            assert counted.runs == 2
        finally:
            await client.close()

    asyncio.run(run())


def test_off_by_default_every_read_runs_the_route(home):
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        counted = Counted()
        app.router.add_get("/api/_test/counted", shared_reads.shared("counted")(counted))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            assert app["shared_reads"].enabled is False
            for _ in range(3):
                await _get(client, "/api/_test/counted")
            assert counted.runs == 3
        finally:
            await client.close()

    asyncio.run(run())


def test_the_daemon_turns_it_on_and_wraps_the_polled_routes(home):
    assert store.DAEMON_DEFAULTS["shared_read_max_age"] == shared_reads.DEFAULT_MAX_AGE
    assert api_mod.h_sessions_list.shared_read == "sessions"
    assert api_mod.h_beads_queues.shared_read == "beads-queues"
    assert api_mod.h_profiles.shared_read == "profiles"
    assert set(shared_reads.INVALIDATES) == {"sessions", "beads-queues", "profiles",
                                             "threads-rail"}
    # The rail's handler is a closure of threads_api.install, so its name is
    # read off the route the app registers rather than off a module attribute
    # (claunch-628aj).
    assert shared_reads.PER_NAME_MAX_AGE["threads-rail"] <= shared_reads.DEFAULT_MAX_AGE
    # The rail has no builder, which is why its override is the plain ceiling
    # ``read`` uses for it. If a prebuild target for the rail is ever added,
    # the ceiling becomes the warmed keys' fallback window and the clock test
    # below (``test_a_name_with_no_builder_keeps_its_own_ceiling``) would be
    # measuring the other branch -- so this pairing is pinned here.
    targets = {t.name for t in api_mod.shared_prebuild_targets()}
    assert "threads-rail" not in targets


def test_a_name_with_no_builder_keeps_its_own_ceiling(home):
    """claunch-628aj review: a name the builder never builds had its override
    ignored -- ``read`` used the base max_age for every key while ``stats()``
    reported the override (measured: 1.5 s reported, 4 s served). A name with
    no builder has no warmed keys, so its override is the ceiling the request
    path actually uses. The builder-having names keep the other meaning of the
    override, which ``test_a_key_the_builder_does_not_warm_keeps_the_base_max_age``
    holds."""

    async def run():
        clock = Clock()
        client, reads, handler = await _serve_prebuilt(
            max_age=4.0, clock=clock, prebuild=False, overrides={"counted": 1.5})
        try:
            await _get(client, "/api/_test/counted")
            stats = reads.stats()["routes"]["counted"]
            assert stats["computes"] == 1, stats
            assert stats["prebuilt"] is False, stats
            # The reported value is the one the read path uses, not a constant
            # that happens to match it.
            assert stats["max_age"] == 1.5, stats
            clock.now += 1.4               # inside the override: served again
            await _get(client, "/api/_test/counted")
            assert reads.stats()["routes"]["counted"]["computes"] == 1
            clock.now += 0.2               # 1.6 s: past the override, short of 4 s
            await _get(client, "/api/_test/counted")
            stats = reads.stats()["routes"]["counted"]
            # Before the fix this stayed 1 here and only moved at 4.1 s.
            assert stats["computes"] == 2, stats
        finally:
            await client.close()

    asyncio.run(run())


def test_every_route_a_rule_names_is_a_registered_write(home):
    """A renamed route must not leave a rule silently matching nothing."""

    async def build():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        return build_app(mgr, "sekrit", started_at=time.monotonic())

    app = asyncio.run(build())
    writes = {
        route.resource.canonical
        for route in app.router.routes()
        if route.method not in shared_reads.READ_METHODS and route.method != "*"
        and route.resource is not None
    }
    for name, rule in shared_reads.INVALIDATES.items():
        for template in rule.exact | rule.excluded:
            assert template in writes, (name, template)
        for prefix in rule.prefixes:
            assert any(rule.matches(t) for t in writes if t.startswith(prefix)), (name, prefix)
    sessions = shared_reads.INVALIDATES["sessions"]
    assert sessions.matches("/api/sessions/{name}/kill")
    assert not sessions.matches("/api/sessions/{name}/keys")
    assert not sessions.matches("/api/mesh/{mesh}/messages")
    queues = shared_reads.INVALIDATES["beads-queues"]
    assert queues.matches("/api/beads/{id}/assign")
    assert queues.matches("/api/cflow2/approve")
    assert queues.matches("/api/sessions/{name}/children")
    assert not queues.matches("/api/sessions/{name}/keys")
    assert not queues.matches("/api/window/acquire")
    assert not queues.matches("/api/batch")
    profiles = shared_reads.INVALIDATES["profiles"]
    assert profiles.matches("/api/profiles/permission-mode")
    assert profiles.matches("/api/profiles/pi-tui-mode")
    assert profiles.matches("/api/harnesses/{name}/models")
    assert profiles.matches("/api/install/apply")
    assert not profiles.matches("/api/sessions/{name}/keys")
    assert not profiles.matches("/api/batch")
    # Everything the rail draws is a thread row, a message or a guest
    # (claunch-628aj) -- opening, writing, inviting, answering a gate.
    rail = shared_reads.INVALIDATES["threads-rail"]
    assert rail.matches("/api/threads")
    assert rail.matches("/api/threads/{id}/messages")
    assert rail.matches("/api/threads/{id}/asks/{seq}/answer")
    assert rail.matches("/api/threads/{id}/guests")
    assert not rail.matches("/api/sessions")
    assert not rail.matches("/api/batch")
    # and the route itself is registered through the shared wrapper
    handlers = {route.resource.canonical: route.handler
                for route in app.router.routes() if route.resource is not None}
    assert getattr(handlers["/api/threads/rail"], "shared_read", None) == "threads-rail"


def test_shared_session_list_reads_equal_the_direct_get_on_every_path(home):
    """The session list through batch and the control socket, shared, is the
    same answer as the direct GET -- and one run serves all three."""

    async def run():
        client, _ = await _serve(max_age=60.0)
        try:
            path = "/api/sessions?view=rail&state=current"
            resp = await client.get(path, headers=BEARER)
            direct = await resp.json()
            batch = await (await client.post("/api/batch", headers=BEARER,
                                             json={"paths": [path]})).json()
            async with client.ws_connect("/api/control/ws", headers=BEARER) as ws:
                await ws.receive()  # init
                await ws.send_json({"type": "read", "id": 1, "paths": [path]})
                while True:
                    msg = json.loads((await asyncio.wait_for(ws.receive(), 10)).data)
                    if msg.get("type") == "read_result":
                        break
            assert batch["answers"][path] == direct
            assert msg["answers"][path] == direct
            stats = (await (await client.get("/api/shared-reads", headers=BEARER)).json())
            routes = stats["routes"]["sessions"]
            assert stats["enabled"] is True
            assert routes["computes"] == 1 and routes["hits"] == 2
        finally:
            await client.close()

    asyncio.run(run())


def test_the_profile_listing_is_built_once_and_dropped_by_a_profile_write(home):
    """Every dashboard that boots or opens the new-session form reads
    ``/api/profiles``; on the live daemon that read held 36.5% of the event
    loop (claunch-8utpv). Two reads inside ``max_age`` build it once; an
    accepted write to a profile route builds it again on the next read."""

    async def run():
        client, _ = await _serve(max_age=60.0)
        try:
            first = await _get(client, "/api/profiles")
            second = await _get(client, "/api/profiles")
            assert first == second and first[0] == 200
            reads = client.server.app["shared_reads"]
            assert reads.stats()["routes"]["profiles"]["computes"] == 1
            assert reads.stats()["routes"]["profiles"]["hits"] == 1
            reads.wrote("POST", "/api/profiles/permission-mode", 200)
            await _get(client, "/api/profiles")
            assert reads.stats()["routes"]["profiles"]["computes"] == 2
        finally:
            await client.close()

    asyncio.run(run())


# -- precompute / builder thread (claunch-0ephi.10) -------------------------


class _Stable:
    """A route that always answers the same bytes, so backoff is observable."""

    def __init__(self) -> None:
        self.runs = 0

    async def __call__(self, request):
        self.runs += 1
        return api_mod.json_response({"ok": True, "runs": 1})


class _Boom:
    def __init__(self) -> None:
        self.runs = 0

    async def __call__(self, request):
        self.runs += 1
        raise RuntimeError("this build always fails")


class _AliveBuilder:
    """A stand-in for the builder thread: ``is_alive`` true, nothing runs."""

    def is_alive(self) -> bool:
        return True

    def stop(self) -> None:
        pass

    def join(self, timeout=None) -> None:
        pass


async def _serve_prebuilt(*, max_age=4.0, clock=None, handler=None,
                          path="/api/_test/counted", prebuild=True,
                          overrides=None, variants=(), windows=()):
    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    app = build_app(mgr, "sekrit", started_at=time.monotonic(),
                    shared_read_max_age=max_age)
    handler = handler or _Stable()
    target = shared_reads.PrebuildTarget(
        name="counted", handler=handler,
        specs=(shared_reads.Prebuild("counted", path),),
        variants=tuple(variants), windows=tuple(windows))
    reads = SharedReads(max_age, clock=clock or time.monotonic, rules=RULES,
                        overrides={} if overrides is None else overrides,
                        prebuild=(target,) if prebuild else ())
    app["shared_reads"] = reads
    app.router.add_get(path, shared_reads.shared("counted")(handler))
    client = TestClient(TestServer(app))
    await client.start_server()
    return client, reads, handler


async def _wait_until(predicate, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return False


def test_the_builder_warms_the_poll_and_the_request_hits_it(home):
    """The warmup build publishes the dashboard's own key; a request for it is
    a hit and does not run the route (the mutation this test holds: remove the
    prebuild spec and the request computes instead)."""

    async def run():
        client, reads, handler = await _serve_prebuilt()
        try:
            reads.start_builder(client.app)
            assert await _wait_until(
                lambda: reads.stats()["routes"]["counted"]["prebuilds"] >= 1)
            # The builder recorded the daemon's loop: a prebuild answer's
            # branch read is scheduled there, from the builder's own thread.
            assert reads.daemon_loop is asyncio.get_running_loop()
            before = reads.stats()["routes"]["counted"]
            status, answer = await _get(client, "/api/_test/counted")
            after = reads.stats()["routes"]["counted"]
            assert status == 200 and answer["ok"] is True
            assert after["computes"] == before["computes"] == 0
            assert after["hits"] == before["hits"] + 1
            assert after["stored"] == 1 and after["builder_alive"] is True
            assert after["publish_age_s"] is not None
        finally:
            reads.stop_builder()
            await client.close()

    asyncio.run(run())


def test_without_a_prebuild_spec_the_same_request_computes(home):
    """The prebuilt path is what makes the request free -- not some other
    cache. With no spec the route runs, which is the pre-change behaviour."""

    async def run():
        client, reads, handler = await _serve_prebuilt(prebuild=False)
        try:
            # No spec and no builder: the route runs, as before this feature.
            await _get(client, "/api/_test/counted")
            stats = reads.stats()["routes"]["counted"]
            assert stats["prebuilt"] is False
            assert stats["computes"] == 1 and stats["hits"] == 0
        finally:
            await client.close()

    asyncio.run(run())


def test_the_sessions_fallback_ceiling_is_per_name(home):
    reads = SharedReads(4.0, overrides=shared_reads.PER_NAME_MAX_AGE)
    assert reads.max_age_for("sessions") == shared_reads.HARD_STALE
    assert shared_reads.HARD_STALE == 300.0
    # The queues answer outlives one build: its prebuild cycle measured 7.25 s
    # while the global expiry is 4 s, so most polls rebuilt it on the request
    # path (claunch-udhfx). The bound it must clear is now two, the 5 s poll
    # and the 7.25 s cycle.
    assert reads.max_age_for("beads-queues") == shared_reads.QUEUES_MAX_AGE
    assert reads.max_age_for("beads-queues") > 7.25
    assert shared_reads.QUEUES_MAX_AGE > reads.max_age
    assert reads.max_age_for("profiles") == 4.0       # the global value, kept
    # The mutation this holds: drop the override and sessions falls back to
    # the poll's four seconds, shorter than its 8.1 s build.
    plain = SharedReads(4.0, overrides={})
    assert plain.max_age_for("sessions") == 4.0
    assert plain.max_age_for("beads-queues") == 4.0


def test_the_prebuild_keys_are_the_dashboards_own_polls(home):
    targets = {t.name: t for t in api_mod.shared_prebuild_targets()}
    assert set(targets) == {"sessions", "beads-queues"}
    session_specs = targets["sessions"].specs
    assert any(
        s.path == "/api/sessions" and dict(s.query) == {"view": "rail", "state": "current"}
        for s in session_specs), session_specs
    assert targets["beads-queues"].specs[0].path == "/api/beads/queues"
    # /api/beads (the fleet view) is not precomputed: its reader is the
    # five-minute collector (claunch-0ephi.12).
    assert all(t.name != "beads-fleet" for t in targets.values())
    # The handler is the inner one, so a build never re-enters the read path.
    assert targets["sessions"].handler is api_mod._sessions_list.__wrapped__
    # The rail's project filter is a variant, not a warmed key (claunch-qs9ii):
    # the builder pays nothing for it, the request path serves it for the
    # longer window -- and no other query of the route is widened with it.
    variants = targets["sessions"].variants
    assert any(
        v.path == "/api/sessions" and ("view", "rail") in v.query
        and v.variable == ("project",) for v in variants), variants
    assert all(v.path == "/api/sessions" for v in variants)
    assert not any(
        v.matches(("sessions", "/api/sessions",
                   (("state", "all"), ("view", "rail"))))
        for v in variants)
    assert all(
        v.max_age == shared_reads.VARIANT_MAX_AGE for v in variants)
    # What app.js actually polls, read from the client source.
    source = (Path(api_mod.__file__).parent.parent / "web" / "static" / "app.js").read_text()
    assert "/api/sessions?view=rail&state=" in source
    assert '/api/beads/queues"' in source


def test_a_write_serves_the_previous_bytes_while_the_builder_rebuilds(home):
    """Rule 3a: an invalidation wakes the builder but does not drop what a
    reader is holding -- the next request must not wait for a build."""

    async def run():
        clock = Clock()
        client, reads, handler = await _serve_prebuilt(clock=clock)
        try:
            reads._app = client.app
            reads._builder = _AliveBuilder()
            key = ("counted", "/api/_test/counted", ())
            reads.publish("counted", key, api_mod.json_response({"ok": True}))
            reads.wrote("POST", "/api/_test/w/{x}", 200)
            status, answer = await _get(client, "/api/_test/counted")
            stats = reads.stats()["routes"]["counted"]
            assert status == 200 and answer["ok"] is True
            assert stats["invalidations"] == 1
            assert stats["computes"] == 0 and stats["hits"] == 1
            assert stats["stored"] == 1          # not dropped
        finally:
            await client.close()

    asyncio.run(run())


def test_a_live_builder_serves_regardless_of_age_and_a_dead_one_falls_back(home):
    """The parent's rule: freshness is the builder's liveness, not an age.
    Alive + 120 s old is served; alive + 301 s (past HARD_STALE) builds; no
    builder at all builds."""

    async def run():
        clock = Clock()
        client, reads, handler = await _serve_prebuilt(max_age=4.0, clock=clock)
        try:
            reads._app = client.app
            reads._builder = _AliveBuilder()
            key = ("counted", "/api/_test/counted", ())
            reads.publish("counted", key, api_mod.json_response({"ok": True}))
            clock.now += 120
            await _get(client, "/api/_test/counted")
            stats = reads.stats()["routes"]["counted"]
            assert stats["computes"] == 0 and stats["hits"] == 1, stats
            clock.now += 181          # 301 s since the last publish
            await _get(client, "/api/_test/counted")
            stats = reads.stats()["routes"]["counted"]
            assert stats["computes"] == 1 and stats["fallbacks"] == 1, stats
            reads._builder = None     # no builder registered at all
            clock.now += 10
            await _get(client, "/api/_test/counted")
            stats = reads.stats()["routes"]["counted"]
            assert stats["computes"] == 2 and stats["fallbacks"] == 2, stats
        finally:
            await client.close()

    asyncio.run(run())


def test_a_key_the_builder_does_not_warm_is_rebuilt_after_a_write(home):
    """The builder's exemption covers its own keys only (claunch-0ephi.10,
    the review's finding). Another key of the same name -- the archive/active
    rail views -- is stored by the request path and rebuilt by nobody, so a
    write must invalidate it, and its miss is a compute, not a fallback."""

    async def run():
        clock = Clock()
        client, reads, handler = await _serve_prebuilt(
            clock=clock, overrides={"counted": shared_reads.HARD_STALE})
        try:
            reads._app = client.app
            reads._builder = _AliveBuilder()
            reads.publish("counted", ("counted", "/api/_test/counted", ()),
                          api_mod.json_response({"ok": True}))
            other = "/api/_test/counted?view=rail&state=all"
            status, answer = await _get(client, other)
            assert status == 200
            stats = reads.stats()["routes"]["counted"]
            assert stats["computes"] == 1 and stats["fallbacks"] == 0, stats
            reads.wrote("POST", "/api/_test/w/{x}", 200)
            # The builder's own key keeps its bytes (rule 3a) ...
            status, answer = await _get(client, "/api/_test/counted")
            stats = reads.stats()["routes"]["counted"]
            assert stats["hits"] == 1 and stats["computes"] == 1, stats
            # ... while the key it does not warm is built again, not served.
            status, answer = await _get(client, other)
            stats = reads.stats()["routes"]["counted"]
            assert status == 200
            assert stats["computes"] == 2, stats
            assert stats["fallbacks"] == 0, stats
        finally:
            await client.close()

    asyncio.run(run())


def test_a_key_the_builder_does_not_warm_keeps_the_base_max_age(home):
    """The per-name HARD_STALE ceiling belongs to the keys the builder warms.
    Another key of the same name expires at the base max_age, so it is not
    held for five minutes behind a write (the review's finding)."""

    async def run():
        clock = Clock()
        client, reads, handler = await _serve_prebuilt(
            max_age=4.0, clock=clock,
            overrides={"counted": shared_reads.HARD_STALE})
        try:
            reads._app = client.app
            reads._builder = _AliveBuilder()
            reads.publish("counted", ("counted", "/api/_test/counted", ()),
                          api_mod.json_response({"ok": True}))
            other = "/api/_test/counted?view=rail&state=all"
            await _get(client, other)
            assert reads.stats()["routes"]["counted"]["computes"] == 1
            clock.now += 5          # past the base 4 s, far short of 300 s
            await _get(client, other)
            stats = reads.stats()["routes"]["counted"]
            assert stats["computes"] == 2, stats
            assert stats["fallbacks"] == 0, stats
        finally:
            await client.close()

    asyncio.run(run())


def test_a_variant_key_is_served_past_the_base_ceiling(home):
    """A declared variant -- the rail with ``?project=`` (claunch-qs9ii) --
    is the request path's answer, served for VARIANT_MAX_AGE rather than the
    base max_age. The mutation this holds: drop the variant declaration and
    the key is rebuilt after 4 s, on every poll of a 5 s poller."""

    async def run():
        clock = Clock()
        client, reads, handler = await _serve_prebuilt(
            clock=clock,
            variants=(shared_reads.Variant(
                "/api/_test/counted", (("view", "rail"),), variable=("project",)),))
        try:
            reads._app = client.app
            reads._builder = _AliveBuilder()
            path = "/api/_test/counted?view=rail&project=claunch"
            await _get(client, path)
            assert reads.stats()["routes"]["counted"]["computes"] == 1
            clock.now += 5          # past the base 4 s, inside the 12 s window
            await _get(client, path)
            stats = reads.stats()["routes"]["counted"]
            assert stats["computes"] == 1 and stats["hits"] == 1, stats
            clock.now += 8          # past VARIANT_MAX_AGE (13 s since the build)
            await _get(client, path)
            assert reads.stats()["routes"]["counted"]["computes"] == 2
        finally:
            await client.close()

    asyncio.run(run())


def test_a_variant_key_is_served_through_a_write_within_its_window(home):
    """The parent's landing condition: inside the variant's window a session
    write bumps the generation, and the stored answer is still served. The
    cost is the documented staleness -- at most VARIANT_MAX_AGE seconds -- not
    a rebuild on the next poll (claunch-qs9ii)."""

    async def run():
        clock = Clock()
        client, reads, handler = await _serve_prebuilt(
            clock=clock,
            variants=(shared_reads.Variant(
                "/api/_test/counted", (("view", "rail"),), variable=("project",)),))
        try:
            reads._app = client.app
            reads._builder = _AliveBuilder()
            path = "/api/_test/counted?view=rail&project=claunch"
            await _get(client, path)
            reads.wrote("POST", "/api/_test/w/{x}", 200)
            clock.now += 5
            await _get(client, path)
            stats = reads.stats()["routes"]["counted"]
            assert stats["computes"] == 1 and stats["hits"] == 1, stats
        finally:
            await client.close()

    asyncio.run(run())


def test_a_key_outside_the_variant_family_keeps_the_base_rules(home):
    """The variant names the parameters that may vary (``project``); any other
    parameter keeps the base ceiling, so ``state=all`` is not widened with it
    (the review's finding, claunch-0ephi.10)."""

    async def run():
        clock = Clock()
        client, reads, handler = await _serve_prebuilt(
            clock=clock,
            variants=(shared_reads.Variant(
                "/api/_test/counted", (("view", "rail"),), variable=("project",)),))
        try:
            reads._app = client.app
            reads._builder = _AliveBuilder()
            other = "/api/_test/counted?view=rail&state=all"
            await _get(client, other)
            assert reads.stats()["routes"]["counted"]["computes"] == 1
            clock.now += 5          # past the base 4 s, inside the variant window
            await _get(client, other)
            stats = reads.stats()["routes"]["counted"]
            assert stats["computes"] == 2, stats
        finally:
            await client.close()

    asyncio.run(run())


def test_a_target_nobody_reads_holds_the_longest_gap(home):
    """No read within READER_IDLE: every build is stretched to MAX_IDLE, even
    though the bytes change every time (a live rail's bytes always do, which
    is why the same-bytes backoff alone never fired -- claunch-0ephi.14). A
    write drops the gap back to MIN_GAP and marks the target woken."""

    clock = Clock()
    handler = _Stable()
    target = shared_reads.PrebuildTarget(
        name="counted", handler=handler,
        specs=(shared_reads.Prebuild("counted", "/api/_test/counted"),))
    reads = SharedReads(4.0, clock=clock, rules=RULES, overrides={}, prebuild=(target,))
    reads._app = object()
    reads._builder = _AliveBuilder()
    state = reads._builder_states["counted"]
    loop = asyncio.new_event_loop()
    try:
        for _ in range(6):
            reads._run_target(state, loop)
    finally:
        loop.close()
    stats = reads.stats()["routes"]["counted"]
    assert state.interval == shared_reads.MAX_IDLE == 30.0
    assert stats["prebuilds"] == 6
    assert stats["prebuild_skipped"] == 6     # nobody read a single one
    assert stats["last_hit_age_s"] is None
    assert stats["build_seconds_median"] is not None
    reads.wrote("POST", "/api/_test/w/{x}", 200)
    assert state.interval == shared_reads.MIN_GAP
    assert state.woken is True


def test_a_watched_builder_waits_for_the_next_read(home):
    """While someone reads the key, a build schedules no successor of its own:
    it waits out MAX_IDLE and the next read pulls it forward. That is what
    keeps prebuilds at or below the number of reads -- a rebuild every MIN_GAP
    while a dashboard polled every five seconds produced 4.8 builds per read
    (claunch-0ephi.14)."""

    clock = Clock()
    handler = _Stable()
    target = shared_reads.PrebuildTarget(
        name="counted", handler=handler,
        specs=(shared_reads.Prebuild("counted", "/api/_test/counted"),))
    reads = SharedReads(4.0, clock=clock, rules=RULES, overrides={}, prebuild=(target,))
    reads._app = object()
    reads._builder = _AliveBuilder()
    reads._counters["counted"].last_hit = clock.now
    state = reads._builder_states["counted"]
    loop = asyncio.new_event_loop()
    try:
        for _ in range(4):
            reads._run_target(state, loop)
    finally:
        loop.close()
    stats = reads.stats()["routes"]["counted"]
    assert state.interval == shared_reads.MAX_IDLE
    assert state.next_at == clock.now + shared_reads.MAX_IDLE
    assert stats["prebuild_skipped"] == 0
    assert stats["last_hit_age_s"] == 0.0


def test_a_woken_build_schedules_no_successor_of_its_own(home):
    """A write's build brings the store forward once and then settles like
    any other: ``elapsed + MIN_GAP`` would build again for bytes nothing
    changed since, once per write (claunch-0ephi.14.1). The next write wakes
    it and the next read pulls it forward, so MAX_IDLE holds afterwards."""

    clock = Clock()
    handler = _Stable()
    target = shared_reads.PrebuildTarget(
        name="counted", handler=handler,
        specs=(shared_reads.Prebuild("counted", "/api/_test/counted"),))
    reads = SharedReads(4.0, clock=clock, rules=RULES, overrides={}, prebuild=(target,))
    reads._app = object()
    reads._builder = _AliveBuilder()
    reads._counters["counted"].last_hit = clock.now  # a reader is active
    state = reads._builder_states["counted"]
    loop = asyncio.new_event_loop()
    try:
        reads.wrote("POST", "/api/_test/w/{x}", 200)
        assert state.woken is True
        reads._run_target(state, loop)
    finally:
        loop.close()
    assert state.woken is False
    assert state.next_at == clock.now + shared_reads.MAX_IDLE


def test_a_read_of_an_unwarmed_key_does_not_count_as_a_reader(home):
    """The builder follows reads of the keys it warms. A key it does not warm
    (``state=ended`` and the like) is the request path's own and never takes a
    prebuilt answer, so counting it as a reader would keep the builder awake
    for no one (the review's finding, claunch-0ephi.14)."""

    async def run():
        clock = Clock()
        client, reads, handler = await _serve_prebuilt(clock=clock)
        try:
            state = reads._builder_states["counted"]
            state.interval = shared_reads.MAX_IDLE
            state.next_at = clock.now + shared_reads.MAX_IDLE
            await _get(client, "/api/_test/counted?view=all")
            counters = reads._counters["counted"]
            assert counters.last_hit is None
            assert state.interval == shared_reads.MAX_IDLE
            assert state.next_at == clock.now + shared_reads.MAX_IDLE
            # The warmed key's own read is the signal.
            await _get(client, "/api/_test/counted")
            assert counters.last_hit == clock.now
            assert state.interval == shared_reads.MIN_GAP
            assert state.next_at <= clock.now + shared_reads.MIN_GAP
        finally:
            await client.close()

    asyncio.run(run())


def test_a_read_pulls_the_next_build_forward_and_restarts_the_backoff(home):
    """A read is the builder's second signal beside a write: ``next_at`` comes
    to within MIN_GAP and the interval starts over, so an idle target is
    followed within a second of the first poll (claunch-0ephi.14)."""

    async def run():
        clock = Clock()
        client, reads, handler = await _serve_prebuilt(clock=clock)
        try:
            state = reads._builder_states["counted"]
            state.interval = shared_reads.MAX_IDLE
            state.next_at = clock.now + shared_reads.MAX_IDLE
            await _get(client, "/api/_test/counted")
            assert state.interval == shared_reads.MIN_GAP
            assert state.next_at <= clock.now + shared_reads.MIN_GAP
            assert reads._counters["counted"].last_hit == clock.now
            # The pull never delays a build that was already due sooner.
            clock.now += 0.25
            await _get(client, "/api/_test/counted")
            assert state.next_at <= clock.now + shared_reads.MIN_GAP
        finally:
            await client.close()

    asyncio.run(run())


def test_the_builder_runs_on_its_own_loop_and_leaves_the_daemons_alone(home):
    """Rule 4: a build never runs on the daemon's loop, and what it leaves in
    the store is the store the daemon reads."""

    async def run():
        loops = []

        async def _route(request):
            loops.append(asyncio.get_running_loop())
            return api_mod.json_response({"ok": True, "runs": 1})

        client, reads, handler = await _serve_prebuilt(handler=_route)
        try:
            main = asyncio.get_running_loop()
            reads.start_builder(client.app)
            assert await _wait_until(
                lambda: reads.stats()["routes"]["counted"]["prebuilds"] >= 1)
            reads.stop_builder()
            assert loops and all(loop is not main for loop in loops), loops
            stats = reads.stats()["routes"]["counted"]
            assert stats["stored"] == 1
            assert stats["builder_alive"] is False
            # The daemon's loop still runs and still sees the stored answer.
            await asyncio.sleep(0)
            status, answer = await _get(client, "/api/_test/counted")
            assert status == 200 and answer["ok"] is True
            assert reads.stats()["routes"]["counted"]["computes"] == 0
        finally:
            await client.close()

    asyncio.run(run())


def test_a_failed_build_publishes_nothing_and_the_builder_keeps_trying(home):
    async def run():
        client, reads, handler = await _serve_prebuilt(handler=_Boom())
        try:
            reads.start_builder(client.app)
            assert await _wait_until(lambda: handler.runs >= 2, timeout=15.0)
            stats = reads.stats()["routes"]["counted"]
            assert stats["prebuilds"] == 0 and stats["stored"] == 0
            assert reads.builder_alive() is True
            assert stats["build_seconds_last"] is not None
        finally:
            reads.stop_builder()
            await client.close()

    asyncio.run(run())


def test_stop_builder_ends_the_thread(home):
    async def run():
        client, reads, handler = await _serve_prebuilt()
        try:
            reads.start_builder(client.app)
            assert await _wait_until(
                lambda: reads.stats()["routes"]["counted"]["prebuilds"] >= 1)
            reads.stop_builder()
            assert reads.builder_alive() is False
            assert reads._builder is None
            assert reads.stats()["routes"]["counted"]["builder_alive"] is False
        finally:
            await client.close()

    asyncio.run(run())


# -- how the answer was made, on the answer (claunch-11lz6) -----------------
#
# A reader of a slow `GET /api/sessions` (the key the builder does not warm)
# could not tell the 2.7 s request-path build from network latency. Every
# answer now says which path it took, and the value has to name the same
# event the route's counters count: `served` = `hits`, `computed` =
# `computes`, `joined` = `joins`. A header that says `computed` for a body
# built half an hour ago is a lie the store would tell forever, so the value
# is set when the answer is handed over, never captured with the bytes.

async def _raw_get(client, path, headers=None):
    return await client.get(path, headers={**BEARER, **(headers or {})})


def _provenance(resp) -> str:
    return resp.headers.get(shared_reads.PROVENANCE_HEADER, "")


def test_the_header_names_how_this_reading_was_made(home):
    async def run():
        clock = Clock()
        client, counted = await _serve(clock=clock)
        try:
            first = await _raw_get(client, "/api/_test/counted")
            assert _provenance(first) == "computed"
            await first.read()
            clock.now += 3.9  # inside max_age: the store answers this one
            second = await _raw_get(client, "/api/_test/counted")
            assert _provenance(second) == "served"
            await second.read()
            assert counted.runs == 1
            stats = client.app["shared_reads"].stats()["routes"]["counted"]
            assert stats["computes"] == 1 and stats["hits"] == 1
        finally:
            await client.close()

    asyncio.run(run())


def test_a_builders_answer_is_served_not_computed(home):
    """The stored bytes were built by the builder thread, not by this request,
    so the reader is told `served` -- and the counters agree (hits, not
    computes). The mutation this holds: capture the value with the bytes and
    the replayed answer claims to have been built just now."""

    async def run():
        client, reads, handler = await _serve_prebuilt()
        try:
            reads.start_builder(client.app)
            assert await _wait_until(
                lambda: reads.stats()["routes"]["counted"]["prebuilds"] >= 1)
            resp = await _raw_get(client, "/api/_test/counted")
            assert _provenance(resp) == "served"
            await resp.read()
            stats = reads.stats()["routes"]["counted"]
            assert stats["computes"] == 0 and stats["hits"] == 1
        finally:
            reads.stop_builder()
            await client.close()

    asyncio.run(run())


def test_a_joined_reader_is_not_a_second_build(home):
    """Five reads that arrive together run the route once. One built it
    (`computed`); the four that waited are `joined` -- reporting them as
    `computed` would read as five builds where `computes` counted one."""

    async def run():
        client, counted = await _serve(clock=Clock())
        try:
            counted.gate = asyncio.Event()
            reads = [asyncio.ensure_future(_raw_get(client, "/api/_test/counted"))
                     for _ in range(5)]
            await counted.started.wait()
            await asyncio.sleep(0.05)
            counted.gate.set()
            answers = await asyncio.gather(*reads)
            made = [_provenance(resp) for resp in answers]
            for resp in answers:
                await resp.read()
            assert made.count("computed") == 1
            assert made.count("joined") == 4
            stats = client.app["shared_reads"].stats()["routes"]["counted"]
            assert stats["computes"] == 1 and stats["joins"] == 4
        finally:
            await client.close()

    asyncio.run(run())


def test_a_served_answer_carries_the_version_it_was_built_with(home):
    """The stored bytes a later poll is served are the built answer, headers
    and all: the ETag of a ``served`` read equals the ``computed`` one
    (claunch-j5agx review -- a warmed answer is what a dashboard receives, so
    a version that lives only on the build is a version no page ever gets)."""

    async def run():
        client, _ = await _serve(max_age=60.0)
        try:
            path = "/api/sessions?view=rail&state=current"
            first = await _raw_get(client, path)
            assert _provenance(first) == "computed"
            etag = first.headers["ETag"]
            await first.read()
            second = await _raw_get(client, path)
            assert _provenance(second) == "served"
            assert second.headers["ETag"] == etag
            await second.read()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_304_answer_carries_no_provenance(home):
    """The session list answers a poller that sent its ETag with a 304 and no
    body. The header says how a body was made; an answer without one carries
    none -- otherwise a reader would read a provenance for bytes it was never
    given (the delta cut in ``api.h_sessions_list`` builds its own body for
    the same reason and sets no header of its own)."""

    async def run():
        client, _ = await _serve(max_age=60.0)
        try:
            path = "/api/sessions?view=rail&state=current"
            first = await _raw_get(client, path)
            assert _provenance(first) == "computed"
            etag = first.headers["ETag"]
            await first.read()
            second = await _raw_get(client, path, {"If-None-Match": etag})
            assert second.status == 304
            assert _provenance(second) == ""
            await second.read()
        finally:
            await client.close()

    asyncio.run(run())


# -- window keys and internal changes (claunch-8atql, claunch-2zzjl) ---------


class _Token:
    """A window token the test moves by hand (the refs signature stand-in)."""

    def __init__(self) -> None:
        self.value = 1
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.value


def _ended_window(token):
    return shared_reads.Window(
        "/api/_test/counted", (("view", "rail"), ("state", "ended")),
        variable=("limit", "cursor"), max_age=30.0, token=token)


def test_a_window_key_is_served_past_the_base_ceiling_while_its_token_holds(home):
    """The rail's ended page (claunch-8atql): rebuilt at the base 4 s on every
    poll before; inside its 30 s window and with an unchanged token it is
    served. The mutation this holds: drop the window and the second read
    computes."""

    async def run():
        clock = Clock()
        token = _Token()
        client, reads, handler = await _serve_prebuilt(
            clock=clock, windows=(_ended_window(token),))
        try:
            reads._app = client.app
            reads._builder = _AliveBuilder()
            path = "/api/_test/counted?view=rail&state=ended&limit=200"
            await _get(client, path)
            clock.now += 20          # past the base 4 s, inside 30 s
            await _get(client, path)
            stats = reads.stats()["routes"]["counted"]
            assert stats["computes"] == 1 and stats["hits"] == 1, stats
            clock.now += 15          # 35 s since the build: past the window
            await _get(client, path)
            assert reads.stats()["routes"]["counted"]["computes"] == 2
        finally:
            await client.close()

    asyncio.run(run())


def test_a_moved_token_drops_the_window_answer(home):
    """A ref moved under the ended rows' commit chips: the token differs from
    the one the answer was built under, so the next read rebuilds inside the
    window -- the chip is not shown stale for 30 s (th-c1b963)."""

    async def run():
        clock = Clock()
        token = _Token()
        client, reads, handler = await _serve_prebuilt(
            clock=clock, windows=(_ended_window(token),))
        try:
            reads._app = client.app
            reads._builder = _AliveBuilder()
            path = "/api/_test/counted?view=rail&state=ended&limit=200"
            await _get(client, path)
            token.value = 2
            clock.now += 5
            await _get(client, path)
            assert reads.stats()["routes"]["counted"]["computes"] == 2
            clock.now += 5           # the new answer carries token 2: served
            await _get(client, path)
            stats = reads.stats()["routes"]["counted"]
            assert stats["computes"] == 2 and stats["hits"] == 1, stats
        finally:
            await client.close()

    asyncio.run(run())


def test_a_write_still_drops_a_window_answer(home):
    """Unlike a variant, a window keeps the generation rule: a session that
    ends is a generation move, and the ended page must show it on the next
    read rather than after 30 s."""

    async def run():
        clock = Clock()
        client, reads, handler = await _serve_prebuilt(
            clock=clock, windows=(_ended_window(_Token()),))
        try:
            reads._app = client.app
            reads._builder = _AliveBuilder()
            path = "/api/_test/counted?view=rail&state=ended&limit=200"
            await _get(client, path)
            reads.wrote("POST", "/api/_test/w/{x}", 200)
            clock.now += 1
            await _get(client, path)
            assert reads.stats()["routes"]["counted"]["computes"] == 2
        finally:
            await client.close()

    asyncio.run(run())


def test_the_token_is_not_read_for_the_warmed_key(home):
    """The token is the ended page's alone (th-c1b963): the warmed key the
    builder publishes is served without asking it, so refs moving every
    minute cannot add builds of the current rail."""

    async def run():
        token = _Token()
        client, reads, handler = await _serve_prebuilt(
            windows=(_ended_window(token),))
        try:
            reads._app = client.app
            reads._builder = _AliveBuilder()
            spec = reads.prebuild_targets[0].specs[0]
            await reads._build_one(reads.prebuild_targets[0], spec)
            await _get(client, "/api/_test/counted")
            await _get(client, "/api/_test/counted?view=rail&state=all")
            assert token.calls == 0
        finally:
            await client.close()

    asyncio.run(run())


def test_an_internal_change_wakes_the_builder_like_a_write(home):
    """claunch-2zzjl: a session that ended inside the daemon passed through no
    HTTP write, so the builder slept out its idle backoff. ``changed`` moves
    the generation and wakes it exactly as an accepted write does."""

    async def run():
        clock = Clock()
        client, reads, handler = await _serve_prebuilt(clock=clock)
        try:
            state = reads._builder_states["counted"]
            state.next_at = clock.now + shared_reads.MAX_IDLE
            state.interval = shared_reads.MAX_IDLE
            before = reads._generation_of("counted")
            reads.changed("counted", "session-state")
            assert reads._generation_of("counted") == before + 1
            assert state.woken
            assert state.next_at <= clock.now + shared_reads.MIN_GAP
            assert reads.stats()["routes"]["counted"]["invalidated_by"]["session-state"] == 1
        finally:
            await client.close()

    asyncio.run(run())


def test_the_daemon_wakes_the_session_rail_when_a_session_ends(home):
    """The wiring: ``build_app`` hands the manager a listener, and a record
    moving to another state partition bumps the ``sessions`` generation."""

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(),
                        shared_read_max_age=4.0)
        reads = app["shared_reads"]
        before = reads._generation_of("sessions")
        assert mgr._state_listeners
        for listener in mgr._state_listeners:
            listener()
        assert reads._generation_of("sessions") == before + 1

    asyncio.run(run())


def test_the_session_rail_declares_the_ended_window(home):
    """The ended page is a window of the session target, with the refs token;
    the current rail stays the warmed key and is not a window."""
    target = next(t for t in api_mod.shared_prebuild_targets() if t.name == "sessions")
    (window,) = target.windows
    ended = ("sessions", "/api/sessions",
             (("cursor", "x"), ("limit", "200"), ("state", "ended"), ("view", "rail")))
    current = ("sessions", "/api/sessions", (("state", "current"), ("view", "rail")))
    assert window.matches(ended)
    assert not window.matches(current)
    assert window.token is api_mod.work_checkout.refs_token
