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
