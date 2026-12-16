"""The separate browser job and the wait budget it raises (claunch-ry8in).

The landing runs leave the browser harnesses out (``tests/test_test_tiers.py``
pins that); ``tools/browser_job.py`` judges them instead, by green rate over
repeats, with a fixed rule the user chose (decision D3). These tests pin the
rule's table, the receipt, the refusals, and the budget the harnesses read.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "tests" / "web"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bj = _load("browser_job", ROOT / "tools" / "browser_job.py")

P, F, S, M = "passed", "failed", "skipped", "missing"


# -- the rule -----------------------------------------------------------------


@pytest.mark.parametrize("base, tip, verdict", [
    ([P, P, P], [P, P, P], bj.PASS),
    ([P, P, P], [F, F, F], bj.REGRESSION),
    ([P, P, F], [F, F, F], bj.REGRESSION),       # base 2/3 is enough
    ([P, F, F], [F, F, F], bj.UNSTABLE),         # base 1/3 is not
    ([P, P, P], [P, F, F], bj.REGRESSION),       # 3->1: a drop of 2 (decision B)
    ([P, P, P], [F, P, P], bj.UNSTABLE),         # 3->2: a drop of 1, recorded
    ([P, P, F], [P, F, F], bj.UNSTABLE),         # 2->1: a drop of 1
    ([F, F, F], [F, F, F], bj.UNSTABLE),         # red on both: not this branch's
    ([F, F, F], [P, P, P], bj.UNSTABLE),         # pass needs both sides green
    ([P, P, P], [P, P, S], bj.CANNOT_TELL),      # a skip is no measurement
    ([P, M, P], [F, F, F], bj.CANNOT_TELL),      # nor is an unreported run
    ([P, P], [F, F, F], bj.CANNOT_TELL),         # a side short of N runs
    (None, [F, F, F], bj.REGRESSION),            # new at tip, never passed (D6)
    (None, [P, F, F], bj.UNSTABLE),              # new at tip, passed once
    (None, [P, P, P], bj.UNSTABLE),
    (None, [P, S, P], bj.CANNOT_TELL),
])
def test_the_fixed_rule(base, tip, verdict):
    assert bj.judge(base, tip, 3) == verdict


def test_the_regression_floor_is_two_thirds_rounded_up():
    assert [bj.regression_floor(n) for n in (3, 4, 5, 6)] == [2, 3, 4, 4]
    assert bj.judge([P, P, P, F, F], [F] * 5, 5) == bj.UNSTABLE
    assert bj.judge([P, P, P, P, F], [F] * 5, 5) == bj.REGRESSION


@pytest.mark.parametrize("n, base_green, tip_green, verdict", [
    # N = 4, F = 3: the drop must reach 3 as well as the base.
    (4, 4, 1, bj.REGRESSION),
    (4, 4, 2, bj.UNSTABLE),
    (4, 3, 0, bj.REGRESSION),
    (4, 2, 0, bj.UNSTABLE),
    # N = 5, F = 4.
    (5, 5, 1, bj.REGRESSION),
    (5, 5, 2, bj.UNSTABLE),
    (5, 4, 0, bj.REGRESSION),
    (5, 4, 1, bj.UNSTABLE),
    # N = 6, F = 4: a tip at 2 of 6 can still be a regression.
    (6, 6, 2, bj.REGRESSION),
    (6, 6, 3, bj.UNSTABLE),
    (6, 5, 1, bj.REGRESSION),
    (6, 5, 2, bj.UNSTABLE),
])
def test_the_drop_rounds_up_like_the_floor(n, base_green, tip_green, verdict):
    base = [P] * base_green + [F] * (n - base_green)
    tip = [P] * tip_green + [F] * (n - tip_green)
    assert bj.judge(base, tip, n) == verdict


@pytest.mark.parametrize("verdicts, code", [
    ({"a": bj.PASS, "b": bj.UNSTABLE}, bj.EXIT_OK),
    ({"a": bj.PASS, "b": bj.REGRESSION, "c": bj.CANNOT_TELL}, bj.EXIT_REGRESSION),
    ({"a": bj.PASS, "b": bj.CANNOT_TELL}, bj.EXIT_CANNOT_TELL),
    ({}, bj.EXIT_CANNOT_TELL),
])
def test_only_a_regression_blocks(verdicts, code):
    assert bj.overall_exit(verdicts) == code


# -- reading a run ------------------------------------------------------------


def test_outcomes_come_from_the_harness_parameter_ids(tmp_path):
    report = tmp_path / "j.xml"
    report.write_text(
        '<testsuites><testsuite>'
        '<testcase classname="tests.test_web_topology" name="test_browser_harness[a_browser.cjs]"/>'
        '<testcase name="test_browser_harness[b_browser.cjs]"><failure message="x"/></testcase>'
        '<testcase name="test_browser_harness[c_browser.cjs]"><skipped/></testcase>'
        '<testcase name="test_browser_harness[d_browser.cjs]"><error/></testcase>'
        '<testcase name="test_browser_harnesses_strip_the_real_boot_call"/>'
        '</testsuite></testsuites>',
        encoding="utf-8",
    )
    assert bj.outcomes_from_junit(report) == {
        "a_browser.cjs": P, "b_browser.cjs": F, "c_browser.cjs": S, "d_browser.cjs": F,
    }
    assert bj.outcomes_from_junit(tmp_path / "absent.xml") == {}


def test_the_run_command_selects_the_harness_node_and_no_marker_filter(tmp_path):
    cmd = bj.run_command(tmp_path, "bt", tmp_path / "j.xml", 4)
    assert bj.HARNESS_NODE in cmd
    assert "-m" not in cmd and "-k" not in cmd
    assert cmd[:5] == ["uv", "run", "--no-sync", "--project", str(tmp_path)]
    assert cmd[cmd.index("-n") + 1] == "4"
    assert "-n" not in bj.run_command(tmp_path, "bt", tmp_path / "j.xml", 1)


def test_the_run_environment_carries_the_budget_and_node_path(tmp_path):
    env = bj.run_environment({"PYTHONPATH": "x"}, tmp_path, "/nm", 120000)
    assert env["NODE_PATH"] == "/nm"
    assert env[bj.TIMEOUT_ENV] == "120000"
    assert env["PYTHONPATH"].startswith(str(tmp_path / "src"))


def test_the_run_environment_turns_the_gates_re_runs_off(tmp_path):
    """The green rate counts one attempt per repetition (claunch-pti7f)."""
    env = bj.run_environment({bj.RETRIES_ENV: "3"}, tmp_path, "/nm", 120000)
    assert env[bj.RETRIES_ENV] == "0"
    gate = (Path(__file__).resolve().parent / "test_web_topology.py").read_text(encoding="utf-8")
    assert f'RETRIES_ENV = "{bj.RETRIES_ENV}"' in gate, "the gate reads another name"


def test_the_node_path_search_takes_the_first_that_resolves(tmp_path):
    npx = tmp_path / ".npm" / "_npx" / "abc" / "node_modules" / "playwright"
    npx.mkdir(parents=True)
    seen = []

    def check(candidate):
        seen.append(candidate)
        return candidate.endswith("node_modules")

    got = bj.find_node_path(None, {"NODE_PATH": "/given"}, tmp_path, check=check,
                            npm_root=lambda: "/npm-global")
    assert got == str(npx.parent)
    assert seen == ["/given", "/npm-global", str(npx.parent)]
    assert bj.find_node_path("/explicit", {}, tmp_path, check=lambda c: False) is None


# -- main ---------------------------------------------------------------------


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def two_commits(tmp_path):
    repo = tmp_path / "repo"
    (repo / "tests" / "web").mkdir(parents=True)
    _git(repo.parent, "init", "-q", "-b", "master", str(repo))
    for key, value in (("user.email", "t@t"), ("user.name", "t"), ("commit.gpgsign", "false")):
        _git(repo, "config", key, value)
    (repo / "tests" / "web" / "old_browser.cjs").write_text("//\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    (repo / "tests" / "web" / "new_browser.cjs").write_text("//\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "tip")
    return repo, base


class _Grant:
    advisory_n = 2

    def __init__(self):
        self.released = False

    def child_env(self):
        return {}

    def receipt(self):
        return {"class": "targeted"}

    def release(self):
        self.released = True


def _run_main(monkeypatch, repo, base, outcomes, *extra):
    grant = _Grant()
    monkeypatch.setattr(bj.test_window, "acquire", lambda *a, **k: grant)
    monkeypatch.setattr(bj, "find_node_path", lambda *a, **k: "/nm")
    calls = []

    def side(repo_, commit, label, **kwargs):
        calls.append((label, kwargs))
        return {"commit": commit, "runs": outcomes[label], "exit_codes": [0, 0, 0],
                "seconds": 1.0}

    receipts = repo.parent / "receipts"
    code = bj.main(["--repo", str(repo), "--base", base, "--receipts", str(receipts),
                    *extra], side_runner=side)
    found = sorted(receipts.rglob("*.json"))
    body = json.loads(found[0].read_text(encoding="utf-8")) if found else None
    return code, body, calls, grant


def test_a_regression_exits_one_and_files_its_receipt(two_commits, monkeypatch, capsys):
    repo, base = two_commits
    outcomes = {
        "base": [{"old_browser.cjs": P}] * 3,
        "tip": [{"old_browser.cjs": F, "new_browser.cjs": P}] * 3,
    }
    code, body, calls, grant = _run_main(monkeypatch, repo, base, outcomes)
    assert code == bj.EXIT_REGRESSION
    assert grant.released
    assert [label for label, _ in calls] == ["base", "tip"]
    assert all(kw["timeout_ms"] == 120000 and kw["repeats"] == 3 for _, kw in calls)
    assert body["kind"] == "browser_job" and body["verdict"] == bj.REGRESSION
    assert body["harnesses"]["old_browser.cjs"]["verdict"] == bj.REGRESSION
    assert body["harnesses"]["new_browser.cjs"]["base"] is None
    assert body["harnesses"]["new_browser.cjs"]["verdict"] == bj.UNSTABLE
    assert body["timeout_ms"] == 120000 and body["repeats"] == 3
    assert body["tally"] == {"regression": 1, "pass": 0, "unstable": 1, "cannot_tell": 0}
    assert "exit: 1" in capsys.readouterr().out


def test_unstable_harnesses_do_not_block(two_commits, monkeypatch):
    repo, base = two_commits
    outcomes = {
        "base": [{"old_browser.cjs": P}] * 3,
        "tip": [{"old_browser.cjs": P, "new_browser.cjs": P},
                {"old_browser.cjs": F, "new_browser.cjs": P},
                {"old_browser.cjs": P, "new_browser.cjs": P}],
    }
    code, body, _, _ = _run_main(monkeypatch, repo, base, outcomes)
    assert code == bj.EXIT_OK
    assert body["verdict"] == "ok"


def test_a_skipping_side_cannot_tell(two_commits, monkeypatch):
    repo, base = two_commits
    outcomes = {
        "base": [{"old_browser.cjs": S}] * 3,
        "tip": [{"old_browser.cjs": S, "new_browser.cjs": S}] * 3,
    }
    code, body, _, _ = _run_main(monkeypatch, repo, base, outcomes)
    assert code == bj.EXIT_CANNOT_TELL
    assert body["verdict"] == bj.CANNOT_TELL


def test_fewer_than_three_repeats_is_refused(two_commits, monkeypatch):
    repo, base = two_commits
    code, body, calls, _ = _run_main(monkeypatch, repo, base, {}, "--repeats", "2")
    assert code == bj.EXIT_CANNOT_TELL and body is None and calls == []


def test_no_playwright_is_cannot_tell_not_green(two_commits, monkeypatch, capsys):
    repo, base = two_commits
    monkeypatch.setattr(bj, "find_node_path", lambda *a, **k: None)
    called = []
    monkeypatch.setattr(bj.test_window, "acquire", lambda *a, **k: called.append(1))
    code = bj.main(["--repo", str(repo), "--base", base], side_runner=lambda *a, **k: {})
    assert code == bj.EXIT_CANNOT_TELL and called == []
    assert "playwright" in capsys.readouterr().err


# -- the budget the harnesses read --------------------------------------------


def _harnesses():
    return sorted(WEB.glob("*_browser.cjs"))


def test_no_harness_spells_the_wait_budget_as_a_literal():
    """Every budget goes through ``harness_timeout.cjs``, or the job's 120 s misses it.

    The one surviving ``15000`` is app.js's own poll interval, intercepted in
    the page by ``operator_fab_browser.cjs``; it is not a wait budget.
    """
    left = []
    for path in _harnesses():
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "15000" in line and "ms === 15000" not in line:
                left.append(f"{path.name}:{n}: {line.strip()}")
    assert not left, "\n".join(left)


def test_every_harness_using_the_budget_imports_it():
    for path in _harnesses():
        text = path.read_text(encoding="utf-8")
        if "HARNESS_TIMEOUT" in text:
            assert re.search(
                r"""const \{ HARNESS_TIMEOUT(?:, atLeast)?(?:, budgeted)? \} = require\(["']\./harness_timeout\.cjs["']\);""",
                text,
            ), path.name


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("value, expected", [
    (None, 15000), ("120000", 120000), ("abc", 15000), ("0", 15000), ("-5", 15000),
])
def test_the_budget_module_reads_the_environment(value, expected, monkeypatch):
    env = {k: v for k, v in __import__("os").environ.items() if k != bj.TIMEOUT_ENV}
    if value is not None:
        env[bj.TIMEOUT_ENV] = value
    done = subprocess.run(
        ["node", "-e", f"console.log(require({str(WEB / 'harness_timeout.cjs')!r}).HARNESS_TIMEOUT)"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert done.returncode == 0, done.stderr
    assert int(done.stdout.strip()) == expected


def test_the_harness_process_timeout_scales_with_the_budget():
    topo = _load("test_web_topology_for_timeout", ROOT / "tests" / "test_web_topology.py")
    assert topo.harness_process_timeout({}) == 60
    assert topo.harness_process_timeout({bj.TIMEOUT_ENV: "15000"}) == 60
    assert topo.harness_process_timeout({bj.TIMEOUT_ENV: "120000"}) == 480
    assert topo.harness_process_timeout({bj.TIMEOUT_ENV: "5000"}) == 60
    assert topo.harness_process_timeout({bj.TIMEOUT_ENV: "x"}) == 60


# -- subsets --------------------------------------------------------------------


def test_only_names_single_harness_nodes(tmp_path):
    cmd = bj.run_command(tmp_path, "bt", tmp_path / "j.xml", 1, ["a_browser.cjs"])
    assert f"{bj.HARNESS_NODE}[a_browser.cjs]" in cmd
    assert bj.HARNESS_NODE not in cmd


def test_a_subset_judges_only_its_harnesses_and_files_apart(two_commits, monkeypatch):
    repo, base = two_commits
    outcomes = {"base": [{"old_browser.cjs": P}] * 3, "tip": [{"old_browser.cjs": P}] * 3}
    code, body, calls, _ = _run_main(monkeypatch, repo, base, outcomes,
                                     "--only", "old_browser.cjs")
    assert code == bj.EXIT_OK
    assert list(body["harnesses"]) == ["old_browser.cjs"]
    assert body["only"] == ["old_browser.cjs"]
    assert all(kw["only"] == ("old_browser.cjs",) for _, kw in calls)
    receipts = sorted((repo.parent / "receipts").rglob("*.json"))
    assert receipts[0].name.endswith("-subset.json")


def test_an_unknown_subset_name_is_refused(two_commits, monkeypatch):
    repo, base = two_commits
    code, body, calls, _ = _run_main(monkeypatch, repo, base, {}, "--only", "nope.cjs")
    assert code == bj.EXIT_CANNOT_TELL and body is None and calls == []


def test_a_subset_absent_at_base_runs_nothing_there(two_commits, monkeypatch):
    """``--only new`` must not turn into "every harness" on a base without it."""
    repo, base = two_commits
    ran = []
    monkeypatch.setattr(bj.subprocess, "run", lambda cmd, **kw: ran.append(cmd) or
                        SimpleNamespace(returncode=0, stdout=""))
    monkeypatch.setattr(bj.changed_tests.pytest_basetemp, "ensure", lambda *a: None)
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(repo.parent / "scratch"))
    # no worktree made (worktree.create runs git through the patched subprocess)
    empty = repo.parent / "base-checkout"  # the base: no harness of the subset
    empty.mkdir()
    monkeypatch.setattr(bj.changed_tests, "_add_temp_worktree", lambda *a: (empty, ""))
    monkeypatch.setattr(bj.changed_tests, "_drop_base_worktree", lambda *a: [])
    out = bj.run_side(repo, base, "base", repeats=3, timeout_ms=1, node_path="/nm", workers=1,
               base_env={}, only=("new_browser.cjs",))
    assert ran == [] and out["runs"] == []


# -- budgets and tip-only ---------------------------------------------------------


def test_a_base_without_the_budget_module_is_flagged_incomparable(two_commits, monkeypatch,
                                                                  capsys):
    """Neither fixture commit has harness_timeout.cjs: base waits the literal 15000."""
    repo, base = two_commits
    outcomes = {"base": [{"old_browser.cjs": P}] * 3,
                "tip": [{"old_browser.cjs": P, "new_browser.cjs": P}] * 3}
    code, body, _, _ = _run_main(monkeypatch, repo, base, outcomes)
    assert body["budgets_ms"]["base"] == bj.LITERAL_BUDGET_MS
    assert body["comparable"] is False
    assert body["tip_all_green"] == 2
    captured = capsys.readouterr()
    assert "budgets differ: base 15000 ms, tip 120000 ms" in captured.out
    assert "tip at 120000 ms: 2/2" in captured.out


def test_a_base_with_the_budget_module_is_comparable(two_commits, monkeypatch):
    repo, _ = two_commits
    (repo / "tests" / "web" / "harness_timeout.cjs").write_text("//\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "budget")
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    (repo / "tests" / "web" / "old_browser.cjs").write_text("// v2\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "tip2")
    outcomes = {"base": [{"old_browser.cjs": P, "new_browser.cjs": P}] * 3,
                "tip": [{"old_browser.cjs": P, "new_browser.cjs": P}] * 3}
    code, body, _, _ = _run_main(monkeypatch, repo, base, outcomes)
    assert body["comparable"] is True
    assert body["budgets_ms"] == {"base": 120000, "tip": 120000}
    assert code == bj.EXIT_OK and body["tally"]["pass"] == 2


def test_tip_only_runs_one_side_and_gives_no_regression(two_commits, monkeypatch):
    repo, base = two_commits
    outcomes = {"tip": [{"old_browser.cjs": F, "new_browser.cjs": P}] * 3}
    code, body, calls, _ = _run_main(monkeypatch, repo, base, outcomes, "--tip-only")
    assert [label for label, _ in calls] == ["tip"]
    assert code == bj.EXIT_OK
    assert {r["verdict"] for r in body["harnesses"].values()} == {bj.TIP_ONLY}
    assert body["harnesses"]["old_browser.cjs"]["tip_green"] == 0
    assert body["tip_only"] is True and body["comparable"] is True
    assert body["tip_all_green"] == 1


def test_tip_only_still_cannot_tell_through_a_skip(two_commits, monkeypatch):
    repo, base = two_commits
    outcomes = {"tip": [{"old_browser.cjs": S, "new_browser.cjs": P}] * 3}
    code, body, _, _ = _run_main(monkeypatch, repo, base, outcomes, "--tip-only")
    assert code == bj.EXIT_CANNOT_TELL


# -- failure kinds ----------------------------------------------------------------


def test_failures_are_read_and_classified(tmp_path):
    report = tmp_path / "j.xml"
    report.write_text(
        '<testsuites><testsuite>'
        '<testcase name="test_browser_harness[a_browser.cjs]"><failure message="AssertionError: 1">'
        'node said\npage.waitForFunction: Timeout 120000ms exceeded.\n at load</failure></testcase>'
        '<testcase name="test_browser_harness[b_browser.cjs]"><failure message="assert 1 == 0">'
        'AssertionError [ERR_ASSERTION]: card missing</failure></testcase>'
        '<testcase name="test_browser_harness[c_browser.cjs]"/>'
        '</testsuite></testsuites>',
        encoding="utf-8",
    )
    got = bj.failures_from_junit(report)
    assert set(got) == {"a_browser.cjs", "b_browser.cjs"}
    assert "Timeout 120000ms" in got["a_browser.cjs"]
    assert bj.failure_kind(got["a_browser.cjs"]) == "timeout"
    assert bj.failure_kind(got["b_browser.cjs"]) == "other"


def test_the_receipt_carries_tip_failure_kinds(two_commits, monkeypatch):
    repo, base = two_commits
    grant = _Grant()
    monkeypatch.setattr(bj.test_window, "acquire", lambda *a, **k: grant)
    monkeypatch.setattr(bj, "find_node_path", lambda *a, **k: "/nm")

    def side(repo_, commit, label, **kwargs):
        runs = [{"old_browser.cjs": F, "new_browser.cjs": P}] * 3
        fails = [{"old_browser.cjs": "page.waitForFunction: Timeout 120000ms exceeded."}] * 3
        return {"commit": commit, "runs": runs, "failures": fails,
                "exit_codes": [1, 1, 1], "seconds": 1.0}

    receipts = repo.parent / "receipts"
    bj.main(["--repo", str(repo), "--base", base, "--receipts", str(receipts), "--tip-only"],
            side_runner=side)
    (path,) = sorted(receipts.rglob("*.json"))
    body = json.loads(path.read_text(encoding="utf-8"))
    row = body["harnesses"]["old_browser.cjs"]
    assert row["tip_failure_kinds"] == ["timeout"]
    assert len(row["tip_failures"]) == 3
    assert body["harnesses"]["new_browser.cjs"]["tip_failure_kinds"] == []


# -- base failure evidence (claunch-67h3a) -------------------------------------

#: A Playwright timeout as the gate writes it: the Timeout line first, the
#: locator it was waiting on further down the call log.
PLAYWRIGHT_TIMEOUT = (
    '<testcase name="test_browser_harness[mega_browser.cjs]">'
    '<failure message="AssertionError: page.textContent: Timeout 120000ms exceeded.">'
    "node tests/web/mega_browser.cjs exited 1\n"
    "page.textContent: Timeout 120000ms exceeded.\n"
    "Call log:\n"
    "  - waiting for locator('#mt-thread .mt-new-loading')\n"
    "    at /repo/tests/web/mega_browser.cjs:205:20\n"
    "</failure></testcase>"
)


def _report(tmp_path, *cases):
    report = tmp_path / "j.xml"
    report.write_text("<testsuites><testsuite>" + "".join(cases)
                      + "</testsuite></testsuites>", encoding="utf-8")
    return report


def test_a_failure_line_keeps_the_locator_it_waited_on(tmp_path):
    got = bj.failures_from_junit(_report(tmp_path, PLAYWRIGHT_TIMEOUT))
    line = got["mega_browser.cjs"]
    assert "Timeout 120000ms" in line
    assert "waiting for locator('#mt-thread .mt-new-loading')" in line
    # The timeout stays first: the kind is still read off the line.
    assert bj.failure_kind(line) == "timeout"


def test_a_failure_excerpt_survives_the_report_and_is_capped(tmp_path):
    many = "".join(f"  frame {i}\n" for i in range(200))
    long_case = (
        '<testcase name="test_browser_harness[long_browser.cjs]">'
        f'<failure message="AssertionError: 1 !== 0">{many}</failure></testcase>')
    got = bj.failure_details_from_junit(_report(tmp_path, PLAYWRIGHT_TIMEOUT, long_case))
    mega = got["mega_browser.cjs"]
    assert "waiting for locator('#mt-thread .mt-new-loading')" in mega
    assert "mega_browser.cjs:205" in mega
    cut = got["long_browser.cjs"]
    assert len(cut) <= bj.FAILURE_EXCERPT_CHARS
    assert cut.startswith("AssertionError: 1 !== 0")
    assert "more line(s)]" in cut
    assert bj.failure_details_from_junit(tmp_path / "absent.xml") == {}


def test_a_failure_excerpt_is_cut_at_its_character_cap(tmp_path):
    """Fewer lines than FAILURE_EXCERPT_LINES and more characters than
    FAILURE_EXCERPT_CHARS: the character cap is the one that cuts
    (claunch-pfmy8; 200 lines are cut by the line cap first)."""
    lines = "".join(f"  frame {i} {'x' * 300}\n" for i in range(10))
    case = ('<testcase name="test_browser_harness[wide_browser.cjs]">'
            f'<failure message="AssertionError: 1 !== 0">{lines}</failure></testcase>')
    cut = bj.failure_details_from_junit(_report(tmp_path, case))["wide_browser.cjs"]
    assert len(cut) == bj.FAILURE_EXCERPT_CHARS
    assert cut.endswith(bj.TRUNCATED_MARK)
    assert "more line(s)]" not in cut


def test_a_long_failure_line_is_marked_as_cut():
    line = bj.failure_line(["Error: " + "x" * 1000])
    assert len(line) == bj.FAILURE_LINE_CHARS and line.endswith(bj.TRUNCATED_MARK)


def test_the_receipt_carries_base_failures_in_the_tips_shape(two_commits, monkeypatch):
    repo, base = two_commits
    grant = _Grant()
    monkeypatch.setattr(bj.test_window, "acquire", lambda *a, **k: grant)
    monkeypatch.setattr(bj, "find_node_path", lambda *a, **k: "/nm")
    timeout = "page.textContent: Timeout 120000ms exceeded. | waiting for locator('#x')"

    def side(repo_, commit, label, **kwargs):
        if label == "base":
            runs = [{"old_browser.cjs": F}, {"old_browser.cjs": P}, {"old_browser.cjs": P}]
            fails = [{"old_browser.cjs": timeout}, {}, {}]
            details = [{"old_browser.cjs": timeout + "\n  at base:1"}, {}, {}]
        else:
            runs = [{"old_browser.cjs": P, "new_browser.cjs": P}] * 3
            fails = [{}] * 3
            details = [{}] * 3
        return {"commit": commit, "runs": runs, "failures": fails,
                "failure_details": details, "exit_codes": [0, 0, 0], "seconds": 1.0}

    receipts = repo.parent / "receipts"
    bj.main(["--repo", str(repo), "--base", base, "--receipts", str(receipts)],
            side_runner=side)
    (path,) = sorted(receipts.rglob("*.json"))
    rows = json.loads(path.read_text(encoding="utf-8"))["harnesses"]
    old = rows["old_browser.cjs"]
    assert old["base_failures"] == [timeout, None, None]
    assert old["base_failure_kinds"] == ["timeout"]
    assert old["base_failure_details"][0].endswith("at base:1")
    assert old["tip_failures"] == [None, None, None]
    # The harness the base does not declare has no base side at all.
    new = rows["new_browser.cjs"]
    assert new["base"] is None and new["base_failures"] is None
    assert new["base_failure_kinds"] is None and new["base_failure_details"] is None


def test_old_receipts_are_still_read_next_to_new_ones(two_commits, monkeypatch, tmp_path):
    """A receipt from before claunch-67h3a has no failure_details and no base_*
    keys. The post-landing comparison reads the receipts of ancestors, and the
    daemon's notice reads whichever receipt the job filed: both shapes must read."""
    from claude_launcher.daemon.delayed_sweep import Clock

    repo, _ = two_commits
    receipts = repo.parent / "receipts"
    old_tip = _head(repo)
    old = bj.post_receipt_path(repo, old_tip, receipts)
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text(json.dumps({          # the shape run_post_landing wrote before
        "kind": bj.POST_KIND, "verdict": bj.POST_BASELINE, "tip": old_tip,
        "harnesses": {"old_browser.cjs": P, "new_browser.cjs": P},
        "failures": {}, "failure_kinds": {}, "regressed": [],
        "finished_at": "2026-11-01T00:00:00+00:00"}), encoding="utf-8")
    _advance(repo)
    assert bj.previous_post_outcomes(repo, _head(repo), receipts)["old_browser.cjs"][
        "outcome"] == P

    # A side runner of the old shape (no failure_details) still files a receipt.
    code, body, *_ = _post(monkeypatch, repo, {"old_browser.cjs": F, "new_browser.cjs": P})
    assert code == bj.EXIT_REGRESSION and body["regressed"] == ["old_browser.cjs"]
    assert body["previous"]["old_browser.cjs"]["tip"] == old_tip
    assert body["failure_details"] == {"old_browser.cjs": None}

    for path in (old, bj.post_receipt_path(repo, body["tip"], receipts)):
        notice = Clock.browser_notice({"id": "j1", "repo": str(repo), "sha": "abc",
                                       "browser_receipt": str(path)})
        assert "browser regressed" in notice and f"receipt: {path}" in notice
    assert "old_browser.cjs (passed on " in Clock.browser_notice(
        {"id": "j1", "repo": str(repo), "sha": "abc",
         "browser_receipt": str(bj.post_receipt_path(repo, body["tip"], receipts))})

    # The verdict rule reads only the outcome lists, in either shape.
    assert bj.judge([P, P, P], [F, F, F], 3) == bj.REGRESSION


def test_each_run_lands_on_disk_before_the_job_ends(two_commits, monkeypatch):
    """A job stopped after run 1 must leave run 1 behind (the first real run did not)."""
    repo, base = two_commits
    grant = _Grant()
    monkeypatch.setattr(bj.test_window, "acquire", lambda *a, **k: grant)
    monkeypatch.setattr(bj, "find_node_path", lambda *a, **k: "/nm")
    receipts = repo.parent / "receipts"

    def side(repo_, commit, label, on_run=None, **kwargs):
        on_run(label, {"commit": commit, "runs": [{"old_browser.cjs": F}],
                       "failures": [{}], "exit_codes": [1]})
        raise SystemExit(143)             # stopped between run 1 and run 2

    with pytest.raises(SystemExit):
        bj.main(["--repo", str(repo), "--base", base, "--receipts", str(receipts),
                 "--tip-only"], side_runner=side)
    assert grant.released
    (path,) = sorted(receipts.rglob("*.partial.json"))
    body = json.loads(path.read_text(encoding="utf-8"))
    assert body["sides"]["tip"]["runs"] == [{"old_browser.cjs": F}]


def test_a_finished_job_removes_its_partial_file(two_commits, monkeypatch):
    repo, base = two_commits
    outcomes = {"tip": [{"old_browser.cjs": P, "new_browser.cjs": P}] * 3}
    grant = _Grant()
    monkeypatch.setattr(bj.test_window, "acquire", lambda *a, **k: grant)
    monkeypatch.setattr(bj, "find_node_path", lambda *a, **k: "/nm")
    receipts = repo.parent / "receipts"

    def side(repo_, commit, label, on_run=None, **kwargs):
        on_run(label, {"commit": commit, "runs": outcomes[label][:1], "failures": [],
                       "exit_codes": [0]})
        return {"commit": commit, "runs": outcomes[label], "exit_codes": [0, 0, 0],
                "seconds": 1.0}

    assert bj.main(["--repo", str(repo), "--base", base, "--receipts", str(receipts),
                    "--tip-only"], side_runner=side) == bj.EXIT_OK
    assert not list(receipts.rglob("*.partial.json"))
    assert len(list(receipts.rglob("*.json"))) == 1


# -- the receipt key is the tip's tree (claunch-ry8in.3) ----------------------


def _tree(repo, rev):
    return subprocess.run(["git", "-C", str(repo), "rev-parse", f"{rev}^{{tree}}"],
                          capture_output=True, text=True).stdout.strip()


def test_the_receipt_is_keyed_by_the_tip_tree_and_records_both_commits(
        two_commits, monkeypatch):
    repo, base = two_commits
    outcomes = {"base": [{"old_browser.cjs": P}] * 3,
                "tip": [{"old_browser.cjs": P, "new_browser.cjs": P}] * 3}
    code, body, _, _ = _run_main(monkeypatch, repo, base, outcomes)
    (path,) = sorted((repo.parent / "receipts").rglob("*.json"))
    tip = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                         capture_output=True, text=True).stdout.strip()
    assert path.name == f"tree-{_tree(repo, 'HEAD')}.json"
    assert body["key"] == "tree" and body["tree"] == _tree(repo, "HEAD")
    assert body["tip"] == tip and body["base"] == base
    assert body["base_tree"] == _tree(repo, base)
    found = bj.find_receipt(repo, tip, repo.parent / "receipts")
    assert found is not None and found[0] == path and found[2] == "tree"


def test_a_tip_only_receipt_is_filed_apart_and_never_found(two_commits, monkeypatch):
    repo, base = two_commits
    outcomes = {"tip": [{"old_browser.cjs": P, "new_browser.cjs": P}] * 3}
    _run_main(monkeypatch, repo, base, outcomes, "--tip-only")
    (path,) = sorted((repo.parent / "receipts").rglob("*.json"))
    assert path.name.endswith("-tiponly.json")
    assert bj.find_receipt(repo, "HEAD", repo.parent / "receipts") is None


def test_an_old_commit_keyed_receipt_is_read_not_written(two_commits, monkeypatch):
    repo, base = two_commits
    receipts = repo.parent / "receipts"
    tip = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                         capture_output=True, text=True).stdout.strip()
    old = bj.receipts_root(repo, receipts) / f"{base[:12]}-{tip[:12]}.json"
    old.parent.mkdir(parents=True)
    old.write_text(json.dumps({"kind": "browser_job", "verdict": "ok", "tip": tip,
                               "base": base, "only": [], "tip_only": False}),
                   encoding="utf-8")
    found = bj.find_receipt(repo, tip, receipts)
    assert found is not None and found[0] == old and found[2] == "commit"
    # a commit-keyed file whose recorded tip is another commit does not answer
    old.write_text(json.dumps({"kind": "browser_job", "verdict": "ok", "tip": base,
                               "base": base, "only": [], "tip_only": False}),
                   encoding="utf-8")
    assert bj.find_receipt(repo, tip, receipts) is None


def test_a_cannot_tell_harness_carries_its_reason(two_commits, monkeypatch):
    repo, base = two_commits
    outcomes = {"base": [{"old_browser.cjs": P}] * 3,
                "tip": [{"old_browser.cjs": S, "new_browser.cjs": P}] * 3}
    code, body, _, _ = _run_main(monkeypatch, repo, base, outcomes)
    assert code == bj.EXIT_CANNOT_TELL
    assert body["cannot_tell"] == {"old_browser.cjs": "tip skipped 3/3"}
    assert body["harnesses"]["old_browser.cjs"]["cannot_tell"] == "tip skipped 3/3"


@pytest.mark.parametrize("base, tip, reason", [
    ([P, P], [P, P, P], "base ran 2 of 3"),
    ([P, P, P], [P, M, P], "tip missing 1/3"),
    (None, [S, S, P], "tip skipped 2/3"),
    ([P, P, P], [P, P, P], ""),
])
def test_the_cannot_tell_reason(base, tip, reason):
    assert bj.cannot_tell_reason(base, tip, 3) == reason


def test_the_job_takes_a_targeted_window_two_wide(two_commits, monkeypatch):
    repo, base = two_commits
    asked = []
    grant = _Grant()

    def acquire(cls, **kw):
        asked.append((cls, kw.get("workers")))
        return grant

    monkeypatch.setattr(bj.test_window, "acquire", acquire)
    monkeypatch.setattr(bj, "find_node_path", lambda *a, **k: "/nm")
    outcomes = {"base": [{"old_browser.cjs": P}] * 3,
                "tip": [{"old_browser.cjs": P, "new_browser.cjs": P}] * 3}
    bj.main(["--repo", str(repo), "--base", base, "--receipts", str(repo.parent / "r")],
            side_runner=lambda r, c, label, **k: {"commit": c, "runs": outcomes[label],
                                                   "exit_codes": [0] * 3, "seconds": 1.0})
    assert asked == [(bj.test_window.TARGETED, 2)]


# -- quarantine (claunch-s2vtp) -----------------------------------------------


def _quarantine_file(names):
    return json.dumps({"harnesses": {n: {"issue": "claunch-x1", "evidence": "receipt"}
                                     for n in names}})


@pytest.fixture
def quarantine_commits(tmp_path):
    """A base and a tip with harnesses ``old`` and ``keep``; each side's
    quarantine list is written by the test through the returned ``make``."""
    def make(base_list, tip_list):
        repo = tmp_path / "repo"
        web = repo / "tests" / "web"
        web.mkdir(parents=True)
        _git(repo.parent, "init", "-q", "-b", "master", str(repo))
        for key, value in (("user.email", "t@t"), ("user.name", "t"),
                           ("commit.gpgsign", "false")):
            _git(repo, "config", key, value)
        for name in ("old_browser.cjs", "keep_browser.cjs"):
            (web / name).write_text("//\n", encoding="utf-8")
        if base_list is not None:
            (web / "browser_quarantine.json").write_text(
                base_list if isinstance(base_list, str) else _quarantine_file(base_list),
                encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "base")
        base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        (web / "browser_quarantine.json").write_text(
            tip_list if isinstance(tip_list, str) else _quarantine_file(tip_list),
            encoding="utf-8")
        (web / "keep_browser.cjs").write_text("// tip\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "tip")
        return repo, base
    return make


def test_the_quarantine_split_excludes_only_what_both_sides_list():
    excluded, added, removed = bj.quarantine_split(
        ["a", "b", "gone"], ["b", "c"], ["a", "b", "c", "d"])
    assert excluded == ["b"]
    assert added == ["c"]
    assert removed == ["a"]


def test_a_harness_both_sides_quarantine_is_not_judged(quarantine_commits, monkeypatch):
    repo, base = quarantine_commits(["old_browser.cjs"], ["old_browser.cjs"])
    outcomes = {"base": [{"old_browser.cjs": P, "keep_browser.cjs": P}] * 3,
                "tip": [{"old_browser.cjs": F, "keep_browser.cjs": P}] * 3}
    code, body, calls, _ = _run_main(monkeypatch, repo, base, outcomes)
    assert code == bj.EXIT_OK
    assert list(body["harnesses"]) == ["keep_browser.cjs"]
    assert body["quarantine_excluded"] == ["old_browser.cjs"]
    assert body["quarantine_added"] == [] and body["quarantine_removed"] == []
    # The rest run by name, and the receipt is still the landing one.
    assert all(kw["only"] == ("keep_browser.cjs",) for _, kw in calls)
    assert body["only"] == [] and body["quarantine_run"] is False
    assert bj.find_receipt(repo, "HEAD", repo.parent / "receipts") is not None


def test_a_harness_the_tip_quarantines_is_still_judged(quarantine_commits, monkeypatch):
    """Breaking a harness and quarantining it in the same change does not
    land past the regression: the base list does not have it."""
    repo, base = quarantine_commits([], ["old_browser.cjs"])
    outcomes = {"base": [{"old_browser.cjs": P, "keep_browser.cjs": P}] * 3,
                "tip": [{"old_browser.cjs": F, "keep_browser.cjs": P}] * 3}
    code, body, calls, _ = _run_main(monkeypatch, repo, base, outcomes)
    assert code == bj.EXIT_REGRESSION
    assert body["harnesses"]["old_browser.cjs"]["verdict"] == bj.REGRESSION
    assert body["quarantine_added"] == ["old_browser.cjs"]
    assert body["quarantine_excluded"] == []
    assert all(kw["only"] == () for _, kw in calls)


def test_a_base_without_the_list_quarantines_nothing(quarantine_commits, monkeypatch):
    repo, base = quarantine_commits(None, ["old_browser.cjs"])
    outcomes = {"base": [{"old_browser.cjs": P, "keep_browser.cjs": P}] * 3,
                "tip": [{"old_browser.cjs": F, "keep_browser.cjs": P}] * 3}
    code, body, _, _ = _run_main(monkeypatch, repo, base, outcomes)
    assert code == bj.EXIT_REGRESSION
    assert body["quarantine_added"] == ["old_browser.cjs"]


def test_a_harness_the_tip_releases_is_judged(quarantine_commits, monkeypatch):
    repo, base = quarantine_commits(["old_browser.cjs"], [])
    outcomes = {"base": [{"old_browser.cjs": F, "keep_browser.cjs": P}] * 3,
                "tip": [{"old_browser.cjs": P, "keep_browser.cjs": P}] * 3}
    code, body, _, _ = _run_main(monkeypatch, repo, base, outcomes)
    assert code == bj.EXIT_OK
    assert "old_browser.cjs" in body["harnesses"]
    assert body["quarantine_removed"] == ["old_browser.cjs"]


def test_a_list_that_does_not_parse_quarantines_nothing(quarantine_commits, monkeypatch,
                                                        capsys):
    repo, base = quarantine_commits("{not json", "{not json")
    outcomes = {"base": [{"old_browser.cjs": P, "keep_browser.cjs": P}] * 3,
                "tip": [{"old_browser.cjs": F, "keep_browser.cjs": P}] * 3}
    code, body, _, _ = _run_main(monkeypatch, repo, base, outcomes)
    assert code == bj.EXIT_REGRESSION
    assert body["quarantine_excluded"] == []
    assert "does not parse" in capsys.readouterr().err


def test_the_quarantine_mode_runs_the_listed_harnesses_tip_only(quarantine_commits,
                                                                 monkeypatch):
    repo, base = quarantine_commits(["old_browser.cjs"], ["old_browser.cjs"])
    outcomes = {"tip": [{"old_browser.cjs": F}] * 3}
    code, body, calls, _ = _run_main(monkeypatch, repo, base, outcomes, "--quarantine")
    assert code == bj.EXIT_OK
    assert [label for label, _ in calls] == ["tip"]
    assert calls[0][1]["only"] == ("old_browser.cjs",)
    assert list(body["harnesses"]) == ["old_browser.cjs"]
    assert body["harnesses"]["old_browser.cjs"]["verdict"] == bj.TIP_ONLY
    assert body["quarantine_run"] is True and body["tip_only"] is True
    (path,) = sorted((repo.parent / "receipts").rglob("*.json"))
    assert path.name.endswith("-quarantine.json")
    assert bj.find_receipt(repo, "HEAD", repo.parent / "receipts") is None


def test_the_quarantine_mode_with_an_empty_list_runs_nothing(quarantine_commits,
                                                             monkeypatch):
    repo, base = quarantine_commits([], [])
    code, body, calls, _ = _run_main(monkeypatch, repo, base, {}, "--quarantine")
    assert code == bj.EXIT_OK and body is None and calls == []


@pytest.mark.parametrize("extra", [("--only", "old_browser.cjs"), ("--tip-only",)])
def test_the_quarantine_mode_refuses_other_selections(quarantine_commits, monkeypatch,
                                                      extra):
    repo, base = quarantine_commits(["old_browser.cjs"], ["old_browser.cjs"])
    code, body, calls, _ = _run_main(monkeypatch, repo, base, {}, "--quarantine", *extra)
    assert code == bj.EXIT_CANNOT_TELL and body is None and calls == []


def test_the_repository_quarantine_list_is_read_by_the_job():
    """The file the job reads is the one test_web_topology pins."""
    path = Path(__file__).resolve().parents[1] / bj.QUARANTINE_FILE
    assert path.is_file()
    assert isinstance(json.loads(path.read_text(encoding="utf-8"))["harnesses"], dict)


# -- post-landing (claunch-rq1x6) -----------------------------------------------


def _head(repo):
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()


#: What the recheck of a pass-to-fail candidate sees by default: the tip it
#: last passed on passes every rerun, this tip fails every rerun -- confirmed.
CONFIRMS = {"previous": P, "recheck": F}


def _post(monkeypatch, repo, run, *extra, timed_out=False, tip="HEAD", fell_back=None,
          recheck=None, window=None, timeout_skips=None):
    """One ``--post-landing`` run. ``recheck`` maps a rerun label
    (``previous`` / ``recheck``) to the outcome of every rerun, a list of
    per-run outcomes, or an exception to raise; unset labels use
    :data:`CONFIRMS`. ``window`` is what the window status reads return
    (default: unreadable, so nothing waits)."""
    grant = _Grant()
    asked = []
    monkeypatch.setattr(bj, "window_status", window or (lambda: None))

    def acquire(cls, **kw):
        asked.append((cls, kw))
        return grant

    monkeypatch.setattr(bj.test_window, "acquire", acquire)
    monkeypatch.setattr(bj, "find_node_path", lambda *a, **k: "/nm")
    calls = []
    answers = {**CONFIRMS, **(recheck or {})}

    def side(repo_, commit, label, **kwargs):
        calls.append((label, {**kwargs, "commit": commit}))
        if label == "tip":
            return {"commit": commit, "runs": [run], "failures": [{}], "exit_codes": [0],
                    "seconds": 1.0, "timed_out": timed_out,
                    "connect_failures": [fell_back],
                    "timeout_skips": [sorted(timeout_skips or [])]}
        answer = answers[label]
        if isinstance(answer, Exception):
            raise answer
        outcomes = answer if isinstance(answer, list) else [answer] * kwargs["repeats"]
        (harness,) = kwargs["only"]
        return {"commit": commit, "runs": [{harness: o} for o in outcomes],
                "failures": [{} for _ in outcomes], "exit_codes": [0] * len(outcomes),
                "seconds": 1.0, "timed_out": len(outcomes) < kwargs["repeats"]}

    receipts = repo.parent / "receipts"
    code = bj.main(["--repo", str(repo), "--tip", tip, "--post-landing",
                    "--receipts", str(receipts), *extra], side_runner=side)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", tip],
                         capture_output=True, text=True).stdout.strip()
    path = bj.post_receipt_path(repo, sha, receipts)
    body = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    return code, body, calls, asked, grant


def _advance(repo):
    (repo / "README").write_text(_head(repo), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "next")


def test_the_first_post_landing_run_is_a_baseline(two_commits, monkeypatch):
    repo, _ = two_commits
    code, body, calls, asked, grant = _post(
        monkeypatch, repo, {"old_browser.cjs": P, "new_browser.cjs": F}, "--priority", "-1")
    assert code == bj.EXIT_OK and grant.released
    assert body["kind"] == bj.POST_KIND and body["verdict"] == bj.POST_BASELINE
    assert body["previous"] is None and body["regressed"] == []
    # One run of each harness, no base side, the wall-clock cap handed down.
    assert [label for label, _ in calls] == ["tip"]
    assert calls[0][1]["repeats"] == 1 and calls[0][1]["budget_s"] == bj.DEFAULT_BUDGET_S
    assert asked[0][1]["priority"] == -1


def test_a_harness_that_passed_last_time_and_fails_now_regressed(two_commits, monkeypatch,
                                                                    capsys):
    repo, _ = two_commits
    _post(monkeypatch, repo, {"old_browser.cjs": P, "new_browser.cjs": F})
    _advance(repo)
    code, body, *_ = _post(monkeypatch, repo, {"old_browser.cjs": F, "new_browser.cjs": F})
    assert code == bj.EXIT_REGRESSION
    assert body["verdict"] == bj.POST_REGRESSED
    # new_browser.cjs failed both times: not a regression.
    assert body["regressed"] == ["old_browser.cjs"]
    assert body["previous"]["old_browser.cjs"]["outcome"] == P
    assert body["previous"]["old_browser.cjs"]["tip"] != body["tip"]
    assert "regressed   old_browser.cjs" in capsys.readouterr().out


def test_a_run_that_measured_nothing_is_not_the_baseline(two_commits, monkeypatch):
    """The review of claunch-rq1x6: pass, then a run that measured nothing
    (cannot tell), then a fail -- the fail is compared with the pass."""
    repo, _ = two_commits
    _post(monkeypatch, repo, {"old_browser.cjs": P, "new_browser.cjs": P})
    _advance(repo)
    code, body, *_ = _post(monkeypatch, repo, {})
    assert code == bj.EXIT_CANNOT_TELL and body["verdict"] == bj.CANNOT_TELL
    _advance(repo)
    code, body, *_ = _post(monkeypatch, repo, {"old_browser.cjs": F, "new_browser.cjs": F})
    assert code == bj.EXIT_REGRESSION
    assert body["regressed"] == ["new_browser.cjs", "old_browser.cjs"]


def test_a_harness_the_budget_cut_off_keeps_its_earlier_measurement(two_commits, monkeypatch):
    """A harness left ``missing`` by a budget stop is compared, next time, with
    its last measured outcome; the harness that ran is compared with that run."""
    repo, _ = two_commits
    _post(monkeypatch, repo, {"old_browser.cjs": P, "new_browser.cjs": P})
    _advance(repo)
    code, body, *_ = _post(monkeypatch, repo, {"old_browser.cjs": F}, timed_out=True)
    assert body["regressed"] == ["old_browser.cjs"]          # new_browser.cjs missing
    _advance(repo)
    code, body, *_ = _post(monkeypatch, repo, {"old_browser.cjs": F, "new_browser.cjs": F})
    # old_browser.cjs failed last time too; new_browser.cjs last passed two runs ago.
    assert body["regressed"] == ["new_browser.cjs"]
    assert body["previous"]["old_browser.cjs"]["outcome"] == F
    assert body["previous"]["new_browser.cjs"]["outcome"] == P


def test_a_failure_counts_and_a_skipped_or_missing_harness_does_not():
    previous = {"a": P, "b": P, "c": P}
    assert bj.judge_post(previous, {"a": F, "b": M, "c": S}) == ["a"]
    assert bj.judge_post(None, {"a": F}) == []


# -- a timeout is "cannot tell" (operator decision 2026-11-30) ------------------


def test_the_gates_timeout_skips_are_read_from_its_property(tmp_path):
    report = tmp_path / "j.xml"
    prop = '<properties><property name="browser_outcome" value="{}"/></properties>'
    report.write_text(
        '<testsuites><testsuite>'
        f'<testcase name="test_browser_harness[a_browser.cjs]">{prop.format("timeout_skipped")}'
        '<skipped message="timed out"/></testcase>'
        f'<testcase name="test_browser_harness[b_browser.cjs]">{prop.format("no_frames")}'
        '<skipped message="no frames"/></testcase>'
        f'<testcase name="test_browser_harness[c_browser.cjs]">{prop.format("failed")}'
        '<failure message="AssertionError: x"/></testcase>'
        f'<testcase name="test_browser_harness[d_browser.cjs]">{prop.format("passed")}</testcase>'
        '</testsuite></testsuites>',
        encoding="utf-8",
    )
    assert bj.timeout_skips_from_junit(report) == ["a_browser.cjs"]
    assert bj.outcomes_from_junit(report)["a_browser.cjs"] == S
    assert bj.timeout_skips_from_junit(tmp_path / "absent.xml") == []
    gate = (Path(__file__).resolve().parent / "test_web_topology.py").read_text(encoding="utf-8")
    assert f'TIMEOUT_SKIPPED = "{bj.TIMEOUT_SKIPPED}"' in gate, "the gate writes another value"


def test_a_timeout_skip_after_a_pass_is_not_a_candidate(two_commits, monkeypatch, capsys):
    """A harness that passed last time and only timed out now: no recheck, no
    regressed, no notice. The receipt names it under ``timeout_skipped``."""
    repo, _ = two_commits
    _post(monkeypatch, repo, {"old_browser.cjs": P, "new_browser.cjs": P})
    _advance(repo)
    code, body, calls, *_ = _post(monkeypatch, repo, {"old_browser.cjs": S, "new_browser.cjs": P},
                                  timeout_skips=["old_browser.cjs"])
    assert code == bj.EXIT_OK and body["verdict"] == bj.POST_OK
    assert body["candidates"] == [] and body["regressed"] == [] and body["confirm"] is None
    assert [label for label, _ in calls] == ["tip"]
    assert body["harnesses"]["old_browser.cjs"] == S
    assert body["timeout_skipped"] == ["old_browser.cjs"]
    assert "timed out, skipped (cannot tell): old_browser.cjs" in capsys.readouterr().out
    # the next run still compares old_browser.cjs with its last measured pass
    _advance(repo)
    _, body, *_ = _post(monkeypatch, repo, {"old_browser.cjs": F, "new_browser.cjs": P})
    assert body["previous"]["old_browser.cjs"]["outcome"] == P
    assert body["regressed"] == ["old_browser.cjs"]


def test_repeated_timeout_skips_are_never_persistent(two_commits, monkeypatch):
    repo, _ = two_commits
    for _ in range(bj.PERSISTENT_WINDOW + 1):
        code, body, *_ = _post(monkeypatch, repo, {"old_browser.cjs": S, "new_browser.cjs": P},
                               timeout_skips=["old_browser.cjs"])
        assert code == bj.EXIT_OK and body["persistent"] == {}
        _advance(repo)


def test_post_landing_runs_at_the_short_budget_unless_told(two_commits, monkeypatch):
    repo, _ = two_commits
    _, body, calls, *_ = _post(monkeypatch, repo, {"old_browser.cjs": P, "new_browser.cjs": P})
    assert calls[0][1]["timeout_ms"] == bj.POST_DEFAULT_TIMEOUT_MS == 15000
    assert body["timeout_ms"] == 15000
    _advance(repo)
    _, body, calls, *_ = _post(monkeypatch, repo, {"old_browser.cjs": P, "new_browser.cjs": P},
                               "--timeout-ms", "120000")
    assert calls[0][1]["timeout_ms"] == 120000


def test_a_run_stopped_at_the_budget_records_what_it_measured(two_commits, monkeypatch):
    repo, _ = two_commits
    code, body, *_ = _post(monkeypatch, repo, {"old_browser.cjs": P}, "--budget-s", "60",
                           timed_out=True)
    assert code == bj.EXIT_OK
    assert body["timed_out"] is True and body["budget_s"] == 60
    assert body["harnesses"] == {"new_browser.cjs": M, "old_browser.cjs": P}


def test_a_post_landing_run_that_measured_nothing_cannot_tell(two_commits, monkeypatch):
    repo, _ = two_commits
    code, body, *_ = _post(monkeypatch, repo, {}, timed_out=True)
    assert code == bj.EXIT_CANNOT_TELL and body["verdict"] == bj.CANNOT_TELL


def test_the_previous_run_must_be_an_ancestor(two_commits, monkeypatch):
    repo, base = two_commits
    tip = _head(repo)
    # A receipt for a side line (not an ancestor of tip) is not compared with.
    _git(repo, "checkout", "-q", "-b", "side", base)
    _advance(repo)
    _post(monkeypatch, repo, {"old_browser.cjs": P})
    _git(repo, "checkout", "-q", "master")
    code, body, *_ = _post(monkeypatch, repo, {"old_browser.cjs": F, "new_browser.cjs": P},
                           tip=tip)
    assert body["verdict"] == bj.POST_BASELINE and code == bj.EXIT_OK


# -- the recheck before a regressed notice (claunch-1u6u6.2) --------------------


def _pass_then(monkeypatch, repo, now, **kw):
    """A measured pass on the parent, then ``now`` on a new tip."""
    _post(monkeypatch, repo, {"old_browser.cjs": P, "new_browser.cjs": P})
    previous = _head(repo)
    _advance(repo)
    return previous, _post(monkeypatch, repo, now, **kw)


@pytest.mark.parametrize("previous, tip, expected", [
    ([P, P, P], [F, F, F], True),
    ([P, P, P], [F, P, F], False),        # this tip passed once: not its alone
    ([P, F, P], [F, F, F], False),        # the tip it passed on fails too
    ([P, P], [F, F, F], False),           # cut short: no confirmation
    ([P, P, P], [F, F, M], False),        # a rerun that reported nothing
])
def test_only_all_passes_there_and_all_failures_here_confirm(previous, tip, expected):
    assert bj.confirmed(previous, tip, 3) is expected


def test_a_confirmed_pass_to_fail_is_regressed(two_commits, monkeypatch):
    repo, _ = two_commits
    previous, (code, body, calls, _, grant) = _pass_then(
        monkeypatch, repo, {"old_browser.cjs": F, "new_browser.cjs": P})
    assert code == bj.EXIT_REGRESSION and body["verdict"] == bj.POST_REGRESSED
    assert body["candidates"] == ["old_browser.cjs"] and body["unstable"] == []
    assert body["regressed"] == ["old_browser.cjs"]
    entry = body["confirm"]["harnesses"]["old_browser.cjs"]
    assert entry["confirmed"] is True and entry["reason"] is None
    assert entry["previous_tip"] == previous
    assert entry["previous"] == [P] * 3 and entry["tip"] == [F] * 3
    assert entry["runs"] == {"previous": 3, "tip": 3}
    # The candidate alone, one worker, the tip it last passed on and this one,
    # inside the run's grant.
    rechecks = [(label, kw) for label, kw in calls if label != "tip"]
    assert [label for label, _ in rechecks] == ["previous", "recheck"]
    assert [kw["commit"] for _, kw in rechecks] == [previous, body["tip"]]
    assert all(kw["only"] == ("old_browser.cjs",) and kw["workers"] == 1
               and kw["repeats"] == 3 for _, kw in rechecks)
    assert grant.released
    # Receipt numbers the reruns can be checked against (th-24942c).
    assert body["confirm"]["repeats"] == 3
    assert body["confirm"]["budget_s"] == bj.DEFAULT_CONFIRM_BUDGET_S
    # one candidate, two sides, three runs, 60 s each at the 15 s budget
    assert body["confirm"]["bound_s"] == 1 * 2 * 3 * 60


def test_a_pass_to_fail_the_recheck_passes_is_unstable_and_not_notified(two_commits,
                                                                        monkeypatch, capsys):
    """The false signal this issue is about: one failed run on the tip, and
    the tip passes when it is run alone again."""
    repo, _ = two_commits
    _, (code, body, *_) = _pass_then(
        monkeypatch, repo, {"old_browser.cjs": F, "new_browser.cjs": P},
        recheck={"recheck": [F, P, F]})
    assert code == bj.EXIT_OK and body["verdict"] == bj.POST_UNSTABLE
    assert body["regressed"] == [] and body["unstable"] == ["old_browser.cjs"]
    entry = body["confirm"]["harnesses"]["old_browser.cjs"]
    assert entry["confirmed"] is False and entry["reason"] == "passed_on_recheck"
    assert entry["tip"] == [F, P, F]
    out = capsys.readouterr().out
    assert "unstable    old_browser.cjs" in out and "regressed   " not in out
    # The queue's notice reads ``regressed``: nothing to send.
    job = {"id": "j", "repo": str(repo), "sha": body["tip"],
           "browser_receipt": str(bj.post_receipt_path(repo, body["tip"],
                                                       repo.parent / "receipts"))}
    from claude_launcher.daemon.delayed_sweep import Clock
    assert "  old_browser.cjs" not in Clock.browser_notice(job)


def test_a_previous_tip_that_fails_its_recheck_leaves_this_tip_unrun(two_commits,
                                                                     monkeypatch):
    repo, _ = two_commits
    _, (code, body, calls, *_) = _pass_then(
        monkeypatch, repo, {"old_browser.cjs": F, "new_browser.cjs": P},
        recheck={"previous": [P, F, P]})
    assert body["verdict"] == bj.POST_UNSTABLE
    entry = body["confirm"]["harnesses"]["old_browser.cjs"]
    assert entry["reason"] == "passed_on_recheck"
    assert entry["runs"] == {"previous": 3, "tip": 0}
    assert [label for label, _ in calls if label != "tip"] == ["previous"]


def test_a_recheck_the_budget_cuts_short_is_unstable(two_commits, monkeypatch):
    """Fewer runs than asked for is no confirmation; ``runs`` says how many ran."""
    repo, _ = two_commits
    _, (code, body, *_) = _pass_then(
        monkeypatch, repo, {"old_browser.cjs": F, "new_browser.cjs": P},
        recheck={"recheck": [F]})
    entry = body["confirm"]["harnesses"]["old_browser.cjs"]
    assert body["verdict"] == bj.POST_UNSTABLE and code == bj.EXIT_OK
    assert entry["reason"] == "budget" and entry["runs"] == {"previous": 3, "tip": 1}


def test_a_spent_recheck_budget_runs_nothing_and_is_unstable(two_commits, monkeypatch):
    repo, _ = two_commits
    _post(monkeypatch, repo, {"old_browser.cjs": P, "new_browser.cjs": P})
    _advance(repo)
    code, body, calls, *_ = _post(monkeypatch, repo,
                                  {"old_browser.cjs": F, "new_browser.cjs": P},
                                  "--confirm-budget-s", "0")
    entry = body["confirm"]["harnesses"]["old_browser.cjs"]
    assert body["verdict"] == bj.POST_UNSTABLE and code == bj.EXIT_OK
    assert entry["reason"] == "budget" and entry["runs"] == {"previous": 0, "tip": 0}
    assert body["confirm"]["budget_s"] == 0
    assert [label for label, _ in calls] == ["tip"]


def test_a_previous_tip_that_cannot_be_checked_out_is_unstable(two_commits, monkeypatch):
    repo, _ = two_commits
    _, (code, body, *_) = _pass_then(
        monkeypatch, repo, {"old_browser.cjs": F, "new_browser.cjs": P},
        recheck={"previous": LookupError("gone")})
    assert body["verdict"] == bj.POST_UNSTABLE
    assert body["confirm"]["harnesses"]["old_browser.cjs"]["reason"] == "checkout"


def test_zero_confirm_repeats_reports_every_candidate_unchecked(two_commits, monkeypatch):
    repo, _ = two_commits
    _post(monkeypatch, repo, {"old_browser.cjs": P, "new_browser.cjs": P})
    _advance(repo)
    code, body, calls, *_ = _post(monkeypatch, repo,
                                  {"old_browser.cjs": F, "new_browser.cjs": P},
                                  "--confirm-repeats", "0")
    assert code == bj.EXIT_REGRESSION and body["regressed"] == ["old_browser.cjs"]
    assert body["confirm"] is None and [label for label, _ in calls] == ["tip"]


def test_a_negative_recheck_setting_cannot_tell(two_commits, monkeypatch):
    repo, _ = two_commits
    code, body, calls, *_ = _post(monkeypatch, repo, {"old_browser.cjs": P},
                                  "--confirm-repeats", "-1")
    assert code == bj.EXIT_CANNOT_TELL and body is None and calls == []


def test_the_process_cap_follows_the_harness_gate():
    import test_web_topology as topo
    for ms in (5000, 15000, 120000):
        assert bj.harness_process_cap_s(ms) == topo.harness_process_timeout(
            {"CLAUNCH_HARNESS_TIMEOUT_MS": str(ms)})


def test_the_notice_says_how_the_regression_was_confirmed(two_commits, monkeypatch):
    repo, _ = two_commits
    _, (code, body, *_) = _pass_then(
        monkeypatch, repo, {"old_browser.cjs": F, "new_browser.cjs": P})
    job = {"id": "j", "repo": str(repo), "sha": body["tip"],
           "browser_receipt": str(bj.post_receipt_path(repo, body["tip"],
                                                       repo.parent / "receipts"))}
    from claude_launcher.daemon.delayed_sweep import Clock
    notice = Clock.browser_notice(job)
    assert "  old_browser.cjs (passed on " in notice
    assert "rerun alone 3 time(s)" in notice and "ran once" not in notice


def test_post_landing_leaves_out_the_tips_quarantine(quarantine_commits, monkeypatch):
    repo, _ = quarantine_commits(None, ["old_browser.cjs"])
    code, body, calls, *_ = _post(monkeypatch, repo, {"keep_browser.cjs": P})
    assert body["quarantine_excluded"] == ["old_browser.cjs"]
    assert calls[0][1]["only"] == ("keep_browser.cjs",)
    assert body["harnesses"] == {"keep_browser.cjs": P}


@pytest.mark.parametrize("extra", [("--only", "old_browser.cjs"), ("--tip-only",),
                                   ("--quarantine",), ("--budget-s", "0")])
def test_post_landing_refuses_other_selections(two_commits, monkeypatch, extra):
    repo, _ = two_commits
    code, body, calls, *_ = _post(monkeypatch, repo, {}, *extra)
    assert code == bj.EXIT_CANNOT_TELL and body is None and calls == []


def test_verbose_output_names_the_finished_harnesses():
    text = ("[gw0] [ 50%] PASSED tests/test_web_topology.py::test_browser_harness[a_browser.cjs]\n"
            "tests/test_web_topology.py::test_browser_harness[b_browser.cjs] FAILED [100%]\n"
            "tests/test_web_topology.py::test_browser_harness[c_browser.cjs] \n")
    assert bj.outcomes_from_output(text) == {"a_browser.cjs": P, "b_browser.cjs": F}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX sleep")
def test_a_capped_command_is_stopped_with_its_children(tmp_path):
    code, out, timed_out = bj.run_capped(
        ["sh", "-c", "sleep 30 & sleep 30; echo late"], tmp_path, dict(os.environ), 1)
    assert timed_out and "late" not in out


# -- shared-browser connect fallbacks (claunch-0azlx.3) -------------------------


def test_connect_fallbacks_are_summed_from_the_gates_property(tmp_path):
    report = tmp_path / "j.xml"
    prop = '<properties><property name="browser_connect_fallback" value="{}"/></properties>'
    report.write_text(
        '<testsuites><testsuite>'
        f'<testcase name="test_browser_harness[a_browser.cjs]">{prop.format(2)}</testcase>'
        f'<testcase name="test_browser_harness[b_browser.cjs]">{prop.format(0)}</testcase>'
        f'<testcase name="test_browser_harness[c_browser.cjs]">{prop.format(1)}</testcase>'
        f'<testcase name="test_other">{prop.format(5)}</testcase>'
        '</testsuite></testsuites>',
        encoding="utf-8",
    )
    assert bj.connect_fallbacks_from_junit(report) == 3
    # A report from before the property: unknown, not zero.
    old = tmp_path / "old.xml"
    old.write_text('<testsuites><testsuite><testcase name="test_browser_harness[a_browser.cjs]"/>'
                   '</testsuite></testsuites>', encoding="utf-8")
    assert bj.connect_fallbacks_from_junit(old) is None
    assert bj.connect_fallbacks_from_junit(tmp_path / "absent.xml") is None


def test_a_sides_connect_failures_keep_unknown_apart_from_zero():
    assert bj.connect_failures({"connect_failures": [None, 2, 1]}) == 3
    assert bj.connect_failures({"connect_failures": [0]}) == 0
    assert bj.connect_failures({"connect_failures": [None]}) is None
    assert bj.connect_failures({}) is None
    assert bj.connect_warning(None) is None and bj.connect_warning(0) is None
    assert "2 harness launch(es)" in bj.connect_warning(2)


def test_a_post_landing_receipt_warns_when_a_launch_fell_back(two_commits, monkeypatch,
                                                              capsys):
    repo, _ = two_commits
    code, body, *_ = _post(monkeypatch, repo, {"old_browser.cjs": P, "new_browser.cjs": P},
                           fell_back=2)
    assert code == bj.EXIT_OK
    assert body["connect_failures"] == 2
    assert body["connect_warning"] == bj.connect_warning(2)
    assert bj.connect_warning(2) in capsys.readouterr().out


def test_a_post_landing_receipt_without_fallbacks_carries_no_warning(two_commits, monkeypatch,
                                                                     capsys):
    repo, _ = two_commits
    _, body, *_ = _post(monkeypatch, repo, {"old_browser.cjs": P, "new_browser.cjs": P},
                        fell_back=0)
    assert body["connect_failures"] == 0 and body["connect_warning"] is None
    assert "WARNING" not in capsys.readouterr().out


def test_a_repeat_receipt_counts_fallbacks_per_side(two_commits, monkeypatch, capsys):
    repo, base = two_commits
    grant = _Grant()
    monkeypatch.setattr(bj.test_window, "acquire", lambda *a, **k: grant)
    monkeypatch.setattr(bj, "find_node_path", lambda *a, **k: "/nm")
    runs = {"base": [{"old_browser.cjs": P}] * 3,
            "tip": [{"old_browser.cjs": P, "new_browser.cjs": P}] * 3}
    fell = {"base": [0, 0, 0], "tip": [0, 1, None]}

    def side(repo_, commit, label, **kwargs):
        return {"commit": commit, "runs": runs[label], "exit_codes": [0, 0, 0],
                "seconds": 1.0, "connect_failures": fell[label]}

    receipts = repo.parent / "receipts"
    bj.main(["--repo", str(repo), "--base", base, "--receipts", str(receipts)],
            side_runner=side)
    body = json.loads(sorted(receipts.rglob("*.json"))[0].read_text(encoding="utf-8"))
    assert body["connect_failures"] == {"base": 0, "tip": 1}
    assert body["connect_warning"] == bj.connect_warning(1)
    assert bj.connect_warning(1) in capsys.readouterr().out


# -- claunch-1u6u6.3: start only on a window no sweep holds -------------------


def _holder(cls):
    return {"grant_id": cls[:3], "cls": cls, "workers": 2}


class _Clock:
    def __init__(self):
        self.now = 0.0
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.slept.append(s)
        self.now += s


def _reads(*docs):
    seq = list(docs)
    return lambda: seq.pop(0) if len(seq) > 1 else seq[0]


def test_the_wait_ends_when_no_sweep_holds_and_nothing_queues():
    clock = _Clock()
    busy = {"holders": [_holder("sweep")], "queue": []}
    queued = {"holders": [], "queue": [_holder("targeted")]}
    free = {"holders": [_holder("targeted")], "queue": []}
    got = bj.wait_for_idle_window(1800, 30, status=_reads(busy, queued, free),
                                  sleep=clock.sleep, clock=clock)
    assert got == {"idle": True, "waited_s": 60.0, "polls": 3, "max_wait_s": 1800,
                   "last": {"holders": 1, "sweep": 0, "queue": 0}}
    assert clock.slept == [30, 30]


def test_the_wait_gives_up_at_its_cap():
    clock = _Clock()
    busy = {"holders": [_holder("sweep"), _holder("targeted")], "queue": [_holder("sweep")]}
    got = bj.wait_for_idle_window(70, 30, status=lambda: busy, sleep=clock.sleep, clock=clock)
    assert got["idle"] is False and got["waited_s"] == 70.0 and got["polls"] == 4
    assert got["last"] == {"holders": 2, "sweep": 1, "queue": 1}
    assert clock.slept == [30, 30, 10]


def test_an_unreadable_window_is_not_waited_on():
    clock = _Clock()
    got = bj.wait_for_idle_window(1800, 30, status=lambda: None, sleep=clock.sleep,
                                  clock=clock)
    assert got["idle"] is True and got["last"] is None and clock.slept == []


def test_the_status_reader_survives_a_failing_daemon(monkeypatch):
    def boom():
        raise OSError("refused")
    monkeypatch.setattr(bj.test_window.daemon_client, "connect", boom)
    assert bj.window_status() is None


def test_a_busy_window_runs_no_harness(two_commits, monkeypatch):
    repo, _ = two_commits
    monkeypatch.setattr(bj.time, "sleep", lambda s: None)
    busy = {"holders": [_holder("sweep")], "queue": []}
    code, body, calls, asked, _ = _post(monkeypatch, repo, {"old_browser.cjs": P},
                                        "--idle-wait-s", "0", window=lambda: busy)
    assert code == bj.EXIT_CANNOT_TELL and body is None
    assert calls == [] and asked == []


def test_the_receipt_keeps_the_idle_wait(two_commits, monkeypatch):
    repo, _ = two_commits
    free = {"holders": [_holder("targeted")], "queue": []}
    code, body, calls, asked, _ = _post(monkeypatch, repo, {"old_browser.cjs": P},
                                        window=lambda: free)
    assert code == bj.EXIT_OK and len(asked) == 1
    assert body["idle_wait"]["idle"] is True and body["idle_wait"]["polls"] == 1
    assert body["idle_wait"]["max_wait_s"] == bj.DEFAULT_IDLE_WAIT_S
    assert body["idle_wait"]["last"] == {"holders": 1, "sweep": 0, "queue": 0}


def test_a_negative_idle_wait_cannot_tell(two_commits, monkeypatch):
    repo, _ = two_commits
    code, body, calls, asked, _ = _post(monkeypatch, repo, {"old_browser.cjs": P},
                                        "--idle-wait-s", "-1")
    assert code == bj.EXIT_CANNOT_TELL and body is None and calls == [] and asked == []


def test_the_runner_limits_include_the_idle_wait():
    from claude_launcher import delayed_sweep as ds
    assert ds.BROWSER_IDLE_WAIT == bj.DEFAULT_IDLE_WAIT_S
    assert ds.BROWSER_PROCESS_LIMIT == bj.DEFAULT_IDLE_WAIT_S + bj.DEFAULT_BUDGET_S + 600
    assert ds.BROWSER_STALE > ds.BROWSER_PROCESS_LIMIT


# -- persistent failures (claunch-1u6u6.4) ---------------------------------------


def _notice(repo, body):
    from claude_launcher.daemon.delayed_sweep import Clock
    job = {"id": "j", "repo": str(repo), "sha": body["tip"],
           "browser_receipt": str(bj.post_receipt_path(repo, body["tip"],
                                                       repo.parent / "receipts"))}
    return Clock.browser_notice(job)


def test_a_regression_whose_recheck_ran_out_is_reported_as_persistent_once(
        two_commits, monkeypatch, capsys):
    """The gap claunch-1u6u6.2 left (th-24942c m-5c448bb8): a real regression
    whose recheck ran out of budget stays ``unstable`` and is recorded as
    ``failed``, so the next runs compare against a failure and never see a
    pass-to-fail again. Three unconfirmed failures in the window report it."""
    repo, _ = two_commits
    tips = []
    _, (code, body, *_) = _pass_then(
        monkeypatch, repo, {"old_browser.cjs": F, "new_browser.cjs": P},
        recheck={"recheck": [F]})              # the reruns stopped at the budget
    assert body["verdict"] == bj.POST_UNSTABLE
    assert body["confirm"]["harnesses"]["old_browser.cjs"]["reason"] == "budget"
    assert body["persistent"] == {} and body["persistent_new"] == []
    tips.append(body["tip"])
    # Second unconfirmed failure (K-1): no candidate, nothing to report.
    _advance(repo)
    code, body, calls, *_ = _post(monkeypatch, repo, {"old_browser.cjs": F,
                                                      "new_browser.cjs": P})
    assert body["candidates"] == [] and [label for label, _ in calls] == ["tip"]
    assert code == bj.EXIT_OK and body["verdict"] == bj.POST_OK
    assert body["persistent_new"] == []
    tips.append(body["tip"])
    # Third: reported, exit 0.
    _advance(repo)
    code, body, *_ = _post(monkeypatch, repo, {"old_browser.cjs": F, "new_browser.cjs": P})
    tips.append(body["tip"])
    assert code == bj.EXIT_OK and body["verdict"] == bj.POST_PERSISTENT
    assert body["persistent_new"] == ["old_browser.cjs"]
    assert body["persistent_rule"] == {"min": bj.PERSISTENT_MIN,
                                       "window": bj.PERSISTENT_WINDOW}
    entry = body["persistent"]["old_browser.cjs"]
    assert entry["failed"] == 3 and entry["window"] == 4 and entry["notify"] is True
    assert [r["tip"] for r in entry["runs"]] == tips
    assert [r["reason"] for r in entry["runs"]] == ["budget", "not_a_candidate",
                                                    "not_a_candidate"]
    assert "persistent  old_browser.cjs: 3 of its last 4" in capsys.readouterr().out
    notice = _notice(repo, body)
    assert "browser persistent failures" in notice
    assert "did not pass the regressed check, repeated in 3 of the last 5" in notice
    assert all(t[:12] in notice for t in tips) and "(budget)" in notice
    assert "regressed:" not in notice
    # Fourth: still persistent, not reported again.
    _advance(repo)
    code, body, *_ = _post(monkeypatch, repo, {"old_browser.cjs": F, "new_browser.cjs": P})
    assert body["verdict"] == bj.POST_OK and body["persistent_new"] == []
    assert body["persistent"]["old_browser.cjs"]["notify"] is False


def _body(tip, harnesses, regressed=(), confirm=None, persistent=None):
    return {"tip": tip, "harnesses": harnesses, "regressed": list(regressed),
            "candidates": [], "confirm": confirm, "persistent": persistent or {}}


def test_runs_that_did_not_measure_a_harness_leave_its_window():
    """Receipts that did not run the harness -- the budget ran out before it
    (``missing``), it was skipped, it was quarantined there (absent) -- are
    not samples: the window holds measured runs only (th-24942c m-5c448bb8)."""
    h = "old_browser.cjs"
    history = [(Path(f"r{i}"), b) for i, b in enumerate([
        _body("t1", {h: F}),
        _body("t2", {h: M}),
        _body("t3", {h: S}),
        _body("t4", {}),                       # quarantined at t4: not in the run
        _body("t5", {h: P}),
        _body("t6", {h: M}),
        _body("t7", {h: F}),
    ])]
    now = _body("t8", {h: F})
    got = bj.persistent_failures(history, now)
    # Measured: t1 F, t5 P, t7 F, t8 F -- three failures in a window of four.
    assert got[h]["failed"] == 3 and got[h]["window"] == 4
    assert [r["tip"] for r in got[h]["runs"]] == ["t1", "t7", "t8"]
    # One measured failure fewer: not persistent.
    assert bj.persistent_failures(history[1:], now) == {}


def test_a_regressed_run_is_not_counted_and_the_window_is_bounded():
    h = "old_browser.cjs"
    history = [(Path(f"r{i}"), b) for i, b in enumerate([
        _body("t1", {h: F}), _body("t2", {h: F}),       # fall out of the window
        _body("t3", {h: F}, regressed=[h]),             # reported already
        _body("t4", {h: P}), _body("t5", {h: P}), _body("t6", {h: F}),
    ])]
    assert bj.persistent_failures(history, _body("t7", {h: F})) == {}
    # Regressed now: that notice covers it.
    assert bj.persistent_failures(history[:3], _body("t7", {h: F}, regressed=[h])) == {}


def test_a_quarantined_or_passing_harness_is_never_persistent():
    h = "old_browser.cjs"
    history = [(Path(f"r{i}"), _body(f"t{i}", {h: F})) for i in range(4)]
    assert bj.persistent_failures(history, _body("t9", {h: F}), excluded=[h]) == {}
    assert bj.persistent_failures(history, _body("t9", {h: P})) == {}
    assert bj.persistent_failures(history, _body("t9", {h: F}))[h]["notify"] is True


def test_persistent_is_reported_again_once_the_count_drops_and_rises():
    h = "old_browser.cjs"
    marked = {h: {"failed": 3}}
    history = [(Path(f"r{i}"), b) for i, b in enumerate([
        _body("t1", {h: F}), _body("t2", {h: F}),
        _body("t3", {h: F}, persistent=marked),
        _body("t4", {h: P}),                  # the last measured run: not persistent
    ])]
    got = bj.persistent_failures(history, _body("t5", {h: F}))
    assert got[h]["failed"] == 4 and got[h]["notify"] is True
    got = bj.persistent_failures(history[:3], _body("t5", {h: F}))
    assert got[h]["notify"] is False


def test_a_regressed_and_persistent_notice_carries_both_sections(tmp_path):
    from claude_launcher.daemon.delayed_sweep import Clock
    receipt = tmp_path / "post-x.json"
    receipt.write_text(json.dumps({
        "regressed": ["a_browser.cjs"], "failures": {"a_browser.cjs": "Error: boom"},
        "previous": {"a_browser.cjs": {"tip": "p" * 40}},
        "persistent": {"b_browser.cjs": {"failed": 3, "window": 5, "runs": [
            {"tip": "1" * 40, "reason": "passed_on_recheck"},
            {"tip": "2" * 40, "reason": "checkout"},
            {"tip": "3" * 40, "reason": "not_a_candidate"}]}},
        "persistent_new": ["b_browser.cjs"], "persistent_rule": {"min": 3, "window": 5},
    }), encoding="utf-8")
    notice = Clock.browser_notice({"id": "j", "repo": "r", "sha": "s",
                                   "browser_receipt": str(receipt)})
    assert "browser regressed" in notice and "regressed:\n  a_browser.cjs" in notice
    assert "  b_browser.cjs: 3 of 5 -- 111111111111 (passed_on_recheck), " in notice
    assert "(checkout)" in notice and "opens no fix issue" in notice


def test_the_queue_notifies_persistent():
    from claude_launcher import delayed_sweep as ds
    assert "persistent" in ds.BROWSER_RESULTS and "persistent" in ds.BROWSER_NOTIFIED
