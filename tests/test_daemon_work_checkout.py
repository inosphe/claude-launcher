"""Where a session works after it moved into a worktree (claunch-4zc51.1.2).

A session started at a repository's main checkout keeps that directory as its
recorded ``cwd`` after it moves into a worktree. The enqueue-landing push
measured the recorded directory and sent ``branch=master`` with master's tip
as the session's landing request, which the leader's queue marked landed at
once. These tests pin the transcript reading that finds the real checkout,
the push that now measures it, and the refusal of a request measured on the
integration branch -- on the v2 trigger and on the v1 clock's enqueue-landing,
which kept measuring the run's checkout (claunch-4zc51.1.3).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_launcher.cflow import engine as cflow_engine, landing as cflow_landing
from claude_launcher.daemon import cflow2_triggers, cflow_clock, ctxsize, landing_route, work_checkout
from claude_launcher.daemon.harness import SessionDef


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    """A main checkout on master and a linked worktree on a feature branch."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "master")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-q", "-m", "base")
    tree = tmp_path / "wt"
    _git(root, "worktree", "add", "-q", "-b", "w1-feature", str(tree))
    (tree / "b.txt").write_text("b\n", encoding="utf-8")
    _git(tree, "add", "b.txt")
    _git(tree, "commit", "-q", "-m", "feature")
    return root, tree


@pytest.fixture(autouse=True)
def _fresh_caches():
    work_checkout.end_poll()
    work_checkout._reads.clear()
    work_checkout._repos.clear()
    work_checkout._names_cache.clear()
    yield
    work_checkout._reads.clear()
    work_checkout._repos.clear()
    work_checkout._names_cache.clear()


def _transcript(path: Path, *entries) -> Path:
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    return path


# -- reading the transcript -----------------------------------------------------


def test_the_newest_recorded_cwd_wins(tmp_path):
    path = _transcript(tmp_path / "t.jsonl",
                       {"type": "user", "cwd": "C:/root"},
                       {"type": "assistant", "cwd": "C:/root/.claude/worktrees/x"},
                       {"type": "summary"})
    assert work_checkout.last_cwd(path) == "C:/root/.claude/worktrees/x"


def test_a_subagent_entry_says_nothing_about_the_session(tmp_path):
    path = _transcript(tmp_path / "t.jsonl",
                       {"type": "user", "cwd": "C:/root/wt"},
                       {"type": "assistant", "cwd": "C:/elsewhere", "isSidechain": True})
    assert work_checkout.last_cwd(path) == "C:/root/wt"


def test_no_transcript_is_no_answer(tmp_path):
    assert work_checkout.last_cwd(None) is None
    assert work_checkout.last_cwd(tmp_path / "missing.jsonl") is None


# -- accepting the answer ---------------------------------------------------------


def test_a_worktree_of_the_same_repository_is_taken(repo):
    root, tree = repo
    assert work_checkout.resolve(str(root), str(tree)) == str(tree)


def test_the_recorded_directory_itself_is_no_move(repo):
    root, _ = repo
    assert work_checkout.resolve(str(root), str(root)) is None


def test_another_repository_is_not_where_the_work_moved(repo, tmp_path):
    root, _ = repo
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    assert work_checkout.resolve(str(root), str(other)) is None


def test_a_directory_that_is_gone_is_ignored(repo, tmp_path):
    root, _ = repo
    assert work_checkout.resolve(str(root), str(tmp_path / "removed")) is None


def test_of_reads_the_sessions_transcript(repo, tmp_path, monkeypatch):
    root, tree = repo
    path = _transcript(tmp_path / "t.jsonl", {"cwd": str(root)}, {"cwd": str(tree)})
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: path)
    sdef = SessionDef(name="w1", cwd=str(root))
    assert work_checkout.of(sdef) == str(tree)
    info = work_checkout.attach({"name": "w1"}, sdef)
    assert info[work_checkout.FIELD] == str(tree)


def test_a_session_that_never_moved_carries_no_field(repo, tmp_path, monkeypatch):
    root, _ = repo
    path = _transcript(tmp_path / "t.jsonl", {"cwd": str(root)})
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: path)
    info = work_checkout.attach({"name": "w1"}, SessionDef(name="w1", cwd=str(root)))
    assert work_checkout.FIELD not in info


def test_other_harnesses_are_not_read(repo, monkeypatch):
    root, _ = repo
    monkeypatch.setattr(ctxsize, "transcript_of",
                        lambda sdef: pytest.fail("a codex session has no claude transcript"))
    assert work_checkout.of(SessionDef(name="w1", cwd=str(root), harness="codex")) is None


def test_user_selected_cross_repository_worktree_is_reported(repo, tmp_path, monkeypatch):
    selected, tree = repo
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q")
    state = {
        "status": "running",
        "data": {"workspace_move": {"repository": str(selected), "worktree": str(tree),
                                     "branch": "w1-feature", "run_cwd": str(origin),
                                     "board_cwd": str(origin), "base": "master",
                                     "base_hash": _git(selected, "rev-parse", "master"), "board_db": ""}},
        "result": {"workspace-gate": {"value": {
            "by": "user", "decision": "new-worktree", "reason": str(selected)}}},
    }

    sdef = SessionDef(name="w1", cwd=str(origin), harness="codex")
    assert work_checkout.of(sdef) is None
    assert work_checkout.approved_move(state, str(origin)) == str(tree)
    state["data"]["workspace_move"]["branch"] = "wrong-branch"
    assert work_checkout.approved_move(state, str(origin)) is None
    state["data"]["workspace_move"]["branch"] = "w1-feature"
    state["data"]["workspace_move"]["worktree"] = str(selected)
    state["data"]["workspace_move"]["branch"] = _git(selected, "branch", "--show-current")
    assert work_checkout.approved_move(state, str(origin)) is None
    state["data"]["workspace_move"].update(worktree=str(tree), branch="w1-feature")
    common_dir = cflow_landing.common_dir
    with monkeypatch.context() as changed_repo:
        changed_repo.setattr(cflow_landing, "common_dir", lambda path: (
            "different-repository" if str(path) == str(tree) else common_dir(path)))
        assert work_checkout.approved_move(state, str(origin)) is None
    state["result"]["workspace-gate"]["value"]["reason"] = str(origin)
    assert work_checkout.approved_move(state, str(origin)) is None
    state["result"]["workspace-gate"]["value"]["reason"] = str(selected)
    state["result"]["workspace-gate"]["value"]["by"] = "agent"
    assert work_checkout.approved_move(state, str(origin)) is None
    state["result"]["workspace-gate"]["value"]["by"] = "user"
    state["status"] = "done"
    assert work_checkout.approved_move(state, str(origin)) is None
    from claude_launcher.daemon import paths, work_location
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    monkeypatch.setattr(paths, "session_dir", lambda _name: session_dir)
    work_location.write("w1", state["data"]["workspace_move"])
    assert work_checkout.of(sdef) == str(tree)
    with pytest.raises(work_location.WorkLocationError):
        work_location.validated("w1", str(selected))
    original = dict(state["data"]["workspace_move"])
    state["data"]["workspace_move"]["repository"] = str(origin)
    work_location.write("w1", state["data"]["workspace_move"])
    with pytest.raises(work_location.WorkLocationError):
        work_checkout.of(sdef)
    state["data"]["workspace_move"] = dict(original)
    state["data"]["workspace_move"].update(worktree=str(selected), branch="master")
    work_location.write("w1", state["data"]["workspace_move"])
    with pytest.raises(work_location.WorkLocationError):
        work_checkout.of(sdef)
    state["data"]["workspace_move"] = original
    state["data"]["workspace_move"]["branch"] = "wrong-branch"
    work_location.write("w1", state["data"]["workspace_move"])
    with pytest.raises(work_location.WorkLocationError):
        work_checkout.of(sdef)
    info = work_checkout.attach({}, sdef)
    assert "work_cwd_error" in info
    assert "work_cwd" not in info


def test_an_owner_answered_move_needs_the_recorded_ask(repo, tmp_path):
    """D7 (claunch-fnu6g E): the tree's owner answers the gate as a session,
    not as the person. Its answer is a real gate decision only when it points
    at the answered ask the run recorded; a hand-written ``by`` in run data
    still decides nothing."""
    selected, tree = repo
    origin = tmp_path / "origin2"
    origin.mkdir()
    state = {
        "status": "running",
        "data": {"workspace_move": {"repository": str(selected), "worktree": str(tree),
                                    "branch": "w1-feature", "run_cwd": str(origin),
                                    "board_cwd": str(origin), "base": "master",
                                    "base_hash": _git(selected, "rev-parse", "master"),
                                    "board_db": ""}},
        "result": {"workspace-gate": {"value": {
            "by": "boss", "decision": "new-worktree", "reason": str(selected),
            "ask": "ask2-abc"}}},
    }
    assert work_checkout.approved_move(state, str(origin)) is None
    state["asks"] = {"ask2-abc": {"status": "answered",
                                  "answer": {"decision": "new-worktree", "by": "boss"}}}
    assert work_checkout.approved_move(state, str(origin)) == str(tree)
    # a verify retry runs in the worktree the gate sent the session to; the
    # record is still this run's (its run_cwd is where the gate was asked)
    state["data"]["workspace_move"]["run_cwd"] = str(tmp_path / "moved-away")
    assert work_checkout.approved_move(state, str(tree)) == str(tree)
    state["data"]["workspace_move"]["run_cwd"] = str(origin)
    # a different decision recorded on the ask is not the move answer
    state["asks"]["ask2-abc"]["answer"]["decision"] = "current"
    assert work_checkout.approved_move(state, str(origin)) is None


def test_activate_persists_a_real_user_selected_checkout(repo, tmp_path, monkeypatch):
    from argparse import Namespace
    from claude_launcher import cli_beads, cli_workspace, daemon_client, workspace_check
    from claude_launcher.cflow2 import store
    from claude_launcher.daemon import paths, work_location

    selected, tree = repo
    origin = tmp_path / "run"
    origin.mkdir()
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    monkeypatch.chdir(origin)
    monkeypatch.setenv("CLAUNCH_SESSION", "w1")
    monkeypatch.setattr(paths, "session_dir", lambda _name: session_dir)
    monkeypatch.setattr(cli_beads, "resolve", lambda _cwd: SimpleNamespace(db=str(tmp_path / "board.db")))
    monkeypatch.setattr(daemon_client, "connect", lambda: object())
    monkeypatch.setattr(workspace_check, "occupancy_axis", lambda *args, **kwargs: workspace_check.Axis("occupancy", True, "clear"))
    move = {"repository": str(selected), "worktree": str(tree), "branch": "w1-feature",
            "base": "w1-feature", "base_hash": _git(tree, "rev-parse", "HEAD"),
            "run_cwd": str(origin), "board_cwd": str(origin)}
    state = {"status": "running", "data": {"workspace_move": move},
             "result": {"workspace-gate": {"value": {
                 "by": "agent", "decision": "new-worktree", "reason": str(selected)}}}}

    class Run:
        def __init__(self, cwd, scope):
            assert cwd == str(origin) and scope == "w1"

        def load_state(self):
            return state

    monkeypatch.setattr(store, "RunStore", Run)
    assert cli_workspace._cmd_activate(Namespace()) == 2
    assert work_location.read("w1") is None
    state["result"]["workspace-gate"]["value"]["by"] = "user"
    original_hash = move["base_hash"]
    move["base_hash"] = "0" * 40
    assert cli_workspace._cmd_activate(Namespace()) == 2
    assert work_location.read("w1") is None
    move["base_hash"] = original_hash
    dirty = tree / "untracked.txt"
    dirty.write_text("pending\n", encoding="utf-8")
    assert cli_workspace._cmd_activate(Namespace()) == 2
    assert work_location.read("w1") is None
    dirty.unlink()
    monkeypatch.setattr(workspace_check, "occupancy_axis", lambda *args, **kwargs: workspace_check.Axis("occupancy", False, "occupied"))
    assert cli_workspace._cmd_activate(Namespace()) == 2
    assert work_location.read("w1") is None
    monkeypatch.setattr(workspace_check, "occupancy_axis", lambda *args, **kwargs: workspace_check.Axis("occupancy", True, "clear"))
    assert cli_workspace._cmd_activate(Namespace()) == 0
    state["status"] = "done"
    assert work_checkout.of(SessionDef(name="w1", cwd=str(origin), harness="codex")) == str(tree)
    state["status"] = "running"
    state["result"]["branch-setup"] = {"outcome": "ok", "value": {**move, "mode": "reuse"}}
    assert cli_workspace._cmd_refresh_location(Namespace()) == 0
    state["result"]["branch-setup"]["value"]["mode"] = "new"
    dirty.write_text("pending\n", encoding="utf-8")
    assert cli_workspace._cmd_refresh_location(Namespace()) == 2
    dirty.unlink()
    state["result"]["branch-setup"]["value"]["mode"] = "reuse"
    state["result"]["branch-setup"]["value"]["branch"] = "other-feature"
    assert cli_workspace._cmd_refresh_location(Namespace()) == 2
    state["result"]["branch-setup"]["value"]["branch"] = "w1-feature"
    state["result"]["branch-setup"]["value"]["worktree"] = str(origin)
    assert cli_workspace._cmd_refresh_location(Namespace()) == 2
    assert work_location.read("w1")["worktree"] == str(tree)


def test_refresh_location_from_the_tree_the_session_was_moved_into(repo, tmp_path, monkeypatch):
    """claunch-rmzpr: the daemon's move carries the run slots but leaves the
    record's ``run_cwd`` at the directory the gate was asked in. The round's
    next ``refresh-location`` runs from the new tree, with that same record."""
    from argparse import Namespace
    from claude_launcher import cli_beads, cli_workspace, daemon_client, workspace_check
    from claude_launcher.cflow2 import store
    from claude_launcher.daemon import paths, work_location

    selected, tree = repo
    origin = tmp_path / "run"
    origin.mkdir()
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    monkeypatch.setenv("CLAUNCH_SESSION", "w1")
    monkeypatch.setattr(paths, "session_dir", lambda _name: session_dir)
    monkeypatch.setattr(cli_beads, "resolve", lambda _cwd: SimpleNamespace(db=str(tmp_path / "board.db")))
    monkeypatch.setattr(daemon_client, "connect", lambda: object())
    monkeypatch.setattr(workspace_check, "occupancy_axis", lambda *args, **kwargs: workspace_check.Axis("occupancy", True, "clear"))
    move = {"repository": str(selected), "worktree": str(tree), "branch": "w1-feature",
            "base": "w1-feature", "base_hash": _git(tree, "rev-parse", "HEAD"),
            "run_cwd": str(origin), "board_cwd": str(origin)}
    state = {"status": "running", "data": {"workspace_move": move},
             "result": {"branch-setup": {"outcome": "ok", "value": {**move, "mode": "reuse"}}}}

    class Run:
        def __init__(self, cwd, scope):
            # the slots travelled with the session: the run is read from the new tree
            assert cwd == str(tree) and scope == "w1"

        def load_state(self):
            return state

    monkeypatch.setattr(store, "RunStore", Run)
    work_location.write("w1", {**move, "issue": "", "board_db": str(tmp_path / "board.db")})
    monkeypatch.chdir(tree)
    assert work_location.read("w1")["run_cwd"] == str(origin)
    assert cli_workspace._cmd_refresh_location(Namespace()) == 0
    # the record is not rewritten: run_cwd stays where the run was started
    assert work_location.read("w1")["run_cwd"] == str(origin)
    assert work_location.validated("w1", str(tree)) == str(tree)
    assert work_location.validated("w1", str(origin)) == str(tree)
    # a directory that is neither is still refused
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    with pytest.raises(work_location.WorkLocationError):
        work_location.validated("w1", str(elsewhere))


def test_cross_repository_location_is_checked_against_original_issue(repo, tmp_path, monkeypatch):
    from argparse import Namespace
    from claude_launcher import cli_beads, cli_workspace, daemon_client, workspace_check
    from claude_launcher.cflow2 import store
    from claude_launcher.daemon import paths

    selected, tree = repo
    origin = tmp_path / "original"
    origin.mkdir()
    _git(origin, "init", "-q")
    session_dir = tmp_path / "session-data"
    session_dir.mkdir()
    monkeypatch.chdir(origin)
    monkeypatch.setenv("CLAUNCH_SESSION", "w1")
    monkeypatch.setattr(paths, "session_dir", lambda _name: session_dir)
    monkeypatch.setattr(cli_beads, "resolve", lambda _cwd: SimpleNamespace(db=str(tmp_path / "board.db")))
    move = {"repository": str(selected), "worktree": str(tree), "branch": "w1-feature",
            "base": "w1-feature", "base_hash": _git(tree, "rev-parse", "HEAD"),
            "run_cwd": str(origin), "board_cwd": str(origin)}
    state = {"status": "running", "data": {"workspace_move": move, "claim": {"issue": "c-1"}},
             "result": {"workspace-gate": {"value": {
                 "by": "user", "decision": "new-worktree", "reason": str(selected)}}}}

    class Run:
        def __init__(self, cwd, scope):
            pass

        def exists(self):
            return True

        def load_state(self):
            return state

    sdef = SessionDef(name="w1", cwd=str(origin), harness="codex")

    class Client:
        def get(self, path):
            if path == "/api/sessions/w1":
                return work_checkout.attach({"name": "w1", "cwd": str(origin), "issue": "c-1"}, sdef)
            if path == workspace_check.ROSTER_PATH:
                return {"sessions": []}
            if path == workspace_check.TREES_PATH:
                return {"trees": []}
            if path.startswith("/api/beads/"):
                return {"issue": {"source_repo_path": str(origin)}, "db": str(tmp_path / "board.db")}
            raise AssertionError(path)

    monkeypatch.setattr(store, "RunStore", Run)
    monkeypatch.setattr(daemon_client, "connect", lambda: Client())
    assert cli_workspace._cmd_activate(Namespace()) == 0
    args = ["workspace_check", "--cwd", str(tree), "--board-cwd", str(origin)]
    assert workspace_check.main(args) == 0
    assert workspace_check.main(args + ["--issue", "c-2"]) == 1
    monkeypatch.setattr(cli_beads, "resolve", lambda _cwd: SimpleNamespace(db=str(tmp_path / "other.db")))
    assert cli_workspace._cmd_location(Namespace()) == 2
    assert workspace_check.main(args) == 2
    monkeypatch.setattr(cli_beads, "resolve", lambda _cwd: SimpleNamespace(db=str(tmp_path / "board.db")))
    _git(tree, "switch", "-q", "-c", "w1-unapproved")
    assert workspace_check.main(args) == 2


def test_recorded_base_remains_valid_when_base_advances(repo):
    from claude_launcher import cli_workspace

    root, _ = repo
    before = _git(root, "rev-parse", "master")
    (root / "advance.txt").write_text("next\n", encoding="utf-8")
    _git(root, "add", "advance.txt")
    _git(root, "commit", "-q", "-m", "advance base")
    assert cli_workspace._base_verified(str(root), "master", before)
    assert not cli_workspace._base_verified(str(root), "master", "0" * 40)


def test_landing_board_read_refuses_changed_database(tmp_path, monkeypatch):
    from claude_launcher import cli_beads

    monkeypatch.setattr(cflow_landing.shutil, "which", lambda binary: "/fake/br")
    monkeypatch.setattr(cli_beads, "resolve", lambda cwd: SimpleNamespace(
        db=str(tmp_path / "other.db"), exists=lambda: True))
    monkeypatch.setattr(cflow_landing.subprocess, "run", lambda *args, **kwargs: pytest.fail("wrong board read"))
    assert cflow_landing._board_rows(str(tmp_path), ["list"],
                                     expected_db=str(tmp_path / "original.db")) is None


# -- why the board could not answer (claunch-bog3f) ----------------------------------


def _fake_board(monkeypatch, tmp_path):
    from claude_launcher import cli_beads

    monkeypatch.setattr(cflow_landing.shutil, "which", lambda binary: "/fake/br")
    monkeypatch.setattr(cli_beads, "resolve", lambda cwd: SimpleNamespace(
        db=str(tmp_path / "board.db"), root=str(tmp_path), exists=lambda: True))
    # The status declaration is a second br call on the same subprocess
    # module: these tests stand in for the read itself.
    monkeypatch.setattr(cli_beads, "needs_declaration", lambda args: False)


def test_a_board_read_that_timed_out_says_so_and_can_be_retried(tmp_path, monkeypatch):
    """The one failure a later attempt answers differently: the tool did not
    answer in time (another writer held the board, or the machine was too
    loaded to fork). Its reason names it, and the retryable half is what the
    trigger layer reads to try again instead of skipping a landing request."""
    _fake_board(monkeypatch, tmp_path)

    def too_slow(*args, **kwargs):
        raise cflow_landing.subprocess.TimeoutExpired(cmd="br", timeout=10)

    monkeypatch.setattr(cflow_landing.subprocess, "run", too_slow)
    with pytest.raises(cflow_landing.BoardUnreadable) as exc:
        cflow_landing._board_rows_or_raise(str(tmp_path), ["list"])
    assert exc.value.retryable is True
    assert exc.value.reason == "the board did not answer within 10s (bd list)"
    # The list-only contract is unchanged, and the probe keeps the reason.
    assert cflow_landing._board_rows(str(tmp_path), ["list"]) is None
    assert cflow_landing.in_review_of(str(tmp_path), "w1") is None
    issues, why = cflow_landing.in_review_probe(str(tmp_path), "w1")
    assert issues is None and why is not None and why.retryable is True


def test_a_missing_br_is_a_reason_that_will_not_change(tmp_path, monkeypatch):
    monkeypatch.setattr(cflow_landing.shutil, "which", lambda binary: None)
    with pytest.raises(cflow_landing.BoardUnreadable) as exc:
        cflow_landing._board_rows_or_raise(str(tmp_path), ["list"])
    assert exc.value.retryable is False
    assert "not installed" in exc.value.reason


def test_a_locked_board_is_retryable_and_a_refused_filter_is_not(tmp_path, monkeypatch):
    _fake_board(monkeypatch, tmp_path)
    for stderr, retryable in (("database is locked", True),
                              ("unknown status filter: in_review", False)):
        monkeypatch.setattr(cflow_landing.subprocess, "run", lambda *a, **k: SimpleNamespace(
            returncode=1, stdout="", stderr=stderr))
        with pytest.raises(cflow_landing.BoardUnreadable) as exc:
            cflow_landing._board_rows_or_raise(str(tmp_path), ["list"])
        assert exc.value.retryable is retryable, stderr
        assert stderr in exc.value.reason


# -- the landing push ---------------------------------------------------------------


class _Session:
    def __init__(self, name, cwd):
        self.sdef = SessionDef(name=name, cwd=str(cwd))
        self.exited = False


class _Manager:
    def __init__(self, *sessions):
        self.sessions = {s.sdef.name: s for s in sessions}

    def get(self, name):
        return self.sessions[name]


def test_landing_facts_come_from_the_worktree(repo, tmp_path, monkeypatch):
    """The claunch-4zc51.1.2 shape: the run and the session record sit at the
    main checkout (on master), the work is in a worktree."""
    root, tree = repo
    path = _transcript(tmp_path / "t.jsonl", {"cwd": str(root)}, {"cwd": str(tree)})
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: path)
    monkeypatch.setattr(cflow_landing, "in_review_probe", lambda cwd, s, **kw: (["c-1"], None))
    facts = cflow2_triggers.session_facts(_Manager(_Session("w1", root)))(str(root), "w1")
    assert facts["branch"] == "w1-feature"
    assert facts["head"] == _git(tree, "rev-parse", "HEAD")
    assert facts["head"] != _git(root, "rev-parse", "HEAD")
    assert facts["checkout"] == str(tree)
    assert cflow2_triggers.landing_refusal(facts) is None


def test_without_a_move_the_run_checkout_is_measured(repo, monkeypatch):
    root, _ = repo
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: None)
    monkeypatch.setattr(cflow_landing, "in_review_probe", lambda cwd, s, **kw: (["c-1"], None))
    facts = cflow2_triggers.session_facts(_Manager(_Session("w1", root)))(str(root), "w1")
    assert (facts["branch"], facts["checkout"]) == ("master", str(root))


@pytest.mark.parametrize("branch,word", [("master", "integration branch"),
                                         ("main", "integration branch"),
                                         (None, "detached")])
def test_a_request_measured_on_the_trunk_or_detached_is_refused(branch, word):
    facts = {"head": "abc", "branch": branch, "in_review": ["c-1"],
             "session": "w1", "checkout": "C:/repo"}
    assert word in cflow2_triggers.landing_refusal(facts)


def test_a_tip_already_in_the_trunk_is_refused_on_a_feature_branch(repo):
    """The name is not a trunk, but the tip is master's: nothing to land, and
    the queue would mark it landed at once."""
    root, tree = repo
    facts = {"head": _git(root, "rev-parse", "HEAD"), "branch": "w1-feature",
             "in_review": ["c-1"], "session": "w1", "checkout": str(tree)}
    assert "already contained in master" in cflow2_triggers.landing_refusal(facts)
    facts["head"] = _git(tree, "rev-parse", "HEAD")
    assert cflow2_triggers.landing_refusal(facts) is None


# -- the landing medium decides which ref is measured (claunch-pv0ej) -------------


def _remote_with_master_behind(root, tree, tmp_path):
    """A real remote whose master stays behind the local one.

    Built the way the defect was observed: the operator merges the feature
    branch into local master without pushing, so local master holds the tip
    and the remote tracking ref does not."""
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "master", str(bare))
    _git(root, "remote", "add", "origin", str(bare))
    _git(root, "push", "-q", "origin", "master")          # the base commit
    _git(root, "merge", "-q", "--no-ff", "-m", "merge feature",
         "w1-feature")                                    # local only
    _git(tree, "fetch", "-q", "origin")
    return bare


def test_a_pr_medium_measures_the_remote_base_not_the_local_trunk(repo, tmp_path):
    """The defect as it was observed on 2026-11-19: the round's medium was
    `pr`, local master had been merged (unpushed) and held the tip, and
    origin/master did not. The local reading refused the request as "already
    contained in master" and it was dropped -- while the PR was open and
    there was everything to land."""
    root, tree = repo
    _remote_with_master_behind(root, tree, tmp_path)
    tip = _git(tree, "rev-parse", "HEAD")
    facts = {"head": tip, "branch": "w1-feature",
             "in_review": ["c-1"], "session": "w1", "checkout": str(tree)}

    # The local trunk does hold it, so the medium decides the answer.
    assert cflow_landing.landed(str(tree), tip, "master") is True
    assert cflow_landing.landed(str(tree), tip, "origin/master") is False

    assert cflow2_triggers.landing_refusal(facts) is not None          # local: refused
    pr = {"landing": {"medium": "pr", "remote": "origin", "base": "master"}}
    assert cflow2_triggers.landing_refusal(facts, pr) is None          # pr: pushed


def test_a_local_medium_still_measures_the_local_trunk(repo):
    """Behavior unchanged for the local medium: the trunk holds the tip, so
    the request is refused."""
    root, tree = repo
    facts = {"head": _git(root, "rev-parse", "HEAD"), "branch": "w1-feature",
             "in_review": ["c-1"], "session": "w1", "checkout": str(tree)}
    local = {"landing": {"medium": "local", "reason": "", "remote": None, "base": None}}
    refused = cflow2_triggers.landing_refusal(facts, local)
    assert "already contained in master" in refused


def test_a_pr_medium_with_no_recorded_remote_or_base_measures_origin_master(repo, tmp_path):
    """The workflow declares `remote: null, base: null` as the landing
    record's defaults (`improv-worker-v2.yaml:636`) and carries them through
    without filling them in (`:4768`), so a `pr` run can reach here with both
    null. Two things ride on this one case:

    * the fallbacks (`origin`, `master`) are the rule the workflow states in
      prose (`:806`, `:6061`), and
    * the answer is NOT a refusal. Hardcoding `origin/<base>` would build the
      ref `origin/None`, which git cannot resolve -- `landed` would answer
      None there and the refusal would pass for the wrong reason, so the
      defect would flip from a wrong refusal to a wrong pass, which reads
      green."""
    root, tree = repo
    _remote_with_master_behind(root, tree, tmp_path)
    facts = {"head": _git(tree, "rev-parse", "HEAD"), "branch": "w1-feature",
             "in_review": ["c-1"], "session": "w1", "checkout": str(tree)}
    unset = {"landing": {"medium": "pr", "remote": None, "base": None}}
    assert cflow2_triggers.landing_refusal(facts, unset) is None


def test_the_refusal_hands_the_medias_ref_to_git(repo, tmp_path, monkeypatch):
    """The ref actually measured, not the one the message happens to name.

    A message check ages with the wording; this captures the argument."""
    root, tree = repo
    _remote_with_master_behind(root, tree, tmp_path)
    facts = {"head": _git(tree, "rev-parse", "HEAD"), "branch": "w1-feature",
             "in_review": ["c-1"], "session": "w1", "checkout": str(tree)}
    seen = []

    def _record(repo_path, tip, target):
        seen.append((repo_path, tip, target))
        return False

    monkeypatch.setattr(cflow_landing, "landed", _record)
    unset = {"landing": {"medium": "pr", "remote": None, "base": None}}
    assert cflow2_triggers.landing_refusal(facts, unset) is None
    assert [target for _repo, _tip, target in seen] == ["origin/master"]

    seen.clear()
    cflow2_triggers.landing_refusal(facts, {"landing": {"medium": "local"}})
    assert [target for _repo, _tip, target in seen] == ["master", "main"]


def test_the_landing_data_is_read_from_the_runs_state(tmp_path, monkeypatch):
    """The v1 clock's path builds no trigger record: it reads the run's
    `data.landing` from the slot, and a run with no state answers None (which
    the refusal reads as "no medium recorded")."""
    class _Store:
        def __init__(self, state):
            self._state = state

        def load_state(self):
            return self._state

    monkeypatch.setattr(cflow2_triggers.cflow2_store, "RunStore",
                        lambda cwd, scope: _Store(
                            {"data": {"landing": {"medium": "pr", "base": "release"}}}))
    assert cflow2_triggers.landing_data("/session", "w1")["landing"]["base"] == "release"

    monkeypatch.setattr(cflow2_triggers.cflow2_store, "RunStore",
                        lambda cwd, scope: _Store({"data": {}}))
    assert cflow2_triggers.landing_data("/session", "w1") == {}


def test_the_v1_clock_hands_the_run_recorded_medium_to_the_refusal(repo, monkeypatch):
    """The second caller (claunch-pv0ej): `_landing_facts` used to pass only
    `facts`, so a `pr` medium fell back to the local trunk silently. It now
    reads the run's `data.landing` and passes it -- so a tip the local master
    holds and the remote base does not is filed, not refused."""
    root, tree = repo
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: None)
    monkeypatch.setattr(cflow_landing, "in_review_probe", lambda cwd, s, **kw: (["c-1"], None))
    clock, filed = _v1_clock(_Manager(_Session("w1", root)), monkeypatch)

    class _Store:
        def __init__(self, state):
            self._state = state

        def load_state(self):
            return self._state

    state = {"data": {"landing": {"medium": "pr", "remote": "origin",
                                  "base": "master"}}}
    monkeypatch.setattr(cflow2_triggers.cflow2_store, "RunStore",
                        lambda cwd, scope: _Store(state))
    # Measured in the worktree: local master holds the tip, origin/master
    # does not exist here at all (git cannot answer -> None -> pass).
    facts = {"head": _git(root, "rev-parse", "HEAD"), "branch": "w1-feature",
             "in_review": ["c-1"], "session": "w1", "checkout": str(tree)}
    monkeypatch.setattr(cflow2_triggers, "session_facts",
                        lambda manager: (lambda cwd, session: facts))
    _, refused = asyncio.run(clock._landing_facts(str(root), "w1"))
    assert refused is None

    # The same facts with no recorded medium keep the local reading, which
    # refuses -- the control that shows the medium is what moved the answer.
    state["data"] = {}
    _, refused = asyncio.run(clock._landing_facts(str(root), "w1"))
    assert refused is not None and "already contained in master" in refused



def test_a_session_that_cd_ed_to_the_trunk_is_measured_in_its_run_checkout(
        repo, tmp_path, monkeypatch):
    """Started in the worktree, last cd-ed to the main checkout: the trunk
    reading is not taken over the feature branch the run stands on."""
    root, tree = repo
    path = _transcript(tmp_path / "t.jsonl", {"cwd": str(tree)}, {"cwd": str(root)})
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: path)
    monkeypatch.setattr(cflow_landing, "in_review_probe", lambda cwd, s, **kw: (["c-1"], None))
    facts = cflow2_triggers.session_facts(_Manager(_Session("w1", tree)))(str(tree), "w1")
    assert (facts["branch"], facts["checkout"]) == ("w1-feature", str(tree))
    assert cflow2_triggers.landing_refusal(facts) is None


def test_a_detached_scratch_worktree_does_not_displace_the_run_checkout(
        repo, tmp_path, monkeypatch):
    root, tree = repo
    scratch = tmp_path / "scratch"
    _git(root, "worktree", "add", "-q", "--detach", str(scratch))
    path = _transcript(tmp_path / "t.jsonl", {"cwd": str(tree)}, {"cwd": str(scratch)})
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: path)
    monkeypatch.setattr(cflow_landing, "in_review_probe", lambda cwd, s, **kw: (["c-1"], None))
    facts = cflow2_triggers.session_facts(_Manager(_Session("w1", tree)))(str(tree), "w1")
    assert (facts["branch"], facts["checkout"]) == ("w1-feature", str(tree))


def test_a_trunk_refusal_says_how_to_retry():
    facts = {"head": "abc", "branch": "master", "checkout": "C:/repo"}
    assert cflow2_triggers.RETRY_HINT in cflow2_triggers.landing_refusal(facts)


def _v1_clock(manager, monkeypatch):
    """A v1 trigger clock whose target is a v1 parent queue; the filed
    requests are collected instead of written."""
    filed = []
    clock = cflow_clock.TriggerClock(manager)
    monkeypatch.setattr(clock, "landing_target", lambda cwd, scope: landing_route.Target(
        owner="lead", holder=landing_route.Holder(cwd="C:/lead", run=None, main=True)))
    monkeypatch.setattr(cflow_engine, "enqueue_landing",
                        lambda issues, branch, tip, **kw: filed.append((branch, tip))
                        or {"added": list(issues)})
    return clock, filed


def test_the_v1_trigger_files_the_worktree_of_a_root_anchored_run(repo, tmp_path, monkeypatch):
    """claunch-4zc51.1.3: the v1 route measured the run's checkout (master)."""
    root, tree = repo
    path = _transcript(tmp_path / "t.jsonl", {"cwd": str(root)}, {"cwd": str(tree)})
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: path)
    monkeypatch.setattr(cflow_landing, "in_review_probe", lambda cwd, s, **kw: (["c-1"], None))
    clock, filed = _v1_clock(_Manager(_Session("w1", root)), monkeypatch)
    ok, detail = asyncio.run(clock._enqueue_landing(str(root), "w1"))
    assert ok, detail
    assert filed == [("w1-feature", _git(tree, "rev-parse", "HEAD"))]


def test_the_v1_trigger_files_nothing_measured_on_master(repo, monkeypatch):
    root, _ = repo
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: None)
    monkeypatch.setattr(cflow_landing, "in_review_probe", lambda cwd, s, **kw: (["c-1"], None))
    clock, filed = _v1_clock(_Manager(_Session("w1", root)), monkeypatch)
    ok, detail = asyncio.run(clock._enqueue_landing(str(root), "w1"))
    assert not ok
    assert "integration branch itself" in detail and "nothing was pushed" in detail
    assert filed == []


def test_the_enqueue_landing_trigger_pushes_nothing_from_master(tmp_path):
    """Refused before any parent is looked up: the manager here knows no
    parent at all, so a push attempt would fail with a different reason."""
    facts = {"head": "abc", "branch": "master", "in_review": ["c-1"], "session": "w1",
             "checkout": str(tmp_path)}
    ok, detail = asyncio.run(cflow2_triggers.perform(
        _Manager(_Session("w1", tmp_path)), str(tmp_path), "w1",
        {"do": "enqueue-landing"}, driver="w1", facts_fn=lambda c, s: dict(facts)))
    assert not ok
    assert "integration branch itself" in detail and "nothing was pushed" in detail


@pytest.mark.parametrize("to", ["parent:landing", "leader:landing"])
def test_a_landing_push_trigger_pushes_nothing_from_master(tmp_path, to):
    """claunch-c4zwi: improv-worker-v2 files its request with ``do: push`` to
    ``parent:landing`` / ``leader:landing``, not ``enqueue-landing``. That
    push skipped the guard, and a request measured on master (tip 33a57783)
    reached the leader's queue and was marked landed at once."""
    facts = {"head": "abc", "branch": "master", "in_review": ["c-1"], "session": "w1",
             "checkout": str(tmp_path)}
    push = dict(cflow2_triggers.ENQUEUE_LANDING_PUSH, to=to)
    ok, detail = asyncio.run(cflow2_triggers.perform(
        _Manager(_Session("w1", tmp_path)), str(tmp_path), "w1",
        {"do": "push", "push": push}, driver="w1", facts_fn=lambda c, s: dict(facts)))
    assert not ok
    assert "integration branch itself" in detail and "nothing was pushed" in detail


def test_a_push_to_another_collection_is_not_a_landing_request(tmp_path):
    """The guard is for landing requests: a push of the same facts to a
    collection that is not ``landing`` is not refused for the branch."""
    facts = {"head": "abc", "branch": "master", "in_review": ["c-1"], "session": "w1",
             "checkout": str(tmp_path)}
    push = dict(cflow2_triggers.ENQUEUE_LANDING_PUSH, to="parent:notes")
    ok, detail = asyncio.run(cflow2_triggers.perform(
        _Manager(_Session("w1", tmp_path)), str(tmp_path), "w1",
        {"do": "push", "push": push}, driver="w1", facts_fn=lambda c, s: dict(facts)))
    assert not ok
    assert "integration branch itself" not in detail

# -- a move the transcript never recorded (claunch-1o6cs) ----------------------

#: The shape a spawned worker hits: the run's cwd is the PARENT's checkout
#: (spawn inherits it) and the round's branch lives in a worktree cut for the
#: session -- `s1803-harness-pw164` for `s1803`. Nothing in the transcript
#: says so: every entry records the inherited cwd, because the session reaches
#: the other checkout with `git -C` rather than by standing in it. Measured on
#: that session: 1154 cwd entries, all of them the parent's worktree.
#:
#: The landing request then carried the PARENT's branch and tip (7b78b56c of
#: s1762-harness-flake instead of cf4957c0 of s1803-skip-receipt), and the
#: leader held the merge on the mismatch.


@pytest.fixture
def parent_and_worker(tmp_path):
    """A repository, the parent's checkout, and the worker's own worktree.

    ``s1`` is the parent session; ``s2`` the worker spawned into ``s1``'s
    checkout, whose round branch was cut in ``s2-round``.
    """
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "master")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-q", "-m", "base")
    parent = tmp_path / "s1-checkout"
    _git(root, "worktree", "add", "-q", "-b", "s1-round", str(parent))
    (parent / "p.txt").write_text("p\n", encoding="utf-8")
    _git(parent, "add", "p.txt")
    _git(parent, "commit", "-q", "-m", "parent round")
    worker = tmp_path / "s2-round"
    _git(root, "worktree", "add", "-q", "-b", "s2-round", str(worker))
    (worker / "w.txt").write_text("w\n", encoding="utf-8")
    _git(worker, "add", "w.txt")
    _git(worker, "commit", "-q", "-m", "worker round")
    return root, parent, worker


def _spawned(session, checkout, parent="s1"):
    return SessionDef(name=session, cwd=str(checkout), parent=parent)


def test_the_sessions_own_worktree_is_found_by_its_branch(
        parent_and_worker, tmp_path, monkeypatch):
    """The round branch is `<session>-...`; its checkout is the session's own,
    even though the transcript never left the inherited directory."""
    _root, parent, worker = parent_and_worker
    path = _transcript(tmp_path / "t.jsonl", {"cwd": str(parent)}, {"cwd": str(parent)})
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: path)
    sdef = _spawned("s2", parent)
    assert work_checkout.of(sdef) == str(worker)


def test_a_branch_of_another_session_is_not_taken(parent_and_worker, tmp_path, monkeypatch):
    """`s1-round` belongs to the parent. A session called `s2` must not claim
    it by prefix, and must not fall through to it either."""
    _root, parent, _worker = parent_and_worker
    path = _transcript(tmp_path / "t.jsonl", {"cwd": str(parent)})
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: path)
    assert work_checkout.of(_spawned("s3", parent)) is None


def test_a_prefix_that_is_only_a_string_prefix_is_not_taken(
        parent_and_worker, tmp_path, monkeypatch):
    """`s2-round` is the branch; a session named `s2-r` must not match it --
    the separator, not the letters, is what makes it the session's own."""
    _root, parent, _worker = parent_and_worker
    path = _transcript(tmp_path / "t.jsonl", {"cwd": str(parent)})
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: path)
    assert work_checkout.of(_spawned("s2-r", parent)) is None


def test_the_recorded_move_still_wins_over_the_branch_guess(
        parent_and_worker, tmp_path, monkeypatch):
    """A transcript that DOES record the move is the better evidence: it is
    what the session stood in, while a branch-prefix checkout is an inference.
    Both must agree here, and the answer must not depend on which is read."""
    _root, parent, worker = parent_and_worker
    path = _transcript(tmp_path / "t.jsonl", {"cwd": str(parent)}, {"cwd": str(worker)})
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: path)
    assert work_checkout.of(_spawned("s2", parent)) == str(worker)


def test_a_detached_worktree_is_not_the_round_the_session_works_in(
        parent_and_worker, tmp_path, monkeypatch):
    """A `git worktree add --detach` scratch tree has no branch, so it says
    nothing about which round the session is on. With the session's own round
    worktree gone, the only checkout left is the parent's and a detached
    scratch -- the answer must be None, not the scratch tree."""
    root, parent, worker = parent_and_worker
    _git(root, "worktree", "remove", str(worker))
    scratch = tmp_path / "s2-scratch"
    _git(root, "worktree", "add", "-q", "--detach", str(scratch))
    path = _transcript(tmp_path / "t.jsonl", {"cwd": str(parent)})
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: path)
    assert work_checkout.of(_spawned("s2", parent)) is None


def test_a_main_checkout_session_does_not_adopt_a_leftover_round_branch(
        parent_and_worker, tmp_path, monkeypatch):
    """Session names are reused after `clear-sessions` (worktree.child_name),
    so a session standing at the repository's main checkout must not be given
    a same-named round branch some earlier session left behind -- it would
    wake on someone else's branch."""
    root, _parent, _worker = parent_and_worker
    path = _transcript(tmp_path / "t.jsonl", {"cwd": str(root)})
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: path)
    assert work_checkout.of(_spawned("s2", root)) is None


def test_the_landing_facts_of_a_spawned_worker_are_its_own_branch(
        parent_and_worker, tmp_path, monkeypatch):
    """The defect as the leader saw it: the queue row carried the parent's
    branch and tip. It must carry the worker's."""
    _root, parent, worker = parent_and_worker
    path = _transcript(tmp_path / "t.jsonl", {"cwd": str(parent)}, {"cwd": str(parent)})
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: path)
    monkeypatch.setattr(cflow_landing, "in_review_probe", lambda cwd, s, **kw: (["c-1"], None))
    facts = cflow2_triggers.session_facts(_Manager(_Session("s2", parent)))(str(parent), "s2")
    assert facts["branch"] == "s2-round"
    assert facts["head"] == _git(worker, "rev-parse", "HEAD")
    assert facts["head"] != _git(parent, "rev-parse", "HEAD")
    assert cflow2_triggers.landing_refusal(facts) is None


def test_a_session_already_on_its_own_round_branch_has_not_moved(
        parent_and_worker, tmp_path, monkeypatch):
    """The worker's own checkout is where it was started and stands on its own
    round branch: there is no move to report. Searching anyway would answer
    with an OLDER round's checkout the same session left behind."""
    _root, _parent, worker = parent_and_worker
    path = _transcript(tmp_path / "t.jsonl", {"cwd": str(worker)})
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: path)
    assert work_checkout.of(_spawned("s2", worker)) is None


def _two_round_checkouts(tmp_path, monkeypatch):
    """A repository, and two round checkouts for ``s2``: ``s2-old`` committed
    earlier and ``s2-new`` later, with the times pinned so the answer cannot
    depend on how fast the test runs."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "master")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-q", "-m", "base")
    parent = tmp_path / "s1-checkout"
    _git(root, "worktree", "add", "-q", "-b", "s1-round", str(parent))
    old = tmp_path / "s2-old"
    _git(root, "worktree", "add", "-q", "-b", "s2-old", str(old))
    new = tmp_path / "s2-new"
    _git(root, "worktree", "add", "-q", "-b", "s2-new", str(new))
    for tree, when in ((old, "2026-01-01T00:00:00+0000"),
                       (new, "2026-02-01T00:00:00+0000")):
        (tree / "x.txt").write_text(when + "\n", encoding="utf-8")
        _git(tree, "add", "x.txt")
        env = {"GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when}
        subprocess.run(["git", "-C", str(tree), "commit", "-q", "-m", when],
                       check=True, env={**os.environ, **env})
    work_checkout._checkout_cache.clear()
    work_checkout._names_cache.clear()
    monkeypatch.setattr(work_checkout, "_session_names", lambda **_k: frozenset())
    return root, parent, old, new


def _counted_git(monkeypatch):
    """Every git call, and every read of a repository's worktree list --
    which since claunch-lrt95.21 is made off the repository's files
    (``_listed``) rather than by ``git worktree list`` -- recorded as
    ``(cwd, args)``; a list read records ``("worktree", "list")`` whichever
    way it was made."""
    calls = []
    real = work_checkout._git
    real_listed = work_checkout._listed

    def counted(cwd, *args):
        calls.append((str(cwd), args))
        return real(cwd, *args)

    def listed(mine, home, hit):
        calls.append((str(home), ("worktree", "list", "<files>")))
        return real_listed(mine, home, hit)

    monkeypatch.setattr(work_checkout, "_git", counted)
    monkeypatch.setattr(work_checkout, "_listed", listed)
    return calls


def test_by_branch_reads_the_round_times_in_one_git_call(tmp_path, monkeypatch):
    """claunch-gfm8r: two of a session's rounds are compared from ONE
    ``for-each-ref`` over its branch names -- no ``rev-parse``/``log`` per
    candidate (two child processes each)."""
    _root, parent, old, new = _two_round_checkouts(tmp_path, monkeypatch)
    calls = _counted_git(monkeypatch)
    assert work_checkout.by_branch(str(parent), "s2") == str(new)
    refs = [c for c in calls if c[1] and c[1][0] == "for-each-ref"]
    assert len(refs) == 1
    assert not [c for c in calls if c[1] and c[1][0] in ("log", "rev-parse")]
    assert str(new) != str(old)


def test_a_branch_named_exactly_for_the_session_is_in_the_ref_read(tmp_path, monkeypatch):
    """``_own_branch`` accepts a branch named exactly for the session, so the
    one-call read has to ask for that name as well as ``<session>-*``."""
    _root, parent, old, new = _two_round_checkouts(tmp_path, monkeypatch)
    exact = tmp_path / "s2"
    _git(tmp_path / "repo", "worktree", "add", "-q", "-b", "s2", str(exact))
    (exact / "e.txt").write_text("e\n", encoding="utf-8")
    _git(exact, "add", "e.txt")
    env = {"GIT_COMMITTER_DATE": "2026-03-01T00:00:00+0000",
           "GIT_AUTHOR_DATE": "2026-03-01T00:00:00+0000"}
    subprocess.run(["git", "-C", str(exact), "commit", "-q", "-m", "exact"],
                   check=True, env={**os.environ, **env})
    work_checkout._checkout_cache.clear()
    assert work_checkout.by_branch(str(parent), "s2") == str(exact)


def test_the_ref_read_keeps_the_ownership_filter(tmp_path, monkeypatch):
    """The glob matches ``s2-r-round`` for ``s2``, but the longer session name
    owns it: the list is filtered through ``_own_branch`` after the read."""
    root, parent, old, new = _two_round_checkouts(tmp_path, monkeypatch)
    child = tmp_path / "s2-r-round"
    _git(root, "worktree", "add", "-q", "-b", "s2-r-round", str(child))
    work_checkout._checkout_cache.clear()
    monkeypatch.setattr(work_checkout, "_session_names",
                        lambda **_k: frozenset({"s2", "s2-r"}))
    assert work_checkout.by_branch(str(parent), "s2") == str(new)
    assert work_checkout.by_branch(str(parent), "s2-r") == str(child)


def _own_branch_by_walking(branch, session, sessions):
    """The ownership rule as it read before claunch-lrt95.14.1: every known
    name walked for a longer one that owns the branch."""
    if not branch or not session or branch in work_checkout.TRUNKS:
        return False
    if not (branch == session or branch.startswith(session + "-")):
        return False
    return not any(len(o) > len(session) and o.startswith(session + "-") and
                   (branch == o or branch.startswith(o + "-")) for o in sessions)


@pytest.mark.parametrize("branch", [
    "s2", "s2-r", "s2-r-round", "s2-round", "s2-fix/part", "s2-r/x", "s2--x",
    "s20-x", "master", "s6451-qf5-10-gist", "s6451-qf5-gist", ""])
@pytest.mark.parametrize("session", ["s2", "s2-r", "s6451-qf5", "s6451-qf5-10"])
@pytest.mark.parametrize("names", [
    frozenset(), frozenset({"s2"}), frozenset({"s2", "s2-r"}),
    frozenset({"s2-r-round", "s2"}), frozenset({"s6451-qf5", "s6451-qf5-10"}),
    frozenset({"s2-", "s2-fix/part"})])
def test_ownership_by_set_lookup_matches_the_walk_over_every_name(branch, session, names):
    """claunch-lrt95.14.1: the longer owner is looked up in the name set at
    each ``-`` of the branch instead of walking ~3,000 names per row; the
    answer is the walk's for every pairing here."""
    assert (work_checkout._own_branch(branch, session, names) ==
            _own_branch_by_walking(branch, session, names))
    assert (work_checkout._own_branch(branch, session, list(names)) ==
            _own_branch_by_walking(branch, session, names))


def test_rows_of_one_repository_share_one_index_of_its_checkouts(tmp_path, monkeypatch):
    """claunch-lrt95.14.1: ``by_branch`` runs once per live row, and each run
    normalized every path of the worktree list (2,371 here) -- 70% of the
    rail build's ``row.live.work``. Once the list is indexed, a second
    session's lookup on the unchanged repository normalizes a few paths of
    its own, not one per checkout, and reads no git list again."""
    root, parent, old, new = _two_round_checkouts(tmp_path, monkeypatch)
    for n in range(8):
        _git(root, "worktree", "add", "-q", "-b", f"s9-{n}", str(tmp_path / f"s9-{n}"))
    work_checkout._checkout_cache.clear()
    assert work_checkout.by_branch(str(parent), "s2") == str(new)
    seen = []
    real_norm = work_checkout._norm
    monkeypatch.setattr(work_checkout, "_norm",
                        lambda p: seen.append(p) or real_norm(p))
    calls = _counted_git(monkeypatch)
    assert work_checkout.by_branch(str(parent), "s2") == str(new)
    assert not [c for c in calls if c[1][:1] in (("worktree",), ("for-each-ref",))]
    # 12 checkouts (main, parent, two rounds, eight others); the s2 lookup
    # normalizes only its home and its own two candidates.
    assert {os.path.basename(p) for p in seen} <= {parent.name, old.name, new.name}, seen


def _later_round(tmp_path, branch, when="2026-04-01T00:00:00+0000"):
    """A checkout of ``branch`` for ``s2``, committed after both rounds of
    :func:`_two_round_checkouts`, so it is the one the answer must name."""
    root = tmp_path / "repo"
    tree = tmp_path / branch.replace("/", "-")
    _git(root, "worktree", "add", "-q", "-b", branch, str(tree))
    (tree / "x.txt").write_text(when + "\n", encoding="utf-8")
    _git(tree, "add", "x.txt")
    env = {"GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when}
    subprocess.run(["git", "-C", str(tree), "commit", "-q", "-m", when],
                   check=True, env={**os.environ, **env})
    work_checkout._checkout_cache.clear()
    return tree


def test_a_gist_with_a_slash_is_read(tmp_path, monkeypatch):
    """``refs/heads/<session>-*`` matches with FNM_PATHNAME, so ``*`` stops at
    ``/`` and ``s2-fix/part`` was absent from the read -- ``by_branch`` fell to
    None, which the caller reads as the recorded directory (claunch-1o6cs).
    ``_own_branch`` accepts the slash, so the read must too."""
    _root, parent, _old, _new = _two_round_checkouts(tmp_path, monkeypatch)
    slashed = _later_round(tmp_path, "s2-fix/part")
    assert work_checkout.by_branch(str(parent), "s2") == str(slashed)


def test_a_tag_sharing_the_branch_name_does_not_hide_it(tmp_path, monkeypatch):
    """``%(refname:short)`` prints ``heads/s2-tagged`` when the branch and a
    tag share the short name, so the lookup missed the branch it was meant to
    time. The full refname is stripped instead."""
    _root, parent, _old, _new = _two_round_checkouts(tmp_path, monkeypatch)
    tagged = _later_round(tmp_path, "s2-tagged")
    _git(tmp_path / "repo", "tag", "s2-tagged")
    assert work_checkout.by_branch(str(parent), "s2") == str(tagged)


def test_an_unreadable_branch_list_is_no_answer(tmp_path, monkeypatch):
    """The one read failing leaves the caller on the recorded directory, as
    the per-candidate read did when HEAD came back empty."""
    _root, parent, _old, _new = _two_round_checkouts(tmp_path, monkeypatch)
    real = work_checkout._git

    def failing(cwd, *args):
        if args and args[0] == "for-each-ref":
            return None
        return real(cwd, *args)

    monkeypatch.setattr(work_checkout, "_git", failing)
    assert work_checkout.by_branch(str(parent), "s2") is None


def test_a_build_reads_each_repositorys_checkouts_once(repo, tmp_path, monkeypatch):
    """claunch-gfm8r: a list build lasts longer than CHECKOUTS_TTL, so the TTL
    used to expire inside one build and the repository was listed again for a
    later row. Inside begin_poll/end_poll the list is read once."""
    root, tree = repo
    calls = _counted_git(monkeypatch)
    work_checkout._checkout_cache.clear()
    work_checkout.begin_poll()
    try:
        first = work_checkout._checkouts(str(tree))
        # The build outlasts the TTL, which is what the scope exists for: make
        # the TTL entry stale as that wait would, and the scope must still
        # answer from its one read rather than list the repository again.
        mine = work_checkout._repo(str(tree))
        work_checkout._checkout_cache[mine].when -= 600.0
        second = work_checkout._checkouts(str(tree), include_main=True)
    finally:
        work_checkout.end_poll()
    reads = [c for c in calls if c[1] and c[1][0] == "worktree"]
    assert len(reads) == 1
    assert first and second


def test_outside_a_build_the_checkout_cap_still_expires(repo):
    """The scope ends with the build: after end_poll an entry older than
    CHECKOUTS_TTL is replaced even with an unchanged signature."""
    _root, tree = repo
    work_checkout._checkout_cache.clear()
    work_checkout._checkouts(str(tree))
    mine = work_checkout._repo(str(tree))
    assert mine in work_checkout._checkout_cache
    entry = work_checkout._checkout_cache[mine]
    entry.when -= work_checkout.CHECKOUTS_TTL + 1
    stale = entry.when
    # The build looks once and keeps what it finds for the build's rows.
    work_checkout.begin_poll()
    work_checkout._checkouts(str(tree))
    work_checkout.end_poll()
    assert work_checkout._checkout_cache[mine].when > stale


def test_the_build_scope_is_per_thread(repo):
    """The session list assembles its rows on the build thread; a read from
    another thread must not share -- or lose -- that thread's scope. Across
    threads the signature-kept entry is shared, which is the point of it:
    the other thread answers without a git read while nothing moved."""
    root, tree = repo
    work_checkout._checkout_cache.clear()
    work_checkout.begin_poll()
    try:
        work_checkout._checkouts(str(tree))
        mine = work_checkout._repo(str(tree))
        held = work_checkout._poll.reads[mine]
        seen = {}
        def read():
            seen["scope"] = getattr(work_checkout._poll, "reads", None)
            seen["calls"] = []
            wrapped = work_checkout._git
            work_checkout._git = lambda cwd, *a: (seen["calls"].append(a[0] if a else ""), wrapped(cwd, *a))[1]
            try:
                work_checkout._checkouts(str(tree))
            finally:
                work_checkout._git = wrapped
        thread = threading.Thread(target=read)
        thread.start()
        thread.join()
        assert seen["scope"] is None
        assert seen["calls"] == []
        assert work_checkout._poll.reads[mine] is held
    finally:
        work_checkout.end_poll()


def test_a_tilde_reason_names_the_same_repository(repo, tmp_path, monkeypatch):
    """claunch-9wghc: a person answering new-worktree with ``~/<path>`` meant
    their home; the move used to refuse it on ``os.path.isabs`` after the
    worktree had already been made (thread th-9e9cb1)."""
    selected, tree = repo
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q")
    monkeypatch.setenv("HOME", str(selected.parent))
    # os.path.expanduser reads USERPROFILE on Windows, HOME elsewhere.
    monkeypatch.setenv("USERPROFILE", str(selected.parent))
    state = {
        "status": "running",
        "data": {"workspace_move": {"repository": str(selected), "worktree": str(tree),
                                     "branch": "w1-feature", "run_cwd": str(origin)}},
        "result": {"workspace-gate": {"value": {
            "by": "user", "decision": "new-worktree", "reason": f"  ~/{selected.name} "}}},
    }
    # expanduser keeps the "/" of "~/<name>" after a "\\" home on Windows;
    # the move compares repositories by git common dir, not by spelling.
    assert (os.path.normpath(work_checkout.selected_repository(f"~/{selected.name}"))
            == os.path.normpath(str(selected)))
    assert work_checkout.approved_move(state, str(origin)) == str(tree)
    # a relative path is still not a repository the person named
    state["result"]["workspace-gate"]["value"]["reason"] = selected.name
    assert work_checkout.approved_move(state, str(origin)) is None


def test_current_repository_is_the_main_checkout(repo, tmp_path):
    """claunch-wulwa: an empty new-worktree answer means the repository the
    run is stored in, read as its MAIN checkout -- from the main checkout and
    from a linked worktree alike, never the linked worktree itself."""
    root, tree = repo
    assert os.path.normcase(work_checkout.current_repository(str(root))) == os.path.normcase(str(root))
    assert os.path.normcase(work_checkout.current_repository(str(tree))) == os.path.normcase(str(root))
    sub = tree / "pkg"
    sub.mkdir()
    assert os.path.normcase(work_checkout.current_repository(str(sub))) == os.path.normcase(str(root))
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    assert work_checkout.current_repository(str(plain)) is None
    assert work_checkout.current_repository(str(tmp_path / "missing")) is None
    assert work_checkout.current_repository("") is None


def test_selected_repository_reads_an_empty_reason_as_the_current_one(repo, tmp_path):
    root, tree = repo
    for empty in (None, "", "   "):
        got = work_checkout.selected_repository(empty, str(tree))
        assert os.path.normcase(got) == os.path.normcase(str(root))
        # with no run directory there is nothing to read it from
        assert work_checkout.selected_repository(empty) == ""
    plain = tmp_path / "plain"
    plain.mkdir()
    assert work_checkout.selected_repository("", str(plain)) == ""
    # a typed path is still the typed path, whatever the run directory is
    assert work_checkout.selected_repository(f" {tmp_path} ", str(tree)) == str(tmp_path)


def _empty_answer_state(run_cwd, tree, repository):
    return {
        "status": "running",
        "data": {"workspace_move": {"repository": str(repository), "worktree": str(tree),
                                     "branch": "w1-feature", "run_cwd": str(run_cwd)}},
        "result": {"workspace-gate": {"value": {
            "by": "user", "decision": "new-worktree", "reason": ""}}},
    }


def test_an_empty_reason_accepts_a_worktree_of_the_runs_repository(repo, tmp_path):
    """The run stored in a linked worktree of the repository; the person
    answered new-worktree with nothing typed. The move made in that
    repository is accepted -- the run's own worktree and a fresh one alike are
    checkouts of the main checkout's repository."""
    root, tree = repo
    run_home = tmp_path / "run-home"
    _git(root, "worktree", "add", "-q", "-b", "w1-run", str(run_home))
    state = _empty_answer_state(run_home, tree, root)
    assert work_checkout.approved_move(state, str(run_home)) == str(tree)
    state["result"]["workspace-gate"]["value"]["reason"] = "  "
    assert work_checkout.approved_move(state, str(run_home)) == str(tree)
    # the path answers keep working as before
    state["result"]["workspace-gate"]["value"]["reason"] = str(root)
    assert work_checkout.approved_move(state, str(run_home)) == str(tree)


def test_an_empty_reason_refuses_a_worktree_of_another_repository(repo, tmp_path):
    """Empty means the run's repository: a move made in some other repository
    is not what the person chose, and neither is a run stored outside git."""
    root, tree = repo
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q", "-b", "master")
    state = _empty_answer_state(other, tree, root)
    assert work_checkout.approved_move(state, str(other)) is None
    nogit = tmp_path / "nogit"
    nogit.mkdir()
    state = _empty_answer_state(nogit, tree, root)
    assert work_checkout.approved_move(state, str(nogit)) is None
    # an invalid typed path is still refused
    state = _empty_answer_state(root, tree, root)
    state["result"]["workspace-gate"]["value"]["reason"] = "relative/path"
    assert work_checkout.approved_move(state, str(root)) is None
    state["result"]["workspace-gate"]["value"]["reason"] = str(tmp_path / "missing")
    assert work_checkout.approved_move(state, str(root)) is None


# --------------------------------------------------------------------------- #
# a parent and a child whose names share a prefix (claunch-uw23d)
# --------------------------------------------------------------------------- #
#: gds6, 2026-11-25: parent ``s6451-qf5`` and its child ``s6451-qf5-10``. The
#: child's round branch ``s6451-qf5-10-kzz1-...`` starts with ``s6451-qf5-``,
#: so the separator rule alone handed it to the parent and the child's
#: workspace-check failed occupancy on its own parent. The longest session
#: name that matches is the owner.

PARENT, CHILD = "s6451-qf5", "s6451-qf5-10"
CHILD_BRANCH = "s6451-qf5-10-kzz1-8-3-2-3-table-conflict-panel"


def test_a_childs_branch_is_not_its_parents_when_the_child_is_known():
    assert not work_checkout._own_branch(CHILD_BRANCH, PARENT, {PARENT, CHILD})


def test_the_child_owns_its_branch_as_the_longest_match():
    assert work_checkout._own_branch(CHILD_BRANCH, CHILD, {PARENT, CHILD})


def test_a_parent_branch_not_under_the_longer_name_stays_the_parents():
    assert work_checkout._own_branch("s6451-qf5-kzz1-8-3", PARENT, {PARENT, CHILD})


def test_a_branch_named_exactly_for_the_session_is_its_own():
    assert work_checkout._own_branch(PARENT, PARENT, {PARENT, CHILD})


def test_without_a_session_list_the_separator_rule_stands():
    assert work_checkout._own_branch(CHILD_BRANCH, PARENT)
    assert work_checkout._own_branch(CHILD_BRANCH, PARENT, ())


def test_session_names_are_the_session_directories(tmp_path):
    from claude_launcher.daemon import paths
    for name in (PARENT, CHILD):
        (paths.session_dir(name) / "scratch").mkdir(parents=True)
    (paths.sessions_root() / "stray.txt").write_text("x", encoding="utf-8")
    assert {PARENT, CHILD} <= work_checkout._session_names(fresh=True)
    assert "stray.txt" not in work_checkout._session_names(fresh=True)


def test_an_unreadable_session_root_reads_as_no_sessions(monkeypatch, tmp_path):
    from claude_launcher.daemon import paths
    monkeypatch.setattr(paths, "sessions_root", lambda: tmp_path / "missing")
    assert work_checkout._session_names(fresh=True) == frozenset()


def test_the_parent_does_not_find_its_childs_checkout_by_branch(tmp_path, monkeypatch):
    """The defect end to end: the parent inherited a non-main checkout, its
    transcript never left it, and the only `s6451-qf5-...` worktree is the
    child's. With the child's session directory present the parent's answer
    is None; the child itself still finds it."""
    from claude_launcher.daemon import paths
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "master")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-q", "-m", "base")
    inherited = tmp_path / "other"
    _git(root, "worktree", "add", "-q", "-b", "s1-round", str(inherited))
    child = tmp_path / "child"
    _git(root, "worktree", "add", "-q", "-b", CHILD_BRANCH, str(child))
    for name in (PARENT, CHILD):
        paths.session_dir(name).mkdir(parents=True)
    path = _transcript(tmp_path / "t.jsonl", {"cwd": str(inherited)})
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: path)
    work_checkout._checkout_cache.clear()
    work_checkout._names_cache.clear()
    assert work_checkout.of(_spawned(PARENT, inherited)) is None
    assert work_checkout.of(_spawned(CHILD, inherited, parent=PARENT)) == str(child)


def test_a_build_reads_each_directory_branch_once(tmp_path, monkeypatch):
    """claunch-igq4t: ``by_branch`` asked git for the same directory's branch
    on every row.

    Measured 20.6 ms per call on this machine -- a ``git`` fork -- and a
    SIGUSR1 stack dump during a session-list build found the assembly worker
    inside ``by_branch -> cflow_landing.branch -> subprocess.run``. A build
    now reads each directory once (:func:`work_checkout.begin_poll`), and
    outside a build :data:`work_checkout.BRANCH_TTL` answers.
    """
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "master")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-q", "-m", "base")
    monkeypatch.setattr(work_checkout, "_session_names", lambda **_k: frozenset())
    work_checkout._checkout_cache.clear()
    work_checkout._names_cache.clear()
    work_checkout._branches.clear()
    reads = []
    real = work_checkout.cflow_landing.branch
    monkeypatch.setattr(
        work_checkout.cflow_landing, "branch",
        lambda where: (reads.append(str(where)), real(where))[1])

    # A directory the worktree list names is answered from that list, with
    # no fork at all (claunch-lrt95.21); a subdirectory of it is not in the
    # list and keeps the once-per-build read below.
    sub = root / "sub"
    sub.mkdir()
    work_checkout.begin_poll()
    try:
        for _ in range(5):
            work_checkout.by_branch(str(root), "s2")
            work_checkout.by_branch(str(sub), "s2")
    finally:
        work_checkout.end_poll()
    assert reads == [str(sub)], reads

    # Outside a build the TTL cache answers; the fork happens once.
    for _ in range(3):
        work_checkout.by_branch(str(sub), "s2")
    assert reads == [str(sub)], reads


def test_activate_work_location_refuses_without_a_gate_decision(tmp_path):
    """claunch-fnu6g E: the one agent-reachable migrate door refuses a caller
    whose run has no approved move, and the reason says the gate decided
    nothing. Nothing is read from the caller's body: the gate answer is the
    authorization."""
    import asyncio
    from types import SimpleNamespace

    from claude_launcher.daemon import actors
    from claude_launcher.daemon.api import h_session_activate_work_location

    home = tmp_path / "run"
    home.mkdir()

    class Mgr:
        def get(self, name):
            assert name == "w1"
            return SimpleNamespace(sdef=SimpleNamespace(cwd=str(home)))

    request = SimpleNamespace(app={"manager": Mgr()}, match_info={"name": "w1"},
                              headers={actors.HEADER: "agent:w1"})
    response = asyncio.run(h_session_activate_work_location(request))
    assert response.status == 409
    assert "gate decided nothing" in json.loads(response.body)["error"]


# -- signature-kept repository reads (claunch-8atql) -------------------------


def _commit_on(tree, name, when="2026-05-01T00:00:00+0000"):
    (tree / name).write_text(name + "\n", encoding="utf-8")
    _git(tree, "add", name)
    env = {"GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when}
    subprocess.run(["git", "-C", str(tree), "commit", "-q", "-m", name],
                   check=True, env={**os.environ, **env})


def _builds(fn, n=1):
    """``n`` list builds, each its own begin_poll/end_poll scope."""
    out = []
    for _ in range(n):
        work_checkout.begin_poll()
        try:
            out.append(fn())
        finally:
            work_checkout.end_poll()
    return out


def test_an_unchanged_repository_is_not_read_again_by_the_next_build(tmp_path, monkeypatch):
    """claunch-8atql: the rail build listed every repository's worktrees and
    its branch times on every build (18 a minute), 63% of the rows' time.
    While the repository's signature holds, the next build reuses both."""
    _root, parent, _old, new = _two_round_checkouts(tmp_path, monkeypatch)
    calls = _counted_git(monkeypatch)
    answers = _builds(lambda: work_checkout.by_branch(str(parent), "s2"), n=3)
    assert answers == [str(new)] * 3
    kinds = [c[1][0] for c in calls if c[1]]
    assert kinds.count("worktree") == 1, kinds
    assert kinds.count("for-each-ref") == 1, kinds


def test_one_branch_read_serves_every_session_of_a_repository(tmp_path, monkeypatch):
    """``for-each-ref`` ran once per row; now once per repository, and each
    session filters its own branches out of that one answer."""
    root, parent, _old, new = _two_round_checkouts(tmp_path, monkeypatch)
    other = tmp_path / "s3-x"
    _git(root, "worktree", "add", "-q", "-b", "s3-x", str(other))
    _commit_on(other, "o.txt")
    work_checkout._checkout_cache.clear()
    calls = _counted_git(monkeypatch)

    def both():
        return (work_checkout.by_branch(str(parent), "s2"),
                work_checkout.by_branch(str(parent), "s3"))

    assert _builds(both) == [(str(new), str(other))]
    assert [c[1][0] for c in calls if c[1]].count("for-each-ref") == 1


@pytest.mark.parametrize("move", ["commit", "worktree-add", "switch", "pack", "delete"])
def test_a_repository_change_is_seen_by_the_next_build(tmp_path, monkeypatch, move):
    """The invalidation the cache stands on: each way a later answer can
    differ moves the signature, so the next build reads again -- nobody
    clears the cache by hand here."""
    root, parent, old, new = _two_round_checkouts(tmp_path, monkeypatch)
    first = _builds(lambda: work_checkout.by_branch(str(parent), "s2"))[0]
    assert first == str(new)
    expect = None
    if move == "commit":
        _commit_on(old, "late.txt", when="2026-06-01T00:00:00+0000")
        expect = str(old)
    elif move == "worktree-add":
        expect = str(_later_round_kept(tmp_path, "s2-third"))
    elif move == "switch":
        _git(old, "switch", "-q", "--detach")
        expect = str(new)
    elif move == "pack":
        _git(root, "pack-refs", "--all")
        _commit_on(old, "late.txt", when="2026-06-01T00:00:00+0000")
        expect = str(old)
    elif move == "delete":
        _git(new, "switch", "-q", "--detach")
        _git(root, "branch", "-D", "s2-new")
        expect = str(old)
    calls = _counted_git(monkeypatch)
    assert _builds(lambda: work_checkout.by_branch(str(parent), "s2"))[0] == expect
    assert [c[1][0] for c in calls if c[1]], "the change was not seen: no git read"


def _later_round_kept(tmp_path, branch):
    """:func:`_later_round` without its cache clear: the signature alone has
    to notice the new checkout."""
    root = tmp_path / "repo"
    tree = tmp_path / branch.replace("/", "-")
    _git(root, "worktree", "add", "-q", "-b", branch, str(tree))
    _commit_on(tree, "third.txt", when="2026-07-01T00:00:00+0000")
    return tree


@pytest.mark.parametrize("ref", ["refs/heads/s2-deep/a/b", "refs/remotes/origin/s7458-x/foo",
                                 "refs/heads/delayed-sweep/s29/x"])
def test_a_ref_in_a_nested_directory_moves_the_signature(repo, ref):
    """A directory's modification time moves only when an entry directly in
    it changes; a ref under ``a/b/`` changes ``b``, not ``refs/heads``. Every
    directory under ``refs/heads`` and ``refs/remotes`` is in the signature,
    so the nested ref is seen (th-c1b963)."""
    root, _tree = repo
    common = work_checkout._repo(str(root))
    _git(root, "update-ref", ref, "HEAD")
    before = work_checkout.repo_signature(common)
    time.sleep(0.02)
    _commit_on(root, "n.txt")
    _git(root, "update-ref", ref, "HEAD")
    assert work_checkout.repo_signature(common) != before


def test_the_cap_rereads_a_repository_whose_signature_did_not_move(repo, monkeypatch):
    """What a signature cannot see -- two ref updates inside one timestamp
    tick, a checkout directory removed without ``git worktree prune`` -- is
    bounded by CHECKOUTS_TTL: an entry that old is read again even when the
    signature is identical (th-c1b963). Here the signature is pinned, as a
    nested ref rewritten inside one tick would leave it."""
    _root, tree = repo
    monkeypatch.setattr(work_checkout, "repo_signature", lambda common: (("pinned",), ("pinned",)))
    work_checkout._checkout_cache.clear()
    calls = _counted_git(monkeypatch)
    _builds(lambda: work_checkout._checkouts(str(tree)), n=2)
    assert [c[1][0] for c in calls if c[1]].count("worktree") == 1
    mine = work_checkout._repo(str(tree))
    work_checkout._checkout_cache[mine].when -= work_checkout.CHECKOUTS_TTL
    _builds(lambda: work_checkout._checkouts(str(tree)))
    assert [c[1][0] for c in calls if c[1]].count("worktree") == 2



class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _counted_scandir(monkeypatch, clock=None, during=0.0):
    """Count the listings of any directory; ``during`` seconds pass on
    ``clock`` while each one runs (a listing slowed by GIL waits)."""
    calls = []
    real = os.scandir

    def scandir(path):
        calls.append(str(path))
        if clock is not None:
            clock.now += during
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    return calls


def test_an_unchanged_sessions_root_is_listed_once(monkeypatch):
    """claunch-ipbux: the ended rail asks for the names once per row, and on
    a GIL build each listing of 10,048 entries waited seconds for the GIL.
    Past the TTL an unchanged root is checked with one stat, not listed."""
    from claude_launcher.daemon import paths
    for name in (PARENT, CHILD):
        paths.session_dir(name).mkdir(parents=True)
    clock = _Clock()
    monkeypatch.setattr(work_checkout.time, "monotonic", clock)
    calls = _counted_scandir(monkeypatch)
    for _ in range(20):
        assert {PARENT, CHILD} <= work_checkout._session_names()
        clock.now += work_checkout.NAMES_TTL + 1
    assert len(calls) == 1


def test_a_listing_slower_than_the_ttl_still_serves_the_next_call(monkeypatch):
    """The time is taken after the listing: when one listing outlasts the
    TTL, the call right after it is answered from it, not listed again."""
    from claude_launcher.daemon import paths
    paths.session_dir(PARENT).mkdir(parents=True)
    clock = _Clock()
    monkeypatch.setattr(work_checkout.time, "monotonic", clock)
    calls = _counted_scandir(monkeypatch, clock, during=work_checkout.NAMES_TTL * 4)
    work_checkout._session_names()
    clock.now += 1
    work_checkout._session_names()
    assert len(calls) == 1


def test_a_new_session_directory_is_seen_after_the_ttl(monkeypatch):
    from claude_launcher.daemon import paths
    paths.session_dir(PARENT).mkdir(parents=True)
    clock = _Clock()
    monkeypatch.setattr(work_checkout.time, "monotonic", clock)
    assert CHILD not in work_checkout._session_names()
    root = paths.sessions_root()
    before = os.stat(root).st_mtime_ns
    paths.session_dir(CHILD).mkdir(parents=True)
    os.utime(root, ns=(before + 10**9, before + 10**9))
    clock.now += work_checkout.NAMES_TTL + 1
    assert CHILD in work_checkout._session_names()
    paths.session_dir(CHILD).rmdir()
    os.utime(root, ns=(before + 2 * 10**9, before + 2 * 10**9))
    clock.now += work_checkout.NAMES_TTL + 1
    assert CHILD not in work_checkout._session_names()


def test_an_unchanged_mtime_is_trusted_only_up_to_the_max_age(monkeypatch):
    """A directory made in the same mtime tick right after a listing leaves
    the mtime as stored; the listing is redone after NAMES_MAX_AGE."""
    from claude_launcher.daemon import paths
    paths.session_dir(PARENT).mkdir(parents=True)
    clock = _Clock()
    monkeypatch.setattr(work_checkout.time, "monotonic", clock)
    root = paths.sessions_root()
    stamp = os.stat(root).st_mtime_ns
    work_checkout._session_names()
    paths.session_dir(CHILD).mkdir(parents=True)
    os.utime(root, ns=(stamp, stamp))
    clock.now += work_checkout.NAMES_TTL + 1
    assert CHILD not in work_checkout._session_names()
    clock.now += work_checkout.NAMES_MAX_AGE
    assert CHILD in work_checkout._session_names()


def test_a_ref_move_keeps_the_worktree_list(tmp_path, monkeypatch):
    """claunch-lrt95.21: a ref moves every few seconds on a machine with
    dozens of sessions, and it threw the worktree list away with the branch
    times -- the next build ran ``git worktree list`` again (0.12 s for
    2,379 entries quiet, up to 2.6 s of ``row.live.work`` live). The list is
    kept on the worktree half of the signature; only the branch times are
    read again, and the answer still follows the move."""
    _root, parent, old, new = _two_round_checkouts(tmp_path, monkeypatch)
    assert _builds(lambda: work_checkout.by_branch(str(parent), "s2"))[0] == str(new)
    calls = _counted_git(monkeypatch)
    _commit_on(old, "late.txt", when="2026-06-01T00:00:00+0000")
    assert _builds(lambda: work_checkout.by_branch(str(parent), "s2"))[0] == str(old)
    kinds = [c[1][0] for c in calls if c[1]]
    assert kinds.count("for-each-ref") == 1, kinds
    assert kinds.count("worktree") == 0, kinds


def test_a_listed_checkouts_branch_is_read_off_the_list(tmp_path, monkeypatch):
    """claunch-lrt95.21: ``by_branch`` asked git for the row's own branch
    (``symbolic-ref``) once per row whenever BRANCH_TTL had run out -- 5 ms
    a fork, every row of a build at once. A checkout the worktree list names
    is answered from the list, and a switch in that checkout rewrites its
    ``HEAD``, which moves the worktree half of the signature."""
    _root, parent, old, new = _two_round_checkouts(tmp_path, monkeypatch)
    reads = []
    real = work_checkout.cflow_landing.branch
    monkeypatch.setattr(work_checkout.cflow_landing, "branch",
                        lambda where: (reads.append(str(where)), real(where))[1])
    work_checkout._branches.clear()
    # The parent's checkout is on a branch of another session: s2 searches.
    assert _builds(lambda: work_checkout.by_branch(str(parent), "s2"))[0] == str(new)
    # The parent's checkout switches onto s2's round branch: s2 now stands on
    # its own round there and is not searched for any more.
    _git(new, "switch", "-q", "--detach")
    _git(parent, "switch", "-q", "s2-new")
    assert _builds(lambda: work_checkout.by_branch(str(parent), "s2"))[0] is None
    assert reads == [], reads


def test_attach_names_its_parts_in_the_session_list_profile(tmp_path, monkeypatch):
    """claunch-lrt95.21: ``row.live.work`` reached 2.6 s and nothing said which
    step spent it. With the list's profiler on, ``attach`` adds its parts as
    ``row.live.work.<part>`` and what no part covers as
    ``row.live.work.rest``; the parts do not overlap, so they and ``rest`` add
    up to the call. Off, nothing is added and no profiler is needed."""
    from claude_launcher.daemon import list_profile

    _root, parent, _old, new = _two_round_checkouts(tmp_path, monkeypatch)
    monkeypatch.setattr(ctxsize, "transcript_of", lambda sdef: None)
    sdef = SimpleNamespace(name="s2", cwd=str(parent), harness="claude")
    prof = list_profile.Profiler()
    started = time.perf_counter()
    info = work_checkout.attach({}, sdef, prof)
    spent = time.perf_counter() - started
    assert info[work_checkout.FIELD] == str(new)
    parts = {k: v for k, v in prof._seconds.items() if k.startswith("row.live.work.")}
    assert {"row.live.work.checkouts", "row.live.work.heads", "row.live.work.sig",
            "row.live.work.rest"} <= set(parts), parts
    assert sum(parts.values()) <= spent + 1e-3
    assert sum(parts.values()) >= spent * 0.5
    # Off: the same call with the no-op profiler records nothing.
    off = list_profile._OFF
    assert work_checkout.attach({}, sdef, off)[work_checkout.FIELD] == str(new)
    assert work_checkout.attach({}, sdef)[work_checkout.FIELD] == str(new)


def test_the_worktree_list_read_off_the_files_is_gits(tmp_path, monkeypatch):
    """claunch-lrt95.21: the worktree list is read off ``worktrees/<x>/gitdir``
    and ``HEAD`` instead of ``git worktree list`` (0.12-0.17 s for this
    machine's 2,379 checkouts). It must be the same list in the same order:
    main first, then the linked ones by path, a detached one with no branch,
    a locked one, and one whose directory is gone (prunable) still listed."""
    root, parent, old, new = _two_round_checkouts(tmp_path, monkeypatch)
    _git(old, "switch", "-q", "--detach")
    locked = tmp_path / "a-locked"
    _git(root, "worktree", "add", "-q", "-b", "s4-l", str(locked))
    _git(root, "worktree", "lock", str(locked))
    gone = tmp_path / "zz-gone"
    _git(root, "worktree", "add", "-q", "-b", "s5-g", str(gone))
    shutil.rmtree(gone)
    work_checkout._checkout_cache.clear()
    mine = work_checkout._repo(str(root))
    hit = work_checkout._repo_read(mine)
    assert work_checkout._listed(mine, str(root), hit) == work_checkout._read_checkouts(str(root))
    assert os.path.normcase(work_checkout._listed(mine, str(root), hit)[0][0]) \
        == os.path.normcase(str(root.resolve()).replace(os.sep, "/"))


def test_a_branch_switch_rereads_only_that_checkout(tmp_path, monkeypatch):
    """The list keeps each entry's reading by its ``HEAD`` modification time:
    after one checkout switches branch, the next build reads that entry
    again and carries every other one over as it was."""
    root, parent, old, new = _two_round_checkouts(tmp_path, monkeypatch)
    mine = work_checkout._repo(str(root))
    _builds(lambda: work_checkout._checkouts(str(root)))
    before = dict(work_checkout._checkout_cache[mine].entries)
    time.sleep(0.02)
    _git(old, "switch", "-q", "--detach")
    listed = _builds(lambda: work_checkout._checkouts(str(root), include_main=True))[0]
    after = work_checkout._checkout_cache[mine].entries
    assert listed == work_checkout._read_checkouts(str(root))
    changed = {name for name in after if after[name] is not before.get(name)}
    assert len(changed) == 1 and after[changed.pop()][2] is None


def test_an_unborn_branch_is_listed_but_is_no_current_branch(tmp_path, monkeypatch):
    """The two readers of a HEAD file share ``worktree.head_ref`` and differ
    on one point by contract (claunch-lrt95.21): a checkout on a branch with
    no commit yet is listed with that branch -- ``git worktree list`` prints
    it -- while ``worktree.current_branch`` answers ``''`` as ``rev-parse``
    does."""
    from claude_launcher import worktree as worktree_mod

    root, _parent, _old, _new = _two_round_checkouts(tmp_path, monkeypatch)
    fresh = tmp_path / "s6-fresh"
    _git(root, "worktree", "add", "-q", "--orphan", "-b", "s6-unborn", str(fresh))
    work_checkout._checkout_cache.clear()
    mine = work_checkout._repo(str(root))
    hit = work_checkout._repo_read(mine)
    listed = work_checkout._listed(mine, str(root), hit)
    assert listed == work_checkout._read_checkouts(str(root))
    assert "s6-unborn" in [branch for _path, branch in listed]
    assert worktree_mod.current_branch(fresh) == ""
