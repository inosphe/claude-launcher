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
