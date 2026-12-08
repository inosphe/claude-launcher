"""The landing audit: is every open PR in the leader's queue, and is every row
still pointing at an open PR on the base it should land on?

The check exists because three landing requests never reached the leader's
queue on 2026-11-28 and their pull requests sat for three hours; the queue was
empty, so the batch window never opened and no preflight reported it. The audit
looks from the other side and never decides a landing -- its exit code is 0 on
every path.

These tests hold the three lists, the ``cannot_tell`` cases the parent asked to
keep out of a false "clean", the ``(scope, pr_number)`` keying that keeps a
main run's stale row from hiding the stack side run's live one, and the rule
that a failed ``gh pr view`` labels one row ``unknown`` rather than failing the
audit.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

from claude_launcher import landing_audit as la

FORGE = "github.com/o/r"

TOOL = Path(__file__).resolve().parents[1] / "tools" / "landing_audit.py"


class Proc:
    def __init__(self, code: int = 0, out: str = "", err: str = "") -> None:
        self.returncode = code
        self.stdout = out
        self.stderr = err


def _row(scope: str, number: int | None, *, base: str | None = "master",
         issue: str = "clx") -> dict:
    return {"scope": scope, "workflow": "improv-leader-v2", "issue": issue,
            "branch": "b", "tip": "t", "status": "requested",
            "pr_number": number, "pr_url": f"https://x/{number}",
            "base": base}


def _pr(number: int, *, base: str | None = "master") -> dict:
    return {"number": number, "headRefName": f"head-{number}", "baseRefName": base}


def _rows_of(rows, errors=None):
    return lambda repo: (rows, dict(errors or {}))


def _prs_of(prs, error=None):
    return lambda repo, runner=None: (prs, error)


def _view_of(label="closed", error=None):
    return lambda repo, number, runner=None: (label, error)


# --------------------------------------------------------------------------- #
# the three lists
# --------------------------------------------------------------------------- #
def test_open_pr_with_no_row_is_row_missing():
    report = la.compare({77: _pr(77)}, [], "master")
    assert [r["number"] for r in report["row_missing"]] == [77]
    assert report["row_missing"][0]["baseRefName"] == "master"


def test_row_whose_pr_is_not_open_is_row_stale_closed():
    report = la.compare({}, [_row("s1@main", 70)], "master")
    assert [r["pr_number"] for r in report["row_stale_closed"]] == [70]


def test_row_and_pr_base_disagree_is_row_stale_base():
    report = la.compare({70: _pr(70, base="master")},
                        [_row("s1@main", 70, base="s1@main-stack")], "master")
    assert len(report["row_stale_base"]) == 1
    entry = report["row_stale_base"][0]
    assert entry["base"] == "s1@main-stack"
    assert entry["pr_base"] == "master"
    assert entry["expected_base"] == "master"
    assert report["row_missing"] == []


def test_row_and_pr_base_agree_but_differ_from_arg_is_info_only():
    # A stacked PR bases on the parent branch: normal, not a finding.
    report = la.compare({70: _pr(70, base="s1@main-stack")},
                        [_row("s1@main", 70, base="s1@main-stack")], "master")
    assert report["row_stale_base"] == []
    assert len(report["row_base_info"]) == 1
    assert report["row_base_info"][0]["pr_base"] == "s1@main-stack"


def test_matching_row_reports_nothing():
    report = la.compare({70: _pr(70)}, [_row("s1@main", 70)], "master")
    assert report["row_missing"] == []
    assert report["row_stale_closed"] == []
    assert report["row_stale_base"] == []
    assert report["row_base_info"] == []


def test_row_without_pr_is_not_in_any_list():
    report = la.compare({}, [_row("s1@main", None)], "master")
    assert report["row_missing"] == report["row_stale_closed"] == []
    assert report["row_stale_base"] == []
    assert [r["pr_number"] for r in la.rows_without_pr([_row("s1@main", None)])] == [None]


def test_missing_row_base_is_listed_as_unknown_not_dropped():
    row = _row("s1@main", 70, base=None)
    report = la.compare({70: _pr(70, base="s1@main-stack")}, [row], "master")
    assert report["row_stale_base"] == []
    assert len(report["row_base_info"]) == 1
    assert report["row_base_info"][0]["row_base"] == "unknown"
    assert report["row_base_info"][0]["pr_base"] == "s1@main-stack"


def test_settled_row_is_not_reported_as_stale():
    # landing-queue keeps landed/rejected rows until the run's lifecycle drops
    # them; a finished landing is not a closed PR.
    rows = [_row("s1@main", 70, issue="done"), _row("s1@main", 71, issue="no")]
    rows[0]["status"] = "landed"
    rows[1]["status"] = "rejected"
    report = la.compare({}, rows, "master")
    assert report["row_stale_closed"] == []
    assert {r["issue"] for r in report["rows_settled"]} == {"done", "no"}


# --------------------------------------------------------------------------- #
# (scope, pr_number) keying
# --------------------------------------------------------------------------- #
def test_same_pr_in_two_scopes_is_reported_per_scope_not_collapsed():
    rows = [_row("s1@main", 70), _row("s1@main+stack", 70, base="s1@main")]
    report = la.compare({}, rows, "master")
    scopes = {r["scope"] for r in report["row_stale_closed"]}
    assert scopes == {"s1@main", "s1@main+stack"}
    assert len(report["row_stale_closed"]) == 2


def test_same_pr_referenced_by_two_scopes_is_not_row_missing():
    rows = [_row("s1@main", 70), _row("s1@main+stack", 70, base="s1@main")]
    report = la.compare({70: _pr(70), 71: _pr(71)}, rows, "master")
    assert [r["number"] for r in report["row_missing"]] == [71]


# --------------------------------------------------------------------------- #
# cannot_tell
# --------------------------------------------------------------------------- #
def test_gh_failure_is_cannot_tell_and_lists_stay_empty():
    report = la.audit("/repo", rows_of=_rows_of([]), prs_of=_prs_of(None, "gh down"),
                      view_of=_view_of())
    assert report["status"] == la.CANNOT_TELL
    assert report["cannot_tell"]["gh"] == "gh down"
    assert report["row_missing"] == report["row_stale_closed"] == []


def test_one_unreadable_scope_keeps_the_other_scopes_verdicts():
    # scope B cannot be read, but the open PR 77 is still a real finding from
    # the read scopes.
    report = la.audit("/repo", rows_of=_rows_of([], {"s2@main": "corrupt"}),
                      prs_of=_prs_of({77: _pr(77)}), view_of=_view_of())
    assert report["status"] == la.FINDINGS
    assert [r["number"] for r in report["row_missing"]] == [77]
    assert report["cannot_tell"]["rows"] == {"s2@main": "corrupt"}
    # The reader must know row_missing may not include the unread scope.
    assert report["row_missing_complete"] is False


def test_row_missing_is_marked_complete_without_row_errors():
    report = la.audit("/repo", rows_of=_rows_of([]), prs_of=_prs_of({77: _pr(77)}),
                      view_of=_view_of())
    assert report["row_missing_complete"] is True


def test_no_findings_but_unreadable_scope_is_not_clean():
    report = la.audit("/repo", rows_of=_rows_of([], {"s2@main": "corrupt"}),
                      prs_of=_prs_of({}), view_of=_view_of())
    assert report["status"] == la.CANNOT_TELL


def test_failed_pr_view_labels_only_that_row_unknown():
    rows = [_row("s1@main", 70)]
    report = la.audit("/repo", rows_of=_rows_of(rows), prs_of=_prs_of({}),
                      view_of=_view_of(None, "rate limited"))
    entry = report["row_stale_closed"][0]
    assert entry["label"] == "unknown"
    assert report["cannot_tell"]["rows"] == {"s1@main#70": "rate limited"}
    # The finding still stands; the unknown label does not erase the row.
    assert report["status"] == la.FINDINGS


def test_pr_view_separates_merged_from_closed():
    rows = [_row("s1@main", 70), _row("s1@main", 71)]
    report = la.audit("/repo", rows_of=_rows_of(rows), prs_of=_prs_of({}),
                      view_of=lambda repo, n, runner=None: (
                          "merged" if n == 70 else "closed", None))
    labels = {e["pr_number"]: e["label"] for e in report["row_stale_closed"]}
    assert labels == {70: "merged", 71: "closed"}


# --------------------------------------------------------------------------- #
# the gh command
# --------------------------------------------------------------------------- #
def test_open_prs_command_never_asks_mergeable():
    seen = []

    def runner(argv, **kwargs):
        seen.append(argv)
        return Proc(0, json.dumps([_pr(7)]))

    prs, error = la.open_pull_requests("/repo", runner=runner, forge=FORGE)
    assert error is None
    assert prs[7]["baseRefName"] == "master"
    joined = " ".join(seen[0])
    assert "mergeable" not in joined
    assert "mergeStateStatus" not in joined
    assert "--state" in seen[0] and "open" in seen[0]


def test_open_prs_nonzero_exit_is_a_reason():
    prs, error = la.open_pull_requests(
        "/repo", runner=lambda argv, **kw: Proc(1, "", "no auth"), forge=FORGE)
    assert prs is None
    assert "no auth" in error


def test_pr_state_reads_merged_and_closed():
    merged, error = la.pr_state(
        "/repo", 70, runner=lambda argv, **kw: Proc(0, '{"state":"MERGED"}'), forge=FORGE)
    assert (merged, error) == ("merged", None)
    closed, _ = la.pr_state(
        "/repo", 71, runner=lambda argv, **kw: Proc(0, '{"state":"CLOSED"}'), forge=FORGE)
    assert closed == "closed"


# --------------------------------------------------------------------------- #
# the forge every gh call names (claunch-rw7hy)
# --------------------------------------------------------------------------- #
def _git_repo(root: Path, remotes: dict, chosen: str | None = None) -> str:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for name, url in remotes.items():
        subprocess.run(["git", "-C", str(root), "remote", "add", name, url], check=True)
    if chosen:
        subprocess.run(["git", "-C", str(root), "config", "claunch.pr.remote", chosen],
                       check=True)
    return str(root)


def _recording(out: str):
    seen = []

    def runner(argv, **kwargs):
        seen.append(argv)
        return Proc(0, out)

    return seen, runner


def _r_value(argv):
    return argv[argv.index("-R") + 1]


def test_enterprise_landing_remote_is_named_with_its_host(tmp_path):
    # the checkout this was measured in: origin on github.com, the landing
    # remote on an enterprise host and named by claunch.pr.remote
    repo = _git_repo(tmp_path, {
        "origin": "https://github.com/inosphe/claude-launcher.git",
        "github.ncsoft.com": "https://github.ncsoft.com/RnIAgentDev/claunch.git",
    }, chosen="github.ncsoft.com")
    assert la.forge_repo(repo) == ("github.ncsoft.com/RnIAgentDev/claunch", None)
    seen, runner = _recording('{"state":"MERGED","mergedAt":"2026-12-08T11:30:23Z"}')
    assert la.pr_state(repo, 2217, runner=runner) == ("merged", None)
    seen_list, list_runner = _recording("[]")
    assert la.open_pull_requests(repo, runner=list_runner) == ({}, None)
    for argv in seen + seen_list:
        assert _r_value(argv) == "github.ncsoft.com/RnIAgentDev/claunch"


def test_github_com_landing_remote_is_named_with_its_host(tmp_path):
    repo = _git_repo(tmp_path, {"origin": "git@github.com:inosphe/claude-launcher.git"})
    assert la.forge_repo(repo) == ("github.com/inosphe/claude-launcher", None)
    seen, runner = _recording('{"state":"CLOSED"}')
    assert la.pr_state(repo, 5, runner=runner) == ("closed", None)
    assert _r_value(seen[0]) == "github.com/inosphe/claude-launcher"


def test_unreadable_landing_remote_is_cannot_tell_and_asks_no_forge(tmp_path):
    # two hosted remotes and no claunch.pr.remote: guessing one would ask
    # another forge, so nothing is asked and the audit cannot tell
    repo = _git_repo(tmp_path, {
        "origin": "https://github.com/inosphe/claude-launcher.git",
        "ghe": "https://github.ncsoft.com/RnIAgentDev/claunch.git",
    })
    forge, reason = la.forge_repo(repo)
    assert forge is None and "claunch.pr.remote" in reason
    seen, runner = _recording("[]")
    report = la.audit(repo, rows_of=_rows_of([_row("s1@main", 70)]), runner=runner)
    assert seen == []
    assert report["status"] == la.CANNOT_TELL
    assert "landing remote unreadable" in report["cannot_tell"]["gh"]
    label, error = la.pr_state(repo, 70, runner=runner)
    assert label is None and "landing remote unreadable" in error
    assert seen == []


def test_no_hosted_remote_and_a_missing_named_remote_are_reasons(tmp_path):
    bare = _git_repo(tmp_path / "bare", {})
    assert la.forge_repo(bare)[0] is None
    named = _git_repo(tmp_path / "named", {"origin": "https://github.com/o/r.git"},
                      chosen="gone")
    forge, reason = la.forge_repo(named)
    assert forge is None and "gone" in reason
    assert la.forge_repo(str(tmp_path / "not-a-repo"))[0] is None


# --------------------------------------------------------------------------- #
# the run slots
# --------------------------------------------------------------------------- #
def _write_state(root: Path, slot: str, items: list) -> None:
    path = root / ".cflow2" / "runs" / slot
    path.mkdir(parents=True)
    (path / "state.json").write_text(json.dumps({
        "run_id": "r1", "workflow": "improv-leader-v2",
        "collections": {"landing": {"items": items}},
    }), encoding="utf-8")


def test_landing_rows_reads_a_real_run_slot(tmp_path):
    _write_state(tmp_path, "s1@main", [
        {"issue": "clx", "branch": "b", "tip": "t", "pr_number": 70,
         "base": "master", "status": "requested"},
    ])
    rows, errors = la.landing_rows(str(tmp_path))
    assert errors == {}
    assert rows[0]["scope"] == "s1@main"
    assert rows[0]["pr_number"] == 70
    assert rows[0]["workflow"] == "improv-leader-v2"


def test_landing_rows_reports_a_corrupt_slot_without_stopping(tmp_path):
    _write_state(tmp_path, "s1@main", [
        {"issue": "clx", "branch": "b", "tip": "t", "pr_number": 70,
         "base": "master", "status": "requested"},
    ])
    bad = tmp_path / ".cflow2" / "runs" / "s2@main"
    bad.mkdir(parents=True)
    (bad / "state.json").write_text("{not json", encoding="utf-8")
    rows, errors = la.landing_rows(str(tmp_path))
    assert [r["pr_number"] for r in rows] == [70]
    assert "s2@main" in errors


# --------------------------------------------------------------------------- #
# exit code
# --------------------------------------------------------------------------- #
def test_main_returns_zero_when_audit_raises(monkeypatch, capsys, tmp_path):
    def boom(repo, base="master"):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(la, "audit", boom)
    assert la.main(["--repo", str(tmp_path)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == la.CANNOT_TELL
    assert "unexpected" in report["cannot_tell"]["audit"]


def test_main_returns_zero_and_prints_the_report(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(la, "audit", lambda repo, base="master": {"status": "clean"})
    assert la.main(["--repo", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "clean"


def test_tool_is_a_thin_entry_point():
    spec = importlib.util.spec_from_file_location("landing_audit_tool", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.main is la.main
    assert module.compare is la.compare
