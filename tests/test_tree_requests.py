"""Worktree permission requests and the person's tree changes (claunch-bxqxw).

An ownership refusal at node entry (``cflow2/tree_guard``) used to leave a
toast and nothing a person could press (claunch-v3on9, claunch-5w4fg). Now:

* the refusal names the tree record's door, not the ro/rw toggle;
* the daemon's cflow2 clock files a request (``daemon/tree_requests``);
* a person approves it (take-over / co-writer) or rejects it, and the asking
  session is told -- or the record says it was not, when it has exited;
* ``POST /api/trees/action`` changes a recorded linked worktree from the
  dashboard only; the main checkout keeps having no record (D9);
* ``GET /api/sessions/<n>/permissions`` is what the detail panel draws.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from claude_launcher.daemon import actors, cflow2_clock, paths, tree_access, tree_requests
from claude_launcher.daemon.harness import SessionDef


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "master")
    _git(main, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
         "--allow-empty", "-m", "init")
    wt = tmp_path / "wt"
    _git(main, "worktree", "add", "-q", "-b", "side", str(wt))
    return main, wt


def _root(path) -> str:
    return tree_access.tree_root(str(path))


# ---------------------------------------------------------------- the store


def test_a_second_refusal_of_the_same_pair_refreshes_the_request(home, repo):
    _main, wt = repo
    store = tree_requests.TreeRequests(path=tree_requests.path())
    one, created = store.file(session="s2", tree=_root(wt), owner="s1",
                              reason="not-owner", node="a", label="a")
    assert created and one["status"] == "pending"
    assert one["actions"] == ["take-over", "co-writer"]
    two, created = store.file(session="s2", tree=_root(wt), owner="s1",
                              reason="not-owner", node="b", label="b")
    assert not created and two["id"] == one["id"] and two["label"] == "b"
    assert len(store.list()) == 1
    # kept on disk: a restart reads it back
    again = tree_requests.TreeRequests(path=tree_requests.path())
    assert [r["id"] for r in again.list(session="s2")] == [one["id"]]


def test_approving_takes_the_tree_over_and_tells_the_session(home, repo):
    _main, wt = repo
    tree_access.record_owner(str(wt), "s1", source="created")
    told = []
    store = tree_requests.TreeRequests(
        path=tree_requests.path(), notify=lambda name, text: told.append((name, text)) or True)
    row, _ = store.file(session="s2", tree=_root(wt), owner="s1", reason="not-owner",
                        node="branch-reuse", label="branch-reuse")
    done = store.approve(row["id"], action="take-over", decided_by="user")
    assert done["status"] == "approved" and done["told"] is True
    rec = tree_access.tree_of(str(wt))
    assert rec["owner"] == "s2" and rec["taken_over_from"] == "s1"
    assert told[0][0] == "s2"
    assert f"[claunch tree-request {row['id']}]" in told[0][1]
    assert "now the owner" in told[0][1] and "branch-reuse" in told[0][1]
    with pytest.raises(tree_requests.RequestError):
        store.approve(row["id"], action="take-over", decided_by="user")   # settled


def test_a_co_writer_grant_and_a_reject(home, repo):
    _main, wt = repo
    tree_access.record_owner(str(wt), "s1", source="created")
    store = tree_requests.TreeRequests(path=tree_requests.path(),
                                       notify=lambda name, text: True)
    row, _ = store.file(session="s2", tree=_root(wt), owner="s1", reason="not-owner")
    store.approve(row["id"], action="co-writer", decided_by="user")
    rec = tree_access.tree_of(str(wt))
    assert rec["owner"] == "s1"
    assert [w["session"] for w in rec["co_writers"]] == ["s2"]
    row, _ = store.file(session="s3", tree=_root(wt), owner="s1", reason="not-owner")
    out = store.reject(row["id"], decided_by="user")
    assert out["status"] == "rejected"
    assert "s3" not in {w["session"] for w in tree_access.tree_of(str(wt))["co_writers"]}


def test_a_co_writer_stopped_from_committing_can_only_be_given_the_tree(home, repo):
    """D6: only the owner commits, so a co-writer grant cannot settle it."""
    _main, wt = repo
    tree_access.record_owner(str(wt), "s1", source="created")
    store = tree_requests.TreeRequests(path=tree_requests.path())
    row, _ = store.file(session="s2", tree=_root(wt), owner="s1", reason="co-writer")
    assert row["actions"] == ["take-over"]
    with pytest.raises(tree_requests.RequestError) as err:
        store.approve(row["id"], action="co-writer", decided_by="user")
    assert err.value.status == 400
    assert tree_access.tree_of(str(wt))["owner"] == "s1"


def test_an_exited_session_is_not_claimed_as_told(home, repo):
    _main, wt = repo
    tree_access.record_owner(str(wt), "s1", source="created")
    store = tree_requests.TreeRequests(path=tree_requests.path(),
                                       notify=lambda name, text: False)
    row, _ = store.file(session="s2", tree=_root(wt), owner="s1", reason="not-owner")
    done = store.approve(row["id"], action="take-over", decided_by="user")
    assert done["status"] == "approved"            # the record did change
    assert done["told"] is False and "exited" in done["told_why"]
    assert store.get(row["id"])["told"] is False   # and it is kept that way


def test_an_approval_for_a_tree_with_no_record_changes_nothing(home, repo):
    _main, wt = repo
    store = tree_requests.TreeRequests(path=tree_requests.path())
    row, _ = store.file(session="s2", tree=_root(wt), owner="s1", reason="not-owner")
    with pytest.raises(tree_requests.RequestError) as err:
        store.approve(row["id"], action="take-over", decided_by="user")
    assert err.value.status == 409
    assert store.get(row["id"])["status"] == "pending"


def test_revoke_takes_a_grant_off(home, repo):
    _main, wt = repo
    tree_access.record_owner(str(wt), "s1", source="created")
    tree_access.grant_co_writer(str(wt), "s2", by="user")
    rec = tree_access.revoke_co_writer(str(wt), "s2", by="user")
    assert rec["co_writers"] == [] and rec["co_writer_revoked"]["session"] == "s2"
    assert tree_access.revoke_co_writer(str(repo[0]), "s2", by="user") is None


# ---------------------------------------------------------------- the clock files it


class FakeSession:
    def __init__(self, name):
        self.sdef = SimpleNamespace(name=name)
        self.shown = []

    def notify(self, text, ttl=None, level=None):
        self.shown.append(text)
        return 1


class FakeManager:
    def __init__(self, *sessions):
        self.sessions = {s.sdef.name: s for s in sessions}

    def get(self, name):
        if name not in self.sessions:
            raise KeyError(name)
        return self.sessions[name]


def test_an_ownership_refusal_files_a_request_and_the_card_points_at_it(home, tmp_path):
    sess = FakeSession("s2")
    clock = cflow2_clock.Cflow2Clock(FakeManager(sess), poll=5, probe_runner=None,
                                     threaded=False)
    clock.tree_requests = store = tree_requests.TreeRequests(path=tree_requests.path())
    state = {"tree_violations": [
        {"kind": "entry", "reason": "not-owner", "tree": "/t/wt", "owner": "s1",
         "driver": "s2", "node": "branch-reuse", "label": "branch-reuse",
         "message": "refused: not the owner"},
        {"kind": "entry", "reason": "read-only", "tree": "/t/wt", "driver": "s2",
         "message": "refused: read-only"},
        {"kind": "exit", "message": "tree change outside the node's effects"},
    ]}
    clock._tree_cards(str(tmp_path), "s2", state, "s2")
    rows = store.list()
    assert len(rows) == 1                        # only the ownership refusal
    assert rows[0]["session"] == "s2" and rows[0]["owner"] == "s1"
    assert rows[0]["label"] == "branch-reuse" and rows[0]["scope"] == "s2"
    assert rows[0]["id"] in sess.shown[0] and "permissions" in sess.shown[0]
    assert sess.shown[1:] == ["refused: read-only",
                              "tree change outside the node's effects"]


def test_a_daemon_restart_does_not_bring_a_settled_request_back(home, tmp_path):
    # The clock's count of violations it has shown lives in memory: a restart
    # reads the run's violations from the first again. The request a person
    # already answered stays answered, and its card does not come back.
    state = {"tree_violations": [
        {"kind": "entry", "reason": "not-owner", "tree": "/t/wt", "owner": "s1",
         "driver": "s2", "node": "branch-reuse", "instance": "branch-reuse@3",
         "at": "2026-12-11T10:00:00+00:00", "message": "refused: not the owner"}]}
    store = tree_requests.TreeRequests(path=tree_requests.path())
    first = cflow2_clock.Cflow2Clock(FakeManager(FakeSession("s2")), poll=5,
                                     probe_runner=None, threaded=False)
    first.tree_requests = store
    first._tree_cards(str(tmp_path), "s2", state, "s2")
    (row,) = store.list()
    store.reject(row["id"], decided_by="user")

    sess = FakeSession("s2")
    restarted = cflow2_clock.Cflow2Clock(FakeManager(sess), poll=5, probe_runner=None,
                                         threaded=False)
    restarted.tree_requests = tree_requests.TreeRequests(path=tree_requests.path())
    restarted._tree_cards(str(tmp_path), "s2", state, "s2")
    assert restarted.tree_requests.list() == []
    assert sess.shown == []

    # a new refusal of the same pair is a new request
    state["tree_violations"].append(dict(state["tree_violations"][0],
                                         instance="branch-reuse@9",
                                         at="2026-12-11T11:00:00+00:00"))
    restarted._tree_cards(str(tmp_path), "s2", state, "s2")
    (again,) = restarted.tree_requests.list()
    assert again["id"] != row["id"] and again["id"] in sess.shown[0]


def _refusal(n):
    return {"kind": "entry", "reason": "not-owner", "tree": f"/t/wt{n}", "owner": "s1",
            "driver": "s2", "node": "branch-reuse", "instance": f"branch-reuse@{n}",
            "at": f"2026-12-11T10:{n // 60:02d}:{n % 60:02d}+00:00",
            "message": f"refused {n}"}


def test_a_restart_after_pruning_does_not_bring_settled_requests_back(home, tmp_path):
    """claunch-zf42r: more settled requests than KEEP_SETTLED prunes the oldest
    rows and their violation keys. The run still holds those refusals, and the
    clock reads them from the first again after a restart: none comes back."""
    n = tree_requests.KEEP_SETTLED + 5
    state = {"tree_violations": [_refusal(i) for i in range(n)]}
    store = tree_requests.TreeRequests(path=tree_requests.path())
    first = cflow2_clock.Cflow2Clock(FakeManager(FakeSession("s2")), poll=5,
                                     probe_runner=None, threaded=False)
    first.tree_requests = store
    first._tree_cards(str(tmp_path), "s2", state, "s2")
    for row in store.list():
        store.reject(row["id"], decided_by="user")
    assert len(store.list(pending_only=False)) == tree_requests.KEEP_SETTLED

    sess = FakeSession("s2")
    restarted = cflow2_clock.Cflow2Clock(FakeManager(sess), poll=5, probe_runner=None,
                                         threaded=False)
    restarted.tree_requests = tree_requests.TreeRequests(path=tree_requests.path())
    restarted._tree_cards(str(tmp_path), "s2", state, "s2")
    assert restarted.tree_requests.list() == []
    assert sess.shown == []

    # a refusal after the pruned ones is still a new request
    state["tree_violations"].append(_refusal(n + 1))
    restarted._tree_cards(str(tmp_path), "s2", state, "s2")
    (again,) = restarted.tree_requests.list()
    assert again["tree"] == f"/t/wt{n + 1}" and again["id"] in sess.shown[0]


def test_a_pending_request_comes_back_after_later_ones_are_pruned(home, tmp_path):
    """claunch-xixdr: in one run, refusal 0 stays pending while later refusals
    are settled and pruned, so the run's watermark passes refusal 0's time.
    After a restart refusal 0 still finds its pending request and its card
    comes back; the settled ones still do not."""
    n = tree_requests.KEEP_SETTLED + 5
    state = {"tree_violations": [_refusal(i) for i in range(n)]}
    store = tree_requests.TreeRequests(path=tree_requests.path())
    first = cflow2_clock.Cflow2Clock(FakeManager(FakeSession("s2")), poll=5,
                                     probe_runner=None, threaded=False)
    first.tree_requests = store
    first._tree_cards(str(tmp_path), "s2", state, "s2")
    pending = next(r for r in store.list() if r["tree"] == "/t/wt0")
    for row in store.list():
        if row["id"] != pending["id"]:
            store.reject(row["id"], decided_by="user")
    assert store.watermarks, "the later refusals were pruned into a watermark"

    sess = FakeSession("s2")
    restarted = cflow2_clock.Cflow2Clock(FakeManager(sess), poll=5, probe_runner=None,
                                         threaded=False)
    restarted.tree_requests = tree_requests.TreeRequests(path=tree_requests.path())
    restarted._tree_cards(str(tmp_path), "s2", state, "s2")
    (still,) = restarted.tree_requests.list()
    assert still["id"] == pending["id"]
    assert len(sess.shown) == 1 and pending["id"] in sess.shown[0]


def test_the_pruned_refusal_record_is_bounded(home, monkeypatch):
    """The watermarks are one entry per run, and only the newest KEEP_WATERMARKS
    runs keep one: the file does not grow with the number of runs."""
    monkeypatch.setattr(tree_requests, "KEEP_SETTLED", 1)
    monkeypatch.setattr(tree_requests, "KEEP_WATERMARKS", 3)
    store = tree_requests.TreeRequests(path=tree_requests.path())
    for i in range(6):
        row, _ = store.file(session="s2", tree=f"/t/{i}", owner="s1", reason="not-owner",
                            violation=f"/r{i}|s2|n@{i}|2026-12-11T10:00:0{i}+00:00")
        store.reject(row["id"], decided_by="user")
    again = tree_requests.TreeRequests(path=tree_requests.path())
    assert sorted(again.watermarks) == ["/r2|s2", "/r3|s2", "/r4|s2"]
    assert len(again.list(pending_only=False)) == 1


def test_without_a_store_the_card_is_the_refusal(home, tmp_path):
    sess = FakeSession("s2")
    clock = cflow2_clock.Cflow2Clock(FakeManager(sess), poll=5, probe_runner=None,
                                     threaded=False)
    clock._tree_cards(str(tmp_path), "s2", {"tree_violations": [
        {"kind": "entry", "reason": "not-owner", "tree": "/t", "message": "m"}]}, "s2")
    assert sess.shown == ["m"]


# ---------------------------------------------------------------- the API


BEARER = {"Authorization": "Bearer sekrit"}


def _register_wait():
    from claude_launcher import lineage, profile, store

    child = "import sys\nfor line in sys.stdin:\n    pass\n"
    store.update(lambda doc: doc.setdefault("harnesses", {}).update(
        {"w": {"command": [sys.executable, "-u", "-c", child]}}))
    if not profile.resolve("w").exists():
        lineage.set_harness(profile.create("w"), "w")


def _with_client(body):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic(),
                        mesh=MeshManager(mgr, root=paths.daemon_dir() / "mesh-test"))
        client = TestClient(TestServer(app))
        await client.start_server()
        app["cookie_sessions"].add("dash-cookie")
        browser = {"Cookie": f"{app['cookie_name']}=dash-cookie"}
        try:
            await body(client, browser, mgr, app)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_tree_changes_are_a_persons_and_only_for_recorded_linked_trees(home, repo):
    main, wt = repo
    _register_wait()
    tree_access.record_owner(str(wt), "gone", source="created")

    async def body(client, browser, mgr, app):
        mgr.create(SessionDef(name="b", harness="w", profile="w", cwd=str(wt)))
        ask = {"path": str(wt), "action": "take-over", "session": "b"}
        # a session's own token cannot hand itself a tree
        for headers in (BEARER, {**BEARER, actors.HEADER: "agent:b"},
                        {**browser, actors.HEADER: "agent:b"}):
            resp = await client.post("/api/trees/action", json=ask, headers=headers)
            assert resp.status == 403, headers
        assert tree_access.tree_of(str(wt))["owner"] == "gone"

        # D9: the main checkout has no owner record and gets none from here
        resp = await client.post("/api/trees/action", headers=browser,
                                 json={**ask, "path": str(main)})
        assert resp.status == 400
        assert tree_access.tree_of(str(main)) is None
        resp = await client.post("/api/trees/action", headers=browser,
                                 json={**ask, "action": "chmod"})
        assert resp.status == 400
        resp = await client.post("/api/trees/action", headers=browser,
                                 json={**ask, "session": "nobody"})
        assert resp.status == 404

        resp = await client.post("/api/trees/action", json=ask, headers=browser)
        assert resp.status == 200, await resp.text()
        assert tree_access.tree_of(str(wt))["owner"] == "b"

        resp = await client.get("/api/sessions/b/permissions", headers=BEARER)
        doc = await resp.json()
        assert resp.status == 200 and doc["access"]["access"] == "rw"
        assert doc["cwd_linked"] is True
        assert [(t["role"], t["here"], t["owner"]) for t in doc["trees"]] == \
            [("owner", True, "b")]
        assert doc["trees"][0]["taken_over_from"] == "gone"
        resp = await client.get("/api/sessions/zz/permissions", headers=BEARER)
        assert resp.status == 404

    _with_client(body)


def test_a_request_is_listed_and_answered_from_the_dashboard_only(home, repo):
    _main, wt = repo
    _register_wait()
    tree_access.record_owner(str(wt), "gone", source="created")

    async def body(client, browser, mgr, app):
        mgr.create(SessionDef(name="b", harness="w", profile="w", cwd=str(wt)))
        row, _ = app["tree_requests"].file(session="b", tree=_root(wt), owner="gone",
                                           reason="not-owner", label="branch-reuse")
        resp = await client.get("/api/tree-requests?session=b", headers=BEARER)
        rows = (await resp.json())["requests"]
        assert [r["id"] for r in rows] == [row["id"]]
        assert rows[0]["session_state"] == "live" and rows[0]["owner_state"] == "unknown"
        resp = await client.get("/api/sessions/b/permissions", headers=BEARER)
        assert [r["id"] for r in (await resp.json())["requests"]] == [row["id"]]

        url = f"/api/tree-requests/{row['id']}/approve"
        resp = await client.post(url, json={"action": "take-over"}, headers=BEARER)
        assert resp.status == 403
        resp = await client.post(url, json={"action": "take-over"}, headers=browser)
        assert resp.status == 200, await resp.text()
        out = (await resp.json())["request"]
        assert out["status"] == "approved"
        assert tree_access.tree_of(str(wt))["owner"] == "b"
        resp = await client.post(url, json={"action": "take-over"}, headers=browser)
        assert resp.status == 409
        resp = await client.get("/api/tree-requests", headers=BEARER)
        assert (await resp.json())["requests"] == []

    _with_client(body)
