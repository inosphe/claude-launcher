"""Merge train shadow mode (claunch-ary2g.1.2): store, verdicts, runner, clock, CLI.

The train tool (``tools/preview_land.py --train``, claunch-ary2g.1.1) is
replaced at its one subprocess boundary: a fake runner for the unit tests, a
fake ``tools/preview_land.py`` in a scratch git repository for the
integration tests. The tool's output follows the .1.2 INTERFACE CONTRACT:
``train: <n> <ref> -> <tree> exit <code>``.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher import merge_train, merge_train_cli, test_window
from claude_launcher.daemon import merge_train as clock_mod

BASE = "b" * 40
BASE2 = "c" * 40
TIP_A, TIP_B, TIP_C = "a1" * 20, "a2" * 20, "a3" * 20
REPO = "/repo/.git"


def rows(*items):
    return [{"issue": i, "tip": t, "seq": n, "branch": f"br-{i}", "status": s, "leader": "s29"}
            for n, (i, t, s) in enumerate(items, 1)]


def line(n, ref, tree, code):
    return f"train: {n} {ref or '-'} -> {tree or '-'} exit {code}"


@pytest.fixture
def store(tmp_path):
    return merge_train.Store(tmp_path / "mt.sqlite3")


def states(store):
    return {c["issue"]: c["state"] for c in store.status(REPO)["candidates"]}


# --- the tool's output and the verdicts -----------------------------------

def test_parse_lines_reads_contract_lines_and_dashes():
    text = "\n".join(["noise", line(1, "refs/claunch/train/x/1", "t1", 0),
                      line(2, None, "t2", 1), line(3, None, None, 3)])
    assert merge_train.parse_lines(text) == [
        {"n": 1, "ref": "refs/claunch/train/x/1", "tree": "t1", "exit": 0},
        {"n": 2, "ref": None, "tree": "t2", "exit": 1},
        {"n": 3, "ref": None, "tree": None, "exit": 3},
    ]


MEMBERS = [{"issue": "A", "tip": TIP_A}, {"issue": "B", "tip": TIP_B}, {"issue": "C", "tip": TIP_C}]


def test_judge_red_is_attributed_to_the_first_failed_prefix_and_stops():
    v = merge_train.judge(MEMBERS, merge_train.parse_lines(
        "\n".join([line(1, "r1", "t1", 0), line(2, None, "t2", 1)])), 1)
    assert [x["verdict"] for x in v] == ["green", "red", "queued"]
    assert v[1]["note"] == "prefix 2 failed; prefix 1 passed"
    assert "stopped at prefix 2" in v[2]["note"]


def test_judge_conflict_and_cannot_run():
    v = merge_train.judge(MEMBERS, merge_train.parse_lines(line(1, None, None, 3)), 3)
    assert [x["verdict"] for x in v] == ["conflict", "queued", "queued"]
    v = merge_train.judge(MEMBERS, [], 2)
    assert {x["verdict"] for x in v} == {"queued"}
    assert v[0]["note"] == "tool could not run (exit 2)"


def test_train_argv_follows_the_contract():
    assert merge_train.train_argv(["tool"], BASE, [TIP_A, TIP_B], "/s") == [
        "tool", "--train", "--base", BASE, "--branch", TIP_A, "--branch", TIP_B, "--scratch", "/s"]


# --- reconcile: queued, invalid, stale, left ------------------------------

def test_reconcile_queues_unsettled_rows_in_seq_order(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(
        ("A", TIP_A, "requested"), ("B", TIP_B, "deferred"), ("X", TIP_C, "landed")))
    cands = store.status(REPO)["candidates"]
    assert [(c["issue"], c["pos"], c["state"]) for c in cands] == [("A", 1, "queued"),
                                                                   ("B", 2, "queued")]


def test_repush_goes_to_the_back_of_the_queue(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested"),
                                                      ("B", TIP_B, "requested")))
    later = [{"issue": "A", "tip": TIP_A, "seq": 9, "status": "requested"},
             {"issue": "B", "tip": TIP_B, "seq": 2, "status": "requested"}]
    store.reconcile(REPO, "/co", "master", BASE, later)
    assert [c["issue"] for c in store.status(REPO)["candidates"]] == ["B", "A"]


def _measure(store, output, code, length=3):
    members = store.next_members(REPO, BASE, length)
    train = store.begin(REPO, BASE, members)
    store.finish(train["id"], code, output)
    return train


def test_tip_change_marks_invalid_and_cancels_the_running_train(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested"),
                                                      ("B", TIP_B, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    cancel = store.reconcile(REPO, "/co", "master", BASE,
                             rows(("A", TIP_C, "requested"), ("B", TIP_B, "requested")))
    assert cancel == [train["id"]]
    assert store.train(train["id"])["status"] == "cancelled"
    assert states(store) == {"A": "invalid", "B": "queued"}
    a = store.status(REPO)["candidates"][0]
    assert a["tip"] == TIP_C and "after the request" in a["note"]
    # the cancelled train's late result changes nothing
    assert store.finish(train["id"], 0, line(1, "r", "t", 0)) == []
    assert states(store) == {"A": "invalid", "B": "queued"}


def test_base_move_makes_green_stale_and_cancels_a_running_train(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested")))
    _measure(store, line(1, "r1", "t1", 0), 0)
    assert states(store) == {"A": "green"}
    store.reconcile(REPO, "/co", "master", BASE2, rows(("A", TIP_A, "requested"),
                                                       ("B", TIP_B, "requested")))
    assert states(store) == {"A": "stale", "B": "queued"}
    train = store.begin(REPO, BASE2, store.next_members(REPO, BASE2))
    assert store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested"),
                                                             ("B", TIP_B, "requested"))) == [train["id"]]
    assert states(store) == {"A": "stale", "B": "stale"}


def test_settled_or_removed_rows_leave_with_an_event(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested")))
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "landed")))
    assert states(store) == {}
    assert store.events(REPO)[0]["state"] == "left"


# --- verdicts recorded by finish -------------------------------------------

def test_green_prefix_red_attribution_and_one_auto_remeasure(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(
        ("A", TIP_A, "requested"), ("B", TIP_B, "waiting"), ("C", TIP_C, "requested")))
    out = "\n".join([line(1, f"refs/claunch/train/{BASE}/1", "t1", 0), line(2, None, "t2", 1)])
    _measure(store, out, 1)
    # B red once: measured again first; C was not measured
    assert states(store) == {"A": "green", "B": "queued", "C": "queued"}
    _measure(store, out, 1)
    assert states(store) == {"A": "green", "B": "red", "C": "queued"}
    # red is out of the next train; A (green) stays in front of C as the prefix
    assert [m["issue"] for m in store.next_members(REPO, BASE)] == ["A", "C"]


def test_conflict_sticks_until_the_tip_changes(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested"),
                                                      ("B", TIP_B, "requested")))
    _measure(store, line(1, None, None, 3), 3)
    assert states(store) == {"A": "conflict", "B": "queued"}
    assert [m["issue"] for m in store.next_members(REPO, BASE)] == ["B"]
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_C, "requested"),
                                                      ("B", TIP_B, "requested")))
    assert states(store)["A"] == "invalid"


def test_nothing_to_measure_when_every_member_is_green(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested")))
    _measure(store, line(1, "r", "t", 0), 0)
    assert store.next_members(REPO, BASE) == []


def test_ready_is_the_green_prefix_on_the_current_tip(store):
    store.reconcile(REPO, "/co", "master", BASE, rows(
        ("A", TIP_A, "requested"), ("B", TIP_B, "requested"), ("C", TIP_C, "requested")))
    _measure(store, "\n".join([line(1, "r1", "t1", 0), line(2, None, None, 3)]), 3)
    assert [r["issue"] for r in store.ready(current_base=lambda co, t: BASE)] == ["A"]
    assert store.ready(current_base=lambda co, t: BASE2) == []
    assert store.ready(current_base=lambda co, t: BASE)[0] == {
        "repo": REPO, "issue": "A", "tip": TIP_A, "train_ref": "r1", "tree": "t1", "base": BASE}


# --- the runner: one grant, one tool call, a receipt -----------------------

class FakeGrant:
    def __init__(self):
        self.grant_id, self.advisory_n, self.wait_seconds = "g1", 2, 0.0
        self.released = False
        self.cls = test_window.TARGETED

    child_env = test_window.WindowGrant.child_env

    def release(self):
        self.released = True


def test_run_train_takes_one_targeted_grant_and_calls_the_tool_once(store, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUNCH_SESSION", "should-not-reach-the-tool")
    monkeypatch.setenv("PYTHON_GIL", "0")
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested"),
                                                              ("B", TIP_B, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    grants, calls = [], []

    def acquire(cls, **kw):
        grants.append((cls, kw))
        g = FakeGrant()
        grants.append(g)
        return g

    def runner(argv, **kw):
        calls.append((argv, kw))
        return SimpleNamespace(returncode=0, stdout="\n".join(
            [line(1, "r1", "t1", 0), line(2, "r2", "t2", 0)]), stderr="")

    receipt = merge_train.run_train(store, train["id"], str(tmp_path / "s"), command=["tool"],
                                    tool_runner=runner, acquire=acquire,
                                    ensure=lambda *a: True)
    assert len(calls) == 1 and grants[0][0] == test_window.TARGETED
    assert grants[0][1]["session"] is None and grants[1].released
    argv, kw = calls[0]
    assert argv[:4] == ["tool", "--train", "--base", BASE]
    assert argv[4:8] == ["--branch", TIP_A, "--branch", TIP_B]
    env = kw["env"]
    assert env[test_window.WINDOW_GRANT_ENV] == "g1"
    assert env[test_window.WINDOW_REQUESTED_BY_ENV] == merge_train.PRINCIPAL
    assert test_window.WINDOW_REPORT_ENV not in env
    assert "CLAUNCH_SESSION" not in env and "PYTHON_GIL" not in env
    assert receipt["exit"] == 0 and Path(merge_train.receipt_path(str(tmp_path / "s"),
                                                                  train["id"])).is_file()
    assert states(store) == {"A": "green", "B": "green"}


def test_run_train_without_a_grant_or_a_commit_puts_members_back(store, tmp_path):
    store.reconcile(REPO, str(tmp_path), "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))

    def refuse(cls, **kw):
        raise test_window.WindowUnavailable("busy")

    r = merge_train.run_train(store, train["id"], str(tmp_path), acquire=refuse,
                              ensure=lambda *a: True,
                              tool_runner=lambda *a, **k: pytest.fail("tool ran"))
    assert r["exit"] == 2 and states(store) == {"A": "queued"}
    assert store.train(train["id"])["status"] == "failed"
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    r = merge_train.run_train(store, train["id"], str(tmp_path), ensure=lambda *a: False,
                              acquire=lambda *a, **k: pytest.fail("grant taken"))
    assert "cannot resolve" in r["output_tail"] and states(store) == {"A": "queued"}


def test_run_tool_timeout_and_missing_binary_are_exit_2(tmp_path):
    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1)

    assert merge_train.run_tool(["x"], cwd=str(tmp_path), runner=slow)["exit"] == 2
    assert merge_train.run_tool(["/no/such/tool"], cwd=str(tmp_path))["exit"] == 2


# --- restart: recompute from the receipt or the queue ----------------------

def test_recover_applies_a_receipt_left_by_a_dead_runner(store, tmp_path):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    merge_train.receipt_path(str(tmp_path), train["id"]).write_text(json.dumps(
        {"exit": 0, "lines": [{"n": 1, "ref": "r1", "tree": "t1", "exit": 0}]}))
    assert merge_train.recover(store, train, str(tmp_path)) == "applied"
    assert states(store) == {"A": "green"}


def test_recover_without_a_receipt_requeues(store, tmp_path):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested")))
    train = store.begin(REPO, BASE, store.next_members(REPO, BASE))
    assert merge_train.recover(store, train, str(tmp_path)) == "requeued"
    assert states(store) == {"A": "queued"}
    assert store.train(train["id"])["status"] == "cancelled"


# --- the clock ---------------------------------------------------------------

class FakeProc:
    def __init__(self, pid):
        self.pid = pid

    def poll(self):
        return None


def make_clock(store, tmp_path, groups, *, alive, base=lambda co, t: BASE, supports=True):
    spawned, stopped = [], []

    def spawn(argv, env):
        spawned.append(argv)
        return FakeProc(1000 + len(spawned))

    clock = clock_mod.Clock(
        None, store=store, requests=lambda: groups, spawn=spawn, alive=alive,
        stop=stopped.append, base_of=base, supports=lambda co: supports,
        prune=lambda *a: [], cfg={"merge_train_shadow": True, "merge_train_length": 2},
        scratch=tmp_path / "scratch")
    return clock, spawned, stopped


def test_clock_runs_one_train_at_a_time_and_recovers_after_restart(store, tmp_path):
    groups = {REPO: {"checkout": str(tmp_path), "rows": rows(
        ("A", TIP_A, "requested"), ("B", TIP_B, "requested"), ("C", TIP_C, "requested"))}}
    live = {"pid": True}
    clock, spawned, _ = make_clock(store, tmp_path, groups, alive=lambda pid: live["pid"])
    asyncio.run(clock.tick())
    assert len(spawned) == 1
    argv = spawned[0]
    assert "run-one" in argv and argv[argv.index("--database") + 1] == str(store.database)
    assert states(store) == {"A": "measuring", "B": "measuring", "C": "queued"}
    asyncio.run(clock.tick())
    assert len(spawned) == 1  # one train, one grant: nothing else starts
    # a new clock (daemon restart) finds the runner dead and no receipt
    live["pid"] = False
    clock2, spawned2, _ = make_clock(store, tmp_path, groups, alive=lambda pid: False)
    asyncio.run(clock2.tick())
    assert len(spawned2) == 1  # requeued and measured again
    assert len(store.running()) == 1


def test_clock_stops_a_runner_when_the_base_moves(store, tmp_path):
    groups = {REPO: {"checkout": str(tmp_path), "rows": rows(("A", TIP_A, "requested"))}}
    base = {"sha": BASE}
    clock, spawned, stopped = make_clock(store, tmp_path, groups, alive=lambda pid: True,
                                         base=lambda co, t: base["sha"])
    asyncio.run(clock.tick())
    base["sha"] = BASE2
    asyncio.run(clock.tick())
    assert stopped == [1001]
    assert len(spawned) == 2 and store.running()[0]["base"] == BASE2


def test_clock_skips_a_checkout_without_train_mode(store, tmp_path):
    groups = {REPO: {"checkout": str(tmp_path), "rows": rows(("A", TIP_A, "requested"))}}
    clock, spawned, _ = make_clock(store, tmp_path, groups, alive=lambda pid: True,
                                   supports=False)
    asyncio.run(clock.tick())
    assert spawned == [] and states(store) == {}
    assert "no --train" in store.status()["repos"][0]["note"]


def test_clock_is_off_when_the_setting_is_off(store, tmp_path):
    groups = {REPO: {"checkout": str(tmp_path), "rows": rows(("A", TIP_A, "requested"))}}
    clock, spawned, _ = make_clock(store, tmp_path, groups, alive=lambda pid: True)
    clock.cfg = {"merge_train_shadow": False}
    asyncio.run(clock.tick())
    assert spawned == []


def test_collect_requests_reads_leader_runs_only():
    manager = SimpleNamespace(list=lambda: [SimpleNamespace(
        sdef=SimpleNamespace(name="s29", cwd="/co", project=""), archived_at=None,
        exited=False)])
    mesh = SimpleNamespace(meshes_for_session=lambda n: [{"roles": ["leader"]}])
    runs = [{"workflow": "improv-leader-v2", "landing": [
                {"issue": "A", "tip": TIP_A, "seq": 3, "branch": "x", "status": "waiting"}]},
            {"workflow": "improv-worker-v2", "landing": [{"issue": "Z", "tip": TIP_C}]}]
    out = clock_mod.collect_requests(manager, mesh, runs_of=lambda cwd, s: runs,
                                     common_of=lambda cwd: REPO)
    assert out == {REPO: {"checkout": "/co", "rows": [
        {"issue": "A", "tip": TIP_A, "seq": 3, "branch": "x", "status": "waiting",
         "leader": "s29", "at": ""}]}}


# --- CLI -------------------------------------------------------------------

def test_cli_status_and_ready_json(store, capsys, monkeypatch):
    store.reconcile(REPO, "/co", "master", BASE, rows(("A", TIP_A, "requested")))
    _measure(store, line(1, "r1", "t1", 0), 0)
    assert merge_train_cli.main(["status", "--json", "--database", str(store.database)]) == 0
    body = json.loads(capsys.readouterr().out)
    row = body["candidates"][0]
    assert {k: row[k] for k in ("issue", "tip", "pos", "state", "base", "measured_tree")} == {
        "issue": "A", "tip": TIP_A, "pos": 1, "state": "green", "base": BASE,
        "measured_tree": "t1"}
    assert body["shadow"] is True and "receipt" in row and "note" in row
    monkeypatch.setattr(merge_train, "rev", lambda co, t: BASE)
    assert merge_train_cli.main(["ready", "--json", "--database", str(store.database)]) == 0
    assert [r["issue"] for r in json.loads(capsys.readouterr().out)] == ["A"]


def test_claunch_merge_train_is_registered(store, capsys):
    from claude_launcher import cli

    try:
        code = cli.main(["merge-train", "status", "--database", str(store.database)])
    except SystemExit as exc:
        code = exc.code
    assert code in (0, None)
    assert "no candidates" in capsys.readouterr().out


# --- integration: a scratch repository and a fake train tool ---------------

def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


FAKE_TOOL = textwrap.dedent('''
    import subprocess, sys
    # the train mode marker merge_train.supports_train looks for: "--train"
    args = sys.argv[1:]
    base = args[args.index("--base") + 1]
    tips = [args[i + 1] for i, a in enumerate(args) if a == "--branch"]
    for n, tip in enumerate(tips, 1):
        ref = f"refs/claunch/train/{base}/{n}"
        subprocess.run(["git", "update-ref", ref, tip], check=True)
        print(f"train: {n} {ref} -> {'%040d' % n} exit 0")
''')


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "master")
    git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "0")
    (r / "tools").mkdir()
    (r / "tools" / "preview_land.py").write_text(FAKE_TOOL)
    return r


def test_integration_run_train_with_a_real_subprocess(store, repo, tmp_path):
    base = git(repo, "rev-parse", "master")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty",
        "-m", "a")
    tip = git(repo, "rev-parse", "HEAD")
    assert merge_train.supports_train(str(repo))
    store.reconcile(REPO, str(repo), "master", base, rows(("A", tip, "requested")))
    train = store.begin(REPO, base, store.next_members(REPO, base))
    r = merge_train.run_train(store, train["id"], str(tmp_path / "s"),
                              command=[sys.executable, "tools/preview_land.py"],
                              acquire=lambda cls, **kw: FakeGrant())
    assert r["exit"] == 0, r["output_tail"]
    assert states(store) == {"A": "green"}
    assert store.status(REPO)["candidates"][0]["ref"] == f"refs/claunch/train/{base}/1"


def test_prune_train_refs_keeps_only_bases_in_use(repo):
    head = git(repo, "rev-parse", "HEAD")
    for b in (BASE, BASE2):
        git(repo, "update-ref", f"refs/claunch/train/{b}/1", head)
    gone = merge_train.prune_train_refs(str(repo), {BASE2})
    assert gone == [f"refs/claunch/train/{BASE}/1"]
    assert git(repo, "for-each-ref", "--format=%(refname)", "refs/claunch/train") == \
        f"refs/claunch/train/{BASE2}/1"


def test_ensure_commit_fetches_a_tip_only_the_remote_has(tmp_path, repo):
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
    git(repo, "checkout", "-q", "-b", "feat")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty",
        "-m", "f")
    tip = git(repo, "rev-parse", "HEAD")
    assert merge_train.rev(str(clone), tip) is None
    assert merge_train.ensure_commit(str(clone), tip, "feat")
    assert not merge_train.ensure_commit(str(clone), "d" * 40, "")
