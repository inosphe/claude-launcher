"""The quick-fork's pre-merge reading (claunch-fnu6g.5, plan G0).

The fork records where the shared checkout stood (``forked_branch`` /
``forked_head``); the merge press reads it again (``GET
/api/sessions/{name}/merge-check``) and the web UI confirms before going on;
a self-merge, which nobody presses, carries the reading in its block.
"""

from __future__ import annotations

import asyncio
import subprocess

import pytest

from claude_launcher.daemon import fork_merge_check as fmc
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.mesh import MeshManager

from test_handoff import (  # noqa: F401 - fixtures used by name
    BEARER, _mgr, _register_py_harness, _serve, forkable, typed,
)


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def _commit(repo, name, session=None):
    (repo / name).write_text(name)
    _git(repo, "add", name)
    msg = f"add {name}" + (f"\n\nClaunch-Session: {session}" if session else "")
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _commit(r, "base.txt")
    return r


def _fork(repo, name="a-qf1"):
    branch, head = fmc.fork_point(str(repo))
    return SessionDef(name=name, cwd=str(repo), quick_fork_of="a",
                      forked_branch=branch, forked_head=head)


# ---- the record --------------------------------------------------------- #

def test_the_fork_point_fields_are_written_only_when_set_and_read_back():
    plain = SessionDef(name="x", quick_fork_of="a").to_dict()
    assert "forked_head" not in plain and "forked_branch" not in plain
    rec = SessionDef(name="x", quick_fork_of="a", forked_branch="main", forked_head="abc")
    back = SessionDef.from_dict(rec.to_dict())
    assert (back.forked_branch, back.forked_head) == ("main", "abc")


def test_fork_point_reads_branch_and_head_and_nothing_outside_a_repo(repo, tmp_path):
    branch, head = fmc.fork_point(str(repo))
    assert branch == "main" and head == _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "--detach")
    assert fmc.fork_point(str(repo)) == (None, head)
    bare = tmp_path / "not-a-repo"
    bare.mkdir()
    assert fmc.fork_point(str(bare)) == (None, None)


# ---- the reading -------------------------------------------------------- #

def test_no_record_skips_the_check_and_says_so(repo):
    result = fmc.check(SessionDef(name="a-qf1", cwd=str(repo), quick_fork_of="a"))
    assert result["checked"] is False and result["findings"] is False
    assert result["reason"] == fmc.NO_RECORD
    assert fmc.summary_lines(result) == [fmc.NO_RECORD]


def test_nothing_changed_is_a_clean_reading(repo):
    result = fmc.check(_fork(repo))
    assert result["checked"] is True and result["findings"] is False
    assert result["continuous"] is True and result["branch_changed"] is False
    assert result["fork_commits"]["count"] == 0 and result["other_commits"]["count"] == 0
    assert result["dirty"] == {"count": 0, "sample": []}
    assert result["head"] == result["forked_head"]


def test_commits_split_by_the_trailer_exactly(repo):
    sdef = _fork(repo, name="s19")
    mine = _commit(repo, "mine.txt", session="s19")
    _commit(repo, "longer.txt", session="s191")  # s19 must not own s191's
    _commit(repo, "human.txt")
    result = fmc.check(sdef)
    assert result["findings"] is True
    assert [c["sha"] for c in result["fork_commits"]["sample"]] == [mine]
    assert result["other_commits"]["count"] == 2
    assert {c.get("session") for c in result["other_commits"]["sample"]} == {"s191", None}
    lines = fmc.summary_lines(result)
    assert any(l.startswith("복사본(s19)이 만든 커밋 1개") for l in lines)
    assert any(l.startswith("fork 뒤 기타 커밋 2개") for l in lines)


def test_a_changed_branch_is_found(repo):
    sdef = _fork(repo)
    _git(repo, "switch", "-q", "-c", "other")
    result = fmc.check(sdef)
    assert result["branch_changed"] is True and result["branch"] == "other"
    assert result["findings"] is True
    assert "원본 트리 브랜치 변경: main → other" in fmc.summary_lines(result)


def test_a_history_without_the_recorded_commit_is_not_continuous(repo):
    _commit(repo, "second.txt")
    sdef = _fork(repo)
    _git(repo, "reset", "-q", "--hard", "HEAD~1")
    _commit(repo, "rewritten.txt", session="a-qf1")
    result = fmc.check(sdef)
    assert result["continuous"] is False and result["findings"] is True
    # the range is meaningless without the recorded commit: no commits counted
    assert result["fork_commits"]["count"] == 0
    assert fmc.summary_lines(result)[0].startswith("기록 시점과 이어지지 않음")


def test_uncommitted_changes_are_counted_without_an_author(repo):
    sdef = _fork(repo)
    (repo / "base.txt").write_text("edited")
    (repo / "new.txt").write_text("new")
    result = fmc.check(sdef)
    assert result["dirty"]["count"] == 2
    assert sorted(result["dirty"]["sample"]) == ["base.txt", "new.txt"]
    assert result["findings"] is True
    assert any(l.startswith("원본 트리에 커밋되지 않은 변경 2개(작성자 구분 불가)")
               for l in fmc.summary_lines(result))


def test_a_directory_git_cannot_read_skips_the_check(tmp_path):
    gone = tmp_path / "gone"
    gone.mkdir()
    result = fmc.check(SessionDef(name="a-qf1", cwd=str(gone), quick_fork_of="a",
                                  forked_branch="main", forked_head="0" * 40))
    assert result["checked"] is False and "git 상태를 읽지 못함" in result["reason"]


# ---- the route ---------------------------------------------------------- #

def test_quick_fork_records_the_fork_point_and_the_route_reads_it(home, repo, tmp_path, forkable, typed):
    _register_py_harness()
    head = _git(repo, "rev-parse", "HEAD")

    async def run():
        mgr = _mgr()
        client = await _serve(mgr, MeshManager(mgr, root=tmp_path / "mesh"))
        try:
            mgr.create(SessionDef(name="a", harness="py", cwd=str(repo)))
            resp = await client.post("/api/sessions/a/quick-fork", headers=BEARER)
            assert resp.status == 201, await resp.json()
            sdef = mgr.get("a-qf1").sdef
            assert (sdef.forked_branch, sdef.forked_head) == ("main", head)
            resp = await client.get("/api/sessions/a-qf1/merge-check", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200 and doc["checked"] and not doc["findings"]
            _commit(repo, "fork-work.txt", session="a-qf1")
            doc = await (await client.get("/api/sessions/a-qf1/merge-check", headers=BEARER)).json()
            assert doc["findings"] and doc["fork_commits"]["count"] == 1
            assert doc["head"] == _git(repo, "rev-parse", "HEAD")
            assert doc["lines"] and doc["lines"][0].startswith("복사본(a-qf1)")
            # not a quick-fork: nothing to check
            resp = await client.get("/api/sessions/a/merge-check", headers=BEARER)
            assert resp.status == 400
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_fork_without_a_record_answers_skipped(home, tmp_path, forkable, typed):
    _register_py_harness()

    async def run():
        mgr = _mgr()
        client = await _serve(mgr, MeshManager(mgr, root=tmp_path / "mesh"))
        try:
            mgr.create(SessionDef(name="a", harness="py", cwd=str(tmp_path)))
            mgr.create(SessionDef(name="a-qf9", harness="py", cwd=str(tmp_path),
                                  parent="a", quick_fork_of="a"))
            doc = await (await client.get("/api/sessions/a-qf9/merge-check", headers=BEARER)).json()
            assert doc["checked"] is False and doc["lines"] == [fmc.NO_RECORD]
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_self_merge_carries_the_reading_in_its_block(home, repo, tmp_path, forkable, typed):
    _register_py_harness()

    async def run():
        mgr = _mgr()
        client = await _serve(mgr, MeshManager(mgr, root=tmp_path / "mesh"))
        try:
            mgr.create(SessionDef(name="a", harness="py", cwd=str(repo)))
            resp = await client.post("/api/sessions/a/quick-fork",
                                     json={"self_merge_allowed": True}, headers=BEARER)
            assert resp.status == 201
            _commit(repo, "fork-work.txt", session="a-qf1")
            resp = await client.post("/api/sessions/a-qf1/handoff",
                                     json={"text": "done"}, headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200 and doc["ended"] is True
            assert doc["merge_check"]["fork_commits"]["count"] == 1
            block = [t for n, t in typed if n == "a"][-1]
            assert "merge check (a-qf1 merged on its own, no press): 복사본(a-qf1)이 만든 커밋 1개" in block
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_pressed_merge_carries_no_reading_line(home, repo, tmp_path, forkable, typed):
    """The press's popup showed the reading; the block is unchanged."""
    _register_py_harness()

    async def run():
        mgr = _mgr()
        client = await _serve(mgr, MeshManager(mgr, root=tmp_path / "mesh"))
        try:
            mgr.create(SessionDef(name="a", harness="py", cwd=str(repo)))
            await client.post("/api/sessions/a/quick-fork", headers=BEARER)
            await client.post("/api/sessions/a-qf1/handoff", json={}, headers=BEARER)
            resp = await client.post("/api/sessions/a-qf1/handoff",
                                     json={"text": "done"}, headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200 and "merge_check" not in doc
            block = [t for n, t in typed if n == "a"][-1]
            assert "merge check" not in block
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


# ---- G1: the disposition (claunch-fnu6g.6) ------------------------------- #
#
# The press pins ``<forked_head>..<HEAD>`` and picks what happens to the
# commits the origin's branch lacks. The daemon applies the pinned range at
# completion or right before a kill; nothing committed after the press is
# touched. A forced merge is plumbing (no checkout), only under five guards,
# and an archive is a named ref, never ``git stash``.

def _fork_on_its_own_branch(repo, name="a-qf1", branch="copy"):
    """A fork record at the current HEAD, then the copy's branch and one
    commit -- the range a forced merge would take."""
    sdef = _fork(repo, name=name)
    _git(repo, "switch", "-q", "-c", branch)
    _commit(repo, "work.txt", session=name)
    return sdef


def _tree_state(repo):
    return {
        "refs": _git(repo, "for-each-ref", "--format=%(refname) %(objectname)"),
        "head": _git(repo, "rev-parse", "HEAD"),
        "branch": _git(repo, "symbolic-ref", "--short", "HEAD"),
        "status": _git(repo, "status", "--porcelain"),
        "base": (repo / "base.txt").read_text(),
    }


def test_unmerged_commits_are_what_the_origin_branch_lacks(repo):
    sdef = _fork_on_its_own_branch(repo)
    result = fmc.check(sdef)
    unmerged = result["unmerged"]
    assert unmerged["base"] == "main" and unmerged["count"] == 1
    assert [c["sha"] for c in unmerged["fork_commits"]["sample"]] == [
        _git(repo, "rev-parse", "HEAD")]
    assert result["findings"] is True


def test_commits_on_the_origin_branch_are_not_unmerged(repo):
    sdef = _fork(repo)
    _commit(repo, "work.txt", session="a-qf1")
    assert fmc.check(sdef)["unmerged"]["count"] == 0


def _facts(**over):
    base = {"forked_branch": "feature", "base_branch": "master",
            "main_checkout": False, "checked_out_elsewhere": None,
            "dirty_count": 0}
    base.update(over)
    return base


def test_the_guards_allow_a_clean_linked_idle_tree():
    verdict = fmc.guards(facts=_facts(), landing=False, target_status="idle")
    assert verdict == {"allowed": True, "reasons": {}}


@pytest.mark.parametrize("over,landing,status,key", [
    ({"forked_branch": "master"}, False, "idle", "base_branch"),
    ({"forked_branch": None}, False, "idle", "branch"),
    ({"main_checkout": True}, False, "idle", "checkout"),
    ({"main_checkout": None}, False, "idle", "checkout"),
    ({"checked_out_elsewhere": "/elsewhere"}, False, "idle", "checkout"),
    ({"dirty_count": 2}, False, "idle", "dirty"),
    ({"dirty_count": None}, False, "idle", "dirty"),
    ({}, True, "idle", "landing"),
    ({}, None, "idle", "landing"),
    ({}, False, "busy", "status"),
    ({}, False, None, "status"),
])
def test_each_guard_disables_with_a_reason(over, landing, status, key):
    verdict = fmc.guards(facts=_facts(**over), landing=landing,
                         target_status=status)
    assert verdict["allowed"] is False
    assert key in verdict["reasons"], verdict["reasons"]


def test_guard_facts_read_the_checkout(repo):
    facts = fmc.guard_facts(_fork(repo))
    assert facts["forked_branch"] == "main"
    assert facts["base_branch"] == "master"   # no origin/HEAD in a bare tmp repo
    assert facts["main_checkout"] is True     # the tmp repo is the main checkout
    assert facts["dirty_count"] == 0


def test_archive_makes_a_ref_on_head_and_never_stashes(repo, tmp_path):
    head = _git(repo, "rev-parse", "HEAD")
    (repo / "dirty.txt").write_text("x")
    (repo / "base.txt").write_text("edited")
    out = fmc.archive(str(repo), "a-qf1", scratch_dir=str(tmp_path / "scratch"))
    assert out["ref"].startswith("refs/claunch/discarded/a-qf1/")
    assert _git(repo, "rev-parse", out["ref"]) == out["commit"]
    # the commit's single parent is HEAD, and its tree holds the worktree
    assert _git(repo, "rev-parse", f"{out['commit']}^") == head
    assert _git(repo, "rev-list", "--count", f"{out['commit']}^..{out['commit']}") == "1"
    assert "dirty.txt" in _git(repo, "ls-tree", "-r", "--name-only", out["commit"])
    # HEAD, the index and the worktree are untouched; no stash was made
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _git(repo, "stash", "list") == ""
    assert (repo / "dirty.txt").exists()
    assert (repo / "base.txt").read_text() == "edited"


def test_merge_pinned_moves_only_the_origin_branch(repo):
    sdef = _fork_on_its_own_branch(repo)
    tip = _git(repo, "rev-parse", "HEAD")
    before = _git(repo, "rev-parse", "refs/heads/main")
    out = fmc.merge_pinned(str(repo), branch="main", tip=tip, session=sdef.name)
    assert out["ok"] is True
    assert _git(repo, "rev-parse", "refs/heads/main") == out["commit"]
    parents = _git(repo, "rev-list", "--parents", "-n1", out["commit"]).split()
    assert parents[1] == before and parents[2] == tip
    assert _git(repo, "rev-parse", "refs/heads/copy") == tip


def test_a_conflicting_merge_changes_no_ref_index_or_worktree(repo):
    _fork(repo)
    _git(repo, "switch", "-q", "-c", "copy")
    (repo / "base.txt").write_text("copy version")
    _git(repo, "commit", "-qam", "copy edit")
    tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "main")
    (repo / "base.txt").write_text("main version")
    _git(repo, "commit", "-qam", "main edit")
    before = _tree_state(repo)
    out = fmc.merge_pinned(str(repo), branch="main", tip=tip, session="a-qf1")
    assert out["ok"] is False and out["conflict"] == ["base.txt"]
    # merge-tree may write a tree object; no ref, index or worktree moves
    assert _tree_state(repo) == before


def test_the_dry_merge_finds_the_conflict_without_writing(repo):
    _fork(repo)
    _git(repo, "switch", "-q", "-c", "copy")
    (repo / "base.txt").write_text("copy version")
    _git(repo, "commit", "-qam", "copy edit")
    tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "main")
    (repo / "base.txt").write_text("main version")
    _git(repo, "commit", "-qam", "main edit")
    before = _tree_state(repo)
    out = fmc.dry_merge(str(repo), branch="main", tip=tip)
    assert out == {"ok": False, "conflict": ["base.txt"], "reason": "병합 충돌"}
    assert _tree_state(repo) == before


def test_commits_after_the_pin_are_left_and_counted(repo):
    _fork(repo)
    _git(repo, "switch", "-q", "-c", "copy")
    first = _commit(repo, "one.txt", session="a-qf1")
    _commit(repo, "two.txt", session="a-qf1")
    later = fmc.later_commits(str(repo), first, "a-qf1")
    assert later["count"] == 1
    assert later["sample"][0]["sha"] == _git(repo, "rev-parse", "HEAD")


def test_prepare_pins_the_range_and_accepts_every_action(repo):
    sdef = _fork(repo)
    for action in fmc.ACTIONS:
        pinned = fmc.prepare(sdef, {"action": action})
        assert pinned["action"] == action
        assert pinned["base"] == sdef.forked_head
        assert pinned["tip"] == _git(repo, "rev-parse", "HEAD")
    with pytest.raises(ValueError):
        fmc.prepare(sdef, {"action": "nope"})


def test_the_pin_names_the_origin_branch_not_the_copy_branch(repo):
    """A copy that switched the shared checkout to a branch of its own leaves
    the origin's branch behind: the disposition must land on the origin's
    branch, and the checkout is returned to it."""
    sdef = _fork_on_its_own_branch(repo)
    pinned = fmc.prepare(sdef, {"action": "discard"})
    assert pinned["branch"] == "main"
    assert pinned["tip"] == _git(repo, "rev-parse", "refs/heads/copy")


def test_the_switch_back_refuses_a_dirty_tree(repo):
    _fork(repo)
    _git(repo, "switch", "-q", "-c", "copy")
    (repo / "base.txt").write_text("dirty")
    out = fmc.switch_back(str(repo), "main")
    assert out["switched"] is False and "미커밋 변경" in out["reason"]
    assert _git(repo, "symbolic-ref", "--short", "HEAD") == "copy"


# ---- the D guard distinguishes a daemon write ---------------------------- #

def _tree_record(repo):
    from claude_launcher.daemon import tree_access
    root = tree_access.tree_root(str(repo))
    tree_access._save_trees({root: {"owner": "a", "co_writers": []}})
    return root


def test_a_daemon_write_excuses_exactly_one_matching_transition(repo):
    from claude_launcher.daemon import tree_access
    root = _tree_record(repo)
    before = {"path": root, "head": "h1", "branch": "b1", "index": "i1"}
    after = {"path": root, "head": "h2", "branch": "b2", "index": "i2"}
    assert tree_access.note_daemon_write(
        str(repo), session="a-qf1", what="forced-merge", before=before, after=after)
    first = tree_access.consume_daemon_write(str(repo), before, after)
    assert first["what"] == "forced-merge"
    # consumed once: the same record cannot excuse a second transition
    assert tree_access.consume_daemon_write(str(repo), before, after) is None
    # a transition no record describes is never excused
    other_before = {"path": root, "head": "x", "branch": "b1", "index": "i1"}
    other_after = {"path": root, "head": "y", "branch": "b1", "index": "i1"}
    assert tree_access.consume_daemon_write(str(repo), other_before, other_after) is None


def test_daemon_write_records_are_capped(repo):
    from claude_launcher.daemon import tree_access
    root = _tree_record(repo)
    for n in range(tree_access.DAEMON_WRITES_KEPT + 4):
        tree_access.note_daemon_write(
            str(repo), session="a-qf1", what=f"m{n}",
            before={"path": root, "head": f"h{n}", "branch": "b", "index": "i"},
            after={"path": root, "head": f"h{n + 1}", "branch": "b", "index": "i"})
    rec = tree_access.load_trees()[root]
    assert len(rec["daemon_writes"]) == tree_access.DAEMON_WRITES_KEPT
    assert rec["daemon_writes"][-1]["what"] == f"m{tree_access.DAEMON_WRITES_KEPT + 3}"


def test_no_record_leaves_the_change_a_violation(repo):
    """The record is the only excuse: a checkout with no tree record never
    has a daemon write to consume."""
    from claude_launcher.daemon import tree_access
    before = {"path": tree_access.tree_root(str(repo)), "head": "a",
              "branch": "b", "index": "c"}
    after = {"path": before["path"], "head": "d", "branch": "e", "index": "f"}
    assert tree_access.note_daemon_write(
        str(repo), session="a-qf1", what="x", before=before, after=after) is None
    assert tree_access.consume_daemon_write(str(repo), before, after) is None


# ---- the routes ---------------------------------------------------------- #

def test_the_route_reports_target_unmerged_guards_and_actions(
        home, repo, tmp_path, forkable, typed):
    _register_py_harness()

    async def run():
        mgr = _mgr()
        client = await _serve(mgr, MeshManager(mgr, root=tmp_path / "mesh"))
        try:
            mgr.create(SessionDef(name="a", harness="py", cwd=str(repo)))
            resp = await client.post("/api/sessions/a/quick-fork", headers=BEARER)
            assert resp.status == 201, await resp.json()
            _git(repo, "switch", "-q", "-c", "copy")
            _commit(repo, "work.txt", session="a-qf1")
            doc = await (await client.get(
                "/api/sessions/a-qf1/merge-check", headers=BEARER)).json()
            assert doc["target"] == "a"
            assert doc["unmerged"]["count"] == 1
            # the test repository is a main checkout: a forced merge is refused
            assert doc["guards"]["allowed"] is False
            assert "checkout" in doc["guards"]["reasons"]
            assert doc["actions"] == ["message", "discard"]
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_pressed_discard_pins_the_range_and_applies_it_on_complete(
        home, repo, tmp_path, forkable, typed):
    _register_py_harness()

    async def run():
        mgr = _mgr()
        client = await _serve(mgr, MeshManager(mgr, root=tmp_path / "mesh"))
        try:
            mgr.create(SessionDef(name="a", harness="py", cwd=str(repo)))
            await client.post("/api/sessions/a/quick-fork", headers=BEARER)
            _git(repo, "switch", "-q", "-c", "copy")
            tip = _commit(repo, "work.txt", session="a-qf1")
            resp = await client.post("/api/sessions/a-qf1/handoff",
                                     json={"premerge": {"action": "discard"}},
                                     headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["premerge"]["action"] == "discard"
            row = client.server.app["handoff"].pending["a-qf1"]
            assert row["premerge"]["tip"] == tip and row["premerge"]["base"]
            resp = await client.post("/api/sessions/a-qf1/handoff",
                                     json={"text": "done"}, headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200 and doc["ended"] is True, doc
            block = [t for n, t in typed if n == "a"][-1]
            assert "premerge disposition (a-qf1)" in block
            assert "보관 ref refs/claunch/discarded/a-qf1/" in block
            assert _git(repo, "for-each-ref", "refs/claunch/discarded") != ""
            # the checkout was returned to the origin's branch
            assert _git(repo, "symbolic-ref", "--short", "HEAD") == "main"
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_the_second_press_applies_the_disposition_before_the_kill(
        home, repo, tmp_path, forkable, typed):
    _register_py_harness()

    async def run():
        mgr = _mgr()
        client = await _serve(mgr, MeshManager(mgr, root=tmp_path / "mesh"))
        try:
            mgr.create(SessionDef(name="a", harness="py", cwd=str(repo)))
            await client.post("/api/sessions/a/quick-fork", headers=BEARER)
            _git(repo, "switch", "-q", "-c", "copy")
            _commit(repo, "work.txt", session="a-qf1")
            await client.post("/api/sessions/a-qf1/handoff",
                              json={"premerge": {"action": "message"}},
                              headers=BEARER)
            # the second press chooses again; the pinned range is kept
            resp = await client.post("/api/sessions/a-qf1/kill",
                                     json={"premerge": {"action": "discard"}},
                                     headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["premerge"]["action"] == "discard"
            assert any("보관 ref" in line for line in doc["premerge"]["lines"])
            assert _git(repo, "for-each-ref", "refs/claunch/discarded") != ""
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_message_press_takes_no_commit_and_lands_its_line(
        home, repo, tmp_path, forkable, typed):
    _register_py_harness()

    async def run():
        mgr = _mgr()
        client = await _serve(mgr, MeshManager(mgr, root=tmp_path / "mesh"))
        try:
            mgr.create(SessionDef(name="a", harness="py", cwd=str(repo)))
            await client.post("/api/sessions/a/quick-fork", headers=BEARER)
            _git(repo, "switch", "-q", "-c", "copy")
            main_before = _git(repo, "rev-parse", "refs/heads/main")
            first = _commit(repo, "work.txt", session="a-qf1")
            await client.post("/api/sessions/a-qf1/handoff",
                              json={"premerge": {"action": "message"}},
                              headers=BEARER)
            _commit(repo, "after.txt", session="a-qf1")   # after the pin
            resp = await client.post("/api/sessions/a-qf1/handoff",
                                     json={"text": "done"}, headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200 and doc["ended"] is True, doc
            block = [t for n, t in typed if n == "a"][-1]
            assert "머지하지 않음" in block
            assert "누른 뒤 생긴 커밋 1개는 그대로 남김" in block
            # nothing was merged into the origin's branch
            assert _git(repo, "rev-parse", "refs/heads/main") == main_before
            assert first != main_before
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_deferred_ending_still_applies_the_pinned_disposition(
        home, repo, tmp_path, forkable, typed, monkeypatch):
    """A kill that becomes a wind-down drops the pending row on its way in
    (``_winding_down`` forgets it). The pin is read before that, so the
    disposition the press chose is applied either way; the checkout is left
    alone because the process has not gone."""
    from claude_launcher.daemon import api as api_mod

    _register_py_harness()

    async def run():
        async def wind_down(request, session, **kw):
            request.app["handoff"].forget(session.sdef.name)
            return True

        monkeypatch.setattr(api_mod, "_winding_down", wind_down)
        mgr = _mgr()
        client = await _serve(mgr, MeshManager(mgr, root=tmp_path / "mesh"))
        try:
            mgr.create(SessionDef(name="a", harness="py", cwd=str(repo)))
            await client.post("/api/sessions/a/quick-fork", headers=BEARER)
            _git(repo, "switch", "-q", "-c", "copy")
            _commit(repo, "work.txt", session="a-qf1")
            await client.post("/api/sessions/a-qf1/handoff",
                              json={"premerge": {"action": "discard"}},
                              headers=BEARER)
            resp = await client.post("/api/sessions/a-qf1/kill", headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200 and doc.get("winding_down") is True, doc
            assert doc["premerge"]["action"] == "discard"
            assert any("종료 유예" in line for line in doc["premerge"]["lines"])
            assert _git(repo, "for-each-ref", "refs/claunch/discarded") != ""
            # the process is still alive and the checkout was not switched
            assert mgr.get("a-qf1").exited is False
            assert _git(repo, "symbolic-ref", "--short", "HEAD") == "copy"
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


# ---- the second press's archive (claunch-fnu6g.6.1) --------------------- #

def test_the_second_press_archives_the_checkout_when_it_asks(
        home, repo, tmp_path, forkable, typed):
    """The dialog's second press can choose to keep the work too. The
    checkout as it stands is snapshotted onto ``refs/claunch/discarded/``
    with the first press's shape: a ``HEAD`` parent, and nothing merged into
    the origin's branch."""
    _register_py_harness()

    async def run():
        mgr = _mgr()
        client = await _serve(mgr, MeshManager(mgr, root=tmp_path / "mesh"))
        try:
            mgr.create(SessionDef(name="a", harness="py", cwd=str(repo)))
            await client.post("/api/sessions/a/quick-fork", headers=BEARER)
            _git(repo, "switch", "-q", "-c", "copy")
            _commit(repo, "work.txt", session="a-qf1")
            main_before = _git(repo, "rev-parse", "refs/heads/main")
            await client.post("/api/sessions/a-qf1/handoff",
                              json={"premerge": {"action": "message"}},
                              headers=BEARER)
            (repo / "dirty.txt").write_text("after the press\n")   # uncommitted
            head_now = _git(repo, "rev-parse", "HEAD")
            resp = await client.post("/api/sessions/a-qf1/kill",
                                     json={"premerge": {"action": "message",
                                                        "archive": True}},
                                     headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            snap = doc["premerge"]["archive"]
            assert snap["ref"].startswith("refs/claunch/discarded/a-qf1/")
            assert _git(repo, "rev-parse", snap["ref"]) == snap["commit"]
            assert _git(repo, "rev-parse", f"{snap['commit']}^") == head_now
            changed = [l for l in _git(repo, "show", "--name-only",
                                       "--format=", snap["commit"]).splitlines() if l]
            assert changed == ["dirty.txt"]
            assert _git(repo, "rev-parse", "refs/heads/main") == main_before
            assert any("미반영 변경 보관" in line
                       for line in doc["premerge"]["lines"])
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_the_second_press_without_archive_leaves_no_ref(
        home, repo, tmp_path, forkable, typed):
    """``archive`` absent or false: exactly the old behaviour, no ref."""
    _register_py_harness()

    async def run():
        mgr = _mgr()
        client = await _serve(mgr, MeshManager(mgr, root=tmp_path / "mesh"))
        try:
            mgr.create(SessionDef(name="a", harness="py", cwd=str(repo)))
            await client.post("/api/sessions/a/quick-fork", headers=BEARER)
            _git(repo, "switch", "-q", "-c", "copy")
            _commit(repo, "work.txt", session="a-qf1")
            await client.post("/api/sessions/a-qf1/handoff",
                              json={"premerge": {"action": "message"}},
                              headers=BEARER)
            (repo / "dirty.txt").write_text("after the press\n")
            resp = await client.post("/api/sessions/a-qf1/kill",
                                     json={"premerge": {"action": "message"}},
                                     headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["premerge"]["archive"] is None
            assert _git(repo, "for-each-ref", "refs/claunch/discarded") == ""
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_a_failed_archive_does_not_stop_the_kill_disposition(
        home, repo, tmp_path, forkable, typed, monkeypatch):
    """Losing the archive is a line, not a stop: the disposition the press
    chose is still applied, the same contract the first press has."""
    _register_py_harness()

    def boom(*args, **kwargs):
        raise fmc.ArchiveError("index unavailable")

    monkeypatch.setattr(fmc, "archive", boom)

    async def run():
        mgr = _mgr()
        client = await _serve(mgr, MeshManager(mgr, root=tmp_path / "mesh"))
        try:
            mgr.create(SessionDef(name="a", harness="py", cwd=str(repo)))
            await client.post("/api/sessions/a/quick-fork", headers=BEARER)
            _git(repo, "switch", "-q", "-c", "copy")
            _commit(repo, "work.txt", session="a-qf1")
            await client.post("/api/sessions/a-qf1/handoff",
                              json={"premerge": {"action": "message"}},
                              headers=BEARER)
            (repo / "dirty.txt").write_text("after the press\n")
            resp = await client.post("/api/sessions/a-qf1/kill",
                                     json={"premerge": {"action": "message",
                                                        "archive": True}},
                                     headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            assert doc["premerge"]["action"] == "message"
            assert any("보관 실패" in line for line in doc["premerge"]["lines"])
            assert _git(repo, "for-each-ref", "refs/claunch/discarded") == ""
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())


def test_the_second_press_archive_keeps_the_first_pin(
        home, repo, tmp_path, forkable, typed, monkeypatch):
    """The archive is its own snapshot: the row the first press pinned and
    the range ``apply_pending`` is given stay exactly as they were."""
    _register_py_harness()
    seen = []
    real = fmc.apply_pending

    def capture(cwd, session, pending, **kwargs):
        seen.append(dict(pending))
        return real(cwd, session, pending, **kwargs)

    monkeypatch.setattr(fmc, "apply_pending", capture)

    async def run():
        mgr = _mgr()
        client = await _serve(mgr, MeshManager(mgr, root=tmp_path / "mesh"))
        try:
            base0 = _git(repo, "rev-parse", "HEAD")
            mgr.create(SessionDef(name="a", harness="py", cwd=str(repo)))
            await client.post("/api/sessions/a/quick-fork", headers=BEARER)
            _git(repo, "switch", "-q", "-c", "copy")
            tip_pressed = _commit(repo, "work.txt", session="a-qf1")
            first = await client.post(
                "/api/sessions/a-qf1/handoff",
                json={"premerge": {"action": "message", "archive": True}},
                headers=BEARER)
            assert first.status == 200, await first.text()
            refs_then = _git(repo, "for-each-ref", "--format=%(refname)",
                             "refs/claunch/discarded").splitlines()
            assert len(refs_then) == 1
            _commit(repo, "after.txt", session="a-qf1")   # after the pin
            # the ref name carries a whole-second stamp; two presses in one
            # second would land on the same ref and the second would replace
            # the first. That collision is the archive's own (pre-existing),
            # and this test is about the row and the range, so wait it out.
            await asyncio.sleep(1.1)
            resp = await client.post("/api/sessions/a-qf1/kill",
                                     json={"premerge": {"action": "message",
                                                        "archive": True}},
                                     headers=BEARER)
            doc = await resp.json()
            assert resp.status == 200, doc
            applied = seen[-1]
            assert applied["base"] == base0
            assert applied["tip"] == tip_pressed
            assert applied["branch"] == "main"
            assert applied["action"] == "message"
            # the first press's snapshot keeps its place in the row ...
            assert [applied["archive"]["ref"]] == refs_then
            # ... and the second press's is a second ref of its own
            assert doc["premerge"]["archive"]["ref"] != refs_then[0]
            refs_now = _git(repo, "for-each-ref", "--format=%(refname)",
                            "refs/claunch/discarded").splitlines()
            assert sorted(refs_now) == sorted(
                refs_then + [doc["premerge"]["archive"]["ref"]])
            await mgr.shutdown_all()
        finally:
            await client.close()

    asyncio.run(run())

