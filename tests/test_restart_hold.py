"""The time-bounded restart hold (claunch-uvm1o).

``claunch daemon restart-hold --until <time>`` holds the daemon's workflow
restarts: the RestartClock waits, ``tools/restart_live.py`` does not restart,
the approval gate neither opens for an agent nor approves on its timeout.
The hold ends only at its time, never later than ``daemon.restart_hold_max``
minutes after the first hold of a series, and only a person (the
dashboard card's button) restarts past it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

from claude_launcher import store
from claude_launcher.daemon import restart_gate, restart_hold

pytestmark = pytest.mark.usefixtures("daemon_config")

T0 = 1_800_000_000.0
MIN = 60.0
AUTH = {"Authorization": "Bearer sekrit"}


def _agent(name: str) -> dict:
    return {**AUTH, "X-Claunch-Actor": f"agent:{name}"}


# --------------------------------------------------------------------- #
# the record and the judgement
# --------------------------------------------------------------------- #
def test_parse_until_reads_relative_and_utc_times():
    assert restart_hold.parse_until("+90m", T0) == T0 + 90 * MIN
    assert restart_hold.parse_until("+2h", T0) == T0 + 120 * MIN
    assert restart_hold.parse_until("45", T0) == T0 + 45 * MIN
    at = restart_hold.parse_until("2027-01-15T08:00:00Z", T0)
    assert restart_hold.iso(at) == "2027-01-15T08:00:00Z"
    # A time without a zone is UTC.
    assert restart_hold.parse_until("2027-01-15T08:00:00", T0) == at
    with pytest.raises(restart_hold.HoldRefused):
        restart_hold.parse_until("tomorrow", T0)


def test_default_cap_is_120_minutes(home):
    assert store.DAEMON_DEFAULTS["restart_hold_max"] == 120.0
    assert restart_hold.max_minutes() == 120.0


def test_a_hold_is_written_atomically_and_read_back(home):
    doc = restart_hold.add(T0 + 90 * MIN, "measuring", "s1", now=T0)
    assert doc["active"] and doc["until"] == restart_hold.iso(T0 + 90 * MIN)
    on_disk = json.loads(restart_hold.path().read_text(encoding="utf-8"))
    hold = on_disk["holds"][0]
    assert (hold["session"], hold["reason"]) == ("s1", "measuring")
    assert hold["created_at"] == restart_hold.iso(T0)
    assert on_disk["first_hold_at"] == T0
    assert restart_hold.hold_until(now=T0 + 10 * MIN) == T0 + 90 * MIN
    assert restart_hold.hold_until(now=T0 + 91 * MIN) is None
    # no stray temporary files beside it
    assert [p.name for p in restart_hold.path().parent.glob(".restart-hold-*")] == []


def test_until_past_the_cap_or_in_the_past_is_refused(home):
    with pytest.raises(restart_hold.HoldRefused, match="restart_hold_max"):
        restart_hold.add(T0 + 121 * MIN, "", "s1", now=T0)
    with pytest.raises(restart_hold.HoldRefused, match="not in the future"):
        restart_hold.add(T0 - 1, "", "s1", now=T0)
    assert not restart_hold.path().exists()


def test_the_cap_is_read_from_the_config(home, monkeypatch):
    monkeypatch.setattr(store, "daemon_config", lambda: {"restart_hold_max": 30.0})
    with pytest.raises(restart_hold.HoldRefused):
        restart_hold.add(T0 + 31 * MIN, "", "s1", now=T0)
    monkeypatch.setattr(store, "daemon_config", lambda: {"restart_hold_max": 99999})
    assert restart_hold.max_minutes() == 120.0


def test_several_holds_take_the_latest_end_but_never_past_first_plus_cap(home):
    restart_hold.add(T0 + 60 * MIN, "a", "s1", now=T0)
    restart_hold.add(T0 + 30 * MIN + 100 * MIN, "b", "s2", now=T0 + 30 * MIN)
    # s2's end (T0+130m) is past the series' cap (T0+120m): cut there.
    assert restart_hold.hold_until(now=T0 + 31 * MIN) == T0 + 120 * MIN
    status = restart_hold.status(now=T0 + 31 * MIN)
    assert status["session"] == "s2" and status["reason"] == "b"
    assert status["cap_at"] == restart_hold.iso(T0 + 120 * MIN)
    assert restart_hold.hold_until(now=T0 + 121 * MIN) is None


def test_first_hold_at_survives_an_expiry_while_a_restart_is_deferred(home):
    """s1433's rule (1): a hold that expires with its restart still waiting
    keeps the series; a new hold cannot start the cap again from zero."""
    restart_hold.add(T0 + 100 * MIN, "first", "s1", now=T0)
    restart_hold.note_deferred("v1:a", now=T0 + 5 * MIN)
    # The hold ended; the deferred restart has not gone out yet.
    doc = restart_hold.add(T0 + 101 * MIN + 90 * MIN, "again", "s2", now=T0 + 101 * MIN)
    assert doc["first_hold_at"] == restart_hold.iso(T0)
    assert doc["until"] == restart_hold.iso(T0 + 120 * MIN)
    # Past the series' cap with the restart still deferred: refused.
    with pytest.raises(restart_hold.HoldRefused) as refused:
        restart_hold.add(T0 + 125 * MIN + 30 * MIN, "", "s3", now=T0 + 125 * MIN)
    assert refused.value.status == 409


def test_first_hold_at_resets_once_the_deferred_restart_went_out(home):
    restart_hold.add(T0 + 100 * MIN, "first", "s1", now=T0)
    restart_hold.note_deferred("v1:a", now=T0 + 5 * MIN)
    restart_hold.clear_deferred("v1:a", now=T0 + 101 * MIN)
    doc = restart_hold.add(T0 + 101 * MIN + 90 * MIN, "next", "s2", now=T0 + 101 * MIN)
    assert doc["first_hold_at"] == restart_hold.iso(T0 + 101 * MIN)
    assert doc["until"] == restart_hold.iso(T0 + 191 * MIN)


def test_first_hold_at_resets_when_nothing_was_deferred(home):
    restart_hold.add(T0 + 10 * MIN, "", "s1", now=T0)
    doc = restart_hold.add(T0 + 11 * MIN + 100 * MIN, "", "s2", now=T0 + 11 * MIN)
    assert doc["first_hold_at"] == restart_hold.iso(T0 + 11 * MIN)


def test_release_takes_only_the_callers_own_holds(home):
    now = time.time()
    restart_hold.add(now + 60 * MIN, "", "s1", now=now)
    restart_hold.add(now + 70 * MIN, "", "s2", now=now)
    assert restart_hold.release("s3", now=now) == 0
    assert restart_hold.release("s1", now=now) == 1
    assert restart_hold.holders(now=now) == ["s2"]
    # A person (None) removes all of them.
    assert restart_hold.release(None, now=now) == 1
    assert restart_hold.hold_until(now=now) is None
    assert not restart_hold.path().exists()


def test_override_clears_holds_deferrals_and_the_series(home):
    now = time.time()
    restart_hold.add(now + 60 * MIN, "", "s1", now=now)
    restart_hold.note_deferred("v2:x", now=now)
    restart_hold.override()
    assert not restart_hold.path().exists()
    assert restart_hold.load()["first_hold_at"] is None


def test_a_boot_keeps_the_hold_and_drops_the_deferrals(home):
    """The hold survives the daemon's restart (it is a file); the restarts
    it deferred are what that boot was."""
    now = time.time()
    restart_hold.add(now + 60 * MIN, "keep", "s1", now=now)
    restart_hold.note_deferred("v1:a", now=now)
    doc = restart_hold.on_boot(now=now + 1)
    assert doc["active"] and doc["reason"] == "keep" and doc["deferred"] == 0


def test_deferrals_are_counted_once_per_restart(home):
    now = time.time()
    restart_hold.add(now + 60 * MIN, "", "s1", now=now)
    assert restart_hold.note_deferred("a", now=now) == 1
    assert restart_hold.note_deferred("a", now=now) == 1
    assert restart_hold.note_deferred("b", now=now) == 2
    assert restart_hold.status(now=now)["deferred"] == 2


# --------------------------------------------------------------------- #
# the clocks
# --------------------------------------------------------------------- #
def test_run_after_hold_waits_then_runs_once():
    ends = [T0, T0, None]
    calls, noted, cleared, told = [], [], [], []

    async def execute():
        calls.append(1)
        return {"exit_code": 0, "output": ""}

    async def no_sleep(_):
        ends.pop(0)

    def held():
        return ends[0]

    async def run():
        return await restart_hold.run_after_hold(
            "k", execute, held=held, note=noted.append, clear=cleared.append,
            on_hold=told.append, sleep=no_sleep)

    result = asyncio.run(run())
    assert result["exit_code"] == 0
    assert calls == [1]
    assert noted == ["k", "k"] and told == [T0] and cleared == ["k"]


def test_run_after_hold_runs_again_when_the_command_met_a_new_hold():
    state = {"held": None, "runs": 0}

    async def execute():
        state["runs"] += 1
        if state["runs"] == 1:
            state["held"] = T0  # a hold went up while the command ran
            return {"exit_code": restart_hold.HOLD_EXIT, "output": "hold"}
        return {"exit_code": 0, "output": ""}

    async def sleep(_):
        state["held"] = None

    async def run():
        return await restart_hold.run_after_hold(
            "k", execute, held=lambda: state["held"], note=lambda k: None,
            clear=lambda k: None, sleep=sleep)

    assert asyncio.run(run())["exit_code"] == 0
    assert state["runs"] == 2


def test_a_held_restart_does_not_block_the_event_loop():
    """s1433's rule (5): the wait is an await, so other work goes on."""
    ticks = []
    state = {"held": T0}

    async def execute():
        return {"exit_code": 0, "output": ""}

    async def other():
        for i in range(5):
            ticks.append(i)
            await asyncio.sleep(0)
        state["held"] = None

    async def run():
        waiter = asyncio.create_task(restart_hold.run_after_hold(
            "k", execute, held=lambda: state["held"], note=lambda k: None,
            clear=lambda k: None, poll=0.001))
        await other()
        return await asyncio.wait_for(waiter, 5)

    assert asyncio.run(run())["exit_code"] == 0
    assert ticks == [0, 1, 2, 3, 4]


def test_restart_clock_parks_a_held_restart_and_keeps_scanning(home, monkeypatch):
    from claude_launcher.daemon import cflow_clock

    now = time.time()
    restart_hold.add(now + 60 * MIN, "measuring", "s1", now=now)
    executed, recorded, delivered = [], [], []
    action = {"kind": "run", "step": "reflect", "visit": 1, "workflow": "w",
              "command": "x", "timeout": 5}
    scans = [[("/repo", "lead", action)], [], [], []]

    clock = cflow_clock.RestartClock(manager=None, boot_id="b", poll=0)
    monkeypatch.setattr(clock, "scan", lambda: scans.pop(0) if scans else [])

    async def deliver(cwd, scope, block):
        delivered.append(block)

    monkeypatch.setattr(clock, "_deliver", deliver)
    monkeypatch.setattr(cflow_clock.RestartClock, "_execute",
                        staticmethod(lambda *a, **k: executed.append(a) or
                                     {"exit_code": 0, "output": ""}))
    monkeypatch.setattr(cflow_clock.cflow_engine, "complete_restart",
                        lambda **kw: recorded.append(kw) or None)

    async def background(fn, *a, **k):
        return fn(*a, **k)

    monkeypatch.setattr(cflow_clock.pools, "background", background)
    monkeypatch.setattr(restart_hold, "HOLD_POLL", 0.01)
    real = restart_hold.run_after_hold

    async def fast(key, execute, **kw):
        kw["poll"] = 0.01
        return await real(key, execute, **kw)

    monkeypatch.setattr(restart_hold, "run_after_hold", fast)

    async def run():
        clock.start()
        for _ in range(50):
            await asyncio.sleep(0.01)
        assert not executed, "a held restart ran"
        assert len(clock._held) == 1
        assert not scans, "the clock stopped scanning while a restart was held"
        assert restart_hold.status()["deferred"] == 1
        restart_hold.release("s1")
        for _ in range(100):
            await asyncio.sleep(0.01)
            if recorded:
                break
        await clock.shutdown()

    asyncio.run(run())
    assert len(executed) == 1 and len(recorded) == 1
    assert any("restart held" in b for b in delivered)
    assert restart_hold.status()["deferred"] == 0


# --------------------------------------------------------------------- #
# tools/restart_live.py
# --------------------------------------------------------------------- #
def _restart_live():
    tools = Path(__file__).resolve().parents[1] / "tools"
    sys.path.insert(0, str(tools))
    try:
        import restart_live
    finally:
        sys.path.remove(str(tools))
    return restart_live


def test_restart_live_holds_instead_of_restarting(home, capsys):
    rl = _restart_live()
    assert rl.HOLD_EXIT == restart_hold.HOLD_EXIT
    ran = []
    hold = {"active": True, "until": "2027-01-01T00:00:00Z", "session": "s1",
            "reason": "measuring"}
    code = rl.main(["--repo", "."], run=lambda c: ran.append(c) or 0,
                   deploy=lambda: rl.deploy_check.NOT_RESTARTED,
                   check=lambda: {"stale": False}, jobs=lambda *a, **k: [],
                   hold=lambda: hold)
    assert code == restart_hold.HOLD_EXIT
    assert ran == []
    assert "hold: a restart hold stands until 2027-01-01T00:00:00Z" in capsys.readouterr().out
    # --dry-run says so and exits 0.
    assert rl.main(["--repo", ".", "--dry-run"], run=lambda c: ran.append(c) or 0,
                   deploy=lambda: rl.deploy_check.NOT_RESTARTED,
                   check=lambda: {"stale": False}, hold=lambda: hold) == 0
    assert ran == []


def test_restart_live_restarts_when_no_hold_stands(home, monkeypatch):
    rl = _restart_live()
    ran = []
    monkeypatch.setattr(rl.shutil, "which", lambda name: "claunch")
    code = rl.main(["--repo", "."], run=lambda c: ran.append(c) or 1,
                   deploy=lambda: rl.deploy_check.NOT_RESTARTED,
                   check=lambda: {"stale": False}, jobs=lambda *a, **k: [],
                   hold=lambda: {"active": False})
    assert code == 1 and ran and ran[0][1:3] == ["daemon", "restart"]


# --------------------------------------------------------------------- #
# the approval gate
# --------------------------------------------------------------------- #
class _App(dict):
    def __init__(self):
        super().__init__()
        self.on_shutdown = []


def test_gate_refuses_an_agent_request_while_held(home):
    now = time.time()
    restart_hold.add(now + 60 * MIN, "", "s1", now=now)

    async def run():
        gate = restart_gate.RestartGate(_App(), timeout=600)
        with pytest.raises(restart_gate.GateHeld):
            gate.submit(session="lead")
        assert gate.get() is None

    asyncio.run(run())


def test_gate_timeout_does_not_approve_past_a_hold(home):
    async def run():
        app = _App()
        app["shutdown_event"] = asyncio.Event()
        gate = restart_gate.RestartGate(app, timeout=0.05)
        gate.submit(session="lead")
        now = time.time()
        restart_hold.add(now + 60 * MIN, "", "s1", now=now)
        await asyncio.sleep(0.2)
        rec = gate.get()
        assert rec["status"] == "pending"
        assert rec.get("held_until")
        assert not app.get("restart_requested")
        await gate.cancel()

    asyncio.run(run())


# --------------------------------------------------------------------- #
# the API: put up, release, override
# --------------------------------------------------------------------- #
async def _serve():
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    client = TestClient(TestServer(build_app(mgr, "sekrit", started_at=time.monotonic())))
    await client.start_server()
    return mgr, client


def test_api_hold_release_and_who_may_release(home):
    async def run():
        mgr, client = await _serve()
        try:
            resp = await client.post("/api/daemon/restart-hold",
                                     json={"until": "+90m", "reason": "measuring"},
                                     headers=_agent("s1"))
            assert resp.status == 200, await resp.json()
            hold = (await resp.json())["hold"]
            assert hold["active"] and hold["session"] == "s1"
            # An agent cannot hold in another's name, nor past the cap.
            resp = await client.post("/api/daemon/restart-hold",
                                     json={"until": "+30m", "session": "s9"},
                                     headers=_agent("s2"))
            assert resp.status == 403
            resp = await client.post("/api/daemon/restart-hold",
                                     json={"until": "+200m"}, headers=_agent("s2"))
            assert resp.status == 400
            # Another agent cannot release s1's hold.
            resp = await client.delete("/api/daemon/restart-hold", headers=_agent("s2"))
            assert resp.status == 403
            assert restart_hold.holders() == ["s1"]
            # s1 can; a person can release anyone's.
            resp = await client.delete("/api/daemon/restart-hold", headers=_agent("s1"))
            assert resp.status == 200 and (await resp.json())["released"] == 1
            await client.post("/api/daemon/restart-hold", json={"until": "+10m"},
                              headers=_agent("s3"))
            resp = await client.delete("/api/daemon/restart-hold", headers=AUTH)
            assert resp.status == 200 and (await resp.json())["released"] == 1
            resp = await client.get("/api/daemon/restart-hold", headers=AUTH)
            assert (await resp.json())["hold"]["active"] is False
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_override_is_the_dashboards_only(home):
    from claude_launcher.daemon.api import cookie_name

    async def run():
        mgr, client = await _serve()
        try:
            await client.post("/api/daemon/restart-hold", json={"until": "+60m"},
                              headers=_agent("s1"))
            for headers in (AUTH, _agent("s1")):
                resp = await client.post("/api/daemon/restart-hold/override",
                                         json={}, headers=headers)
                assert resp.status == 403
            assert restart_hold.hold_until() is not None
            login = await client.post("/api/auth/session", json={"token": "sekrit"})
            cookies = {cookie_name("sekrit"): login.cookies[cookie_name("sekrit")].value}
            resp = await client.post("/api/daemon/restart-hold/override", json={},
                                     cookies=cookies)
            assert resp.status == 200, await resp.json()
            assert (await resp.json())["restarting"] is True
            assert restart_hold.hold_until() is None
            assert not restart_hold.path().exists()
            assert client.server.app["restart_requested"] is True
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


# --------------------------------------------------------------------- #
# the CLI
# --------------------------------------------------------------------- #
def _cli_args(**kw):
    base = dict(until=None, reason=None, release=False, json=False)
    base.update(kw)
    return argparse.Namespace(**base)


def test_cli_in_an_agent_session_writes_the_file_when_no_daemon_answers(
        home, monkeypatch, capsys):
    from claude_launcher import cli_sessions

    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    monkeypatch.setattr(cli_sessions.daemon_client, "connect", lambda: None)
    code = cli_sessions._cmd_daemon_restart_hold(_cli_args(until="+90m", reason="r"))
    assert code == 0
    out = capsys.readouterr().out
    assert "in force until" in out
    assert restart_hold.holders() == ["s1"]
    # Another agent session cannot release it.
    monkeypatch.setenv("CLAUNCH_SESSION", "s2")
    assert cli_sessions._cmd_daemon_restart_hold(_cli_args(release=True)) == 1
    assert restart_hold.holders() == ["s1"]
    # A person can.
    monkeypatch.delenv("CLAUNCH_SESSION")
    assert cli_sessions._cmd_daemon_restart_hold(_cli_args(release=True)) == 0
    assert restart_hold.holders() == []


def test_cli_posts_through_the_daemon_and_prints_the_capped_end(home, monkeypatch, capsys):
    from claude_launcher import cli_sessions

    posted = []

    class Client:
        def post(self, path, body=None, **kw):
            posted.append((path, body))
            return {"hold": {"active": True, "until": "2027-01-01T01:00:00Z"}}

    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    monkeypatch.setattr(cli_sessions.daemon_client, "connect", lambda: Client())
    assert cli_sessions._cmd_daemon_restart_hold(_cli_args(until="+90m", reason="r")) == 0
    assert posted == [("/api/daemon/restart-hold",
                       {"until": "+90m", "reason": "r", "session": "s1"})]
    assert "in force until 2027-01-01T01:00:00Z" in capsys.readouterr().out
    assert not restart_hold.path().exists()


def test_cli_parser_has_restart_hold_and_no_override_flag():
    from claude_launcher import cli

    parser = cli.build_parser(["daemon"])
    args = parser.parse_args(["daemon", "restart-hold", "--until", "+30m", "--reason", "x"])
    assert args.until == "+30m" and args.func.__name__ == "_cmd_daemon_restart_hold"
    with pytest.raises(SystemExit):
        parser.parse_args(["daemon", "restart-hold", "--force"])
