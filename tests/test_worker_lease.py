"""One lease run end to end, without a daemon (claunch-i5bqz.2)."""

from __future__ import annotations

import asyncio
import sys

import pytest

from claude_launcher import worker_lease as wl

from _pool_daemon import make_repo

PLATFORM = {"os": "linux", "arch": "x86_64", "python": "3.12.1"}


def lease_for(repo, sha, tree, files, lease_id="l-unit"):
    return {"lease_id": lease_id, "job": {
        "job_id": "j-1", "kind": "targeted", "workspace": "ws", "commit": sha,
        "tree": tree, "files": files}}


def workspace(repo):
    return {"path": str(repo), "python": sys.executable, "setup": [sys.executable, "-c", "pass"]}


#: Each test writes into tmp_path, so pytest creates the basetemp; a suite
#: that never asks for tmp_path leaves none and the check would be vacuous.
SUITES = {
    "tests/test_ok.py": "def test_ok(tmp_path):\n    (tmp_path / 'mark').write_text('x')\n",
    "tests/test_bad.py": "def test_bad(tmp_path):\n    (tmp_path / 'mark').write_text('x')\n"
                         "    assert False\n",
}


@pytest.mark.parametrize("files, outcome", [(["tests/test_ok.py"], "passed"),
                                            (["tests/test_bad.py"], "failed")])
def test_a_finished_lease_removes_its_basetemp(tmp_path, files, outcome):
    """Review R1: the pytest basetemp pool-<lease>w is removed with the checkout,
    whether the suite passed or failed."""
    repo, sha, tree = make_repo(tmp_path, SUITES)
    seen = []
    posted = []

    async def post(path, body):
        posted.append((path, body))
        if path.endswith("/result"):
            # The suite has finished: its basetemp exists until cleanup.
            seen.append(run.state["basetemp"].exists())
        return 200, {"accepted": True}

    run = wl.LeaseRun(lease_for(repo, sha, tree, files), post=post,
                      workspace=workspace(repo), width=1, platform=PLATFORM,
                      root=tmp_path / "runs")
    verdict = asyncio.run(run.run())
    assert verdict == "accepted"
    result = next(b for p, b in posted if p.endswith("/result"))
    assert result["outcome"] == outcome
    basetemp = run.state["basetemp"]
    assert basetemp.name == "pool-l-unitw"
    assert seen == [True]
    assert not basetemp.exists()
    assert not (tmp_path / "runs" / "l-unit").exists()


def test_a_cancelled_lease_removes_its_basetemp(tmp_path):
    repo, sha, tree = make_repo(tmp_path, {
        "tests/test_slow.py": "import time\n\n\ndef test_slow(tmp_path):\n"
                              "    (tmp_path / 'mark').write_text('x')\n    time.sleep(60)\n"})

    async def post(path, body):
        return 200, {"accepted": True}

    run = wl.LeaseRun(lease_for(repo, sha, tree, ["tests/test_slow.py"], "l-cancel"), post=post,
                      workspace=workspace(repo), width=1, platform=PLATFORM,
                      root=tmp_path / "runs")

    async def scenario():
        task = asyncio.ensure_future(run.run())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 60
        # Wait until pytest has written into its basetemp.
        while not (run.state.get("basetemp") and any(run.state["basetemp"].rglob("mark"))):
            assert loop.time() < deadline, "pytest never started"
            await asyncio.sleep(0.1)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return "cancelled"
        return "finished"

    assert asyncio.run(scenario()) == "cancelled"
    assert run.outcome == "cancelled"
    assert not run.state["basetemp"].exists()
    assert not (tmp_path / "runs" / "l-cancel").exists()


# ------------------------------------------------ uv system certificates (claunch-i5bqz.21)


def _env_probe(tmp_path, monkeypatch, *, setting, ambient=None):
    """Run one lease; what UV_SYSTEM_CERTS was in the setup command's and in the
    pytest run's environment (``absent`` when unset)."""
    monkeypatch.delenv("UV_SYSTEM_CERTS", raising=False)
    if ambient is not None:
        monkeypatch.setenv("UV_SYSTEM_CERTS", ambient)
    seen = tmp_path / "seen"
    seen.mkdir()
    repo, sha, tree = make_repo(tmp_path, {
        "tests/test_env.py": "import os, pathlib\n\n\ndef test_env():\n"
                             f"    pathlib.Path({str(seen / 'suite')!r}).write_text("
                             "os.environ.get('UV_SYSTEM_CERTS', 'absent'))\n"})
    ws = workspace(repo)
    ws["setup"] = [sys.executable, "-c",
                   "import os, pathlib; pathlib.Path(%r).write_text("
                   "os.environ.get('UV_SYSTEM_CERTS', 'absent'))" % str(seen / "setup")]

    async def post(path, body):
        return 200, {"accepted": True}

    run = wl.LeaseRun(lease_for(repo, sha, tree, ["tests/test_env.py"]), post=post,
                      workspace=ws, width=1, platform=PLATFORM, root=tmp_path / "runs",
                      uv_system_certs=setting)
    assert asyncio.run(run.run()) == "accepted"
    assert run.outcome == "passed"
    return (seen / "setup").read_text(), (seen / "suite").read_text()


def test_the_setting_puts_uv_system_certs_into_the_setup_command_only(tmp_path, monkeypatch):
    assert _env_probe(tmp_path, monkeypatch, setting=True) == ("1", "absent")


def test_without_the_setting_setup_gets_no_uv_system_certs(tmp_path, monkeypatch):
    assert _env_probe(tmp_path, monkeypatch, setting=False) == ("absent", "absent")


def test_an_environment_value_the_worker_already_has_wins_over_the_setting(tmp_path, monkeypatch):
    # Off in the settings, set by hand: the hand-set value is kept (it reaches
    # setup; the pytest run inherits it as before this setting existed).
    assert _env_probe(tmp_path, monkeypatch, setting=False, ambient="0")[0] == "0"
    # On in the settings: a value already there is not overwritten.
    (tmp_path / "b").mkdir()
    assert _env_probe(tmp_path / "b", monkeypatch, setting=True, ambient="0")[0] == "0"


def test_progress_facts_report_output_idle_and_liveness_only_while_a_command_runs(monkeypatch):
    """claunch-i5bqz.23: the heartbeat carries seconds since the last output."""
    async def post(path, body):
        return 200, {"accepted": True}

    run = wl.LeaseRun(lease_for(None, "a" * 40, "b" * 40, []), post=post, workspace=None,
                      width=1, platform=PLATFORM)
    assert run.progress_facts() == {}

    class Proc:
        pid = 1
        returncode = None

    monkeypatch.setattr(wl.time, "monotonic", lambda: 130.0)
    run.state.update(proc=Proc(), last_output=100.0)
    assert run.progress_facts() == {"proc_alive": True, "output_idle": 30.0}
    Proc.returncode = 0
    assert run.progress_facts()["proc_alive"] is False
