"""The PR page's merge-status tab: what the daemon reads for it (claunch-izik1)."""

from __future__ import annotations

from types import SimpleNamespace

from claude_launcher.daemon import merge_status as ms

MASTER = "9" * 40
TIP = "a" * 40


def test_phase_reads_the_active_node_labels():
    assert ms.phase_of("running", ["standby"]) == "standby"
    assert ms.phase_of("running", ["main/merge-paused"]) == "paused"
    # a wait inside integrate reads as integrating, the pause wins over all
    assert ms.phase_of("running", ["integrate", "checkpoint-hold"]) == "integrating"
    assert ms.phase_of("running", ["integrate", "merge-paused"]) == "paused"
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
    view = ms.sweep_view({"jobs": jobs}, {"paused": True})
    assert view["counts"] == {"queued": 1, "running": 1, "passed": 1, "failed": 2}
    assert [j["id"] for j in view["active"]] == ["r1", "q1"]
    assert view["active_total"] == 2
    assert [j["id"] for j in view["failed"]] == ["f2", "f1"]
    assert view["pause"] == {"paused": True}


def test_run_view_names_active_nodes_and_carries_the_landing_queue():
    state = {
        "run_id": "r", "workflow": ms.LEADER_WORKFLOW, "status": "running", "round": 3,
        "active": ["i1", "i2"],
        "inst": {"i1": {"node": "n1"}, "i2": {"node": "n2", "held": {"option": "o", "opens_at": 9}}},
        "collections": {"landing": {"items": [{"issue": "x", "status": "requested"}, "junk"]}},
    }
    view = ms.run_view(state, {"n1": "integrate", "n2": "merge-paused"}.get)
    assert view["current"] == ["integrate", "merge-paused"]
    assert view["phase"] == "paused"
    assert view["windows"] == [{"option": "o", "opens_at": 9}]
    assert view["landing"] == [{"issue": "x", "status": "requested"}]


def _run(workflow=ms.LEADER_WORKFLOW, landing=()):
    return {"workflow": workflow, "status": "running", "phase": "standby",
            "landing": [dict(item) for item in landing]}


def _collect(candidates, runs, pauses=None, **kw):
    seen_requested = {}

    def pause_of(repo, requested):
        seen_requested[repo] = set(requested)
        return (pauses or {}).get(repo, {"paused": False})

    out = ms.collect(
        candidates,
        runs_of=lambda cwd, session: runs.get(session, []),
        common_of=lambda cwd: {"/w/a": "/r/.git", "/w/b": "/r/.git", "/w/c": "/q/.git"}.get(cwd),
        queue_status=lambda repo: {"jobs": []},
        pause_of=pause_of,
        previews_of=lambda repo: ms.parse_previews(f"refs/claunch/preview/s1-fix c1 1 {TIP} {MASTER}"),
        master_of=lambda repo: MASTER,
        **kw,
    )
    return out, seen_requested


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
    out, requested = _collect(candidates, runs,
                              pauses={"/w/a": {"paused": True, "repair_issue": "fix"}})
    names = [row["session"] for row in out["sessions"]]
    # the paused repository's sessions come first
    assert names == ["lead", "merger"]
    assert [row["paused"] for row in out["sessions"]] == [True, True]
    assert len(out["repos"]) == 1
    repo = out["repos"][0]
    assert repo["common"] == "/r/.git" and repo["sessions"] == ["lead", "merger"]
    assert repo["master"] == MASTER and repo["previews"] == 1
    assert repo["sweep"]["pause"]["paused"] is True
    # the pause probe is told which issues wait to land
    assert requested == {"/w/a": {"fix"}}
    landing = out["sessions"][0]["runs"][0]["landing"]
    assert landing[0]["preview"]["fresh"] is True and landing[0]["preview"]["on_tip"] is True
    assert landing[1]["preview"] is None


def test_collect_shows_an_unreadable_queue_on_the_repository():
    def broken(repo):
        raise RuntimeError("database is locked")

    out = ms.collect(
        [{"session": "lead", "cwd": "/w/a", "roles": ["leader"], "state": "live"}],
        runs_of=lambda cwd, session: [], common_of=lambda cwd: "/r/.git",
        queue_status=broken, pause_of=lambda repo, requested: {},
        previews_of=lambda repo: {}, master_of=lambda repo: None,
    )
    assert out["repos"][0]["sweep"] is None
    assert out["repos"][0]["sweep_error"] == "database is locked"
    assert out["sessions"][0]["paused"] is False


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
    assert rows["live"] == {"session": "live", "cwd": "/w/a", "roles": ["worker", "merger", "leader"],
                            "project": "p", "state": "live"}
    assert rows["held"]["state"] == "held"
    assert rows["dead"]["state"] == "exited" and rows["dead"]["roles"] == []
    assert ms.session_candidates(manager, None)[0]["roles"] == []
