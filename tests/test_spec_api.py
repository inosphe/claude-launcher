"""The dashboard's work spec routes (``daemon/spec_api.py``) over a fake
executor backend: check, plan and import, and the 400s a page shows."""

import asyncio
import threading

import yaml
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import workspaces
from claude_launcher import workspec_import as wi
from claude_launcher.daemon import spec_api
from test_workspec_import import EXAMPLE, FakeBackend

TEXT = EXAMPLE.read_text(encoding="utf-8")


def _register(tmp_path, name="shelter-zero"):
    """The example spec's workspace, registered at a throwaway directory."""
    d = tmp_path / name
    d.mkdir()
    return workspaces.add(str(d), name=name).path


def _run(scenario, backend=None, built=None, board=None):
    def make(doc, board):
        if built is not None:
            built.append((doc.get("workspace"), board))
        return backend or FakeBackend()

    async def go():
        app = web.Application()
        spec_api.install(app, backend=make, board=board)
        async with TestClient(TestServer(app)) as client:
            async def post(path, body, status=200):
                response = await client.post("/api/spec/" + path, json=body)
                assert response.status == status, await response.text()
                return await response.json()
            await scenario(post, client)
    asyncio.run(go())


def test_check_answers_the_leader_choice_the_page_offers(home, tmp_path):
    path = _register(tmp_path)

    async def scenario(post, _client):
        out = await post("check", {"yaml": TEXT})
        assert out["errors"] == []
        assert out["spec"]["mesh"] == "spec-night-sense"
        assert out["spec"]["leader_mode"] == "ask"
        assert out["spec"]["candidates"] == ["s29"]
        assert (out["spec"]["agents"], out["spec"]["issues"]) == (4, 4)
        assert out["spec"]["board_dir"] == path
        assert out["spec"]["board_error"] == ""
        assert out["spec"]["workspaces"] == ["shelter-zero"]
    _run(scenario)


def test_a_bad_spec_is_a_400_with_every_error_line(home):
    doc = yaml.safe_load(TEXT)
    doc["agents"][1]["kind"] = ["worker"]
    doc["issues"][1]["review"] = "nobody"

    async def scenario(post, client):
        out = await post("check", {"yaml": yaml.safe_dump(doc)}, 400)
        assert "agents[1].kind: must be a string" in out["errors"]
        out = await post("check", {"yaml": "a: [unclosed"}, 400)
        assert out["errors"][0].startswith("not valid YAML")
        await post("check", {"yaml": ""}, 400)
        await post("plan", {"yaml": yaml.safe_dump(doc), "leader": "own"}, 400)
        bad = await client.post("/api/spec/check", data="{",
                                headers={"Content-Type": "application/json"})
        assert bad.status == 400
    _run(scenario)


def test_plan_lists_the_actions_for_the_chosen_leader(home):
    async def scenario(post, _client):
        out = await post("plan", {"yaml": TEXT, "leader": "own"})
        dos = [a["do"] for a in out["actions"]]
        assert dos[0] == "reference" and "mesh-create" in dos
        lead = next(a for a in out["actions"]
                    if a["do"] == "spawn" and a["agent"] == "leader")
        assert lead["workflow"] == "improv-leader" and lead["parent"] is None
        assert len(out["lines"]) == len(out["actions"])
        assert out["lines"][0].startswith("reference")
        shared = await post("plan", {"yaml": TEXT, "leader": "shared:s29"})
        assert any(a["do"] == "mesh-join" and a["session"] == "s29"
                   for a in shared["actions"])
        # The spec says ask: no choice is an answer about the choice.
        missing = await post("plan", {"yaml": TEXT}, 400)
        assert missing["leader_error"] is True
        assert "own or" in missing["error"]
    _run(scenario)


def test_import_runs_the_executor_and_reports_a_stop_as_resumable(home, tmp_path):
    _register(tmp_path)
    fb = FakeBackend()

    async def scenario(post, _client):
        out = await post("import", {"yaml": TEXT, "leader": "shared:s29"})
        assert out["ok"] is True
        assert {r["do"] for r in out["log"]} >= {"issue", "spawn", "connect"}
        assert len(fb.issues) == 6
        again = await post("import", {"yaml": TEXT, "leader": "shared:s29"})
        assert {r["result"] for r in again["log"]} <= {
            wi.EXISTS, wi.SKIPPED, wi.DONE}
        # own needs a profile: the stop keeps the log and says it resumes.
        # On a mesh that already has its leader the rerun reuses it (an own
        # leader's handle is its generated session name, so it is found by
        # role -- claunch-exo1o); a fresh mesh has none, so the leader spawn
        # is attempted and stops.
        fb.meshes.clear()
        stop = await post("import", {"yaml": TEXT, "leader": "own"}, 409)
        assert "--profile" in stop["error"] and stop["resumable"] is True
        assert stop["log"]
    _run(scenario, backend=fb)


def test_the_board_is_a_registered_workspace_never_the_daemons_cwd(home, tmp_path):
    """The daemon's current directory is wherever it was started and it
    serves every project: an import names its board or is refused."""
    doc = yaml.safe_load(TEXT)
    del doc["workspace"]
    bare = yaml.safe_dump(doc)
    path = _register(tmp_path, "night-ws")
    built, fb = [], FakeBackend()

    async def scenario(post, _client):
        out = await post("check", {"yaml": bare})
        assert out["spec"]["board_dir"] == ""
        assert "names no workspace" in out["spec"]["board_error"]
        # No workspace in the spec or the body: refused, nothing built.
        stop = await post("import", {"yaml": bare, "leader": "shared:s29"}, 400)
        assert stop["workspace_error"] is True and built == []
        # An unregistered name is checked by the server (§4): the candidate
        # directory does not exist here, so there is no card to draw and the
        # answer names the directory it looked at. Nothing is built.
        stop = await post("import", {"yaml": bare, "leader": "shared:s29",
                                     "workspace": "nowhere"}, 400)
        assert "no such directory" in stop["error"] and built == []
        assert stop["workspace_check"]["ok"] is False
        # The body's workspace fills the gap: check shows it, the spawned
        # sessions get it and the backend writes the board there.
        out = await post("check", {"yaml": bare, "workspace": "night-ws"})
        assert out["spec"]["board_dir"] == path
        await post("plan", {"yaml": bare, "leader": "shared:s29",
                             "workspace": "night-ws"})
        await post("import", {"yaml": bare, "leader": "shared:s29",
                              "workspace": "night-ws"})
        assert built == [("night-ws", path)]
        spawned = [c[2] for c in fb.calls if c[0] == "spawn"]
        assert spawned and {b["workspace"] for b in spawned} == {"night-ws"}
        # A body that contradicts the spec's own workspace is refused.
        clash = await post("check", {"yaml": TEXT, "workspace": "night-ws"}, 400)
        assert clash["workspace_error"] is True
    _run(scenario, backend=fb, built=built)


def test_check_answers_the_preview_and_the_line_of_each_error(home):
    """What the page draws while the text is edited: a valid spec's
    sessions and work, and for a bad one the YAML line of every error."""
    async def scenario(post, client):
        out = await post("check", {"yaml": TEXT})
        ids = [s["id"] for s in out["preview"]["sessions"]]
        assert ids == ["leader", "lead2", "ue1", "sys1", "rv1"]
        assert {t["key"] for t in out["preview"]["tasks"]} == \
            {i["key"] for i in yaml.safe_load(TEXT)["issues"]}

        bad = TEXT.replace("    kind: reviewer", "    kind: reviewr")
        out = await post("check", {"yaml": bad}, 400)
        assert len(out["lines"]) == len(out["errors"])
        row = next(i for i, l in enumerate(bad.splitlines(), 1)
                   if "kind: reviewr" in l)
        assert out["lines"][out["errors"].index(
            "agents.rv1.kind: one of sub-lead, worker, reviewer, coordinator")] == row
        out = await post("check", {"yaml": "spec: 1\nagents: [\n"}, 400)
        assert out["lines"][0] and "preview" not in out

        template = await client.get("/api/spec/template")
        assert template.status == 200
        text = (await template.json())["yaml"]
        out = await post("check", {"yaml": text})
        assert out["errors"] == [] and out["preview"]["tasks"]
    _run(scenario)


def test_a_rerun_refusal_is_a_409_that_does_not_resume(home, tmp_path):
    """The rerun checks refuse before any write, and the same spec refuses
    again: the page must not offer to continue it."""
    _register(tmp_path)
    fb = FakeBackend()
    doc = yaml.safe_load(TEXT)
    w1 = next(i for i in doc["issues"] if i["key"] == "W1")
    w1["fingerprint"] = "v1"

    async def scenario(post, _client):
        await post("import", {"yaml": yaml.safe_dump(doc),
                              "leader": "shared:s29"})
        calls = len(fb.calls)
        w1["fingerprint"] = "v2"
        out = await post("import", {"yaml": yaml.safe_dump(doc),
                                    "leader": "shared:s29"}, 409)
        assert out["resumable"] is False
        assert "issues.W1.fingerprint" in out["error"]
        assert len(fb.calls) == calls
    _run(scenario, backend=fb)


# ------------------------------------------------------- import jobs (9rjap)


class SlowBackend(FakeBackend):
    """Holds the first issue write until the test releases it, so a job is
    caught mid-run: the action in flight, the next one not begun."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def create_issue(self, **kw):
        self.entered.set()
        assert self.release.wait(10), "the test never released the write"
        return super().create_issue(**kw)


async def _until_ended(client, job_id):
    for _ in range(500):
        r = await client.get(f"/api/spec/import-jobs/{job_id}")
        assert r.status == 200, await r.text()
        job = (await r.json())["job"]
        if job["state"] not in ("running", "cancelling"):
            return job
        await asyncio.sleep(0.02)
    raise AssertionError(f"job {job_id} did not end")


def test_an_import_job_starts_at_once_and_reports_its_log(home, tmp_path):
    _register(tmp_path)
    fb = FakeBackend()

    async def scenario(post, client):
        started = await post("import-jobs", {"yaml": TEXT, "leader": "shared:s29"}, 202)
        job = started["job"]
        assert job["id"].startswith("sij-") and job["spec"] == "night-sense"
        assert job["state"] in ("running", "done")
        done = await _until_ended(client, job["id"])
        assert done["state"] == "done" and done["status"] == 200
        assert done["done"] == done["total"] > 0 and done["current"] == ""
        assert done["log_count"] == len(done["log"]) and done["log_from"] == 0
        assert len(fb.issues) == 6
        # ?since=N hands the rows from N on: the page appends only those.
        tail = (await (await client.get(
            f"/api/spec/import-jobs/{job['id']}?since=3")).json())["job"]
        assert tail["log"] == done["log"][3:] and tail["log_from"] == 3
        bad = await client.get(f"/api/spec/import-jobs/{job['id']}?since=x")
        assert bad.status == 400
        listed = (await (await client.get("/api/spec/import-jobs")).json())["jobs"]
        assert [j["id"] for j in listed] == [job["id"]] and "log" not in listed[0]
        assert (await (await client.get(
            "/api/spec/import-jobs?state=active")).json())["jobs"] == []
        assert (await client.get("/api/spec/import-jobs/sij-none")).status == 404
        # An ended job cannot be cancelled.
        late = await client.post(f"/api/spec/import-jobs/{job['id']}/cancel")
        assert late.status == 409
    _run(scenario, backend=fb)


def test_cancel_stops_before_the_next_action_and_the_rerun_continues(home, tmp_path):
    _register(tmp_path)
    fb = SlowBackend()

    async def scenario(post, client):
        job = (await post("import-jobs", {"yaml": TEXT, "leader": "shared:s29"}, 202))["job"]
        assert await asyncio.to_thread(fb.entered.wait, 10)
        # Found again by a page that was reloaded while it ran.
        active = (await (await client.get(
            "/api/spec/import-jobs?state=active")).json())["jobs"]
        assert [j["id"] for j in active] == [job["id"]]
        r = await client.post(f"/api/spec/import-jobs/{job['id']}/cancel")
        assert r.status == 200
        assert (await r.json())["job"]["state"] == "cancelling"
        fb.release.set()
        ended = await _until_ended(client, job["id"])
        assert ended["state"] == "cancelled" and ended["resumable"] is True
        assert ended["status"] == 409 and "cancelled after" in ended["error"]
        # The write in flight finished; nothing after it ran. The board is
        # written a step at a time (claunch-g980s): the step held here is
        # the example's two contracts, and the issues' step never began.
        assert len(fb.issues) == 2
        assert ended["log"] and ended["log"][-1]["do"] == "issue"
        assert ended["done"] < ended["total"]
        assert "fleet_proposal" not in ended
        # The same spec again: what the cancelled job made is reused.
        again = await post("import", {"yaml": TEXT, "leader": "shared:s29"})
        assert again["ok"] is True and len(fb.issues) == 6
        first = next(row for row in again["log"] if row["do"] == "issue")
        assert first["result"] == wi.EXISTS
    _run(scenario, backend=fb)


def test_a_second_import_of_a_running_spec_is_refused_with_the_running_job(home, tmp_path):
    _register(tmp_path)
    fb = SlowBackend()

    async def scenario(post, client):
        job = (await post("import-jobs", {"yaml": TEXT, "leader": "shared:s29"}, 202))["job"]
        assert await asyncio.to_thread(fb.entered.wait, 10)
        twice = await post("import-jobs", {"yaml": TEXT, "leader": "shared:s29"}, 409)
        assert twice["already_running"] is True and twice["job"]["id"] == job["id"]
        # The one-request route waits on the same registry.
        sync = await post("import", {"yaml": TEXT, "leader": "shared:s29"}, 409)
        assert sync["already_running"] is True
        fb.release.set()
        assert (await _until_ended(client, job["id"]))["state"] == "done"
        assert len(fb.issues) == 6
        # Ended: the spec can be imported again.
        await post("import-jobs", {"yaml": TEXT, "leader": "shared:s29"}, 202)
    _run(scenario, backend=fb)


def test_a_job_that_cannot_start_answers_as_the_import_route_does(home, tmp_path):
    """Refusals come before any job: a broken spec, a missing leader choice
    and a stop are the same answers on both routes."""
    _register(tmp_path)

    async def scenario(post, client):
        await post("import-jobs", {"yaml": "a: [unclosed"}, 400)
        missing = await post("import-jobs", {"yaml": TEXT}, 400)
        assert missing["leader_error"] is True
        assert (await (await client.get("/api/spec/import-jobs")).json())["jobs"] == []
        # own without a profile stops inside the run: the job fails and
        # keeps what ran, resumable, as the one-request route's 409 does.
        job = (await post("import-jobs", {"yaml": TEXT, "leader": "own"}, 202))["job"]
        ended = await _until_ended(client, job["id"])
        assert ended["state"] == "failed" and ended["status"] == 409
        assert "--profile" in ended["error"] and ended["resumable"] is True
    _run(scenario)


class _EpicBoard:
    """A board holding one milestone epic whose body records ``planner``."""

    def __init__(self, name, planner, epic="b-1"):
        self.rows = [{"id": epic, "external_ref": f"spec:{name}:milestone"}]
        self.body = ("## 계획 도구 연결\n\n" + wi.planner_block(planner)
                     if planner is not None else "no planner here")
        self.opened = []

    def list_label(self, label):
        return list(self.rows)

    def show(self, issue):
        return {"id": issue, "description": self.body}


def test_check_answers_the_planner_beside_the_board_epics(home, tmp_path):
    """claunch-nau1i: a milestone spec's check carries its planner block and
    the one the board's epic of the same name records, so the preview can
    mark where they differ; a plain spec answers none."""
    from test_workspec_milestone import PLANNER, milestone_spec
    path = _register(tmp_path, "w")
    doc = milestone_spec()
    on_board = {**PLANNER, "server": "http://old:1"}
    opened = []

    def board(board_dir):
        opened.append(board_dir)
        return _EpicBoard(doc["name"], on_board)

    async def scenario(post, _client):
        out = await post("check", {"yaml": yaml.safe_dump(doc, allow_unicode=True)})
        p = out["planner"]
        assert p["spec"]["server"] == PLANNER["server"]
        assert p["epic"] == "b-1" and p["board"]["server"] == "http://old:1"
        assert p["board_error"] == ""
        assert opened == [path]
        out = await post("check", {"yaml": TEXT})
        assert out["planner"] is None
    _run(scenario, board=board)


def test_the_planner_view_says_why_the_board_was_not_compared():
    """No epic yet (a first import), an epic without a planner block, and a
    board that cannot be read: each answers the spec's block and no board
    block, and only the last two say why. No board directory reads nothing."""
    from test_workspec_milestone import PLANNER, milestone_spec
    doc = milestone_spec()

    empty = _EpicBoard(doc["name"], PLANNER)
    empty.rows = []
    out = spec_api.planner_view(doc, "/b", lambda d: empty)
    assert (out["board"], out["epic"], out["board_error"]) == (None, "", "")

    out = spec_api.planner_view(doc, "/b", lambda d: _EpicBoard(doc["name"], None))
    assert out["board"] is None and out["epic"] == "b-1"
    assert "no readable planner block" in out["board_error"]

    def broken(d):
        raise RuntimeError("claunch beads list failed: no board")
    out = spec_api.planner_view(doc, "/b", broken)
    assert out["board"] is None and "no board" in out["board_error"]
    assert out["spec"] == spec_api.workspec.planner_record(PLANNER)

    def unread(d):
        raise AssertionError("no board directory: nothing is opened")
    assert spec_api.planner_view(doc, "", unread)["board"] is None


def test_check_reuses_the_board_reading_until_an_import_writes_the_board(home, tmp_path):
    """claunch-nau1i review: the page checks after every pause in typing and
    the board reading is two ``claunch beads`` subprocesses, so a second
    check of the same spec on the same board reuses it; an import of that
    board drops it, so the next check reads what the import wrote."""
    from test_workspec_milestone import PLANNER, milestone_spec
    _register(tmp_path)  # shelter-zero: the board TEXT's import writes
    doc = {**milestone_spec(), "workspace": "shelter-zero"}
    opened = []

    def board(board_dir):
        opened.append(board_dir)
        return _EpicBoard(doc["name"], PLANNER)

    async def scenario(post, client):
        text = yaml.safe_dump(doc, allow_unicode=True)
        first = await post("check", {"yaml": text})
        again = await post("check", {"yaml": text + "# edited\n"})
        assert len(opened) == 1, "an edit of the same spec reuses the reading"
        assert again["planner"] == first["planner"]
        job = (await post("import-jobs", {"yaml": TEXT, "leader": "shared:s29"}, 202))["job"]
        assert (await _until_ended(client, job["id"]))["state"] == "done"
        await post("check", {"yaml": text})
        assert len(opened) == 2, "the import dropped the reading of its board"
    _run(scenario, board=board)


def test_the_epic_planner_cache_expires_and_keys_by_board_and_spec():
    now = [100.0]
    cache = spec_api.EpicPlannerCache(ttl=30, clock=lambda: now[0])
    reads = []

    def reader(tag):
        def read():
            reads.append(tag)
            return {"epic": tag, "board": None, "board_error": ""}
        return read

    assert cache.get("/a", "m1", reader("a1"))["epic"] == "a1"
    assert cache.get("/a", "m1", reader("again"))["epic"] == "a1"
    cache.get("/b", "m1", reader("b1"))
    cache.get("/a", "m2", reader("a2"))
    assert reads == ["a1", "b1", "a2"]
    # Dropping a board forgets its readings only.
    cache.drop("/a")
    cache.get("/a", "m2", reader("a2-dropped"))
    cache.get("/b", "m1", reader("b1-kept"))
    assert reads == ["a1", "b1", "a2", "a2-dropped"]
    # A reading ttl seconds old is read again.
    now[0] += 29.9
    cache.get("/b", "m1", reader("b1-fresh"))
    now[0] += 0.1
    assert cache.get("/b", "m1", reader("b1-late"))["epic"] == "b1-late"
    assert reads == ["a1", "b1", "a2", "a2-dropped", "b1-late"]
