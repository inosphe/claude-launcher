"""A ``/peer/beads`` relay call that times out restarts the stuck serve (claunch-dbrdd).

The defect: the daemon's stuck-serve recovery (claunch-5709m,
``ServeManager.recover_wedged``) was reached only from a LOCAL read's timeout
(``LocalBackend._mark_wedged``). A board nothing on its own daemon reads --
shelter-zero-2, read only by another machine through the relay -- answered
every peer call with a 20 s wait and a 400, and its serve was never restarted.

The first half fakes ``urlopen`` to give the two timeout shapes (a wrapped one
while connecting/sending, a bare one while reading the answer) and the
failures that are not a timeout. The second half builds the real app and
drives a relay call against a socket that accepts and never answers, through
the hook ``build_app`` installs, into an injected :class:`ServeManager` whose
serve sits at that socket's address: the outcome must be a restart, not
``stale``. No process is signalled or killed.
"""
import asyncio
import io
import logging
import socket
import time
import urllib.error
from pathlib import Path

import pytest

from claude_launcher import beads_db
from claude_launcher.daemon import bd_serve
from claude_launcher.daemon import beads_relay

from test_beads_bd_serve import FakeServe, _ref, _write
from test_beads_serve_wedge import _Hang

LIMIT = 0.3
STORED = "http://127.0.0.1:45611"


@pytest.fixture(autouse=True)
def isolated_hook(monkeypatch):
    """Every test starts with no hook and leaves none behind: ``build_app``
    sets a module-wide one and an app that is never started never runs its
    cleanup."""
    monkeypatch.setattr(beads_relay, "SERVE_TIMEOUT_HOOK", None)
    monkeypatch.setattr(beads_relay, "CALL_TIMEOUT", LIMIT)
    monkeypatch.delenv(beads_relay.TOKEN_ENV, raising=False)


@pytest.fixture()
def calls(monkeypatch):
    seen = []
    monkeypatch.setattr(beads_relay, "SERVE_TIMEOUT_HOOK",
                        lambda route, url: seen.append((route.board, url)))
    return seen


def _route(tmp_path, board="shelter-zero-2"):
    return beads_relay.BoardRoute(board=board, db=str(tmp_path / "b.db"))


def _urlopen_raising(monkeypatch, exc):
    def fake(req, timeout=None):
        raise exc
    monkeypatch.setattr(beads_relay.urllib.request, "urlopen", fake)


class _SilentAnswer(io.BytesIO):
    """A response whose headers arrived and whose body never does."""

    def read(self, *a):
        raise TimeoutError("timed out")


# --------------------------------------------------------------------------- #
# which failures reach the hook
# --------------------------------------------------------------------------- #
def test_a_timeout_while_connecting_reaches_the_hook_once(tmp_path, monkeypatch,
                                                          calls):
    beads_db.set_bd_serve("shelter-zero-2", STORED)
    _urlopen_raising(monkeypatch, urllib.error.URLError(socket.timeout("timed out")))

    with pytest.raises(beads_relay.RelayError) as err:
        _route(tmp_path).request("ready", {"limit": 1})

    assert err.value.reason == "unreachable"
    assert calls == [("shelter-zero-2", STORED)]


def test_a_timeout_while_reading_the_answer_reaches_the_hook_once(
        tmp_path, monkeypatch, calls):
    """The live shape: the serve accepted (CLOSE-WAIT on its side) and never
    wrote, so the timeout comes out of ``resp.read()`` bare."""
    beads_db.set_bd_serve("shelter-zero-2", STORED)
    monkeypatch.setattr(beads_relay.urllib.request, "urlopen",
                        lambda req, timeout=None: _SilentAnswer())

    with pytest.raises(beads_relay.RelayError) as err:
        _route(tmp_path).request("list", {"limit": 1})

    assert err.value.reason == "unreachable"
    assert calls == [("shelter-zero-2", STORED)]


@pytest.mark.parametrize("exc", [
    urllib.error.URLError(ConnectionRefusedError(111, "Connection refused")),
    urllib.error.HTTPError("http://x", 500, "boom", {}, io.BytesIO(b"{}")),
    urllib.error.HTTPError("http://x", 503, "not ready", {}, io.BytesIO(b"{}")),
], ids=["refused", "http-500", "http-503"])
def test_a_failure_that_is_not_a_timeout_does_not_reach_the_hook(
        tmp_path, monkeypatch, calls, exc):
    beads_db.set_bd_serve("shelter-zero-2", STORED)
    _urlopen_raising(monkeypatch, exc)

    with pytest.raises(beads_relay.RelayError):
        _route(tmp_path).request("ready", {"limit": 1})

    assert calls == []


def test_a_board_with_no_stored_address_is_not_handed_on(tmp_path, monkeypatch,
                                                        calls):
    """The env/default address names a serve no manager here started, so
    there is nothing for the recovery to restart."""
    monkeypatch.setenv(beads_relay.ADDR_ENV, "127.0.0.1:47305")
    _urlopen_raising(monkeypatch, urllib.error.URLError(socket.timeout("timed out")))

    with pytest.raises(beads_relay.RelayError) as err:
        _route(tmp_path, board="nowhere").request("ready", {"limit": 1})

    assert err.value.reason == "unreachable"
    assert calls == []


def test_a_failing_hook_leaves_the_relay_error_as_it_was(tmp_path, monkeypatch):
    def broken(route, url):
        raise RuntimeError("hook broke")

    monkeypatch.setattr(beads_relay, "SERVE_TIMEOUT_HOOK", broken)
    beads_db.set_bd_serve("shelter-zero-2", STORED)
    _urlopen_raising(monkeypatch, urllib.error.URLError(socket.timeout("timed out")))

    with pytest.raises(beads_relay.RelayError) as err:
        _route(tmp_path).request("ready", {"limit": 1})

    assert err.value.reason == "unreachable"
    assert "hook broke" not in str(err.value)


# --------------------------------------------------------------------------- #
# through the real app into the real recovery
# --------------------------------------------------------------------------- #
def _app_with(tmp_path, manager):
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.beads import Board
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    sm = SessionManager(idle_threshold=0.5, scrollback=200,
                        restore_default=True)
    mm = MeshManager(sm, root=tmp_path / "mesh")
    app = build_app(sm, "sekrit", started_at=time.monotonic(), mesh=mm,
                    beads=Board())
    app["bd_serve"] = manager
    return app


def _outcomes(caplog):
    return [r.getMessage() for r in caplog.records
            if "stuck-serve recovery" in r.getMessage()]


def test_a_relay_timeout_restarts_the_serve_the_manager_runs(
        tmp_path, monkeypatch, caplog):
    """End to end: the address the relay dials is the one the manager
    recorded, so ``recover_wedged`` restarts it (not ``stale``) and the new
    address is written back for the next relay call."""
    hang = _Hang()
    try:
        ref = _ref(tmp_path)
        beads = Path(ref.db).parent
        _write(beads, pid=999, pgid=999, url=hang.url)
        fresh = FakeServe(lines=["bd serve: listening on http://127.0.0.1:45300\n"])
        killed = []
        manager = bd_serve.ServeManager(
            spawn=lambda argv, cwd, env: fresh, dial=lambda u: True,
            binary="bd", kill_group=lambda pgid: (killed.append(pgid), True)[1],
            send_quit=lambda pid: False, sleep=lambda s: None,
            # pid 999 has no /proc entry, so the shipped identity check
            # (claunch-szrmi) would read this record as another owner's serve.
            identity=lambda record, beads_dir: "")
        assert manager.start("alpha", ref).url == hang.url
        beads_db.set_bd_serve("alpha", hang.url)
        caplog.set_level(logging.INFO, logger="claunch.daemon.api")

        async def drive():
            # ``build_app`` wants a running loop; the relay call itself is
            # blocking and runs on a worker thread, as ``beads_relay.call``
            # runs it in the daemon.
            _app_with(tmp_path, manager)
            assert beads_relay.SERVE_TIMEOUT_HOOK is not None
            route = beads_relay.BoardRoute(board="alpha", db=ref.db)
            with pytest.raises(beads_relay.RelayError) as err:
                await asyncio.to_thread(route.request, "ready", {"limit": 1})
            assert err.value.reason == "unreachable"
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not _outcomes(caplog):
                await asyncio.sleep(0.02)

        asyncio.run(drive())
        assert _outcomes(caplog) == [
            "bd serve: board alpha stuck-serve recovery: restarted"]
        assert manager.state("alpha").url == "http://127.0.0.1:45300"
        assert beads_db.bd_serve_url("alpha") == "http://127.0.0.1:45300"
        assert killed == [999]
    finally:
        hang.close()


def test_the_route_s_own_name_and_database_are_handed_on(tmp_path):
    """A ``beads.boards`` override outside a workspace resolves by directory
    to a plain ref with another name; the recovery is keyed by name, so the
    ref is the route's own pair."""
    from claude_launcher.daemon.api import _relay_serve_recover

    seen = []
    route = beads_relay.BoardRoute(
        board="shelter-zero-2", db=str(tmp_path / "elsewhere" / ".beads" / "beads.db"))
    _relay_serve_recover(lambda ref, url: seen.append((ref, url)), route, STORED)

    [(ref, url)] = seen
    assert (ref.name, ref.db, url) == ("shelter-zero-2", route.db, STORED)
    assert Path(ref.root) == route.workspace
