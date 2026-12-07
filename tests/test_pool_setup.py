"""The setup protocol of a pool lease (claunch-i5bqz.32): which commands
prepare a checkout, in the order worker setting -> .claunch/pool.yaml ->
lockfile rule."""

from __future__ import annotations

import pytest

from claude_launcher import pool_setup


def _uv(checkout):
    return ["uv", "sync"] if (checkout / "uv.lock").is_file() else None


def _write(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _plan(tmp_path, files, *, setting=None, os_name="linux"):
    return pool_setup.plan_for(_write(tmp_path, files), workspace_setup=setting,
                               os_name=os_name, uv_rule=_uv, default_timeout=900.0)


def _steps(plan):
    return [(s.text, s.argv, s.timeout) for s in plan.steps]


FILE = """setup:
  timeout: 1800
  steps:
    - default: npm ci
    - windows: cmake -B build -G Ninja
      macos: cmake -B build -G Xcode
      default: cmake -B build
    - linux: ./linux-only.sh
"""


def test_the_order_is_worker_then_file_then_lockfile(tmp_path):
    files = {".claunch/pool.yaml": FILE, "uv.lock": "", "package-lock.json": "{}"}
    worker = _plan(tmp_path, files, setting=["make", "deps"])
    assert (worker.source, _steps(worker)) == ("worker", [("make deps", ["make", "deps"], 900.0)])
    assert _plan(tmp_path, files).source == "file"
    (tmp_path / ".claunch" / "pool.yaml").unlink()
    del files[".claunch/pool.yaml"]
    auto = _plan(tmp_path, files)
    assert (auto.source, auto.origin, _steps(auto)) == (
        "auto", "pyproject.toml", [("uv sync", ["uv", "sync"], 900.0)])


@pytest.mark.parametrize("os_name, expected", [
    ("linux", [("npm ci", ["sh", "-c", "npm ci"]), ("cmake -B build", ["sh", "-c", "cmake -B build"]),
               ("./linux-only.sh", ["sh", "-c", "./linux-only.sh"])]),
    ("macos", [("npm ci", ["sh", "-c", "npm ci"]),
               ("cmake -B build -G Xcode", ["sh", "-c", "cmake -B build -G Xcode"]),
               ("(not on macos) linux: ./linux-only.sh", None)]),
    ("windows", [("npm ci", ["cmd", "/c", "npm ci"]),
                 ("cmake -B build -G Ninja", ["cmd", "/c", "cmake -B build -G Ninja"]),
                 ("(not on windows) linux: ./linux-only.sh", None)]),
])
def test_a_step_runs_the_platforms_command_or_is_skipped(tmp_path, os_name, expected):
    plan = _plan(tmp_path, {".claunch/pool.yaml": FILE}, os_name=os_name)
    assert (plan.source, plan.origin) == ("file", ".claunch/pool.yaml")
    assert [(s.text, s.argv) for s in plan.steps] == expected
    assert {s.timeout for s in plan.steps} == {1800.0}


@pytest.mark.parametrize("lockfile, text", [("package-lock.json", "npm ci"),
                                            ("pnpm-lock.yaml", "pnpm install --frozen-lockfile")])
def test_a_node_lockfile_picks_its_install_through_the_shell(tmp_path, lockfile, text):
    plan = _plan(tmp_path, {lockfile: ""}, os_name="windows")
    assert (plan.source, plan.origin) == ("auto", lockfile)
    assert _steps(plan) == [(text, ["cmd", "/c", text], 900.0)]


def test_nothing_to_go_by_is_none(tmp_path):
    assert _plan(tmp_path, {"README": ""}) is None


def test_a_file_without_setup_falls_through_to_the_lockfile(tmp_path):
    plan = _plan(tmp_path, {".claunch/pool.yaml": "other: 1\n", "package-lock.json": "{}"})
    assert plan.source == "auto"


@pytest.mark.parametrize("text, message", [
    ("- a\n", "expected a mapping at the top"),
    ("setup: [1]\n", "setup: expected a mapping with steps"),
    ("setup:\n  steps: []\n", "setup.steps: expected a non-empty list"),
    ("setup:\n  steps:\n    - bash: x\n", "unknown key(s) bash"),
    ("setup:\n  steps:\n    - posix: x\n", "unknown key(s) posix"),
    ("setup:\n  steps:\n    - run: x\n", "unknown key(s) run"),
    ("setup:\n  steps:\n    - default: ''\n", "each command must be text"),
    ("setup:\n  steps:\n    - default: x\n  timeout: 0\n", "setup.timeout: expected seconds > 0"),
    ("setup: {steps: [", "cannot be read"),
])
def test_a_malformed_file_is_an_error(tmp_path, text, message):
    with pytest.raises(pool_setup.SetupError, match=None) as caught:
        _plan(tmp_path, {".claunch/pool.yaml": text})
    assert message in str(caught.value)


def test_this_repositorys_pool_file_prepares_with_uv_sync_on_every_platform():
    """The claunch checkout declares its setup (user request th-b6f710 m-a656fb17)."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    for os_name, shell in (("linux", ["sh", "-c"]), ("macos", ["sh", "-c"]),
                           ("windows", ["cmd", "/c"])):
        plan = pool_setup.read_file(root, os_name, 900.0)
        assert plan is not None and plan.source == "file"
        assert [(s.text, s.argv) for s in plan.steps] == [
            ("uv sync --extra test", [*shell, "uv sync --extra test"])]
