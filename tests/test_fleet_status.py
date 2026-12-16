"""The Fleet status view (claunch-n5fvj).

Issue evidence: a decision wait like R2's (sz-371.1, run.70914f0d8e64 in
review with questions, before the board had the run id) is seen with its
stage, question count and a link at the configured public address; an
unreachable planner marks only its panel; nothing is ever sent to gds6 but
GETs; the declared actions are a person's (an agent is refused) and press
the root run's open task or choice; the milestone state carries per-worker
assignments.
"""
from __future__ import annotations

import asyncio
import http.server
import json
import re
import socket
import threading
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import fleet, milestone, planner_http
from claude_launcher.daemon import actors, fleet_api, fleet_launches, fleet_status
from test_milestone import NAME, PLANNER, milestone_board

PUBLIC = "https://relay.example/t/gds6"


def _down() -> str:
    """A planner address nothing listens on, refused at once.

    A fixed port is not that on every host: on WSL2 a connect to 127.0.0.1:9
    (or the shared PLANNER's 4317) is left unanswered, so each read waited out
    planner_http's 3 s timeout -- 30 s across this module (claunch-m8ini). A
    port the kernel just handed out and took back is refused immediately, and
    planner_http reads a refusal and a timeout alike as ``unreachable``.
    """
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


# --------------------------------------------------------------------------- #
# a fake gds6 server: records every request
# --------------------------------------------------------------------------- #

class Gds6:
    """``/w/<ws>/api/delivery?frame_id=`` and ``/w/<ws>/api/delivery/<run>``
    over a dict of runs; every request (method, path) is kept."""

    def __init__(self, runs):
        self.runs = {r["run_id"]: r for r in runs}
        self.seen = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _any(self):
                outer.seen.append((self.command, self.path))
                if self.command != "GET":
                    self.send_response(405)
                    self.end_headers()
                    return
                m = re.match(r"^/w/w/api/delivery(?:/([^/?]+))?(?:\?frame_id=(.+))?$", self.path)
                body, code = {"ok": False, "error": "no"}, 404
                if m and m.group(1) and m.group(1) in outer.runs:
                    body, code = {"ok": True, "run": outer.runs[m.group(1)]}, 200
                elif m and m.group(2):
                    rs = [r for r in outer.runs.values() if r["frame_id"] == m.group(2)]
                    body, code = {"ok": True, "runs": rs, "run": None}, 200
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _any

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def gds6():
    servers = []

    def make(runs):
        s = Gds6(runs)
        servers.append(s)
        return s
    yield make
    for s in servers:
        s.close()


def _run(rid, frame, *, root="", branch=None, phase="reviewing", questions=0,
         stage="wiring", created="2026-11-15T06:13:05Z"):
    return {"run_id": rid, "frame_id": frame, "stage": stage, "phase": phase,
            "status": "proposing", "questions": questions, "branch": branch,
            "root": root or None, "created_at": created, "updated_at": created}


# --------------------------------------------------------------------------- #
# the scope rows and the assignments
# --------------------------------------------------------------------------- #

def _r2_board():
    """A milestone like R2 mid-run: s1 waits on a decision (no DESIGN yet),
    s2 assigned with a design, s3 reported, s4 merged, s5 deferred, s6 open."""
    b = milestone_board(scopes=("s1", "s2", "s3", "s4", "s5", "s6"))
    b.rows["s1"]["assignee"] = "w1"
    b.comment("s1", "MILESTONE ASSIGNED: w1 (by sched)")
    b.update("s1", "--add-label", "decision-wait")
    b.comment("s1", "DECISION WAIT: http://127.0.0.1:8888/w/w/plane/#/frames/s1?tab=delivery")
    b.rows["s2"]["assignee"] = "w2"
    b.comment("s2", "MILESTONE ASSIGNED: w2")
    b.comment("s2", "DESIGN run.b2 @ a304b14a87b2cb82234aabd28feca88200b5786d\n"
                    "설계 기준 — 실측 scan-1 · 브랜치 w2/s2 · 커밋 a304b14a · 루트 /x · 프레임 판 1")
    b.rows["s3"]["assignee"] = "w3"
    b.comment("s3", "MILESTONE ASSIGNED: w3")
    b.comment("s3", "SCOPE REPORT: worker abc")
    b.update("s3", "--add-label", "hold")
    b.rows["s4"]["status"] = "closed"
    b.comment("s4", "MILESTONE MERGED\n- design base: x\n- worker result: y\n- merge: 0123456789ab\n")
    b.rows["s5"]["status"] = "deferred"
    return b


def test_each_scope_gets_its_state_worker_branch_and_design_base():
    rows = {r["id"]: r for r in milestone.scope_rows(_r2_board(), NAME)}
    assert {k: r["state"] for k, r in rows.items()} == {
        "s1": "decision", "s2": "active", "s3": "candidate", "s4": "merged",
        "s5": "failed", "s6": "waiting"}
    assert rows["s1"]["decision_url"].startswith("http://127.0.0.1:8888/")
    assert rows["s1"]["frame"] == "s1" and rows["s1"]["worker"] == "w1"
    assert (rows["s2"]["design"], rows["s2"]["branch"]) == ("run.b2", "w2/s2")
    assert rows["s2"]["base_sha"] == "a304b14a87b2cb82234aabd28feca88200b5786d"
    assert rows["s3"]["held"] is True and rows["s4"]["merge"] == "0123456789ab"
    assert rows["s2"]["decision_url"] == ""


def test_a_merge_candidate_failure_after_the_report_is_active_again():
    b = _r2_board()
    b.comment("s3", "MERGE CANDIDATE FAILED: @ x + y = z: `t` exit 1")
    assert {r["id"]: r["state"] for r in milestone.scope_rows(b, NAME)}["s3"] == "active"


def test_a_held_scope_carries_the_hold_reason_as_written_until_released():
    b = _r2_board()
    reason = ("partial result d5eecec3: person-owned registrations left "
              "(AllComponents.h 3 components). Asking user who makes them")
    b.comment("s3", f"HOLD: {reason} (by sched)")
    s3 = {r["id"]: r for r in milestone.scope_rows(b, NAME)}["s3"]
    assert (s3["hold_reason"], s3["hold_by"]) == (reason, "sched")
    b.update("s3", "--remove-label", "hold")
    b.comment("s3", "HOLD RELEASED: 사용자가 직접 한다 (by sched)")
    s3 = {r["id"]: r for r in milestone.scope_rows(b, NAME)}["s3"]
    assert s3["held"] is False and s3["hold_reason"] == ""


def test_open_threads_naming_a_scope_attach_to_its_row_only():
    rows = [{"id": "sz-371.1"}, {"id": "sz-371.10"}, {"id": "sz-371.2"}]
    threads = [
        {"id": "th-613e9f", "title": "sz-371.1 부분 결과 — 등록 두 곳을 누가 하나", "status": "open",
         "updated_at": "2026-11-15T07:45:10Z"},
        {"id": "th-5f5124", "title": "sz-371.1 설계 결정 대기 (wiring 질문 1개)", "status": "open",
         "updated_at": "2026-11-15T06:14:30Z"},
        {"id": "th-ten", "title": "sz-371.10 질문", "status": "open", "updated_at": "x"},
        {"id": "th-old", "title": "sz-371.2 끝난 질문", "status": "closed", "updated_at": "x"},
    ]
    fleet_status.attach_threads(rows, threads, "sched")
    by = {r["id"]: [t["id"] for t in r["threads"]] for r in rows}
    assert by == {"sz-371.1": ["th-613e9f", "th-5f5124"], "sz-371.10": ["th-ten"], "sz-371.2": []}
    assert rows[0]["threads"][0]["session"] == "sched"


def test_state_carries_each_workers_assignments():
    st = milestone.state(_r2_board(), NAME)
    assert st["assignments"] == {"w1": ["s1"], "w2": ["s2"], "w3": ["s3"]}


# --------------------------------------------------------------------------- #
# the gds6 panel
# --------------------------------------------------------------------------- #

def _rows():
    return milestone.scope_rows(_r2_board(), NAME)


def test_a_decision_wait_before_the_design_comment_shows_its_questions_and_link(gds6):
    # R2: the frame holds the worker's run (root .../scope-s1) and one a
    # person opened by hand on the same frame. Only the worker's is s1's.
    srv = gds6([_run("run.hand", "s1", created="2026-11-15T07:32:13Z"),
                _run("run.w1", "s1", root="/scratch/scope-s1", questions=5, stage="design"),
                _run("run.b2", "s2", root="/scratch/scope-s2", phase="done", stage="done")])
    panel = planner_http.gds6_panel(dict(PLANNER, server=srv.url, workspace="w"), _rows(),
                                    public=PUBLIC)
    assert panel["reachable"] is True
    by = {r["scope"]: r for r in panel["runs"]}
    assert set(by) == {"s1", "s2", "s3"}
    assert (by["s1"]["run"], by["s1"]["stage"], by["s1"]["questions"]) == ("run.w1", "design", 5)
    assert by["s1"]["decision"] is True
    assert by["s1"]["link"] == f"{PUBLIC}/w/w/plane/#/frames/s1?tab=delivery"
    assert by["s2"]["run"] == "run.b2" and by["s2"]["decision"] is False
    assert all(m == "GET" for m, _ in srv.seen) and srv.seen
    assert ("GET", "/w/w/api/delivery?frame_id=s1") in srv.seen


def test_a_run_in_review_with_questions_is_a_decision_even_without_the_label(gds6):
    srv = gds6([_run("run.b2", "s2", root="/scratch/scope-s2", questions=2)])
    panel = planner_http.gds6_panel(dict(PLANNER, server=srv.url, workspace="w"), _rows(),
                                    public=PUBLIC)
    assert {r["scope"]: r["decision"] for r in panel["runs"]}["s2"] is True


def test_no_public_address_gives_no_link_rather_than_the_loopback_one(gds6):
    srv = gds6([_run("run.w1", "s1", root="/scratch/scope-s1", questions=1)])
    panel = planner_http.gds6_panel(dict(PLANNER, server=srv.url, workspace="w"), _rows())
    s1 = next(r for r in panel["runs"] if r["scope"] == "s1")
    assert s1["decision"] is True and s1["link"] == "" and panel["public"] is False
    assert "127.0.0.1" not in json.dumps(panel["runs"])


def test_an_unreachable_planner_marks_the_panel_and_stops_asking(tmp_path):
    panel = planner_http.gds6_panel(dict(PLANNER, server=_down(), workspace="w"),
                                    _rows(), timeout=1)
    assert panel["reachable"] is False and panel["error"] and panel["runs"] == []


def test_the_client_has_no_way_to_write():
    with pytest.raises(ValueError):
        planner_http.get("http://x.test", "w", "/api/delivery/r1/answer")
    with pytest.raises(ValueError):
        planner_http.get("http://u:p@x.test", "w", "/api/delivery/r1")
    src = Path(planner_http.__file__).read_text(encoding="utf-8")
    assert re.findall(r"method=\"(\w+)\"", src) == ["GET"]
    assert not re.search(r"\bdata=", src), "a request body would make it a write"


# --------------------------------------------------------------------------- #
# the declaration
# --------------------------------------------------------------------------- #

def test_status_and_actions_name_built_in_kinds_not_commands():
    doc, _ = fleet.get_preset("milestone")
    assert fleet.validate(doc) == []
    decl = fleet.status_declaration(doc)
    assert [s["run"] for s in decl["status"]] == ["milestone", "planner", "workers"]
    assert [a["run"] for a in decl["actions"]] == [
        "report woke", "select stop", "input concurrency", "input fail_limit", "reap w",
        "cap w", "attach all"]
    bad = json.loads(json.dumps(doc))
    bad["status"][0]["run"] = "gds6-worker status"
    bad["actions"][0]["run"] = "sh -c 'rm -rf /'"
    errs = fleet.validate(bad)
    assert any(e.startswith("status[0].run") for e in errs)
    assert any(e.startswith("actions[0].run") for e in errs)


def test_the_scheduler_workflow_has_the_task_and_the_option_the_actions_press():
    text = (Path(fleet.__file__).parent / "workflows" / "v2" / "milestone-scheduler-v2.yaml"
            ).read_text(encoding="utf-8")
    assert re.search(r"^  woke:\n", text, re.M)
    assert re.search(r"^\s+stop: \{description:", text, re.M)
    assert re.search(r"chooser: \[user, parent\]", text)


# --------------------------------------------------------------------------- #
# the status payload and the routes
# --------------------------------------------------------------------------- #

def _run_status(woke=True, stop=True, status="running"):
    return {"status": status,
            "tasks": [{"instance": "woke@87", "label": "woke"}] if woke else [],
            "choices": [{"instance": "wake.stop@88", "label": None, "choosers": ["parent", "user"],
                         "options": [{"name": "stop"}]}] if stop else []}


def _deps(board, srv_url, run=None, **extra):
    looks = {"sched": {"status": "idle", "parent": "boss", "cwd": "/ws"},
             "w1": {"status": "busy", "parent": "sched", "cwd": "/ws"}}
    runs = {"sched": [{"scope": "sched@main", "workflow": "milestone-scheduler-v2",
                       "status": "running", "current": ["깨어날 사건 대기"]}],
            "w1": [{"scope": "w1@main", "workflow": "milestone-worker-v2", "status": "running",
                    "current": ["완료 보고와 병합 결과 대기"]},
                   {"scope": "w1@main~c1", "status": "running", "current": ["gds6 설계 시작·대기"]}]}
    return {"board": lambda _d: board, "lookup": looks.get,
            "runs_of": lambda _cwd, s: runs.get(s, []),
            "run_status": lambda _cwd, _scope: run if run is not None else _run_status(),
            "public_for": lambda server: PUBLIC if server == srv_url else "",
            "threads_of": lambda s: [{"id": "th-1", "title": "s3 부분 결과 — 누가 하나", "status": "open",
                                      "updated_at": "t"}] if s == "sched" else [],
            **extra}


def _record(**kw):
    rec = {"preset": "milestone", "launch": {}, "name": "r2", "mesh": "spec-r2",
           "workspace": "ws", "board": "/ws", "sessions": ["sched", "w1"], "ok": True,
           "by": "web"}
    rec.update(kw)
    return fleet_launches.record(**rec)


def _board_with(server):
    b = _r2_board()
    planner = dict(PLANNER, server=server, workspace="w")
    from claude_launcher import workspec_import
    b.rows["E"]["description"] = (f"## 목표\nM1\n\n{workspec_import.PLANNER_HEADING}\n"
                                  + workspec_import.planner_block(planner))
    return b


def test_build_draws_the_scopes_the_planner_the_sessions_and_the_actions(home, gds6):
    srv = gds6([_run("run.w1", "s1", root="/scratch/scope-s1", questions=5)])
    rec = _record(launch={"inputs": {"spec": NAME}})
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0],
                             **_deps(_board_with(srv.url), srv.url))
    assert [r["state"] for r in out["milestone"]["rows"]][:1] == ["decision"]
    assert out["planner"]["runs"][0]["questions"] == 5
    assert out["root"] == "sched" and out["root_run"] == {"cwd": "/ws", "scope": "sched@main"}
    got = {a["id"]: (a["available"], a["node"]) for a in out["actions"]}
    assert (got["wake"], got["stop"]) == ((True, "woke@87"), (True, "wake.stop@88"))
    s3 = next(r for r in out["milestone"]["rows"] if r["id"] == "s3")
    assert [t["id"] for t in s3["threads"]] == ["th-1"], "the root's thread on s3 is linked"
    w1 = next(s for s in out["sessions"] if s["session"] == "w1")
    assert "gds6 설계 시작·대기" in w1["runs"][1]["current"]


def test_an_unreachable_planner_leaves_the_scope_table_whole(home):
    rec = _record(launch={"inputs": {"spec": NAME}})
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0],
                             **_deps(_board_with(_down()), "x"))
    assert out["planner"]["reachable"] is False
    assert len(out["milestone"]["rows"]) == 6 and out["milestone"]["error"] == ""


def test_actions_are_unavailable_when_their_task_or_choice_is_closed(home):
    rec = _record(launch={"inputs": {"spec": NAME}})
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0],
                             **_deps(_board_with(_down()), "x",
                                     run=_run_status(woke=False, stop=False)))
    pressed = [a for a in out["actions"] if a["id"] in ("wake", "stop")]
    assert [a["available"] for a in pressed] == [False, False]
    assert all(a["why"] for a in pressed)


def _serve(scenario, deps, pressed):
    async def go():
        app = web.Application()
        app["fleet_status_deps"] = deps
        fleet_api.install(app, board=deps["board"])
        async with TestClient(TestServer(app)) as client:
            await scenario(client)
    orig = fleet_status.apply_action
    fleet_status.apply_action = lambda action, slot, by="", value=None: (
        pressed.append((action["verb"], action["node"], action["target"], slot)
                       + ((value,) if action["verb"] == "input" else ()))
        or {"status": "running", "inputs": {action["target"]: value}})
    try:
        asyncio.run(go())
    finally:
        fleet_status.apply_action = orig


def test_the_routes_answer_the_status_and_let_only_a_person_press(home, gds6):
    srv = gds6([])
    rec = _record(launch={"inputs": {"spec": NAME}})
    pressed = []

    async def scenario(client):
        r = await client.get(f"/api/fleet/launches/{rec['id']}/status")
        assert r.status == 200
        assert (await r.json())["milestone"]["rows"][0]["id"] == "s1"
        assert (await client.get("/api/fleet/launches/fl-none/status")).status == 404
        agent = {actors.HEADER: actors.header_value(actors.AGENT, "s9")}
        r = await client.post(f"/api/fleet/launches/{rec['id']}/actions/stop", json={}, headers=agent)
        assert r.status == 403
        assert pressed == []
        r = await client.post(f"/api/fleet/launches/{rec['id']}/actions/stop", json={})
        assert r.status == 200, await r.text()
        r = await client.post(f"/api/fleet/launches/{rec['id']}/actions/wake", json={})
        assert r.status == 200
        assert (await client.post(f"/api/fleet/launches/{rec['id']}/actions/nope", json={})).status == 404
    _serve(scenario, _deps(_board_with(srv.url), srv.url), pressed)
    assert pressed == [("select", "wake.stop@88", "stop", {"cwd": "/ws", "scope": "sched@main"}),
                       ("report", "woke@87", "woke", {"cwd": "/ws", "scope": "sched@main"})]
    assert all(m == "GET" for m, _ in srv.seen)


def test_status_reads_share_one_build_and_a_press_builds_none(home, monkeypatch):
    """claunch-wg1xf: the Fleet card polls the status every ~15 s; when a
    build ran longer, every poll started its own and 29 builds held the
    daemon's interactive pool. claunch-3gvfu: a press reads only what it
    needs (action_view), not the whole build, and the next read builds anew."""
    rec = _record(launch={"inputs": {"spec": NAME}})
    calls, gate = [], threading.Event()

    def slow(rec_, *, preset, **_deps):
        calls.append(rec_["id"])
        gate.wait(10)
        return {"n": len(calls), "actions": [], "root_run": None}

    monkeypatch.setattr(fleet_status, "build", slow)

    async def scenario(client):
        url = f"/api/fleet/launches/{rec['id']}/status"
        reads = [asyncio.ensure_future(client.get(url)) for _ in range(5)]
        await asyncio.sleep(0.3)
        gate.set()
        assert [(await r.json())["n"] for r in await asyncio.gather(*reads)] == [1] * 5
        assert (await (await client.get(url)).json())["n"] == 1, "a young answer is reused"
        r = await client.post(f"/api/fleet/launches/{rec['id']}/actions/wake", json={})
        assert r.status == 200, await r.text()
        assert len(calls) == 1, "a press does not build the status"
        assert (await (await client.get(url)).json())["n"] == 2, "the press dropped the answer"
        monkeypatch.setattr(fleet_status, "STATUS_TTL", 0.0)
        old = await (await client.get(url)).json()
        assert old["n"] == 2 and old["cache"]["refreshing"] is True, \
            "an old answer comes at once while the next is built (claunch-nczcp)"
        for _ in range(50):
            if len(calls) == 3:
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.2)
        assert (await (await client.get(url)).json())["n"] == 3, "the next read has it"
    _serve(scenario, _deps(_board_with(_down()), "x"), [])


def test_an_old_answer_comes_at_once_with_its_age_and_a_failure_keeps_it(home, monkeypatch):
    """claunch-nczcp: the first build of a 255-scope milestone was 30 s, and
    every read past the TTL waited for its own. A read past the TTL now
    gets the last answer at once, says how old it is and that a new one is
    being built; a build that fails leaves that answer in place."""
    rec = _record(launch={"inputs": {"spec": NAME}})
    calls, gate, fail = [], threading.Event(), []

    def slow(rec_, *, preset, **_deps):
        calls.append(rec_["id"])
        if len(calls) > 1:
            gate.wait(10)
        if fail:
            raise milestone.MilestoneError("board gone")
        return {"n": len(calls), "actions": [], "root_run": None}

    monkeypatch.setattr(fleet_status, "build", slow)

    async def scenario(client):
        url = f"/api/fleet/launches/{rec['id']}/status"
        first = await (await client.get(url)).json()
        assert first["n"] == 1 and first["cache"] == {"age_s": 0.0, "refreshing": False}
        monkeypatch.setattr(fleet_status, "STATUS_TTL", 0.0)
        await asyncio.sleep(0.2)
        stale = await asyncio.wait_for((await client.get(url)).json(), 2)
        assert stale["n"] == 1 and stale["cache"]["refreshing"] is True
        assert stale["cache"]["age_s"] >= 0.1
        again = await asyncio.wait_for((await client.get(url)).json(), 2)
        assert again["n"] == 1 and len(calls) == 2, "the running build is joined, not doubled"
        fail.append(1)
        gate.set()
        for _ in range(50):
            await asyncio.sleep(0.05)
            kept = await (await client.get(url)).json()
            if len(calls) >= 3:
                break
        assert kept["n"] == 1, "a failed build keeps the last answer"
    _serve(scenario, _deps(_board_with(_down()), "x"), [])


def _no_display_reads(monkeypatch):
    """Make the status build's display-only reads fail: a press that still
    ran them is a 500. Counts the milestone state reads."""
    def boom(*_a, **_k):
        raise AssertionError("a press read what only the status screen shows")
    for mod, name in ((milestone, "scope_rows"), (fleet_status, "human_steps"),
                      (fleet_status, "progress"), (planner_http, "gds6_panel")):
        monkeypatch.setattr(mod, name, boom)
    states = []
    orig = milestone.state
    monkeypatch.setattr(milestone, "state", lambda *a, **k: states.append(1) or orig(*a, **k))
    return states


def test_a_press_reads_no_scope_rows_and_the_state_only_for_reap_and_cap(home, monkeypatch):
    """claunch-3gvfu: a press ran the whole build (28 s for a 227-scope
    milestone, 20 s of it the scope rows) before it read its body, and the
    page gave up at 30 s. A report press reads the root run only; a reap
    press also reads the milestone state, the one board read it needs."""
    rec, _d, deps = _managed(home)
    pressed = []
    states = _no_display_reads(monkeypatch)

    async def scenario(client):
        r = await client.post(f"/api/fleet/launches/{rec['id']}/actions/wake", json={})
        assert r.status == 200, await r.text()
        assert states == [], "a report press reads no milestone state"
        r = await client.post(f"/api/fleet/launches/{rec['id']}/actions/reap", json={"session": "w2"})
        assert r.status == 409 and "범위를 쥐고 있다: s2" in (await r.json())["error"]
        assert states == [1], "a reap press reads the state once"
    _serve(scenario, deps, pressed)
    assert pressed == [("report", "woke@87", "woke", {"cwd": "/ws", "scope": "sched@main"})]


def test_a_press_reads_its_body_before_anything_else(home, monkeypatch):
    """claunch-3gvfu: the body was read after the build, so a press whose
    connection was gone ran the 45 s build and then died on request.json()."""
    rec, _d, deps = _managed(home)
    views = []
    orig = fleet_status.action_view
    monkeypatch.setattr(fleet_status, "action_view", lambda *a, **k: views.append(1) or orig(*a, **k))

    async def scenario(client):
        r = await client.post(f"/api/fleet/launches/{rec['id']}/actions/wake", data=b"{not json",
                              headers={"Content-Type": "application/json"})
        assert r.status == 400
        assert views == [], "a bad body reads nothing"
        r = await client.post(f"/api/fleet/launches/{rec['id']}/actions/wake", json={})
        assert r.status == 200 and views == [1]
    _serve(scenario, deps, [])


def test_the_screen_and_the_press_judge_every_action_alike(home):
    """claunch-3gvfu: build (what the screen offers) and action_view (what
    a press takes) call one actions_of; for the same facts every action's
    available and why agree."""
    rec, _d, deps = _managed(home)
    preset = fleet.get_preset("milestone")[0]
    screen = fleet_status.build(rec, preset=preset, **deps)
    for a in screen["actions"]:
        press = fleet_status.action_view(rec, preset=preset, aid=a["id"], **deps)
        got = next(x for x in press["actions"] if x["id"] == a["id"])
        assert (got["available"], got["why"]) == (a["available"], a["why"]), a["id"]
        assert press["root"] == screen["root"] and press["root_run"] == screen["root_run"]
    reap = fleet_status.action_view(rec, preset=preset, aid="reap", **deps)
    assert reap["workers"]["rows"] == screen["workers"]["rows"], "reap sees the same workers"


def test_an_attach_press_is_judged_on_the_delegations_now_not_the_cached_status(home):
    """claunch-3gvfu: the status cache may still offer attach after a
    delegation was written (another tab, the scheduler); the press reads the
    delegations again and refuses, so one launch never gets a group twice."""
    from claude_launcher.daemon import spawn_delegation
    rec, deps = _legacy(home)
    url = f"/api/fleet/launches/{rec['id']}/actions/attach"

    async def scenario(client):
        s = await (await client.get(f"/api/fleet/launches/{rec['id']}/status")).json()
        assert {a["id"]: a for a in s["actions"]}["attach"]["available"] is True
        plan = fleet_status.attach_plan(rec, fleet.get_preset("milestone")[0], root="mz-f1-sched",
                                        target="all", lookup=deps["lookup"])
        fleet_status.apply_attach(rec, plan, by="elsewhere")  # behind the cache's back
        s = await (await client.get(f"/api/fleet/launches/{rec['id']}/status")).json()
        assert {a["id"]: a for a in s["actions"]}["attach"]["available"] is True, "still cached"
        r = await client.post(url, json={"confirm": True}, headers=COOKIE)
        assert r.status == 409 and "위임이 이미 있다" in (await r.json())["error"]
    _serve_people(scenario, deps)
    groups = [d["group"] for d in spawn_delegation.of_launch(rec["id"])]
    assert sorted(groups) == sorted(set(groups)), "no group was attached twice"


# --------------------------------------------------------------------------- #
# the management screen (claunch-rlta1): input, reap and the workers status
# --------------------------------------------------------------------------- #

def _managed(home, *, looks=None):
    """A launch with a delegation that made w2 (holds s2, running), w4 (idle)
    and w9 (exited). On the r2 board s1 is a decision scope under w1. gds6
    refuses at once (:func:`_no_gds6`): a connect to the closed port cost each
    of these tests ~4 s (claunch-hu9f6)."""
    from claude_launcher.daemon import spawn_delegation
    rec = _record(launch={"inputs": {"spec": NAME}}, sessions=["sched"])
    d = spawn_delegation.record(launch=rec["id"], holder="sched", by="web", group={
        "group": "w", "label": "워커", "workflow": "milestone-worker-v2", "max": 3})
    for name in ("w2", "w4", "w9"):
        spawn_delegation.add_created(d["id"], name)
    run = dict(_run_status(), inputs={"spec": NAME, "concurrency": 1, "fail_limit": 3})
    deps = _deps(_board_with(_down()), "x", run=run, opener=_no_gds6)
    table = {"sched": {"status": "idle", "parent": "boss", "cwd": "/ws"},
             "w2": {"status": "busy", "parent": "sched", "cwd": "/ws"},
             "w4": {"status": "idle", "parent": "sched", "cwd": "/ws"},
             "w9": {"status": "exited", "parent": "sched", "cwd": "/ws"}}
    table.update(looks or {})
    deps["lookup"] = table.get
    return rec, d, deps


def test_the_workers_status_classes_each_delegated_worker(home):
    rec, d, deps = _managed(home)
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0], **deps)
    w = out["workers"]
    rows = {r["session"]: r for r in w["rows"]}
    assert set(rows) == {"w2", "w4"}, "an exited member is not a worker row"
    assert rows["w2"]["class"] == "active" and rows["w2"]["scopes"] == ["s2"]
    assert rows["w2"]["reapable"] is False and "s2(진행 중)" in rows["w2"]["why"]
    assert rows["w4"]["class"] == "idle" and rows["w4"]["reapable"] is True
    assert w["delegations"][0]["max"] == 3 and w["live"] == 2 and w["room"] == 1
    acts = {a["id"]: a for a in out["actions"]}
    assert acts["concurrency"]["available"] is True and acts["concurrency"]["value"] == 1
    assert acts["reap"]["available"] is True and acts["reap"]["group"] == "w"


def test_a_worker_on_a_decision_scope_is_parked_and_not_reapable(home):
    rec, d, deps = _managed(home)
    b = _board_with(_down())
    b.rows["s1"]["assignee"] = "w4"   # s1 is the board's decision scope
    deps["board"] = lambda _d: b
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0], **deps)
    w4 = next(r for r in out["workers"]["rows"] if r["session"] == "w4")
    assert w4["class"] == "parked" and w4["reapable"] is False
    assert "결정 대기·hold" in w4["why"]


def test_an_input_press_writes_the_run_input_and_a_value_over_the_cap_asks_first(home):
    from claude_launcher.daemon import spawn_delegation
    rec, d, deps = _managed(home)
    pressed = []
    url = f"/api/fleet/launches/{rec['id']}/actions/concurrency"

    async def scenario(client):
        r = await client.post(url, json={"value": 2})
        assert r.status == 200, await r.text()
        assert "cap" not in await r.json()
        assert (await client.post(url, json={})).status == 400
        # over the cap (3): asks, writes nothing
        r = await client.post(url, json={"value": 5})
        body = await r.json()
        assert r.status == 409 and body["needs_cap"] == {
            "max": 3, "wanted": 5, "delegation": d["id"], "group": "w", "ceiling": 6}
        assert spawn_delegation.get(d["id"])["max"] == 3
        # confirmed: the input is written and the cap raised with it
        r = await client.post(url, json={"value": 5, "cap": True})
        assert r.status == 200, await r.text()
        assert (await r.json())["cap"] == {"delegation": d["id"], "max": 5}
        row = spawn_delegation.get(d["id"])
        assert row["max"] == 5 and row["max_changes"][0]["from"] == 3
        # past the param's max (6): refused even when confirmed
        r = await client.post(url, json={"value": 7, "cap": True})
        assert r.status == 409 and (await r.json())["cap"]["ceiling"] == 6
        agent = {actors.HEADER: actors.header_value(actors.AGENT, "sched")}
        assert (await client.post(url, json={"value": 2}, headers=agent)).status == 403
    _serve(scenario, deps, pressed)
    slot = {"cwd": "/ws", "scope": "sched@main"}
    assert pressed == [("input", "", "concurrency", slot, 2),
                       ("input", "", "concurrency", slot, 5)]


def test_a_cap_with_no_declared_max_is_never_raised(home, monkeypatch):
    # s469's review of #2265: a preset whose cap param declares no max left
    # cap_ceiling None, and the confirmed press raised the cap without limit.
    from claude_launcher.daemon import spawn_delegation
    doc = json.loads(json.dumps(fleet.get_preset("milestone")[0]))
    doc["params"]["workers"].pop("max")
    assert fleet_status.cap_ceiling(doc, "w") is None
    assert fleet_status.cap_ceiling(fleet.get_preset("milestone")[0], "w") == 6
    rec, d, deps = _managed(home)
    monkeypatch.setattr(fleet_status, "cap_ceiling", lambda preset, group: None)
    pressed = []
    url = f"/api/fleet/launches/{rec['id']}/actions/concurrency"

    async def scenario(client):
        r = await client.post(url, json={"value": 5, "cap": True})
        body = await r.json()
        assert r.status == 409 and "최대값을 선언하지 않아" in body["error"]
        assert spawn_delegation.get(d["id"])["max"] == 3
        r = await client.post(url, json={"value": 3})
        assert r.status == 200, "a value within the cap is still written"
    _serve(scenario, deps, pressed)
    assert [p[-1] for p in pressed] == [3]


def test_reap_ends_an_idle_worker_and_refuses_one_holding_a_scope(home, monkeypatch):
    from claude_launcher.daemon import api as daemon_api
    rec, d, deps = _managed(home)
    killed = []

    class Manager:
        def get(self, name):
            return name

        def kill(self, name, force=False, by=None):
            killed.append((name, (by or {}).get("kind")))

    async def no_winddown(request, session, *, force, by=None):
        return False
    monkeypatch.setattr(daemon_api, "_winding_down", no_winddown)
    url = f"/api/fleet/launches/{rec['id']}/actions/reap"

    async def go():
        app = web.Application()
        app["fleet_status_deps"] = deps
        app["manager"] = Manager()
        fleet_api.install(app, board=deps["board"])
        async with TestClient(TestServer(app)) as client:
            r = await client.post(url, json={"session": "w2"})
            assert r.status == 409 and "s2" in (await r.json())["error"]
            r = await client.post(url, json={"session": "stranger"})
            assert r.status == 409
            agent = {actors.HEADER: actors.header_value(actors.AGENT, "sched")}
            assert (await client.post(url, json={"session": "w4"}, headers=agent)).status == 403
            r = await client.post(url, json={"session": "w4"})
            assert r.status == 200 and (await r.json())["killed"] is True
    asyncio.run(go())
    assert [k[0] for k in killed] == ["w4"]


def test_reap_must_name_a_lazy_group_and_workers_needs_one():
    doc = json.loads(json.dumps(fleet.get_preset("milestone")[0]))
    doc["actions"].append({"id": "reap-x", "label": "x", "run": "reap sched"})
    assert any("reap names a spawn: lazy group" in e for e in fleet.validate(doc))
    doc = json.loads(json.dumps(fleet.get_preset("milestone")[0]))
    # Only the workers group: the verifier group (claunch-hj97k.3) is lazy too.
    doc["root"]["children"] = doc["root"]["children"][:1]
    doc["root"]["children"][0].pop("spawn")
    doc["root"]["children"][0].pop("max")
    doc["root"]["children"][0]["count"] = 1
    errs = fleet.validate(doc)
    assert any("workers needs a spawn: lazy group" in e for e in errs)


def test_an_action_whose_task_is_not_open_is_refused(home):
    rec = _record(launch={"inputs": {"spec": NAME}})
    pressed = []

    async def scenario(client):
        r = await client.post(f"/api/fleet/launches/{rec['id']}/actions/wake", json={})
        assert r.status == 409 and "woke" in (await r.json())["error"]
    _serve(scenario, _deps(_board_with(_down()), "x",
                           run=_run_status(woke=False)), pressed)
    assert pressed == []


def test_a_contract_v3_run_from_another_host_is_known_by_its_scope_branch(gds6):
    # claunch-u5ql1: under planner contract v3 the run's root is gds6's own
    # clone, so the scope worktree name is not there; the branch scope/<id> is.
    srv = gds6([_run("run.hand", "s1", root="/gds6/code", branch="feature/x",
                     created="2026-11-15T07:32:13Z"),
                _run("run.v3", "s1", root="/gds6/code", branch="scope/s1", questions=2)])
    panel = planner_http.gds6_panel(dict(PLANNER, server=srv.url, workspace="w"), _rows(),
                                    public=PUBLIC)
    s1 = next(r for r in panel["runs"] if r["scope"] == "s1")
    assert s1["run"] == "run.v3" and s1["decision"] is True


# --------------------------------------------------------------------------- #
# claunch-zjbjs: which milestone fleet a session belongs to
# --------------------------------------------------------------------------- #

def _members(records, looks):
    presets = {"milestone": fleet.get_preset("milestone")[0], "plain": {"fleet": 1, "status": []}}
    return fleet_status.members(records, preset_of=lambda r: presets.get(r.get("preset")),
                                lookup=looks.get)


def test_members_name_the_scheduler_and_its_workers_of_a_milestone_launch():
    looks = {"sched": {"parent": "boss"}, "w1": {"parent": "sched"}, "w2": {"parent": "sched"}}
    out = _members([{"id": "fl-1", "preset": "milestone", "sessions": ["sched", "w1", "w2"]}], looks)
    assert {n: (m["launch"], m["role"]) for n, m in out.items()} == {
        "sched": ("fl-1", "scheduler"), "w1": ("fl-1", "worker"), "w2": ("fl-1", "worker")}
    assert out["w1"]["root"] == "sched"


def test_members_skip_a_preset_without_the_milestone_status_and_keep_the_newest():
    recs = [{"id": "fl-new", "preset": "milestone", "sessions": ["s2", "w9"]},
            {"id": "fl-plain", "preset": "plain", "sessions": ["p1"]},
            {"id": "fl-old", "preset": "milestone", "sessions": ["s1", "w9"]}]
    out = _members(recs, {})
    assert "p1" not in out, "a launch whose preset draws no milestone offers no Fleet pane"
    assert out["w9"]["launch"] == "fl-new", "records come newest first; the newer launch wins"
    # No registry record: the launch order names the root.
    assert out["s1"]["role"] == "scheduler" and out["s2"]["role"] == "scheduler"


def test_members_of_a_deleted_preset_are_not_offered():
    assert fleet_status.members([{"id": "fl-x", "preset": "gone", "sessions": ["a"]}],
                                preset_of=lambda _r: None, lookup=lambda _n: None) == {}


def test_the_members_route_answers_the_map(home):
    _record(launch={"inputs": {"spec": NAME}})

    async def scenario(client):
        r = await client.get("/api/fleet/members")
        assert r.status == 200
        got = (await r.json())["members"]
        assert {n: m["role"] for n, m in got.items()} == {"sched": "scheduler", "w1": "worker"}
    _serve(scenario, _deps(_board_with(_down()), "x"), [])


# --------------------------------------------------------------------------- #
# human steps: the play check approved on the Fleet card (claunch-f92qg)
# --------------------------------------------------------------------------- #

H1, H2 = "1" * 40, "2" * 40
M1, M2 = "a" * 40, "b" * 40


def _check_board(build="build not run (the epic records no build_command)"):
    b = milestone_board(scopes=("s1",), planner=dict(PLANNER, server=_down()))
    b.rows["s1"]["status"] = "closed"
    b.rows["check"]["description"] = "- 첫 판을 끝까지 한다\n- 저장·불러오기"
    b.comment("check", f"CONFIRM REQUESTED @ {H1}\n- build: {build}")
    return b


def _step_deps(b, now):
    d = _deps(b, "x")
    d["heads"] = lambda _planner, _mode: dict(now, error="")
    return d


@web.middleware
async def _auth_as(request, handler):
    """The daemon's auth middleware, reduced: ``X-Test-Auth: cookie`` is a
    dashboard login, anything else a bearer token."""
    request[actors.AUTH_VIA_KEY] = ("cookie" if request.headers.get("X-Test-Auth") == "cookie"
                                    else "token")
    return await handler(request)


def _serve_steps(scenario, deps):
    async def go():
        app = web.Application(middlewares=[_auth_as])
        app["fleet_status_deps"] = deps
        fleet_api.install(app, board=deps["board"])
        async with TestClient(TestServer(app)) as client:
            await scenario(client)
    asyncio.run(go())


COOKIE = {"X-Test-Auth": "cookie"}


def test_the_status_payload_and_the_steps_route_carry_one_record(home):
    b = _check_board()
    now = {"integration_head": H1, "master_head": M1}
    rec = _record(launch={"inputs": {"spec": NAME}})
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0], **_step_deps(b, now))
    [step] = out["human_steps"]
    assert step["state"] == "awaiting" and step["launch"] == rec["id"]
    assert step["items"] == ["첫 판을 끝까지 한다", "저장·불러오기"]
    assert step["build"]["state"] == "not-run" and step["landing_mode"] == "local"
    assert (step["integration_head"], step["master_head"]) == (H1, M1)

    async def scenario(client):
        lst = await (await client.get(f"/api/fleet/launches/{rec['id']}/human-steps")).json()
        one = await (await client.get(
            f"/api/fleet/launches/{rec['id']}/human-steps/check")).json()
        every = await (await client.get("/api/fleet/human-steps")).json()
        # The card (status), the list, the detail and every-launch read one record.
        assert lst["steps"] == [step] and one["step"] == step and every["steps"] == [step]
        assert (await client.get(
            f"/api/fleet/launches/{rec['id']}/human-steps/nope")).status == 404
    _serve_steps(scenario, _step_deps(b, now))


def test_only_the_dashboard_cookie_approves_and_the_server_names_the_person(home):
    b = _check_board()
    now = {"integration_head": H1, "master_head": M1}
    rec = _record(launch={"inputs": {"spec": NAME}})
    url = f"/api/fleet/launches/{rec['id']}/human-steps/check/approve"
    body = {"head": H1, "master": M1, "build_not_run_ok": True, "by": "s9"}

    async def scenario(client):
        # A bearer token (a shell, the MCP server, an agent session's CLI).
        r = await client.post(url, json=body)
        assert r.status == 403 and milestone.APPROVE_WHERE in (await r.json())["error"]
        # A declared agent or cflow actor, even with the cookie.
        for kind in (actors.AGENT, actors.CFLOW):
            r = await client.post(url, json=body, headers={
                **COOKIE, actors.HEADER: actors.header_value(kind, "s9")})
            assert r.status == 403
        assert not any(c.startswith("CONFIRM APPROVED") for c in b.rows["check"]["comments"])
        r = await client.post(url, json=body, headers=COOKIE)
        assert r.status == 200, await r.text()
        got = await r.json()
        assert got["again"] is False and got["step"]["state"] == "approved"
        # The double click: the same approval, one record.
        r2 = await (await client.post(url, json=body, headers=COOKIE)).json()
        assert r2["again"] is True and r2["approval"] == got["approval"]
    _serve_steps(scenario, _step_deps(b, now))
    approved = [c for c in b.rows["check"]["comments"] if c.startswith("CONFIRM APPROVED")]
    assert len(approved) == 1
    assert f"- by: {fleet_status.DASHBOARD_PERSON}" in approved[0] and "s9" not in approved[0]
    # The press also wrote the approval ledger, once (claunch-6swj3): the
    # comment alone would read as no approval.
    lines = milestone.approval_ledger().read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["approval"] == milestone.approval_id(H1, M1)
    assert row["by"] == fleet_status.DASHBOARD_PERSON


def test_moved_heads_are_a_409_with_the_new_heads_and_build_not_run_needs_the_second_ok(home):
    b = _check_board()
    now = {"integration_head": H1, "master_head": M2}  # only master moved
    rec = _record(launch={"inputs": {"spec": NAME}})
    url = f"/api/fleet/launches/{rec['id']}/human-steps/check/approve"

    async def scenario(client):
        r = await client.post(url, json={"head": H1, "master": M1, "build_not_run_ok": True},
                              headers=COOKIE)
        got = await r.json()
        assert r.status == 409 and got["stale"] is True
        assert got["current"] == {"integration_head": H1, "master_head": M2}
        assert "다시 확인해 주세요" in got["error"]
        r = await client.post(url, json={"head": H1, "master": M2}, headers=COOKIE)
        assert r.status == 409 and "build was not run" in (await r.json())["error"]
        assert (await client.post(url, json={}, headers=COOKIE)).status == 400
    _serve_steps(scenario, _step_deps(b, now))
    assert not any(c.startswith("CONFIRM APPROVED") for c in b.rows["check"]["comments"])


def test_a_problem_from_the_card_splits_a_scope_and_only_a_person_reports_it(home):
    b = _check_board()
    now = {"integration_head": H1, "master_head": M1}
    rec = _record(launch={"inputs": {"spec": NAME}})
    url = f"/api/fleet/launches/{rec['id']}/human-steps/check/problem"

    async def scenario(client):
        assert (await client.post(url, json={"text": "x"})).status == 403
        r = await client.post(url, json={"text": "2판에서 멈춘다"}, headers=COOKIE)
        assert r.status == 200, await r.text()
        new = (await r.json())["scope"]
        assert new in b.rows["check"]["blocked_by"]
        step = (await (await client.get(
            f"/api/fleet/launches/{rec['id']}/human-steps/check")).json())["step"]
        assert step["state"] == "scopes-open" and new in step["scopes"]["split"]
    _serve_steps(scenario, _step_deps(b, now))


def test_through_the_real_daemon_a_token_is_refused_and_the_cookie_approves(home):
    """The daemon's own auth: the bearer token every session and the MCP
    server hold cannot approve; the dashboard login cookie can."""
    import time
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager
    b = _check_board()
    now = {"integration_head": H1, "master_head": M1}
    rec = _record(launch={"inputs": {"spec": NAME}})
    url = f"/api/fleet/launches/{rec['id']}/human-steps/check/approve"
    body = {"head": H1, "master": M1, "build_not_run_ok": True}

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr))
        app["fleet_status_deps"] = _step_deps(b, now)
        client = TestClient(TestServer(app))
        await client.start_server()
        app["cookie_sessions"].add("dash-cookie")
        try:
            bearer = {"Authorization": "Bearer sekrit"}
            r = await client.post(url, json=body, headers=bearer)
            assert r.status == 403, await r.text()
            r = await client.post(url, json=body, headers={
                **bearer, actors.HEADER: actors.header_value(actors.AGENT, "s9")})
            assert r.status == 403
            # Reading is open to the token (the MCP tools read the same record).
            r = await client.get(f"/api/fleet/launches/{rec['id']}/human-steps", headers=bearer)
            assert r.status == 200 and (await r.json())["steps"][0]["state"] == "awaiting"
            r = await client.post(url, json=body,
                                  headers={"Cookie": f"{app['cookie_name']}=dash-cookie"})
            assert r.status == 200, await r.text()
        finally:
            await mgr.shutdown_all()
            await client.close()
    asyncio.run(run())
    assert sum(c.startswith("CONFIRM APPROVED") for c in b.rows["check"]["comments"]) == 1


class _FakeDaemonClient:
    def __init__(self):
        self.calls = []

    def post(self, path, body=None, **kw):
        self.calls.append(("POST", path, body))
        return {"ok": True}

    def get(self, path, **kw):
        self.calls.append(("GET", path, None))
        return {"steps": []}


def test_the_mcp_tool_reads_and_posts_a_card_and_has_no_way_to_approve(home, monkeypatch):
    from claude_launcher import mesh_mcp
    fake = _FakeDaemonClient()
    monkeypatch.setattr(mesh_mcp, "_client", lambda: fake)
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    mesh_mcp.call_tool("human_steps", {})
    mesh_mcp.call_tool("human_steps", {"launch": "fl-1"})
    mesh_mcp.call_tool("human_steps", {"launch": "fl-1", "check": "chk"})
    mesh_mcp.call_tool("human_steps", {"launch": "fl-1", "check": "chk", "post": True})
    assert fake.calls == [
        ("GET", "/api/fleet/human-steps", None),
        ("GET", "/api/fleet/launches/fl-1/human-steps", None),
        ("GET", "/api/fleet/launches/fl-1/human-steps/chk", None),
        ("POST", "/api/fleet/launches/fl-1/human-steps/chk/card", {"session": "s1"})]
    # Whatever arguments it is given, no call reaches approve or problem.
    for args in ({"launch": "fl-1", "check": "chk", "approve": True},
                 {"launch": "fl-1", "check": "chk/approve"}):
        mesh_mcp.call_tool("human_steps", args)
    assert not any(p.endswith(("/approve", "/problem")) for _m, p, _b in fake.calls)
    assert fake.calls[-1][1] == "/api/fleet/launches/fl-1/human-steps/chk%2Fapprove"
    tool = next(t for t in mesh_mcp.TOOLS if t["name"] == "human_steps")
    assert set(tool["inputSchema"]["properties"]) == {"launch", "check", "post"}
    assert not [t["name"] for t in mesh_mcp.TOOLS
                if re.search(r"approv", t["name"]) and "flow" not in t["name"]]


def test_a_card_is_posted_once_per_heads_and_only_while_a_person_is_awaited(home):
    from claude_launcher.threads.store import ThreadStore
    b = _check_board()
    now = {"integration_head": H1, "master_head": M1}
    rec = _record(launch={"inputs": {"spec": NAME}})
    url = f"/api/fleet/launches/{rec['id']}/human-steps/check/card"
    store = ThreadStore(home / "threads.db")

    async def go():
        app = web.Application(middlewares=[_auth_as])
        app["fleet_status_deps"] = _step_deps(b, now)
        app["threads"] = store
        fleet_api.install(app, board=lambda _d: b)
        async with TestClient(TestServer(app)) as client:
            r = await client.post(url, json={"session": "sched"})
            assert r.status == 200, await r.text()
            got = await r.json()
            assert got["posted"] is True and milestone.APPROVE_WHERE in got["note"]
            again = await (await client.post(url, json={"session": "sched"})).json()
            assert again["again"] is True
            now["master_head"] = M2   # new HEADs: a new card
            assert (await (await client.post(url, json={"session": "sched"})).json())["posted"]
            b.comment("check", "CONFIRM LANDED ca-x " + "c" * 40)
            b.rows["E"]["comments"].append("MILESTONE ON MASTER\n- master: " + "c" * 40)
            r = await client.post(url, json={"session": "sched"})
            assert r.status == 409
    asyncio.run(go())
    assert not any(c.startswith("CONFIRM APPROVED") for c in b.rows["check"]["comments"])


# --------------------------------------------------------------------------- #
# the progress bar (claunch-t9sda)
# --------------------------------------------------------------------------- #

def contract_v1_row(milestone="M1", *, blocker=None, counts=True):
    """One ``milestones[]`` row in the shape gds6-8mndu CONTRACT v1 (comment
    11137) names, every field present."""
    return {
        "milestone": milestone, "kind": "segment",
        "design": {"counts": ({"features": 10, "covered": 6, "excluded": 1, "remaining": 3}
                              if counts else None),
                   "scopes": 4, "excluded_scopes": 1, "exportable": True},
        "implementation": {"runs": {"done": 1, "running": 1, "waiting": 1, "failed": 0,
                                    "stopped": 0, "none": 0},
                           "rules": 8, "implement_here": 8,
                           "status": {"implemented": 3, "in_progress": 2, "unimplemented": 3,
                                      "unknown": 0},
                           "off_master": 1, "unassigned": 0},
        "blocker": blocker,
    }


def contract_v1_body(rows):
    return {"ok": True, "computed_at": "2026-11-18T07:00:00Z", "stages": "ok",
            "board_error": None, "milestones": rows}


class ProgressServer:
    """``GET /w/w/api/milestone-progress``: answers ``body`` with ``code``
    after ``delay`` seconds. ``hits`` counts that path only; ``other`` counts
    the build's other planner reads (404 here)."""

    def __init__(self, body, code=200, delay=0.0):
        self.body, self.code, self.delay, self.hits, self.other = body, code, delay, 0, 0
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                ok = self.path == "/w/w/api/milestone-progress"
                if ok:
                    outer.hits += 1
                else:
                    outer.other += 1
                import time as _t
                _t.sleep(outer.delay if ok else 0)
                data = json.dumps(outer.body if ok else {"error": "no"}).encode()
                self.send_response(outer.code if ok else 404)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(data)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def progress_srv():
    planner_http.progress_reset()
    made = []

    def make(*a, **kw):
        s = ProgressServer(*a, **kw)
        made.append(s)
        return s
    yield make
    for s in made:
        s.close()
    planner_http.progress_reset()


def _progress_build(srv_url, board=None, **dep):
    rec = _record(launch={"inputs": {"spec": NAME}})
    d = _deps(board or _board_with(srv_url), srv_url)
    d["heads"] = lambda _p, _m: {"integration_head": H1, "master_head": M1, "error": ""}
    d.update(dep)
    return fleet_status.build(rec, preset=fleet.get_preset("milestone")[0], **d)


def _cells(out):
    return {c["key"]: c for c in out["progress"]["cells"]}


def test_the_four_cells_count_from_gds6_and_the_board(home, progress_srv):
    srv = progress_srv(contract_v1_body([contract_v1_row("M0"), contract_v1_row("M1")]))
    out = _progress_build(srv.url)
    c = _cells(out)
    assert [x["key"] for x in out["progress"]["cells"]] == [
        "design", "implementation", "landing", "confirm"]
    assert (c["design"]["done"], c["design"]["total"]) == (7, 10), "covered + excluded / features"
    assert (c["implementation"]["done"], c["implementation"]["total"]) == (1, 3), "runs done / all"
    assert c["implementation"]["sub"].startswith("규칙 구현 3 · 진행 중 2 / 8")
    assert "master 밖 1" in c["implementation"]["sub"]
    # The R2 board: s4 closed of six scopes; the epic is the source.
    assert (c["landing"]["done"], c["landing"]["total"]) == (1, 6)
    assert c["landing"]["link"] == "#/beads/E"
    assert c["confirm"]["state"] == "ok" and c["confirm"]["done"] == 0
    # The gds6 screen is linked under the public address only.
    assert c["design"]["link"] == (f"{PUBLIC}/w/w/plane/#/frames/saved?items=rules&milestone=M1")
    assert out["progress"]["gds6"]["state"] == "ok"


def test_no_public_address_gives_the_gds6_cells_no_link(home, progress_srv):
    srv = progress_srv(contract_v1_body([contract_v1_row()]))
    out = _progress_build(srv.url, public_for=lambda _s: "")
    assert _cells(out)["design"]["link"] == "" and _cells(out)["implementation"]["link"] == ""


def test_an_unreachable_gds6_empties_only_its_two_cells(home):
    planner_http.progress_reset()
    out = _progress_build(_down())
    c = _cells(out)
    assert out["progress"]["gds6"]["state"] == "unreachable"
    assert [c[k]["state"] for k in ("design", "implementation")] == ["down", "down"]
    assert c["design"]["note"] == "gds6 응답 없음" and c["design"]["done"] is None
    assert (c["landing"]["done"], c["landing"]["total"]) == (1, 6), "the board's cells are drawn"
    assert len(out["milestone"]["rows"]) == 6
    planner_http.progress_reset()


def test_a_401_is_an_auth_refusal_not_no_answer(home, progress_srv):
    srv = progress_srv({"error": "machine token refused"}, code=401)
    out = _progress_build(srv.url)
    c = _cells(out)
    assert out["progress"]["gds6"]["state"] == "auth"
    assert c["design"]["note"] == "gds6 인증 거절" != fleet_status.GDS6_DOWN["unreachable"]
    assert "machine token" in c["design"]["sub"]


def test_an_answer_without_the_milestone_row_says_so(home, progress_srv):
    srv = progress_srv(contract_v1_body([contract_v1_row("M7")]))
    out = _progress_build(srv.url)
    assert out["progress"]["gds6"]["state"] == "missing"
    assert _cells(out)["design"]["note"] == "gds6 에 이 마일스톤 없음"


def test_null_counts_leave_the_design_cell_unknown(home, progress_srv):
    srv = progress_srv(contract_v1_body([contract_v1_row(counts=False)]))
    c = _cells(_progress_build(srv.url))
    assert c["design"]["state"] == "unknown" and c["design"]["done"] is None
    assert c["implementation"]["state"] == "ok"


def test_redraws_inside_the_ttl_ask_gds6_once(home, progress_srv):
    srv = progress_srv(contract_v1_body([contract_v1_row()]))
    for _ in range(5):
        out = _progress_build(srv.url)
    assert srv.hits == 1, "five redraws, one GET"
    assert out["progress"]["gds6"]["cached"] is True


def test_the_ttl_runs_out_and_a_failure_is_cached_too(home, progress_srv):
    srv = progress_srv({"error": "x"}, code=401)
    now = [100.0]
    planner = dict(PLANNER, server=srv.url, workspace="w")
    for _ in range(3):
        got = planner_http.milestone_progress(planner, clock=lambda: now[0])
    assert (got["state"], srv.hits) == ("auth", 1)
    now[0] += planner_http.PROGRESS_TTL + 1
    planner_http.milestone_progress(planner, clock=lambda: now[0])
    assert srv.hits == 2


def test_concurrent_builds_on_an_empty_cache_ask_once(home, progress_srv):
    srv = progress_srv(contract_v1_body([contract_v1_row()]), delay=0.3)
    planner = dict(PLANNER, server=srv.url, workspace="w")
    got, start = [], threading.Barrier(4)

    def one():
        start.wait()
        got.append(planner_http.milestone_progress(planner)["state"])
    ts = [threading.Thread(target=one) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert got == ["ok"] * 4 and srv.hits == 1


def test_the_progress_read_is_a_get_on_the_allowed_path_only():
    assert any(p.match("/api/milestone-progress") for p in planner_http.ENDPOINTS)
    with pytest.raises(ValueError):
        planner_http.get("http://127.0.0.1:9", "w", "/api/milestone-progress/x")


def test_the_blocker_is_gds6s_first_with_its_turn_and_public_link(home, progress_srv):
    gb = {"code": "decision_wait", "turn": "human",
          "message": "전달 실행이 사람의 답을 기다린다", "path": "/w/w/plane/#/frames/f1?tab=delivery",
          "frame_id": "f1", "count": 1}
    srv = progress_srv(contract_v1_body([contract_v1_row(blocker=gb)]))
    b = _progress_build(srv.url)["progress"]["blocker"]
    assert (b["code"], b["turn"], b["stage"]) == ("decision_wait", "human", "implementation")
    assert b["link"] == f"{PUBLIC}/w/w/plane/#/frames/f1?tab=delivery"


def test_with_gds6_clear_the_scopes_decision_holds_it(home, progress_srv):
    srv = progress_srv(contract_v1_body([contract_v1_row()]))
    b = _progress_build(srv.url)["progress"]["blocker"]
    assert (b["code"], b["turn"], b["stage"]) == ("scope_decision", "human", "landing")
    assert "s1" in b["message"] and b["link"].endswith("/frames/s1?tab=delivery")


def test_gds6_down_still_names_the_boards_blocker(home):
    planner_http.progress_reset()
    b = _progress_build(_down())["progress"]["blocker"]
    assert b["code"] == "scope_decision"
    planner_http.progress_reset()


def test_the_play_check_drives_the_confirm_cell_and_the_blocker(home, progress_srv):
    srv = progress_srv(contract_v1_body([contract_v1_row()]))
    b = _check_board()
    from claude_launcher import workspec_import
    planner = dict(PLANNER, server=srv.url, workspace="w")
    b.rows["E"]["description"] = (f"## 목표\nM1\n\n{workspec_import.PLANNER_HEADING}\n"
                                  + workspec_import.planner_block(planner))
    out = _progress_build(srv.url, board=b)
    c, blk = _cells(out), out["progress"]["blocker"]
    assert (c["confirm"]["done"], c["confirm"]["total"], c["confirm"]["note"]) == (0, 2, "확인 대기")
    assert c["confirm"]["link"] == "#fl-hstep-check"
    assert (blk["code"], blk["turn"], blk["link"]) == ("confirm_wait", "human", "#fl-hstep-check")
    milestone.approve_check(b, NAME, head=H1, master=M1, by="user (dashboard login)",
                            build_not_run_ok=True, read_heads=lambda _p, _m: {
                                "integration_head": H1, "master_head": M1, "error": ""})
    out = _progress_build(srv.url, board=b)
    c, blk = _cells(out), out["progress"]["blocker"]
    assert c["confirm"]["done"] == 1 and c["confirm"]["note"] == "승인됨 · 병합 대기"
    assert (blk["code"], blk["turn"], blk["who"]) == ("land_wait", "agent", "sched"), \
        "the scheduler session is named as the one whose turn it is"


# --------------------------------------------------------------------------- #
# claunch-q2f9b: the workers cap line, the 「워커 상한」 action and attaching a
# delegation to a launch that has none (a launch from before claunch-rlta1)
# --------------------------------------------------------------------------- #

def _serve_people(scenario, deps):
    """``_serve_steps`` with the real apply_action stubbed out: the cap and
    attach presses write the delegation file, never a run."""
    _serve_steps(scenario, deps)


def test_the_cap_line_says_why_there_is_none_and_attach_is_offered(home):
    rec = _record(launch={"inputs": {"spec": NAME}})
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0],
                             **_deps(_board_with(_down()), "x", opener=_no_gds6))
    w = out["workers"]
    assert w["delegations"] == [] and w["over"] == 0
    assert w["why"] == "이 launch 에는 위임이 없어 새 워커는 모두 승인 카드"
    acts = {a["id"]: a for a in out["actions"]}
    assert acts["cap"]["available"] is False and "워커 위임 붙이기" in acts["cap"]["why"]
    assert acts["attach"]["available"] is True and acts["attach"]["target"] == "all"


def test_a_revoked_delegation_is_the_reason_given(home):
    from claude_launcher.daemon import spawn_delegation
    rec = _record(launch={"inputs": {"spec": NAME}})
    d = spawn_delegation.record(launch=rec["id"], holder="sched", by="web", group={
        "group": "w", "label": "워커", "workflow": "milestone-worker-v2", "max": 3})
    spawn_delegation.revoke(d["id"], "holder session ended")
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0],
                             **_deps(_board_with(_down()), "x", opener=_no_gds6))
    assert out["workers"]["why"].startswith("위임이 해지됐다(holder session ended)")


def _capped(home, concurrency=2):
    rec, d, deps = _managed(home)
    deps["run_status"] = lambda _cwd, _scope: dict(
        _run_status(), inputs={"spec": NAME, "concurrency": concurrency, "fail_limit": 3})
    return rec, d, deps


def test_cap_is_a_persons_and_under_the_concurrency_asks_first(home):
    from claude_launcher.daemon import spawn_delegation
    rec, d, deps = _capped(home, concurrency=2)
    url = f"/api/fleet/launches/{rec['id']}/actions/cap"
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0], **deps)
    cap = next(a for a in out["actions"] if a["id"] == "cap")
    assert cap["available"] is True and cap["value"] == 3 and cap["delegation"] == d["id"]

    async def scenario(client):
        # a token (a shell, an MCP server, an agent session) is refused
        r = await client.post(url, json={"value": 4})
        assert r.status == 403
        agent = {actors.HEADER: actors.header_value(actors.AGENT, "sched")}
        assert (await client.post(url, json={"value": 4}, headers={**COOKIE, **agent})).status == 403
        assert spawn_delegation.get(d["id"])["max"] == 3
        # out of 1..6
        for bad in (0, 7):
            r = await client.post(url, json={"value": bad}, headers=COOKIE)
            assert r.status == 409 and (await r.json())["ceiling"] == 6
        assert (await client.post(url, json={"value": "x"}, headers=COOKIE)).status == 400
        # raising: written at once
        r = await client.post(url, json={"value": 4}, headers=COOKIE)
        assert r.status == 200, await r.text()
        assert (await r.json())["cap"] == {"delegation": d["id"], "max": 4, "live": 2, "over": 0}
        # under the concurrency (2): asks, writes nothing, then the confirm
        r = await client.post(url, json={"value": 1}, headers=COOKIE)
        body = await r.json()
        assert r.status == 409 and body["needs_confirm"]["kind"] == "below_concurrency"
        assert body["needs_confirm"]["concurrency"] == 2
        assert spawn_delegation.get(d["id"])["max"] == 4
        r = await client.post(url, json={"value": 1, "confirm": True}, headers=COOKIE)
        assert r.status == 200
        assert (await r.json())["cap"] == {"delegation": d["id"], "max": 1, "live": 2, "over": 1}
    _serve_people(scenario, deps)
    row = spawn_delegation.get(d["id"])
    assert row["max"] == 1 and [c["to"] for c in row["max_changes"]] == [4, 1]


def test_a_cap_under_the_live_workers_ends_none_and_sends_new_spawns_to_the_card(home):
    from claude_launcher.daemon import spawn_delegation
    rec, d, deps = _capped(home, concurrency=1)
    spawn_delegation.set_max(d["id"], 1, by="web")
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0], **deps)
    w = out["workers"]
    assert {r["session"] for r in w["rows"]} == {"w2", "w4"}, "no worker is ended"
    assert (w["max"], w["live"], w["room"], w["over"]) == (1, 2, 0, 1)
    alive = lambda n: (deps["lookup"](n) or {}).get("status") not in (None, "exited")
    got, why = spawn_delegation.match("sched", {"workflow": "milestone-worker-v2"},
                                      alive=alive, run_state=lambda *_: "running")
    assert got is None and "2 live of at most 1" in why


# --- attach ---------------------------------------------------------------- #

LAUNCH = {"project": "p", "workspace": "ws", "mesh": "mz", "params": {"workers": 2},
          "default_profile": "nc", "inputs": {"spec": NAME},
          "name": "fleet-milestone-1", "prefix": "f1"}


def _legacy(home, *, looks=None):
    """A launch from before claunch-rlta1: the record names the root and the
    two eager workers it made, and no delegation exists. mz-f1-w3 matches
    the handle rule but was spawned by someone else; mz-f1-w2 has ended."""
    rec = _record(launch=dict(LAUNCH), mesh="mz",
                  sessions=["mz-f1-sched", "mz-f1-w1", "mz-f1-w2", "mz-f1-w3"])
    table = {"mz-f1-sched": {"status": "idle", "parent": "", "cwd": "/ws"},
             "mz-f1-w1": {"status": "busy", "parent": "mz-f1-sched", "cwd": "/ws"},
             "mz-f1-w2": {"status": "exited", "parent": "mz-f1-sched", "cwd": "/ws"},
             "mz-f1-w3": {"status": "idle", "parent": "someone", "cwd": "/ws"}}
    table.update(looks or {})
    deps = _deps(_board_with(_down()), "x", opener=_no_gds6)
    deps["lookup"] = table.get
    deps["runs_of"] = lambda _cwd, s: ([{"scope": f"{s}@main", "workflow": "milestone-scheduler-v2",
                                         "status": "running", "current": []}]
                                       if s == "mz-f1-sched" else [])
    return rec, deps


def test_attach_plan_enrols_only_the_roots_workers_of_the_group_rule(home):
    rec, deps = _legacy(home)
    plan = fleet_status.attach_plan(rec, fleet.get_preset("milestone")[0], root="mz-f1-sched",
                                    target="all", lookup=deps["lookup"])
    assert plan["error"] == "" and plan["holder"] == "mz-f1-sched"
    w = next(r for r in plan["rows"] if r["group"] == "w")
    assert w["workflow"] == "milestone-worker-v2" and w["max"] == 2
    assert w["members"] == ["mz-f1-w1", "mz-f1-w2"]
    assert [(s["session"], "부모가 루트" in s["why"]) for s in w["skipped"]] == [("mz-f1-w3", True)]
    from claude_launcher.daemon import spawn_delegation
    assert spawn_delegation.of_launch(rec["id"]) == [], "a plan writes nothing"


def test_attach_plan_covers_every_lazy_group_of_the_current_preset(home):
    doc = json.loads(json.dumps(fleet.get_preset("milestone")[0]))
    w = next(c for c in doc["root"]["children"] if c["id"] == "w")
    doc["root"]["children"] = [w, {**w, "id": "x", "handle": "x{n}", "label": "둘째"}]
    assert fleet.validate(doc) == []
    rec, deps = _legacy(home)
    plan = fleet_status.attach_plan(rec, doc, root="mz-f1-sched", target="all",
                                    lookup=deps["lookup"])
    assert sorted(r["group"] for r in plan["rows"]) == ["w", "x"]
    assert next(r for r in plan["rows"] if r["group"] == "x")["members"] == []
    one = fleet_status.attach_plan(rec, doc, root="mz-f1-sched", target="x",
                                   lookup=deps["lookup"])
    assert [r["group"] for r in one["rows"]] == ["x"]


def test_attach_plan_refuses_a_root_the_launch_did_not_make(home):
    rec, deps = _legacy(home)
    plan = fleet_status.attach_plan(rec, fleet.get_preset("milestone")[0], root="other-sched",
                                    target="all", lookup=deps["lookup"])
    assert plan["rows"] == [] and "루트" in plan["error"]


def test_attach_is_a_persons_lists_the_rows_then_writes_them(home):
    from claude_launcher.daemon import spawn_delegation
    rec, deps = _legacy(home)
    url = f"/api/fleet/launches/{rec['id']}/actions/attach"

    async def scenario(client):
        assert (await client.post(url, json={"confirm": True})).status == 403
        agent = {actors.HEADER: actors.header_value(actors.AGENT, "mz-f1-sched")}
        r = await client.post(url, json={"confirm": True}, headers={**COOKIE, **agent})
        assert r.status == 403
        assert spawn_delegation.of_launch(rec["id"]) == []
        r = await client.post(url, json={}, headers=COOKIE)
        body = await r.json()
        assert r.status == 409 and body["needs_confirm"]["kind"] == "attach"
        # every lazy group of the preset (claunch-hj97k.3 adds a verifier v)
        rows = {x["group"]: x for x in body["needs_confirm"]["rows"]}
        lazy = {c["id"] for c in fleet.get_preset("milestone")[0]["root"]["children"]
                if fleet.is_lazy(c)}
        assert set(rows) == lazy
        w = rows["w"]
        assert (w["workflow"], w["max"], w["members"]) == (
            "milestone-worker-v2", 2, ["mz-f1-w1", "mz-f1-w2"])
        assert spawn_delegation.of_launch(rec["id"]) == [], "the first press writes nothing"
        r = await client.post(url, json={"confirm": True}, headers=COOKIE)
        assert r.status == 200, await r.text()
        # attached: the cap line, cap open, attach closed
        s = await (await client.get(f"/api/fleet/launches/{rec['id']}/status")).json()
        ws = next(x for x in s["workers"]["delegations"] if x["group"] == "w")
        assert (ws["max"], ws["live"]) == (2, 1) and s["workers"]["why"] == ""
        acts = {a["id"]: a for a in s["actions"]}
        assert acts["cap"]["available"] is True and acts["attach"]["available"] is False
        r = await client.post(url, json={"confirm": True}, headers=COOKIE)
        assert r.status == 409, "a second attach is refused"
    _serve_people(scenario, deps)
    made = spawn_delegation.of_launch(rec["id"])
    d = next(x for x in made if x["group"] == "w")
    assert d["holder"] == "mz-f1-sched" and d["group"] == "w" and d["max"] == 2
    assert d["created"] == ["mz-f1-w1", "mz-f1-w2"] and d["mesh"] == "mz"
    assert d["handle"] == "f1-w{n}" and d["root_workflow"] == "milestone-scheduler-v2"
    # the ended w2 is not a live member: one spawn of room
    alive = lambda n: (deps["lookup"](n) or {}).get("status") not in (None, "exited")
    got, why = spawn_delegation.match("mz-f1-sched", {"workflow": "milestone-worker-v2"},
                                      alive=alive, run_state=lambda *_: "running")
    assert got is not None and got["id"] == d["id"], why


def test_cap_and_attach_name_a_lazy_group():
    doc = json.loads(json.dumps(fleet.get_preset("milestone")[0]))
    doc["actions"].append({"id": "cap-x", "label": "x", "run": "cap sched"})
    assert any("cap names a spawn: lazy group" in e for e in fleet.validate(doc))
    doc = json.loads(json.dumps(fleet.get_preset("milestone")[0]))
    doc["actions"].append({"id": "attach-x", "label": "x", "run": "attach sched"})
    assert any("attach names a spawn: lazy group" in e for e in fleet.validate(doc))
    runs = {a["run"] for a in fleet.status_declaration(fleet.get_preset("milestone")[0])["actions"]}
    assert {"cap w", "attach all"} <= runs


# ── claunch-9xahu: the five panel faults read off fl-7614f04462 (D09) ──

def test_the_concurrency_shown_is_the_runs_input_in_both_blocks(home):
    # The state was read with DEFAULT_CONCURRENCY (1) while the run's input
    # said 2: the panel showed 1. The action's value is reused, no new read.
    rec, d, deps = _managed(home)
    deps["run_status"] = lambda _c, _s: dict(_run_status(), inputs={"spec": NAME, "concurrency": 2})
    reads = []
    real = deps["run_status"]
    deps["run_status"] = lambda c, s: reads.append(s) or real(c, s)
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0], **deps)
    assert out["workers"]["concurrency"] == 2
    assert out["milestone"]["state"]["concurrency"] == 2
    assert len(reads) == 1, "the root run is read once"


def test_concurrency_of_takes_only_the_input_actions_integer():
    acts = [{"verb": "input", "target": "fail_limit", "value": 9},
            {"verb": "input", "target": fleet_status.CAPPED_INPUT, "value": True},
            {"verb": "input", "target": fleet_status.CAPPED_INPUT, "value": 3}]
    assert fleet_status.concurrency_of(acts) == 3
    assert fleet_status.concurrency_of([], fallback=1) == 1


def _no_gds6(_req, timeout):
    """An opener that refuses at once: these tests are about sessions, and a
    refused connection to a closed port costs ~2 s on Windows."""
    import urllib.error
    raise urllib.error.URLError("not asked")


def test_a_later_fleet_worker_is_drawn_and_a_reviewer_child_is_not(home):
    # w3 was spawned by the scheduler after the launch: it runs a workflow the
    # preset declares, so it is the fleet's. rv is a reviewer child of w1 with
    # no fleet run; x is a fleet-run child that has exited.
    rec = _record(launch={"inputs": {"spec": NAME}})
    deps = _deps(_r2_board(), "x", opener=_no_gds6)
    looks = {"sched": {"status": "idle", "parent": "boss", "cwd": "/ws"},
             "w1": {"status": "busy", "parent": "sched", "cwd": "/ws"},
             "w3": {"status": "busy", "parent": "sched", "cwd": "/ws"},
             "rv": {"status": "idle", "parent": "w1", "cwd": "/ws"},
             "x": {"status": "exited", "parent": "sched", "cwd": "/ws"}}
    runs = {"sched": [{"scope": "sched@main", "workflow": "milestone-scheduler-v2",
                       "status": "running", "current": []}],
            "w1": [{"scope": "w1@main", "workflow": "milestone-worker-v2", "status": "running"}],
            "w3": [{"scope": "w3@main", "workflow": "milestone-worker-v2", "status": "running"}],
            "rv": [{"scope": "rv@main", "workflow": "review-request-v2", "status": "running"}],
            "x": [{"scope": "x@main", "workflow": "milestone-worker-v2", "status": "done"}]}
    kids = {"sched": ["w1", "w3", "x"], "w1": ["rv"]}
    deps.update(lookup=looks.get, runs_of=lambda _c, s: runs.get(s, []),
                children_of=lambda n: kids.get(n, []))
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0], **deps)
    by = {s["session"]: s for s in out["sessions"]}
    assert set(by) == {"sched", "w1", "w3"}
    assert by["w3"].get("late") is True and by["w3"]["root"] is False
    assert not by["w1"].get("late")
    rows = {r["session"]: r for r in out["workers"]["rows"]}
    assert "w3" in rows and rows["w3"]["delegated"] is False
    assert rows["w3"]["reapable"] is False


def test_without_children_of_only_the_launch_sessions_are_drawn(home):
    rec = _record(launch={"inputs": {"spec": NAME}})
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0],
                             **_deps(_r2_board(), "x", opener=_no_gds6))
    assert [s["session"] for s in out["sessions"]] == ["sched", "w1"]


class _SlowServer:
    def __init__(self, delay):
        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                import time
                time.sleep(delay)
                try:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"{}")
                except OSError:
                    pass
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_a_slow_gds6_is_a_timeout_not_down(home):
    planner_http.progress_reset()
    srv = _SlowServer(1.0)
    try:
        planner = dict(PLANNER, server=srv.url, workspace="w")
        got = planner_http.milestone_progress(planner, timeout=0.2)
        assert got["state"] == "timeout" and got["timeout"] == 0.2
        c = fleet_status._gds6_cells(got, "w", "M1", "")
        assert [x["state"] for x in c] == ["slow", "slow"]
        assert c[0]["note"] == "gds6 응답 느림(시간 초과 0.2s)"
    finally:
        srv.close()
        planner_http.progress_reset()


def test_the_progress_read_waits_twenty_seconds_by_default():
    import inspect
    sig = inspect.signature(planner_http.milestone_progress)
    assert sig.parameters["timeout"].default == planner_http.PROGRESS_TIMEOUT == 20.0
    assert planner_http.TIMEOUT == 3.0, "other planner reads keep their limit"


def test_a_refused_connection_stays_unreachable(home):
    planner_http.progress_reset()
    got = planner_http.milestone_progress(dict(PLANNER, server=_down(), workspace="w"))
    assert got["state"] == "unreachable"
    planner_http.progress_reset()


@pytest.mark.parametrize("server,public", [
    ("https://gds6.example.com/t/gds6", "https://gds6.example.com/t/gds6"),
    ("https://gds6.example.com/", "https://gds6.example.com"),
    ("http://gds6.example.com", ""),
    ("https://localhost:8443", ""),
    ("https://127.0.0.1:8443", ""),
    ("https://192.168.0.4", ""),
    ("https://10.1.2.3", ""),
    ("https://u:p@gds6.example.com", ""),
    ("", ""),
])
def test_a_public_https_server_is_its_own_public_address(server, public):
    assert planner_http.server_public(server) == public


def test_the_table_wins_over_the_server_itself(home, monkeypatch):
    from claude_launcher import store
    monkeypatch.setattr(store, "daemon_config", lambda: {
        "fleet_planner_public": {"https://gds6.example.com": "https://pub.example.org"}})
    assert fleet_status._default_public_for("https://gds6.example.com") == "https://pub.example.org"
    assert fleet_status._default_public_for("https://other.example.com") == "https://other.example.com"
    assert fleet_status._default_public_for("http://127.0.0.1:9") == ""


def test_scope_rows_link_their_issue_and_frame(home, gds6):
    srv = gds6([_run("run.w1", "s1", root="/scratch/scope-s1", questions=5)])
    rec = _record(launch={"inputs": {"spec": NAME}})
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0],
                             **_deps(_board_with(srv.url), srv.url))
    s1 = next(r for r in out["milestone"]["rows"] if r["id"] == "s1")
    assert s1["issue_link"] == "#/beads/s1"
    if s1.get("frame"):
        assert s1["frame_link"].startswith(PUBLIC + "/w/w/plane/#/frames/")
    rows = fleet_status.scope_links([{"id": "a b", "frame": "f1"}], {"workspace": "w"}, "")
    assert rows[0]["issue_link"] == "#/beads/a%20b" and rows[0]["frame_link"] == ""
    rows = fleet_status.scope_links([{"id": "a", "frame": "f1"}], {"workspace": "w"}, PUBLIC)
    assert rows[0]["frame_link"] == f"{PUBLIC}/w/w/plane/#/frames/f1"


def test_a_closed_scopes_clerk_hold_does_not_block(home):
    held = {"kind": milestone.CLERK_HELD, "text": "서기 검사 보류", "wait": True,
            "unlock": milestone.CLERK_HELD_UNLOCK}
    rows = [{"id": "s1", "status": "closed", "state": "merged", "clerk": dict(held)},
            {"id": "s2", "status": "open", "state": "open", "clerk": dict(held)}]
    out = fleet_status.mark_landed(rows)
    assert out[0]["clerk"]["wait"] is False and out[0]["clerk"]["landed"] is True
    assert out[0]["clerk"]["text"].startswith("이미 착지됨")
    assert out[1]["clerk"]["wait"] is True and not out[1]["clerk"].get("landed")
    assert rows[0]["clerk"]["wait"] is True, "the input rows are not changed"
    refs = fleet_status._scope_refs([dict(out[1], issue_link="#/beads/s2")])
    assert refs == [{"id": "s2", "link": "#/beads/s2", "frame_link": ""}]



def test_next_is_decided_under_the_runs_concurrency_not_the_default(home):
    # Review of claunch-9xahu (CHANGES REQUESTED @ e1e46b962): with only the
    # shown number replaced, one active scope and a ready one under an input
    # of 2 read 「next wait」 beside 「동시 진행 2」 while the run assigns.
    rec, d, deps = _managed(home)
    reads = []
    deps["run_status"] = lambda _c, s: reads.append(s) or dict(
        _run_status(), inputs={"spec": NAME, "concurrency": 2})
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0], **deps)
    st = out["milestone"]["state"]
    assert st["next"] == "assign"
    assert st["concurrency"] == 2 and out["workers"]["concurrency"] == 2
    assert len(reads) == 1, "the root run is read once, before the state"


def test_the_same_board_waits_under_an_input_of_one(home):
    rec, d, deps = _managed(home)
    deps["run_status"] = lambda _c, _s: dict(_run_status(), inputs={"spec": NAME, "concurrency": 1})
    st = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0], **deps)["milestone"]["state"]
    assert st["next"] == "wait" and st["concurrency"] == 1


def _raises(_c, _s):
    raise RuntimeError("run unreadable")


@pytest.mark.parametrize("run_status", [lambda _c, _s: None, _raises],
                         ids=["no-run", "read-raises"])
def test_an_unreadable_run_falls_back_to_the_default_concurrency(home, run_status):
    rec, d, deps = _managed(home)
    deps["run_status"] = run_status
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0], **deps)
    st = out["milestone"]["state"]
    assert not out["milestone"]["error"]
    assert st["concurrency"] == milestone.DEFAULT_CONCURRENCY and st["next"] == "wait"


@pytest.mark.parametrize("run,want", [
    ({"status": "running", "inputs": {"concurrency": 3}}, 3),
    ({"status": "running", "inputs": {"concurrency": True}}, None),
    ({"status": "running", "inputs": {"concurrency": 0}}, None),
    ({"status": "running", "inputs": {}}, None),
    ({"status": "halted", "inputs": {"concurrency": 3}}, None),
    (None, None),
])
def test_run_concurrency_reads_a_running_runs_integer_input(run, want):
    assert fleet_status.run_concurrency(run) == want


# --------------------------------------------------------------------------- #
# the build's stage timings and the gds6 reads it starts early (claunch-hu9f6)
# --------------------------------------------------------------------------- #

def _progress_body():
    return {"state": "ok", "error": "", "row": None, "computed_at": "", "stages": None,
            "board_error": None, "cached": False, "timeout": None}


def test_the_answer_carries_the_seconds_of_each_stage(home, gds6):
    srv = gds6([_run("run.w1", "s1", root="/scratch/scope-s1", questions=5)])
    rec = _record(launch={"inputs": {"spec": NAME}})
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0],
                             **_deps(_board_with(srv.url), srv.url,
                                     progress_of=lambda p: _progress_body()))
    t = out["timings"]
    assert {"sessions", "root_run", "board_export", "planner_of", "scope_rows", "state",
            "human_steps", "progress", "planner_panel", "threads", "actions", "total"} <= set(t)
    assert all(isinstance(v, float) and v >= 0 for v in t.values())
    assert t["total"] >= max(v for k, v in t.items() if k != "total")


def test_only_a_slow_build_writes_its_stages_to_the_log(home, gds6, monkeypatch, caplog):
    srv = gds6([])
    rec = _record(launch={"inputs": {"spec": NAME}})
    deps = _deps(_board_with(srv.url), srv.url, progress_of=lambda p: _progress_body())
    preset = fleet.get_preset("milestone")[0]
    caplog.set_level("WARNING", logger="claunch.daemon.fleet_status")
    monkeypatch.setattr(fleet_status, "SLOW_BUILD_LOG_S", 3600.0)
    fleet_status.build(rec, preset=preset, **deps)
    assert not [r for r in caplog.records if "slow fleet status build" in r.getMessage()]
    monkeypatch.setattr(fleet_status, "SLOW_BUILD_LOG_S", 0.0)
    fleet_status.build(rec, preset=preset, **deps)
    lines = [r.getMessage() for r in caplog.records if "slow fleet status build" in r.getMessage()]
    assert len(lines) == 1 and rec["id"] in lines[0] and "scope_rows=" in lines[0]


def test_the_progress_read_waits_on_gds6_while_the_board_is_read(home, gds6, monkeypatch):
    # The scope rows wait (up to 5 s) for the progress read to have started:
    # read one after the other, the build would sit out the wait and find
    # it never started.
    srv = gds6([])
    rec = _record(launch={"inputs": {"spec": NAME}})
    started = threading.Event()

    def read(_planner):
        started.set()
        return _progress_body()

    seen = {}
    real = milestone.scope_rows

    def scope_rows(b, spec):
        seen["started"] = started.wait(5)
        return real(b, spec)
    monkeypatch.setattr(milestone, "scope_rows", scope_rows)
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0],
                             **_deps(_board_with(srv.url), srv.url, progress_of=read))
    assert seen == {"started": True}
    assert out["progress"]["gds6"]["state"] == "ok"


def test_a_progress_read_that_raises_marks_only_its_cells(home, gds6):
    srv = gds6([_run("run.w1", "s1", root="/scratch/scope-s1", questions=5)])
    rec = _record(launch={"inputs": {"spec": NAME}})

    def read(_planner):
        raise RuntimeError("boom")
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0],
                             **_deps(_board_with(srv.url), srv.url, progress_of=read))
    g = out["progress"]["gds6"]
    assert g["state"] == "refused" and "boom" in g["error"]
    cells = {c["key"]: c for c in out["progress"]["cells"]}
    assert cells["design"]["state"] == cells["implementation"]["state"] == "down"
    assert cells["landing"]["state"] == "ok", "the board's cells are drawn regardless"
    assert out["milestone"]["rows"] and not out["milestone"]["error"]
    assert out["planner"]["runs"][0]["questions"] == 5


@pytest.mark.parametrize("status, want", [
    ({"implemented": 0, "in_progress": 37, "unimplemented": 853}, "규칙 구현 0 · 진행 중 37 / 890"),
    ({"implemented": 5, "in_progress": 0, "unimplemented": 885}, "규칙 구현 5 · 진행 중 0 / 890"),
    ({"implemented": 5, "in_progress": None}, "규칙 구현 5 · 진행 중 0 / 890"),
    ({"implemented": 5, "unimplemented": 885}, "규칙 구현 5/890"),
    ({}, "규칙 구현 0/890"),
], ids=["m1", "none-in-progress", "null", "no-field", "no-status"])
def test_the_rules_in_progress_are_counted_apart(status, want):
    # claunch-hu9f6, the user (th-37579e m-c3377187): M1 answered implemented
    # 0, in_progress 37 of 890 rules; an answer without the field keeps the
    # old line.
    row = contract_v1_row()
    row["implementation"].update(rules=890, status=status, off_master=0)
    got = {"state": "ok", "row": row, "board_error": None}
    impl = fleet_status._gds6_cells(got, "w", "M1", PUBLIC)[1]
    assert impl["sub"] == want


# --------------------------------------------------------------------------- #
# claunch-einu7: the failed runs' links, the merging chip, the blocker behind
# --------------------------------------------------------------------------- #

def _failed_run(rid, frame, scope, *, phase="failed", status="proposing"):
    # ``root`` names the scope's worktree, which is how the panel tells the
    # scope's own run from one someone opened on the same frame by hand
    # (planner_http._owned); without it the panel lists the frame but no run.
    return {"run_id": rid, "frame_id": frame, "stage": "wiring", "phase": phase,
            "status": status, "questions": 0, "branch": None,
            "root": f"/scratch/scope-{scope}",
            "created_at": "2026-11-15T06:13:05Z", "updated_at": "2026-11-15T06:13:05Z"}


def test_a_run_failed_blocker_links_every_failed_run_of_the_panels_read(home, gds6):
    """claunch-einu7 item 1: the run_failed line named no run -- a person had
    the frame's delivery tab and nothing per run. Each failed run of the
    panel's own read is now one ``{id, link, frame_link}`` on the line, and
    ``count`` is that list's length: the two come from the same read, so the
    line never says two and links three (the parent's note on the moving
    count)."""
    # s2's board row names its design run (run.b2), s1 waits on a decision so
    # the panel lists its frame, s3's run is one still going.
    srv = gds6([_failed_run("run.b2", "s2", "s2"),
                _failed_run("run.x1", "s1", "s1", status="stopped"),
                _run("run.s3", "s3", root="/scratch/scope-s3")])
    gb = {"code": "run_failed", "turn": "human", "message": "전달 실행이 실패했다",
          "path": "/w/w/plane/#/frames/s1?tab=delivery", "frame_id": "s1", "count": 2}
    rec = _record(launch={"inputs": {"spec": NAME}})
    deps = _deps(_board_with(srv.url), srv.url, progress_of=lambda _p: {
        "state": "ok", "error": "", "row": contract_v1_row(blocker=gb),
        "computed_at": "", "stages": None, "board_error": None, "cached": False})
    b = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0], **deps)["progress"]["blocker"]
    assert b["code"] == "run_failed"
    got = [(s["id"], s["link"], s["frame_link"]) for s in b["scopes"]]
    assert got == [("s1", f"{PUBLIC}/w/w/plane/#/frames/s1?tab=delivery",
                    f"{PUBLIC}/w/w/plane/#/frames/s1"),
                   ("s2", f"{PUBLIC}/w/w/plane/#/frames/s2?tab=delivery",
                    f"{PUBLIC}/w/w/plane/#/frames/s2")], "the running run is not on the line"
    assert b["count"] == 2


def test_a_run_failed_blocker_left_alone_when_the_panel_read_failed(home):
    """The panel and the progress answer are two reads of one server. A
    progress answer that says run_failed with no panel behind it keeps the
    blocker's own count and carries no invented links."""
    gb = {"code": "run_failed", "turn": "human", "message": "전달 실행이 실패했다",
          "path": "/w/w/plane/#/frames/s1?tab=delivery", "frame_id": "s1", "count": 3}
    got = {"state": "ok", "row": contract_v1_row(blocker=gb), "board_error": None}
    b = fleet_status._failed_runs_on(
        fleet_status._blocker(got, "w", PUBLIC, [], None, {}), {"runs": []}, "w", PUBLIC)
    assert b["code"] == "run_failed" and b["count"] == 3 and b["scopes"] == []


def test_the_gds6_blocker_no_longer_hides_the_scope_blocker(home):
    """claunch-einu7 item 2b: the blockers are one line, and gds6's own came
    first and returned -- a landing_wait behind it was never drawn. The gds6
    line is still ``blocker`` itself (its fields are what the tests and the
    page read); the scope line stands beside it as ``also``."""
    gb = {"code": "run_failed", "turn": "human", "message": "전달 실행이 실패했다",
          "path": "/w/w/plane/#/frames/f1?tab=delivery", "frame_id": "f1", "count": 1}
    got = {"state": "ok", "row": contract_v1_row(blocker=gb), "board_error": None}
    rows = [{"id": "s3", "state": "candidate", "issue_link": "#/beads/s3",
             "frame_link": f"{PUBLIC}/w/w/plane/#/frames/s3"}]
    b = fleet_status._blocker(got, "w", PUBLIC, rows, None, {})
    assert b["code"] == "run_failed" and b["stage"] == "implementation"
    (also,) = b["also"]
    assert (also["code"], also["turn"], also["stage"]) == ("landing_wait", "agent", "landing")
    assert [s["id"] for s in also["scopes"]] == ["s3"]
    # no second line when there is nothing behind
    assert "also" not in fleet_status._blocker(got, "w", PUBLIC, [], None, {})


def _merging_launch(home, board):
    """A launch whose delegated workers w2 and w3 hold one assigned scope each."""
    from claude_launcher.daemon import spawn_delegation
    rec = _record(launch={"inputs": {"spec": NAME}}, sessions=["sched"])
    d = spawn_delegation.record(launch=rec["id"], holder="sched", by="web", group={
        "group": "w", "label": "워커", "workflow": "milestone-worker-v2", "max": 3})
    for name in ("w2", "w3"):
        spawn_delegation.add_created(d["id"], name)
    run = dict(_run_status(), inputs={"spec": NAME, "concurrency": 2, "fail_limit": 3})
    deps = _deps(board, "x", run=run, opener=_no_gds6)
    deps["lookup"] = {"sched": {"status": "idle", "parent": "boss", "cwd": "/ws"},
                      "w2": {"status": "busy", "parent": "sched", "cwd": "/ws"},
                      "w3": {"status": "busy", "parent": "sched", "cwd": "/ws"}}.get
    return rec, deps


def test_a_worker_whose_scope_is_a_candidate_is_merging_not_running(home):
    """claunch-einu7 item 2a: an assigned scope whose worker's ``SCOPE REPORT``
    is newer than the assignment is a candidate -- the scheduler has a result
    to merge -- and the worker row said 「진행 중」. It says 「병합 대기」 now."""
    b = _board_with(_down())
    b.rows["s6"]["assignee"] = "w2"
    b.comment("s6", "MILESTONE ASSIGNED: w2")
    b.comment("s6", "SCOPE REPORT: worker w2 — 브랜치 s6 에 결과")
    b.rows["s2"]["assignee"] = "w3"
    rec, deps = _merging_launch(home, b)
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0], **deps)
    rows = {r["session"]: r for r in out["workers"]["rows"]}
    assert rows["w2"]["scopes"] == ["s6"]
    assert rows["w2"]["class"] == fleet_status.WORKER_MERGING
    assert "s6(병합 대기)" in rows["w2"]["why"]
    assert rows["w2"]["reapable"] is False, "a merging worker is not idle"
    assert rows["w3"]["class"] == "active" and "s2(진행 중)" in rows["w3"]["why"]


def test_a_worker_holding_a_candidate_and_a_running_scope_stays_active(home):
    """The chip names the worker's work: one running scope is work, so a
    candidate beside it does not make the worker 「병합 대기」."""
    b = _board_with(_down())
    b.rows["s6"]["assignee"] = "w2"
    b.comment("s6", "MILESTONE ASSIGNED: w2")
    b.comment("s6", "SCOPE REPORT: worker w2 — 브랜치 s6 에 결과")
    b.rows["s2"]["assignee"] = "w2"
    rec, deps = _merging_launch(home, b)
    out = fleet_status.build(rec, preset=fleet.get_preset("milestone")[0], **deps)
    w2 = next(r for r in out["workers"]["rows"] if r["session"] == "w2")
    assert w2["class"] == "active"
    assert "s6(진행 중)" in w2["why"] and "s2(진행 중)" in w2["why"]


# --------------------------------------------------------------------------- #
# claunch-qy01e: each cell names what it counts; the landing cell is split
# --------------------------------------------------------------------------- #

def _qy_rows(spec):
    """``spec``: (id, frame, closed) per scope row."""
    return [{"id": i, "frame": f, "status": "closed" if c else "open"} for i, f, c in spec]


def _qy_progress(state, rows, read=None):
    planner = {"kind": "gds6", "server": "http://x", "workspace": "w", "milestone": "M1"}
    return fleet_status.progress(
        planner, epic="E", state=state, rows=rows, steps=[], public="",
        read=read or (lambda _p: {"state": "unreachable", "error": "down"}))


QY_ROWS = _qy_rows([("g1", "frame.a", True), ("g2", "frame.b", False), ("g3", "frame.c", True),
                    ("d1", "", True), ("d2", "", False), ("o1", "", True)])
QY_STATE = {"scopes": 6, "closed": ["g1", "g3", "d1", "o1"], "direct": ["d1", "d2"],
            "active": ["g2"], "moved": ["m1", "m2"]}


def test_the_landing_cell_splits_its_scopes_and_the_closed_counts_add_up():
    c = _cells({"progress": _qy_progress(QY_STATE, QY_ROWS)})["landing"]
    assert (c["done"], c["total"], c["unit"]) == (4, 6, "보드 범위")
    assert c["sub"] == ("gds6 범위 2/3 · 직접 작업 1/2 · 그 밖 1/1 · 진행 1"
                        " · 다른 milestone으로 이동 2(제외) · 에픽 E")
    assert "그 밖" in c["title"] and "scope:direct" in c["title"]


def test_no_rest_and_no_moved_leave_their_words_out():
    rows = [r for r in QY_ROWS if r["id"] != "o1"]
    st = {**QY_STATE, "scopes": 5, "closed": ["g1", "g3", "d1"], "moved": [], "active": []}
    c = _cells({"progress": _qy_progress(st, rows)})["landing"]
    assert c["sub"] == "gds6 범위 2/3 · 직접 작업 1/2 · 에픽 E"


@pytest.mark.parametrize("st", [
    {k: v for k, v in QY_STATE.items() if k != "direct"},
    {**QY_STATE, "scopes": 7},
], ids=["no-direct-list", "rows-not-the-scopes"])
def test_a_split_it_cannot_make_keeps_the_old_line(st):
    c = _cells({"progress": _qy_progress(st, QY_ROWS)})["landing"]
    assert c["sub"] == "에픽 E · 진행 1"
    assert c["unit"] == "보드 범위", "the unit stays: the count is still the board's scopes"


def test_every_cell_says_what_it_counts_also_while_gds6_is_down():
    cells = _qy_progress(QY_STATE, QY_ROWS)["cells"]
    assert [c["state"] for c in cells[:2]] == ["down", "down"]
    assert {c["key"]: c["unit"] for c in cells} == {
        "design": "", "implementation": "전달 실행", "landing": "보드 범위", "confirm": ""}
    for c in cells:
        assert c["title"].startswith(c["label"] + ":"), c
    assert "전달 실행" in cells[1]["title"] and "frame" in cells[1]["title"]


def test_sz_m1_counts_as_measured():
    """The shelter-zero-2 sz-m1 board on 2026-12-16 (claunch-qy01e PLAN)."""
    rows = (_qy_rows([(f"g{i}", f"frame.{i}", i < 83) for i in range(230)])
            + _qy_rows([(f"d{i}", "", i < 38) for i in range(47)])
            + _qy_rows([(f"o{i}", "", i < 2) for i in range(3)]))
    st = {"scopes": 280, "closed": [r["id"] for r in rows if r["status"] == "closed"],
          "direct": [f"d{i}" for i in range(47)], "moved": ["m1", "m2", "m3", "m4"]}
    c = _cells({"progress": _qy_progress(st, rows)})["landing"]
    assert (c["done"], c["total"]) == (123, 280)
    assert c["sub"].startswith("gds6 범위 83/230 · 직접 작업 38/47 · 그 밖 2/3 · "
                               "다른 milestone으로 이동 4(제외)")
