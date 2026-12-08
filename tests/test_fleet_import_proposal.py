"""The Fleet proposal a milestone spec's import ends with (claunch-dwwyx,
requirement 4): ``fleet_api.import_proposal`` files one ``milestone``
proposal for the imported epic, and skips it when one is already pending,
when the epic's scheduler is already running, and when the epic is closed or
has no open scope. Both import paths ask for it: ``#/spec``
(``POST /api/spec/import``) and ``claunch spec import``
(``POST /api/fleet/import-proposal``). A proposal no session made
(``spec-import``) opens no thread and supersedes nothing.
"""

from __future__ import annotations

import argparse
import asyncio

import yaml
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import cli_spec, fleet, workspec_import
from claude_launcher.daemon import fleet_api, fleet_launches, fleet_proposals, spec_api
from test_fleet_declaration import _ok_http, _ok_planner, _planner, _planner_up_but, _workspace
from test_milestone import FakeBoard
from test_workspec_import import FakeBackend
from test_workspec_milestone import milestone_spec

NAME = "shelter-m1"


class Board(FakeBoard):
    """test_milestone's board, plus the epic listing the candidates read."""

    def run(self, args):
        assert args[:3] == ["list", "--type", "epic"], args
        return [dict(r) for r in self.rows.values() if r["issue_type"] == "epic"]


def _board(tmp_path, *, scopes=("s1", "s2"), closed=(), epic_status="open"):
    b = Board()
    planner = _planner(tmp_path)
    body = (f"## 목표\nM1\n\n{workspec_import.PLANNER_HEADING}\n"
            + workspec_import.planner_block(planner))
    b.add("E", type="epic", ref=f"spec:{NAME}:milestone", description=body,
          status=epic_status)
    for s in scopes:
        b.add(s, parent="E", ref=f"spec:{NAME}:{s}",
              status="closed" if s in closed else "open")
    for row in b.rows.values():
        row["labels"] = [f"spec:{NAME}" if x.startswith("spec:") else x for x in row["labels"]]
    return b


class Session:
    def __init__(self, status):
        self._status = status
        self.sdef = type("S", (), {"cwd": "", "parent": ""})()

    def status(self):
        return self._status


class Manager:
    def __init__(self, sessions):
        self.sessions = sessions

    def get(self, name):
        return self.sessions[name]


def _app(board, *, store=None, manager=None, spec=False, backend=None, http=_ok_http,
         planner=_ok_planner):
    app = web.Application()
    if manager is not None:
        app["manager"] = manager
    fleet_api.install(app, backend=lambda *a, **k: FakeBackend(), proposals=store,
                      board=lambda _d: board, http_probe=http, planner_probe=planner)
    if spec:
        spec_api.install(app, backend=backend or (lambda doc, b: FakeBackend()))
    return app


def _go(app, scenario):
    async def go():
        async with TestClient(TestServer(app)) as client:
            await scenario(client)
    asyncio.run(go())


def _doc(**over):
    return {"name": NAME, "planner": {"kind": "gds6"}, "workspace": "ws", **over}


# --------------------------------------------------------- filed / skipped


def test_an_imported_milestone_files_one_proposal_for_its_epic(home, tmp_path):
    _workspace(tmp_path)
    store = fleet_proposals.FleetProposals()
    app = _app(_board(tmp_path), store=store)
    out = app["fleet_import_proposal"](_doc(), profile="sr")
    assert out["status"] == "filed", out
    row = out["proposal"]
    assert (row["session"], row["preset"], row["status"]) == (
        fleet_proposals.SPEC_IMPORT, fleet.MILESTONE_NAME, "pending")
    assert row["launch"] == {"workspace": "ws", "inputs": {"epic": NAME},
                             "default_profile": "sr"}
    assert "열린 범위 2개" in row["reason"]
    assert [r["id"] for r in store.list()] == [row["id"]]


def test_a_spec_without_a_planner_files_nothing(home, tmp_path):
    app = _app(_board(tmp_path))
    assert app["fleet_import_proposal"]({"name": "x", "workspace": "ws"}) is None


def test_no_second_proposal_while_one_for_the_epic_is_pending(home, tmp_path):
    _workspace(tmp_path)
    store = fleet_proposals.FleetProposals()
    app = _app(_board(tmp_path), store=store)
    first = app["fleet_import_proposal"](_doc())
    again = app["fleet_import_proposal"](_doc())
    assert again["status"] == "skipped"
    assert again["proposal"]["id"] == first["proposal"]["id"]
    assert first["proposal"]["id"] in again["why"]
    assert len(store.list()) == 1
    # a pending one made before the rename, under ``spec``, counts the same
    store2 = fleet_proposals.FleetProposals()
    store2.submit(session="s7", preset="milestone",
                  launch={"workspace": "ws", "inputs": {"spec": NAME}})
    out = _app(_board(tmp_path), store=store2)["fleet_import_proposal"](_doc())
    assert out["status"] == "skipped" and len(store2.list()) == 1


def _launched(sessions, inputs):
    return fleet_launches.record(
        preset="milestone", launch={"inputs": inputs}, name="fleet-ms", mesh="spec-x",
        workspace="ws", board="/b", sessions=sessions, ok=True, by="web")


def test_no_proposal_while_the_epics_scheduler_runs(home, tmp_path):
    _workspace(tmp_path)
    rec = _launched(["sched-1", "w1"], {"epic": NAME})
    store = fleet_proposals.FleetProposals()
    live = _app(_board(tmp_path), store=store,
                manager=Manager({"sched-1": Session("running")}))
    out = live["fleet_import_proposal"](_doc())
    assert out["status"] == "skipped"
    assert out["running"] == {"launch": rec["id"], "root": "sched-1",
                              "mesh": "spec-x", "status": "running"}
    assert "sched-1" in out["why"] and store.list() == []
    # the same record whose root exited does not hold the proposal back
    gone = _app(_board(tmp_path), store=store,
                manager=Manager({"sched-1": Session("exited")}))
    assert gone["fleet_import_proposal"](_doc())["status"] == "filed"


def test_an_old_record_under_spec_is_the_same_running_scheduler(home, tmp_path):
    _workspace(tmp_path)
    _launched(["sched-1"], {"spec": NAME, "candidate_test": "t"})
    app = _app(_board(tmp_path), manager=Manager({"sched-1": Session("idle")}))
    assert app["fleet_import_proposal"](_doc())["status"] == "skipped"


def test_no_proposal_for_a_closed_epic_or_one_without_open_scopes(home, tmp_path):
    _workspace(tmp_path)
    store = fleet_proposals.FleetProposals()
    closed = _app(_board(tmp_path, epic_status="closed"), store=store)
    out = closed["fleet_import_proposal"](_doc())
    assert out["status"] == "skipped" and "닫혀" in out["why"]
    done = _app(_board(tmp_path, closed=("s1", "s2")), store=store)
    out = done["fleet_import_proposal"](_doc())
    assert out["status"] == "skipped" and "열린 범위 이슈가 없다" in out["why"]
    empty = _app(_board(tmp_path, scopes=()), store=store)
    assert empty["fleet_import_proposal"](_doc())["status"] == "skipped"
    assert store.list() == []


def test_a_proposal_that_could_not_start_is_refused_and_the_import_stands(home, tmp_path):
    _workspace(tmp_path)
    b = _board(tmp_path)
    planner = _planner(tmp_path, server="http://down.test")
    b.rows["E"]["description"] = (f"{workspec_import.PLANNER_HEADING}\n"
                                  + workspec_import.planner_block(planner))
    store = fleet_proposals.FleetProposals()
    out = _app(b, store=store, planner=_planner_up_but("http://down.test"))[
        "fleet_import_proposal"](_doc())
    assert out["status"] == "refused" and out["why"].startswith("preflight failed")
    assert [c["id"] for c in out["preflight"] if not c["ok"]] == ["planner-server"]
    assert store.list() == []


def test_a_candidate_test_that_cannot_run_does_not_refuse_the_proposal(home, tmp_path):
    """claunch-2qae0: the candidate-test check is a warning; the proposal is filed."""
    _workspace(tmp_path)
    b = _board(tmp_path)
    planner = _planner(tmp_path, candidate_test="./gone/run")
    b.rows["E"]["description"] = (f"{workspec_import.PLANNER_HEADING}\n"
                                  + workspec_import.planner_block(planner))
    store = fleet_proposals.FleetProposals()
    out = _app(b, store=store)["fleet_import_proposal"](_doc())
    assert out["status"] == "filed", out
    assert len(store.list()) == 1


# ------------------------------------------------------- the spec-import row


def test_a_spec_import_proposal_opens_no_thread_and_supersedes_nothing():
    told = []
    store = fleet_proposals.FleetProposals(notify=lambda s, m: told.append(s) or True)
    a = store.submit(session=fleet_proposals.SPEC_IMPORT, preset="milestone",
                     launch={"inputs": {"epic": "a"}}, supersede=False)
    b = store.submit(session=fleet_proposals.SPEC_IMPORT, preset="milestone",
                     launch={"inputs": {"epic": "b"}}, supersede=False)
    assert [r["status"] for r in store.list()] == ["pending", "pending"]
    # more than a session's limit: one per epic, not five per proposer
    for i in range(fleet_proposals.MAX_PENDING_PER_SESSION):
        store.submit(session=fleet_proposals.SPEC_IMPORT, preset="milestone",
                     launch={"inputs": {"epic": f"e{i}"}}, supersede=False)
    store.decline(a["id"], reason="no")
    assert told == []
    mirror = fleet_proposals.ThreadMirror(lambda: object())
    assert mirror(store.get(b["id"])) is None


# ------------------------------------------------------------- both paths


def _spec_text():
    doc = milestone_spec()
    doc["workspace"] = "ws"
    return yaml.safe_dump(doc, allow_unicode=True)


def test_the_spec_page_import_answers_with_the_proposal(home, tmp_path):
    _workspace(tmp_path)
    store = fleet_proposals.FleetProposals()
    app = _app(_board(tmp_path), store=store, spec=True)

    async def scenario(client):
        r = await client.post("/api/spec/import", json={"yaml": _spec_text(), "profile": "sr"})
        assert r.status == 200, await r.text()
        out = await r.json()
        assert out["ok"] is True
        assert out["fleet_proposal"]["status"] == "filed"
        assert out["fleet_proposal"]["proposal"]["launch"]["inputs"] == {"epic": NAME}
    _go(app, scenario)
    assert len(store.list()) == 1


def test_a_cancelled_import_job_files_no_proposal(home, tmp_path):
    """claunch-9rjap: the person said stop, so the epic is not offered for
    launch; the rerun that finishes the import files it."""
    from test_spec_api import SlowBackend, _until_ended
    _workspace(tmp_path)
    store = fleet_proposals.FleetProposals()
    fb = SlowBackend()
    app = _app(_board(tmp_path), store=store, spec=True,
               backend=lambda doc, b: fb)

    async def scenario(client):
        r = await client.post("/api/spec/import-jobs",
                              json={"yaml": _spec_text(), "profile": "sr"})
        assert r.status == 202, await r.text()
        job = (await r.json())["job"]
        assert await asyncio.to_thread(fb.entered.wait, 10)
        assert (await client.post(
            f"/api/spec/import-jobs/{job['id']}/cancel")).status == 200
        fb.release.set()
        ended = await _until_ended(client, job["id"])
        assert ended["state"] == "cancelled" and "fleet_proposal" not in ended
        assert store.list() == []
        r = await client.post("/api/spec/import",
                              json={"yaml": _spec_text(), "profile": "sr"})
        assert r.status == 200, await r.text()
        assert (await r.json())["fleet_proposal"]["status"] == "filed"
    _go(app, scenario)
    assert len(store.list()) == 1


def test_the_import_proposal_route_is_the_clis_way_to_the_same_proposal(home, tmp_path):
    _workspace(tmp_path)
    store = fleet_proposals.FleetProposals()
    app = _app(_board(tmp_path), store=store)

    async def scenario(client):
        r = await client.post("/api/fleet/import-proposal",
                              json={"name": NAME, "workspace": "ws", "profile": "sr"})
        assert r.status == 200, await r.text()
        assert (await r.json())["fleet_proposal"]["status"] == "filed"
        r = await client.post("/api/fleet/import-proposal", json={"workspace": "ws"})
        assert r.status == 400
    _go(app, scenario)


def test_claunch_spec_import_asks_the_daemon_for_the_proposal(home, tmp_path, monkeypatch, capsys):
    ws = _workspace(tmp_path)
    path = tmp_path / "m.yaml"
    path.write_text(_spec_text(), encoding="utf-8")
    posted = []

    class Client:
        def post(self, route, body):
            posted.append((route, body))
            return {"ok": True, "fleet_proposal": {"status": "filed", "why": "fp-1 을 올렸다"}}

    from claude_launcher import daemon_client
    # A person's shell: the permission table is not what is measured here.
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    monkeypatch.setattr(daemon_client, "ensure_running", lambda *a, **k: Client())
    monkeypatch.setattr(workspec_import, "execute", lambda *a, **k: [])
    args = argparse.Namespace(file=str(path), leader="", profile="sr", json=False)
    assert cli_spec._cmd_import(args) == 0
    assert posted == [("/api/fleet/import-proposal",
                       {"name": NAME, "workspace": "ws", "project": "", "profile": "sr"})]
    assert "fleet proposal: filed — fp-1 을 올렸다" in capsys.readouterr().out
    assert ws
    # a spec without a planner asks for nothing
    doc = yaml.safe_load(_spec_text())
    del doc["planner"]
    doc["issues"] = [{"key": "a", "title": "a"}]
    path.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")
    posted.clear()
    assert cli_spec._cmd_import(args) == 0
    assert posted == [] and "fleet proposal" not in capsys.readouterr().out
