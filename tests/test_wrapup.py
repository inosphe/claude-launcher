"""Session wrap-up drafts (claunch-ar8jn): wrapup/store.py, the routes in
daemon/wrapup_api.py and the wrapup_* MCP tools.

A session files glossary, category and knowledge entries as drafts; only the
user's confirm writes them into the workspace stores, a store's refusal
leaves the draft failed and editable, and a session that ends with drafts
still waiting is marked so the dashboard can raise a card."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import category, glossary, knowledge, workspaces, wrapup_mcp
from claude_launcher.daemon import wrapup_api
from claude_launcher.wrapup import store as W


class FakeSession:
    def __init__(self, name, cwd, issue=None, exited=False, quick_fork_of=None):
        self.sdef = SimpleNamespace(name=name, cwd=cwd, issue=issue, quick_fork_of=quick_fork_of)
        self.exited = exited
        self.held_at = None
        self.failed_at = None
        self.paused_at = None
        self.delivered = []

    def queue_delivery(self, text, on_done=None):
        if self.exited:
            return False
        text = text() if callable(text) else text
        if text:
            self.delivered.append(text)
        if on_done:
            on_done(bool(text))
        return True


class FakeManager:
    def __init__(self, sessions):
        self.sessions = {s.sdef.name: s for s in sessions}
        self.exit_hooks = []
        self.settle_hooks = []

    def get(self, name):
        return self.sessions[name]

    def wake_soon(self, *_a, **_k):
        return False

    def exit(self, name):
        s = self.sessions[name]
        s.exited = True
        for hook in self.exit_hooks:
            hook(s)


def run(tmp_path, scenario, sessions=None):
    workspaces.add(str(tmp_path), "alpha")
    sessions = sessions or [FakeSession("s1", str(tmp_path), issue="claunch-x1"),
                            FakeSession("s2", str(tmp_path))]
    mgr = FakeManager(sessions)

    async def go():
        app = web.Application()
        app["manager"] = mgr
        wrapup_api.install(app, W.WrapupStore(tmp_path / "wrapup.sqlite3"))
        async with TestClient(TestServer(app)) as client:
            async def call(path, body=None, status=200, method=None, headers=None):
                method = method or ("POST" if body is not None else "GET")
                resp = await client.request(method, path, json=body, headers=headers)
                doc = await resp.json()
                assert resp.status == status, doc
                return doc
            await scenario(call, mgr)
    asyncio.run(go())


def ws():
    return workspaces.get("alpha")


# -- the store -------------------------------------------------------------

def test_the_store_checks_payloads_when_filed_and_guards_revisions(tmp_path):
    st = W.WrapupStore(tmp_path / "w.sqlite3")
    with pytest.raises(W.WrapupError, match="knowledge"):
        st.draft("s1", kind="knowledge", payload={"kind": "decision", "title": ""}, workspace="alpha")
    with pytest.raises(W.WrapupError, match="exactly one"):
        st.draft("s1", kind="category", payload={"node_id": "n1", "new": {"label": "x"}}, workspace="alpha")
    with pytest.raises(W.Forbidden):
        st.draft(W.USER, kind="glossary", payload={"term": "a", "definition": "b"}, workspace="alpha")
    d = st.draft("s1", kind="glossary", payload={"term": "draft", "definition": "임시본"}, workspace="alpha")
    assert d["status"] == "draft" and d["revision"] == 1
    with pytest.raises(W.Forbidden):
        st.update("s2", d["id"], 1, payload={"term": "x", "definition": "y"})
    with pytest.raises(W.Conflict) as e:
        st.update(W.USER, d["id"], 5, payload={"term": "x", "definition": "y"})
    assert e.value.current["revision"] == 1
    with pytest.raises(W.Forbidden):
        st.claim("s1", d["id"], 1)
    edited = st.update(W.USER, d["id"], 1, payload={"term": "draft", "definition": "고친 정의"})
    assert edited["edited_by_user"] and edited["revision"] == 2
    claimed = st.claim(W.USER, d["id"], 2)
    assert claimed["status"] == "applying"
    with pytest.raises(W.Conflict):
        st.claim(W.USER, d["id"], 3)     # a second confirm while it is written


def test_a_row_left_applying_reopens_as_failed(tmp_path):
    path = tmp_path / "w.sqlite3"
    st = W.WrapupStore(path)
    d = st.draft("s1", kind="glossary", payload={"term": "a", "definition": "b"}, workspace="alpha")
    st.claim(W.USER, d["id"], 1)
    again = W.WrapupStore(path).get(d["id"])
    assert again["status"] == "failed" and "stopped" in again["error"]


def test_a_backward_clock_keeps_a_sessions_drafts_in_the_order_they_were_filed(tmp_path, monkeypatch):
    """claunch-kmo4c: the list orders by created_at, then rowid. Two drafts
    filed inside one second tie on the stamp and fall back to rowid, but a
    wall clock that steps backward between them put the later one first --
    the flake this test was written for. A draft never carries a stamp older
    than its session's newest, so the pane keeps the filing order."""
    st = W.WrapupStore(tmp_path / "w.sqlite3")
    stamps = iter(["2026-11-25T15:00:10+00:00", "2026-11-25T15:00:08+00:00"])
    monkeypatch.setattr(W, "_now", lambda: next(stamps))
    first = st.draft("s1", kind="glossary", payload={"term": "a", "definition": "b"}, workspace="alpha")
    second = st.draft("s1", kind="glossary", payload={"term": "c", "definition": "d"}, workspace="alpha")
    assert first["created_at"] == "2026-11-25T15:00:10+00:00"
    assert [d["id"] for d in st.list("s1")["drafts"]] == [first["id"], second["id"]], \
        "the pane keeps the order the drafts were filed in"
    assert second["created_at"] == first["created_at"], "a later draft never carries an older stamp"


def test_ended_marks_only_sessions_with_drafts_and_a_new_draft_clears_it(tmp_path):
    st = W.WrapupStore(tmp_path / "w.sqlite3")
    st.mark_ended("s9")
    assert st.rail() == {}
    st.draft("s1", kind="glossary", payload={"term": "a", "definition": "b"}, workspace="alpha")
    st.mark_ended("s1")
    assert st.rail()["s1"]["ended_at"] and st.rail()["s1"]["unresolved"] == 1
    st.draft("s1", kind="glossary", payload={"term": "c", "definition": "d"}, workspace="alpha")
    assert st.rail()["s1"]["ended_at"] is None


# -- the routes ------------------------------------------------------------

def test_confirm_writes_each_kind_into_its_store(home, tmp_path):
    async def scenario(call, mgr):
        g = (await call("/api/wrapup", {"session": "s1", "kind": "glossary",
                                        "payload": {"term": "임시본", "definition": "확정 전 기록"}}))["draft"]
        k = (await call("/api/wrapup", {"session": "s1", "kind": "knowledge",
                                        "payload": {"kind": "decision", "title": "결정", "body": "이유"}}))["draft"]
        c = (await call("/api/wrapup", {"session": "s1", "kind": "category",
                                        "payload": {"new": {"label": "wrap-up"}}, "reason": "새 주제"}))["draft"]
        assert c["payload"]["items"] == [{"kind": "session", "ref": "s1"}, {"kind": "issue", "ref": "claunch-x1"}]
        # Nothing reached the stores yet.
        assert glossary.search(ws(), "임시본") == []
        assert knowledge.search(ws(), "결정") == []
        assert category.where(ws(), "session", "s1").get("node") is None

        listed = await call("/api/wrapup?session=s1")
        assert listed["unresolved"] == 3 and listed["counts"] == {"glossary": 1, "category": 1, "knowledge": 1,
                                                            "retrospection": 0}

        await call(f"/api/wrapup/{g['id']}/confirm", {"session": "s1", "revision": 1}, status=403)
        done = (await call(f"/api/wrapup/{g['id']}/confirm", {"revision": 1}))["draft"]
        assert done["status"] == "confirmed" and done["applied"]["term"] == "임시본"
        assert [t["term"] for t in glossary.search(ws(), "임시본")] == ["임시본"]

        res = await call("/api/wrapup/confirm-all", {"target": "s1"})
        assert res["confirmed"] == 2 and res["failed"] == 0
        assert knowledge.search(ws(), "결정")[0]["author"] == "s1"
        assert category.where(ws(), "session", "s1")["node"]["label"] == "wrap-up"
        assert category.where(ws(), "issue", "claunch-x1")["node"]["label"] == "wrap-up"
        assert (await call("/api/wrapup?session=s1"))["unresolved"] == 0

        typed = mgr.get("s1").delivered
        assert typed and all(t.startswith(wrapup_api.PREFIX) for t in typed)
        assert "confirmed 2 of your wrap-up draft(s)" in typed[-1]
    run(tmp_path, scenario)


def test_an_auto_category_draft_is_written_without_the_user(home, tmp_path):
    """claunch-vgzxn: improv-worker-v2's category-refresh step (the only
    category call left after claunch-smufv) files its placement with auto, so
    the tree takes it at once with settled_by=auto; a repeat call that keeps
    the same placement does not re-confirm it."""
    async def scenario(call, mgr):
        d = (await call("/api/wrapup", {"session": "s1", "kind": "category", "auto": True,
                                        "payload": {"new": {"label": "워크플로"}},
                                        "reason": "코딩 전 배치"}))["draft"]
        assert d["status"] == "confirmed" and d["settled_by"] == W.AUTO
        assert d["applied"]["workspace"] == "alpha"
        assert category.where(ws(), "session", "s1")["node"]["label"] == "워크플로"
        assert mgr.get("s1").delivered == []          # its own request: nothing typed back
        assert (await call("/api/wrapup?session=s1"))["unresolved"] == 0

        same = (await call("/api/wrapup?session=s1&settled=1"))["drafts"]
        confirmed = [x for x in same if x["kind"] == "category" and x["status"] == "confirmed"]
        assert len(confirmed) == 1                     # one confirm, not one per call
        await call("/api/wrapup", {"session": "s1", "kind": "knowledge", "auto": True,
                                   "payload": {"kind": "decision", "title": "t", "body": "b"}}, status=400)
    run(tmp_path, scenario)


def test_a_store_refusal_leaves_the_draft_failed_and_editable(home, tmp_path):
    glossary.create(workspaces.add(str(tmp_path), "alpha"), {"term": "taken", "definition": "x"})

    async def scenario(call, mgr):
        d = (await call("/api/wrapup", {"session": "s1", "kind": "glossary",
                                        "payload": {"term": "taken", "definition": "y"}}))["draft"]
        res = await call(f"/api/wrapup/{d['id']}/confirm", {"revision": 1}, status=409)
        failed = res["draft"]
        assert failed["status"] == "failed" and failed["error"]
        assert (await call("/api/wrapup/rail"))["sessions"]["s1"]["unresolved"] == 1
        fixed = (await call(f"/api/wrapup/{d['id']}", {"revision": failed["revision"],
                                                       "payload": {"term": "fresh", "definition": "y"}}))["draft"]
        assert fixed["status"] == "draft"
        assert "edited" in mgr.get("s1").delivered[-1]
        ok = (await call(f"/api/wrapup/{d['id']}/confirm", {"revision": fixed["revision"]}))["draft"]
        assert ok["status"] == "confirmed"
    run(tmp_path, scenario)


def test_discard_and_withdraw_and_who_may_touch_a_draft(home, tmp_path):
    async def scenario(call, mgr):
        await call("/api/wrapup", {"kind": "glossary", "payload": {"term": "a", "definition": "b"}}, status=403)
        await call("/api/wrapup", {"session": "nope", "kind": "glossary",
                                   "payload": {"term": "a", "definition": "b"}}, status=404)
        d = (await call("/api/wrapup", {"session": "s1", "kind": "glossary",
                                        "payload": {"term": "a", "definition": "b"}}))["draft"]
        await call(f"/api/wrapup/{d['id']}/discard", {"session": "s2", "revision": 1}, status=403)
        gone = (await call(f"/api/wrapup/{d['id']}/discard", {"revision": 1}))["draft"]
        assert gone["status"] == "discarded" and gone["settled_by"] == "user"
        assert "discarded" in mgr.get("s1").delivered[-1]
        await call(f"/api/wrapup/{d['id']}/confirm", {"revision": 2}, status=409)
        e = (await call("/api/wrapup", {"session": "s1", "kind": "glossary",
                                        "payload": {"term": "c", "definition": "d"}}))["draft"]
        typed = len(mgr.get("s1").delivered)
        mine = (await call(f"/api/wrapup/{e['id']}/discard", {"session": "s1", "revision": 1}))["draft"]
        assert mine["settled_by"] == "s1" and len(mgr.get("s1").delivered) == typed
    run(tmp_path, scenario)


def test_a_session_that_ends_with_drafts_waiting_is_on_the_rail(home, tmp_path):
    async def scenario(call, mgr):
        await call("/api/wrapup", {"session": "s1", "kind": "knowledge",
                                   "payload": {"kind": "lesson", "title": "t", "body": "b"}})
        row = (await call("/api/wrapup/rail"))["sessions"]["s1"]
        assert row["alive"] and row["ended_at"] is None
        mgr.exit("s1")
        mgr.exit("s2")      # no drafts: no row
        rail = (await call("/api/wrapup/rail"))["sessions"]
        assert set(rail) == {"s1"}
        assert not rail["s1"]["alive"] and rail["s1"]["ended_at"] and rail["s1"]["unresolved"] == 1
        # An ended session can still be settled from the pane; nothing is typed.
        listed = await call("/api/wrapup?session=s1")
        await call(f"/api/wrapup/{listed['drafts'][0]['id']}/confirm", {"revision": 1})
        assert mgr.get("s1").delivered == []
        assert (await call("/api/wrapup/rail"))["sessions"]["s1"]["unresolved"] == 0
    run(tmp_path, scenario)


def test_a_paused_session_is_not_marked_ended_until_settled(home, tmp_path):
    async def scenario(call, mgr):
        await call("/api/wrapup", {"session": "s1", "kind": "glossary",
                                   "payload": {"term": "a", "definition": "b"}})
        mgr.get("s1").paused_at = "now"
        mgr.exit("s1")
        assert (await call("/api/wrapup/rail"))["sessions"]["s1"]["ended_at"] is None
        for hook in mgr.settle_hooks:
            hook(mgr.get("s1"))
        assert (await call("/api/wrapup/rail"))["sessions"]["s1"]["ended_at"]
    run(tmp_path, scenario)


def test_the_daemon_app_registers_the_wrapup_routes(home):
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    async def build():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        return build_app(mgr, "sekrit", started_at=time.monotonic())

    app = asyncio.run(build())
    routes = {(r.method, r.resource.canonical) for r in app.router.routes() if r.resource is not None}
    assert {("GET", "/api/wrapup"), ("GET", "/api/wrapup/rail"), ("POST", "/api/wrapup"),
            ("POST", "/api/wrapup/confirm-all"), ("POST", "/api/wrapup/{id}"),
            ("POST", "/api/wrapup/{id}/discard"), ("POST", "/api/wrapup/{id}/confirm")} <= routes


# -- the MCP tools ---------------------------------------------------------

def test_the_mcp_tools_send_the_session_and_cannot_confirm(monkeypatch):
    sent = []

    class Client:
        def get(self, path):
            sent.append(("GET", path, None))
            return {"drafts": []}

        def post(self, path, body):
            sent.append(("POST", path, body))
            return {"ok": True}

    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    monkeypatch.setattr(wrapup_mcp.daemon_client, "connect_with_diagnosis", lambda: (Client(), None))
    names = {t["name"] for t in wrapup_mcp.TOOLS}
    assert names == {"wrapup_draft", "wrapup_update", "wrapup_withdraw", "wrapup_list"}
    wrapup_mcp.call_tool("wrapup_draft", {"kind": "glossary", "payload": {"term": "a", "definition": "b"}})
    wrapup_mcp.call_tool("wrapup_update", {"id": "wd-1", "revision": 2, "payload": {}})
    wrapup_mcp.call_tool("wrapup_withdraw", {"id": "wd-1", "revision": 3})
    wrapup_mcp.call_tool("wrapup_list", {})
    assert [s[1] for s in sent] == ["/api/wrapup", "/api/wrapup/wd-1", "/api/wrapup/wd-1/discard",
                                    "/api/wrapup?session=s7&caller=s7&settled=0"]
    assert all(s[2]["session"] == "s7" for s in sent if s[2] is not None)
    from claude_launcher import mcp_server
    offered = {t["name"] for t in mcp_server.SERVER.tools}
    assert names <= offered


def test_wrapup_list_names_each_draft_by_its_title(monkeypatch):
    """claunch-2ybw3.5: the list answers with id, kind, status, revision and a
    title per draft (and where a confirmed one was written), not the payload;
    full=true returns the records."""
    drafts = [
        {"id": "wd-1", "kind": "glossary", "status": "draft", "revision": 1, "error": "",
         "payload": {"term": "착지", "definition": "d" * 400}, "reason": "r" * 100},
        {"id": "wd-2", "kind": "category", "status": "confirmed", "revision": 3, "settled_by": "auto",
         "payload": {"new": {"label": "mcp-response-size", "description": "d" * 300}},
         "applied": {"path": ["mcp-response-size"], "node_id": "n1", "items": [{"kind": "session"}]}},
        {"id": "wd-3", "kind": "knowledge", "status": "failed", "revision": 2, "error": "refused",
         "payload": {"title": "기록 제목", "body": "b" * 900}, "applied": {"id": "k-9", "title": "x"}},
        {"id": "wd-4", "kind": "category", "status": "draft", "revision": 1,
         "payload": {"split": {"parts": [{"label": "a"}, {"label": "b"}]}}},
    ]

    class Client:
        def get(self, path):
            return {"session": "s7", "drafts": [dict(d) for d in drafts], "unresolved": 2}

    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    monkeypatch.setattr(wrapup_mcp.daemon_client, "connect_with_diagnosis", lambda: (Client(), None))
    out = wrapup_mcp.call_tool("wrapup_list", {"settled": True})
    assert out["unresolved"] == 2
    assert [d["title"] for d in out["drafts"]] == ["착지", "mcp-response-size", "기록 제목", "split: a, b"]
    assert all("payload" not in d for d in out["drafts"])
    assert out["drafts"][1]["applied"] == {"node_id": "n1"} and out["drafts"][1]["settled_by"] == "auto"
    assert out["drafts"][2]["applied"] == {"id": "k-9"} and out["drafts"][2]["error"] == "refused"
    full = wrapup_mcp.call_tool("wrapup_list", {"settled": True, "full": True})
    assert full["drafts"][0]["payload"]["definition"] == "d" * 400


# -- owner delegation (claunch-az237.3) -------------------------------------

def _forks(tmp_path):
    """s1 (issue claunch-x1) with a quick-fork s1-qf1 and a copy of that
    copy s1-qf1-qf1; s2 and its own fork s2-qf1; a fork whose origin has no
    record."""
    d = str(tmp_path)
    return [FakeSession("s1", d, issue="claunch-x1"),
            FakeSession("s1-qf1", d, issue="claunch-fork", quick_fork_of="s1"),
            FakeSession("s1-qf1-qf1", d, quick_fork_of="s1-qf1"),
            FakeSession("s2", d),
            FakeSession("s2-qf1", d, quick_fork_of="s2"),
            FakeSession("lost-qf1", d, quick_fork_of="gone")]


def test_a_quick_fork_files_and_reads_drafts_as_its_origin(home, tmp_path):
    """A fork's draft is the origin's: the origin's list shows it, the fork's
    own wrapup_list (caller=) reads the origin's drafts, a category placement
    names the origin and its issue, and what the user does to the draft is
    typed into the origin, not into the fork."""
    async def scenario(call, mgr):
        d = (await call("/api/wrapup", {"session": "s1-qf1", "kind": "glossary",
                                        "payload": {"term": "소유자 위임", "definition": "fork가 원본 대신 쓴다"}}))["draft"]
        assert d["session"] == "s1" and d["author"] == "s1-qf1"
        c = (await call("/api/wrapup", {"session": "s1-qf1-qf1", "kind": "category",
                                        "payload": {"new": {"label": "wrap-up"}}}))["draft"]
        assert c["session"] == "s1"
        assert c["payload"]["items"] == [{"kind": "session", "ref": "s1"}, {"kind": "issue", "ref": "claunch-x1"}]

        origin = await call("/api/wrapup?session=s1")
        assert [x["id"] for x in origin["drafts"]] == [d["id"], c["id"]]
        mine = await call("/api/wrapup?session=s1-qf1&caller=s1-qf1")
        assert mine["session"] == "s1" and mine["caller"] == "s1-qf1"
        assert [x["id"] for x in mine["drafts"]] == [d["id"], c["id"]]
        # The pane of the fork, asked by name, holds nothing of the fork's.
        assert (await call("/api/wrapup?session=s1-qf1"))["drafts"] == []

        # The fork may fix the origin's draft (a later round's retro-fix).
        fixed = (await call(f"/api/wrapup/{d['id']}", {"session": "s1-qf1-qf1", "revision": 1,
                                                       "payload": {"term": "소유자 위임", "definition": "고침"}}))["draft"]
        assert fixed["payload"]["definition"] == "고침"

        await call(f"/api/wrapup/{d['id']}", {"revision": fixed["revision"],
                                              "payload": {"term": "소유자 위임", "definition": "사용자 수정"}})
        assert "edited" in mgr.get("s1").delivered[-1]
        assert mgr.get("s1-qf1").delivered == [] and mgr.get("s1-qf1-qf1").delivered == []
        await call(f"/api/wrapup/{c['id']}/confirm", {"revision": 1})
        assert "confirmed" in mgr.get("s1").delivered[-1]
        assert category.where(ws(), "session", "s1")["node"]["label"] == "wrap-up"
        assert category.where(ws(), "session", "s1-qf1-qf1").get("node") is None
    run(tmp_path, scenario, _forks(tmp_path))


def test_a_session_stands_in_only_for_its_own_origin(home, tmp_path):
    """The owner comes from sdef.quick_fork_of alone. Naming another session
    as caller reads that session's drafts as itself -- not a fork of it, so
    no delegation -- and a fork cannot touch a draft of a session that is
    not its origin."""
    async def scenario(call, mgr):
        s2 = (await call("/api/wrapup", {"session": "s2", "kind": "glossary",
                                         "payload": {"term": "a", "definition": "b"}}))["draft"]
        assert s2["session"] == "s2"
        s1 = (await call("/api/wrapup", {"session": "s1", "kind": "glossary",
                                         "payload": {"term": "c", "definition": "d"}}))["draft"]
        # A fork of s1 may not edit or withdraw s2's draft, nor s2's fork s1's.
        await call(f"/api/wrapup/{s2['id']}", {"session": "s1-qf1", "revision": 1,
                                               "payload": {"term": "a", "definition": "x"}}, status=403)
        await call(f"/api/wrapup/{s2['id']}/discard", {"session": "s1-qf1", "revision": 1}, status=403)
        await call(f"/api/wrapup/{s1['id']}/discard", {"session": "s2-qf1", "revision": 1}, status=403)
        # caller= names whose drafts to read only through that session's own
        # origin: s2 is not a fork, so it reads as s2 -- never as s1.
        assert (await call("/api/wrapup?session=s1-qf1&caller=s2"))["session"] == "s2"
        # Extra body fields do not pick the owner.
        d = (await call("/api/wrapup", {"session": "s2-qf1", "owner": "s1", "on_behalf_of": "s1",
                                        "kind": "glossary", "payload": {"term": "e", "definition": "f"}}))["draft"]
        assert d["session"] == "s2"
        # A fork whose origin has no record keeps its drafts itself.
        lost = (await call("/api/wrapup", {"session": "lost-qf1", "kind": "glossary",
                                           "payload": {"term": "g", "definition": "h"}}))["draft"]
        assert lost["session"] == "lost-qf1"
    run(tmp_path, scenario, _forks(tmp_path))


def test_sessions_that_are_not_forks_keep_their_own_drafts(home, tmp_path):
    async def scenario(call, mgr):
        d = (await call("/api/wrapup", {"session": "s2", "kind": "glossary",
                                        "payload": {"term": "a", "definition": "b"}}))["draft"]
        assert d["session"] == "s2" and d["author"] is None
        by_caller = await call("/api/wrapup?session=s2&caller=s2")
        assert by_caller["session"] == "s2" and "caller" not in by_caller
        assert [x["id"] for x in by_caller["drafts"]] == [d["id"]]
        assert (await call("/api/wrapup?session=s1"))["drafts"] == []
    run(tmp_path, scenario, _forks(tmp_path))


def test_a_fork_filing_for_an_ended_origin_keeps_its_card(home, tmp_path):
    """The origin's ended mark raises its card; a fork's draft does not mean
    the origin came back, so the mark stays (its own draft would clear it)."""
    async def scenario(call, mgr):
        await call("/api/wrapup", {"session": "s1", "kind": "glossary",
                                   "payload": {"term": "a", "definition": "b"}})
        mgr.exit("s1")
        assert (await call("/api/wrapup/rail"))["sessions"]["s1"]["ended_at"]
        await call("/api/wrapup", {"session": "s1-qf1", "kind": "glossary",
                                   "payload": {"term": "c", "definition": "d"}})
        row = (await call("/api/wrapup/rail"))["sessions"]["s1"]
        assert row["ended_at"] and row["unresolved"] == 2
    run(tmp_path, scenario, _forks(tmp_path))


def test_author_is_a_column_added_in_place_and_the_version_stays_2(tmp_path):
    """User decision on claunch-az237.3: ``author`` is added to an existing
    file without a version bump, so a claunch from before it still opens the
    store. Its rows (written without ``author``) read back with author None."""
    import sqlite3
    path = tmp_path / "w.sqlite3"
    db = sqlite3.connect(path)
    for stmt in W._SCHEMA:          # the version-2 file as it was before author
        db.execute(stmt)
    db.execute("PRAGMA user_version = 2")
    db.execute("INSERT INTO drafts (id, session, workspace, kind, payload, reason, created_at, updated_at) "
               "VALUES ('wd-old', 's1', 'alpha', 'glossary', '{\"term\": \"a\", \"definition\": \"b\"}', '', "
               "'2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')")
    db.commit()
    db.close()
    st = W.WrapupStore(path)
    assert st.get("wd-old")["author"] is None
    d = st.draft("s1", kind="glossary", payload={"term": "c", "definition": "d"}, workspace="alpha",
                 author="s1-qf1")
    assert d["author"] == "s1-qf1"
    assert st.draft("s1", kind="glossary", payload={"term": "e", "definition": "f"}, workspace="alpha",
                    author="s1")["author"] is None
    db = sqlite3.connect(path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == 2
    # A writer from before author (its INSERT names its columns) still works.
    db.execute("INSERT INTO drafts (id, session, workspace, kind, payload, reason, created_at, updated_at) "
               "VALUES ('wd-old2', 's1', 'alpha', 'glossary', '{}', '', 'x', 'x')")
    db.commit()
    db.close()
    W.WrapupStore(path)             # opening again adds nothing twice
    assert st.get("wd-old2")["author"] is None


def test_a_declared_header_is_not_read_as_the_person(tmp_path):
    """claunch-ra1vt.1: a draft filed with only X-Claunch-Actor was refused
    ("drafts are filed by a session") because the body was the only place
    the filer was read from."""
    async def scenario(call, mgr):
        g = (await call("/api/wrapup", {"kind": "glossary",
                                        "payload": {"term": "x", "definition": "y"}},
                        headers={"X-Claunch-Actor": "agent:s1"}))["draft"]
        assert g["session"] == "s1" and g["author"] is None
    run(tmp_path, scenario)


def test_a_quick_forks_draft_is_folded_onto_its_owner_even_with_a_header(tmp_path):
    """The owner fold (claunch-az237.3) is a value transform on whoever was
    judged: a quick-fork that declares itself in the header still files into
    the origin's pane, and the fork stays the record's ``author``."""
    sessions = [FakeSession("s1", str(tmp_path), issue="claunch-x1"),
                FakeSession("s1-qf", str(tmp_path), quick_fork_of="s1")]
    async def scenario(call, mgr):
        g = (await call("/api/wrapup", {"kind": "glossary", "session": "s1-qf",
                                        "payload": {"term": "x", "definition": "y"}},
                        headers={"X-Claunch-Actor": "agent:s1-qf"}))["draft"]
        assert g["session"] == "s1" and g["author"] == "s1-qf"
    run(tmp_path, scenario, sessions=sessions)
