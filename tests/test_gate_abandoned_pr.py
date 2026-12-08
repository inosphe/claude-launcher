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
import os
import subprocess
import sys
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


# ── the base without --base: the shared rule (claunch-05d2q) ────────────
#
# s7458-g's branch had no upstream; the default was the literal @{upstream},
# 'git merge-base' failed with 'fatal: no upstream configured' and the wait
# asked a person three exits-2 later. merge_ready falls back to master on the
# same branch state; these hold the gate to the same rule.


def _run_default(r, prs, capsys):
    """``main`` the way the workflow probe calls it: no ``--base``."""
    path = r.parent / "prs.json"
    path.write_text(json.dumps(prs))
    code = gate.main(["--repo", str(r), "--prs", str(path)])
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.fixture
def remote(tmp_path, repo):
    """``repo`` with an ``origin`` holding master, the way a PR worker sees it."""
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "master", str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "origin", "master")
    _git(repo, "fetch", "-q", "origin")
    return bare


def test_no_upstream_falls_back_to_master_and_lands(repo, capsys):
    _commit(repo, "1\n")
    assert subprocess.run(["git", "-C", str(repo), "rev-parse", "@{upstream}"],
                          capture_output=True).returncode != 0
    code, out, err = _run_default(repo, [], capsys)
    assert (code, out.splitlines()[0]) == (gate.DECIDED, "verdict: land"), err
    assert "base: master (default)" in out
    assert "1 commit(s)" in out


def test_no_upstream_still_finds_a_closed_head(repo, capsys):
    head = _commit(repo, "1\n")
    code, out, _ = _run_default(repo, [_pr(1, "CLOSED", head)], capsys)
    assert out.splitlines()[0] == "verdict: skip"
    _commit(repo, "2\n")
    code, out, _ = _run_default(repo, [_pr(1, "CLOSED", head)], capsys)
    assert out.splitlines()[0] == "verdict: confirm"


def test_never_pushed_and_no_pr_lands(repo, remote, capsys):
    # the s7458-g shape: no remote branch, no upstream, 'gh pr list' empty
    _commit(repo, "1\n")
    assert _git(remote, "branch", "--list", "work") == ""
    code, out, _ = _run_default(repo, [], capsys)
    assert (code, out.splitlines()[0]) == (gate.DECIDED, "verdict: land")


def test_the_upstream_is_used_when_set(repo, remote, capsys):
    _git(repo, "branch", "--set-upstream-to=origin/master")
    head = _commit(repo, "1\n")
    code, out, _ = _run_default(repo, [_pr(1, "CLOSED", head)], capsys)
    assert out.splitlines()[0] == "verdict: skip"
    assert "base: origin/master (upstream)" in out


def test_a_self_tracking_upstream_does_not_hide_a_closed_head(repo, remote, capsys):
    # 'git push -u' points the upstream at origin/work, the branch's own copy:
    # merge-base(origin/work, HEAD) is HEAD and the range is empty, which would
    # read as 'land' over the very commits a person threw away
    closed = _commit(repo, "1\n")
    _git(repo, "push", "-q", "-u", "origin", "work")
    assert _git(repo, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/work"
    code, out, _ = _run_default(repo, [_pr(1, "CLOSED", closed)], capsys)
    assert out.splitlines()[0] == "verdict: skip"
    assert "base: master (self-tracking)" in out
    _commit(repo, "2\n")
    _git(repo, "push", "-q", "origin", "work")
    code, out, _ = _run_default(repo, [_pr(1, "CLOSED", closed)], capsys)
    assert out.splitlines()[0] == "verdict: confirm"


def test_an_explicit_base_wins(repo, capsys):
    _commit(repo, "1\n")
    code, out = _run(repo, [], capsys)
    assert "base: master (given)" in out


def test_merge_ready_reads_the_same_rule():
    # one rule, two gates: merge_ready's _target is the shared function
    spec = importlib.util.spec_from_file_location(
        "merge_ready_tool", ROOT / "src" / "claude_launcher" / "gates" / "merge_ready.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    from claude_launcher.gates import integration_target

    assert mod.DEFAULT_TARGET == integration_target.DEFAULT_TARGET
    assert mod._same_branch("work", "origin/work")


def test_merge_ready_target_without_an_upstream(repo):
    spec = importlib.util.spec_from_file_location(
        "merge_ready_tool", ROOT / "src" / "claude_launcher" / "gates" / "merge_ready.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod._target(repo, "work") == ("master", "default")


def test_merge_ready_imports_the_shared_module_from_its_own_checkout(tmp_path):
    # tools/merge_ready.py puts this checkout's src first; a fresh interpreter
    # started elsewhere must import the shared module from here, not from an
    # installed copy
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    code = ("import importlib.util as u\n"
            f"s=u.spec_from_file_location('m', {str(ROOT / 'tools' / 'merge_ready.py')!r})\n"
            "m=u.module_from_spec(s); s.loader.exec_module(m)\n"
            "print(m.integration_target.__file__)\n")
    out = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env,
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert Path(out.stdout.strip()) == (ROOT / "src" / "claude_launcher" / "gates"
                                        / "integration_target.py")


# ── a child whose output cp949 cannot decode (claunch-sw8kg) ────────────────
#
# `subprocess.run(text=True)` with no `encoding=` decodes with the process
# locale -- cp949 on this machine. When the child prints UTF-8 the reader
# thread dies and `stdout` is None; the caller sees `AttributeError`, not
# `ValueError`. It is harmless where the exception escapes into main()'s
# `cannot tell` catch; it is a wrong *verdict* where a None is folded into an
# empty answer and judged. `_gh_prs` was that second kind: `json.loads(out.stdout
# or "[]")` read None as "no pull requests", which is the input `judge` turns
# into a definite `land`.


def test_a_git_read_that_decoded_to_nothing_is_cannot_tell(repo, monkeypatch, capsys):
    """`_git` must not raise `AttributeError` at a reader that gives up."""
    real = subprocess.run

    def half_dead(argv, **kw):
        done = real(argv, **kw)
        if "rev-list" in argv:
            done.stdout = None
        return done

    monkeypatch.setattr(gate.subprocess, "run", half_dead)
    code, out, err = _run_default(repo, [], capsys)
    assert code == gate.CANNOT_TELL
    assert "cannot tell" in err
    assert out.strip() == "", "판정을 읽지 못했는데 판정문이 나갔다"


def test_the_git_read_asks_for_utf8(repo, monkeypatch):
    """The reason has to be spent where the read happens, not only where the
    exception surfaces: an `encoding` on the call is what the defect is."""
    seen = []

    def record(argv, **kw):
        seen.append(kw)
        return subprocess.CompletedProcess(argv, 0, stdout="x\n", stderr="")

    monkeypatch.setattr(gate.subprocess, "run", record)
    gate._git(str(repo), "rev-parse", "HEAD")
    assert seen[0].get("encoding") == "utf-8"


def test_an_unreadable_pr_list_is_cannot_tell_not_land(repo, monkeypatch, capsys):
    """The dangerous fold: None -> "[]" -> `judge` sees no pull requests at all,
    and "no pull request of a closed-unmerged head is in the range" is `land`.

    A round that lands on an unread answer is the failure this gate exists to
    prevent, spelled backwards."""
    head = _commit(repo, "1\n")
    dead = subprocess.CompletedProcess(["gh"], 0, stdout=None, stderr="")
    monkeypatch.setattr(gate.subprocess, "run", lambda argv, **kw: dead)
    code = gate.main(["--repo", str(repo), "--base", "master", "--branch", "work"])
    captured = capsys.readouterr()
    assert code == gate.CANNOT_TELL, captured.out
    assert "verdict:" not in captured.out, captured.out
    assert head  # the commit exists; the answer is simply unreadable


def test_the_pr_read_asks_for_utf8(repo, monkeypatch):
    seen = []

    def record(argv, **kw):
        seen.append(kw)
        return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

    monkeypatch.setattr(gate.subprocess, "run", record)
    gate._gh_prs(str(repo), "work", None)
    assert seen[0].get("encoding") == "utf-8"
