"""tests/_collect_only_args.py: collect only the files named on the command line (claunch-j4mkm).

Each case runs pytest in a throwaway tree whose conftest wires the same two
hooks tests/conftest.py does, once with the hook on and once with
``CLAUNCH_COLLECT_ONLY_ARGS=0``, and compares what was collected.
"""
from __future__ import annotations

import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

import _collect_only_args

TESTS_DIR = Path(__file__).resolve().parent

CONFTEST = f"""
import os, sys
sys.path.insert(0, {str(TESTS_DIR)!r})
import pytest
import _collect_only_args

def pytest_configure(config):
    _collect_only_args.configure(config)

@pytest.hookimpl(tryfirst=True)
def pytest_ignore_collect(collection_path, config):
    return _collect_only_args.ignore(collection_path, config)

@pytest.hookimpl(hookwrapper=True)
def pytest_pycollect_makemodule(module_path, parent):
    with open(os.environ["MODULE_LOG"], "a", encoding="utf-8") as fh:
        fh.write(module_path.name + "\\n")
    yield
"""

FILES = {
    "pytest.ini": "[pytest]\n",
    "conftest.py": CONFTEST,
    "helper.py": "VALUE = 1\n",
    "test_a.py": "def test_one():\n    pass\n\ndef test_two():\n    pass\n",
    "test_b.py": "class TestB:\n    def test_m(self):\n        pass\n",
    "test_e.py": "import pytest\n\n@pytest.mark.parametrize('n', [1, 2])\ndef test_p(n):\n    pass\n",
    "sub/__init__.py": "",
    "sub/conftest.py": "import pytest\n\n@pytest.fixture\ndef subfix():\n    return 3\n",
    "sub/test_c.py": "def test_c(subfix):\n    assert subfix == 3\n",
    "sub/test_d.py": "def test_d():\n    pass\n",
}


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "tree"
    for name, text in FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _pytest(tree, args, *, on, extra=()):
    log = tree.parent / f"modules-{os.urandom(4).hex()}.log"
    xml = tree.parent / f"junit-{os.urandom(4).hex()}.xml"
    env = dict(os.environ, MODULE_LOG=str(log))
    env[_collect_only_args.ENV] = "1" if on else "0"
    env.pop("PYTEST_XDIST_WORKER", None)
    cmd = [sys.executable, "-m", "pytest", *args, "-q", "-p", "no:cacheprovider",
           f"--junitxml={xml}", f"--basetemp={tree.parent / 'bt'}", *extra]
    done = subprocess.run(cmd, cwd=str(tree), env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr
    cases = {(c.get("classname"), c.get("name")) for c in ET.parse(xml).iter("testcase")}
    modules = log.read_text(encoding="utf-8").split() if log.exists() else []
    return cases, modules


@pytest.mark.parametrize("args", [
    ["test_a.py", "sub/test_c.py"],
    ["test_a.py::test_one", "sub/test_c.py", "test_b.py::TestB::test_m"],
    ["test_e.py::test_p[2]", "test_a.py"],
    ["sub"],
    ["sub", "test_a.py"],
    [],
], ids=["files", "node-ids", "parametrized-id", "directory", "directory-and-file", "no-args"])
def test_the_same_tests_are_collected_with_the_hook_on_and_off(tree, args):
    on, _ = _pytest(tree, args, on=True)
    off, _ = _pytest(tree, args, on=False)
    assert on and on == off


def test_file_arguments_build_no_module_for_the_other_files(tree):
    args = ["test_a.py", "sub/test_c.py"]
    _, on = _pytest(tree, args, on=True)
    _, off = _pytest(tree, args, on=False)
    assert sorted(set(on)) == ["test_a.py", "test_c.py"]
    assert {"test_b.py", "test_e.py", "test_d.py"} <= set(off)


@pytest.mark.parametrize("args", [["sub"], ["sub", "test_a.py"], []],
                         ids=["directory", "directory-and-file", "no-args"])
def test_a_directory_argument_or_none_leaves_collection_alone(tree, args):
    _, on = _pytest(tree, args, on=True)
    _, off = _pytest(tree, args, on=False)
    assert sorted(on) == sorted(off)


def test_pyargs_leaves_collection_alone(tree):
    args = ["sub.test_c", "--pyargs"]
    on_cases, on = _pytest(tree, args, on=True)
    off_cases, off = _pytest(tree, args, on=False)
    assert on_cases == off_cases and sorted(on) == sorted(off)


def test_xdist_workers_collect_the_same_selection(tree):
    pytest.importorskip("xdist")
    args = ["test_a.py", "sub/test_c.py", "test_e.py::test_p[1]"]
    serial, _ = _pytest(tree, args, on=False)
    on, _ = _pytest(tree, args, on=True, extra=("-n", "2"))
    off, _ = _pytest(tree, args, on=False, extra=("-n", "2"))
    assert on == off == serial


def test_an_argument_matches_however_it_is_spelled(tree, monkeypatch):
    """One file, spelled relative, through '..', absolute, or through a link:
    the path pytest hands the hook is among the argument's spellings."""
    collected = _collect_only_args._key(tree / "test_a.py")
    monkeypatch.chdir(tree)
    spellings = [Path("test_a.py"), tree / "sub" / ".." / "test_a.py",
                 (tree / "test_a.py").absolute()]
    link = tree.parent / "linked"
    try:
        link.symlink_to(tree, target_is_directory=True)
        spellings.append(link / "test_a.py")
    except OSError:  # no symlink right (Windows without developer mode)
        pass
    for spelling in spellings:
        assert collected in _collect_only_args._keys(spelling), spelling


def test_the_suite_itself_runs_with_the_hook(request):
    """tests/conftest.py wires configure(): this run's config carries the answer."""
    stashed = request.config.stash.get(_collect_only_args._ARG_FILES, None)
    assert stashed == _collect_only_args.argument_files(request.config)
