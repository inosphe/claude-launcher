"""The decision timeline inside the daemon (claunch-al7b9.3).

What is pinned here:

* the page (/timeline/) and its assets are served; its data routes are under
  the dashboard's /api/ gate and refuse a request with no credential;
* the collectors start on the first /api/timeline/* request and stop after
  IDLE_STOP seconds with none -- a daemon nobody watches the timeline of does
  no timeline polling;
* the view and the command allow-list answer through the daemon app;
* the dashboard has the Timeline nav entry before Mesh and the #/timeline
  route that frames the page.
"""
from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path

from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.timeline import service as tl
from claude_launcher.timeline.ledger import Ledger

AUTH = {"Authorization": "Bearer sekrit"}
STATIC = Path(tl.__file__).resolve().parent.parent / "web" / "static"


class _StubClient:
    """Stands in for the loopback DaemonClient: every read answers empty."""

    def __init__(self) -> None:
        self.calls: list = []
        self.closed = 0
        self.answers: dict = {}

    async def get(self, path, **params):
        self.calls.append(("GET", path, params))
        return self.answers.get(path, {})

    async def post(self, path, body, *, headers=None):
        self.calls.append(("POST", path, headers))
        return {}

    async def close(self):
        self.closed += 1

    def acting_as(self, actor):
        from claude_launcher.timeline.client import ActingClient
        return ActingClient(self, actor)


def _app(tmp_path):
    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    app = build_app(mgr, "sekrit", started_at=time.monotonic())
    svc = app[tl.APP_KEY]
    svc.client = _StubClient()
    svc._ledger = Ledger(tmp_path / "ledger.sqlite3")
    return app, svc


async def _client(app):
    from aiohttp.test_utils import TestClient, TestServer

    client = TestClient(TestServer(app))
    await client.start_server()
    return client


def _decision(key="qa:q1", session="w1", state="open"):
    return {"key": key, "kind": "decision", "source": "qa", "session": session,
            "t": "2026-11-10T00:00:00Z", "state": state, "title": "질문",
            "payload": {"id": "q1"}}


def test_page_and_assets_are_served_and_the_api_is_gated(home, tmp_path):
    async def run():
        app, svc = _app(tmp_path)
        client = await _client(app)
        try:
            page = await client.get("/timeline/")
            assert page.status == 200
            html = await page.text()
            assert "../static/timeline/app.js" in html
            assert (await client.get("/timeline", allow_redirects=False)).status == 302
            js = await client.get("/static/timeline/app.js")
            assert js.status == 200
            # no credential: refused before any handler, so nothing started
            assert (await client.get("/api/timeline/view")).status == 401
            assert (await client.post("/api/timeline/cmd/qa.answer", json={})).status == 401
            assert not svc.running
        finally:
            await client.close()

    asyncio.run(run())


def test_view_answers_from_the_ledger_and_starts_the_collectors(home, tmp_path):
    async def run():
        app, svc = _app(tmp_path)
        svc.ledger.upsert_events([_decision()])
        client = await _client(app)
        try:
            resp = await client.get("/api/timeline/view?hours=48&focus=0", headers=AUTH)
            assert resp.status == 200
            view = await resp.json()
            assert [d["key"] for d in view["decisions"]] == ["qa:q1"]
            assert view["dashboard"] == "../"
            assert svc.running
            await asyncio.sleep(0.05)
            assert svc.client.calls, "the collectors read the daemon through the client"
            ev = await client.get("/api/timeline/event/qa:q1", headers=AUTH)
            assert (await ev.json())["payload"] == {"id": "q1"}
            assert (await client.get("/api/timeline/event/nope", headers=AUTH)).status == 404
        finally:
            await client.close()
        assert not svc.running, "app shutdown stops the collectors"

    asyncio.run(run())


def test_collectors_stop_after_the_idle_window(home, tmp_path, monkeypatch):
    monkeypatch.setattr(tl, "IDLE_STOP", 0.05)

    async def run():
        _, svc = _app(tmp_path)
        svc.touch()
        assert svc.running
        for _ in range(100):
            if not svc.running:
                break
            await asyncio.sleep(0.02)
        assert not svc.running
        assert svc.client.closed >= 1
        svc.touch()  # the next request starts them again
        assert svc.running
        await svc.shutdown()

    asyncio.run(run())


def test_command_allow_list_through_the_daemon(home, tmp_path):
    async def run():
        app, svc = _app(tmp_path)
        client = await _client(app)
        try:
            resp = await client.post("/api/timeline/cmd/session.kill", json={}, headers=AUTH)
            assert resp.status == 403
            resp = await client.post("/api/timeline/cmd/qa.answer", data="x", headers=AUTH)
            assert resp.status == 400
            # an answer to a decision the ledger does not hold is refused
            resp = await client.post("/api/timeline/cmd/qa.answer",
                                     json={"key": "qa:none", "answer": "a"}, headers=AUTH)
            assert resp.status in (404, 409)
            assert not [c for c in svc.client.calls if c[0] == "POST"]
        finally:
            await client.close()

    asyncio.run(run())


def test_a_command_declares_who_sent_it(home, tmp_path):
    """The daemon records the page's write as the user's, or as the actor the
    request to /api/timeline/cmd declared -- never as an anonymous shell."""
    async def run():
        app, svc = _app(tmp_path)
        svc.ledger.upsert_events([_decision("qa:q1"), _decision("qa:q2")])
        client = await _client(app)
        try:
            for key, extra, want in (("qa:q1", {}, "user"),
                                     ("qa:q2", {"X-Claunch-Actor": "agent:w9"}, "agent:w9")):
                svc.client.calls.clear()
                resp = await client.post("/api/timeline/cmd/qa.answer",
                                         json={"key": key, "text": "네"},
                                         headers={**AUTH, **extra})
                assert resp.status == 200, await resp.text()
                posts = [c for c in svc.client.calls if c[0] == "POST"]
                assert len(posts) == 1
                assert posts[0][2] == {"X-Claunch-Actor": want}
        finally:
            await client.close()

    asyncio.run(run())


def test_thread_read_pages_through_the_daemon(home, tmp_path):
    """The context around a thread item: the thread read as the user (the
    daemon moves no read position for that reader), ``after`` passed on so a
    thread past its first page can be read, anything else dropped."""
    async def run():
        app, svc = _app(tmp_path)
        client = await _client(app)
        try:
            for q, want in (("", None), ("?after=6100", "6100"), ("?after=x", None)):
                svc.client.calls.clear()
                resp = await client.get(f"/api/timeline/thread/th-abc{q}", headers=AUTH)
                assert resp.status == 200
                reads = [c for c in svc.client.calls if c[1] == "/api/threads/th-abc"]
                assert reads == [("GET", "/api/threads/th-abc", {"after": want})]
        finally:
            await client.close()

    asyncio.run(run())


def test_approval_requests_are_answered_on_the_dashboards_paths(home, tmp_path):
    """kill, spawn (and resume) and restart requests get their answers from the
    timeline (th-4c735a 2026-11-10): the daemon paths are the ones the
    dashboard's notice cards post to, the ledger must hold the request as
    open, and an answer the request does not offer is refused before any
    daemon call."""
    def req(key, source, session, **payload):
        return {"key": key, "kind": "decision", "source": source, "session": session,
                "t": "2026-11-10T00:00:00Z", "state": "open", "title": key,
                "payload": payload}

    async def run():
        app, svc = _app(tmp_path)
        svc.ledger.upsert_events([
            req("kill:k1", "kill", "w1", requester="lead"),
            req("spawn:s1", "spawn", "lead", kind="spawn", scope="child"),
            req("spawn:r1", "spawn", "lead", kind="resume"),
            req("restart:x1", "restart", "w2"),
        ])
        # the collectors start with the first request: the daemon lists these
        # as pending, or they would close them as no longer listed
        svc.client.answers.update({
            "/api/kill-requests": {"requests": [{"id": "k1", "status": "pending", "target": "w1"}]},
            "/api/spawn-requests": {"requests": [{"id": i, "status": "pending", "kind": k}
                                                 for i, k in (("s1", "spawn"), ("r1", "resume"))]},
            "/api/daemon/restart-request": {"request": {"id": "x1", "status": "pending"}},
        })
        client = await _client(app)

        async def send(name, key, decision):
            svc.client.calls.clear()
            resp = await client.post(f"/api/timeline/cmd/{name}",
                                     json={"key": key, "decision": decision}, headers=AUTH)
            return resp.status, [c[1] for c in svc.client.calls if c[0] == "POST"]

        try:
            assert await send("kill.answer", "kill:k1", "maybe") == (400, [])
            assert await send("spawn.answer", "spawn:s1", "spawn") == (400, [])
            assert await send("restart.answer", "restart:x1", "now") == (400, [])
            assert await send("kill.answer", "spawn:s1", "approve") == (404, [])
            assert await send("kill.answer", "kill:k1", "reject") == (200, ["/api/kill-requests/k1/reject"])
            # answered: the ledger holds it closed now, so a second press is refused
            assert await send("kill.answer", "kill:k1", "approve") == (409, [])
            assert await send("spawn.answer", "spawn:s1", "extend") == (200, ["/api/spawn-requests/s1/extend"])
            assert await send("spawn.answer", "spawn:r1", "spawn") == (200, ["/api/spawn-requests/r1/spawn"])
            # restart names no id on its path: refused unless this request holds the slot
            svc.client.answers["/api/daemon/restart-request"] = {"request": {"id": "x0", "status": "pending"}}
            assert await send("restart.answer", "restart:x1", "reject") == (409, [])
            svc.ledger.upsert_events([req("restart:x1", "restart", "w2")])  # reopen in case a pass closed it
            svc.client.answers["/api/daemon/restart-request"] = {"request": {"id": "x1", "status": "pending"}}
            assert await send("restart.answer", "restart:x1", "reject") == (200, ["/api/daemon/restart-request/reject"])
        finally:
            await client.close()

    asyncio.run(run())


def test_ledger_lives_in_the_daemon_dir(home):
    from claude_launcher.daemon import paths

    assert tl.ledger_path().parent == paths.daemon_dir() / "timeline"


def test_dashboard_nav_and_route():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    nav = re.findall(r'<a href="(#/[^"]*)" data-page="([^"]+)"', html)
    pages = [p for _, p in nav]
    assert ("#/timeline", "timeline") in nav
    assert pages.index("timeline") + 1 == pages.index("meshes"), "Timeline sits in Mesh's place"
    assert 'id="timeline-view"' in html
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert 'if (parts[0] === "timeline") return { page: "timeline" };' in js
    assert 'case "timeline": openTimelinePage(); break;' in js
    assert 'timeline: "timeline-view",' in js
    assert 'frame.src = "timeline/";' in js
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert 'body[data-page="timeline"] #notices { display: none; }' in css


def test_timeline_page_focus_and_time_scrollbar():
    """th-4c735a 2026-11-10: the entry focus is the first waiting decision in
    the shown range, and the time axis has a draggable scrollbar."""
    html = (STATIC / "timeline" / "index.html").read_text(encoding="utf-8")
    assert '<div id="hscroll"' in html and '<div id="hthumb">' in html
    js = (STATIC / "timeline" / "app.js").read_text(encoding="utf-8")
    assert "if (entry && !st.selected && !st.selectedLane) { if (!restoreCursor()) focusOnEntry(); }" in js
    # th-b8af04 2026-11-12: the cursor is reopened where the reader left it
    assert 'const CURSOR_KEY = "claunch.timeline.cursor";' in js
    assert "localStorage.setItem(CURSOR_KEY" in js
    assert "if (!restoreCursor()) focusOnEntry();" in js
    # th-4c735a 14:40: a refresh moves the window by the elapsed time only
    assert "st.t0 += d; st.t1 += d;" in js
    assert "w * 0.04; st.t0 = st.t1 - w;" not in js
    assert "open.findIndex((d) => Date.parse(d.t) >= from)" in js
    # th-4c735a 11:20: plain arrows walk every decision, Shift only the waiting ones
    assert "const list = openOnly ? st.layout.open : st.layout.decisions;" in js
    assert "moveCursor(1, e.shiftKey)" in js


def test_timeline_page_uses_the_gated_api_paths():
    js = (STATIC / "timeline" / "app.js").read_text(encoding="utf-8")
    assert 'const API = "../api/timeline/";' in js
    # every data call goes through API; none is relative to the page itself
    assert not re.search(r'(?:getJSON|fetch)\(\s*[`"\'](?:api|cmd)/', js)


def test_open_approval_requests_survive_the_focus_filter(tmp_path):
    """th-4c735a 2026-11-10: a kill request naming an exited session waited
    with no button because the default focus (watched sessions only) hid it.
    Open kill / spawn / restart requests stay on the line under focus; other
    decisions of a session the filter hides stay hidden, and an answered
    request is not kept."""
    from claude_launcher.timeline.projection import build_view

    led = Ledger(tmp_path / "ledger.sqlite3")
    led.put_ref("sessions", "gone", {"status": "exited", "category": "exited",
                                     "created_at": "2026-11-01T00:00:00Z",
                                     "exited_at": "2026-11-02T00:00:00Z"})
    old = "2026-11-02T00:00:00Z"
    led.upsert_events([
        {**_decision("kill:k1", "gone"), "source": "kill", "t": old},
        {**_decision("restart:r1", "gone"), "source": "restart", "t": old},
        {**_decision("kill:k2", "gone", state="closed"), "source": "kill"},
        {**_decision("qa:q9", "gone"), "t": old},
    ])
    view = build_view(led, 24, {}, {}, focus=True)
    keys = [d["key"] for d in view["decisions"]]
    assert keys == ["kill:k1", "restart:r1"]
    assert all(d["lane"] == "session:gone" for d in view["decisions"])
    assert view["hidden"]["open_by_category"] == {"exited": 1}
    assert {d["key"] for d in build_view(led, 24, {}, {}, focus=False)["decisions"]} >= {"kill:k1", "qa:q9"}


def test_requests_the_daemon_stopped_listing_are_closed(tmp_path):
    """The restart slot holds one request and empties once it is carried out;
    the collector closes every open request the daemon no longer lists, so no
    stale button is left to answer whichever request holds the slot now."""
    from claude_launcher.timeline.collect import Collector

    led = Ledger(tmp_path / "ledger.sqlite3")
    stub = _StubClient()
    stub.answers["/api/daemon/restart-request"] = {"request": {"id": "r1", "status": "pending",
                                                               "session": "lead"}}
    stub.answers["/api/kill-requests"] = {"requests": [{"id": "k1", "status": "pending",
                                                        "target": "w1", "session": "lead"}]}
    col = Collector(stub, led)
    asyncio.run(col.requests())
    assert led.event("restart:r1")["state"] == "open"
    stub.answers["/api/daemon/restart-request"] = {"request": {"id": "r2", "status": "pending"}}
    stub.answers["/api/kill-requests"] = {"requests": []}
    asyncio.run(col.requests())
    assert led.event("restart:r1")["state"] == "other"
    assert led.event("restart:r2")["state"] == "open"
    assert led.event("kill:k1")["state"] == "other"
    stub.answers["/api/daemon/restart-request"] = {"request": None}
    asyncio.run(col.requests())
    assert led.event("restart:r2")["state"] == "other"


def test_a_lagging_source_read_does_not_reopen_an_answered_decision(tmp_path):
    led = Ledger(tmp_path / "ledger.sqlite3")
    led.upsert_events([_decision("kill:k1")])
    led.log_command("kill.answer", "w1", "kill:k1", {}, True, {})
    led.upsert_events([{**_decision("kill:k1"), "body": "re-read before the answer landed"}])
    row = led.event("kill:k1")
    assert (row["state"], row["closer"]) == ("user", "타임라인에서 사용자가 응답")
    assert row["t_close"], "the close time is kept too"


def test_timeline_page_logs_in_again_instead_of_framing_the_dashboard():
    """th-4c735a 2026-11-10: after a daemon restart the login cookie is stale;
    the page re-mints it with the dashboard's stored token and never loads
    the dashboard inside its own frame."""
    js = (STATIC / "timeline" / "app.js").read_text(encoding="utf-8")
    assert 'localStorage.getItem(`claunch_token:${DASH_PATH}`)' in js
    assert 'fetch("../api/auth/session"' in js
    assert 'location.href = "../"' not in js
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "const TOKEN_KEY = `claunch_token:${BASE}`;" in app, "the key the page reads"


def test_a_resolved_gate_says_how_it_closed(tmp_path):
    """th-43d76f 2026-11-10: the gate registry writes 'resolved' for every gate
    that left the run's waiting list, so a question a deadline cancelled with
    no answer read as answered. The collector reads the node's journal."""
    from claude_launcher.timeline.collect import Collector, how_closed

    inst = "settle/closure-choice.call/ask-pose@351"
    left = {"event": "left", "instance": inst, "outcome": "cancelled", "why": "timeout"}
    assert how_closed([left]) == ("other", "기한 초과로 취소됨 (응답 없음)")
    assert how_closed([{"event": "ask_answered", "instance": inst, "decision": "pass",
                        "by": "s1-rev", "channel": "responder"}, left]) == ("other", "응답: pass (s1-rev)")
    assert how_closed([{"event": "selected", "instance": inst, "option": "skip", "by": "user"}])[0] == "user"
    assert how_closed([]) is None

    led = Ledger(tmp_path / "ledger.sqlite3")
    stub = _StubClient()
    stub.answers["/api/gates"] = {"gates": [{
        "key": "w1:r1:ask:ask2-x", "session": "w1", "kind": "ask", "cwd": "/w", "scope": "w1@main",
        "item": "ask2-x", "opened_at": 1794286466.0, "closed_at": 1794286743.0,
        "close_reason": "resolved", "card": {"instance": inst, "label": "settle/closure-choice/ask-pose"}}]}
    stub.answers["/api/cflow2/node"] = {"journal": [left, {**left, "instance": "other@1", "why": "x"}]}
    asyncio.run(Collector(stub, led).gates())
    row = led.event("gate:w1:r1:ask:ask2-x")
    assert (row["state"], row["closer"]) == ("other", "기한 초과로 취소됨 (응답 없음)")
    node_reads = [c for c in stub.calls if c[1] == "/api/cflow2/node"]
    assert node_reads == [("GET", "/api/cflow2/node",
                           {"cwd": "/w", "scope": "w1@main", "node": "settle/closure-choice.call/ask-pose"})]


def test_a_closed_decision_points_at_what_its_session_waits_on_now():
    js = (STATIC / "timeline" / "app.js").read_text(encoding="utf-8")
    assert "<dt>지금 대기</dt><dd>${waitingNow(d)}</dd>" in js
    assert 'e.target.closest("[data-goto]")' in js
    assert '"사용자 아닌 주체가 닫음"' not in js
    assert "사용자 아닌 주체" not in (STATIC / "timeline" / "index.html").read_text(encoding="utf-8")
    # a decision folded past the cap is unfolded before it is selected
    assert "if (!st.layout.decisions.some((x) => x.key === key)) {" in js


def _session(parent=None, **kw):
    from datetime import datetime, timedelta, timezone
    at = (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"status": "running", "category": "running", "created_at": at, "project": "p",
            "parent": parent, "last_activity_at": at, **kw}


def test_session_lanes_follow_the_spawn_tree_and_band_by_category(tmp_path):
    """The user's ask of 2026-11-12 (thread th-b8af04): the timeline was
    ordered by the work item (the beads issue tree). In ``group="session"`` a
    lane is the session itself -- even when it works on an issue -- the lanes
    of a band are ordered so a child session sits under the session that
    spawned it, and the band is the category node. A session with no category
    of its own takes the category of an issue it works on; one with neither
    sits in 미분류, which sorts after every categorized band."""
    from claude_launcher.timeline.projection import build_view

    led = Ledger(tmp_path / "ledger.sqlite3")
    led.put_ref("sessions", "lead", _session(None, issue="x-1"))
    led.put_ref("sessions", "w1", _session("lead", issue="x-2"))
    led.put_ref("sessions", "w2", _session("lead", issue="x-3"))
    led.put_ref("sessions", "solo", _session(None))
    led.put_ref("refs", "issues", {
        "x-1": {"id": "x-1", "title": "leader issue", "parent": None},
        "x-2": {"id": "x-2", "title": "worker issue", "parent": None},
        "x-3": {"id": "x-3", "title": "other worker issue", "parent": None},
    })
    led.put_ref("refs", "meshes", [])
    led.put_ref("refs", "categories", {
        "session:lead": {"label": "gates", "path": ["cflow-v2", "gates"]},
        "issue:x-2": {"label": "gates", "path": ["cflow-v2", "gates"]},
        "issue:x-3": {"label": "gates", "path": ["cflow-v2", "gates"]},
    })
    led.upsert_events([_decision("qa:q1", "w2")])

    view = build_view(led, 24, {}, {}, focus=False, group="session")
    bands = {b["name"]: b for b in view["bands"]}
    assert list(bands)[-1] == "미분류", "the catch-all band sorts last"
    gates = bands["cflow-v2 / gates"]["lanes"]
    ids = [l["id"] for l in gates]
    assert ids[0] == "session:lead", "the spawning session sits above its children"
    assert ids.index("session:w1") > ids.index("session:lead")
    assert ids.index("session:w2") > ids.index("session:lead")
    depth = {l["id"]: l["depth"] for l in gates}
    assert depth["session:lead"] == 0 and depth["session:w1"] == depth["session:w2"] == 1
    # a session that works on an issue is still its own lane
    assert "session:w1" in ids and all(not i.startswith("issue:") for i in ids)
    # w1 was banded by its issue's category; solo has neither and is 미분류
    assert [l["id"] for l in bands["미분류"]["lanes"]] == ["session:solo"]
    # the decision of w2 hangs on that session's lane
    assert [d["lane"] for d in view["decisions"]] == ["session:w2"]


def test_the_issue_tree_modes_keep_the_issue_lane(tmp_path):
    """``pm`` and ``cat`` are unchanged: the lane is the beads issue, not the
    session, so a caller that asks for the old view still gets it."""
    from claude_launcher.timeline.projection import build_view

    led = Ledger(tmp_path / "ledger.sqlite3")
    led.put_ref("sessions", "w1", _session(None, issue="x-2"))
    led.put_ref("refs", "issues", {"x-2": {"id": "x-2", "title": "worker issue", "parent": None}})
    led.put_ref("refs", "issue_sessions", {"x-2": ["w1"]})
    led.put_ref("refs", "meshes", [])
    led.upsert_events([_decision("qa:q1", "w1")])

    for group in ("pm", "cat"):
        view = build_view(led, 24, {}, {}, focus=False, group=group)
        assert [d["lane"] for d in view["decisions"]] == ["issue:x-2"], group
        assert [l["id"] for b in view["bands"] for l in b["lanes"]] == ["issue:x-2"]


def test_the_page_defaults_to_the_session_view():
    html = (STATIC / "timeline" / "index.html").read_text(encoding="utf-8")
    assert '<option value="session" selected>세션 위상 · 카테고리</option>' in html
    js = (STATIC / "timeline" / "app.js").read_text(encoding="utf-8")
    assert 'group: "session"' in js


def test_the_cursor_is_saved_and_the_keyboard_comes_back():
    """The user's asks of 2026-11-12 (thread th-b8af04): the cursor is saved
    where it was left, and an interaction leaves the keyboard on the timeline
    again -- arrow and o keys stopped reaching the page when a control kept
    focus. The session window is the exception."""
    js = (STATIC / "timeline" / "app.js").read_text(encoding="utf-8")
    # saved on every move of the cursor, not only on a click on the canvas
    for fn in ("function selectCursor()", "function moveCursor(", "function gotoDecision("):
        body = js[js.index(fn):]
        body = body[:body.index("\n}\n")]
        assert "saveCursor();" in body, fn
    assert js.count("saveCursor();") >= 4
    # the keyboard goes back to the canvas after a control, and not while a
    # session window is over the page
    assert "if (!force && st.win) return;" in js
    assert 'svg.setAttribute("tabindex", "0");' in js
    for hook in ('$("#group").onchange = (e) => { st.group = e.target.value; load(false).then(() => focusTimeline()); }',
                 'focusTimeline(true);  // a click on the canvas leaves focus on the page itself',
                 "focusTimeline(true);  // the window took the keyboard; give it back"):
        assert hook in js, hook
    # a text field the reader is typing in is never stolen from
    assert 'a.closest("textarea,#thread-text,#input-text,#reason")' in js
    # the cursor is drawn on the lane row as well as on the main line
    css = (STATIC / "timeline" / "style.css").read_text(encoding="utf-8")
    assert ".lane-sel .lane-id, .lane-sel .lane-text" in css
    assert ".cursor-halo" in css and ".sel-halo" in css
    assert 'const sel = st.selectedLane === l.id ? " lane-sel" : "";' in js


