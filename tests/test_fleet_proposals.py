"""Fleet launch proposals (``daemon/fleet_proposals.py``, claunch-9t953).

An agent proposes, a person launches or declines. What these tests hold:
nothing launches without a person -- however long the proposal waits --
each proposal settles once (the card and the thread cannot both settle
it), a newer proposal for the same preset supersedes the pending one, and
the proposer is told the outcome."""

import asyncio
import inspect

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import fleet, workspaces
from claude_launcher.daemon import actors, fleet_api, fleet_proposals
from claude_launcher.threads.store import ThreadStore
from test_workspec_import import FakeBackend

LAUNCH = {"task": "로그인 개편", "default_profile": "sr", "name": "fleet-t",
          "workspace": "ws", "params": {"leads": 1, "workers": 1}}
AGENT = {actors.HEADER: actors.header_value(actors.AGENT, "s1")}


def _workspace(tmp_path, name="ws"):
    d = tmp_path / name
    d.mkdir()
    return workspaces.add(str(d), name=name).path


def _run(scenario, tmp_path, *, made=None, told=None, threads=None, store=None):
    def make(doc, board, *, app, loop, actor):
        fake = FakeBackend()
        if made is not None:
            made.append((doc, board, actor, fake))
        return fake

    def notify(session, text):
        if told is not None:
            told.append((session, text))
        return True

    proposals = store or fleet_proposals.FleetProposals(
        path=tmp_path / fleet_proposals.FILE, notify=notify)

    async def go():
        app = web.Application()
        if threads is not None:
            app["threads"] = threads
        fleet_api.install(app, backend=make, proposals=proposals)
        async with TestClient(TestServer(app)) as client:
            async def call(method, path, body=None, status=200, headers=None):
                response = await client.request(method, "/api/fleet/" + path,
                                                json=body, headers=headers)
                assert response.status == status, await response.text()
                return await response.json()
            await scenario(call)
    asyncio.run(go())
    return proposals


def _propose(call, reason="리뷰가 밀려 리드 하나에 워커 하나가 필요", **launch):
    return call("POST", "proposals", {"preset": fleet.DEFAULT_NAME,
                                      "launch": {**LAUNCH, **launch},
                                      "reason": reason}, headers=AGENT)


def test_an_unanswered_proposal_never_launches_however_long_it_waits(
        home, tmp_path, monkeypatch):
    """The user's rule: no timeout, no automatic launch. The clock is moved a
    year on, the store is reloaded from disk (a daemon restart), the loop is
    given time -- and nothing has been made."""
    _workspace(tmp_path)
    made = []

    async def scenario(call):
        out = await _propose(call)
        rid = out["proposal"]["id"]
        assert out["proposal"]["status"] == "pending"
        assert "deadline" not in out["proposal"] and "expires" not in str(out["proposal"])
        monkeypatch.setattr(fleet_proposals, "_stamp", lambda: "2027-11-15T00:00:00+00:00")
        await asyncio.sleep(0.05)
        assert (await call("GET", f"proposals/{rid}"))["proposal"]["status"] == "pending"

    store = _run(scenario, tmp_path, made=made)
    assert made == []
    again = fleet_proposals.FleetProposals(path=store.path)
    assert [r["status"] for r in again.list()] == ["pending"]
    # And the module has no clock to arm: no task, no timer, no sleep.
    src = inspect.getsource(fleet_proposals)
    for word in ("asyncio", "threading", "call_later", "sleep(", "Timer"):
        assert word not in src, word


def test_a_person_launches_a_proposal_and_the_proposer_is_told_the_sessions(
        home, tmp_path):
    _workspace(tmp_path)
    made, told = [], []

    async def scenario(call):
        rid = (await _propose(call))["proposal"]["id"]
        # The agent cannot launch it, even naming the proposal.
        body = {"preset": fleet.DEFAULT_NAME, "launch": LAUNCH, "proposal": rid}
        await call("POST", "launch", body, 403, headers=AGENT)
        assert made == []
        edited = {**LAUNCH, "task": "로그인 개편 — 사람이 고침"}
        out = await call("POST", "launch", {**body, "launch": edited})
        assert out["ok"] is True
        row = out["proposal"]
        assert row["status"] == "launched" and row["edited"] is True
        # sessions are ``<mesh>-<handle>`` (claunch-exo1o)
        assert row["result"]["sessions"] == [
            "spec-fleet-t-coord", "spec-fleet-t-lead1", "spec-fleet-t-lead1-w1"]
        assert row["launched_with"]["task"].endswith("사람이 고침")
        # Settled once: a second launch or a decline changes nothing.
        await call("POST", "launch", body, 409)
        await call("POST", f"proposals/{rid}/decline", {}, 409)
        assert len(made) == 1

    _run(scenario, tmp_path, made=made, told=told)
    assert len(told) == 1
    session, text = told[0]
    assert session == "s1"
    assert "LAUNCHED" in text and "spec-fleet-t-coord, spec-fleet-t-lead1, spec-fleet-t-lead1-w1" in text
    assert "changed some of your values" in text


def test_a_declined_proposal_launches_nothing_and_says_why(home, tmp_path):
    _workspace(tmp_path)
    made, told = [], []

    async def scenario(call):
        rid = (await _propose(call))["proposal"]["id"]
        await call("POST", f"proposals/{rid}/decline", {"reason": "지금은 아님"}, 403,
                   headers=AGENT)
        out = await call("POST", f"proposals/{rid}/decline", {"reason": "지금은 아님"})
        assert out["proposal"]["status"] == "declined"
        await call("POST", f"proposals/{rid}/decline", {}, 409)
        out = await call("POST", "launch", {"preset": fleet.DEFAULT_NAME, "launch": LAUNCH,
                                            "proposal": rid}, 409)
        assert out["proposal"]["status"] == "declined"

    _run(scenario, tmp_path, made=made, told=told)
    assert made == []
    assert told == [("s1", told[0][1])]
    assert "DECLINED" in told[0][1] and "지금은 아님" in told[0][1]


def test_a_newer_proposal_for_the_same_preset_supersedes_the_pending_one(home, tmp_path):
    _workspace(tmp_path)
    made = []

    async def scenario(call):
        first = (await _propose(call))["proposal"]["id"]
        second = (await _propose(call, task="다른 목표"))["proposal"]
        assert second["replaces"] == first
        old = (await call("GET", f"proposals/{first}"))["proposal"]
        assert (old["status"], old["superseded_by"]) == ("superseded", second["id"])
        out = await call("POST", "launch", {"preset": fleet.DEFAULT_NAME, "launch": LAUNCH,
                                            "proposal": first}, 409)
        assert out["superseded_by"] == second["id"]
        pending = (await call("GET", "proposals?status=pending"))["proposals"]
        assert [r["id"] for r in pending] == [second["id"]]

    _run(scenario, tmp_path, made=made)
    assert made == []


def test_a_proposal_is_checked_as_a_launch_is_and_filed_only_as_its_session(
        home, tmp_path):
    _workspace(tmp_path)

    async def scenario(call):
        bad = {"preset": fleet.DEFAULT_NAME, "reason": "r",
               "launch": {**LAUNCH, "params": {"leads": 99}}}
        out = await call("POST", "proposals", bad, 400, headers=AGENT)
        assert out["launch_error"] is True and "params.leads" in out["error"]
        await call("POST", "proposals", {**bad, "launch": LAUNCH, "reason": ""}, 400,
                   headers=AGENT)
        await call("POST", "proposals", {**bad, "preset": "ghost", "launch": LAUNCH}, 400,
                   headers=AGENT)
        await call("POST", "proposals", {**bad, "launch": LAUNCH, "session": "s9"}, 403,
                   headers=AGENT)
        assert (await call("GET", "proposals"))["proposals"] == []
        rid = (await _propose(call))["proposal"]["id"]
        other = {actors.HEADER: actors.header_value(actors.AGENT, "s9")}
        await call("POST", f"proposals/{rid}/withdraw", {}, 403, headers=other)
        out = await call("POST", f"proposals/{rid}/withdraw", {}, headers=AGENT)
        assert out["proposal"]["status"] == "withdrawn"
        await call("POST", f"proposals/{rid}/withdraw", {}, 409, headers=AGENT)

    _run(scenario, tmp_path)


def test_a_failed_launch_gives_the_proposal_back_and_a_restart_releases_a_hold(
        home, tmp_path, monkeypatch):
    from claude_launcher import workspec_import
    _workspace(tmp_path)

    def stop(*_a, **_k):
        raise RuntimeError("spawn failed")

    async def scenario(call):
        rid = (await _propose(call))["proposal"]["id"]
        monkeypatch.setattr(workspec_import, "execute", stop)
        await call("POST", "launch", {"preset": fleet.DEFAULT_NAME, "launch": LAUNCH,
                                      "proposal": rid}, 409)
        row = (await call("GET", f"proposals/{rid}"))["proposal"]
        assert row["status"] == "pending" and "spawn failed" in row["last_error"]

    store = _run(scenario, tmp_path)
    rid = store.list()[0]["id"]
    store.begin_launch(rid)            # the daemon stops mid-launch
    assert fleet_proposals.FleetProposals(path=store.path).get(rid)["status"] == "pending"


def test_the_thread_carries_the_same_id_and_follows_the_store(home, tmp_path):
    """Decision d1: card and thread are one proposal. The thread message
    names the id and mirrors the status; settling closes the thread with a
    result line, and a replacement continues in the same thread."""
    _workspace(tmp_path)
    threads = ThreadStore(tmp_path / "threads.db")

    async def scenario(call):
        first = (await _propose(call))["proposal"]
        second = (await _propose(call, task="다른 목표"))["proposal"]
        assert first["thread"] and second["thread"] == first["thread"]
        tid = first["thread"]
        msgs = threads.read(tid)["messages"]
        cards = [m for m in msgs if (m.get("data") or {}).get("fleet_proposal")]
        assert [(m["data"]["fleet_proposal"], m["data"]["status"]) for m in cards] == [
            (first["id"], "superseded"), (second["id"], "pending")]
        assert first["id"] in cards[0]["body"] and "자동" not in cards[0]["body"]
        await call("POST", f"proposals/{second['id']}/decline", {"reason": "보류"})
        view = threads.read(tid)
        assert view["thread"]["status"] == "closed"
        last = view["messages"][-1]
        assert last["data"]["fleet_proposal_result"] == second["id"]
        assert "거절" in last["body"] and "보류" in last["body"]
        mirrored = threads.by_ref("s1", fleet_proposals.THREAD_REF + second["id"])
        assert mirrored["data"]["status"] == "declined"

    _run(scenario, tmp_path, threads=threads)


def test_the_outcome_block_reads_each_settlement():
    row = {"id": "fp-1", "preset": "p", "session": "s1"}
    assert "withdrawn" in fleet_proposals.outcome_message({**row, "status": "withdrawn"})
    assert "fp-2" in fleet_proposals.outcome_message(
        {**row, "status": "superseded", "superseded_by": "fp-2"})
    text = fleet_proposals.outcome_message(
        {**row, "status": "launched", "result": {"sessions": ["a"], "mesh": "m"}})
    assert text.startswith("[claunch fleet-proposal fp-1] p: LAUNCHED")
    assert "mesh: m" in text and "sessions: a" in text


def test_every_outcome_block_opens_with_the_head_the_docs_name():
    """claunch-9t953.1: docs/fleet.md and the fleet_propose tool say the
    result is a ``[claunch fleet-proposal <id>]`` block; every settlement's
    first line opens with exactly that."""
    import re
    row = {"id": "fp-7", "preset": "milestone", "session": "s1",
           "result": {"sessions": ["a"]}, "superseded_by": "fp-8", "decline_reason": "x"}
    for status in ("launched", "declined", "withdrawn", "superseded"):
        first = fleet_proposals.outcome_message({**row, "status": status}).splitlines()[0]
        assert re.match(r"^\[claunch fleet-proposal fp-7\] milestone: ", first), first


def test_the_tool_says_inputs_prefill_and_what_a_proposal_is_refused_for():
    """claunch-ijzb9: an agent read fleet_propose as taking task and the
    common fields only, and gave the spec input an issue id. The tool now
    names inputs as a prefilled field and the checks a proposal meets."""
    from claude_launcher import mesh_mcp
    tool = next(t for t in mesh_mcp.TOOLS if t["name"] == "fleet_propose")
    text = tool["description"]
    assert "inputs included, prefills the form" in text
    for refused in ("missing required input", "does not declare",
                    "not a candidate", "failed preflight"):
        assert refused in text, refused
    assert "'resolved'" in text
    launch = tool["inputSchema"]["properties"]["launch"]["description"]
    assert "prefill the form" in launch and "inputs" in launch


class _FakeDaemonClient:
    def __init__(self):
        self.calls = []

    def post(self, path, body=None, **kw):
        self.calls.append(("POST", path, body))
        return {"ok": True, "proposal": {"id": "fp-1", "status": "pending"}}

    def get(self, path, **kw):
        self.calls.append(("GET", path, None))
        return {"proposal": {"id": "fp-1", "status": "pending"}}


def test_the_mcp_tools_file_and_withdraw_under_the_calling_session(home, monkeypatch):
    import pytest
    from claude_launcher import mesh_mcp
    fake = _FakeDaemonClient()
    monkeypatch.setattr(mesh_mcp, "_client", lambda: fake)
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")

    reply = mesh_mcp.call_tool("fleet_propose", {
        "preset": fleet.DEFAULT_NAME, "launch": {"task": "t"}, "reason": "why"})
    assert fake.calls[-1] == ("POST", "/api/fleet/proposals", {
        "session": "s1", "preset": fleet.DEFAULT_NAME, "launch": {"task": "t"},
        "reason": "why"})
    assert "no deadline" in reply["next"] and "nothing is launched" in reply["next"]
    mesh_mcp.call_tool("fleet_propose", {"proposal": "fp-1"})
    assert fake.calls[-1] == ("GET", "/api/fleet/proposals/fp-1", None)
    mesh_mcp.call_tool("fleet_proposal_withdraw", {"proposal": "fp-1"})
    assert fake.calls[-1] == ("POST", "/api/fleet/proposals/fp-1/withdraw", {"session": "s1"})
    for args, word in (({"launch": {}, "reason": "r"}, "preset"),
                       ({"preset": "p", "launch": {}}, "reason"),
                       ({"preset": "p", "launch": [], "reason": "r"}, "launch")):
        with pytest.raises(mesh_mcp.MeshMcpError, match=word):
            mesh_mcp.call_tool("fleet_propose", args)
    with pytest.raises(mesh_mcp.MeshMcpError, match="proposal"):
        mesh_mcp.call_tool("fleet_proposal_withdraw", {})
