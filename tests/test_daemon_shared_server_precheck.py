"""``claunch daemon start``/``restart`` ask the daemon's shared-server
refusal before they spawn or stop anything (claunch-0fnha).

The daemon exits with ``SHARED_SERVER_EXIT`` (4) when a board reads through
the shared Dolt server and nothing ours answers on 127.0.0.1:3308. It says
why only in ``daemon.log``: on 2026-11-25 a ``claunch daemon restart
--force`` shut seven sessions down and then printed "daemon exited with code
4 before coming up". The CLI now prints the reason and the server-mode boards
to stdout first, and refuses without touching the running daemon.
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from claude_launcher import beads_service, daemon_client
from claude_launcher.daemon import __main__ as daemon_main


def _board(root, mode):
    beads = root / ".beads"
    beads.mkdir(parents=True, exist_ok=True)
    (beads / "metadata.json").write_text(json.dumps({"dolt_mode": mode}))
    return beads


@pytest.fixture
def configured(home):
    (home / ".claunch.yaml").write_text("version: 2\n", encoding="utf-8")
    return home


@pytest.fixture
def server_down(configured, tmp_path, monkeypatch):
    """One registered server-mode board, and nothing on the shared port."""
    board = _board(tmp_path / "ws", "server")
    monkeypatch.setattr(beads_service, "startup_board_dirs", lambda: [board])
    monkeypatch.setattr(beads_service, "port_open", lambda *a, **k: False)
    monkeypatch.setattr(beads_service, "shared_pid_alive", lambda: False)
    return board


def test_start_prints_the_reason_to_stdout_and_spawns_nothing(server_down, monkeypatch, capsys):
    spawned = []
    monkeypatch.setattr(daemon_client, "spawn_daemon", lambda *a, **k: spawned.append(1))
    with pytest.raises(daemon_client.DaemonClientError, match="nothing answers"):
        daemon_client.start()
    assert spawned == []
    out = capsys.readouterr().out
    assert "nothing answers on 127.0.0.1:3308" in out
    assert str(server_down) in out
    assert "claunch beads service --from" in out


def test_restart_refuses_before_stopping_the_running_daemon(server_down, monkeypatch, capsys):
    stopped = []
    monkeypatch.setattr(daemon_client, "stop", lambda **k: stopped.append(k))
    with pytest.raises(daemon_client.DaemonClientError, match="nothing was stopped"):
        daemon_client.restart()
    assert stopped == []
    assert "nothing answers" in capsys.readouterr().out


def test_the_check_says_nothing_when_every_board_is_embedded(configured, tmp_path, monkeypatch, capsys):
    board = _board(tmp_path / "ws", "embedded")
    monkeypatch.setattr(beads_service, "startup_board_dirs", lambda: [board])

    def boom(*a, **k):
        raise AssertionError("the port must not be probed with no server board")

    monkeypatch.setattr(beads_service, "port_open", boom)
    daemon_client._check_shared_server()
    assert capsys.readouterr().out == ""


def test_the_check_passes_when_our_server_answers(configured, tmp_path, monkeypatch, capsys):
    board = _board(tmp_path / "ws", "server")
    monkeypatch.setattr(beads_service, "startup_board_dirs", lambda: [board])
    monkeypatch.setattr(beads_service, "port_open", lambda *a, **k: True)
    monkeypatch.setattr(beads_service, "shared_pid_alive", lambda: True)
    daemon_client._check_shared_server()
    assert capsys.readouterr().out == ""


def test_cli_and_daemon_read_the_same_boards(monkeypatch, tmp_path):
    # Two enumerations would let the CLI refuse a start the daemon allows,
    # or wave through one it refuses.
    board = _board(tmp_path / "ws", "server")
    monkeypatch.setattr(beads_service, "startup_board_dirs", lambda: [board])
    assert daemon_main._board_beads_dirs() == [board]


def test_the_daemon_still_refuses_with_exit_4(server_down, monkeypatch, capsys):
    async def fake_serve(*args, **kwargs):
        raise AssertionError("must not serve")

    monkeypatch.setattr(daemon_main, "_serve", fake_serve)
    assert daemon_main.main([]) == daemon_main.SHARED_SERVER_EXIT
    assert "nothing answers" in capsys.readouterr().err


def test_the_restart_api_refuses_with_409(server_down):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/daemon/restart",
                headers={"Authorization": "Bearer sekrit"}, json={})
            assert resp.status == 409
            assert "nothing answers" in (await resp.json())["error"]
            assert app["restart_requested"] is False
            assert not app["shutdown_event"].is_set()
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())
