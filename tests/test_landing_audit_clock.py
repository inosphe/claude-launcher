"""The landing audit on the daemon's clock (claunch-te1s5).

The audit itself is held in ``tests/test_landing_audit.py``; these tests hold
what the clock does with its report: which rows it writes (and only when the
setting allows it), that the same pull request is written once, that a
``closed`` row is never settled, and that a sweep holder pauses the pass. The
audit and the queue writes are arguments of the clock, so nothing here touches
``gh`` or a run slot.
"""
from __future__ import annotations

from types import SimpleNamespace

from claude_launcher.daemon import landing_audit_clock as clk

REPO = "/repo/.git"
TIP = "a" * 40
TIP2 = "b" * 40


def _report(**kw):
    report = {
        "status": "findings",
        "row_missing": [],
        "row_missing_complete": True,
        "row_stale_closed": [],
        "row_stale_base": [],
        "row_base_info": [],
        "rows_settled": [],
        "cannot_tell": {},
    }
    report.update(kw)
    return report


def _pr(number=7, tag="br"):
    return {"number": number, "headRefName": f"head-{number}",
            "headRefOid": TIP, "baseRefName": "master"}


def _queues(rows=None, scope="s29@main"):
    return {REPO: {"checkout": "/co", "runs": [
        {"session": "s29", "cwd": "/co", "scope": scope, "rows": list(rows or [])}]}}


def _clock(report, queues=None, *, enqueue=True, cfg=None, window=None):
    calls = []

    def apply(op, run, **kw):
        calls.append((op, run["scope"], kw))

    cfg = dict({"landing_audit_clock": True, "landing_audit_enqueue": enqueue},
               **(cfg or {}))
    clock = clk.Clock(None, cfg=cfg, window=window, queues=lambda: queues or _queues(),
                      audit=lambda checkout, base="master": report, apply=apply)
    return clock, calls


# --------------------------------------------------------------------------- #
# the pure parts
# --------------------------------------------------------------------------- #
def test_a_missing_pr_becomes_a_requested_row_keyed_by_its_number():
    items = clk.missing_items(_report(row_missing=[_pr()]), [])
    assert items == [{
        "issue": "pr-7", "branch": "head-7", "tip": TIP,
        "requested_by": "daemon:landing_audit", "pr_number": 7, "base": "master",
        "medium": "pr", "note": "landing_audit: open pull request with no landing row",
    }]


def test_an_incomplete_list_writes_nothing():
    # A scope or the forge could not be read: a row built from this list could
    # revive an already-landed PR.
    assert clk.missing_items(_report(row_missing=[_pr()], row_missing_complete=False),
                             []) == []


def test_a_pr_number_the_queue_already_names_is_not_written_again():
    rows = [{"issue": "claunch-x", "pr_number": 7, "status": "waiting"}]
    assert clk.missing_items(_report(row_missing=[_pr()]), rows) == []


def test_a_pr_without_a_tip_is_not_written():
    pr = dict(_pr(), headRefOid="")
    assert clk.missing_items(_report(row_missing=[pr]), []) == []


def test_only_a_merged_row_of_this_scope_settles():
    report = _report(row_stale_closed=[
        {"scope": "s29@main", "issue": "A", "pr_number": 1, "status": "waiting",
         "label": "merged"},
        {"scope": "s29@main", "issue": "B", "pr_number": 2, "status": "waiting",
         "label": "closed"},
        {"scope": "other@main", "issue": "C", "pr_number": 3, "status": "waiting",
         "label": "merged"},
        {"scope": "s29@main", "issue": "D", "pr_number": 4, "status": "landed",
         "label": "merged"},
    ])
    assert [r["issue"] for r in clk.merged_rows(report, "s29@main")] == ["A"]


# --------------------------------------------------------------------------- #
# one pass
# --------------------------------------------------------------------------- #
def test_with_the_setting_on_a_missing_pr_is_pushed_with_its_tip():
    clock, calls = _clock(_report(row_missing=[_pr()]))
    record = clock.pass_once()
    assert [c[0] for c in calls] == ["push"]
    op, scope, kw = calls[0]
    assert scope == "s29@main"
    assert kw["item"]["issue"] == "pr-7" and kw["item"]["tip"] == TIP
    assert record["repos"][REPO]["runs"]["s29@main"]["pushed"] == ["pr-7"]
    assert record["repos"][REPO]["row_missing"] == [7]


def test_the_same_pr_is_pushed_once_across_passes():
    pushed = []

    def apply(op, run, **kw):
        pushed.append(kw["item"])
        run["rows"].append(dict(kw["item"], status="requested"))

    queues = _queues()
    clock = clk.Clock(None, cfg={"landing_audit_enqueue": True}, queues=lambda: queues,
                      audit=lambda checkout, base="master": _report(row_missing=[_pr()]),
                      apply=apply)
    clock.pass_once()
    clock.pass_once()
    assert [i["issue"] for i in pushed] == ["pr-7"]


def test_with_the_setting_off_nothing_is_pushed_but_a_merged_row_still_settles():
    report = _report(row_missing=[_pr()], row_stale_closed=[
        {"scope": "s29@main", "issue": "A", "pr_number": 1, "status": "waiting",
         "label": "merged"}])
    clock, calls = _clock(report, enqueue=False)
    record = clock.pass_once()
    assert [c[0] for c in calls] == ["set"]
    assert calls[0][2] == {"key": "A", "fields": {"status": "landed"}}
    assert record["repos"][REPO]["runs"]["s29@main"]["pushed"] == []
    assert record["repos"][REPO]["runs"]["s29@main"]["settled"] == ["A"]


def test_a_closed_or_cannot_tell_report_writes_nothing():
    report = _report(status="cannot_tell", row_missing_complete=False,
                     row_stale_closed=[{"scope": "s29@main", "issue": "B", "pr_number": 2,
                                        "status": "waiting", "label": "closed"}],
                     cannot_tell={"gh": "gh exited 1"})
    clock, calls = _clock(report)
    record = clock.pass_once()
    assert calls == []
    assert record["repos"][REPO]["cannot_tell"] == {"gh": "gh exited 1"}


def test_a_failed_push_is_recorded_and_does_not_stop_the_pass():
    settled = []

    def apply(op, run, **kw):
        if op == "push":
            raise RuntimeError("access denied")
        settled.append(kw["key"])

    report = _report(row_missing=[_pr()], row_stale_closed=[
        {"scope": "s29@main", "issue": "A", "pr_number": 1, "status": "waiting",
         "label": "merged"}])
    clock = clk.Clock(None, cfg={"landing_audit_enqueue": True},
                      queues=lambda: _queues(),
                      audit=lambda checkout, base="master": report, apply=apply)
    record = clock.pass_once()
    assert settled == ["A"]
    assert record["repos"][REPO]["runs"]["s29@main"]["pushed"] == []


def test_a_sweep_holder_skips_the_pass_and_a_targeted_holder_does_not():
    calls = []

    def audit(checkout, base="master"):
        calls.append(base)
        return _report()

    def window(holders):
        return SimpleNamespace(status=lambda: {"holders": holders})

    sweeping, _ = _clock(_report(), window=window([{"cls": "sweep", "grant_id": "g1"}]))
    sweeping.audit = audit
    record = sweeping.pass_once()
    assert calls == [] and "sweep" in record["skipped"]

    targeted, _ = _clock(_report(), window=window([{"cls": "targeted", "grant_id": "g2"}]))
    targeted.audit = audit
    assert targeted.pass_once()["skipped"] == "" and calls == ["master"]


def test_the_clock_is_off_when_its_setting_is_off():
    clock, calls = _clock(_report(row_missing=[_pr()]),
                          cfg={"landing_audit_clock": False})
    record = clock.pass_once()
    assert calls == [] and "off" in record["skipped"]


def test_a_failing_audit_for_one_repo_leaves_the_others_alone():
    queues = {"/a/.git": {"checkout": "/a", "runs": []}, "/b/.git": {"checkout": "/b", "runs": []}}

    def audit(checkout, base="master"):
        if checkout == "/a":
            raise RuntimeError("no runs dir")
        return _report()

    clock = clk.Clock(None, cfg={"landing_audit_enqueue": True}, queues=lambda: queues,
                      audit=audit, apply=lambda *a, **k: None)
    record = clock.pass_once()
    assert "error" in record["repos"]["/a/.git"]
    assert record["repos"]["/b/.git"]["status"] == "findings"


# --------------------------------------------------------------------------- #
# which queues exist
# --------------------------------------------------------------------------- #
def test_leader_queues_read_the_leader_workflow_only():
    manager = SimpleNamespace(list=lambda: [SimpleNamespace(
        sdef=SimpleNamespace(name="s29", cwd="/co", project=""), archived_at=None,
        exited=False)])
    mesh = SimpleNamespace(meshes_for_session=lambda n: [{"roles": ["leader"]}])
    runs = [{"workflow": "improv-leader-v2", "scope": "s29@main",
             "landing": [{"issue": "A", "tip": TIP, "pr_number": 1, "status": "requested"}]},
            {"workflow": "improv-worker-v2", "scope": "s29@main", "landing": [{"issue": "Z"}]}]
    out = clk.leader_queues(manager, mesh, runs_of=lambda cwd, s: runs,
                            common_dir=lambda cwd: REPO)
    import os

    entry = out[REPO]
    assert entry["checkout"] == os.path.normpath("/co")
    assert [r["scope"] for r in entry["runs"]] == ["s29@main"]
    assert entry["runs"][0]["rows"][0]["issue"] == "A"


def test_config_defaults_keep_row_insertion_off():
    settings = clk.config({})
    assert settings == {"enabled": True, "enqueue": False, "base": "master",
                        "interval": clk.TICK}


def test_the_clock_audit_names_the_landing_remote_from_a_linked_worktree(
        tmp_path, monkeypatch):
    # claunch-rw7hy: the clock passes the leader's checkout to the real audit,
    # and every gh call it makes carries -R read from that checkout's
    # claunch.pr.remote -- also when the checkout is a linked worktree, whose
    # git config is the main repository's.
    import subprocess

    from claude_launcher import landing_audit

    main = tmp_path / "main"

    def git(*args, cwd=main):
        subprocess.run(["git", "-C", str(cwd), *args], check=True,
                       capture_output=True, text=True)

    subprocess.run(["git", "init", "-q", str(main)], check=True)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
        "--allow-empty", "-m", "root")
    git("remote", "add", "origin", "https://github.com/inosphe/claude-launcher.git")
    git("remote", "add", "github.ncsoft.com",
        "https://github.ncsoft.com/RnIAgentDev/claunch.git")
    git("config", "claunch.pr.remote", "github.ncsoft.com")
    linked = tmp_path / "linked"
    git("worktree", "add", "-q", "--detach", str(linked))

    seen = []

    def run(argv, cwd, runner, timeout):
        seen.append(argv)
        return SimpleNamespace(returncode=0, stdout="[]", stderr=""), None

    monkeypatch.setattr(landing_audit, "_run", run)
    queues = {str(main / ".git"): {"checkout": str(linked), "runs": []}}
    clock = clk.Clock(None, cfg={"landing_audit_clock": True}, queues=lambda: queues,
                      apply=lambda *a, **k: None)
    record = clock.pass_once()
    assert record["repos"][str(main / ".git")]["status"] == "clean"
    assert seen and all(
        argv[argv.index("-R") + 1] == "github.ncsoft.com/RnIAgentDev/claunch"
        for argv in seen)
