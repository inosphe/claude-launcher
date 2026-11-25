"""``claunch gate abandoned-pr``: commits of a closed-unmerged PR in the landing
range (claunch-az237.13).

The cases are the issue's (SCOPE REFINE 1-2): (a) the closed head is the tip ->
no landing; (b) the same commits with the PR open or absent -> landing; (c) new
commits on top of a closed head -> a person; (d) the closed commits rebased out
and a newer PR open -> landing; (e) a newer open PR descending from the closed
head -> a person ((c) is checked before (d)); (f) a revert of the closed commit
on top -> a person (plan d2: a revert leaves the original in the range).

The verdicts are held twice: on the pure ``judge`` and through ``main`` on a
real git repository, where the range comes from ``git`` and the pull requests
from ``--prs`` (no network)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

from claude_launcher.gates import abandoned_pr as gate

ROOT = Path(__file__).resolve().parents[1]


def _pr(number, state, head):
    return {"number": number, "state": state, "headRefOid": head,
            "url": f"https://example.test/pull/{number}"}


# ── judge: the rules ────────────────────────────────────────────────────


def test_a_closed_head_at_the_tip_is_not_landed():
    verdict = gate.judge("c2", {"c1", "c2"}, [_pr(1, "CLOSED", "c2")])
    assert verdict["verdict"] == gate.SKIP


@pytest.mark.parametrize("prs", [[], [_pr(1, "OPEN", "c2")], [_pr(1, "MERGED", "c2")]])
def test_b_the_same_commits_with_an_open_or_no_pr_land(prs):
    assert gate.judge("c2", {"c1", "c2"}, prs)["verdict"] == gate.LAND


def test_c_new_commits_over_a_closed_head_ask_a_person():
    verdict = gate.judge("c3", {"c1", "c2", "c3"}, [_pr(1, "CLOSED", "c2")])
    assert verdict["verdict"] == gate.CONFIRM
    assert [p["number"] for p in verdict["prs"]] == [1]


def test_d_a_rebased_out_closed_head_yields_to_the_newer_pr():
    # the closed head c2 is no longer in the range: the branch was rebased
    verdict = gate.judge("n2", {"n1", "n2"}, [_pr(1, "CLOSED", "c2"), _pr(2, "OPEN", "n2")])
    assert verdict["verdict"] == gate.LAND


def test_e_a_newer_open_pr_over_the_closed_head_still_asks_a_person():
    verdict = gate.judge("c3", {"c1", "c2", "c3"},
                         [_pr(1, "CLOSED", "c2"), _pr(2, "OPEN", "c3")])
    assert verdict["verdict"] == gate.CONFIRM


def test_f_a_revert_over_the_closed_head_asks_a_person():
    # r1 reverts c2; c2 is still in merge-base..HEAD
    verdict = gate.judge("r1", {"c1", "c2", "r1"}, [_pr(1, "CLOSED", "c2")])
    assert verdict["verdict"] == gate.CONFIRM


# ── main: a real repository ────────────────────────────────────────────


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True,
                          text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q", "-b", "master")
    _git(r, "config", "user.email", "t@example.test")
    _git(r, "config", "user.name", "t")
    (r / "f").write_text("0\n")
    _git(r, "add", "f")
    _git(r, "commit", "-q", "-m", "base")
    _git(r, "switch", "-q", "-c", "work")
    return r


def _commit(r, text):
    (r / "f").write_text(text)
    _git(r, "commit", "-q", "-am", text.strip())
    return _git(r, "rev-parse", "HEAD")


def _run(r, prs, capsys, *extra):
    path = r.parent / "prs.json"
    path.write_text(json.dumps(prs))
    code = gate.main(["--repo", str(r), "--base", "master", "--prs", str(path), *extra])
    return code, capsys.readouterr().out


def test_main_names_skip_on_the_first_line_and_exits_zero(repo, capsys):
    head = _commit(repo, "1\n")
    code, out = _run(repo, [_pr(1, "CLOSED", head)], capsys)
    assert code == gate.DECIDED
    assert out.splitlines()[0] == "verdict: skip"


def test_main_confirms_new_work_over_thrown_away_commits(repo, capsys):
    closed = _commit(repo, "1\n")
    _commit(repo, "2\n")
    code, out = _run(repo, [_pr(1, "CLOSED", closed)], capsys)
    assert (code, out.splitlines()[0]) == (gate.DECIDED, "verdict: confirm")


def test_main_confirms_a_revert_of_the_closed_commit(repo, capsys):
    closed = _commit(repo, "1\n")
    _git(repo, "revert", "--no-edit", "HEAD")
    code, out = _run(repo, [_pr(1, "CLOSED", closed)], capsys)
    assert out.splitlines()[0] == "verdict: confirm"


def test_main_lands_a_hold_resume_with_its_pr_open(repo, capsys):
    head = _commit(repo, "1\n")
    code, out = _run(repo, [_pr(1, "OPEN", head)], capsys)
    assert out.splitlines()[0] == "verdict: land"


def test_main_lands_after_the_closed_commits_were_rebased_out(repo, capsys):
    closed = _commit(repo, "1\n")
    _git(repo, "reset", "-q", "--hard", "master")
    head = _commit(repo, "2\n")
    code, out = _run(repo, [_pr(1, "CLOSED", closed), _pr(2, "OPEN", head)], capsys)
    assert out.splitlines()[0] == "verdict: land"


def test_main_cannot_tell_without_a_repository(tmp_path, capsys):
    assert gate.main(["--repo", str(tmp_path / "missing"), "--prs", "-"]) == gate.CANNOT_TELL


def test_main_cannot_tell_when_the_forge_cannot_be_read(repo, capsys, monkeypatch):
    _commit(repo, "1\n")

    def broken(*a, **k):
        raise subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 401: Bad credentials")

    monkeypatch.setattr(gate, "_gh_prs", broken)
    assert gate.main(["--repo", str(repo), "--base", "master"]) == gate.CANNOT_TELL
    assert "Bad credentials" in capsys.readouterr().err


def test_no_verdict_exits_one_which_a_wait_reads_as_not_yet(repo, capsys):
    # a wait polls exit 1 forever; every verdict must be 0 and 'cannot tell' 2
    head = _commit(repo, "1\n")
    for prs in ([], [_pr(1, "CLOSED", head)], [_pr(1, "OPEN", head)]):
        code, _ = _run(repo, prs, capsys)
        assert code == 0


def test_record_head_prints_the_bare_sha(repo, capsys):
    head = _commit(repo, "1\n")
    assert gate.main(["--repo", str(repo), "--record-head"]) == gate.DECIDED
    # exactly the SHA: the wait keeps stdout unstripped and the workflow
    # splices it into '<sha>..HEAD'
    assert capsys.readouterr().out == head


def test_the_tools_shim_reads_the_same_module():
    spec = importlib.util.spec_from_file_location("abandoned_pr_tool",
                                                  ROOT / "tools" / "abandoned_pr.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.judge is not None and mod.CANNOT_TELL == gate.CANNOT_TELL


def test_the_gate_is_registered():
    from claude_launcher import cli_gate

    assert cli_gate.GATES["abandoned-pr"] == "abandoned_pr"
