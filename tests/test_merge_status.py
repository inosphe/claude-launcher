"""The PR page's merge-status tab: what the daemon reads for it (claunch-izik1)."""

from __future__ import annotations

import os
from types import SimpleNamespace

from claude_launcher.daemon import merge_status as ms

MASTER = "9" * 40
TIP = "a" * 40


def test_phase_reads_the_active_node_labels():
    assert ms.phase_of("running", ["standby"]) == "standby"
    assert ms.phase_of("running", ["main/handle-regression"]) == "repairing"
    # a wait inside integrate reads as integrating
    assert ms.phase_of("running", ["integrate", "checkpoint-hold"]) == "integrating"
    # merge-paused left improv-leader-v2 with the sweep pause (claunch-xavjh.4/.8)
    assert all(label != "merge-paused" for label, _ in ms.PHASES)
    assert "paused" not in {phase for _, phase in ms.PHASES}
    assert ms.phase_of("running", ["merge-paused"]) == "other"
    assert ms.phase_of("waiting_approval", ["reflect"]) == "reflecting"
    assert ms.phase_of("running", ["something-new"]) == "other"
    assert ms.phase_of("done", ["standby"]) == "done"
    assert ms.phase_of(None, []) == "none"


def test_merge_roles():
    assert ms.is_merger(["worker", "merger"])
    assert ms.is_merger(["leader"])
    assert not ms.is_merger(["worker"])
    assert not ms.is_merger(None)


def test_previews_are_read_per_branch_and_judged_against_tip_and_master():
    text = "\n".join([
        f"refs/claunch/preview/s1-fix c1 100 {TIP} {MASTER}",
        f"refs/claunch/preview/origin/s2-pr c2 200 {'b' * 40} {'0' * 40}",
        "refs/heads/master x 1",
        "refs/claunch/preview/broken c3 notatime",
    ])
    previews = ms.parse_previews(text)
    assert set(previews) == {"s1-fix", "origin/s2-pr", "broken"}
    assert previews["broken"]["at"] is None

    fresh = ms.preview_for({"branch": "s1-fix", "tip": TIP}, previews, MASTER)
    assert fresh == {"ref": "refs/claunch/preview/s1-fix", "sha": "c1", "at": 100.0,
                     "on_tip": True, "fresh": True}
    # a PR candidate is measured as origin/<branch>; its master has moved on
    stale = ms.preview_for({"branch": "s2-pr", "tip": "b" * 40}, previews, MASTER)
    assert stale["ref"] == "refs/claunch/preview/origin/s2-pr"
    assert stale["on_tip"] is True and stale["fresh"] is False
    # the branch moved after the measurement
    assert ms.preview_for({"branch": "s1-fix", "tip": "f" * 40}, previews, MASTER)["on_tip"] is False
    # master unknown: freshness is unknown, not false
    assert ms.preview_for({"branch": "s1-fix", "tip": TIP}, previews, None)["fresh"] is None
    assert ms.preview_for({"branch": "none"}, previews, MASTER) is None
    assert ms.preview_for({}, previews, MASTER) is None


def test_sweep_view_counts_and_orders_jobs():
    jobs = [
        {"id": "q1", "status": "queued", "created": 3},
        {"id": "r1", "status": "running", "created": 5},
        {"id": "p1", "status": "passed", "created": 1},
        {"id": "f1", "status": "failed", "created": 2},
        {"id": "f2", "status": "failed", "created": 4},
    ]
    view = ms.sweep_view({"jobs": jobs})
    assert view["counts"] == {"queued": 1, "running": 1, "passed": 1, "failed": 2}
    assert [j["id"] for j in view["active"]] == ["r1", "q1"]
    assert view["active_total"] == 2
    assert [j["id"] for j in view["failed"]] == ["f2", "f1"]
    assert "pause" not in view


def test_a_failed_job_finds_the_fix_issue_handle_regression_filed():
    """claunch-xavjh.8: the fix issue is the board row titled
    「스윕 실패 수정: <job id> ...」; an open one wins over a closed one."""
    rows = [
        {"id": "m-1.1", "title": "스윕 실패 수정: j10 tests/test_a.py", "status": "closed",
         "created_at": "2026-11-22T01:00:00Z"},
        {"id": "m-1.2", "title": "스윕 실패 수정: j1 tests/test_a.py", "status": "in_progress",
         "assignee": "s29-a", "created_at": "2026-11-22T02:00:00Z"},
        {"id": "m-1.3", "title": "스윕 실패 수정: j1 tests/test_a.py", "status": "closed",
         "created_at": "2026-11-22T03:00:00Z"},
        {"id": "other", "title": "j1 mentioned elsewhere", "status": "open"},
    ]
    fix = ms.fix_issue_for({"id": "j1"}, rows)
    assert fix == {"id": "m-1.2", "title": "스윕 실패 수정: j1 tests/test_a.py",
                   "status": "in_progress", "assignee": "s29-a"}
    # j10's issue is not j1's (whole-word match), and a job with none has none
    assert ms.fix_issue_for({"id": "j10"}, rows)["id"] == "m-1.1"
    assert ms.fix_issue_for({"id": "j2"}, rows) is None
    assert ms.fix_issue_for({"id": ""}, rows) is None


def test_attach_fix_issues_tells_missing_from_unreadable():
    repos = [
        {"checkout": "/a", "sweep": {"failed": [{"id": "j1"}, {"id": "j2"}]}},
        {"checkout": "/b", "sweep": {"failed": [{"id": "j3"}]}},
        {"checkout": "/c", "sweep": {"failed": []}},
    ]
    rows = {"/a": [{"id": "fx", "title": "스윕 실패 수정: j1 t", "status": "open"}], "/b": None}
    asked = []

    def rows_of(entry):
        asked.append(entry["checkout"])
        return rows[entry["checkout"]]

    ms.attach_fix_issues(repos, rows_of)
    a, b = repos[0]["sweep"]["failed"], repos[1]["sweep"]["failed"]
    assert a[0]["fix"]["id"] == "fx" and "fix_unknown" not in a[0]
    assert a[1]["fix"] is None and "fix_unknown" not in a[1]      # 수정 이슈 미생성
    assert b[0]["fix"] is None and b[0]["fix_unknown"] is True    # board not readable
    assert asked == ["/a", "/b"], "a repository with no failed job does not read the board"


def test_run_view_names_active_nodes_and_carries_the_landing_queue():
    state = {
        "run_id": "r", "workflow": ms.LEADER_WORKFLOW, "status": "running", "round": 3,
        "active": ["i1", "i2"],
        "inst": {"i1": {"node": "n1"}, "i2": {"node": "n2", "held": {"option": "o", "opens_at": 9}}},
        "collections": {"landing": {"items": [{"issue": "x", "status": "requested"}, "junk"]}},
    }
    view = ms.run_view(state, {"n1": "integrate", "n2": "handle-regression"}.get)
    assert view["current"] == ["integrate", "handle-regression"]
    assert view["phase"] == "repairing"
    assert view["windows"] == [{"option": "o", "opens_at": 9}]
    assert view["landing"] == [{"issue": "x", "status": "requested"}]


def _run(workflow=ms.LEADER_WORKFLOW, landing=()):
    return {"workflow": workflow, "status": "running", "phase": "standby",
            "landing": [dict(item) for item in landing]}


def _collect(candidates, runs, **kw):
    return ms.collect(
        candidates,
        runs_of=lambda cwd, session: runs.get(session, []),
        common_of=lambda cwd: {"/w/a": "/r/.git", "/w/b": "/r/.git", "/w/c": "/q/.git"}.get(cwd),
        queue_status=lambda repo: {"jobs": []},
        previews_of=lambda repo: ms.parse_previews(f"refs/claunch/preview/s1-fix c1 1 {TIP} {MASTER}"),
        master_of=lambda repo: MASTER,
        **kw,
    )


def test_collect_keeps_mergers_and_leader_runs_and_groups_repositories():
    candidates = [
        {"session": "lead", "cwd": "/w/a", "roles": [], "state": "live"},
        {"session": "merger", "cwd": "/w/b", "roles": ["worker", "merger"], "state": "held"},
        {"session": "worker", "cwd": "/w/b", "roles": ["worker"], "state": "live"},
        {"session": "other-run", "cwd": "/w/c", "roles": ["worker"], "state": "live"},
        {"session": "gone", "cwd": "/w/c", "roles": ["worker"], "state": "exited"},
        {"session": "nocwd", "cwd": "", "roles": ["leader"], "state": "live"},
    ]
    runs = {
        "lead": [_run(landing=[{"issue": "fix", "status": "requested", "branch": "s1-fix", "tip": TIP},
                               {"issue": "old", "status": "landed", "branch": "s0"}])],
        "other-run": [_run(workflow="improv-worker-v2")],
        "gone": [_run()],
    }
    out = _collect(candidates, runs)
    names = [row["session"] for row in out["sessions"]]
    assert names == ["lead", "merger"]
    # a failed sweep pauses no merge, so no session or repository carries a pause
    assert all("paused" not in row for row in out["sessions"])
    assert len(out["repos"]) == 1
    repo = out["repos"][0]
    assert repo["common"] == "/r/.git" and repo["sessions"] == ["lead", "merger"]
    assert repo["master"] == MASTER and repo["previews"] == 1
    assert "pause" not in repo["sweep"]
    landing = out["sessions"][0]["runs"][0]["landing"]
    assert landing[0]["preview"]["fresh"] is True and landing[0]["preview"]["on_tip"] is True
    assert landing[1]["preview"] is None


def test_collect_shows_an_unreadable_queue_on_the_repository():
    def broken(repo):
        raise RuntimeError("database is locked")

    out = ms.collect(
        [{"session": "lead", "cwd": "/w/a", "roles": ["leader"], "state": "live"}],
        runs_of=lambda cwd, session: [], common_of=lambda cwd: "/r/.git",
        queue_status=broken,
        previews_of=lambda repo: {}, master_of=lambda repo: None,
    )
    assert out["repos"][0]["sweep"] is None
    assert out["repos"][0]["sweep_error"] == "database is locked"


def test_session_candidates_reads_roles_and_state():
    def sess(name, cwd, **kw):
        return SimpleNamespace(sdef=SimpleNamespace(name=name, cwd=cwd, project="p"), **kw)

    manager = SimpleNamespace(list=lambda: [
        sess("live", "/w/a/", exited=False),
        sess("held", "/w/b", exited=True, held_at=5),
        sess("dead", "/w/c", exited=True),
        sess("old", "/w/d", archived_at=1),
    ])

    class Mesh:
        def meshes_for_session(self, name):
            if name == "dead":
                raise RuntimeError("roster gone")
            return [{"roles": ["worker", "merger"]}, {"role": "leader"}] if name == "live" else []

    rows = {r["session"]: r for r in ms.session_candidates(manager, Mesh())}
    assert set(rows) == {"live", "held", "dead"}
    # The cwd is normalised for this platform (backslashes on Windows).
    assert rows["live"] == {"session": "live", "cwd": os.path.normpath("/w/a"),
                            "roles": ["worker", "merger", "leader"],
                            "project": "p", "state": "live"}
    assert rows["held"]["state"] == "held"
    assert rows["dead"]["state"] == "exited" and rows["dead"]["roles"] == []
    assert ms.session_candidates(manager, None)[0]["roles"] == []


def _key(root) -> str:
    """The fake board's key for a root: POSIX form, so the Path the handler
    passes reads "/board" on Windows too (str() would give "\\board")."""
    from pathlib import Path

    return Path(root).as_posix()


class _Board:
    """The two doors the handler may use. ``peek_issues`` answers from the
    listing already held; ``issues_or_stale`` is the fork the request path
    must not wait for (claunch-xle5f)."""

    def __init__(self, held=None):
        self.held = dict(held or {})
        self.peeked: list = []
        self.warmed: list = []
        self.awaited = 0

    async def root_for(self, cwd):
        from pathlib import Path

        return None if cwd == "/nowhere" else Path("/board")

    def peek_issues(self, root):
        self.peeked.append(_key(root))
        return self.held.get(_key(root))

    def warm_issues(self, root):
        self.warmed.append(_key(root))

    async def issues_or_stale(self, root):
        self.awaited += 1
        raise AssertionError("the request path must not wait for a br fork")


def _fix_body():
    return {"repos": [
        {"checkout": "/a", "sweep": {"failed": [{"id": "j1"}]}},
        {"checkout": "/b", "sweep": {"failed": [{"id": "j2"}]}},
        {"checkout": "/nowhere", "sweep": {"failed": [{"id": "j3"}]}},
    ]}


def test_the_handler_answers_fix_issues_from_the_held_listing():
    """A warm board answers the fix issues at once, once per board root, and
    the request path starts no read."""
    import asyncio

    from claude_launcher.daemon import api

    board = _Board({"/board": [{"id": "fx", "title": "스윕 실패 수정: j1 t",
                                "status": "open"}]})
    body = _fix_body()
    asyncio.run(api._merge_status_fix_issues({"beads": board}, body))
    jobs = [r["sweep"]["failed"][0] for r in body["repos"]]
    assert jobs[0]["fix"]["id"] == "fx"
    assert jobs[1]["fix"] is None and "fix_unknown" not in jobs[1]
    assert jobs[2]["fix_unknown"] is True
    assert board.peeked == ["/board"], "one peek per board root"
    assert board.warmed == [] and board.awaited == 0


def test_a_cold_board_leaves_fix_unknown_and_warms_behind_the_answer():
    """With nothing held, the jobs are marked ``fix_unknown`` (the same
    marker an unreadable board gets) and the listing is started behind the
    answer; the next call finds it and answers without a fork."""
    import asyncio

    from claude_launcher.daemon import api

    board = _Board()
    body = _fix_body()
    asyncio.run(api._merge_status_fix_issues({"beads": board}, body))
    jobs = [r["sweep"]["failed"][0] for r in body["repos"]]
    assert [j.get("fix_unknown") for j in jobs] == [True, True, True]
    assert board.warmed == ["/board"], "one warm per board root, not per entry"
    assert board.awaited == 0

    # The background read landed: the same call now answers with the fix.
    board.held["/board"] = [{"id": "fx", "title": "스윕 실패 수정: j1 t",
                             "status": "open"}]
    body = _fix_body()
    asyncio.run(api._merge_status_fix_issues({"beads": board}, body))
    jobs = [r["sweep"]["failed"][0] for r in body["repos"]]
    assert jobs[0]["fix"]["id"] == "fx" and "fix_unknown" not in jobs[0]
