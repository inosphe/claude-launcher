"""A junit report over the size limit still reaches the daemon (claunch-i5bqz.44).

The worker used to send nothing for a report over ``test_exec.JUNIT_MAX`` and
say nothing about it, so a full baseline of a big suite was retried forever
with "no junit report that parses".
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from xml.sax.saxutils import quoteattr

import pytest

from claude_launcher import test_exec
from claude_launcher import worker_lease as wl
from claude_launcher.daemon import pool_baseline
from claude_launcher.daemon.pool_scheduler import no_junit_reason

from _pool_daemon import make_repo

#: Names pytest writes: parameter ids with brackets, quotes, markup characters,
#: non-ASCII text, a class, and a name with a newline.
TRICKY = [
    ("tests/test_a.py", ["test_plain"]),
    ("tests/test_a.py", ["TestX", "test_in_class"]),
    ("tests/sub/test_b.py", ["test_param[a-1]"]),
    ("tests/test_c.py", ['test_q[he said "x" & \'y\' <z>]']),
    ("tests/test_c.py", ["test_unicode[한글-é-☃]"]),
    ("tests/test_c.py", ["test_newline[a\nb]"]),
]


def _case(file, parts, kind, n):
    classname = ".".join([file[:-3].replace("/", "."), *parts[:-1]])
    name = parts[-1] + f"#{n}"
    child = {"pass": "", "fail": '<failure message="x">' + "tb\n" * 50 + "</failure>",
             "error": '<error message="x">tb</error>', "skip": '<skipped message="s"/>'}[kind]
    return (f'<testcase classname={quoteattr(classname)} file={quoteattr(file)} line="1" '
            f'name={quoteattr(name)} time="0.01">{child}'
            + ("<system-out>" + "o" * 80 + "</system-out>" if kind == "pass" else "")
            + "</testcase>")


def _report(tmp_path, kinds, name="junit.xml"):
    cases = [_case(*TRICKY[i % len(TRICKY)], kind, i) for i, kind in enumerate(kinds)]
    path = tmp_path / name
    path.write_text('<?xml version="1.0"?><testsuites><testsuite name="pytest">'
                    + "".join(cases) + "</testsuite></testsuites>", encoding="utf-8")
    return path


KINDS = ["pass"] * 60 + ["skip"] * 6 + ["fail"] * 4 + ["error"] * 2


def test_a_report_within_the_limit_goes_whole(tmp_path):
    path = _report(tmp_path, KINDS)
    got = wl.shrink_junit(path, path.stat().st_size)
    assert got["mode"] == "full" and got["text"] == path.read_text(encoding="utf-8")
    assert got["bytes"] == path.stat().st_size and got["counts"] is None


def test_a_report_over_the_limit_is_rewritten_to_what_the_daemon_reads(tmp_path):
    path = _report(tmp_path, KINDS)
    got = wl.shrink_junit(path, path.stat().st_size - 1)
    assert got["mode"] == "minimal" and len(got["text"]) < path.stat().st_size
    assert got["bytes"] == path.stat().st_size
    assert got["counts"] == {"passed": 60, "failed": 4, "skipped": 6, "errors": 2}
    original = pool_baseline.parse_junit(path.read_text(encoding="utf-8"))
    assert pool_baseline.parse_junit(got["text"]) == original
    assert len(original["failed"]) == 6 and len(original["passed"]) == 60
    # The worker's counts are the ones the whole file would have given.
    assert wl.junit_counts(got["text"]) == got["counts"]


def test_the_failed_testcases_stay_when_even_the_rewrite_is_over_the_limit(tmp_path):
    path = _report(tmp_path, KINDS)
    got = wl.shrink_junit(path, 1500)
    assert got["mode"] == "failed-only" and len(got["text"].encode("utf-8")) <= 1500
    original = pool_baseline.parse_junit(path.read_text(encoding="utf-8"))
    parsed = pool_baseline.parse_junit(got["text"])
    assert parsed["failed"] == original["failed"] and parsed["passed"] == []
    assert got["counts"] == {"passed": 60, "failed": 4, "skipped": 6, "errors": 2}


@pytest.mark.parametrize("make", ["truncated", "missing"])
def test_a_report_that_cannot_be_read_is_dropped_with_the_reason(tmp_path, make):
    path = _report(tmp_path, KINDS)
    if make == "truncated":
        path.write_text(path.read_text(encoding="utf-8")[:-300], encoding="utf-8")
    else:
        path.unlink()
    got = wl.shrink_junit(path, 100)
    assert got["mode"] == "dropped" and got["text"] is None and got["reason"]
    if make == "truncated":
        assert "does not parse" in got["reason"] and str(path.stat().st_size) in got["reason"]


def _judged(junit_text, counts, ready, mode=None):
    output = "".join(f"FAILED {n}\n" for n in ()) + f"{counts['failed'] + counts['errors']} failed, " \
        f"{counts['passed']} passed in 1.0s\n"
    remote = {"exit_code": 1, "output": output}
    body = {"outcome": "failed", "junit": junit_text, "counts": counts}
    return pool_baseline.judge(remote, body, ready, "claunch/linux"), remote


def test_the_baseline_verdict_is_the_same_on_a_rewritten_report(tmp_path):
    """A sweep or shard result judged by the known failures gives the same
    ``excluded`` and ``counted`` from the rewritten report as from the whole."""
    path = _report(tmp_path, KINDS)
    text = path.read_text(encoding="utf-8")
    whole = wl.shrink_junit(path, path.stat().st_size)
    mini = wl.shrink_junit(path, path.stat().st_size - 1)
    parsed = pool_baseline.parse_junit(text)
    failing = sorted(parsed["failed"])
    ready = {"commit": "c" * 40, "failures": {n: parsed["failed"][n] for n in failing[:3]}}
    counts = {"passed": 60, "failed": 4, "errors": 2, "skipped": 6}
    a, _ = _judged(whole["text"], counts, ready)
    b, _ = _judged(mini["text"], mini["counts"], ready)
    for key in ("excluded", "counted", "all_failures", "skipped"):
        assert a[key] == b[key], key
    assert a["excluded"] == failing[:3] and len(a["counted"]) == 3
    # A baseline result is read the same way: its failures become the list.
    assert pool_baseline.parse_junit(mini["text"])["failed"] == parsed["failed"]


@pytest.mark.parametrize("body, words", [
    ({"junit_mode": "dropped", "junit_bytes": 4_500_000},
     ["could not send", "4500000 bytes", str(test_exec.JUNIT_MAX)]),
    ({"junit_mode": "dropped"}, ["could not send"]),
    ({"junit_mode": "full", "junit": "<x"}, ["(full) that does not parse"]),
    ({"junit": None}, ["sent no junit report", "predates junit_mode"]),
    ({"junit": "<x"}, ["sent a junit report that does not parse"]),
])
def test_the_daemon_tells_a_missing_report_from_one_that_does_not_parse(body, words):
    reason = no_junit_reason("w1", body)
    assert reason.startswith("worker w1 ")
    for word in words:
        assert word in reason


def test_a_lease_over_the_limit_sends_the_rewritten_report_and_logs_it(tmp_path, monkeypatch):
    """End to end: the worker runs pytest, the report is over the (lowered)
    limit, and the result carries the rewritten report, its size and mode."""
    monkeypatch.setattr(test_exec, "JUNIT_MAX", 600)
    suites = {
        "tests/test_ok.py": "def test_ok(tmp_path):\n    (tmp_path / 'm').write_text('x')\n",
        "tests/test_bad.py": "def test_bad(tmp_path):\n    assert False, 'x' * 800\n",
    }
    repo, sha, tree = make_repo(tmp_path, suites)
    lease = {"lease_id": "l-big", "job": {"job_id": "j-1", "kind": "targeted", "workspace": "ws",
                                          "commit": sha, "tree": tree,
                                          "files": ["tests/test_ok.py", "tests/test_bad.py"]}}
    posted = []

    async def post(path, body):
        posted.append((path, body))
        return 200, {"accepted": True}

    ws = {"path": str(repo), "python": sys.executable, "setup": [sys.executable, "-c", "pass"]}
    run = wl.LeaseRun(lease, post=post, workspace=ws, width=1, root=tmp_path / "runs",
                      platform={"os": "linux", "arch": "x86_64", "python": "3.12.1"})
    asyncio.run(run.run())
    result = next(b for p, b in posted if p.endswith("/result"))
    assert result["junit_mode"] in ("minimal", "failed-only") and result["junit_bytes"] > 600
    assert result["counts"]["failed"] == 1 and result["counts"]["passed"] == 1
    parsed = pool_baseline.parse_junit(result["junit"])
    assert list(parsed["failed"]) == ["tests/test_bad.py::test_bad"]
    # The lease's log says it, with the size.
    logged = " ".join(str(b) for p, b in posted if "/result" not in p)
    assert "sent as" in logged and f"{result['junit_bytes']} bytes, over the 600 limit" in logged


def _tool(name):
    path = Path(__file__).resolve().parents[1] / "tools" / f"{name}.py"
    sys.path.insert(0, str(path.parent))
    try:
        spec = importlib.util.spec_from_file_location(f"{name}_under_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
    return module


def _consumer_report(tmp_path):
    """A report as pytest writes it: timed cases, a skip with its reason, an
    xfail (written as skipped), a module skipped at collection."""
    cases = [
        '<testcase classname="tests.test_mix" file="tests/test_mix.py" name="test_ok" time="0.04"/>',
        '<testcase classname="tests.test_mix" file="tests/test_mix.py" name="test_net" time="0.00">'
        '<skipped type="pytest.skip" message="needs the network">/x.py:3: needs the network</skipped></testcase>',
        '<testcase classname="tests.test_mix" file="tests/test_mix.py" name="test_xf" time="0.01">'
        '<skipped type="pytest.xfail" message="known"/></testcase>',
        '<testcase classname="" file="tests/test_gone.py" name="tests/test_gone.py" time="0.0">'
        '<skipped type="pytest.skip" message="collection skipped">'
        "('/x/tests/test_gone.py', 1, 'Skipped: no driver')</skipped></testcase>",
        '<testcase classname="tests.test_mix" file="tests/test_mix.py" name="test_bad" time="0.30">'
        '<failure message="x">tb</failure></testcase>',
    ] + [_case("tests/test_a.py", ["test_plain"], "pass", i) for i in range(30)]
    path = tmp_path / "consumer.xml"
    path.write_text('<testsuites><testsuite name="pytest">' + "".join(cases)
                    + "</testsuite></testsuites>", encoding="utf-8")
    return path


def test_the_requester_reads_the_same_times_and_skips_from_a_rewritten_report(tmp_path):
    sweep, changed = _tool("sweep"), _tool("changed_tests")
    path = _consumer_report(tmp_path)
    got = wl.shrink_junit(path, path.stat().st_size - 1)
    assert got["mode"] == "minimal"
    kept = tmp_path / "kept.xml"
    kept.write_text(got["text"], encoding="utf-8")
    assert sweep.parse_module_seconds(kept) == sweep.parse_module_seconds(path)
    assert sweep.parse_module_seconds(kept)["tests/test_mix.py"] == pytest.approx(0.35)
    skips = sweep.parse_skips(kept)
    assert skips == sweep.parse_skips(path)
    assert [s["reason"] for s in skips] == ["no driver", "needs the network"]  # xfail is not a skip
    import xml.etree.ElementTree as ET
    assert (changed.junit_cases(ET.fromstring(got["text"]))
            == changed.junit_cases(ET.fromstring(path.read_text(encoding="utf-8"))))


def test_the_requester_is_told_which_form_of_the_report_it_got():
    from claude_launcher.daemon.pool_scheduler import PoolScheduler
    body = {"outcome": "failed", "exit_code": 1, "worker": "w", "junit_mode": "failed-only",
            "junit": "<testsuite/>", "counts": {}}
    job = {"job_id": "j", "kind": "pytest"}
    assert PoolScheduler.remote_result(job, body)["junit_mode"] == "failed-only"
    assert PoolScheduler.remote_result(job, {**body, "junit_mode": None})["junit_mode"] is None
