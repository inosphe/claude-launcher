"""``slow_new_tests``: tests a change added or edited that ran past the
per-test threshold (claunch-dy7ze, policy claunch-j27nu P5).

Most cases stub git and the junit report; one case builds a real repository
for :func:`touched_tests`, whose job is reading git's diff. The end-to-end
receipt cases live in ``test_changed_tests.py`` beside the other receipt
fields.
"""
from __future__ import annotations

import gzip
import importlib.util
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "changed_tests.py"


def _load():
    spec = importlib.util.spec_from_file_location("changed_tests_slow", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ct = _load()


def _junit(cases, skipped=()) -> str:
    """An xunit1 report: ``cases`` is ``[(file, classname, name, seconds)]``;
    ``skipped`` the same shape, written with a ``<skipped>`` child."""
    rows = "".join(
        f'<testcase classname="{c}" name="{n}" file="{f}" line="1" time="{t}"/>'
        for f, c, n, t in cases
    ) + "".join(
        f'<testcase classname="{c}" name="{n}" file="{f}" line="1" time="{t}">'
        f'<skipped message="x"/></testcase>'
        for f, c, n, t in skipped
    )
    return f'<testsuites><testsuite name="pytest">{rows}</testsuite></testsuites>'


def _write_junit(path: Path, cases, skipped=()) -> Path:
    path.write_text(_junit(cases, skipped), encoding="utf-8")
    return path


# --- function_ranges / junit_cases ----------------------------------------


def test_function_ranges_cover_decorators_and_class_methods():
    source = (
        "import pytest\n"                      # 1
        "\n"                                   # 2
        "@pytest.mark.parametrize('x', [1])\n" # 3
        "def test_a(x):\n"                     # 4
        "    pass\n"                           # 5
        "\n"                                   # 6
        "class TestB:\n"                       # 7
        "    def test_c(self):\n"              # 8
        "        pass\n"                       # 9
        "    def helper(self):\n"              # 10
        "        pass\n"                       # 11
        "def helper():\n"                      # 12
        "    pass\n"                           # 13
    )
    assert ct.function_ranges(source) == {"test_a": (3, 5), "TestB::test_c": (8, 9)}
    assert ct.function_ranges("def (:\n") == {}


def test_junit_cases_build_pytest_node_ids():
    import xml.etree.ElementTree as ET

    root = ET.fromstring(_junit([
        ("tests/test_x.py", "tests.test_x", "test_a[1-b]", "0.5"),
        ("tests/test_x.py", "tests.test_x.TestB", "test_c", "2.25"),
        ("tests/sub/test_y.py", "tests.sub.test_y", "test_d", "0"),
    ]))
    assert ct.junit_cases(root) == {
        "tests/test_x.py::test_a[1-b]": 0.5,
        "tests/test_x.py::TestB::test_c": 2.25,
        "tests/sub/test_y.py::test_d": 0.0,
    }


# --- threshold --------------------------------------------------------------


def test_threshold_prefers_the_flag_then_the_environment_then_the_default():
    env = {ct.SLOW_TEST_ENV: "3.5"}
    assert ct.slow_test_threshold(1.0, env) == 1.0
    assert ct.slow_test_threshold(None, env) == 3.5
    assert ct.slow_test_threshold(None, {}) == ct.SLOW_TEST_SECONDS
    assert ct.slow_test_threshold(None, {ct.SLOW_TEST_ENV: "x"}) == ct.SLOW_TEST_SECONDS


# --- slow_new_tests -----------------------------------------------------------


@pytest.fixture
def stubbed(monkeypatch):
    """git answers a merge base; the change and the base times are set per case."""
    state = {"touched": {}, "base": (None, {}), "base_calls": 0}
    monkeypatch.setattr(ct, "_git", lambda repo, *a, **k: "mb" * 20)
    monkeypatch.setattr(ct, "touched_tests", lambda repo, mb: state["touched"])

    def base(repo, mb, override=None):
        state["base_calls"] += 1
        return state["base"]

    monkeypatch.setattr(ct, "base_test_seconds", base)
    return state


def test_an_added_test_is_judged_on_its_own_time(stubbed, tmp_path):
    stubbed["touched"] = {"tests/test_x.py": {
        "test_slow": "added", "test_fast": "added", "test_sampled_out": "added",
    }}
    junit = _write_junit(tmp_path / "j.xml", [
        ("tests/test_x.py", "tests.test_x", "test_slow[a]", "3.0"),
        ("tests/test_x.py", "tests.test_x", "test_slow[b]", "1.0"),
        ("tests/test_x.py", "tests.test_x", "test_fast", "0.1"),
        ("tests/test_x.py", "tests.test_x", "test_untouched", "9.0"),
    ])
    record = ct.slow_new_tests(tmp_path, junit, "master", 2.0)
    assert record == {
        "threshold_seconds": 2.0, "checked": 3, "base_commit": None,
        "functions": 3, "unseen": ["tests/test_x.py::test_sampled_out"],
        "unseen_cases": None,
        "tests": [{"nodeid": "tests/test_x.py::test_slow[a]", "seconds": 3.0,
                   "change": "added", "base_seconds": None}],
    }
    assert stubbed["base_calls"] == 0, "no edited test was over, so no base lookup"


def test_an_edited_test_is_listed_only_when_it_grew_past_the_threshold(stubbed, tmp_path):
    stubbed["touched"] = {"tests/test_x.py": {
        "test_grew": "modified", "test_was_slow": "modified", "test_new_case": "modified",
    }}
    stubbed["base"] = ("b" * 40, {
        "tests/test_x.py::test_grew": 0.5,
        "tests/test_x.py::test_was_slow": 6.0,
    })
    junit = _write_junit(tmp_path / "j.xml", [
        ("tests/test_x.py", "tests.test_x", "test_grew", "4.0"),
        ("tests/test_x.py", "tests.test_x", "test_was_slow", "7.0"),
        ("tests/test_x.py", "tests.test_x", "test_new_case[z]", "2.5"),
    ])
    record = ct.slow_new_tests(tmp_path, junit, "master", 2.0)
    assert record["base_commit"] == "b" * 40
    assert [(t["nodeid"], t["base_seconds"]) for t in record["tests"]] == [
        ("tests/test_x.py::test_grew", 0.5),
        ("tests/test_x.py::test_new_case[z]", None),
    ]


def test_no_report_is_unknown_and_a_quiet_run_is_an_empty_list(stubbed, tmp_path):
    assert ct.slow_new_tests(tmp_path, None, "master", 2.0) is None
    assert ct.slow_new_tests(tmp_path, tmp_path / "missing.xml", "master", 2.0) is None
    stubbed["touched"] = {"tests/test_x.py": {"test_a": "added"}}
    junit = _write_junit(tmp_path / "j.xml", [("tests/test_x.py", "tests.test_x", "test_a", "0.2")])
    record = ct.slow_new_tests(tmp_path, junit, "master", 2.0)
    assert record["tests"] == [] and record["checked"] == 1
    assert ct.describe_slow_new_tests(record) == []
    assert ct.describe_slow_new_tests(None) == []


def test_the_output_block_names_every_listed_test(stubbed, tmp_path):
    record = {"threshold_seconds": 2.0, "checked": 2, "base_commit": "c" * 40, "tests": [
        {"nodeid": "tests/test_x.py::test_a", "seconds": 5.0, "change": "added", "base_seconds": None},
        {"nodeid": "tests/test_x.py::test_b", "seconds": 4.0, "change": "modified", "base_seconds": 1.0},
    ]}
    lines = ct.describe_slow_new_tests(record)
    assert len(lines) == 3
    assert "tests/test_x.py::test_a" in lines[1] and "tests/test_x.py::test_b" in lines[2]


# --- base_test_seconds ----------------------------------------------------


def test_base_times_come_from_the_nearest_swept_ancestor(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    receipts = tmp_path / "receipts"
    monkeypatch.setattr(ct.sweep, "repo_key", lambda r: "k")
    monkeypatch.setattr(ct, "_git", lambda r, *a, **k: "c1\nc2\nc3\n")
    shards = ct.sweep.shards_dir(repo, receipts)
    shards.mkdir(parents=True)
    for i, t in enumerate(("1.5", "2.5")):
        (shards / f"c2.{i}of2.junit.xml.gz").write_bytes(gzip.compress(
            _junit([("tests/test_x.py", "tests.test_x", f"test_{i}", t)]).encode()))
    whole = ct.sweep.junit_path(repo, "c3", receipts)
    whole.write_bytes(gzip.compress(
        _junit([("tests/test_x.py", "tests.test_x", "test_0", "9")]).encode()))
    assert ct.base_test_seconds(repo, "c1", receipts) == (
        "c2", {"tests/test_x.py::test_0": 1.5, "tests/test_x.py::test_1": 2.5})
    monkeypatch.setattr(ct, "_git", lambda r, *a, **k: "c9\n")
    assert ct.base_test_seconds(repo, "c9", receipts) == (None, {})


# --- touched_tests (real git: its job is reading the diff) ----------------


def _g(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=str(repo), check=True, capture_output=True, text=True,
    ).stdout


def test_touched_tests_reads_added_edited_and_untracked_tests(tmp_path):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_x.py").write_text(
        "import pytest\n"
        "def test_kept():\n    pass\n"
        "@pytest.mark.parametrize('v', [1])\n"
        "def test_param(v):\n    pass\n"
        "def test_body():\n    x = 1\n    y = 2\n",
        encoding="utf-8",
    )
    _g(repo, "init", "-q")
    _g(repo, "add", "-A")
    _g(repo, "commit", "-q", "-m", "base")
    base = _g(repo, "rev-parse", "HEAD").strip()
    (repo / "tests" / "test_x.py").write_text(
        "import pytest\n"
        "def test_kept():\n    pass\n"
        "@pytest.mark.parametrize('v', [1, 2])\n"
        "def test_param(v):\n    pass\n"
        "def test_body():\n    x = 1\n"
        "def test_new():\n    pass\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_fresh.py").write_text("def test_f():\n    pass\n", encoding="utf-8")
    (repo / "helper.py").write_text("def test_not_a_test_module():\n    pass\n", encoding="utf-8")

    assert ct.touched_tests(repo, base) == {
        "tests/test_x.py": {"test_param": "modified", "test_body": "modified",
                            "test_new": "added"},
        "tests/test_fresh.py": {"test_f": "added"},
    }


def test_skipped_cases_and_cases_left_out_of_the_sample_are_unseen(stubbed, tmp_path):
    """claunch-dy7ze review: a skipped case timed nothing, and a sample can
    hold one parametrize case of a function and leave the slow one out."""
    stubbed["touched"] = {"tests/test_x.py": {"test_skipped_new": "added", "test_param": "added"}}
    junit = _write_junit(
        tmp_path / "j.xml",
        [("tests/test_x.py", "tests.test_x", "test_param[0]", "0.1")],
        skipped=[("tests/test_x.py", "tests.test_x", "test_skipped_new", "0")],
    )
    collected = [
        "tests/test_x.py::test_param[0]", "tests/test_x.py::test_param[1]",
        "tests/test_x.py::test_skipped_new", "tests/test_x.py::test_untouched",
    ]
    record = ct.slow_new_tests(tmp_path, junit, "master", 0.2, collected=collected)
    assert record["checked"] == 1 and record["functions"] == 2
    assert record["unseen"] == ["tests/test_x.py::test_skipped_new"]
    assert record["unseen_cases"] == [
        "tests/test_x.py::test_param[1]", "tests/test_x.py::test_skipped_new",
    ]
    assert record["tests"] == []
