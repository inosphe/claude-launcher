"""Test runners refuse to start in a managed session without a window grant.

2026-11-17: gds6's ``tools/changed_tests.py`` had dropped the window and ran
node:test and Playwright suites in five workspaces at once outside it. The
daemon now puts a node preload and a pytest guard into every session's
environment (``window_enforce.apply``); they end such a run at start.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

import pytest

from claude_launcher import session_env, window_enforce

GRANT_VARS = ("CLAUNCH_WINDOW_GRANT_ID", "CLAUNCH_WINDOW_CLASS",
              "CLAUNCH_WINDOW_ADVISORY_N", "CLAUNCH_WINDOW_REPORT")


def _child_env(tmp_path, *, session="enforce-probe", grant=None, **extra):
    env = {k: v for k, v in os.environ.items() if k not in GRANT_VARS}
    env.pop("CLAUNCH_SESSION", None)
    # The guard stands aside inside an xdist worker; a sweep runs this module in
    # one (gw*), and the copied variables would make the child look like one too.
    for name in [k for k in env if k.startswith("PYTEST_XDIST_")]:
        env.pop(name)
    for name in ("NODE_OPTIONS", "PYTEST_PLUGINS", "PYTHONPATH"):
        env.pop(name, None)
    if session:
        env["CLAUNCH_SESSION"] = session
        scratch = tmp_path / "sess" / "scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        env["CLAUNCH_SCRATCH"] = str(scratch)
    if grant:
        env["CLAUNCH_WINDOW_GRANT_ID"] = grant
    window_enforce.apply(env, config={})
    env.update(extra)
    return env


def test_apply_adds_both_checks_once_and_keeps_existing_values():
    env = {"NODE_OPTIONS": "--max-old-space-size=4096", "PYTHONPATH": "/proj/src",
           "PYTEST_PLUGINS": "myplug"}
    assert window_enforce.apply(env, config={}) is True
    assert env["NODE_OPTIONS"].startswith("--max-old-space-size=4096 --require ")
    assert env["NODE_OPTIONS"].endswith('window_preload.cjs"')
    assert env["PYTHONPATH"].split(os.pathsep) == ["/proj/src", str(window_enforce.INJECT_DIR)]
    assert env["PYTEST_PLUGINS"] == "myplug,claunch_window_guard"
    before = dict(env)
    window_enforce.apply(env, config={})
    assert env == before


def test_config_false_adds_nothing():
    env = {}
    assert window_enforce.apply(env, config={"window_enforce": False}) is False
    assert env == {}


def test_scrub_takes_the_checks_out_and_leaves_the_rest():
    env = {"CLAUNCH_SESSION": "s1", "NODE_OPTIONS": "--inspect", "PYTHONPATH": "/proj",
           "PYTEST_PLUGINS": "myplug"}
    window_enforce.apply(env, config={})
    out = session_env.scrub(env)
    assert out["NODE_OPTIONS"] == "--inspect"
    assert out["PYTHONPATH"] == "/proj"
    assert out["PYTEST_PLUGINS"] == "myplug"
    bare = {"CLAUNCH_SESSION": "s1"}
    window_enforce.apply(bare, config={})
    out = session_env.scrub(bare)
    assert not {"NODE_OPTIONS", "PYTHONPATH", "PYTEST_PLUGINS"} & set(out)


# ---- the pytest guard, in a child pytest -------------------------------------- #

def _pytest(tmp_path, env, *args):
    (tmp_path / "test_probe.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "-p", "no:randomly", *args, "test_probe.py"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
    )


@pytest.fixture(params=[False, True], ids=["ambient", "inherited-worker"])
def inherited_xdist_env(request, monkeypatch):
    if request.param:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
        monkeypatch.setenv("PYTEST_XDIST_WORKER_COUNT", "2")
        monkeypatch.setenv("PYTEST_XDIST_TESTRUNUID", "parent-test-run")


def test_guard_refuses_a_session_pytest_without_the_plugin_or_a_grant(
    tmp_path, inherited_xdist_env,
):
    proc = _pytest(tmp_path, _child_env(tmp_path), "-p", "no:claunch_window")
    assert proc.returncode == 4, proc.stdout + proc.stderr
    assert "claunch window run" in proc.stdout + proc.stderr
    log = tmp_path / "sess" / "window-enforce-blocks.jsonl"
    assert '"runner": "pytest"' in log.read_text(encoding="utf-8")


def test_guard_refuses_when_the_plugin_is_switched_off_by_env(
    tmp_path, inherited_xdist_env,
):
    env = _child_env(tmp_path, CLAUNCH_WINDOW_PLUGIN="0")
    assert _pytest(tmp_path, env).returncode == 4


@pytest.mark.parametrize("case", ["grant", "no-session"])
def test_guard_stands_aside(tmp_path, case):
    env = (_child_env(tmp_path, grant="g1") if case == "grant"
           else _child_env(tmp_path, session=None))
    proc = _pytest(tmp_path, env, "-p", "no:claunch_window")
    assert proc.returncode == 0, proc.stdout + proc.stderr


# ---- the node preload --------------------------------------------------------- #

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _node(tmp_path, env, *args):
    (tmp_path / "a.test.js").write_text(
        "require('node:test')('t', () => {});\n", encoding="utf-8")
    # node writes UTF-8 whatever the host code page is; decoding with the
    # locale (cp949 here) fails on the preload's em dash and leaves stderr None.
    return subprocess.run([NODE, *args], cwd=tmp_path, env=env,
                          capture_output=True, text=True, encoding="utf-8",
                          timeout=120)


@needs_node
def test_preload_refuses_node_test_without_a_grant(tmp_path):
    proc = _node(tmp_path, _child_env(tmp_path), "--test", "a.test.js")
    assert proc.returncode == 4, proc.stderr
    assert "claunch: node --test" in proc.stderr
    assert (tmp_path / "sess" / "window-enforce-blocks.jsonl").is_file()


@needs_node
@pytest.mark.parametrize("case", ["grant", "no-session", "not-a-test"])
def test_preload_lets_these_run(tmp_path, case):
    if case == "grant":
        proc = _node(tmp_path, _child_env(tmp_path, grant="g1"), "--test", "a.test.js")
    elif case == "no-session":
        proc = _node(tmp_path, _child_env(tmp_path, session=None), "--test", "a.test.js")
    else:
        proc = _node(tmp_path, _child_env(tmp_path), "-e", "console.log('ran')")
        assert proc.stdout.strip() == "ran"
    assert proc.returncode == 0, proc.stderr


@needs_node
@pytest.mark.parametrize("script,sub,runner", [
    ("node_modules/playwright/cli.js", "test", "playwright test"),
    ("node_modules/.bin/vitest", "run", "vitest"),
    ("node_modules/jest/bin/jest.js", "", "jest"),
    ("node_modules/mocha/bin/mocha.js", "", "mocha"),
])
def test_preload_knows_the_runner_clis(tmp_path, script, sub, runner):
    path = tmp_path / script
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("console.log('runner body ran')\n", encoding="utf-8")
    args = [str(path)] + ([sub] if sub else [])
    proc = _node(tmp_path, _child_env(tmp_path), *args)
    assert proc.returncode == 4, proc.stdout + proc.stderr
    assert f"claunch: {runner}" in proc.stderr
    assert "runner body ran" not in proc.stdout


@needs_node
def test_preload_lets_playwright_non_test_commands_run(tmp_path):
    path = tmp_path / "node_modules/playwright/cli.js"
    path.parent.mkdir(parents=True)
    path.write_text("console.log('installed')\n", encoding="utf-8")
    proc = _node(tmp_path, _child_env(tmp_path), str(path), "install")
    assert proc.returncode == 0 and proc.stdout.strip() == "installed"


# ---- the Settings card's endpoint ------------------------------------------- #

def test_settings_endpoint_round_trips_and_refuses_bad_values(home):
    import asyncio
    import time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher import store
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    bearer = {"Authorization": "Bearer sekrit"}

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr))
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.get("/api/window-enforcement", headers=bearer)
            assert resp.status == 200
            body = await resp.json()
            assert body["values"] == {"window_guard": True, "window_enforce": True,
                                      "window_unwindowed_scan": 30,
                                      "window_charge_unwindowed": True}
            assert body["defaults"] == body["values"]

            resp = await client.put("/api/window-enforcement", headers=bearer, json={
                "values": {"window_enforce": False, "window_unwindowed_scan": 60}})
            assert resp.status == 200
            assert (await resp.json())["values"]["window_unwindowed_scan"] == 60
            cfg = store.daemon_config()
            assert cfg["window_enforce"] is False and cfg["window_unwindowed_scan"] == 60
            assert window_enforce.enabled() is False

            for bad in ({"window_guard": "yes"}, {"window_unwindowed_scan": -1},
                        {"window_unwindowed_scan": True}, {"not_a_setting": 1},
                        {"window_guard": False, "window_unwindowed_scan": 99999}):
                resp = await client.put("/api/window-enforcement", headers=bearer,
                                        json={"values": bad})
                assert resp.status == 400, bad
            cfg = store.daemon_config()
            assert cfg["window_guard"] is True  # a refused body writes nothing
            assert cfg["window_unwindowed_scan"] == 60
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())
