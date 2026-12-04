"""Landing preview refs and their reclamation (claunch-c3o8x,
``daemon/preview_refs.py``).

``tools/preview_land.py`` and ``tools/merge_ready.py`` leave
``refs/claunch/preview/<branch>`` behind, and nothing deletes them. What
these tests pin is the *contract* of the command that now does: a plan by
default, a person's ``--apply`` to delete, an age measured on the commit,
and three reasons a ref survives -- each one a fact about something still
reading it.

Nothing here reaches a real daemon, a real session or a real remote: the
repositories are temporary and the daemon-side facts are passed in.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import time

import pytest

from claude_launcher.daemon import preview_refs as pr


def _git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "init.defaultBranch=master", "-C", str(cwd), *args],
        check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo, name: str, at: int, *, branch: bool = True) -> str:
    """A commit dated ``at`` seconds since the epoch, so age is exact.

    With ``branch=False`` the commit is made and then master is moved back,
    so it is reachable from no branch -- the state a worktree standing on a
    preview commit is in. ``refs/heads`` must not reach it, or the
    worktree-evidence test would not be testing anything.
    """
    path = repo / name
    path.write_text(name, encoding="utf-8")
    _git(repo, "add", name)
    stamp = f"{at} +0000"
    env = dict(os.environ, GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
    before = _git(repo, "rev-parse", "HEAD")
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo),
                    "commit", "-q", "-m", name], check=True, capture_output=True, env=env)
    made = _git(repo, "rev-parse", "HEAD")
    if not branch:
        _git(repo, "reset", "-q", "--hard", before)
    return made


@pytest.fixture
def repo(tmp_path):
    top = tmp_path / "repo"
    top.mkdir()
    _git(top, "init", "-q")
    (top / "base.txt").write_text("base\n", encoding="utf-8")
    _git(top, "add", "base.txt")
    _git(top, "commit", "-q", "-m", "base")
    return top


def _preview(repo, branch: str, sha: str) -> str:
    """Point a preview ref at ``sha`` and move the main checkout off it.

    The main checkout starts on the newest commit, which is usually the one a
    preview ref names -- and "a worktree stands on this commit" is itself a
    preservation reason, so leaving it there would mask the rule under test.
    """
    ref = f"refs/claunch/preview/{branch}"
    _git(repo, "update-ref", ref, sha)
    _git(repo, "checkout", "-q", "--detach", "HEAD")
    return ref


# --- 1. a plan writes nothing ---------------------------------------------

def test_a_plan_is_the_default_and_deletes_nothing(repo):
    old = _commit(repo, "old.txt", at=int(time.time()) - 60 * 86400)
    _commit(repo, "head.txt", at=int(time.time()))   # the checkout stands here
    ref = _preview(repo, "old-branch", old)
    plan = pr.plan(str(repo), older_than_days=30, now=time.time())
    assert [r["ref"] for r in plan["candidates"]] == [ref]
    assert _git(repo, "rev-parse", "--verify", ref) == old


# --- 2. a worktree's only evidence is preserved -----------------------------

def test_a_detached_worktree_standing_on_a_preview_commit_keeps_the_ref(tmp_path, repo):
    """The 250 refs of this machine: a detached checkout whose commit
    ``refs/heads`` cannot reach. ``cli_worktree._reachable`` reads
    ``refs/claunch/preview`` as the second evidence, so deleting this ref
    would drop that checkout's last one."""
    old = _commit(repo, "detached.txt", at=int(time.time()) - 60 * 86400, branch=False)
    ref = _preview(repo, "detached-branch", old)
    _git(repo, "worktree", "add", "--detach", str(tmp_path / "wt"), old)
    assert _git(tmp_path / "wt", "rev-parse", "HEAD") == old
    # refs/heads alone cannot reach it: this is what makes the ref the evidence
    branches = _git(repo, "for-each-ref", "--contains", old, "refs/heads", "--format=%(refname)")
    assert branches == ""

    plan = pr.plan(str(repo), older_than_days=30, now=time.time())
    assert plan["candidates"] == []
    kept = next(r for r in plan["kept"] if r["ref"] == ref)
    assert "ancestor" in kept["why"]


def test_a_worktree_below_the_preview_commit_keeps_the_ref(tmp_path, repo):
    """``C0 <- C1``: the checkout stands on C0 and the preview ref names C1.

    ``cli_worktree._reachable`` asks ``for-each-ref --contains <worktree
    HEAD> refs/claunch/preview`` -- "is a preview ref a *descendant* of this
    checkout" -- so this ref is that checkout's evidence too, even though the
    two commits differ and neither is on a branch. Equality would have called
    it a candidate and deleted the checkout's last ground.
    """
    now = int(time.time())
    base = _git(repo, "rev-parse", "HEAD")
    c0 = _commit(repo, "below.txt", at=now - 90 * 86400, branch=False)
    _git(repo, "checkout", "-q", "--detach", c0)
    c1 = _commit(repo, "above.txt", at=now - 60 * 86400, branch=False)
    assert _git(repo, "rev-parse", f"{c1}^") == c0, "C1 must sit on C0"
    ref = _preview(repo, "above", c1)
    _git(repo, "worktree", "add", "--detach", str(tmp_path / "below"), c0)
    assert _git(tmp_path / "below", "rev-parse", "HEAD") == c0
    assert c0 != base
    # neither commit is on a branch: refs/heads cannot reach C1, so the ref
    # under test is the only thing that reaches it
    assert _git(repo, "for-each-ref", "--contains", c1, "refs/heads",
                "--format=%(refname)") == ""

    plan = pr.plan(str(repo), older_than_days=30, now=now)
    assert [r["ref"] for r in plan["candidates"]] == []
    kept = next(r for r in plan["kept"] if r["ref"] == ref)
    assert "ancestor" in kept["why"]


def test_a_worktree_that_does_not_stand_on_the_commit_keeps_nothing(repo):
    old = _commit(repo, "loose.txt", at=int(time.time()) - 60 * 86400)
    _commit(repo, "head.txt", at=int(time.time()))
    ref = _preview(repo, "loose-branch", old)
    plan = pr.plan(str(repo), older_than_days=30, now=time.time())
    assert [r["ref"] for r in plan["candidates"]] == [ref]


# --- 3. a live landing row keeps its ref; a settled or finished one does not

def _run(status: str, row_status: str, branch: str, tip: str) -> dict:
    return {"run": "leader@main", "status": status,
            "landing": [{"issue": "claunch-x", "branch": branch, "tip": tip,
                         "status": row_status}]}


def _previews(branch: str, tip: str) -> dict:
    return {branch: {"sha": "s" * 40, "at": 1.0, "parents": [tip, "m" * 40]}}


def test_a_live_row_of_a_running_run_keeps_its_ref():
    tip = "a" * 40
    kept = pr.live_landing_refs([_run("running", "waiting", "b1", tip)],
                                _previews("b1", tip))
    assert list(kept) == ["refs/claunch/preview/b1"]


@pytest.mark.parametrize("row_status", ["landed", "rejected"])
def test_a_settled_row_does_not_keep_its_ref(row_status):
    tip = "a" * 40
    assert pr.live_landing_refs([_run("running", row_status, "b1", tip)],
                                _previews("b1", tip)) == {}


@pytest.mark.parametrize("run_status", ["done", "aborted", "failed"])
def test_a_finished_run_keeps_nothing_even_with_unsettled_rows(run_status):
    """A finished run keeps its unsettled rows (``cflow2.runtime._reset_at``
    drops only the settled ones), so the row alone would hold the ref
    forever. The run's status is what says the row is over."""
    tip = "a" * 40
    assert pr.live_landing_refs([_run(run_status, "waiting", "b1", tip)],
                                _previews("b1", tip)) == {}


def test_the_settled_statuses_are_the_declared_ones():
    """The constant is the contract; changing it is changing what is deleted."""
    assert pr.PREVIEW_LIVE_EXCLUDED == frozenset({"landed", "rejected"})
    # read as a negative test, so a status added to the engine later leans to
    # preservation rather than deletion
    assert "running" not in pr.FINISHED_RUN_STATUSES
    assert "waiting_approval" not in pr.FINISHED_RUN_STATUSES


# --- 4. an unknown run status leans towards keeping ------------------------

def test_an_unknown_run_status_keeps_the_ref():
    tip = "a" * 40
    kept = pr.live_landing_refs([_run("paused-by-the-moon", "waiting", "b1", tip)],
                                _previews("b1", tip))
    assert list(kept) == ["refs/claunch/preview/b1"]


# --- 5. a live session's branch keeps its ref ------------------------------

def test_a_live_session_working_on_the_branch_keeps_its_ref(repo):
    old = _commit(repo, "mine.txt", at=int(time.time()) - 60 * 86400, branch=False)
    ref = _preview(repo, "s1-my-work", old)
    _git(repo, "worktree", "add", str(repo.parent / "live"), "-b", "s1-my-work", old)
    checkouts = pr.worktrees(str(repo))
    live = [{"cwd": str(repo.parent / "live"), "category": "hold"}]
    assert pr.live_session_branches(checkouts, live) == {"s1-my-work"}
    # the branch rule on its own (the worktree rule would answer first, and
    # for this ref both facts are true at once)
    kept = pr.preservation([{"ref": ref, "sha": old}], [], {"s1-my-work"}, {})
    assert "a live session works on branch s1-my-work" in kept[ref]


def test_an_exited_session_does_not_keep_its_branch(repo):
    old = _commit(repo, "gone.txt", at=int(time.time()) - 60 * 86400, branch=False)
    ref = _preview(repo, "s1-gone", old)
    checkouts = pr.worktrees(str(repo))
    branches = pr.live_session_branches(
        checkouts, [{"cwd": str(repo), "category": "archived"}])
    assert branches == set()
    assert ref not in pr.preservation([{"ref": ref, "sha": old}], checkouts,
                                      branches, {})


# --- 6. other namespaces are never read ------------------------------------

def test_no_ref_outside_the_preview_namespace_enters_a_plan(repo):
    old = _commit(repo, "ns.txt", at=int(time.time()) - 60 * 86400)
    _commit(repo, "head.txt", at=int(time.time()))
    for ref in ("refs/claunch/window/t1", "refs/claunch/pool/g1",
                "refs/claunch/train/base/1", "refs/claunch/discarded/s/2026",
                "refs/claunch/wip/s1/round2", "refs/heads/some-branch"):
        _git(repo, "update-ref", ref, old)
    plan = pr.plan(str(repo), older_than_days=1, now=time.time())
    assert plan["total"] == 0
    assert plan["candidates"] == [] and plan["kept"] == []
    # and an explicit request for one of them is refused, not deleted
    out = pr.delete_refs(str(repo), [{"ref": "refs/claunch/window/t1", "sha": old}])
    assert out["deleted"] == [] and "not a preview ref" in out["failed"][0]["why"]
    assert _git(repo, "rev-parse", "refs/claunch/window/t1") == old


# --- 7. the age boundary ---------------------------------------------------

def test_the_age_boundary(repo):
    now = int(time.time())
    young = _commit(repo, "young.txt", at=now - 10 * 86400)
    old = _commit(repo, "old.txt", at=now - 40 * 86400)
    _commit(repo, "head.txt", at=now)
    _preview(repo, "young", young)
    _preview(repo, "old", old)
    plan = pr.plan(str(repo), older_than_days=30, now=now)
    assert [r["ref"] for r in plan["candidates"]] == ["refs/claunch/preview/old"]
    kept = next(r for r in plan["kept"] if r["ref"] == "refs/claunch/preview/young")
    assert "under --older-than" in kept["why"]


# --- 8. apply reports before and after ------------------------------------

def test_apply_deletes_the_plan_and_reports_both_counts(repo):
    now = int(time.time())
    old = _commit(repo, "gone.txt", at=now - 40 * 86400)
    keep = _commit(repo, "keep.txt", at=now - 40 * 86400, branch=False)
    _preview(repo, "gone", old)
    kept_ref = _preview(repo, "kept", keep)
    # a *detached* checkout stands on ``keep``: no branch reaches it, so its
    # preview ref is the only evidence ``worktree prune`` has
    _git(repo, "worktree", "add", "--detach", str(repo.parent / "w"), keep)

    out = pr.apply(str(repo), older_than_days=30, now=now)
    assert out["deleted"] == ["refs/claunch/preview/gone"]
    assert out["before"]["total"] == 2 and out["after"]["total"] == 1
    assert _git(repo, "for-each-ref", "--format=%(refname)", "refs/claunch/preview") == kept_ref
    assert out["mode"] == "transaction"


# --- 9. one stale ref means nothing is deleted -----------------------------

def test_a_moved_ref_stops_the_whole_delete(repo):
    """``prepare`` refuses when an old value no longer matches, and a
    refused transaction leaves every ref where it was. A git with
    transactions therefore deletes *none* of the batch -- the person who
    read the plan is never left with half of it gone."""
    now = int(time.time())
    a = _commit(repo, "a.txt", at=now - 40 * 86400)
    b = _commit(repo, "b.txt", at=now - 40 * 86400)
    _preview(repo, "a", a)
    _preview(repo, "b", b)
    wrong = "a" * 40   # a real sha that is not the ref's -- a moved ref
    rows = [{"ref": "refs/claunch/preview/a", "sha": a},
            {"ref": "refs/claunch/preview/b", "sha": wrong}]
    out = pr.delete_refs(str(repo), rows)
    assert pr.transactions_supported(str(repo)), "this test assumes a transaction git"
    assert out["mode"] == "transaction"
    assert "transaction_error" in out          # ``prepare`` refused the batch
    assert out["deleted"] == []
    # every candidate is listed as failed, and both refs are still there
    assert [f["ref"] for f in out["failed"]] == ["refs/claunch/preview/a",
                                                 "refs/claunch/preview/b"]
    assert "cannot lock ref" in out["failed"][1]["why"]
    assert _git(repo, "for-each-ref", "--format=%(refname)", "refs/claunch/preview") == \
        "refs/claunch/preview/a\nrefs/claunch/preview/b"


def test_a_git_without_start_falls_back_to_per_ref(repo, monkeypatch):
    """The only path that deletes one at a time is a git too old to have
    ``start``. It is entered by the probe, never by a transaction failure."""
    now = int(time.time())
    shas = [_commit(repo, f"{n}.txt", at=now - 40 * 86400) for n in ("a", "b")]
    rows = [{"ref": _preview(repo, n, s), "sha": s} for n, s in zip("ab", shas)]
    monkeypatch.setattr(pr, "transactions_supported", lambda top: False)
    out = pr.delete_refs(str(repo), rows)
    assert out["mode"] == "per-ref"
    assert out["deleted"] == ["refs/claunch/preview/a", "refs/claunch/preview/b"]
    assert "transaction_error" not in out


def test_a_git_that_cannot_answer_keeps_every_candidate(repo, monkeypatch):
    """``_descendants`` returning ``None`` means git could not tell whether a
    worktree sits below a ref. The rule then leans the safe way: every
    candidate is kept, because a plan that keeps too much is a plan a person
    re-runs and a delete cannot be re-run."""
    now = int(time.time())
    old = _commit(repo, "old.txt", at=now - 60 * 86400, branch=False)
    _preview(repo, "old", old)
    ref = "refs/claunch/preview/old"
    _git(repo, "worktree", "add", "--detach", str(repo.parent / "wt"), old)
    # nothing on refs/heads reaches ``old``, so the checkout guarding it is
    # the one that gets asked about
    assert _git(repo, "for-each-ref", "--contains", old, "refs/heads",
                "--format=%(refname)") == ""
    monkeypatch.setattr(pr, "_descendants", lambda *a, **k: None)

    plan = pr.plan(str(repo), older_than_days=30, now=now)
    assert plan["candidates"] == []
    kept = next(r for r in plan["kept"] if r["ref"] == ref)
    assert "ancestor" in kept["why"]


def test_a_guarded_head_list_that_cannot_be_read_keeps_every_candidate(repo, monkeypatch):
    """The other ``None``: ``_heads_without_branch_evidence`` cannot tell
    which checkouts have a branch behind them, so every checkout is asked
    about. Same safe direction, different place -- without this the second
    branch could stop leaning anywhere and nothing would notice."""
    now = int(time.time())
    old = _commit(repo, "old.txt", at=now - 60 * 86400)
    _commit(repo, "head.txt", at=now)
    ref = _preview(repo, "old", old)
    _git(repo, "worktree", "add", "--detach", str(repo.parent / "wt"), old)
    monkeypatch.setattr(pr, "_heads_without_branch_evidence", lambda *a, **k: None)

    plan = pr.plan(str(repo), older_than_days=30, now=now)
    assert plan["candidates"] == []
    kept = next(r for r in plan["kept"] if r["ref"] == ref)
    assert "ancestor" in kept["why"]


def test_the_probe_leaves_the_repository_alone(repo):
    """An empty transaction: it answers "does this git have ``start``" and
    writes nothing, whichever way it answers."""
    before = _git(repo, "for-each-ref", "--format=%(refname) %(objectname)")
    assert pr.transactions_supported(str(repo)) is True
    assert _git(repo, "for-each-ref", "--format=%(refname) %(objectname)") == before


# --- 10. the endpoints: anyone reads a plan, only a person deletes ---------

def _app(tmp_path):
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
    return manager, build_app(manager, "secret", started_at=time.monotonic())


def test_http_a_plan_is_readable_and_cleanup_is_the_persons(repo):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon import actors

    now = int(time.time())
    old = _commit(repo, "gone.txt", at=now - 40 * 86400)
    _commit(repo, "head.txt", at=now)
    ref = _preview(repo, "old", old)

    async def run():
        manager, app = _app(repo.parent)
        client = TestClient(TestServer(app))
        await client.start_server()
        person = {"Authorization": "Bearer secret"}
        agent = {**person, actors.HEADER: "agent:s1"}
        try:
            plan = await (await client.get(
                f"/api/preview-refs?top={repo}&older_than=30", headers=person)).json()
            missing = await client.get(f"/api/preview-refs?top={repo}", headers=person)
            # every value that is not an age: a negative, and the two
            # non-finite ones. ``nan`` is the one that used to get through --
            # ``nan < 0`` is false and so is ``age < nan``, so it named every
            # ref a candidate.
            bad = {}
            for label, raw in (("missing", None), ("negative", -1),
                               ("nan", "nan"), ("inf", "inf")):
                query = "/api/preview-refs?top={}".format(repo)
                if raw is not None:
                    query += f"&older_than={raw}"
                bad["get_" + label] = (await client.get(query, headers=person)).status
                body = {"top": str(repo)}
                if raw is not None:
                    body["older_than"] = raw
                bad["post_" + label] = (await client.post(
                    "/api/preview-refs/cleanup", headers=person, json=body)).status
            refused = await client.post("/api/preview-refs/cleanup", headers=agent,
                                        json={"top": str(repo), "older_than": 30})
            # the refused requests must have deleted nothing: measured before
            # the apply below, which does delete it
            survived = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "--verify", ref],
                capture_output=True, text=True).stdout.strip()
            applied = await client.post("/api/preview-refs/cleanup", headers=person,
                                        json={"top": str(repo), "older_than": 30})
            return plan, bad, survived, refused.status, await applied.json()
        finally:
            await client.close()
            await manager.shutdown_all()

    plan, bad, survived, refused, applied = asyncio.run(run())
    assert [r["ref"] for r in plan["candidates"]] == [ref]
    assert plan["counts"] == {"before": 1, "candidates": 1, "kept": 0}
    # the 14-day default is the CLI's, not the daemon's: the API refuses an
    # age it is not given, so no caller inherits an implicit horizon
    assert bad == {"get_" + k: 400 for k in ("missing", "negative", "nan", "inf")} | {
        "post_" + k: 400 for k in ("missing", "negative", "nan", "inf")}
    # and a refused request deletes nothing: the age-0 ref is still there
    assert survived == old
    assert refused == 403          # a session may not delete preview refs
    assert applied["deleted"] == [ref]


def test_the_cli_plans_at_the_14_day_default_when_no_age_is_given(monkeypatch, capsys):
    """``--older-than`` has a default (2026-12-03, th-e35274): a forgotten
    argument should plan, not read as "nothing happened". The plan prints the
    age it used so a wrong number is visible before anything is deleted."""
    from claude_launcher import cli_window

    client = _FakeClient(plan={"total": 0, "older_than_days": 14.0,
                               "candidates": [], "kept": [],
                               "counts": {"before": 0, "candidates": 0, "kept": 0}})
    monkeypatch.setattr(cli_window, "_client", lambda: client)
    args = type("A", (), {"preview": True, "older_than": None, "repo": "/tmp/some-repo",
                          "clean": False, "apply": False, "all": False})()
    assert cli_window._cmd_preview_refs(args) == 0
    assert "older_than=14" in client.calls[0][1]
    assert "14" in capsys.readouterr().out
    assert cli_window.PREVIEW_DEFAULT_OLDER_THAN == 14.0


class _FakeClient:
    def __init__(self, plan=None, cleanup=None, error=None):
        self.plan, self.cleanup, self.error = plan, cleanup, error
        self.calls = []

    def get(self, path):
        self.calls.append(("get", path))
        if self.error:
            raise self.error
        return self.plan

    def post(self, path, body):
        self.calls.append(("post", path, body))
        return self.cleanup


def _args(**kw):
    base = {"preview": True, "older_than": 30, "repo": "/tmp/some-repo",
            "clean": False, "apply": False, "all": False}
    base.update(kw)
    return type("A", (), base)()


def test_the_cli_prints_a_plan_and_deletes_only_with_apply(monkeypatch, capsys):
    from claude_launcher import cli_window

    plan = {"total": 2, "older_than_days": 30,
            "candidates": [{"ref": "refs/claunch/preview/old", "age_days": 40.0,
                            "sha": "a" * 40}],
            "kept": [{"ref": "refs/claunch/preview/live", "why": "a worktree stands on x"}],
            "counts": {"before": 2, "candidates": 1, "kept": 1}}
    client = _FakeClient(plan=plan)
    monkeypatch.setattr(cli_window, "_client", lambda: client)
    assert cli_window._cmd_preview_refs(_args()) == 0
    out = capsys.readouterr().out
    assert "1 would be deleted, 1 kept" in out
    assert all(c[0] == "get" for c in client.calls)   # nothing was deleted
    assert cli_window._cmd_preview_refs(_args(clean=True)) == 0
    assert "dry run" in capsys.readouterr().out
    assert all(c[0] == "get" for c in client.calls)


def test_the_cli_applies_and_reports_before_and_after(monkeypatch, capsys):
    from claude_launcher import cli_window

    plan = {"total": 2, "older_than_days": 30,
            "candidates": [{"ref": "refs/claunch/preview/old", "age_days": 40.0,
                            "sha": "a" * 40}],
            "kept": [], "counts": {"before": 2, "candidates": 1, "kept": 0}}
    done = {"deleted": ["refs/claunch/preview/old"], "failed": [], "mode": "transaction",
            "before": {"total": 2}, "after": {"total": 1}}
    client = _FakeClient(plan=plan, cleanup=done)
    monkeypatch.setattr(cli_window, "_client", lambda: client)
    assert cli_window._cmd_preview_refs(_args(clean=True, apply=True)) == 0
    out = capsys.readouterr().out
    assert "deleted refs/claunch/preview/old" in out and "2 -> 1" in out


def test_the_cli_says_to_restart_a_daemon_that_lacks_the_endpoint(monkeypatch, capsys):
    """A 404 is the daemon's own answer: the code is installed, the process
    is not. Saying so beats a bare HTTP error a person cannot act on."""
    from claude_launcher import cli_window, daemon_client

    client = _FakeClient(error=daemon_client.DaemonClientError("not found", status=404))
    monkeypatch.setattr(cli_window, "_client", lambda: client)
    assert cli_window._cmd_preview_refs(_args()) == 2
    assert "restart the daemon" in capsys.readouterr().err


def test_the_cli_does_not_blame_the_daemon_for_an_unreachable_one(monkeypatch, capsys):
    """``status is None`` -- the request never got an answer -- is a
    different problem, and "restart the daemon" is the wrong advice for it.
    The decision reads ``DaemonClientError.status``; a message that happens
    to contain "404" is not an answer from the daemon."""
    from claude_launcher import cli_window, daemon_client

    for message in ("cannot reach daemon", "connection refused (404 upstream)"):
        client = _FakeClient(error=daemon_client.DaemonClientError(message, status=None))
        monkeypatch.setattr(cli_window, "_client", lambda c=client: c)
        assert cli_window._cmd_preview_refs(_args()) == 2
        err = capsys.readouterr().err
        assert "restart the daemon" not in err
        assert message in err


def test_a_good_batch_is_one_transaction(repo):
    now = int(time.time())
    shas = [_commit(repo, f"{n}.txt", at=now - 40 * 86400) for n in ("a", "b", "c")]
    _commit(repo, "head.txt", at=now)
    rows = [{"ref": _preview(repo, n, s), "sha": s} for n, s in zip("abc", shas)]
    out = pr.delete_refs(str(repo), rows)
    assert out["mode"] == "transaction" and len(out["deleted"]) == 3
    assert _git(repo, "for-each-ref", "--format=%(refname)", "refs/claunch/preview") == ""
