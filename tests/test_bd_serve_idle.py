"""Idle stop and on-demand start for the daemon's ``bd serve`` children.

A serve nobody has read for ``daemon.bd_serve_idle_minutes`` is stopped and
its address dropped; the next local read, or the next peer relay call on the
host, starts it again (claunch-k0cs6.1). The readiness probe and the status
dial do not count as use, so polling never keeps a serve alive. An operator's
own serve (``addr``), a paused board and a board the operator turned off are
left alone.

``bd`` never runs: a fake spawn answers a scripted stdout and a fake dial
answers readiness, like ``test_beads_bd_serve.py``.
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest

from claude_launcher import beads_db, cli_beads, store
from claude_launcher.daemon import bd_serve, beads as beads_mod, beads_relay


class FakeServe:
    def __init__(self, url: str):
        self.pid = 4321
        self.stdout = [f"bd serve: listening on {url}\n"]
        self.stderr = ""
        self._code = None
        self.killed = False

    def poll(self):
        return self._code

    def kill(self):
        self.killed = True
        self._code = -9

    def wait(self, timeout=None):
        return self._code


def _manager(clock=None, dial=lambda url: True):
    spawned = []

    def spawn(argv, cwd, extra_env):
        port = 45199 + len(spawned)
        serve = FakeServe(f"http://127.0.0.1:{port}")
        spawned.append(serve)
        return serve

    kwargs = {
        "spawn": spawn, "dial": dial, "binary": "bd",
        "identity": lambda record, beads_dir: "",
        "kill_group": lambda pgid: True,
    }
    if clock is not None:
        kwargs["clock"] = clock
        kwargs["sleep"] = lambda _s: None
        kwargs["ready_timeout"] = 100.0
    return bd_serve.ServeManager(**kwargs), spawned


def _ref(tmp_path, board="alpha"):
    root = tmp_path / "trees" / board
    beads = root / ".beads"
    beads.mkdir(parents=True, exist_ok=True)
    return beads_db.BoardRef(name=board, db=str(beads / "beads.db"), root=str(root))


@pytest.fixture(autouse=True)
def _no_relay_hooks(monkeypatch):
    monkeypatch.setattr(beads_relay, "SERVE_TIMEOUT_HOOK", None)
    monkeypatch.setattr(beads_relay, "SERVE_ENSURE_HOOK", None)
    monkeypatch.setattr(beads_relay, "SERVE_USED_HOOK", None)
    monkeypatch.setattr(beads_relay, "SERVE_IDLE_HOOK", None)


# --------------------------------------------------------------------------- #
# the idle sweep
# --------------------------------------------------------------------------- #
def test_an_idle_serve_is_stopped_and_its_address_dropped(tmp_path):
    now = [1000.0]

    def clock():
        return now[0]

    manager, spawned = _manager(clock=clock)
    ref = _ref(tmp_path)
    state = manager.start(ref.name, ref)
    assert state.state == "running"
    beads_db.set_bd_serve("alpha", state.url)

    now[0] += 599
    assert manager.idle_sweep(600, now[0]) == []
    assert manager.state("alpha").state == "running"

    now[0] += 2
    assert manager.idle_sweep(600, now[0]) == ["alpha"]
    after = manager.state("alpha")
    assert after.state == "stopped"
    assert "starts on demand" in after.detail
    assert beads_db.bd_serve_url("alpha") is None
    assert manager.idle_stopped("alpha")
    assert spawned[0].killed


def test_a_touch_resets_the_idle_timer(tmp_path):
    now = [1000.0]

    def clock():
        return now[0]

    manager, _ = _manager(clock=clock)
    ref = _ref(tmp_path)
    state = manager.start(ref.name, ref)

    now[0] += 500
    manager.touch_url(state.url)
    now[0] += 500
    assert manager.idle_sweep(600, now[0]) == []

    manager.touch("alpha")
    now[0] += 601
    assert manager.idle_sweep(600, now[0]) == ["alpha"]


def test_an_alias_touch_marks_the_primary_serve(tmp_path):
    now = [1000.0]

    def clock():
        return now[0]

    manager, _ = _manager(clock=clock)
    alpha = _ref(tmp_path, "alpha")
    beta = _ref(tmp_path, "beta")
    # Two board names on the same .beads directory share one serve.
    beta = beads_db.BoardRef(
        name="beta",
        db=str(Path(alpha.db).parent / "beads.db"),
        root=alpha.root,
    )
    first = manager.start("alpha", alpha)
    shared = manager.start("beta", beta)
    assert shared.state == "running"
    assert shared.url == first.url

    now[0] += 500
    manager.touch_url(shared.url)
    now[0] += 500
    assert manager.idle_sweep(600, now[0]) == []

    now[0] += 101
    assert manager.idle_sweep(600, now[0]) == ["alpha"]
    assert manager.idle_stopped("alpha")
    assert manager.idle_stopped("beta")


def test_idle_sweep_off_and_foreign_serves_are_left_alone(tmp_path):
    now = [1000.0]
    manager, spawned = _manager(clock=lambda: now[0])
    ref = _ref(tmp_path)
    manager.start(ref.name, ref)
    now[0] += 10_000
    assert manager.idle_sweep(0, now[0]) == []
    assert manager.state("alpha").state == "running"

    # An operator's own serve is never owned, so never stopped.
    other = _ref(tmp_path, "beta")
    adopted = manager.adopt("beta", other, url="http://127.0.0.1:45555")
    assert adopted.state == "running"
    now[0] += 10_000
    assert manager.idle_sweep(600, now[0]) == ["alpha"]
    assert manager.state("beta").state == "running"
    assert len(spawned) == 1

    # A paused board is left alone.
    gamma = _ref(tmp_path, "gamma")
    manager.start("gamma", gamma)
    manager.pause("gamma")
    now[0] += 10_000
    assert manager.idle_sweep(600, now[0]) == []


# --------------------------------------------------------------------------- #
# on-demand start
# --------------------------------------------------------------------------- #
def test_ensure_starts_an_idle_stopped_serve_again(tmp_path):
    now = [1000.0]
    manager, spawned = _manager(clock=lambda: now[0])
    ref = _ref(tmp_path)
    first = manager.start(ref.name, ref)
    now[0] += 601
    assert manager.idle_sweep(600, now[0]) == ["alpha"]

    revived = manager.ensure("alpha", ref)
    assert revived.state == "running"
    assert len(spawned) == 2
    assert revived.url != first.url
    assert beads_db.bd_serve_url("alpha") == revived.url
    assert not manager.idle_stopped("alpha")


def test_ensure_finds_the_board_through_the_registry_without_a_ref(
        tmp_path, monkeypatch):
    now = [1000.0]
    manager, spawned = _manager(clock=lambda: now[0])
    ref = _ref(tmp_path)
    manager.start(ref.name, ref)
    now[0] += 601
    assert manager.idle_sweep(600, now[0]) == ["alpha"]
    monkeypatch.setattr(beads_db, "listing", lambda root=None: [{
        "board": "alpha", "db": ref.db, "root": ref.root,
        "workspace": "", "configured": False,
    }])
    revived = manager.ensure("alpha")
    assert revived.state == "running"
    assert len(spawned) == 2


def test_ensure_does_not_start_a_board_that_never_had_a_serve(tmp_path):
    manager, spawned = _manager(clock=lambda: 1000.0)
    state = manager.ensure("alpha", _ref(tmp_path))
    assert state.state == "stopped"
    assert spawned == []


def test_ensure_does_not_start_a_serve_the_operator_stopped_or_a_pause(tmp_path):
    now = [1000.0]
    manager, spawned = _manager(clock=lambda: now[0])
    ref = _ref(tmp_path)
    manager.start(ref.name, ref)
    manager.stop("alpha", ref)
    manager.set_disabled("alpha", True)
    state = manager.ensure("alpha", ref)
    assert state.state == "stopped"
    assert "operator" in state.detail
    assert len(spawned) == 1

    # The operator's stop also overrides an idle stop: the board was stopped
    # by the idle clock, then marked off by the operator, and a read stays
    # on the ``br`` path without waking anything.
    manager.start("alpha", ref)
    now[0] += 601
    assert manager.idle_sweep(600, now[0]) == ["alpha"]
    assert manager.idle_stopped("alpha")
    manager.set_disabled("alpha", True)
    off = manager.ensure("alpha", ref)
    assert off.state == "stopped"
    assert "operator" in off.detail
    assert len(spawned) == 2

    # An explicit start clears the operator's off mark.
    manager.set_disabled("alpha", False)
    manager.start("alpha", ref)
    assert len(spawned) == 3
    manager.pause("alpha")
    paused = manager.ensure("alpha", ref)
    assert paused.state == "stopped"
    assert len(spawned) == 3


def test_ensure_on_a_running_serve_only_touches_it(tmp_path):
    now = [1000.0]
    manager, spawned = _manager(clock=lambda: now[0])
    ref = _ref(tmp_path)
    manager.start(ref.name, ref)
    now[0] += 500
    state = manager.ensure("alpha", ref)
    assert state.state == "running"
    assert len(spawned) == 1
    assert manager.last_used("alpha") == now[0]


def test_concurrent_ensure_calls_start_only_one_serve(tmp_path):
    now = [1000.0]
    spawned = []
    slow = [False]

    def spawn(argv, cwd, extra_env):
        if slow[0]:
            time.sleep(0.1)
        port = 45199 + len(spawned)
        serve = FakeServe(f"http://127.0.0.1:{port}")
        spawned.append(serve)
        return serve

    manager = bd_serve.ServeManager(
        spawn=spawn, dial=lambda url: True, binary="bd",
        identity=lambda record, beads_dir: "",
        kill_group=lambda pgid: True,
        clock=lambda: now[0], sleep=lambda _s: None, ready_timeout=100.0)
    ref = _ref(tmp_path)
    manager.start("alpha", ref)
    now[0] += 601
    assert manager.idle_sweep(600, now[0]) == ["alpha"]

    slow[0] = True
    results, errors = [], []

    def call():
        try:
            results.append(manager.ensure("alpha", ref))
        except Exception as exc:  # noqa: BLE001 -- reported below
            errors.append(exc)

    threads = [threading.Thread(target=call) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(spawned) == 2          # one idle stop revival, not three
    assert all(state.state == "running" for state in results)
    assert len({state.url for state in results}) == 1


# --------------------------------------------------------------------------- #
# the clock and its threshold
# --------------------------------------------------------------------------- #
def test_the_idle_threshold_comes_from_the_daemon_setting():
    assert store.DAEMON_DEFAULTS["bd_serve_idle_minutes"] == 10.0
    assert bd_serve.idle_threshold_seconds({"bd_serve_idle_minutes": 10}) == 600.0
    assert bd_serve.idle_threshold_seconds({"bd_serve_idle_minutes": 0}) == 0.0
    assert bd_serve.idle_threshold_seconds(
        {"bd_serve_idle_minutes": "bad"}) == 0.0
    # The merged daemon config carries the default.
    assert bd_serve.idle_threshold_seconds(store.daemon_config()) == 600.0


def test_a_status_probe_does_not_refresh_the_idle_timer(tmp_path):
    now = [1000.0]
    manager, spawned = _manager(clock=lambda: now[0])
    ref = _ref(tmp_path)
    manager.start(ref.name, ref)
    now[0] += 500
    rows = bd_serve.status_rows(
        manager, [{"board": "alpha"}], dial=lambda url: (True, 1.0))
    assert rows[0]["health"] == bd_serve.HEALTH_READY
    now[0] += 101
    assert manager.idle_sweep(600, now[0]) == ["alpha"]
    assert spawned[0].killed


def test_the_idle_clock_runs_the_sweep_with_the_configured_threshold():
    calls = []

    class FakeManager:
        def idle_sweep(self, threshold, now):
            calls.append(threshold)
            return []

    async def run():
        clock = bd_serve.IdleClock(
            FakeManager(), interval=0.01,
            config=lambda: {"bd_serve_idle_minutes": 10})
        clock.start()
        await asyncio.sleep(0.05)
        await clock.stop()

    asyncio.run(run())
    assert calls and all(c == 600.0 for c in calls)


def test_the_idle_clock_does_nothing_when_the_setting_is_zero():
    calls = []

    class FakeManager:
        def idle_sweep(self, threshold, now):
            calls.append(threshold)
            return []

    async def run():
        clock = bd_serve.IdleClock(
            FakeManager(), interval=0.01,
            config=lambda: {"bd_serve_idle_minutes": 0})
        clock.start()
        await asyncio.sleep(0.05)
        await clock.stop()

    asyncio.run(run())
    assert calls == []


# --------------------------------------------------------------------------- #
# the peer relay on the host
# --------------------------------------------------------------------------- #
class _Resp:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return b"{}"


def _route(tmp_path):
    return beads_relay.BoardRoute(board="alpha", db=str(tmp_path / "b.db"))


def test_a_relay_call_starts_an_idle_serve_and_marks_it_used(
        tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(beads_relay, "SERVE_ENSURE_HOOK",
                        lambda route: seen.append(("ensure", route.board)))
    monkeypatch.setattr(beads_relay, "SERVE_USED_HOOK",
                        lambda board: seen.append(("used", board)))
    monkeypatch.setattr(beads_relay, "serve_addr",
                        lambda board: ("127.0.0.1", 45199))
    monkeypatch.setattr(beads_relay.urllib.request, "urlopen",
                        lambda req, timeout=None: _Resp())
    asyncio.run(beads_relay.call(_route(tmp_path), "get", {"id": "x-1"}))
    assert seen == [("ensure", "alpha"), ("used", "alpha")]


def test_a_cli_relay_call_does_not_need_the_serve(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(beads_relay, "SERVE_ENSURE_HOOK",
                        lambda route: seen.append(route.board))
    monkeypatch.setattr(beads_relay, "CLI_RUNNER",
                        lambda argv, cwd: (0, "[]", ""))
    doc = asyncio.run(beads_relay.call(
        _route(tmp_path), "show.many", {"ids": ["x-1"]}))
    assert doc == {"items": []}
    assert seen == []


def test_a_ready_probe_does_not_wake_an_idle_stopped_serve(
        tmp_path, monkeypatch):
    seen = []
    dialed = []
    monkeypatch.setattr(beads_relay, "SERVE_ENSURE_HOOK",
                        lambda route: seen.append(("ensure", route.board)))
    monkeypatch.setattr(beads_relay, "SERVE_USED_HOOK",
                        lambda board: seen.append(("used", board)))
    monkeypatch.setattr(beads_relay, "SERVE_IDLE_HOOK",
                        lambda board: board == "alpha")
    monkeypatch.setattr(beads_relay.urllib.request, "urlopen",
                        lambda *a, **k: dialed.append(1))
    route = _route(tmp_path)
    assert asyncio.run(beads_relay.call(route, "ready", {"limit": 1})) == {}
    assert route.ready() is True
    assert seen == []
    assert dialed == []


def test_a_ready_probe_of_a_running_serve_is_not_a_use(tmp_path, monkeypatch):
    seen = []
    dialed = []
    monkeypatch.setattr(beads_relay, "SERVE_USED_HOOK",
                        lambda board: seen.append(board))
    monkeypatch.setattr(beads_relay, "serve_addr",
                        lambda board: ("127.0.0.1", 45199))
    monkeypatch.setattr(beads_relay.urllib.request, "urlopen",
                        lambda req, timeout=None: (dialed.append(1), _Resp())[1])
    route = _route(tmp_path)
    assert route.ready() is True
    assert dialed == [1]
    assert seen == []


# --------------------------------------------------------------------------- #
# the local reader
# --------------------------------------------------------------------------- #
def test_a_local_serve_read_marks_the_serve_used(tmp_path, monkeypatch):
    backend = beads_mod.LocalBackend()
    url = "http://127.0.0.1:45199"
    backend.serve_url_for = lambda root: url
    seen = []
    backend.on_serve_used = seen.append

    def urlopen(req, timeout=None):
        raise OSError("nothing answers here")

    monkeypatch.setattr(beads_mod.urllib.request, "urlopen", urlopen)
    with pytest.raises(cli_beads.BeadsError):
        asyncio.run(backend._serve_get(
            tmp_path, "/v0/beads/dependencies", [("issue_id", "x-1")]))
    assert seen == [url]


def test_a_board_read_asks_for_an_idle_stopped_serve(tmp_path, monkeypatch):
    ref = _ref(tmp_path)
    urls = {"alpha": None}
    calls = []
    board = beads_mod.Board(
        None, root_for=lambda cwd: tmp_path,
        bd_serve_for=lambda name: urls[name])
    monkeypatch.setattr(board, "ref_for", lambda root, doc=None: ref)

    def ensure(ref_):
        calls.append(ref_.name)
        urls["alpha"] = "http://127.0.0.1:45199"

    board._serve_ensure = ensure
    root = Path(ref.root)
    assert board._local_bulk_read(root, "dependencies") is None
    asyncio.run(board._ensure_serve(root))
    assert calls == ["alpha"]
    assert board._local_bulk_read(root, "dependencies") is not None

    # With an address already configured no ensure call is made.
    asyncio.run(board._ensure_serve(root))
    assert calls == ["alpha"]


def test_a_graph_read_restarts_an_idle_stopped_serve(tmp_path, monkeypatch):
    """``Board.edges`` hooks ensure before its bulk read (parent note 1)."""
    now = [1000.0]
    manager, spawned = _manager(clock=lambda: now[0])
    ref = _ref(tmp_path)
    first = manager.start("alpha", ref)
    beads_db.set_bd_serve("alpha", first.url)
    now[0] += 601
    assert manager.idle_sweep(600, now[0]) == ["alpha"]
    assert beads_db.bd_serve_url("alpha") is None

    board = beads_mod.Board(
        None, root_for=lambda cwd: tmp_path,
        bd_serve_for=beads_db.bd_serve_url)
    monkeypatch.setattr(board, "ref_for", lambda root, doc=None: ref)
    ensured = []

    def ensure(ref_):
        ensured.append(ref_.name)
        return manager.ensure(ref_.name, ref_)

    board._serve_ensure = ensure
    bulk_calls = []

    async def stub_dependencies(root, ids):
        bulk_calls.append(list(ids))
        return {"items": [], "missing": []}

    monkeypatch.setattr(board._backend, "dependencies", stub_dependencies)
    out = asyncio.run(board.edges(Path(ref.root), [{"id": "x-1"}]))
    assert out == []
    assert ensured == ["alpha"]
    assert bulk_calls == [["x-1"]]
    assert len(spawned) == 2
    assert beads_db.bd_serve_url("alpha") == "http://127.0.0.1:45200"


def test_a_family_read_restarts_an_idle_stopped_serve(tmp_path, monkeypatch):
    now = [1000.0]
    manager, spawned = _manager(clock=lambda: now[0])
    ref = _ref(tmp_path)
    first = manager.start("alpha", ref)
    beads_db.set_bd_serve("alpha", first.url)
    now[0] += 601
    assert manager.idle_sweep(600, now[0]) == ["alpha"]

    board = beads_mod.Board(
        None, root_for=lambda cwd: tmp_path,
        bd_serve_for=beads_db.bd_serve_url)
    monkeypatch.setattr(board, "ref_for", lambda root, doc=None: ref)
    ensured = []
    board._serve_ensure = lambda ref_: (
        ensured.append(ref_.name), manager.ensure(ref_.name, ref_))[1]

    async def stub_family_row(root, issue_id):
        return {"dependencies": [], "dependents": []}

    monkeypatch.setattr(board._backend, "family_row", stub_family_row)
    out = asyncio.run(board._family_edges(Path(ref.root), "x-1", "down"))
    assert out == []
    assert ensured == ["alpha"]
    assert len(spawned) == 2


def test_a_remote_board_never_asks_for_a_local_serve(tmp_path, monkeypatch):
    ref = _ref(tmp_path)
    calls = []
    board = beads_mod.Board(
        None, root_for=lambda cwd: tmp_path,
        bd_serve_for=lambda name: None,
        remote_for=lambda name: "other-host")
    monkeypatch.setattr(board, "ref_for", lambda root, doc=None: ref)
    board._serve_ensure = lambda ref_: calls.append(ref_.name)
    asyncio.run(board._ensure_serve(Path(ref.root)))
    assert calls == []


def test_a_failed_restart_is_not_reported_as_idle_stopped(tmp_path):
    now = [1000.0]
    ok = [True]
    manager, spawned = _manager(clock=lambda: now[0], dial=lambda url: ok[0])
    ref = _ref(tmp_path)
    manager.start("alpha", ref)
    now[0] += 601
    assert manager.idle_sweep(600, now[0]) == ["alpha"]
    assert manager.idle_stopped("alpha") is True

    ok[0] = False
    failed = manager.ensure("alpha", ref)
    assert failed.state == "failed"
    # The readiness probe must not answer ready for a board whose last
    # restart failed, even though ``ensure`` keeps the board for retry.
    assert manager.idle_stopped("alpha") is False

    ok[0] = True
    revived = manager.ensure("alpha", ref)
    assert revived.state == "running"
    assert len(spawned) == 3


def test_build_app_wires_the_idle_serve_hooks_and_clock(tmp_path):
    """The hooks and the clock are wired into the real app, not only into a
    test's monkeypatched manager (review concern)."""
    from claude_launcher.daemon import __main__ as daemon_main
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    now = [1000.0]
    manager, spawned = _manager(clock=lambda: now[0])
    ref = _ref(tmp_path)
    manager.start("alpha", ref)
    now[0] += 601
    assert manager.idle_sweep(600, now[0]) == ["alpha"]

    async def drive():
        sm = SessionManager(idle_threshold=0.5, scrollback=200,
                            restore_default=True)
        mm = MeshManager(sm, root=tmp_path / "mesh")
        board = beads_mod.Board()
        app = build_app(sm, "sekrit", started_at=time.monotonic(), mesh=mm,
                        beads=board)
        app["bd_serve"] = manager

        assert board._serve_used is not None
        assert board._serve_ensure is not None
        assert beads_relay.SERVE_ENSURE_HOOK is not None
        assert beads_relay.SERVE_USED_HOOK is not None
        assert beads_relay.SERVE_IDLE_HOOK is not None
        assert beads_relay.SERVE_IDLE_HOOK("alpha") is True

        revived = board._serve_ensure(ref)
        assert revived.state == "running"
        assert len(spawned) == 2
        assert beads_relay.SERVE_IDLE_HOOK("alpha") is False

        now[0] += 10
        beads_relay.SERVE_USED_HOOK("alpha")
        assert manager.last_used("alpha") == now[0]
        now[0] += 10
        board._serve_used(revived.url)
        assert manager.last_used("alpha") == now[0]

        now[0] += 601
        assert manager.idle_sweep(600, now[0]) == ["alpha"]
        route = beads_relay.BoardRoute(board="alpha", db=ref.db)
        beads_relay.SERVE_ENSURE_HOOK(route)
        assert manager.state("alpha").state == "running"
        assert len(spawned) == 3

        clock = daemon_main._start_serve_idle_clock(app)
        try:
            assert isinstance(clock, bd_serve.IdleClock)
            assert clock.manager is manager
            assert clock._task is not None and not clock._task.done()
        finally:
            await clock.stop()
        assert daemon_main._start_serve_idle_clock({}) is None

    asyncio.run(drive())
