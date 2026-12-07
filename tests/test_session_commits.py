"""A session's commits, read back off the stamps ``commit-stamp`` leaves.

Four surfaces, and each group below owns one of them:

* :mod:`claude_launcher.session_commits` — whose commits a commit is, which
  is a question ``--grep`` alone answers wrongly (``s19`` would collect
  ``s191``'s work), and where the walk has to start from for a worker's
  feature branch to be visible at all.
* ``claunch commits`` — the terminal's handle on the same read.
* the daemon — ``/api/sessions/<name>/meta`` carries it, so the detail panel
  and the terminal cannot drift apart.
* ``improv-worker`` — the workflow that must actually demand the stamp and
  the per-commit issue comment, in both layers.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from claude_launcher import cli, session_commits


def git(*args, cwd) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    )


@pytest.fixture
def repo(tmp_path, monkeypatch, repo_template):
    """A real repository, because the whole module is a git query.

    ``GIT_CEILING_DIRECTORIES`` is set for the same reason the ctxsize tests
    set it: pytest's basetemp can sit inside a checkout, and git's discovery
    walks upward — without it a "not a repository" case quietly becomes a
    query against the repository under test.
    """
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    return repo_template("session-commits", _build_repo, tmp_path / "repo")


def _build_repo(r: Path) -> None:
    git("init", "-q", "-b", "master", cwd=r)
    git("config", "user.email", "t@example.com", cwd=r)
    git("config", "user.name", "t", cwd=r)


def commit(repo: Path, subject: str, *, session=None, worktree=None, body="") -> str:
    """One commit, stamped the way the skill teaches — or not stamped at all."""
    n = len(list(repo.glob("f*.txt"))) + 1
    (repo / f"f{n}.txt").write_text(subject, encoding="utf-8")
    git("add", "-A", cwd=repo)
    message = subject
    if body:
        message += "\n\n" + body
    trailers = []
    if session:
        trailers.append(f"{session_commits.SESSION_TRAILER}: {session}")
    if worktree:
        trailers.append(f"{session_commits.WORKTREE_TRAILER}: {worktree}")
    if trailers:
        message += "\n\n" + "\n".join(trailers)
    git("commit", "-q", "-m", message, cwd=repo)
    return git("rev-parse", "--short", "HEAD", cwd=repo).stdout.strip()


# --------------------------------------------------------------------------- #
# whose commit is it
# --------------------------------------------------------------------------- #
def test_a_stamped_commit_is_attributed_and_an_unstamped_one_is_not(repo):
    """The trailer is the whole record. A commit without one is not "missing
    from the list" — it is not this session's commit, which is exactly what
    ``commit-stamp`` says an omitted stamp means."""
    mine = commit(repo, "feat: stamped", session="s191")
    commit(repo, "chore: unstamped")
    found = session_commits.for_session(repo, "s191")
    assert [c["short"] for c in found] == [mine]


def test_a_shorter_session_name_does_not_collect_a_longer_ones_work(repo):
    """``--grep`` is a substring filter on the walk and would hand ``s19``
    every commit ``s191`` made. The exact trailer comparison is what stops
    it, so this is the test that fails if that check is ever dropped."""
    long_one = commit(repo, "feat: for s191", session="s191")
    short_one = commit(repo, "feat: for s19", session="s19")
    assert [c["short"] for c in session_commits.for_session(repo, "s19")] == [short_one]
    assert [c["short"] for c in session_commits.for_session(repo, "s191")] == [long_one]


def test_the_worktree_is_carried_when_stamped_and_absent_when_not(repo):
    commit(repo, "feat: in a worktree", session="s1", worktree="s1-thing")
    commit(repo, "feat: in the main checkout", session="s1")
    main, linked = session_commits.for_session(repo, "s1")
    assert "worktree" not in main
    assert linked["worktree"] == "s1-thing"


def test_the_list_is_newest_first_and_honours_the_limit(repo):
    first = commit(repo, "feat: one", session="s1")
    commit(repo, "feat: two", session="s1")
    third = commit(repo, "feat: three", session="s1")
    assert [c["short"] for c in session_commits.for_session(repo, "s1", limit=1)] == [third]
    assert len(session_commits.for_session(repo, "s1")) == 3
    assert session_commits.for_session(repo, "s1")[-1]["short"] == first


def test_a_commit_on_a_branch_that_is_not_checked_out_still_counts(repo):
    """A worker's commits live on its feature branch, and the directory the
    daemon reads is very often not on it. Walking ``HEAD`` would report a busy
    session as having committed nothing."""
    commit(repo, "chore: base", session="s1")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    on_branch = commit(repo, "feat: on the feature branch", session="s1")
    git("checkout", "-q", "master", cwd=repo)
    assert on_branch in [c["short"] for c in session_commits.for_session(repo, "s1")]


def test_a_trailer_in_the_body_rather_than_the_last_paragraph_is_not_a_stamp(repo):
    """Git reads trailers out of the final paragraph only, and this module
    reads what git reads. A session name quoted mid-message — in a commit
    that talks *about* stamping, which this repository's own history has —
    must not be collected as authorship."""
    commit(
        repo,
        "docs: describe the stamp",
        body=f"we write {session_commits.SESSION_TRAILER}: s1 at the end.\n\nmore prose",
    )
    assert session_commits.for_session(repo, "s1") == []


def test_the_subject_survives_whatever_is_in_it(repo):
    """Records are split on control characters, so a subject full of the
    punctuation a real commit message uses must come back whole."""
    subject = "fix(gate): the tree key — 'a: b' | c, e"
    commit(repo, subject, session="s1")
    assert session_commits.for_session(repo, "s1")[0]["subject"] == subject


@pytest.mark.parametrize("session", ["", "   "])
def test_no_session_name_is_an_empty_list_not_every_commit(repo, session):
    commit(repo, "feat: stamped", session="s1")
    assert session_commits.for_session(repo, session) == []


def test_a_directory_that_is_no_repository_answers_empty_rather_than_raising(
    tmp_path, monkeypatch
):
    """What this pins is the *contract*: describing a session must not be able
    to raise, because a pruned directory would then take out the whole detail
    panel.

    What it does NOT pin, and must not be read as blessing, is that an empty
    list is a good ANSWER here. It is the same value a readable empty
    repository gives, so callers may only say no commit was found -- see
    ``for_session``'s docstring, the two callers' wording, and
    ``claunch-j5kp`` for making the two tellable apart."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    plain = tmp_path / "plain"
    plain.mkdir()
    assert session_commits.for_session(plain, "s1") == []
    assert session_commits.for_session(tmp_path / "gone", "s1") == []
    assert session_commits.for_session(None, "s1") == []


@pytest.fixture
def fresh_sessions(monkeypatch):
    """Each test starts with an empty per-session snapshot; the module keeps
    it across calls on purpose (one walk per session per refs state)."""
    monkeypatch.setattr(session_commits, "_session_snaps", {})


def test_for_session_reuses_one_walk_until_the_refs_move(
    repo, fresh_sessions, monkeypatch
):
    """The detail panel polls ``/api/sessions/<name>/meta`` every two seconds,
    and this walk over every ref was ~440ms of that poll (s7468). The refs are
    the change signal: a new commit moves one and must be seen at once."""
    commit(repo, "feat: one", session="s1")
    walks = []
    real = session_commits._git

    def counting(cwd, *args, **kw):
        if args and args[0] == "log":
            walks.append(args)
        return real(cwd, *args, **kw)

    monkeypatch.setattr(session_commits, "_git", counting)
    first = session_commits.for_session(repo, "s1")
    session_commits.for_session(repo, "s1")
    session_commits.for_session(repo, "s1")
    assert len(walks) == 1
    assert first
    newer = commit(repo, "feat: two", session="s1")
    assert session_commits.for_session(repo, "s1")[0]["short"] == newer
    assert len(walks) == 2


def test_for_session_walks_again_when_the_snapshot_ttl_has_passed(
    repo, fresh_sessions, monkeypatch
):
    """The refs stamp is the fast signal; ``_SESSION_TTL`` is the backstop for
    a change that moves no ref — a commit on a detached HEAD is seen by the
    walk and reported by no ``for-each-ref`` (claunch-gs97a.1).

    Zeroing the TTL makes every snapshot it stores already expired, so the
    same refs must lead to a fresh walk. A second call that answered from the
    snapshot anyway would mean the expiry is stored or read without
    ``_SESSION_TTL`` — a hard-coded window, or a comparison that treats an
    entry as live the moment it is written."""
    commit(repo, "feat: one", session="s1")
    monkeypatch.setattr(session_commits, "_SESSION_TTL", 0)
    walks = []
    real = session_commits._git

    def counting(cwd, *args, **kw):
        if args and args[0] == "log":
            walks.append(args)
        return real(cwd, *args, **kw)

    monkeypatch.setattr(session_commits, "_git", counting)
    first = session_commits.for_session(repo, "s1")
    session_commits.for_session(repo, "s1")
    assert len(walks) == 2
    # The answer itself does not change — only the work done to reach it.
    assert first == session_commits.for_session(repo, "s1")
    assert len(walks) == 3


def test_for_session_hands_out_a_copy_not_its_snapshot(repo, fresh_sessions):
    """A caller that edits a row must not edit the cached answer the next
    poll reads."""
    commit(repo, "feat: one", session="s1")
    rows = session_commits.for_session(repo, "s1")
    rows[0]["subject"] = "tampered"
    assert session_commits.for_session(repo, "s1")[0]["subject"] != "tampered"


def test_summary_is_the_shape_the_panel_reads(repo):
    commit(repo, "feat: one", session="s1", worktree="s1-thing")
    newest = commit(repo, "feat: two", session="s1", worktree="s1-thing")
    s = session_commits.summary(session_commits.for_session(repo, "s1"))
    assert s["count"] == 2
    assert s["latest"] == newest
    assert s["worktrees"] == ["s1-thing"]      # distinct, not one per commit
    assert [c["short"] for c in s["commits"]][0] == newest


def test_summary_of_nothing_is_still_a_shape(repo):
    """The block is drawn for a session that has not committed yet, so the
    empty case must be a whole object rather than something the caller has to
    guard around."""
    s = session_commits.summary([])
    assert s == {"commits": [], "count": 0, "latest": None, "worktrees": []}


# --------------------------------------------------------------------------- #
# the rail card's chips (claunch-h5m6f)
# --------------------------------------------------------------------------- #
@pytest.fixture
def fresh_rail(monkeypatch):
    """Each test starts with empty repository caches; the module keeps them
    across calls on purpose (one walk per repository per refs state)."""
    monkeypatch.setattr(session_commits, "_rail_dirs", {})
    monkeypatch.setattr(session_commits, "_rail_snaps", {})
    # A merged PR's commits are kept past the build as well (claunch-c82uc).
    monkeypatch.setattr(session_commits, "_merged_members", {})


@pytest.fixture
def bypassed(monkeypatch):
    """Read past the snapshot's own PR frame, so the walk is what answers.

    ``_snapshot`` keeps each PR's commits for its lifetime, so a second
    ``rail`` call in one process is answered without reaching
    :func:`_pr_commits_walk` at all. These tests are about the walk, so they
    hand ``_owners`` ``None`` the way a build does outside the session list.
    """
    monkeypatch.setattr(session_commits, "_members_of", lambda common: None)


@pytest.fixture
def remote(tmp_path, repo):
    """A bare remote the repository pushes to, so "pushed" has a meaning."""
    bare = tmp_path / "remote.git"
    git("init", "-q", "--bare", str(bare), cwd=tmp_path)
    git("remote", "add", "origin", str(bare), cwd=repo)
    return bare


def rail_rows(repo, session, prs=None):
    found = session_commits.rail(str(repo), session, prs)
    return found and [(c["short"], c["state"], c.get("pr")) for c in found["commits"]]


def test_rail_marks_merged_pushed_and_local(repo, remote, fresh_rail):
    merged = commit(repo, "feat: on master", session="s1")
    git("push", "-q", "origin", "master", cwd=repo)
    git("checkout", "-qb", "s1-feature", cwd=repo)
    pushed = commit(repo, "feat: pushed", session="s1")
    git("push", "-q", "origin", "s1-feature", cwd=repo)
    local = commit(repo, "feat: not pushed", session="s1")
    assert rail_rows(repo, "s1") == [
        (local, "local", None), (pushed, "pushed", None), (merged, "merged", None),
    ]


def test_rail_counts_local_master_as_merged_without_a_remote(repo, fresh_rail):
    """A local landing (the leader's --no-ff merge) is in master before any
    push; with no remote at all, every unmerged commit is local."""
    on_master = commit(repo, "feat: landed", session="s1")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    off = commit(repo, "feat: off master", session="s1")
    assert rail_rows(repo, "s1") == [(off, "local", None), (on_master, "merged", None)]


def test_rail_frames_an_open_prs_commits_and_not_the_base_under_it(repo, remote, fresh_rail):
    """The head branch also reaches everything master had when it was cut;
    those commits are master's, not the PR's."""
    old = commit(repo, "feat: older work", session="s1")
    git("push", "-q", "origin", "master", cwd=repo)
    git("checkout", "-qb", "s1-feature", cwd=repo)
    a = commit(repo, "feat: a", session="s1")
    b = commit(repo, "feat: b", session="s1")
    git("push", "-q", "origin", "s1-feature", cwd=repo)
    pr = {"number": 7, "branch": "s1-feature", "base": "master"}
    assert rail_rows(repo, "s1", [pr]) == [
        (b, "pushed", 7), (a, "pushed", 7), (old, "merged", None),
    ]


def test_rail_keeps_a_merged_prs_frame_through_its_merge_commit(repo, remote, fresh_rail):
    old = commit(repo, "feat: older work", session="s1")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    a = commit(repo, "feat: a", session="s1")
    git("checkout", "-q", "master", cwd=repo)
    git("merge", "-q", "--no-ff", "-m", "Merge pull request #7", "s1-feature", cwd=repo)
    git("push", "-q", "origin", "master", "s1-feature", cwd=repo)
    pr = {"number": 7, "branch": "s1-feature", "base": "master"}
    assert rail_rows(repo, "s1", [pr]) == [(a, "merged", 7), (old, "merged", None)]


def test_rail_gives_a_stacked_commit_to_the_lower_pr(repo, fresh_rail):
    """Two stacked PRs: the upper branch reaches the lower one's commits too.
    Each commit belongs to the PR whose base does not already have it."""
    commit(repo, "chore: base")
    git("checkout", "-qb", "s1-low", cwd=repo)
    low = commit(repo, "feat: low", session="s1")
    git("checkout", "-qb", "s1-high", cwd=repo)
    high = commit(repo, "feat: high", session="s1")
    prs = [{"number": 8, "branch": "s1-high", "base": "s1-low"},
           {"number": 7, "branch": "s1-low", "base": "master"}]
    assert rail_rows(repo, "s1", prs) == [(high, "local", 8), (low, "local", 7)]


def test_rail_leaves_a_pr_without_a_known_branch_empty(repo, fresh_rail):
    commit(repo, "chore: base")
    mine = commit(repo, "feat: x", session="s1")
    prs = [{"number": 7, "branch": "deleted-after-merge", "base": "master"},
           {"number": 8}]
    assert rail_rows(repo, "s1", prs) == [(mine, "merged", None)]


def test_rail_shows_the_newest_and_counts_the_rest(repo, fresh_rail, monkeypatch):
    monkeypatch.setattr(session_commits, "RAIL_LIMIT", 2)
    for n in range(4):
        commit(repo, f"feat: {n}", session="s1")
    found = session_commits.rail(str(repo), "s1")
    assert [c["subject"] for c in found["commits"]] == ["feat: 3", "feat: 2"]
    assert found["more"] == 2


def test_rail_gives_the_selected_card_every_commit_with_its_state(repo, fresh_rail, monkeypatch):
    """The selected card unfolds its +N (claunch-7myrv): every commit comes
    back, each with a state, and nothing is left to count."""
    monkeypatch.setattr(session_commits, "RAIL_LIMIT", 2)
    oldest = commit(repo, "feat: 0", session="s1")
    for n in range(1, 3):
        commit(repo, f"feat: {n}", session="s1")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    newest = commit(repo, "feat: 3", session="s1")
    assert session_commits.rail(str(repo), "s1")["more"] == 2
    found = session_commits.rail(str(repo), "s1", everything=True)
    assert [c["subject"] for c in found["commits"]] == ["feat: 3", "feat: 2", "feat: 1", "feat: 0"]
    assert found["more"] == 0
    assert found["commits"][0]["short"] == newest and found["commits"][0]["state"] == "local"
    assert found["commits"][-1]["short"] == oldest and found["commits"][-1]["state"] == "merged"
    # The list poll after it still carries the newest few.
    assert len(session_commits.rail(str(repo), "s1")["commits"]) == 2


def test_the_selected_card_reads_every_commit_from_its_own_route(repo, fresh_rail, monkeypatch):
    from claude_launcher.daemon import api, session_prs, work_checkout

    monkeypatch.setattr(session_commits, "RAIL_LIMIT", 1)
    # A session that moved into a worktree: the commits come off that
    # worktree, the PRs off the directory it was started in -- each where
    # the list poll reads it, so selecting the card changes no PR frame.
    started = repo.parent / "started-here"
    started.mkdir()
    monkeypatch.setattr(work_checkout, "of", lambda sdef: str(repo))
    pr_reads = []
    monkeypatch.setattr(session_prs, "for_session",
                        lambda cwd, name: pr_reads.append(cwd) or [])
    for n in range(3):
        commit(repo, f"feat: {n}", session="s1")
    session = type("S", (), {"sdef": type("D", (), {"name": "s1", "cwd": str(started)})()})()
    manager = type("M", (), {"get": lambda self, name: session})()
    request = type("R", (), {"app": {"manager": manager}, "match_info": {"name": "s1"}})()
    body = json.loads(asyncio.run(api.h_session_rail_commits(request)).text)
    assert body["session"] == "s1"
    assert [c["subject"] for c in body["rail_commits"]["commits"]] == ["feat: 2", "feat: 1", "feat: 0"]
    assert body["rail_commits"]["more"] == 0
    assert pr_reads == [api._session_cwd(session)]
    src = (Path(__file__).resolve().parent.parent / "src/claude_launcher/daemon/api.py").read_text(encoding="utf-8")
    assert 'r.add_get("/api/sessions/{name}/rail-commits", h_session_rail_commits)' in src


def test_rail_is_none_when_nothing_was_found(repo, tmp_path, fresh_rail):
    """None, never an empty list: an empty reading is not evidence of no
    commits, and the card draws no line for it."""
    commit(repo, "feat: someone else", session="s191")
    assert session_commits.rail(str(repo), "s19") is None
    assert session_commits.rail(str(tmp_path / "gone"), "s1") is None
    assert session_commits.rail(None, "s1") is None
    assert session_commits.rail(str(repo), "") is None


def test_rail_reuses_one_walk_until_the_refs_move(repo, fresh_rail, monkeypatch):
    """The list poll calls this for every row; one walk per repository per
    refs state is the whole budget."""
    commit(repo, "feat: one", session="s1")
    commit(repo, "feat: theirs", session="s2")
    walks = []
    real = session_commits._git

    def counting(cwd, *args, **kw):
        if args and args[0] == "log":
            walks.append(args)
        return real(cwd, *args, **kw)

    monkeypatch.setattr(session_commits, "_git", counting)
    session_commits.rail(str(repo), "s1")
    session_commits.rail(str(repo), "s2")
    session_commits.rail(str(repo), "s1")
    assert len(walks) == 1
    newer = commit(repo, "feat: two", session="s1")
    assert session_commits.rail(str(repo), "s1")["commits"][0]["short"] == newer
    assert len(walks) == 2


# --------------------------------------------------------------------------- #
# one refs read and one walk per repository per build (claunch-4n9mr)
# --------------------------------------------------------------------------- #
def test_a_list_build_reads_the_refs_once_for_every_checkout_in_a_repository(
        repo, fresh_issues, monkeypatch, tmp_path):
    """The session list calls this for hundreds of rows standing in a handful
    of repositories. ``for-each-ref`` is a property of the repository, so a
    build reads it once -- linked worktrees and the issue panel included."""
    linked = tmp_path / "linked"
    git("worktree", "add", "-q", str(linked), "-b", "side", cwd=repo)
    (linked / "src").mkdir()
    commit(repo, "feat: one", session="s1")
    calls = []
    real = session_commits._git

    def counting(cwd, *args, **kw):
        if args and args[0] == "for-each-ref":
            calls.append(cwd)
        return real(cwd, *args, **kw)

    monkeypatch.setattr(session_commits, "_git", counting)
    session_commits.begin_poll()
    try:
        session_commits.rail(str(repo), "s1")
        session_commits.rail(str(linked), "s1")
        # A cwd inside the worktree, as a session started from a subdirectory
        # has: the common directory is the same repository either way.
        session_commits.rail(str(linked / "src"), "s1")
        session_commits.by_issue(str(linked), ["claunch-4n9mr"])
        session_commits.for_session(str(linked), "s1")
    finally:
        session_commits.end_poll()
    assert len(calls) == 1


def test_the_next_build_sees_a_ref_that_moved_between_builds(repo, fresh_rail):
    """The refs cache lives for one build: a commit made after a build ended
    must be seen by the next one, not up to ``RAIL_TTL`` later."""
    first = commit(repo, "feat: one", session="s1")
    session_commits.begin_poll()
    try:
        found = session_commits.rail(str(repo), "s1")
    finally:
        session_commits.end_poll()
    assert [c["short"] for c in found["commits"]] == [first]
    newer = commit(repo, "feat: two", session="s1")
    session_commits.begin_poll()
    try:
        found = session_commits.rail(str(repo), "s1")
    finally:
        session_commits.end_poll()
    assert found["commits"][0]["short"] == newer


def test_a_list_build_answers_from_the_snapshot_it_has(repo, fresh_rail, monkeypatch):
    """``wait=False`` is the list's call: it answers with the snapshot in hand
    and leaves the walk to a worker, so a build pays no ``git log`` at all.
    The chip is then one refresh behind, never wrong about older commits."""
    commit(repo, "feat: one", session="s1")
    session_commits.rail(str(repo), "s1")
    newer = commit(repo, "feat: two", session="s1")
    walks = []
    kicks = []
    real = session_commits._git

    def counting(cwd, *args, **kw):
        if args and args[0] == "log":
            walks.append(args)
        return real(cwd, *args, **kw)

    monkeypatch.setattr(session_commits, "_git", counting)
    monkeypatch.setattr(session_commits, "_refresh_snapshot",
                        lambda cwd, common: kicks.append(common))
    stale = session_commits.rail(str(repo), "s1", wait=False)
    assert walks == []
    assert kicks
    assert stale["commits"][0]["short"] != newer
    # The worker's rebuild is what the next poll reads.
    session_commits._build_snapshot(str(repo), session_commits._common_dir(str(repo)))
    found = session_commits.rail(str(repo), "s1", wait=False)
    assert found["commits"][0]["short"] == newer


def test_the_second_build_after_a_ref_move_sees_the_new_head(repo, fresh_rail,
                                                             monkeypatch):
    """The freshness contract of ``wait=False``: the build right after a ref
    moves answers with the snapshot it has (a chip one poll behind), the
    rebuild it starts runs, and the build after that one is current. The
    worker runs inline here so the order is fixed instead of timed."""
    commit(repo, "feat: one", session="s1")
    session_commits.begin_poll()
    try:
        session_commits.rail(str(repo), "s1")
    finally:
        session_commits.end_poll()
    newer = commit(repo, "feat: two", session="s1")
    monkeypatch.setattr(session_commits, "_start_worker",
                        lambda target, name: target())
    session_commits.begin_poll()
    try:
        stale = session_commits.rail(str(repo), "s1", wait=False)
    finally:
        session_commits.end_poll()
    assert stale["commits"][0]["short"] != newer
    session_commits.begin_poll()
    try:
        fresh = session_commits.rail(str(repo), "s1", wait=False)
    finally:
        session_commits.end_poll()
    assert fresh["commits"][0]["short"] == newer


def test_a_failed_rebuild_keeps_the_snapshot_and_is_retried_after_the_hold(
        repo, fresh_rail, monkeypatch):
    """When git refuses, the list keeps drawing the snapshot it had -- but
    only one attempt per ``REFRESH_HOLD`` is made, not one per poll, and the
    next attempt after the hold runs again."""
    commit(repo, "feat: one", session="s1")
    session_commits.rail(str(repo), "s1")
    commit(repo, "feat: two", session="s1")
    attempts = []
    monkeypatch.setattr(session_commits, "_build_snapshot",
                        lambda *a, **kw: attempts.append(1))
    monkeypatch.setattr(session_commits, "_start_worker",
                        lambda target, name: target())
    first = session_commits.rail(str(repo), "s1", wait=False)
    assert first is not None
    assert len(attempts) == 1
    # Inside the hold: still the old snapshot, and no second walk.
    again = session_commits.rail(str(repo), "s1", wait=False)
    assert again is not None
    assert len(attempts) == 1
    # Once the hold has passed, the next poll tries again.
    monkeypatch.setattr(session_commits, "REFRESH_HOLD", 0.0)
    session_commits.rail(str(repo), "s1", wait=False)
    assert len(attempts) == 2


def test_a_reader_outside_a_build_reads_the_refs_again(repo, fresh_rail,
                                                       monkeypatch):
    """The per-build refs cache is thread-local and exists only inside a
    build: a single-session route reads git every time, so it can never be
    answered from another build's reading (claunch-4n9mr)."""
    commit(repo, "feat: one", session="s1")
    calls = []
    real = session_commits._git

    def counting(cwd, *args, **kw):
        if args and args[0] == "for-each-ref":
            calls.append(cwd)
        return real(cwd, *args, **kw)

    monkeypatch.setattr(session_commits, "_git", counting)
    session_commits.rail(str(repo), "s1")
    newer = commit(repo, "feat: two", session="s1")
    found = session_commits.rail(str(repo), "s1")
    assert found["commits"][0]["short"] == newer
    assert len(calls) == 2


def test_a_session_outside_a_repository_answers_none_not_an_error(tmp_path):
    """A session started somewhere that is not a checkout must not take the
    list down: the repository cache answers None, and every rail path with it
    (claunch-4n9mr)."""
    stray = tmp_path / "not-a-repo"
    stray.mkdir()
    assert session_commits._poll_refs_of(str(stray)) is None
    assert session_commits.rail(str(stray), "s1") is None
    assert session_commits.by_issue(str(stray), ["claunch-4n9mr"]) == {}


def test_a_rebuilt_snapshot_keeps_the_pr_frames_whose_refs_did_not_move(
        repo, fresh_rail, monkeypatch):
    """A ref moving anywhere in the repository rebuilds the snapshot, and the
    PR frames are the rev-list calls behind it. A frame whose head and base
    shas still hold is not recomputed (claunch-4n9mr)."""
    commit(repo, "chore: the base", session="s2")
    git("checkout", "-q", "-b", "feat", cwd=repo)
    sha = commit(repo, "feat: the pr's work", session="s1")
    prs = [{"number": 7, "branch": "feat", "base": "master"}]
    first = session_commits.rail(str(repo), "s1", prs)
    assert [(c["short"], c.get("pr")) for c in first["commits"]] == [(sha, 7)]
    # A new branch moves the refs (the snapshot is rebuilt) without moving
    # either ref this PR was read against.
    git("checkout", "-q", "master", cwd=repo)
    git("branch", "unrelated", cwd=repo)
    calls = []
    real = session_commits._git

    def counting(cwd, *args, **kw):
        if args and args[0] == "rev-list" and any(
                str(a).endswith("/feat") for a in args):
            calls.append(args)
        return real(cwd, *args, **kw)

    monkeypatch.setattr(session_commits, "_git", counting)
    second = session_commits.rail(str(repo), "s1", prs)
    assert [(c["short"], c.get("pr")) for c in second["commits"]] == [(sha, 7)]
    assert calls == []


# --------------------------------------------------------------------------- #
# an issue's commits, for the Beads panel (claunch-bsije)
# --------------------------------------------------------------------------- #
@pytest.fixture
def fresh_issues(fresh_rail, monkeypatch):
    monkeypatch.setattr(session_commits, "_issue_snaps", {})


def issue_rows(repo, issue_id, issues=None, prs=None):
    found = session_commits.by_issue(str(repo), issues or [issue_id], prs)
    entry = found.get(issue_id) or {}
    return [(c["short"], c["state"], c.get("pr")) for c in entry.get("commits", [])]


def test_by_issue_pairs_a_commit_with_the_id_in_its_message(repo, fresh_issues):
    """The Beads panel asks a different question of the same history: which
    commits are on THIS issue, across every session that touched it."""
    a = commit(repo, "fix(claunch-bsije): the server half", session="s1")
    b = commit(repo, "fix(claunch-other): another issue", session="s2")
    c = commit(repo, "chore: nothing to do with it", session="s3")
    found = session_commits.by_issue(str(repo), ["claunch-bsije", "claunch-other"])
    assert [x["short"] for x in found["claunch-bsije"]["commits"]] == [a]
    assert [x["short"] for x in found["claunch-other"]["commits"]] == [b]
    assert c not in [x["short"] for e in found.values() for x in e["commits"]]


def test_by_issue_reads_the_body_too(repo, fresh_issues):
    """Most ids sit in a body or a trailer rather than the subject; a walk
    that only read subjects would silently miss them."""
    sha = commit(repo, "feat: no id here", session="s1",
                 body="Refs: claunch-bsije\n")
    assert issue_rows(repo, "claunch-bsije") == [(sha, "merged", None)]


def test_by_issue_does_not_let_a_prefix_collect_a_longer_ids_work(repo, fresh_issues):
    """``--grep`` is a substring filter; ``claunch-ab`` must not collect
    ``claunch-abc``'s commit — the same exactness the session trailer keeps."""
    short_id = commit(repo, "feat(claunch-ab): the short one", session="s1")
    commit(repo, "feat(claunch-abc): the long one", session="s2")
    found = session_commits.by_issue(str(repo), ["claunch-ab", "claunch-abc"])
    assert [x["short"] for x in found["claunch-ab"]["commits"]] == [short_id]
    assert len(found["claunch-abc"]["commits"]) == 1


def test_by_issue_marks_the_state_and_frames_the_pr(repo, remote, fresh_issues):
    old = commit(repo, "feat(claunch-bsije): older work", session="s1")
    git("push", "-q", "origin", "master", cwd=repo)
    git("checkout", "-qb", "s1-feature", cwd=repo)
    a = commit(repo, "feat(claunch-bsije): a", session="s1")
    git("push", "-q", "origin", "s1-feature", cwd=repo)
    pr = {"number": 7, "branch": "s1-feature", "base": "master"}
    assert issue_rows(repo, "claunch-bsije", prs=[pr]) == [
        (a, "pushed", 7), (old, "merged", None),
    ]


def test_by_issue_shows_the_newest_and_counts_the_rest(repo, fresh_issues, monkeypatch):
    monkeypatch.setattr(session_commits, "ISSUE_LIMIT", 2)
    for n in range(4):
        commit(repo, f"feat(claunch-bsije): {n}", session="s1")
    found = session_commits.by_issue(str(repo), ["claunch-bsije"])
    assert [x["subject"] for x in found["claunch-bsije"]["commits"]] == [
        "feat(claunch-bsije): 3", "feat(claunch-bsije): 2"]
    assert found["claunch-bsije"]["more"] == 2


def test_by_issue_draws_no_key_for_an_issue_no_commit_names(repo, fresh_issues):
    """Not an empty entry: the panel draws nothing for an issue it has no
    reading for rather than a line claiming there is no work behind it."""
    commit(repo, "feat(claunch-bsije): one", session="s1")
    found = session_commits.by_issue(str(repo), ["claunch-bsije", "claunch-quiet"])
    assert list(found) == ["claunch-bsije"]


def test_by_issue_of_nothing_is_empty(repo, fresh_issues):
    assert session_commits.by_issue(str(repo), []) == {}
    assert session_commits.by_issue(None, ["claunch-bsije"]) == {}


def test_by_issue_does_not_let_a_parent_collect_its_dotted_child(repo, fresh_issues):
    """A board's sub-issues are dotted (`claunch-1u6u6.3`). ``.`` ends a token
    like any other id character, or the parent's card shows the child's
    commits — and which commits it shows would depend on whether the panel
    happened to include the child as well."""
    parent = commit(repo, "feat(claunch-1u6u6): the parent's work", session="s1")
    child = commit(repo, "feat(claunch-1u6u6.3): the child's work", session="s2")
    alone = session_commits.by_issue(str(repo), ["claunch-1u6u6"])
    assert [c["short"] for c in alone["claunch-1u6u6"]["commits"]] == [parent]
    together = session_commits.by_issue(str(repo), ["claunch-1u6u6", "claunch-1u6u6.3"])
    assert [c["short"] for c in together["claunch-1u6u6"]["commits"]] == [parent]
    assert [c["short"] for c in together["claunch-1u6u6.3"]["commits"]] == [child]


def test_by_issue_reads_an_id_that_ends_a_sentence(repo, fresh_issues):
    """A commit message is prose, and prose puts a period after a name —
    ``see claunch-1u6u6.`` is the parent's work, not a sentence about
    nothing. Reading it as no match drew an issue with commits behind it as
    an issue with none."""
    parent = commit(repo, "fix(claunch-1u6u6): the parent's work", session="s1",
                    body="See claunch-1u6u6.\n")
    assert issue_rows(repo, "claunch-1u6u6") == [(parent, "merged", None)]


def test_by_issue_scopes_a_sentence_end_dot_and_a_dotted_child_apart(repo, fresh_issues):
    """The two readings the boundary has to hold at once: ``.`` before a
    digit is a sub-issue (``claunch-1u6u6.3``), and ``.`` anywhere else is
    punctuation (``claunch-1u6u6.``)."""
    parent = commit(repo, "feat(claunch-1u6u6): the parent's work", session="s1")
    child = commit(repo, "feat(claunch-1u6u6.3): the child's work", session="s2")
    prose = commit(repo, "docs: mention claunch-1u6u6.", session="s3")
    together = session_commits.by_issue(
        str(repo), ["claunch-1u6u6", "claunch-1u6u6.3"])
    assert [c["short"] for c in together["claunch-1u6u6"]["commits"]] == [
        prose, parent]
    assert [c["short"] for c in together["claunch-1u6u6.3"]["commits"]] == [child]


def test_by_issue_reuses_one_walk_for_one_issue_set(repo, fresh_issues, monkeypatch):
    """The panel polls; the walk is cached until the refs move or the issue
    set changes. Two panels with different issues are two walks — the key
    carries the ids."""
    commit(repo, "feat(claunch-bsije): one", session="s1")
    commit(repo, "feat(claunch-other): two", session="s1")
    walks = []
    real = session_commits._git

    def counting(cwd, *args, **kw):
        if args and args[0] == "log":
            walks.append(args)
        return real(cwd, *args, **kw)

    monkeypatch.setattr(session_commits, "_git", counting)
    session_commits.by_issue(str(repo), ["claunch-bsije"])
    session_commits.by_issue(str(repo), ["claunch-bsije"])
    assert len(walks) == 1
    session_commits.by_issue(str(repo), ["claunch-other"])
    assert len(walks) == 2
    newer = commit(repo, "feat(claunch-bsije): three", session="s1")
    found = session_commits.by_issue(str(repo), ["claunch-bsije"])
    assert found["claunch-bsije"]["commits"][0]["subject"].endswith("three")
    assert len(walks) == 3



@pytest.fixture
def fresh_kept(fresh_rail, monkeypatch):
    monkeypatch.setattr(session_commits, "_kept_refs", {})


def kept(record, cwds, *, exited_at="e1", created_at="c1", prs=None, read=True):
    return session_commits.kept_rail(
        record, "s1", created_at=created_at, exited_at=exited_at,
        cwds=[str(c) for c in cwds], prs=prs, read=read)


def kept_rows(record):
    view = session_commits.kept_view(record)
    return view and [(c["short"], c["state"], c.get("pr")) for c in view["commits"]]


def count_git(monkeypatch):
    calls = []
    real = session_commits._git

    def counting(cwd, *args, **kw):
        calls.append(args[0])
        return real(cwd, *args, **kw)

    monkeypatch.setattr(session_commits, "_git", counting)
    return calls


def test_kept_rail_reads_once_and_an_all_merged_record_runs_no_git(repo, fresh_kept, monkeypatch):
    a = commit(repo, "feat: a", session="s1")
    record, changed = kept(None, [repo])
    assert changed and kept_rows(record) == [(a, "merged", None)]
    calls = count_git(monkeypatch)
    again, changed = kept(record, [repo])
    assert (again, changed) == (record, False)
    assert calls == []


def test_kept_rail_does_not_look_again_while_the_refs_hold(repo, fresh_kept, monkeypatch):
    commit(repo, "chore: base")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    b = commit(repo, "feat: b", session="s1")
    record, _ = kept(None, [repo])
    assert kept_rows(record) == [(b, "local", None)]
    monkeypatch.setattr(session_commits, "_kept_refs", {})
    calls = count_git(monkeypatch)
    assert kept(record, [repo]) == (record, False)
    # One for-each-ref to see the refs held; no walk, no re-mark.
    assert calls == ["for-each-ref"]
    calls.clear()
    assert kept(record, [repo]) == (record, False)
    assert calls == []  # the refs themselves are shared for RAIL_TTL


def test_kept_rail_marks_a_commit_merged_after_its_worktree_is_gone(
        repo, tmp_path, fresh_kept, monkeypatch):
    commit(repo, "chore: base")
    wt = tmp_path / "wt"
    git("worktree", "add", "-q", "-b", "s1-feature", str(wt), cwd=repo)
    b = commit(wt, "feat: b", session="s1")
    pr = {"number": 7, "branch": "s1-feature", "base": "master"}
    record, _ = kept(None, [wt], prs=[pr])
    assert kept_rows(record) == [(b, "local", 7)]
    git("worktree", "remove", "--force", str(wt), cwd=repo)
    git("merge", "-q", "--no-ff", "-m", "Merge pull request #7", "s1-feature", cwd=repo)
    monkeypatch.setattr(session_commits, "RAIL_TTL", 0)
    settled, changed = kept(record, [wt], prs=[pr])
    assert changed and kept_rows(settled) == [(b, "merged", 7)]
    # Merged is final: nothing is asked of git again, even as refs move.
    commit(repo, "chore: later")
    calls = count_git(monkeypatch)
    assert kept(settled, [wt], prs=[pr]) == (settled, False)
    assert calls == []


def test_kept_rail_finds_a_pr_recorded_after_the_exit(repo, fresh_kept):
    commit(repo, "chore: base")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    b = commit(repo, "feat: b", session="s1")
    record, _ = kept(None, [repo])
    pr = {"number": 9, "branch": "s1-feature", "base": "master"}
    settled, changed = kept(record, [repo], prs=[pr])
    assert changed and kept_rows(settled) == [(b, "local", 9)]


def test_kept_rail_only_adds_when_the_session_ran_again(repo, fresh_kept):
    a = commit(repo, "feat: a", session="s1")
    record, _ = kept(None, [repo])
    gone = {"sha": "f" * 40, "short": "fffffff", "subject": "rewritten away",
            "state": "merged"}
    record = dict(record, rows=record["rows"] + [gone])
    b = commit(repo, "feat: b", session="s1")
    again, changed = kept(record, [repo], exited_at="e2")
    assert changed and again["exited_at"] == "e2"
    assert kept_rows(again) == [(b, "merged", None), (a, "merged", None),
                                ("fffffff", "merged", None)]


def test_kept_rail_reads_a_reused_name_again(repo, fresh_kept):
    commit(repo, "feat: a", session="s1")
    record, _ = kept(None, [repo], created_at="c1")
    assert kept(record, [repo], created_at="c2", read=False) == (None, False)


def test_kept_rail_keeps_nothing_it_could_not_read(repo, tmp_path, fresh_kept):
    """An unreadable repository is not "no commits" (claunch-j5kp); a
    readable one with none of this session's is, and is kept as such."""
    assert kept(None, [tmp_path / "gone"]) == (None, False)
    assert kept(None, [None]) == (None, False)
    commit(repo, "feat: theirs", session="s191")
    record, changed = kept(None, [tmp_path / "gone", repo])
    assert changed and record["rows"] == [] and kept_rows(record) is None
    assert kept(record, [repo]) == (record, False)


def test_kept_rail_reads_nothing_when_not_allowed(repo, fresh_kept, monkeypatch):
    commit(repo, "feat: a", session="s1")
    calls = count_git(monkeypatch)
    assert kept(None, [repo], read=False) == (None, False)
    assert calls == []


def test_kept_rail_asks_its_budget_only_for_a_repository_found(repo, tmp_path, fresh_kept):
    commit(repo, "feat: a", session="s1")
    asked = []

    def budget():
        asked.append(1)
        return True

    assert kept(None, [tmp_path / "gone", None], read=budget) == (None, False)
    assert asked == []
    record, changed = kept(None, [tmp_path / "gone", repo], read=budget)
    assert changed and kept_rows(record) and asked == [1]
    # Refused once a repository is found: nothing read, nothing kept.
    assert kept(None, [repo], read=lambda: False) == (None, False)


def test_kept_rail_shows_the_newest_and_counts_the_rest(repo, fresh_kept, monkeypatch):
    monkeypatch.setattr(session_commits, "RAIL_LIMIT", 2)
    for n in range(4):
        commit(repo, f"feat: {n}", session="s1")
    record, _ = kept(None, [repo])
    view = session_commits.kept_view(record)
    assert [c["subject"] for c in view["commits"]] == ["feat: 3", "feat: 2"]
    assert view["more"] == 2 and len(record["rows"]) == 4


# --------------------------------------------------------------------------- #
# settling a page per repository (claunch-9d4ll)
# --------------------------------------------------------------------------- #
def _kept_record(repo, name):
    record, changed = session_commits.kept_rail(
        None, name, created_at=f"c-{name}", exited_at=f"e-{name}",
        cwds=[str(repo)])
    assert changed
    return record


def _row_states(record):
    return [(r["sha"], r["state"]) for r in record["rows"]]


def _full_sha(repo):
    return git("rev-parse", "HEAD", cwd=repo).stdout.strip()


def test_settle_batch_marks_the_same_states_as_the_per_record_settle(repo, fresh_kept):
    """claunch-9d4ll: batching must not change a single verdict.

    The fixture holds one merged and one unmerged commit in the same
    repository, so a batch that folded the two records together (or handed
    one record's answer to the other) shows up as a wrong state.
    """
    commit(repo, "chore: base")
    git("checkout", "-qb", "s2-feature", cwd=repo)
    commit(repo, "feat: merged", session="s2")
    merged_sha = _full_sha(repo)
    git("checkout", "-q", "master", cwd=repo)
    git("merge", "-q", "--no-ff", "-m", "Merge s2", "s2-feature", cwd=repo)
    git("checkout", "-qb", "s1-feature", cwd=repo)
    commit(repo, "feat: local", session="s1")
    local_sha = _full_sha(repo)

    r1 = dict(_kept_record(repo, "s1"), stamp="stale-1")
    # s2's commit is already merged; give its stored state the lie the next
    # settle has to correct, so both records go through the marking path.
    r2 = _kept_record(repo, "s2")
    r2 = dict(r2, stamp="stale-2",
              rows=[dict(r, state="local") for r in r2["rows"]])
    batch = session_commits.settle_batch([("s1", r1), ("s2", r2)])
    for name, record in (("s1", r1), ("s2", r2)):
        per, changed = session_commits._settle(record, None)
        assert changed
        assert _row_states(batch[name]) == _row_states(per)
        assert batch[name]["stamp"] == per["stamp"]
    assert _row_states(batch["s1"]) == [(local_sha, "local")]
    assert _row_states(batch["s2"]) == [(merged_sha, "merged")]


def test_settle_batch_re_reads_the_frame_of_a_row_it_turns_merged(
        repo, fresh_kept, monkeypatch):
    """A row the batch turns merged is asked for its PR frame again, as the
    per-record settle asks: a landing can carry the frame with it
    (claunch-9d4ll). The stored frame is the lie the batch has to correct,
    and the per-row path cannot -- it answers "stamp current" afterwards."""
    commit(repo, "chore: base")
    git("checkout", "-qb", "s2-feature", cwd=repo)
    commit(repo, "feat: merged", session="s2")
    merged_sha = _full_sha(repo)
    git("checkout", "-q", "master", cwd=repo)
    git("merge", "-q", "--no-ff", "-m", "Merge s2", "s2-feature", cwd=repo)

    prs = [{"number": 7, "branch": "s2-feature", "base": "master"}]
    record, changed = session_commits.kept_rail(
        None, "s2", created_at="c-s2", exited_at="e-s2",
        cwds=[str(repo)], prs=prs)
    assert changed
    # A stale stamp (the refs moved since this record was read) and a frame
    # a later landing replaced: the settle has to re-read the frame.
    stale = dict(record, stamp="stale",
                 rows=[dict(r, state="local", pr=99) for r in record["rows"]])
    # The PRs each settle path hands to the owner lookup: both must carry the
    # frame list, or the batch would never look at the row's PR at all.
    seen = []
    real_owners = session_commits._owners

    def owners(cwd, refs, prs, shas, members=None):
        seen.append([p.get("number") for p in (prs or [])])
        return real_owners(cwd, refs, prs, shas, members=members)

    monkeypatch.setattr(session_commits, "_owners", owners)
    batch = session_commits.settle_batch([("s2", stale)])
    per, per_changed = session_commits._settle(stale, prs)
    assert per_changed
    assert seen and all(numbers == [7] for numbers in seen)
    frames = [(r["sha"], r["state"], r.get("pr")) for r in batch["s2"]["rows"]]
    assert frames == [(r["sha"], r["state"], r.get("pr")) for r in per["rows"]]
    assert frames == [(merged_sha, "merged", 7)]


def test_settle_batch_walks_the_refs_once_for_two_records(repo, fresh_kept, monkeypatch):
    commit(repo, "chore: base")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    commit(repo, "feat: a", session="s1")
    git("checkout", "-q", "master", cwd=repo)
    git("checkout", "-qb", "s2-feature", cwd=repo)
    commit(repo, "feat: b", session="s2")
    r1 = dict(_kept_record(repo, "s1"), stamp="stale-1")
    r2 = dict(_kept_record(repo, "s2"), stamp="stale-2")
    calls = count_git(monkeypatch)
    session_commits.settle_batch([("s1", r1), ("s2", r2)])
    # One refs read for both records, and one reachability walk for the union
    # of their commits. The per-record path paid one walk per record; the
    # remote probe short-circuits here because the fixture has no remote.
    assert calls.count("for-each-ref") == 1
    assert calls.count("rev-list") == 1


def test_a_failed_batch_leaves_the_record_to_the_per_record_settle(
        repo, fresh_kept, monkeypatch):
    """The half-answer case: the batched reachability read returns None, so
    no stamp is advanced and the per-record settle that follows still
    decides the state (claunch-9d4ll)."""
    commit(repo, "chore: base")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    commit(repo, "feat: a", session="s1")
    sha = _full_sha(repo)
    record = _kept_record(repo, "s1")
    stale = dict(record, stamp="stale")
    real = session_commits._states_of
    monkeypatch.setattr(session_commits, "_states_of", lambda *args, **kw: None)
    assert session_commits.settle_batch([("s1", stale)]) == {}
    monkeypatch.setattr(session_commits, "_states_of", real)
    settled, changed = session_commits._settle(stale, None)
    assert changed and _row_states(settled) == [(sha, "local")]


def test_inside_a_build_two_settles_read_the_refs_once(repo, fresh_kept, monkeypatch):
    """claunch-9d4ll: the settle joins the build's refs, so a repository is
    read once per build however many records settle in it."""
    commit(repo, "chore: base")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    commit(repo, "feat: a", session="s1")
    r1 = dict(_kept_record(repo, "s1"), stamp="stale-1")
    r2 = dict(_kept_record(repo, "s1"), stamp="stale-2")
    calls = count_git(monkeypatch)
    session_commits.begin_poll()
    try:
        session_commits.settle_batch([("s1", r1)])
        session_commits.settle_batch([("s1", r2)])
        assert calls.count("for-each-ref") == 1
    finally:
        session_commits.end_poll()


def test_a_build_sees_a_merge_the_60s_refs_window_would_hide(
        repo, fresh_kept, monkeypatch):
    """The invalidation key has to be read fresh: the 60 s ``_kept_refs``
    window outside a build would keep serving pre-merge refs and leave the
    stamp where it was (claunch-9d4ll)."""
    commit(repo, "chore: base")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    commit(repo, "feat: a", session="s1")
    sha = _full_sha(repo)
    record = _kept_record(repo, "s1")
    common = session_commits._common_dir(str(repo))
    before = session_commits._refs(common)
    monkeypatch.setitem(session_commits._kept_refs, common,
                        (time.monotonic() + 60.0, before))
    git("checkout", "-q", "master", cwd=repo)
    git("merge", "-q", "--no-ff", "-m", "Merge s1", "s1-feature", cwd=repo)
    # Outside a build the window still serves the old refs, as before.
    assert session_commits.settle_batch([("s1", record)]) == {}
    # Inside the build the merge is read and the stamp advances.
    session_commits.begin_poll()
    try:
        batch = session_commits.settle_batch([("s1", record)])
    finally:
        session_commits.end_poll()
    assert _row_states(batch["s1"]) == [(sha, "merged")]


def test_a_moved_ref_re_marks_only_when_the_stamp_moved(repo, fresh_kept, monkeypatch):
    """The stamp is the invalidation key: the same refs make the batch do
    nothing, a ref move (read after the 60 s window) re-marks and advances
    the key (claunch-9d4ll)."""
    commit(repo, "chore: base")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    commit(repo, "feat: a", session="s1")
    sha = _full_sha(repo)
    record = _kept_record(repo, "s1")
    assert _row_states(record) == [(sha, "local")]
    assert session_commits.settle_batch([("s1", record)]) == {}
    git("checkout", "-q", "master", cwd=repo)
    git("merge", "-q", "--no-ff", "-m", "Merge s1", "s1-feature", cwd=repo)
    monkeypatch.setattr(session_commits, "_kept_refs", {})  # the refs window expired
    batch = session_commits.settle_batch([("s1", record)])
    assert _row_states(batch["s1"]) == [(sha, "merged")]
    assert batch["s1"]["stamp"] != record["stamp"]
    assert session_commits.settle_batch([("s1", batch["s1"])]) == {}


def _merged_pr_repo(repo):
    """A repository whose recorded PR is merged with ``--no-ff``.

    The merge is what makes the walk settled: the head's commits are all on
    the base, and the set the merge brought in cannot change again.
    """
    commit(repo, "chore: base")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    commit(repo, "feat: a", session="s1")
    mine = _full_sha(repo)
    git("checkout", "-q", "master", cwd=repo)
    git("merge", "-q", "--no-ff", "-m", "Merge s1", "s1-feature", cwd=repo)
    return mine


def _pr_walks(monkeypatch):
    """Every ``(_owners``) walk the module starts, by its first ``rev-list``."""
    calls = []
    real = session_commits._pr_commits_walk

    def counting(cwd, refs, heads, bases):
        calls.append((tuple(heads), tuple(bases)))
        return real(cwd, refs, heads, bases)

    monkeypatch.setattr(session_commits, "_pr_commits_walk", counting)
    return calls


def test_a_merged_pr_is_walked_once_for_the_process(repo, fresh_rail, bypassed, monkeypatch):
    """claunch-c82uc: 89 % of a build's PR walks are of a head already on its
    base, and the answer is fixed by the (ref, sha) pair the key holds -- but
    ``end_poll`` dropped it and the next build paid the three ``rev-list``
    calls again. Two builds, one walk."""
    _merged_pr_repo(repo)
    prs = [{"number": 7, "branch": "s1-feature", "base": "master"}]
    walks = _pr_walks(monkeypatch)
    for _ in range(2):
        session_commits.begin_poll()
        try:
            found = session_commits.rail(str(repo), "s1", prs)
        finally:
            session_commits.end_poll()
    assert len(walks) == 1
    assert [c["pr"] for c in found["commits"]] == [7]


def test_an_open_pr_is_walked_again_in_the_next_build(repo, fresh_rail, monkeypatch):
    """An open PR's head moves, so its answer is only good for the build that
    read it: outside a build each caller still reads for itself, and two
    builds walk it once each."""
    commit(repo, "chore: base")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    commit(repo, "feat: a", session="s1")
    prs = [{"number": 7, "branch": "s1-feature", "base": "master"}]
    common = session_commits._common_dir(str(repo))
    refs = session_commits._refs(common)
    walks = _pr_walks(monkeypatch)
    # Outside a build ``members`` is None and nothing is kept: two reads.
    session_commits._owners(common, refs, prs, set())
    session_commits._owners(common, refs, prs, set())
    assert len(walks) == 2
    assert session_commits._merged_members == {}
    # Inside one build the repository shares it, and the next build walks again.
    walks.clear()
    for _ in range(2):
        session_commits.begin_poll()
        try:
            session_commits._owners(common, refs, prs, set(),
                                    members=session_commits._members_of(common))
        finally:
            session_commits.end_poll()
    assert len(walks) == 2
    assert session_commits._merged_members == {}


def test_a_stored_merged_walk_gives_what_the_uncached_walk_gives(repo, fresh_rail, bypassed):
    """The kept answer is an answer, not an approximation: the same PR read
    with the store cold and warm carries the same commits."""
    mine = _merged_pr_repo(repo)
    common = session_commits._common_dir(str(repo))
    refs = session_commits._refs(common)
    heads, bases = session_commits._pr_refs(refs, "s1-feature", "master")
    fresh = session_commits._pr_commits_walk(
        common, refs, heads, bases)
    session_commits.begin_poll()
    try:
        session_commits._owners(common, refs, [{"number": 7,
                                                "branch": "s1-feature",
                                                "base": "master"}], {mine})
        warm = session_commits._merged_members
    finally:
        session_commits.end_poll()
    key = (tuple((r, refs[r]) for r in heads if r in refs),
           tuple((r, refs[r]) for r in bases if r in refs))
    assert fresh == (frozenset([mine]), True)
    assert warm[key] == fresh[0]


def test_the_merged_store_is_bounded(repo, fresh_rail, bypassed, monkeypatch):
    """``MAX_ROWS`` bounds rows, not this table. At the cap an entry is
    dropped rather than the table growing, and a dropped entry costs one walk
    and answers the same."""
    mine = _merged_pr_repo(repo)
    common = session_commits._common_dir(str(repo))
    refs = session_commits._refs(common)
    heads, bases = session_commits._pr_refs(refs, "s1-feature", "master")
    key = (tuple((r, refs[r]) for r in heads if r in refs),
           tuple((r, refs[r]) for r in bases if r in refs))
    prs = [{"number": 7, "branch": "s1-feature", "base": "master"}]

    monkeypatch.setattr(session_commits, "_MERGED_MEMBERS_MAX", 1)
    # Take the one slot with another PR, as a long-lived daemon would have.
    session_commits._merged_members[("other",)] = frozenset()
    session_commits._owners(common, refs, prs, {mine})
    assert session_commits._merged_members == {key: frozenset([mine])}
    # Cleared by the next overflow, the same PR is walked and answers the same.
    session_commits._merged_members.clear()
    assert session_commits._owners(common, refs, prs, {mine})[mine] == (1, 7)
    assert session_commits._merged_members[key] == frozenset([mine])


def _failing_git(monkeypatch, fails):
    """``_git`` that answers ``None`` for the call ``fails`` names."""
    real = session_commits._git

    def failing(cwd, *args, **kw):
        if fails(args):
            return None
        return real(cwd, *args, **kw)

    monkeypatch.setattr(session_commits, "_git", failing)


def test_a_failed_merge_walk_is_not_a_settled_answer(repo, fresh_rail, bypassed,
                                                    monkeypatch):
    """claunch-c82uc: ``_git`` folds a timeout, an OSError and a non-zero exit
    into ``None``. A failed ``--ancestry-path`` walk read as "no merge" would
    be kept for the process as an empty answer, and the key only moves when a
    ref moves -- the PR would sit at zero commits until the daemon restarts."""
    _merged_pr_repo(repo)
    common = session_commits._common_dir(str(repo))
    refs = session_commits._refs(common)
    prs = [{"number": 7, "branch": "s1-feature", "base": "master"}]
    _failing_git(monkeypatch, lambda args: "--ancestry-path" in args)
    walk = session_commits._pr_commits_walk(
        common, refs, *session_commits._pr_refs(refs, "s1-feature", "master"))
    assert walk == (frozenset(), False)
    session_commits._owners(common, refs, prs, set())
    assert session_commits._merged_members == {}


def test_a_failed_final_walk_is_not_a_settled_answer(repo, fresh_rail, bypassed,
                                                    monkeypatch):
    """The last ``rev-list`` failing is the same event as the first one
    failing, and is answered the same way: not an answer at all."""
    _merged_pr_repo(repo)
    common = session_commits._common_dir(str(repo))
    refs = session_commits._refs(common)
    prs = [{"number": 7, "branch": "s1-feature", "base": "master"}]
    # The ancestry walk succeeds (it is not the call that fails); the walk of
    # what the merge brought in is the one that does not answer.
    _failing_git(monkeypatch, lambda args: "^" in " ".join(args))
    walk = session_commits._pr_commits_walk(
        common, refs, *session_commits._pr_refs(refs, "s1-feature", "master"))
    assert walk == (frozenset(), False)
    session_commits._owners(common, refs, prs, set())
    assert session_commits._merged_members == {}


def test_prime_rails_settles_the_page_before_the_rows(repo, fresh_kept, monkeypatch):
    """The list's prime marks the page's records once per repository, and the
    per-row path that follows finds the stamp current and runs no git
    (claunch-9d4ll)."""
    from types import SimpleNamespace

    from claude_launcher.daemon import exited_rows

    commit(repo, "chore: base")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    commit(repo, "feat: a", session="s1")
    sha = _full_sha(repo)
    record = _kept_record(repo, "s1")
    exited_rows._save_rail("s1", dict(record, stamp="stale"))
    session = SimpleNamespace(
        exited=True, archived_at=None, created_at="c-s1", exited_at="e-s1",
        sdef=SimpleNamespace(name="s1"))
    exited_rows._rails.pop("s1", None)
    calls = count_git(monkeypatch)
    exited_rows.prime_rails([session])
    saved = exited_rows._load_rail("s1")
    assert [(r["sha"], r["state"]) for r in saved["rows"]] == [(sha, "local")]
    # The fixture has no remote, so the unpushed probe answers without git and
    # the one reachability walk is the whole cost.
    assert calls.count("rev-list") == 1
    calls.clear()
    again, changed = session_commits.kept_rail(
        saved, "s1", created_at="c-s1", exited_at="e-s1",
        cwds=[str(repo)], prs=None)
    assert (again, changed) == (saved, False)
    assert calls == []


def test_prime_rails_reports_the_rows_it_primed(repo, fresh_kept):
    """``prime.rows`` in the list profile is the number of kept records the
    build handed to the batch settle (claunch-9d4ll): the ended rows whose
    records are current, and nothing for a page of live sessions."""
    from types import SimpleNamespace

    from claude_launcher.daemon import exited_rows

    commit(repo, "chore: base")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    commit(repo, "feat: a", session="s1")
    record = _kept_record(repo, "s1")
    exited_rows._save_rail("s1", dict(record, stamp="stale"))
    session = SimpleNamespace(
        exited=True, archived_at=None, created_at="c-s1", exited_at="e-s1",
        sdef=SimpleNamespace(name="s1"))
    exited_rows._rails.pop("s1", None)
    assert exited_rows.prime_rails([session]) == 1
    live = SimpleNamespace(
        exited=False, archived_at=None, created_at="c-s2", exited_at=None,
        sdef=SimpleNamespace(name="s2"))
    assert exited_rows.prime_rails([live]) == 0


def test_prime_rails_reads_a_record_without_holding_the_module_lock(
        repo, fresh_kept, monkeypatch):
    """The first build after a restart loads every kept record; those disk
    reads happen outside the module lock, which a poll queued behind the
    build would otherwise wait on (claunch-9d4ll)."""
    from types import SimpleNamespace

    from claude_launcher.daemon import exited_rows

    commit(repo, "chore: base")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    commit(repo, "feat: a", session="s1")
    record = _kept_record(repo, "s1")
    exited_rows._save_rail("s1", dict(record, stamp="stale"))
    session = SimpleNamespace(
        exited=True, archived_at=None, created_at="c-s1", exited_at="e-s1",
        sdef=SimpleNamespace(name="s1"))
    exited_rows._rails.pop("s1", None)
    held: list = []
    original = exited_rows._load_rail

    def load(name):
        held.append(exited_rows._lock.locked())
        return original(name)

    monkeypatch.setattr(exited_rows, "_load_rail", load)
    exited_rows.prime_rails([session])
    assert held and not any(held)


def test_prime_rails_profiles_its_own_parts(repo, fresh_kept):
    """The list profile splits ``prime`` into the lock wait, the disk reads,
    the batch settle and the git inside it, and the saves (claunch-lrt95.27):
    a 3.3-3.9 s prime recurred live while each part measured in milliseconds
    offline, and only the live line can say which part took the time."""
    from types import SimpleNamespace

    from claude_launcher.daemon import exited_rows, list_profile

    commit(repo, "chore: base")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    commit(repo, "feat: a", session="s1")
    record = _kept_record(repo, "s1")
    exited_rows._save_rail("s1", dict(record, stamp="stale"))
    session = SimpleNamespace(
        exited=True, archived_at=None, created_at="c-s1", exited_at="e-s1",
        sdef=SimpleNamespace(name="s1"))
    exited_rows._rails.pop("s1", None)
    prof = list_profile.Profiler()
    session_commits.begin_poll()
    try:
        assert exited_rows.prime_rails([session], prof) == 1
    finally:
        session_commits.end_poll()
    line = prof.line()
    for part in ("prime.lock=", "prime.load=", "prime.settle=",
                 "prime.git=", "prime.save="):
        assert part in line, (part, line)
    # One record off the disk; the settle read the refs and walked the
    # unmarked commit, so git ran inside it and was counted there.
    assert "prime.loaded=1" in line
    calls = int(line.split("prime.git.calls=")[1].split()[0])
    assert calls >= 2
    # A second prime finds the record kept: nothing is read off the disk.
    again = list_profile.Profiler()
    exited_rows.prime_rails([session], again)
    assert "prime.loaded=0" in again.line()


def test_poll_git_counts_only_inside_a_build(repo, fresh_kept):
    """``poll_git`` tallies the git a build ran on its own thread and nothing
    outside one, so the prime's ``prime.git`` is that build's alone."""
    commit(repo, "chore: base")
    session_commits._git(str(repo), "rev-parse", "HEAD")
    assert session_commits.poll_git() == (0, 0.0)
    session_commits.begin_poll()
    try:
        session_commits._git(str(repo), "rev-parse", "HEAD")
        session_commits._git(str(repo), "rev-parse", "HEAD")
        calls, seconds = session_commits.poll_git()
    finally:
        session_commits.end_poll()
    assert calls == 2 and seconds > 0
    assert session_commits.poll_git() == (0, 0.0)


# --------------------------------------------------------------------------- #
# a rebased-away commit is superseded (claunch-rqtpe)
# --------------------------------------------------------------------------- #
def rebased(repo):
    """s623's shape: the old hash pushed on the feature branch, the same
    change landed on master under a new one (a cherry-pick stands in for the
    rebase; both keep the subject and the trailer)."""
    commit(repo, "chore: base")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    old = commit(repo, "fix: soften the filter", session="s1")
    git("push", "-q", "origin", "s1-feature", cwd=repo)
    git("checkout", "-q", "master", cwd=repo)
    (repo / "other.txt").write_text("master moved on", encoding="utf-8")
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "chore: master moved on", cwd=repo)
    git("cherry-pick", old, cwd=repo)
    git("push", "-q", "origin", "master", cwd=repo)
    new = git("rev-parse", "--short", "HEAD", cwd=repo).stdout.strip()
    return old, new


def superseded_rows(repo, record=None, session="s1"):
    chips = session_commits.rail(str(repo), session)
    record, changed = session_commits.rail_superseded(str(repo), session, chips, record)
    rows = [(c["short"], c["state"], (c.get("superseded") or {}).get("short"))
            for c in chips["commits"]]
    return rows, record, changed


def test_a_rebased_away_commit_is_superseded_by_its_landed_copy(repo, remote, fresh_rail):
    old, new = rebased(repo)
    rows, record, changed = superseded_rows(repo)
    assert rows == [(new, "merged", None), (old, "pushed", new)]
    assert changed and record["by"][git("rev-parse", old, cwd=repo).stdout.strip()]["short"] == new


def test_a_kept_verdict_is_reused_without_reading_a_diff(repo, remote, fresh_rail, monkeypatch):
    old, new = rebased(repo)
    _, record, _ = superseded_rows(repo)
    calls = count_git(monkeypatch)
    rows, again, changed = superseded_rows(repo, json.loads(json.dumps(record)))
    assert rows == [(new, "merged", None), (old, "pushed", new)]
    assert not changed and again == record
    assert "diff-tree" not in calls


def test_the_same_subject_with_another_change_is_not_superseded_and_read_once(
        repo, remote, fresh_rail, monkeypatch):
    commit(repo, "chore: base")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    old = commit(repo, "fix: x", session="s1")
    git("push", "-q", "origin", "s1-feature", cwd=repo)
    git("checkout", "-q", "master", cwd=repo)
    (repo / "f2.txt").write_text("another change", encoding="utf-8")
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "fix: x\n\nClaunch-Session: s1", cwd=repo)
    new = git("rev-parse", "--short", "HEAD", cwd=repo).stdout.strip()
    rows, record, changed = superseded_rows(repo)
    assert rows == [(new, "merged", None), (old, "pushed", None)]
    # The fingerprints are kept: the "no" costs no diff the next time.
    assert changed and record["by"] == {} and len(record["fp"]) == 2
    calls = count_git(monkeypatch)
    _, _, changed = superseded_rows(repo, record)
    assert not changed and "diff-tree" not in calls


def test_another_sessions_landed_copy_does_not_supersede(repo, remote, fresh_rail):
    commit(repo, "chore: base")
    git("checkout", "-qb", "s1-feature", cwd=repo)
    old = commit(repo, "fix: y", session="s1")
    git("push", "-q", "origin", "s1-feature", cwd=repo)
    git("checkout", "-q", "master", cwd=repo)
    (repo / "f2.txt").write_text("fix: y", encoding="utf-8")
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "fix: y\n\nClaunch-Session: s2", cwd=repo)
    rows, _, changed = superseded_rows(repo)
    assert rows == [(old, "pushed", None)] and not changed


def test_context_drift_on_master_still_reads_as_the_same_change(repo, remote, fresh_rail):
    """The case git's patch-id gets wrong (claunch-patchid-context-drift-68mu):
    master changed a line beside the change, so the rebased copy's hunk has
    other context and another patch-id, yet it changes the same lines."""
    lines = [f"line {n}" for n in range(1, 11)]
    (repo / "a.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "chore: base", cwd=repo)
    git("checkout", "-qb", "s1-feature", cwd=repo)
    changed_lines = list(lines)
    changed_lines[5] = "line 6 fixed"
    (repo / "a.txt").write_text("\n".join(changed_lines) + "\n", encoding="utf-8")
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "fix: line 6\n\nClaunch-Session: s1", cwd=repo)
    old = git("rev-parse", "--short", "HEAD", cwd=repo).stdout.strip()
    git("push", "-q", "origin", "s1-feature", cwd=repo)
    git("checkout", "-q", "master", cwd=repo)
    drift = list(lines)
    drift[3] = "line 4 renamed"
    (repo / "a.txt").write_text("\n".join(drift) + "\n", encoding="utf-8")
    git("commit", "-qam", "chore: rename beside it", cwd=repo)
    git("cherry-pick", old, cwd=repo)
    new = git("rev-parse", "--short", "HEAD", cwd=repo).stdout.strip()

    def patch_id(sha):
        show = git("show", sha, cwd=repo).stdout
        return subprocess.run(["git", "patch-id", "--stable"], cwd=str(repo), input=show,
                              capture_output=True, text=True, check=True).stdout.split()[0]

    assert patch_id(old) != patch_id(new)
    rows, _, _ = superseded_rows(repo)
    assert (old, "pushed", new) in rows


def test_a_merged_commit_is_never_struck(repo, remote, fresh_rail):
    old, new = rebased(repo)
    git("checkout", "-q", "master", cwd=repo)
    git("merge", "-q", "--no-ff", "-m", "merge the old one too", "s1-feature", cwd=repo)
    rows, _, _ = superseded_rows(repo)
    assert (old, "merged", None) in rows


def test_the_verdicts_are_kept_in_the_sessions_directory(home, repo, remote, fresh_rail, monkeypatch):
    from claude_launcher.daemon import paths, rail_superseded
    rail_superseded.forget()
    old, new = rebased(repo)
    chips = session_commits.rail(str(repo), "s1")
    rail_superseded.mark("s1", lambda r: session_commits.rail_superseded(
        str(repo), "s1", chips, r))
    kept_file = paths.session_dir("s1") / rail_superseded.FILE
    assert kept_file.is_file()
    # A daemon restart: nothing held in memory, the file answers.
    rail_superseded.forget()
    calls = count_git(monkeypatch)
    chips = session_commits.rail(str(repo), "s1")
    rail_superseded.mark("s1", lambda r: session_commits.rail_superseded(
        str(repo), "s1", chips, r))
    assert "diff-tree" not in calls
    assert chips["commits"][1]["superseded"]["short"] == new


def test_an_exited_sessions_kept_chips_are_struck_too(repo, remote, fresh_kept):
    old, new = rebased(repo)
    record, _ = kept(None, [repo])
    view = session_commits.kept_view(record)
    verdicts, changed = session_commits.supersede(
        record["common"], view["commits"], record["rows"], None)
    assert changed
    assert [(c["short"], (c.get("superseded") or {}).get("short")) for c in view["commits"]] \
        == [(new, None), (old, new)]


def test_the_session_list_carries_rail_commits_for_the_card():
    """The rail view filters fields by name; a field left out of that list
    never reaches the card (the same trap the comment there records)."""
    src = (Path(__file__).resolve().parent.parent / "src/claude_launcher/daemon/api.py").read_text(encoding="utf-8")
    assert '"kind", "progress", "prs", "rail_commits",' in src
    assert 'info["rail_commits"] = chips' in src


# --------------------------------------------------------------------------- #
# claunch commits
# --------------------------------------------------------------------------- #
def run_cli(*argv) -> int:
    return cli.main(list(argv))


def test_the_cli_prints_a_row_per_commit(home, repo, capsys):
    short = commit(repo, "feat: something", session="s1", worktree="s1-thing")
    assert run_cli("commits", "--session", "s1", "--repo", str(repo)) == 0
    out = capsys.readouterr().out
    assert short in out and "feat: something" in out and "s1-thing" in out


def test_the_cli_json_is_the_object_the_api_serves(home, repo, capsys):
    commit(repo, "feat: something", session="s1")
    assert run_cli("commits", "--session", "s1", "--repo", str(repo), "--json") == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc == session_commits.summary(session_commits.for_session(repo, "s1"))


def test_nothing_found_is_said_about_the_search_not_about_the_session(home, repo, capsys):
    """Not an error, and not a claim either. An unreadable repository comes
    back from ``for_session`` exactly the way a readable empty one does, so
    "this session committed nothing" would be a sentence this command has no
    way to check. "found" is the word that keeps it about the reading."""
    assert run_cli("commits", "--session", "s1", "--repo", str(repo)) == 0
    out = capsys.readouterr().out
    assert "no stamped commit found" in out
    assert "this session" not in out


def test_the_unreadable_case_gets_the_same_careful_sentence(home, tmp_path, monkeypatch, capsys):
    """The case the wording exists for: a directory that is not a checkout
    (a pruned worktree reaches the same branch). A session that committed
    twenty times would print this, so the sentence must not deny them."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    plain = tmp_path / "plain"
    plain.mkdir()
    assert run_cli("commits", "--session", "s1", "--repo", str(plain)) == 0
    assert "no stamped commit found" in capsys.readouterr().out


def test_the_session_comes_from_the_environment_when_unnamed(home, repo, monkeypatch, capsys):
    short = commit(repo, "feat: something", session="s7")
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    assert run_cli("commits", "--repo", str(repo)) == 0
    assert short in capsys.readouterr().out


def test_with_no_session_anywhere_it_says_so_rather_than_guessing(
    home, repo, monkeypatch, capsys
):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    assert run_cli("commits", "--repo", str(repo)) == 2
    assert "no session" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# the daemon: the same read, inside /meta
# --------------------------------------------------------------------------- #
CHILD = "import time\nprint('READY')\ntime.sleep(60)\n"
CID = "cafe0000-0000-0000-0000-0000000000c0"
BEARER = {"Authorization": "Bearer sekrit"}


async def _serve(mgr):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.mesh import MeshManager

    app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr))
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


def test_the_meta_call_carries_the_sessions_commits(home, repo, monkeypatch):
    """The detail panel's read. The session here runs python rather than a
    real harness — what is under test is that ``/meta`` answers with the same
    list the module produces, keyed by the session's NAME rather than by
    whatever its checkout happens to have checked out."""
    from claude_launcher import store
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.session import SessionDef

    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )
    mine = commit(repo, "feat: mine", session="s191", worktree="s191-thing")
    commit(repo, "feat: another session's", session="s192")

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=False)
        client = await _serve(mgr)
        try:
            mgr.create(SessionDef(name="s191", harness="py", cwd=str(repo),
                                  conversation_id=CID))
            resp = await client.get("/api/sessions/s191/meta", headers=BEARER)
            assert resp.status == 200
            block = (await resp.json())["commits"]
            assert [c["short"] for c in block["commits"]] == [mine]
            assert block["count"] == 1
            assert block["latest"] == mine
            assert block["worktrees"] == ["s191-thing"]
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_the_meta_call_carries_each_issues_commits(home, repo, monkeypatch):
    """The Beads panel's half (claunch-bsije): ``/meta`` sends each issue the
    board lists with the commits its message names, so the panel needs no
    second call and no git of its own. The board's own read is stubbed here —
    what is under test is that the panel's map is built from the issues the
    view returned."""
    from claude_launcher import store
    from claude_launcher.daemon import beads as beads_mod
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.session import SessionDef

    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )
    mine = commit(repo, "feat(claunch-bsije): the work", session="s191")

    async def fake_view(self, session, **kw):
        return {"issue": "claunch-bsije",
                "issues": [{"id": "claunch-bsije", "title": "the issue",
                            "status": "in_progress"}]}

    monkeypatch.setattr(beads_mod.Board, "session_view", fake_view)

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=False)
        client = await _serve(mgr)
        try:
            mgr.create(SessionDef(name="s191", harness="py", cwd=str(repo),
                                  conversation_id=CID))
            resp = await client.get("/api/sessions/s191/meta", headers=BEARER)
            assert resp.status == 200
            beads = (await resp.json())["beads"]
            rows = beads["issue_commits"]["claunch-bsije"]["commits"]
            assert [c["short"] for c in rows] == [mine]
            assert rows[0]["state"] == "merged"
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_a_session_with_no_directory_gets_null_rather_than_an_empty_summary(
    home, repo, monkeypatch
):
    """The difference between "committed nothing" and "there was nowhere to
    look", at the one place the daemon can tell them apart for free.

    An empty summary here reaches the panel as a fact about the SESSION, and
    for a session with no directory that fact was never established. ``None``
    is the honest answer, and it is what keeps ``sessCommits``'s early return
    reachable at all -- the block was written for a null the daemon did not
    actually send (found in review: s181 on ``claunch-t65p``).

    ``_session_cwd`` is stubbed rather than a session created with an empty
    ``cwd``: :class:`SessionManager` fills a missing directory in with the
    daemon's own, so the empty case cannot be reached from the outside here.
    What is under test is the handler's branch on it, which is where the
    decision lives."""
    from claude_launcher import store
    from claude_launcher.daemon import api as api_mod
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.session import SessionDef

    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )
    monkeypatch.setattr(api_mod, "_session_cwd", lambda s: "")

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=50, restore_default=False)
        client = await _serve(mgr)
        try:
            mgr.create(SessionDef(name="nowhere", harness="py", cwd=str(repo),
                                  conversation_id=CID))
            resp = await client.get("/api/sessions/nowhere/meta", headers=BEARER)
            assert resp.status == 200
            body = await resp.json()
            assert "commits" in body        # the key is served, so the panel can read it
            assert body["commits"] is None  # and it is not an empty summary
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# improv-worker: the workflow that must ask for it
# --------------------------------------------------------------------------- #
BUNDLED = Path("src/claude_launcher/workflows/improv-worker.yaml")
OVERRIDE = Path(".claunch/workflows/improv-worker.yaml")


def commit_step_of(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["steps"]["commit"]


@pytest.mark.parametrize("path", [BUNDLED, OVERRIDE], ids=["bundled", "override"])
def test_the_commit_step_asks_for_the_stamp_in_both_layers(path):
    """The stamp is the only thing that puts a commit into the session's
    metadata, so a commit step that does not ask for it produces rounds whose
    work is invisible the moment the terminal closes."""
    step = commit_step_of(path)
    text = step["instructions"] + step["done_when"]
    assert session_commits.SESSION_TRAILER in text
    assert session_commits.WORKTREE_TRAILER in step["instructions"]


def test_the_commit_step_prose_is_identical_in_both_layers():
    """The project layer exists to carry this repository's verify commands,
    not a second version of the instructions. A drifted copy is how a rule
    ends up true in one checkout and not the other."""
    bundled, override = commit_step_of(BUNDLED), commit_step_of(OVERRIDE)
    assert bundled["instructions"] == override["instructions"]
    assert bundled["done_when"] == override["done_when"]


@pytest.mark.parametrize("path", [BUNDLED, OVERRIDE], ids=["bundled", "override"])
def test_the_round_report_is_told_where_the_hashes_already_are(path):
    """The HTML page is written from memory unless it is pointed at the list,
    and a hash typed from memory is the one fact in a report nobody can catch
    being wrong. The pointer itself moved into the round-report skill
    (claunch-mxxm) — the wrapup quotes the skill instead of carrying the spec."""
    wrapup = yaml.safe_load(path.read_text(encoding="utf-8"))["steps"]["wrapup"]
    from claude_launcher import report_spec

    assert "claunch commits" in report_spec.SKILL_MD
    assert "round-report" in wrapup["instructions"]


# --------------------------------------------------------------------------- #
# the common-dir cache: one fork per directory, not one per TTL (claunch-eg4gk)
# --------------------------------------------------------------------------- #
@pytest.fixture
def common_dir_forks(monkeypatch):
    """Count ``rev-parse --git-common-dir`` forks without running git.

    What the cache exists to save is exactly this fork, so the tests count the
    question rather than the answer. ``answers`` maps a cwd to the stdout the
    real run would print; a missing key answers a common dir, a ``None`` answer
    is git failing."""
    monkeypatch.setattr(session_commits, "_rail_dirs", {})
    forks = []
    answers: dict = {}

    def fake_git(cwd, *args, **kw):
        assert args[:1] == ("rev-parse",), args
        forks.append(cwd)
        return answers.get(cwd, "/some/where/.git\n")

    monkeypatch.setattr(session_commits, "_git", fake_git)
    return forks, answers


def test_the_common_dir_is_asked_once_per_directory_for_the_process(
        common_dir_forks, tmp_path):
    """A path's repository does not change, so a session-list build that reads
    the same checkout again must not fork git again — the TTL this replaced
    expired mid-build and asked a second time (claunch-eg4gk)."""
    forks, _ = common_dir_forks
    here = tmp_path / "checkout"
    here.mkdir()
    assert session_commits._common_dir(str(here)) == "/some/where/.git"
    for _ in range(5):
        assert session_commits._common_dir(str(here)) == "/some/where/.git"
    assert forks == [str(here)]


def test_two_directories_are_two_answers(common_dir_forks, tmp_path):
    forks, answers = common_dir_forks
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir()
    two.mkdir()
    answers[str(two)] = "/else/where/.git\n"
    assert session_commits._common_dir(str(one)) == "/some/where/.git"
    assert session_commits._common_dir(str(two)) == "/else/where/.git"
    assert forks == [str(one), str(two)]


def test_a_missing_directory_is_not_asked_about_and_is_asked_once_it_exists(
        common_dir_forks, tmp_path):
    """No directory means no git process to start. The remembered miss does
    not hide the directory that is created a moment later."""
    forks, _ = common_dir_forks
    here = tmp_path / "not-yet"
    assert session_commits._common_dir(str(here)) is None
    assert forks == []
    here.mkdir()
    assert session_commits._common_dir(str(here)) == "/some/where/.git"
    assert forks == [str(here)]


def test_a_failed_read_is_held_for_the_miss_ttl_and_then_retried(
        common_dir_forks, monkeypatch, tmp_path):
    """A failure is not a fact. A broken checkout must not cost one fork per
    row of one build, and a git that was busy must not be believed forever."""
    forks, answers = common_dir_forks
    here = tmp_path / "checkout"
    here.mkdir()
    answers[str(here)] = None
    assert session_commits._common_dir(str(here)) is None
    assert session_commits._common_dir(str(here)) is None
    assert len(forks) == 1
    monkeypatch.setattr(session_commits, "COMMON_DIR_MISS_TTL", 0)
    answers[str(here)] = "/now/there/.git\n"
    assert session_commits._common_dir(str(here)) == "/now/there/.git"
    assert len(forks) == 2
    assert session_commits._common_dir(str(here)) == "/now/there/.git"
    assert len(forks) == 2  # the success that replaced it is permanent


def test_a_path_cut_again_is_asked_again(common_dir_forks, monkeypatch, tmp_path):
    """A freed path re-used as another repository's worktree is a different
    directory answering a different question. The identity the cache keeps is
    what tells the two apart, so the new worktree is not handed the old
    repository's common dir."""
    forks, answers = common_dir_forks
    here = tmp_path / "checkout"
    here.mkdir()
    monkeypatch.setattr(session_commits, "_dir_ident", lambda cwd: (1, 11))
    answers[str(here)] = "/first/repo/.git\n"
    assert session_commits._common_dir(str(here)) == "/first/repo/.git"
    monkeypatch.setattr(session_commits, "_dir_ident", lambda cwd: (1, 12))
    answers[str(here)] = "/second/repo/.git\n"
    assert session_commits._common_dir(str(here)) == "/second/repo/.git"
    assert len(forks) == 2


def test_a_second_build_asks_git_for_no_common_dir(repo, fresh_rail, monkeypatch):
    """The round's completion criterion, measured the way it is stated: the
    first build forks ``rev-parse`` for the directory, the second build forks
    it zero times."""
    commit(repo, "feat: a", session="s1")
    asks = []
    real = session_commits._git

    def counting(cwd, *args, **kw):
        if args[:1] == ("rev-parse",) and "--git-common-dir" in args:
            asks.append(cwd)
        return real(cwd, *args, **kw)

    monkeypatch.setattr(session_commits, "_git", counting)
    session_commits.rail(str(repo), "s1")
    assert len(asks) == 1
    session_commits.rail(str(repo), "s1")
    assert len(asks) == 1


def test_the_cap_gives_up_misses_before_it_gives_up_answers(
        common_dir_forks, monkeypatch, tmp_path):
    """The table is bounded, and what the bound costs decides which entries
    go. A miss is re-read with one fork; a success is the reason the fork is
    not paid per row, so a full table drops the stale misses first."""
    forks, answers = common_dir_forks
    monkeypatch.setattr(session_commits, "_RAIL_DIRS_MAX", 2)
    monkeypatch.setattr(session_commits, "COMMON_DIR_MISS_TTL", 0)
    missing = tmp_path / "missing"
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir()
    two.mkdir()
    assert session_commits._common_dir(str(missing)) is None
    assert session_commits._common_dir(str(one)) == "/some/where/.git"
    # Filling the table past its bound evicts the miss, not the success.
    answers[str(two)] = "/two/where/.git\n"
    assert session_commits._common_dir(str(two)) == "/two/where/.git"
    forks.clear()
    assert session_commits._common_dir(str(one)) == "/some/where/.git"
    assert session_commits._common_dir(str(two)) == "/two/where/.git"
    assert forks == []  # both answers survived the eviction


# --- the refs index (claunch-lrt95.14.1.1) -----------------------------------
#
# A session list asks every row's PRs for the refs their head and base go by.
# Each ask used to walk the repository's whole refs list; the index answers
# from one walk per refs reading. These pin that the answers did not move.


def _branch_refs_by_walking(refs, branch):
    """The rule ``_branch_refs`` had before the index, kept as the reference."""
    if not branch:
        return []
    return sorted(
        r for r in refs
        if r == f"refs/heads/{branch}"
        or (r.startswith("refs/remotes/") and r.split("/", 3)[-1] == branch
            and r.count("/") >= 3)
    )


def _base_refs_by_walking(refs):
    for base in ("master", "main"):
        found = [
            r for r in refs
            if r == f"refs/heads/{base}"
            or (r.startswith("refs/remotes/") and r.endswith(f"/{base}")
                and r.count("/") == 3)
        ]
        if found:
            return sorted(found)
    return []


_TRICKY_REFS = [
    "refs/heads/master", "refs/heads/main", "refs/heads/s1-feature",
    "refs/heads/s1-fix/part", "refs/heads/origin/master",
    "refs/heads/feature/master", "refs/remotes/origin/master",
    "refs/remotes/upstream/master", "refs/remotes/origin/HEAD",
    "refs/remotes/origin/s1-feature", "refs/remotes/fork/s1-feature",
    "refs/remotes/origin/s1-fix/part", "refs/remotes/origin/feature/master",
    "refs/remotes/stray", "refs/tags/master", "refs/tags/s1-feature",
    "refs/claunch/preview/s1-feature", "refs/stash",
]


def _refs_variants():
    full = {r: f"{i:040x}" for i, r in enumerate(_TRICKY_REFS)}
    yield full
    yield {r: s for r, s in full.items() if not r.endswith("/master")}
    yield {r: s for r, s in full.items()
           if not r.endswith("/master") and not r.endswith("/main")}
    yield {r: s for r, s in full.items() if r.startswith("refs/remotes/")}
    yield {}


@pytest.mark.parametrize("variant", range(5))
def test_the_index_answers_what_the_walk_answered_for_every_name(variant):
    refs = list(_refs_variants())[variant]
    names = {""} | {r.split("/", 2)[-1] for r in _TRICKY_REFS} | {
        r.split("/", 3)[-1] for r in _TRICKY_REFS} | {
        "master", "main", "s1", "feature", "HEAD", "stray", "nope"}
    for name in sorted(names):
        assert session_commits._branch_refs(refs, name) == \
            _branch_refs_by_walking(refs, name), name
    assert session_commits._base_refs(refs) == _base_refs_by_walking(refs)
    assert session_commits._remote_refs(refs) == sorted(
        r for r in refs if r.startswith("refs/remotes/"))
    for head in ("s1-feature", "s1-fix/part", "nope", ""):
        for base in ("master", "main", "feature/master", ""):
            heads, bases = session_commits._pr_refs(refs, head, base)
            assert heads == _branch_refs_by_walking(refs, head)
            want = _branch_refs_by_walking(refs, base) if base else []
            assert bases == (want or _base_refs_by_walking(refs))


class _CountingRefs(dict):
    walks = 0

    def __iter__(self):
        type(self).walks += 1
        return super().__iter__()


def test_one_refs_reading_is_walked_once_however_many_rows_ask(monkeypatch):
    """Every row's PR head and base is a lookup in one index, not a walk of
    the refs list: two hundred asks of one reading walk it once."""
    monkeypatch.setattr(_CountingRefs, "walks", 0)
    refs = _CountingRefs({r: f"{i:040x}" for i, r in enumerate(_TRICKY_REFS)})
    for _ in range(100):
        session_commits._pr_refs(refs, "s1-feature", "master")
    assert _CountingRefs.walks == 1
    # The answers handed out are copies: a caller that edits one does not
    # change the next caller's answer.
    session_commits._branch_refs(refs, "s1-feature").append("refs/heads/x")
    assert "refs/heads/x" not in session_commits._branch_refs(refs, "s1-feature")


def test_a_new_refs_reading_is_indexed_again_after_refs_move(repo):
    """The index belongs to one refs reading. The next build reads the refs
    again, so a branch created between two builds is seen on the second --
    an index kept past its reading would answer the first build's refs."""
    commit(repo, "chore: base")
    common = session_commits._common_dir(str(repo))
    session_commits.begin_poll()
    try:
        first = session_commits._poll_refs_of(common)
        assert session_commits._branch_refs(first, "s1-new") == []
    finally:
        session_commits.end_poll()
    git("branch", "s1-new", cwd=repo)
    session_commits.begin_poll()
    try:
        second = session_commits._poll_refs_of(common)
        assert session_commits._branch_refs(second, "s1-new") == [
            "refs/heads/s1-new"]
    finally:
        session_commits.end_poll()
    # The first reading still answers what it held.
    assert session_commits._branch_refs(first, "s1-new") == []
