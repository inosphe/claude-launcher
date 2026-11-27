"""The post-merge sweep in K shards (claunch-xavjh.3).

``tools/sweep.py`` splits the suite's test files into K deterministic shards,
``run --shard I/K`` files a shard receipt, and ``assemble`` turns the K shard
receipts into the commit receipt every reader already knows. The delayed-sweep
runner (``delayed_sweep.run_shards``) runs the shards one by one, skips a
shard already green at the sha, and reports a failure when its shard fails.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher import delayed_sweep as queue_mod

SWEEP = Path(__file__).resolve().parents[1] / "tools" / "sweep.py"


def _load():
    spec = importlib.util.spec_from_file_location("sweep_shards_under_test", SWEEP)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sweep = _load()


@pytest.fixture(autouse=True)
def local_sweep_grant(monkeypatch):
    for key in (sweep.test_window.WINDOW_GRANT_ENV, sweep.test_window.WINDOW_CLASS_ENV,
                sweep.test_window.WINDOW_WORKERS_ENV):
        monkeypatch.delenv(key, raising=False)
    grants = []

    def acquire(cls, **kwargs):
        grants.append(kwargs)
        return sweep.test_window.WindowGrant(cls, f"g-{len(grants)}", 1, "test", 0.0, None)

    monkeypatch.setattr(sweep.test_window, "acquire", acquire)
    return grants


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          cwd=str(repo), capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


#: Test modules of uneven sizes, plus files ``pytest tests`` does not collect.
FILES = {f"tests/test_m{i:02d}.py": "x = 1\n" * (i * 7 + 1) for i in range(10)}
FILES.update({"tests/test_red.py": "x = 1\n", "tests/conftest.py": "", "tests/_helper.py": "",
              "tests/web/run_check.js": "", "tests/sub_test.py": "x = 1\n"})
COLLECTED = sorted(f for f in FILES if f.endswith(".py") and
                   (Path(f).name.startswith("test_") or f.endswith("_test.py")))


def _build(repo: Path, files=FILES) -> None:
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "first")
    _git(repo, "branch", "-M", "master")


@pytest.fixture
def repo(tmp_path) -> Path:
    path = tmp_path / "repo"
    _build(path)
    return path


@pytest.fixture
def receipts(tmp_path) -> Path:
    return tmp_path / "receipts"


def _fake_pytest(tmp_path: Path, red: bool = False) -> str:
    """A stand-in suite named ``pytest`` that counts the files of its
    ``@file`` and fails when test_red.py is among them (if ``red``)."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    script = bindir / "pytest"
    script.write_text(
        "import sys\n"
        "arg = sys.argv[1]\n"
        "assert arg.startswith('@'), sys.argv\n"
        "files = [l for l in open(arg[1:], encoding='utf-8').read().splitlines() if l]\n"
        f"red = {red!r} and 'tests/test_red.py' in files\n"
        "if red:\n"
        "    print('FAILED tests/test_red.py::test_x - AssertionError')\n"
        "    print(f'1 failed, {len(files) - 1} passed in 0.1s')\n"
        "    raise SystemExit(1)\n"
        "print(f'{len(files)} passed in 0.1s')\n",
        encoding="utf-8")
    return f'"{sys.executable}" {script.as_posix()} tests -q'


# -- the split ----------------------------------------------------------------

def test_the_shards_cover_every_collected_test_file_once(repo):
    plan = sweep.shard_plan(repo, 4)
    assert len(plan) == 4
    flat = [f for shard in plan for f in shard]
    assert sorted(flat) == COLLECTED, "every collected module in exactly one shard"
    assert len(flat) == len(set(flat))
    assert "tests/conftest.py" not in flat and "tests/_helper.py" not in flat


def test_the_split_depends_on_the_tree_alone(repo, tmp_path):
    other = tmp_path / "other"
    _build(other)
    assert sweep.shard_plan(repo, 4) == sweep.shard_plan(repo, 4) == sweep.shard_plan(other, 4)


def test_the_split_balances_file_size(repo):
    plan = sweep.shard_plan(repo, 4)
    loads = [sum((repo / f).stat().st_size for f in shard) for shard in plan]
    biggest = max((repo / f).stat().st_size for f in COLLECTED)
    assert max(loads) - min(loads) <= biggest


def test_fewer_files_than_shards_gives_fewer_shards(tmp_path):
    path = tmp_path / "small"
    _build(path, {"tests/test_a.py": "a", "tests/test_b.py": "b"})
    assert len(sweep.shard_plan(path, 4)) == 2


def test_the_shard_command_replaces_only_the_suite_target(tmp_path):
    listing = tmp_path / "list.txt"
    command = ('uv run --no-sync pytest tests -q -n 8 --basetemp="/b/sw" '
               "--deselect tests/test_federation_integration.py::test_x")
    out = sweep.shard_command(command, listing)
    assert " tests -q" not in out
    assert f"@{listing.as_posix()}" in out or f"@{listing}" in out
    assert "--deselect tests/test_federation_integration.py::test_x" in out
    venv = "/v/bin/python -m pytest tests -q -n 8"
    assert sweep.shard_command(venv, listing).startswith("/v/bin/python -m pytest ")
    assert sweep.shard_command(sweep.default_command("s"), listing) != sweep.default_command("s")
    with pytest.raises(ValueError):
        sweep.shard_command("python -c 'print(1)'", listing)


# -- shard receipts and the commit receipt --------------------------------------

def _run_shard(repo, receipts, command, index, count=4):
    return sweep.main(["run", "--repo", str(repo), "--receipts", str(receipts),
                       "--command", command, "--shard", f"{index}/{count}"])


def _assemble(repo, receipts, count=4):
    return sweep.main(["assemble", "--repo", str(repo), "--receipts", str(receipts),
                       "--shards", str(count)])


def _check(repo, receipts):
    return sweep.main(["check", "--repo", str(repo), "--receipts", str(receipts)])


def test_green_shards_assemble_into_a_receipt_the_gate_accepts(repo, receipts, tmp_path,
                                                                local_sweep_grant):
    command = _fake_pytest(tmp_path)
    commit = _git(repo, "rev-parse", "HEAD")
    for index in range(4):
        assert _run_shard(repo, receipts, command, index) == 0
    assert len(local_sweep_grant) == 4, "each shard asks the window for its own grant"
    assert not sweep.receipt_path(repo, commit, receipts).exists(), \
        "a shard is not a verdict about its commit"
    assert _check(repo, receipts) == 1
    shard0 = json.loads(sweep.shard_receipt_path(repo, commit, 0, 4, receipts).read_text())
    assert shard0["shard"]["index"] == 0 and shard0["shard"]["count"] == 4
    assert "@" in shard0["command"]

    assert _assemble(repo, receipts) == 0
    receipt = json.loads(sweep.receipt_path(repo, commit, receipts).read_text())
    assert receipt["counts"] == {"passed": len(COLLECTED)}
    assert receipt["exit_code"] == 0 and sweep.is_green(receipt)
    assert receipt["commit"] == commit and receipt["tree"] == _git(repo, "rev-parse", "HEAD^{tree}")
    assert [s["index"] for s in receipt["shards"]] == [0, 1, 2, 3]
    assert sum(s["files"] for s in receipt["shards"]) == len(COLLECTED)
    assert "incomplete" not in receipt
    assert _check(repo, receipts) == 0


def test_the_commit_receipt_keeps_every_field_of_a_single_run(repo, receipts, tmp_path):
    """Readers stay unchanged: the assembled receipt carries every key a
    one-piece run writes (``durations`` aside, which lives per shard)."""
    command = _fake_pytest(tmp_path)
    commit = _git(repo, "rev-parse", "HEAD")
    assert sweep.main(["run", "--repo", str(repo), "--receipts", str(receipts),
                       "--command", f'"{sys.executable}" -c "print(\'3 passed in 0.1s\')"']) == 0
    single = set(json.loads(sweep.receipt_path(repo, commit, receipts).read_text()))
    for index in range(4):
        _run_shard(repo, receipts, command, index)
    _assemble(repo, receipts)
    assembled = set(json.loads(sweep.receipt_path(repo, commit, receipts).read_text()))
    assert single - {"durations", "output", "durations_error"} <= assembled


def test_a_red_shard_assembles_a_red_receipt_naming_what_never_ran(repo, receipts, tmp_path):
    command = _fake_pytest(tmp_path, red=True)
    commit = _git(repo, "rev-parse", "HEAD")
    red = next(i for i, shard in enumerate(sweep.shard_plan(repo, 4)) if "tests/test_red.py" in shard)
    for index in range(red + 1):
        assert _run_shard(repo, receipts, command, index) == (1 if index == red else 0)
    assert _assemble(repo, receipts) == 1
    receipt = json.loads(sweep.receipt_path(repo, commit, receipts).read_text())
    assert receipt["exit_code"] == 1 and not sweep.is_green(receipt)
    assert receipt["counts"]["failed"] == 1
    assert receipt["failures"] == ["FAILED tests/test_red.py::test_x - AssertionError"]
    assert receipt.get("incomplete", []) == list(range(red + 1, 4))
    output = sweep.output_path(repo, commit, receipts).read_text()
    assert f"shard {red}/4" in output and "FAILED tests/test_red.py" in output
    assert _check(repo, receipts) == 1


def test_assemble_without_any_shard_cannot_tell(repo, receipts, capsys):
    assert _assemble(repo, receipts) == 2
    assert "no shard receipt" in capsys.readouterr().err


# -- CPU time (claunch-0tm6c.1) -------------------------------------------------

_BURN = ('"{py}" -c "import time; t = time.process_time(); '
         'exec(\'while time.process_time() - t < 0.3: pass\'); print(\'1 passed in 0.3s\')"')


@pytest.mark.skipif(sys.platform == "win32", reason="no resource module")
def test_a_run_records_the_cpu_time_of_the_suite_process(repo, receipts):
    commit = _git(repo, "rev-parse", "HEAD")
    assert sweep.main(["run", "--repo", str(repo), "--receipts", str(receipts),
                       "--command", _BURN.format(py=sys.executable)]) == 0
    receipt = json.loads(sweep.receipt_path(repo, commit, receipts).read_text())
    assert receipt["cpu_seconds"] >= 0.2, receipt["cpu_seconds"]
    assert receipt["exit_code"] == 0 and sweep.is_green(receipt)


def test_a_run_without_rusage_records_null_cpu(repo, receipts, monkeypatch):
    monkeypatch.setattr(sweep, "children_cpu", lambda: None)
    commit = _git(repo, "rev-parse", "HEAD")
    assert sweep.main(["run", "--repo", str(repo), "--receipts", str(receipts),
                       "--command", _BURN.format(py=sys.executable)]) == 0
    receipt = json.loads(sweep.receipt_path(repo, commit, receipts).read_text())
    assert "cpu_seconds" in receipt and receipt["cpu_seconds"] is None
    assert sweep.is_green(receipt), "an unknown CPU time does not change the verdict"


def test_cpu_delta_keeps_unknown_apart_from_zero():
    assert sweep.cpu_delta(None, 3.0) is None and sweep.cpu_delta(1.0, None) is None
    assert sweep.cpu_delta(1.0, 1.0) == 0.0
    assert sweep.cpu_delta(1.04, 3.5) == 2.5


def test_assemble_sums_shard_cpu_and_an_unknown_shard_makes_it_null(repo, receipts, tmp_path):
    command = _fake_pytest(tmp_path)
    commit = _git(repo, "rev-parse", "HEAD")
    for index in range(4):
        assert _run_shard(repo, receipts, command, index) == 0
    paths = [sweep.shard_receipt_path(repo, commit, i, 4, receipts) for i in range(4)]
    for i, path in enumerate(paths):
        data = json.loads(path.read_text())
        data["cpu_seconds"] = [1.5, 2.0, 0.3, 4.0][i]
        path.write_text(json.dumps(data))
    assert _assemble(repo, receipts) == 0
    receipt = json.loads(sweep.receipt_path(repo, commit, receipts).read_text())
    assert receipt["cpu_seconds"] == 7.8
    assert [s["cpu_seconds"] for s in receipt["shards"]] == [1.5, 2.0, 0.3, 4.0]

    data = json.loads(paths[2].read_text())
    del data["cpu_seconds"]  # a shard receipt from before the field
    paths[2].write_text(json.dumps(data))
    assert _assemble(repo, receipts) == 0
    receipt = json.loads(sweep.receipt_path(repo, commit, receipts).read_text())
    assert receipt["cpu_seconds"] is None and receipt["exit_code"] == 0


def test_the_gate_scan_does_not_read_shard_receipts(repo, receipts, tmp_path, capsys):
    command = _fake_pytest(tmp_path)
    for index in range(4):
        _run_shard(repo, receipts, command, index)
    capsys.readouterr()
    _check(repo, receipts)
    assert "not a {sha}.json" not in capsys.readouterr().err


def test_a_shard_out_of_range_is_refused(repo, receipts, tmp_path):
    with pytest.raises(SystemExit):
        _run_shard(repo, receipts, _fake_pytest(tmp_path), 4, 4)


# -- the runner -----------------------------------------------------------------

def _queue_job(tmp_path, repo):
    _git(repo, "switch", "-qc", "feature")
    (repo / "f.txt").write_text("f", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "f")
    _git(repo, "switch", "-q", "master")
    _git(repo, "merge", "--no-ff", "-qm", "merge f", "feature")
    sha = _git(repo, "rev-parse", "HEAD")
    q = queue_mod.Queue(tmp_path / "jobs.sqlite3")
    job = q.enqueue(repo, sha, "issue-1", "leader", SWEEP)
    q.claim()
    return q, q.get(job["id"])


class FakeTool:
    """The shard surface of tools/sweep.py, with ``cmd_run`` scripted."""

    def __init__(self, receipts, verdicts):
        self.receipts = receipts
        self.verdicts = verdicts  # index -> exit code
        self.ran = []
        self.DEFAULT_SHARDS = 4

    def shard_receipt_path(self, repo, sha, index, count):
        return sweep.shard_receipt_path(repo, sha, index, count, self.receipts)

    def is_green(self, data):
        return sweep.is_green(data)

    def assemble(self, repo, sha, count):
        return sweep.assemble(repo, sha, count, self.receipts)

    def shard_plan(self, repo, count):
        return [["x"]] * count

    def cmd_run(self, args):
        index, count = args.shard
        self.ran.append(index)
        code = self.verdicts.get(index, 0)
        if code == 2:
            return 2
        path = self.shard_receipt_path(args.repo, self.sha, index, count)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "commit": self.sha, "started_at": datetime.now(timezone.utc).isoformat(),
            "exit_code": code, "dirty": False, "seconds": 1.0,
            "counts": {"passed": 3, **({"failed": 1} if code else {})},
            "failures": [f"tests/test_{index}.py::t"] if code else []}))
        return code


def _runner(tmp_path, repo, verdicts):
    q, row = _queue_job(tmp_path, repo)
    tool = FakeTool(tmp_path / "receipts", verdicts)
    tool.sha = row["sha"]
    args = SimpleNamespace(repo=repo, branch=row["ref"], command="unused", receipts=None,
                           allow_dirty=False, priority=-1)
    return q, row, tool, args


def test_the_runner_passes_a_job_whose_shards_are_all_green(repo, tmp_path):
    q, row, tool, args = _runner(tmp_path, repo, {})
    queue_mod.run_shards(q, row["id"], row, tool, args, 4)
    done = q.get(row["id"])
    assert done["status"] == "passed"
    assert tool.ran == [0, 1, 2, 3]
    assert json.loads(Path(done["receipt"]).read_text())["counts"] == {"passed": 12}


def test_the_runner_reports_a_failure_when_its_shard_fails(repo, tmp_path):
    q, row, tool, args = _runner(tmp_path, repo, {1: 1})
    queue_mod.run_shards(q, row["id"], row, tool, args, 4)
    assert tool.ran == [0, 1], "the shards after the red one do not run"
    job = q.get(row["id"])
    # The first failure is measured once more (claunch-xavjh.4): queued again,
    # the failure kept in history with the assembled red receipt.
    assert job["status"] == "queued" and job["remeasures"] == 1
    history = json.loads(job["history"])
    receipt = json.loads(Path(history[0]["receipt"]).read_text())
    assert receipt["incomplete"] == [2, 3] and receipt["exit_code"] == 1


def test_a_remeasure_runs_only_the_shards_not_green_yet(repo, tmp_path):
    q, row, tool, args = _runner(tmp_path, repo, {1: 1})
    queue_mod.run_shards(q, row["id"], row, tool, args, 4)
    q.claim()
    tool.verdicts = {}
    tool.ran = []
    queue_mod.run_shards(q, row["id"], row, tool, args, 4)
    assert tool.ran == [1, 2, 3], "shard 0 was green at this sha and is not run again"
    job = q.get(row["id"])
    assert job["status"] == "passed"
    assert "intermittent" in job["detail"]


def test_a_shard_without_a_verdict_retries_the_job(repo, tmp_path):
    q, row, tool, args = _runner(tmp_path, repo, {2: 2})
    queue_mod.run_shards(q, row["id"], row, tool, args, 4)
    job = q.get(row["id"])
    assert job["status"] == "retry"
    assert job["detail"].startswith("shard 3/4:")
    assert tool.ran == [0, 1, 2]


def test_the_running_job_says_which_shard_it_is_on(repo, tmp_path):
    q, row, tool, args = _runner(tmp_path, repo, {})
    seen = []
    real = tool.cmd_run

    def spy(a):
        seen.append(q.get(row["id"])["detail"])
        return real(a)

    tool.cmd_run = spy
    queue_mod.run_shards(q, row["id"], row, tool, args, 4)
    assert seen == ["shard 1/4", "shard 2/4", "shard 3/4", "shard 4/4"]


def test_only_the_repository_command_is_sharded(repo, tmp_path):
    q, row = _queue_job(tmp_path, repo)
    tool = FakeTool(tmp_path / "receipts", {})
    assert queue_mod.shard_count(tool, row, repo) == 4
    assert queue_mod.shard_count(tool, {**row, "command": "pytest tests"}, repo) == 1
    old = SimpleNamespace(cmd_run=None)  # a snapshot tool from before shards
    assert queue_mod.shard_count(old, row, repo) == 1


# --------------------------------------------------------------------------- #
# a person's verdict from the window (claunch-az237.8, d3)
# --------------------------------------------------------------------------- #
_SKIP = {"verdict": "skip", "by": "user (web)", "at": "2026-11-23T00:00:00+00:00",
         "reason": ""}


def _judge_running(monkeypatch, verdict):
    """The grant the run holds reports ``verdict`` once the suite returns."""
    monkeypatch.setattr(sweep.test_window.WindowGrant, "verdict",
                        lambda self: verdict, raising=False)


def test_a_skipped_shard_files_a_green_shard_and_the_sweep_assembles_green(
    repo, receipts, tmp_path, monkeypatch
):
    """The red shard was skipped by a person; the remaining shards never ran
    (the runner stops them). The assembled receipt is green, says who, and
    does not count the shards that did not run against it."""
    command = _fake_pytest(tmp_path, red=True)
    commit = _git(repo, "rev-parse", "HEAD")
    red = next(i for i, shard in enumerate(sweep.shard_plan(repo, 4))
               if "tests/test_red.py" in shard)
    for index in range(red):
        assert _run_shard(repo, receipts, command, index) == 0
    _judge_running(monkeypatch, _SKIP)
    assert _run_shard(repo, receipts, command, red) == 0
    shard = json.loads(sweep.shard_receipt_path(repo, commit, red, 4, receipts).read_text())
    assert shard["human_verdict"] == _SKIP and shard["exit_code"] == 0
    assert shard["counts"]["failed"] == 1, "the counts stay what the suite printed"
    assert sweep.is_green(shard)

    assert _assemble(repo, receipts) == 0
    receipt = json.loads(sweep.receipt_path(repo, commit, receipts).read_text())
    assert receipt["human_verdict"] == _SKIP
    assert receipt["exit_code"] == 0 and sweep.is_green(receipt)
    assert receipt.get("incomplete", []) == list(range(red + 1, 4))
    assert _check(repo, receipts) == 0


def test_a_rejected_sweep_is_red_whatever_the_suite_said(repo, receipts, tmp_path,
                                                         monkeypatch, capsys):
    _judge_running(monkeypatch, {**_SKIP, "verdict": "reject"})
    commit = _git(repo, "rev-parse", "HEAD")
    assert sweep.main(["run", "--repo", str(repo), "--receipts", str(receipts),
                       "--command", f'"{sys.executable}" -c "print(\'3 passed in 0.1s\')"']) == 1
    receipt = json.loads(sweep.receipt_path(repo, commit, receipts).read_text())
    assert receipt["human_verdict"]["verdict"] == "reject" and receipt["exit_code"] == 1
    assert not sweep.is_green(receipt)
    assert _check(repo, receipts) == 1
    assert "HUMAN VERDICT: reject" in capsys.readouterr().out


def test_a_sweep_judged_in_the_queue_files_a_receipt_that_did_not_run(
    repo, receipts, tmp_path, monkeypatch
):
    def judged(cls, **kwargs):
        raise sweep.test_window.HumanVerdict(_SKIP)

    monkeypatch.setattr(sweep.test_window, "acquire", judged)
    tally = tmp_path / "ran.txt"
    commit = _git(repo, "rev-parse", "HEAD")
    assert sweep.main(["run", "--repo", str(repo), "--receipts", str(receipts),
                       "--command", f'"{sys.executable}" -c "open(r\'{tally}\', \'w\')"']) == 0
    assert not tally.exists(), "a judged waiter never runs the suite"
    receipt = json.loads(sweep.receipt_path(repo, commit, receipts).read_text())
    assert receipt["ran"] is False and receipt["counts"] == {}
    assert receipt["human_verdict"] == _SKIP
    assert _check(repo, receipts) == 0


class JudgingTool(FakeTool):
    """A snapshot whose sweep.py knows the verdict, with shard ``judged``
    ending under a person's verdict."""

    HUMAN_VERDICT = sweep.HUMAN_VERDICT

    def __init__(self, receipts, judged, verdict):
        super().__init__(receipts, {judged: 1 if verdict == "reject" else 0})
        self.judged, self.verdict = judged, verdict

    def human_verdict(self, data):
        return sweep.human_verdict(data)

    def cmd_run(self, args):
        code = super().cmd_run(args)
        index, count = args.shard
        if index == self.judged:
            path = self.shard_receipt_path(args.repo, self.sha, index, count)
            data = json.loads(path.read_text())
            data[sweep.HUMAN_VERDICT] = {**_SKIP, "verdict": self.verdict}
            path.write_text(json.dumps(data))
        return code


def _judging_runner(tmp_path, repo, judged, verdict):
    q, row = _queue_job(tmp_path, repo)
    tool = JudgingTool(tmp_path / "receipts", judged, verdict)
    tool.sha = row["sha"]
    args = SimpleNamespace(repo=repo, branch=row["ref"], command="unused", receipts=None,
                           allow_dirty=False, priority=-1)
    return q, row, tool, args


def test_a_skipped_shard_ends_the_job_skipped_and_the_rest_do_not_run(repo, tmp_path):
    q, row, tool, args = _judging_runner(tmp_path, repo, 1, "skip")
    queue_mod.run_shards(q, row["id"], row, tool, args, 4)
    assert tool.ran == [0, 1], "one shard's verdict is the job's"
    job = q.get(row["id"])
    assert job["status"] == "skipped"
    assert job["detail"] == "HUMAN VERDICT skip by user (web)"
    receipt = json.loads(Path(job["receipt"]).read_text())
    assert receipt["human_verdict"]["verdict"] == "skip" and receipt["exit_code"] == 0
    assert "skipped" in queue_mod.NOTIFIED


def test_a_rejected_shard_fails_the_job_without_a_remeasure(repo, tmp_path):
    q, row, tool, args = _judging_runner(tmp_path, repo, 0, "reject")
    queue_mod.run_shards(q, row["id"], row, tool, args, 4)
    assert tool.ran == [0]
    job = q.get(row["id"])
    assert job["status"] == "failed" and job["remeasures"] == 0
    assert json.loads(job["detail"]) == ["tests/test_0.py::t"]


def test_a_snapshot_without_the_verdict_reader_runs_as_before(repo, tmp_path):
    """An old sha's sweep.py has no ``human_verdict``: the marker is not read."""
    q, row, tool, args = _runner(tmp_path, repo, {})
    assert queue_mod.human_verdict(tool, {sweep.HUMAN_VERDICT: _SKIP}) is None
    queue_mod.run_shards(q, row["id"], row, tool, args, 4)
    assert q.get(row["id"])["status"] == "passed"



# -- a shard a pool worker ran, with its platform's known failures --------------

def _pool_remote(failed: int, excluded: list, passed: int = 3) -> dict:
    """A pool worker's result as the scheduler hands it over (claunch-i5bqz.5):
    the output keeps every failure, ``pool.baseline`` names the known ones it
    took out of the verdict (exit 1 became 0 when nothing else failed)."""
    lines = [f"FAILED tests/test_m0{i}.py::test_k - AssertionError" for i in range(failed)]
    lines.append(f"{failed} failed, {passed} passed in 0.1s")
    counted = [] if failed == len(excluded) else ["tests/test_m09.py::test_new"]
    return {"exit_code": 0 if not counted else 1, "output": "\n".join(lines) + "\n",
            "junit": None, "machine": "pool:w1", "platform": "windows-py3.12",
            "python": "3.12.4", "recipe": "commit", "tree": "t" * 40, "duration": 0.1,
            "argv": ["python", "-m", "pytest"], "worker": "w1", "worker_id": "w-1",
            "pool": {"job_id": "g-1.1", "kind": "shard", "outcome": "passed",
                     "baseline": {"key": "claunch/windows-py3.12", "commit": "b" * 40,
                                  "raw_exit_code": 1, "excluded": excluded,
                                  "counted": counted, "skipped": None}}}


def _mixed(monkeypatch, remote: dict):
    """Shard 0 is lent to a pool worker; the others run here."""
    for key in (sweep.test_window.WINDOW_GRANT_ENV, sweep.test_window.WINDOW_CLASS_ENV,
                sweep.test_window.WINDOW_WORKERS_ENV):
        monkeypatch.delenv(key, raising=False)
    calls = []

    def acquire(cls, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise sweep.test_window.RemoteResult(remote)
        return sweep.test_window.WindowGrant(cls, f"g-{len(calls)}", 1, "test", 0.0, None)

    monkeypatch.setattr(sweep.test_window, "acquire", acquire)


def test_known_failures_on_a_worker_shard_leave_the_commit_receipt_green(
        repo, receipts, tmp_path, monkeypatch):
    excluded = ["tests/test_m00.py::test_k", "tests/test_m01.py::test_k"]
    _mixed(monkeypatch, _pool_remote(2, excluded))
    command = _fake_pytest(tmp_path)
    commit = _git(repo, "rev-parse", "HEAD")
    for index in range(4):
        assert _run_shard(repo, receipts, command, index) == 0
    shard0 = json.loads(sweep.shard_receipt_path(repo, commit, 0, 4, receipts).read_text())
    # Every failure stays on the receipt; the known ones are named beside them.
    assert shard0["counts"]["failed"] == 2 and len(shard0["failures"]) == 2
    assert shard0["known_failures"] == {"excluded": 2, "nodeids": excluded,
                                        "key": "claunch/windows-py3.12", "commit": "b" * 40}
    assert sweep.is_green(shard0)
    local = json.loads(sweep.shard_receipt_path(repo, commit, 1, 4, receipts).read_text())
    assert "known_failures" not in local and sweep.is_green(local)

    assert _assemble(repo, receipts) == 0
    receipt = json.loads(sweep.receipt_path(repo, commit, receipts).read_text())
    assert receipt["counts"]["failed"] == 2
    assert receipt["known_failures"]["excluded"] == 2
    assert receipt["known_failures"]["keys"] == ["claunch/windows-py3.12"]
    # Read again as the gates read it (check, merge_ready via find_receipt_by_tree).
    assert sweep.is_green(receipt)
    assert _check(repo, receipts) == 0


def test_run_and_check_summaries_name_the_known_failures_they_excluded(
        repo, receipts, tmp_path, monkeypatch, capsys):
    """The shard run's receipt summary and check's green line carry the
    same note as describe and merge_ready (claunch-i5bqz.14)."""
    excluded = ["tests/test_m00.py::test_k", "tests/test_m01.py::test_k"]
    _mixed(monkeypatch, _pool_remote(2, excluded))
    command = _fake_pytest(tmp_path)
    note = "2 known failure(s) excluded (baseline claunch/windows-py3.12)"
    capsys.readouterr()
    assert _run_shard(repo, receipts, command, 0) == 0
    run_out = capsys.readouterr().out
    receipt_line = run_out[run_out.index("receipt: "):]
    assert f"\n  {note}" in receipt_line
    for index in range(1, 4):
        assert _run_shard(repo, receipts, command, index) == 0
    assert note not in capsys.readouterr().out
    assert _assemble(repo, receipts) == 0
    assembled = capsys.readouterr().out.splitlines()
    shards = next(i for i, line in enumerate(assembled) if " from 4 shard(s)" in line)
    assert assembled[shards + 1] == f"  {note}"
    assert _check(repo, receipts) == 0
    lines = capsys.readouterr().out.splitlines()
    green = next(i for i, line in enumerate(lines) if " green: " in line)
    assert lines[green + 1] == f"  {note}"
    assert lines[green + 2].startswith("command: ")


def test_run_and_check_summaries_without_known_failures_add_no_note(
        repo, receipts, tmp_path, capsys, local_sweep_grant):
    command = _fake_pytest(tmp_path)
    capsys.readouterr()
    for index in range(4):
        assert _run_shard(repo, receipts, command, index) == 0
    assert _assemble(repo, receipts) == 0
    assembled = capsys.readouterr().out
    assert "known failure" not in assembled and " from 4 shard(s)" in assembled
    assert _check(repo, receipts) == 0
    out = capsys.readouterr().out
    assert "known failure" not in out
    lines = out.splitlines()
    green = next(i for i, line in enumerate(lines) if " green: " in line)
    assert lines[green + 1].startswith("command: ")


def test_an_unknown_failure_on_a_worker_shard_keeps_the_commit_receipt_red(
        repo, receipts, tmp_path, monkeypatch):
    excluded = ["tests/test_m00.py::test_k", "tests/test_m01.py::test_k"]
    _mixed(monkeypatch, _pool_remote(3, excluded))
    command = _fake_pytest(tmp_path)
    commit = _git(repo, "rev-parse", "HEAD")
    assert _run_shard(repo, receipts, command, 0) == 1
    for index in range(1, 4):
        assert _run_shard(repo, receipts, command, index) == 0
    shard0 = json.loads(sweep.shard_receipt_path(repo, commit, 0, 4, receipts).read_text())
    assert shard0["known_failures"]["excluded"] == 2 and not sweep.is_green(shard0)
    assert _assemble(repo, receipts) == 1
    receipt = json.loads(sweep.receipt_path(repo, commit, receipts).read_text())
    assert not sweep.is_green(receipt) and _check(repo, receipts) == 1


def test_a_receipt_without_known_failures_is_judged_as_before():
    base = {"dirty": False, "exit_code": 0}
    assert sweep.is_green({**base, "counts": {"passed": 3}})
    assert not sweep.is_green({**base, "counts": {"passed": 3, "failed": 1}})
    assert not sweep.is_green({**base, "counts": {"passed": 3, "error": 1}})
    # A count the known failures do not cover is red, and so is one they over-cover.
    known = {"known_failures": {"excluded": 1}}
    assert sweep.is_green({**base, **known, "counts": {"failed": 1}})
    assert not sweep.is_green({**base, **known, "counts": {"failed": 2}})
    assert not sweep.is_green({**base, **known, "counts": {"passed": 1}})
    assert not sweep.is_green({**base, "exit_code": 1, **known, "counts": {"failed": 1}})
    # A pool result whose exclusion was skipped carries none.
    window = {"borrowed": {"pool": {"baseline": {"excluded": ["a"], "skipped": "no junit"}}}}
    assert sweep.known_failures_of(window) is None
    assert sweep.known_failures_of({"borrowed": {"pool": {}}}) is None
    assert sweep.known_failures_of(None) is None


def test_a_string_known_failures_takes_nothing_out(repo, receipts, tmp_path):
    """A targeted receipt keeps its ``--known-failures`` file path under the
    same key (claunch-wuaup). That string is not the pool's record: it is
    judged as a receipt without known failures, and reading it does not
    raise (claunch-i5bqz.13)."""
    base = {"dirty": False, "exit_code": 0, "known_failures": "tests/known.txt"}
    assert sweep.is_green({**base, "counts": {"passed": 3}})
    assert not sweep.is_green({**base, "counts": {"passed": 3, "failed": 1}})
    assert sweep._known_excluded(base) == 0
    for odd in (["a"], 3, None):
        assert sweep._known_excluded({"known_failures": odd}) == 0

    # The shard merge gathers only the pool's records: a shard receipt
    # carrying a string assembles as one without known failures.
    command = _fake_pytest(tmp_path)
    commit = _git(repo, "rev-parse", "HEAD")
    for index in range(4):
        assert _run_shard(repo, receipts, command, index) == 0
    path = sweep.shard_receipt_path(repo, commit, 0, 4, receipts)
    shard0 = json.loads(path.read_text())
    shard0["known_failures"] = "tests/known.txt"
    path.write_text(json.dumps(shard0))
    assert _assemble(repo, receipts) == 0
    receipt = json.loads(sweep.receipt_path(repo, commit, receipts).read_text())
    assert "known_failures" not in receipt and sweep.is_green(receipt)
