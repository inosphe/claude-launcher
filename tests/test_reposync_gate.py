"""reposync's approval and peer surfaces (claunch-dh73y).

The gate a session's push waits behind, the daemon routes around it and the
read-only /peer/repos description, the binding of an approval to the exact
plan that was shown, the MCP tool's two-call flow, and the guard that keeps
an agent session from switching the approval off.
"""

from __future__ import annotations

import argparse
import asyncio
import subprocess
import time
from pathlib import Path

import pytest

from claude_launcher import reposync, reposync_flow as flow, reposync_mcp, store, workspaces
from claude_launcher.daemon import reposync_gate
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager

AUTH = {"Authorization": "Bearer sekrit"}


def _git(cwd, *args):
    done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _card(**over):
    card = {
        "repo": "/r", "remote": "origin", "branch": "master", "action": "push",
        "local": "a" * 40, "upstream": "b" * 40, "summary": "push 1 commit(s)",
    }
    card.update(over)
    return card


# --------------------------------------------------------------------------- #
# the gate
# --------------------------------------------------------------------------- #
def test_gate_settles_once():
    gate = reposync_gate.ReposyncGate()
    rec = gate.submit(session="s1", plan=_card())
    assert rec["status"] == "pending" and rec["plan"]["local"] == "a" * 40
    assert gate.approve(rec["id"])["status"] == "approved"
    assert gate.reject(rec["id"]) is None  # already settled


def test_gate_unanswered_expires_as_a_refusal():
    # The deadline is already a minute past, so the read below expires it
    # with no dwell. The 1.1 s sleep that used to be here only crossed a
    # second boundary -- the gate stored deadlines at whole seconds -- and
    # verified nothing about the product (claunch-cc1j6). A wall-clock step
    # would have to exceed the minute to change the answer. Deadlines keep
    # milliseconds now (reposync_gate._iso, claunch-wkju9), so no boundary
    # remains to cross either.
    gate = reposync_gate.ReposyncGate(timeout=-60)
    rec = gate.submit(session="s1", plan=_card())
    got = gate.get(rec["id"])
    assert got["status"] == "expired" and got["decided_by"] == "timeout"
    assert gate.approve(rec["id"]) is None


def test_the_deadline_keeps_the_fraction_of_a_sub_second_timeout(monkeypatch):
    """The caller's timeout is honored to the millisecond (claunch-wkju9).

    The clock is pinned to a whole second and the timeout is 2.5 s, so the
    answer does not depend on where in the second the test happens to run: a
    deadline stored to whole seconds is 2.0 s after the submission time
    (red), a millisecond one is exactly 2.5 s (green).
    """
    from datetime import datetime, timezone

    fixed = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(reposync_gate, "_now", lambda: fixed)
    gate = reposync_gate.ReposyncGate(timeout=2.5)
    rec = gate.submit(session="s1", plan=_card())
    submitted = datetime.fromisoformat(rec["submitted_at"])
    deadline = datetime.fromisoformat(rec["deadline"])
    assert (deadline - submitted).total_seconds() >= 2.5 - 0.05, (
        "the deadline lost the caller's 2.5 s timeout: "
        f"submitted {rec['submitted_at']}, deadline {rec['deadline']}")


def test_a_record_stored_at_whole_seconds_expires_under_a_finer_clock():
    """The upgrade path: a request an older daemon persisted carries a
    seconds-shape deadline ("...:00+00:00") while ``_expire`` now builds its
    ``now`` with milliseconds (claunch-wkju9). ``_expire`` compares these as
    strings, so this pins the property that makes that safe -- the older
    shape sorts before the newer one at the same second.
    """
    from datetime import datetime, timedelta, timezone

    gate = reposync_gate.ReposyncGate(timeout=300)
    rec = gate.submit(session="s1", plan=_card())
    past = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat(
        timespec="seconds")
    gate._requests[rec["id"]]["deadline"] = past
    assert gate.get(rec["id"])["status"] == "expired"

    # The sharp case: the seconds shape of *this* second, against a now that
    # carries a fraction. '.' (0x2E) sorts after '+' (0x2B), so it expires.
    again = gate.submit(session="s1", plan=_card())
    this_second = datetime.now(timezone.utc).isoformat(timespec="seconds")
    gate._requests[again["id"]]["deadline"] = this_second
    assert gate.get(again["id"])["status"] == "expired"


def test_a_record_stored_at_whole_seconds_in_the_future_does_not_expire():
    """The other half of the upgrade path: the older shape must not read as
    already past just because today's stamps carry a fraction (claunch-wkju9).
    """
    from datetime import datetime, timedelta, timezone

    gate = reposync_gate.ReposyncGate(timeout=300)
    rec = gate.submit(session="s1", plan=_card())
    later = (datetime.now(timezone.utc) + timedelta(seconds=120)).isoformat(
        timespec="seconds")
    gate._requests[rec["id"]]["deadline"] = later
    assert gate.get(rec["id"])["status"] == reposync_gate.PENDING


def test_gate_keeps_only_the_card_fields():
    gate = reposync_gate.ReposyncGate()
    rec = gate.submit(session="s1", plan={**_card(), "secret_url": "https://u:tok@h/o/r"})
    assert "secret_url" not in rec["plan"]


def test_gate_refuses_a_plan_without_an_action():
    with pytest.raises(ValueError):
        reposync_gate.ReposyncGate().submit(session="s1", plan={})


# --------------------------------------------------------------------------- #
# the daemon routes
# --------------------------------------------------------------------------- #
def _with_app(fn):
    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        from aiohttp.test_utils import TestClient, TestServer

        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await fn(client)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_request_routes_round_trip(home):
    async def body(client):
        resp = await client.post("/api/reposync/requests",
                                 json={"session": "s1", "plan": _card()}, headers=AUTH)
        assert resp.status == 200
        rid = (await resp.json())["request"]["id"]
        listed = await (await client.get("/api/reposync/requests", headers=AUTH)).json()
        assert [r["id"] for r in listed["requests"]] == [rid]
        resp = await client.post(f"/api/reposync/requests/{rid}/reject", headers=AUTH)
        assert (await resp.json())["request"]["status"] == "rejected"
        resp = await client.post(f"/api/reposync/requests/{rid}/approve", headers=AUTH)
        assert resp.status == 409
        resp = await client.get("/api/reposync/requests/nope", headers=AUTH)
        assert resp.status == 404

    _with_app(body)


def test_request_routes_need_the_token(home):
    async def body(client):
        resp = await client.post("/api/reposync/requests", json={"plan": _card()})
        assert resp.status == 401

    _with_app(body)


def test_peer_repos_describes_registered_workspaces_by_key(home, tmp_path):
    repo = tmp_path / "proj"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-q",
         "--allow-empty", "-m", "base")
    _git(repo, "remote", "add", "origin", "https://user:tok@git.example/Org/Proj.git")
    workspaces.add(str(repo), "proj")

    async def body(client):
        resp = await client.post("/peer/repos", json={})
        assert resp.status == 200
        doc = await resp.json()
        [row] = doc["repos"]
        assert row["workspace"] == "proj"
        assert row["remotes"] == [{"name": "origin", "key": "git.example/org/proj"}]
        assert "master" in row["branches"]
        assert "tok" not in str(doc)

    _with_app(body)


# --------------------------------------------------------------------------- #
# matching across peers
# --------------------------------------------------------------------------- #
def test_matches_pairs_remotes_by_address_not_name(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "github.ncsoft.com", "https://github.ncsoft.com/RnIAgentDev/claunch.git")
    _git(repo, "remote", "add", "origin", "https://github.com/inosphe/claude-launcher.git")
    peers = {"shared-daemon-main": [
        {"workspace": "claunch", "remotes": [{"name": "origin", "key": "github.ncsoft.com/rniagentdev/claunch"}],
         "branches": {}},
        {"workspace": "gds6", "remotes": [{"name": "origin", "key": "github.ncsoft.com/rniagentdev/gds6"}],
         "branches": {}},
    ]}
    [row] = flow.matches(str(repo), peers)
    assert (row["machine"], row["workspace"], row["local_remote"], row["peer_remote"]) == (
        "shared-daemon-main", "claunch", "github.ncsoft.com", "origin")


# --------------------------------------------------------------------------- #
# an approval is bound to the plan it was shown
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("field", flow.BOUND)
def test_approval_does_not_cover_a_moved_plan(field):
    record = {"status": "approved", "plan": _card()}
    assert flow.approval_matches(record, _card())
    assert not flow.approval_matches(record, _card(**{field: "moved"}))


def test_pending_or_rejected_is_not_an_approval():
    for status in ("pending", "rejected", "expired"):
        assert not flow.approval_matches({"status": status, "plan": _card()}, _card())


class _Client:
    def __init__(self):
        self.records = {}

    def post(self, path, body=None, **kw):
        assert path == "/api/reposync/requests"
        rec = reposync_gate.ReposyncGate().submit(session=body["session"], plan=body["plan"])
        self.records[rec["id"]] = rec
        return {"request": rec}

    def get(self, path, **kw):
        if path.startswith("/api/reposync/requests/"):
            return {"request": self.records[path.rsplit("/", 1)[1]]}
        raise AssertionError(path)


def test_authorize_files_then_waits_then_goes(monkeypatch):
    monkeypatch.setattr(flow, "approval_mode", lambda: flow.ASK)
    c = _Client()
    first = flow.authorize(c, _card(), None)
    assert first["go"] is False and first["status"] == "waiting_approval"
    rid = first["request"]
    assert flow.authorize(c, _card(), rid)["status"] == "waiting_approval"
    c.records[rid]["status"] = "approved"
    assert flow.authorize(c, _card(), rid)["go"] is True
    stale = flow.authorize(c, _card(local="c" * 40), rid)
    assert stale["status"] == "stale_approval"


def test_authorize_auto_needs_nobody(monkeypatch):
    monkeypatch.setattr(flow, "approval_mode", lambda: flow.AUTO)
    assert flow.authorize(None, _card(), None)["go"] is True


# --------------------------------------------------------------------------- #
# the MCP tool's two calls, on real git
# --------------------------------------------------------------------------- #
def _world(tmp_path: Path):
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "master")
    _git(seed, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base")
    remote = tmp_path / "shared.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(remote)], check=True)
    a = tmp_path / "a"
    subprocess.run(["git", "clone", "-q", str(remote), str(a)], check=True)
    _git(a, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "mine")
    return remote, a


def test_mcp_sync_waits_for_the_person_then_pushes(monkeypatch, tmp_path):
    remote, a = _world(tmp_path)
    c = _Client()
    monkeypatch.setattr(flow, "client", lambda: c)
    monkeypatch.setattr(flow, "approval_mode", lambda: flow.ASK)
    monkeypatch.setattr(flow, "discover", lambda repo, c, only=(): ([], []))
    monkeypatch.setattr(flow, "scratch", lambda: str(tmp_path / "scratch"))
    args = {"action": "sync", "workspace": str(a)}

    first = reposync_mcp.call_tool("repo_sync", args)
    assert first["status"] == "waiting_approval"
    assert _git(remote, "rev-parse", "master") != _git(a, "rev-parse", "master")

    c.records[first["request"]]["status"] = "approved"
    second = reposync_mcp.call_tool("repo_sync", {**args, "request": first["request"]})
    assert second["status"] == "done" and second["pushed"]
    assert _git(remote, "rev-parse", "master") == _git(a, "rev-parse", "master")


def test_mcp_rejected_request_pushes_nothing(monkeypatch, tmp_path):
    remote, a = _world(tmp_path)
    c = _Client()
    monkeypatch.setattr(flow, "client", lambda: c)
    monkeypatch.setattr(flow, "approval_mode", lambda: flow.ASK)
    monkeypatch.setattr(flow, "discover", lambda repo, c, only=(): ([], []))
    before = _git(remote, "rev-parse", "master")
    first = reposync_mcp.call_tool("repo_sync", {"action": "sync", "workspace": str(a)})
    c.records[first["request"]]["status"] = "rejected"
    second = reposync_mcp.call_tool(
        "repo_sync", {"action": "sync", "workspace": str(a), "request": first["request"]})
    assert second["status"] == "rejected"
    assert _git(remote, "rev-parse", "master") == before


# --------------------------------------------------------------------------- #
# the setting is the person's
# --------------------------------------------------------------------------- #
def test_agent_session_cannot_switch_approval_off(home, monkeypatch, capsys):
    from claude_launcher import cli_sessions

    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    code = cli_sessions._cmd_daemon_config(argparse.Namespace(key="reposync_push", value="auto"))
    assert code == 1 and "agent session" in capsys.readouterr().err
    assert store.daemon_config()["reposync_push"] == "ask"


def test_person_can_switch_approval_off(home, monkeypatch):
    from claude_launcher import cli_sessions

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.setattr(cli_sessions.daemon_client, "connect", lambda: None)
    assert cli_sessions._cmd_daemon_config(argparse.Namespace(key="reposync_push", value="auto")) == 0
    assert flow.approval_mode() == flow.AUTO


# --------------------------------------------------------------------------- #
# the asker is told (claunch-qpl)
# --------------------------------------------------------------------------- #
def _told():
    sent = []
    return sent, (lambda session, text: sent.append((session, text)) or True)


def test_approve_types_the_outcome_into_the_asking_session():
    sent, notify = _told()
    gate = reposync_gate.ReposyncGate(notify=notify)
    rec = gate.submit(session="s12", plan=_card())
    assert sent == []
    settled = gate.approve(rec["id"])
    assert settled["told"] is True
    (session, text), = sent
    assert session == "s12"
    assert rec["id"] in text and "approved" in text and f"request={rec['id']}" in text


def test_reject_and_expiry_are_told_once():
    sent, notify = _told()
    # A deadline already a minute past expires on the first read; see the
    # note in test_gate_unanswered_expires_as_a_refusal (claunch-cc1j6).
    gate = reposync_gate.ReposyncGate(timeout=-60, notify=notify)
    expired = gate.submit(session="s1", plan=_card())
    gate.get(expired["id"])
    gate.list()
    assert len(sent) == 1 and "expired" in sent[0][1]
    gate2 = reposync_gate.ReposyncGate(notify=notify)
    rec = gate2.submit(session="s2", plan=_card())
    gate2.reject(rec["id"])
    assert len(sent) == 2 and "rejected" in sent[1][1] and sent[1][0] == "s2"


def test_a_failing_notify_does_not_undo_the_answer():
    def boom(session, text):
        raise RuntimeError("gone")
    gate = reposync_gate.ReposyncGate(notify=boom)
    rec = gate.submit(session="s1", plan=_card())
    assert gate.approve(rec["id"])["status"] == "approved"


def test_a_request_without_a_session_tells_nobody():
    sent, notify = _told()
    gate = reposync_gate.ReposyncGate(notify=notify)
    gate.approve(gate.submit(session="", plan=_card())["id"])
    assert sent == []
