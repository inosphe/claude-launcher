"""What a running lease is doing, carried by the heartbeat (claunch-i5bqz.26.1):
``activity`` = seconds in the phase, the phase's last command (masked, cut),
the running process and pytest's progress. The worker makes it, the daemon
keeps the fields that have the expected shape and serves them on
``/api/pool/leases``."""

from __future__ import annotations

import asyncio
import sys
import time

from claude_launcher import worker_lease
from claude_launcher.daemon.worker_pool import WorkerPool

from _pool_daemon import make_repo
from test_worker_pool import CFG, JOB, PLATFORM, SECRET, Clock, _approved, _claim


# ---- the worker ------------------------------------------------------------ #

def _run(**kw):
    async def post(path, body):
        return 200, {"accepted": True}

    lease = {"lease_id": "l-unit", "job": {"job_id": "j-1", "kind": "targeted", "workspace": "ws",
                                           "commit": "a" * 40, "tree": "b" * 40, "files": []}}
    return worker_lease.LeaseRun(lease, post=post, workspace=None, width=1, platform=PLATFORM, **kw)


def test_pytest_progress_reads_the_percent_and_the_count_across_chunks():
    p = worker_lease.PytestProgress()
    assert p.view() is None
    p.feed("============ test session starts ============\ncollec")
    p.feed("ted 12 items\n\ntests/test_a.py ....  [ 3")
    assert p.view() == {"total": 12}
    p.feed("3%]\ntests/test_b.py ....                [ 66%]\n")
    assert p.view() == {"percent": 66, "total": 12}
    # xdist says the count as "[N items]".
    x = worker_lease.PytestProgress()
    x.feed("created: 4/4 workers\n4 workers [873 items]\n\n........ [  1%]\n")
    assert x.view() == {"percent": 1, "total": 873}


def test_activity_carries_the_phase_age_the_masked_command_and_the_pid(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(worker_lease.time, "monotonic", lambda: now[0])
    run = _run(secrets=["s3cr3t-token-value"])
    run._set_phase("setup")
    now[0] += 42.25
    run._line("setup", "$ uv sync --index https://bot:s3cr3t-token-value@example.org/simple " + "x" * 400)

    class Proc:
        pid = 4321
        returncode = None

    run.state["proc"] = Proc()
    act = run.activity()
    assert act["phase_age"] == 42.2 or act["phase_age"] == 42.3
    assert act["pid"] == 4321
    assert "s3cr3t-token-value" not in act["command"] and "***" in act["command"]
    assert act["command"].startswith("uv sync --index https://***@example.org")
    assert len(act["command"]) == worker_lease.COMMAND_MAX
    assert "pytest" not in act  # only the testing phase has pytest progress
    # A new phase starts its clock again and has no command yet.
    Proc.returncode = 0
    run._set_phase("testing")
    run._output("testing", "collected 2 items\n\ntests/test_ok.py .  [ 50%]")
    assert run.activity() == {"phase_age": 0.0, "pytest": {"percent": 50, "total": 2}}
    # Output of another phase is not read as pytest's.
    other = _run()
    other._set_phase("setup")
    other._output("setup", "[ 99%] downloading")
    assert "pytest" not in other.activity() and other.pytest.view() is None


def test_a_line_of_another_phase_does_not_become_the_command():
    run = _run()
    run._set_phase("checkout")
    run._line("fetching", "$ git fetch origin late-line")
    assert "command" not in run.activity()


def test_the_heartbeat_entry_carries_activity_beside_the_23_facts():
    from claude_launcher.worker_process import WorkerProcess

    class R:
        run = _run()

    R.run._set_phase("testing")
    entry = WorkerProcess._lease_entry("l-1", R)
    assert entry["lease_id"] == "l-1" and entry["phase"] == "testing"
    assert set(entry["activity"]) == {"phase_age"}

    class Old:  # a run without activity() (a stand-in from before it)
        class run:
            phase = "setup"

    assert WorkerProcess._lease_entry("l-2", Old) == {"lease_id": "l-2", "phase": "setup"}


def test_a_real_run_reports_pytest_progress_while_its_tests_run(tmp_path):
    """While pytest runs: the second test waits until the reader has seen
    pytest's progress and the process in ``activity``."""
    gate = tmp_path / "seen"
    # pytest prints a file's [ NN%] at the end of its line: the first file
    # ends at 50%, the second waits.
    suite = ("import pathlib, time\n\n"
             "def test_waits():\n"
             f"    gate = pathlib.Path({str(gate)!r})\n"
             "    end = time.monotonic() + 30\n"
             "    while not gate.exists() and time.monotonic() < end:\n"
             "        time.sleep(0.05)\n"
             "    assert gate.exists()\n")
    repo, sha, tree = make_repo(tmp_path, {"tests/test_a.py": "def test_first():\n    pass\n",
                                           "tests/test_slow.py": suite})
    seen = []
    holder = {}

    async def post(path, body):
        run = holder.get("run")
        if run is not None and run.phase == "testing" and not gate.exists():
            act = run.activity()
            if act.get("pytest") == {"percent": 50, "total": 2} and act.get("pid"):
                seen.append(act)
                gate.write_text("x")
        if path.endswith("/log"):
            return 200, {"stored": {s["phase"]: s["offset"] + len(s["text"].encode())
                                    for s in body["streams"]}}
        return 200, {"accepted": True}

    ws = {"path": str(repo), "python": sys.executable, "setup": [sys.executable, "-c", "pass"]}
    lease = {"lease_id": "l-act", "job": {"job_id": "j-1", "kind": "targeted", "workspace": "ws",
                                          "commit": sha, "tree": tree, "files": ["tests/test_a.py", "tests/test_slow.py"]}}
    run = worker_lease.LeaseRun(lease, post=post, workspace=ws, width=1, platform=PLATFORM,
                                root=tmp_path / "runs", flush_every=0.05)
    holder["run"] = run
    assert asyncio.run(run.run()) == "accepted"
    assert run.outcome == "passed", run.note
    assert seen, "activity never showed pytest's count and the process while the tests ran"
    act = seen[0]
    assert act["command"].startswith(sys.executable) and "-m pytest" in act["command"]
    assert act["pytest"]["percent"] == 50


# ---- the daemon ------------------------------------------------------------ #

def _leased(tmp_path):
    clock = Clock()
    pool = WorkerPool(tmp_path / "pool" / "workers.json", clock=clock, daemon_name=lambda: "d1",
                      config=lambda: dict(CFG))
    _wid, _token, rec = _approved(pool)
    pool.offer(dict(JOB))
    lease = _claim(pool, rec)
    return pool, clock, rec, lease["lease_id"]


def _beat(pool, rec, lid, **item):
    return pool.heartbeat(rec, {"protocol": 1, "leases": [{"lease_id": lid, **item}]})


def test_the_daemon_keeps_activity_and_serves_it_with_the_lease(tmp_path):
    pool, clock, rec, lid = _leased(tmp_path)
    act = {"phase_age": 12.5, "command": "python -m pytest -q", "pid": 77,
           "pytest": {"percent": 40, "total": 300}}
    _beat(pool, rec, lid, phase="testing", activity=act, output_idle=1.0, proc_alive=True)
    view = pool.list_leases()["leases"][0]
    assert view["activity"] == act
    assert view["activity_at"] and view["proc_alive"] is True
    # The next heartbeat replaces it.
    clock.now += 15
    _beat(pool, rec, lid, phase="testing", activity={"phase_age": 27.5})
    assert pool.list_leases()["leases"][0]["activity"] == {"phase_age": 27.5}


def test_an_old_worker_leaves_activity_unset(tmp_path):
    pool, _clock, rec, lid = _leased(tmp_path)
    _beat(pool, rec, lid, phase="setup")
    view = pool.list_leases()["leases"][0]
    assert "activity" not in view and view["activity_at"] is None


def test_a_malformed_activity_keeps_only_good_fields_and_still_extends_the_lease(tmp_path):
    pool, clock, rec, lid = _leased(tmp_path)
    before = pool.leases[lid]["expires"]
    clock.now += 30
    answer = _beat(pool, rec, lid, phase="testing", activity={
        "phase_age": -3, "command": "x" * 500, "pid": True,
        "pytest": {"percent": 250, "total": "many"}, "extra": {"a": 1}})
    lease = pool.leases[lid]
    assert answer["cancel"] == [] and lease["expires"] > before
    assert lease["activity"] == {"command": "x" * 200}
    for junk in ("soon", 7, None, ["phase_age"]):
        clock.now += 30
        before = pool.leases[lid]["expires"]
        assert _beat(pool, rec, lid, activity=junk)["cancel"] == []
        assert pool.leases[lid]["expires"] > before
    # A non-object keeps the last good value.
    assert pool.leases[lid]["activity"] == {"command": "x" * 200}


def test_api_pool_leases_carries_activity(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        app = build_app(manager, "secret", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        person = {"Authorization": "Bearer secret"}
        try:
            reg = await client.post("/pool/register", json={
                "protocol": 1, "name": "w1", "platform": PLATFORM, "version": "0.1",
                "workspaces": ["claunch"], "enroll_secret": SECRET})
            wid = (await reg.json())["worker_id"]
            await client.post(f"/api/pool/workers/{wid}/approve", headers=person)
            st = await client.post("/pool/register/status", json={
                "protocol": 1, "worker_id": wid, "enroll_secret": SECRET})
            auth = {"Authorization": f"Bearer {(await st.json())['token']}"}
            app["worker_pool"].offer(dict(JOB))
            lease = (await (await client.post("/pool/lease", headers=auth,
                                              json={"protocol": 1, "wait": 1})).json())["lease"]
            beat = await client.post("/pool/heartbeat", headers=auth, json={
                "protocol": 1, "platform": PLATFORM, "leases": [{
                    "lease_id": lease["lease_id"], "phase": "testing",
                    "activity": {"phase_age": 5.0, "pid": 9, "pytest": {"percent": 10}}}]})
            assert beat.status == 200
            doc = await (await client.get("/api/pool/leases", headers=person)).json()
            return doc["leases"][0]
        finally:
            await client.close()
            await manager.shutdown_all()

    view = asyncio.run(run())
    assert view["activity"] == {"phase_age": 5.0, "pid": 9, "pytest": {"percent": 10}}
    assert view["activity_at"]


def test_the_cli_lease_list_shows_what_the_lease_is_doing(tmp_path, monkeypatch, capsys):
    import argparse

    from claude_launcher import cli_window

    pool, _clock, rec, lid = _leased(tmp_path)
    _beat(pool, rec, lid, phase="testing", output_idle=3.0, proc_alive=True, activity={
        "phase_age": 75.4, "command": "python -m pytest -q", "pid": 31,
        "pytest": {"percent": 12, "total": 400}})

    class Client:
        def get(self, path, **_):
            assert path == "/api/pool/leases"
            return pool.list_leases()

    monkeypatch.setattr(cli_window, "_client", lambda: Client())
    assert cli_window._cmd_pool_leases(argparse.Namespace(json=False)) == 0
    out = capsys.readouterr().out
    # The pool's clock is a test clock; the CLI reads ages on the real one.
    assert "      75s in testing, pytest 12% of 400, pid 31, last output " in out
    assert out.rstrip().endswith(" ago, $ python -m pytest -q")
    # A lease whose worker says nothing of it has no such line.
    assert cli_window._lease_activity({"phase": "setup"}) == ""
