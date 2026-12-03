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
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.timeline import projection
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


def test_view_shapes_answer_one_callers_fields(home, tmp_path):
    """claunch-5cijd.28: ``shape`` cuts the view to what the attention path
    reads -- ``waits`` (its list: open, unignored decisions and each session's
    status) and ``path`` (its picture) -- and no shape is the whole view."""
    async def run():
        app, svc = _app(tmp_path)
        open_ = {**_decision("qa:q1"), "body": "긴 본문" * 50,
                 "payload": {"id": "q1", "thread": "th-1", "big": "x" * 500}}
        # a closed decision and an event are in the view inside the range only
        recent = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 600))
        svc.ledger.upsert_events([open_, {**_decision("qa:q2", state="closed"), "t": recent},
                                  {"key": "e1", "kind": "respond", "source": "qa", "session": "w1",
                                   "t": recent, "title": "답", "body": "b" * 200}])
        client = await _client(app)
        try:
            q = "/api/timeline/view?hours=48&focus=0"
            whole = await (await client.get(q, headers=AUTH)).json()
            assert "bands" in whole and "shape" not in whole
            assert {d["key"] for d in whole["decisions"]} == {"qa:q1", "qa:q2"}

            waits = await (await client.get(q + "&shape=waits", headers=AUTH)).json()
            assert waits["shape"] == "waits"
            assert set(waits) == {"now", "from", "hours", "version", "shape", "decisions",
                                  "user_waits", "sessions"}
            [d] = waits["decisions"]
            assert d["key"] == "qa:q1" and "body" not in d
            assert set(d) == set(projection.DECISION_FIELDS) | {"payload"}
            assert d["payload"] == {"id": "q1", "thread": "th-1"}
            assert all(set(v) == {"status"} for v in waits["sessions"].values())

            path = await (await client.get(q + "&shape=path", headers=AUTH)).json()
            assert {d["key"] for d in path["decisions"]} == {"qa:q1", "qa:q2"}
            assert path["events"] and all(set(e) == {"session", "t"} for e in path["events"])
            assert "spans" in path and "bands" not in path
            assert all(set(v) == {"status", "issue", "task", "parent"} for v in path["sessions"].values())

            bad = await client.get(q + "&shape=nope", headers=AUTH)
            assert bad.status == 400 and (await bad.json())["shapes"] == ["path", "waits"]
        finally:
            await client.close()

    asyncio.run(run())


def test_the_waits_read_answers_what_the_view_does(home, tmp_path):
    """The ``waits`` shape is read without the range's events
    (``build_waits``); the open decisions it answers are the view's, through
    the same focus filter: a hidden session's decision is out, a daemon
    approval request stays whatever its session, an ignored one is marked,
    an old open decision is in whatever the range (claunch-5cijd.28)."""
    from datetime import datetime, timedelta, timezone

    led = Ledger(tmp_path / "ledger.sqlite3")
    now = datetime.now(timezone.utc)
    iso = lambda h: (now - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")
    led.put_ref("sessions", "w1", {"status": "running", "category": "running", "last_activity_at": iso(0.1)})
    led.put_ref("sessions", "idle", {"status": "running", "category": "running", "last_activity_at": iso(100)})
    led.put_ref("sessions", "gone", {"status": "exited", "category": "exited", "exited_at": iso(1)})
    led.upsert_events([
        {**_decision("qa:a"), "t": iso(0.2)},
        {**_decision("qa:old"), "t": iso(300)},
        {**_decision("qa:idle", session="idle"), "t": iso(0.3)},
        {**_decision("kill:g", session="gone"), "source": "kill", "t": iso(0.4)},
        {**_decision("qa:shut", state="closed"), "t": iso(0.5)},
        {**_decision("qa:ign"), "t": iso(0.6)},
        {"key": "e1", "kind": "respond", "source": "qa", "session": "w1", "t": iso(0.1), "title": "답"},
    ])
    led.set_ignored("qa:ign", True)
    for focus in (True, False):
        whole = projection.shape_view(projection.build_view(led, 1.0, {}, {}, focus, 24.0, "session"), "waits")
        light = projection.shape_view(projection.build_waits(led, 1.0, focus, 24.0), "waits")
        assert light["decisions"] == whole["decisions"]
        assert all(whole["sessions"].get(n) == v for n, v in light["sessions"].items())
        assert {d["session"] for d in light["decisions"]} <= set(light["sessions"])
    light = projection.build_waits(led, 1.0, True, 24.0)
    assert [(d["key"], d["ignored"]) for d in light["decisions"]] == [
        ("qa:old", False), ("qa:ign", True), ("kill:g", False), ("qa:a", False)]
    shaped = projection.shape_view(light, "waits")
    assert [d["key"] for d in shaped["decisions"]] == ["qa:old", "kill:g", "qa:a"]


def test_the_persons_unanswered_messages_are_waits_of_their_own(home, tmp_path):
    """claunch-5cijd.27: a person's thread message no agent has answered is a
    user wait -- in both views and both shapes whatever its time, through the
    same focus filter, kept out of ``decisions`` (nobody picks it), with the
    start of the message, not all of it. An answered one is there too while
    it was written in the range (SCOPE ADD), with the time of its answer."""
    from datetime import datetime, timedelta, timezone

    led = Ledger(tmp_path / "ledger.sqlite3")
    now = datetime.now(timezone.utc)
    iso = lambda h: (now - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")
    led.put_ref("sessions", "w1", {"status": "running", "category": "running", "last_activity_at": iso(0.1)})
    led.put_ref("sessions", "idle", {"status": "running", "category": "running", "last_activity_at": iso(100)})

    def umsg(key, state, session="w1", h=0.2, body="사용자 메시지"):
        return {"key": key, "kind": "user", "source": "thread", "session": session, "t": iso(h),
                "state": state, "title": "[T] 사용자", "body": body,
                "payload": {"thread": "th-1", "thread_title": "T", "seq": int(key.rsplit(":", 1)[1]),
                            "author": "user"}}

    led.upsert_events([
        umsg("umsg:th-1:1", "open", h=300, body="오래된 " + "가" * 300),
        {**umsg("umsg:th-1:2", "agent"), "t_close": iso(0.1)},
        umsg("umsg:th-1:5", "agent", h=2),
        umsg("umsg:th-1:3", "open"),
        umsg("umsg:th-1:4", "open", session="idle"),
        {**_decision("qa:a"), "t": iso(0.3)},
    ])
    for focus in (True, False):
        whole = projection.build_view(led, 1.0, {}, {}, focus, 24.0, "session")
        light = projection.build_waits(led, 1.0, focus, 24.0)
        assert [d["key"] for d in whole["decisions"]] == ["qa:a"], "a user wait is no decision"
        for shape in ("waits", "path"):
            assert projection.shape_view(whole, shape)["user_waits"] == whole["user_waits"]
        assert projection.shape_view(light, "waits")["user_waits"] == whole["user_waits"]
        assert {u["session"] for u in light["user_waits"]} <= set(light["sessions"])
    keys = lambda v: [u["key"] for u in v["user_waits"]]
    assert keys(projection.build_waits(led, 1.0, True, 24.0)) == ["umsg:th-1:1", "umsg:th-1:2", "umsg:th-1:3"]
    assert keys(projection.build_waits(led, 1.0, False, 24.0)) == ["umsg:th-1:1", "umsg:th-1:2", "umsg:th-1:3", "umsg:th-1:4"]
    # the answered one written before the range is left out; a wider range takes it
    assert keys(projection.build_waits(led, 3.0, True, 24.0)) == ["umsg:th-1:1", "umsg:th-1:5", "umsg:th-1:2", "umsg:th-1:3"]
    [old, done, cur] = projection.build_waits(led, 1.0, True, 24.0)["user_waits"]
    assert len(old["body"]) == projection.USER_WAIT_BODY + 1 and old["body"].endswith("…")
    assert (cur["thread"], cur["seq"], cur["session"], cur["body"], cur["answered"]) == ("th-1", 3, "w1", "사용자 메시지", None)
    assert (done["seq"], done["answered"]) == (2, iso(0.1))


def test_a_persons_message_waits_until_an_agent_writes_after_it(tmp_path):
    """claunch-5cijd.27, plan d27: the collector opens a person's message and
    closes it at the first agent message or ask written after it (any agent,
    reply_to or not); a closed thread closes what is left."""
    from datetime import datetime, timedelta, timezone

    from claude_launcher.timeline.collect import Collector

    now = datetime.now(timezone.utc)
    stamp = lambda m: (now - timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")
    led = Ledger(tmp_path / "ledger.sqlite3")
    stub = _StubClient()
    messages = [
        {"seq": 1, "kind": "message", "author": "user", "body": "질문 하나", "at": stamp(30), "data": None},
        {"seq": 2, "kind": "message", "author": "user", "body": "질문 둘", "at": stamp(25), "data": None},
        {"seq": 3, "kind": "ask", "author": "agent", "body": "확인", "at": stamp(20), "data": {}},
        {"seq": 4, "kind": "message", "author": "user", "body": "아직 답 없음", "at": stamp(10), "data": None},
    ]

    def run(status, updated):
        stub.answers["/api/threads/index"] = {"threads": [
            {"id": "th-1", "session": "w1", "title": "T", "status": status, "updated_at": updated}]}
        stub.answers["/api/threads/th-1"] = {
            "thread": {"id": "th-1", "session": "w1", "status": status}, "messages": messages}
        asyncio.run(Collector(stub, led).threads())

    run("open", stamp(10))
    for seq in (1, 2):
        row = led.event(f"umsg:th-1:{seq}")
        assert (row["kind"], row["state"], row["t_close"], row["closer"]) == (
            "user", "agent", stamp(20), "에이전트가 thread에 답함")
    assert led.event("umsg:th-1:4")["state"] == "open"
    # answered ones come back only since the range's start; open ones always
    assert [r["key"] for r in led.user_waits("9999")] == ["umsg:th-1:4"]
    assert [r["key"] for r in led.user_waits(stamp(60))] == ["umsg:th-1:1", "umsg:th-1:2", "umsg:th-1:4"]
    messages.append({"seq": 5, "kind": "message", "author": "agent", "body": "답", "at": stamp(5), "data": None})
    run("open", stamp(5))
    assert (led.event("umsg:th-1:4")["state"], led.event("umsg:th-1:4")["t_close"]) == ("agent", stamp(5))
    messages.append({"seq": 6, "kind": "message", "author": "user", "body": "마지막", "at": stamp(2), "data": None})
    run("closed", stamp(1))
    assert (led.event("umsg:th-1:6")["state"], led.event("umsg:th-1:6")["closer"]) == ("other", "thread 닫힘")
    assert led.user_waits("9999") == []


def test_thread_msgs_carry_every_writer_of_the_range(tmp_path):
    """claunch-5cijd.32: the collector keeps a guest session's message on the
    session that wrote it (gmsg, the owner in the payload), and it answers
    nobody; ``shape=path`` carries every thread message of the range -- the
    person's, an agent's report and question, a guest's -- with its writer."""
    from datetime import datetime, timedelta, timezone

    from claude_launcher.timeline.collect import Collector

    now = datetime.now(timezone.utc)
    stamp = lambda m: (now - timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")
    led = Ledger(tmp_path / "ledger.sqlite3")
    stub = _StubClient()
    messages = [
        {"seq": 1, "kind": "message", "author": "agent", "body": "오래된 보고", "at": stamp(200), "data": None},
        {"seq": 2, "kind": "message", "author": "user", "body": "사용자 질문", "at": stamp(30), "data": None},
        {"seq": 3, "kind": "message", "author": "guest", "guest": "w2", "body": "guest 의견 " + "가" * 100,
         "at": stamp(25), "data": None},
        {"seq": 4, "kind": "message", "author": "system", "body": "알림", "at": stamp(24), "data": None},
        {"seq": 5, "kind": "message", "author": "agent", "body": "에이전트 보고", "at": stamp(20), "data": None},
        {"seq": 6, "kind": "ask", "author": "agent", "body": "고르세요", "at": stamp(15), "data": {"type": "text"}},
    ]
    stub.answers["/api/threads/index"] = {"threads": [
        {"id": "th-1", "session": "w1", "title": "T", "status": "open", "updated_at": stamp(15)}]}
    stub.answers["/api/threads/th-1"] = {
        "thread": {"id": "th-1", "session": "w1", "status": "open"}, "messages": messages}
    asyncio.run(Collector(stub, led).threads())

    g = led.event("gmsg:th-1:3")
    assert (g["kind"], g["source"], g["session"]) == ("report", "thread", "w2")
    assert json.loads(g["payload"])["owner"] == "w1"
    assert led.event("thread:th-1:4") is None and led.event("gmsg:th-1:4") is None
    # the guest wrote after the person; only the agent's report answers her
    assert (led.event("umsg:th-1:2")["state"], led.event("umsg:th-1:2")["t_close"]) == ("agent", stamp(20))

    view = projection.build_view(led, 1.0, {}, {}, False, 24.0, "session")
    path = projection.shape_view(view, "path")
    msgs = path["thread_msgs"]
    assert [(m["key"], m["author"], m["session"], m.get("owner"), m.get("by")) for m in msgs] == [
        ("umsg:th-1:2", "user", "w1", None, None),
        ("gmsg:th-1:3", "guest", "w2", "w1", "w2"),
        ("tmsg:th-1:5", "agent", "w1", None, None),
        ("ask:th-1:6", "agent", "w1", None, None),
    ], "the range's four messages, the report before it and the notice left out; owner only on a guest's"
    assert path["thread_titles"] == {"th-1": "T"}, "a thread's title is said once"
    guest = msgs[1]
    assert len(guest["body"]) == projection.THREAD_MSG_BODY + 1 and guest["body"].startswith("guest 의견")
    assert msgs[3]["body"] == "고르세요"
    assert "thread_msgs" not in projection.shape_view(view, "waits")
    assert "thread_msgs" not in view, "the whole view the timeline page draws is unchanged"


def test_thread_author_split_matches_the_context_summary(tmp_path):
    """claunch-5cijd.32: the timeline collector and the context summary's
    thread events split a thread message's writer the same way -- the person,
    an agent, a guest session (named), and no event for a daemon notice."""
    from claude_launcher.daemon import ctxsum_events
    from claude_launcher.timeline.collect import thread_author

    msgs = [
        {"seq": 1, "kind": "message", "author": "user", "body": "a", "at": "2026-11-27T00:00:00Z"},
        {"seq": 2, "kind": "message", "author": "agent", "body": "b", "at": "2026-11-27T00:00:01Z"},
        {"seq": 3, "kind": "message", "author": "guest", "guest": "s9", "body": "c", "at": "2026-11-27T00:00:02Z"},
        {"seq": 4, "kind": "message", "author": "system", "body": "d", "at": "2026-11-27T00:00:03Z"},
        {"seq": 5, "kind": "dispatch", "author": "user", "body": "e", "at": "2026-11-27T00:00:04Z"},
    ]
    for m in msgs:
        m.update(thread="th-1", id=f"m-{m['seq']}")
    ctx = {e["ref"]: (e["author"], e["author_name"]) for e in ctxsum_events.thread_events(msgs)}
    as_ctx = {"user": ctxsum_events.USER, "agent": ctxsum_events.AGENT, "guest": ctxsum_events.SESSION}
    for m in msgs:
        who, by = thread_author(m)
        assert ctx.get(m["id"]) == ((as_ctx[who], by) if who else None), m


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


def test_stopping_collectors_stays_running_until_the_client_closes(home, tmp_path):
    """``running`` must not go false before the client is closed.

    ``stop_collectors`` only reports stopped once ``client.close()`` has run:
    a timeline request landing in between would otherwise start a new
    collector on a client the stop is about to close (claunch-lrq3r.1).
    """
    async def run():
        _, svc = _app(tmp_path)
        close = svc.client.close
        seen = {}

        async def slow_close():
            seen["running_mid_close"] = svc.running
            await asyncio.sleep(0)
            await close()

        svc.client.close = slow_close
        svc.touch()
        assert svc.running
        await svc.stop_collectors()
        assert seen["running_mid_close"] is True
        assert not svc.running
        assert svc.client.closed >= 1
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
            # Every answered command kicks the collectors for a read-your-writes
            # pass, and the request above restarted them: a pass that read the
            # slot as x0 closes restart:x1 whenever it lands, even after the
            # reopen below, and the answer is refused (409). Stop the
            # collectors (the task is cancelled and awaited) and wait for the
            # ledger's writer thread to finish what that pass already queued
            # (a cancel cannot recall a write handed to it), then put the slot
            # and the ledger back; the next request starts the collectors
            # again on the slot that holds x1.
            await svc.stop_collectors()
            await asyncio.get_running_loop().run_in_executor(svc.ledger.writer, lambda: None)
            svc.client.answers["/api/daemon/restart-request"] = {"request": {"id": "x1", "status": "pending"}}
            svc.ledger.upsert_events([req("restart:x1", "restart", "w2")])
            assert await send("restart.answer", "restart:x1", "reject") == (200, ["/api/daemon/restart-request/reject"])
        finally:
            await client.close()

    asyncio.run(run())


def test_adopt_requests_are_collected_without_a_deadline(tmp_path):
    """claunch-v5cav.2.1: the daemon's adopt requests reach the ledger as
    decisions on the target's lane. The gate has no timer, so the row has no
    deadline; ``moving`` (approved, reparent running) is still open; a request
    the daemon answered or stopped listing is closed."""
    from claude_launcher.timeline.collect import Collector
    from claude_launcher.timeline.projection import decision_words, ALWAYS_SHOWN

    led = Ledger(tmp_path / "ledger.sqlite3")
    stub = _StubClient()
    base = {"session": "lead", "target": "w1", "reason": "같은 이슈",
            "requested_at": "2026-11-25T10:00:00Z", "target_role": "worker",
            "target_parent": "old"}
    stub.answers["/api/adopt-requests"] = {"requests": [
        {**base, "id": "a1", "status": "pending"},
        {**base, "id": "a2", "status": "moving"},
        {**base, "id": "a3", "status": "rejected", "decided_by": "web",
         "decided_at": "2026-11-25T10:01:00Z"},
        {**base, "id": "a4", "status": "withdrawn", "decided_by": "lead"},
    ]}
    col = Collector(stub, led)
    asyncio.run(col.requests())
    a1 = led.event("adopt:a1")
    assert (a1["kind"], a1["source"], a1["session"], a1["state"]) == ("decision", "adopt", "w1", "open")
    payload = json.loads(a1["payload"])
    assert payload == {"requester": "lead", "status": "pending",
                       "target_role": "worker", "target_parent": "old"}
    assert "deadline" not in payload
    assert a1["body"] == "같은 이슈"
    assert led.event("adopt:a2")["state"] == "open"
    assert led.event("adopt:a3")["state"] == "user"
    assert led.event("adopt:a4")["state"] == "other"
    assert "adopt" in ALWAYS_SHOWN
    from datetime import datetime, timezone
    words = decision_words({**a1, "payload": payload}, datetime.now(timezone.utc))
    assert words["words"] == ["blocking"] and words["tier"] == 1
    # the daemon no longer lists a1: closed, not left with a live button
    stub.answers["/api/adopt-requests"] = {"requests": [{**base, "id": "a2", "status": "moving"}]}
    asyncio.run(col.requests())
    assert led.event("adopt:a1")["state"] == "other"
    assert led.event("adopt:a2")["state"] == "open"


def test_adopt_requests_are_answered_by_the_user_only(home, tmp_path):
    """claunch-v5cav.2.1: adopt.answer posts to the dashboard card's paths,
    refuses an answer the request does not offer or a request already
    closed, and is refused with 403 when the command declares an actor other
    than the user -- before any daemon call."""
    def req(key):
        return {"key": key, "kind": "decision", "source": "adopt", "session": "w1",
                "t": "2026-11-25T00:00:00Z", "state": "open", "title": key,
                "payload": {"requester": "lead", "status": "pending"}}

    async def run():
        app, svc = _app(tmp_path)
        svc.ledger.upsert_events([req("adopt:a1"), req("adopt:a2"), req("adopt:a3")])
        svc.client.answers["/api/adopt-requests"] = {"requests": [
            {"id": i, "status": "pending", "session": "lead", "target": "w1"}
            for i in ("a1", "a2", "a3")]}
        client = await _client(app)

        async def send(key, decision, actor=None):
            svc.client.calls.clear()
            headers = {**AUTH, **({"X-Claunch-Actor": actor} if actor else {})}
            resp = await client.post("/api/timeline/cmd/adopt.answer",
                                     json={"key": key, "decision": decision}, headers=headers)
            return resp.status, [c[1] for c in svc.client.calls if c[0] == "POST"]

        try:
            assert await send("adopt:a1", "extend") == (400, [])
            assert await send("kill:a1", "approve") == (404, [])
            for actor in ("agent:lead", "agent", "cflow", "daemon"):
                assert await send("adopt:a1", "approve", actor) == (403, []), actor
            assert svc.ledger.event("adopt:a1")["state"] == "open"
            assert await send("adopt:a1", "approve", "user") == (200, ["/api/adopt-requests/a1/approve"])
            assert await send("adopt:a1", "reject") == (409, [])
            assert await send("adopt:a2", "reject") == (200, ["/api/adopt-requests/a2/reject"])
        finally:
            await client.close()

    asyncio.run(run())


def test_the_timeline_page_offers_adopt_answers():
    js = (STATIC / "timeline" / "app.js").read_text(encoding="utf-8")
    assert 'if (d.source === "adopt") return [' in js
    assert 'adopt: "adopt 승인 요청"' in js
    assert 'd.source === "adopt" ? `요청: ${p.requester' in js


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
    assert "if (entry && !st.selected && !st.selectedLane && !st.selBacklog) {" in js
    # th-b8af04 2026-11-12: the cursor is reopened where the reader left it
    assert 'const CURSOR_KEY = "claunch.timeline.cursor";' in js
    assert "localStorage.setItem(CURSOR_KEY" in js
    assert "if (!restoreCursor()) focusOnEntry();" in js
    # th-4c735a 14:40: a refresh moves the window by the elapsed time only
    assert "st.t0 += d; st.t1 += d;" in js
    assert "w * 0.04; st.t0 = st.t1 - w;" not in js
    assert "open.findIndex((d) => Date.parse(d.t) >= from" in js
    # th-4c735a 11:20: plain arrows walk every decision, Shift only the waiting
    # ones. th-e526d4 2026-11-15: both walk the stops inside 「표시 기간」 plus
    # the one block before it, not the raw list of every waiting decision.
    assert "const stops = walkStops(openOnly);" in js
    assert "const list = openOnly ? st.layout.open : st.layout.decisions;" not in js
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


def test_a_request_written_in_the_same_millisecond_as_the_next_pass_is_still_closed(tmp_path):
    """claunch-v79fo: ``updated`` has millisecond resolution. When a pass's
    writes and the next pass's ``since`` fell in the same millisecond,
    ``close_missing`` (``updated < since``) left a request the daemon no
    longer listed open -- the test above failed intermittently under -n 4.
    A clock pinned to one value makes every stamp tie unless the ledger
    orders them itself."""
    from claude_launcher.timeline.collect import Collector

    led = Ledger(tmp_path / "ledger.sqlite3")
    led.clock = lambda: 1_796_000_000_000
    stub = _StubClient()
    stub.answers["/api/daemon/restart-request"] = {"request": {"id": "r1", "status": "pending"}}
    col = Collector(stub, led)
    asyncio.run(col.requests())
    # the stamp comes from the ledger's clock (SQLite's own 'now' cannot be pinned)
    assert led.event("restart:r1")["updated"].startswith("2026-11-30T00:53:20.")
    stub.answers["/api/daemon/restart-request"] = {"request": {"id": "r2", "status": "pending"}}
    asyncio.run(col.requests())
    assert led.event("restart:r1")["state"] == "other"
    assert led.event("restart:r2")["state"] == "open"
    stub.answers["/api/daemon/restart-request"] = {"request": None}
    asyncio.run(col.requests())
    assert led.event("restart:r2")["state"] == "other"


def test_ledger_stamps_order_writes_around_since(tmp_path):
    """claunch-v79fo / claunch-rcl3h: a row written before ``now()`` is
    strictly older than it and a row written after is not, on a clock that
    does not move and on one that steps back; a reopened ledger starts past
    the stamps its file already holds."""
    path = tmp_path / "ledger.sqlite3"
    led = Ledger(path)
    ticks = iter([5_000, 5_000, 4_000, 4_000, 4_000])
    led.clock = lambda: next(ticks)
    led.upsert_events([_decision("qa:a")])
    since = led.now()
    led.upsert_events([_decision("qa:b")])
    assert led.close_missing("qa", set(), "t", "gone", since) == 1
    assert led.event("qa:a")["state"] == "other"
    assert led.event("qa:b")["state"] == "open", "written after since: not in the read"
    last = led.event("qa:a")["updated"]
    led.close()
    again = Ledger(path)
    again.clock = lambda: 1_000
    assert again.now() > last
    again.close()


def test_a_failed_run_start_card_is_named_for_what_it_is(tmp_path):
    """claunch-jlr6m: the dashboard's start-failure card rides the same
    /api/flow-nudges list as a flow_nudge; the timeline row says which one."""
    from claude_launcher.timeline.collect import Collector

    led = Ledger(tmp_path / "ledger.sqlite3")
    stub = _StubClient()
    stub.answers["/api/flow-nudges"] = {"requests": [
        {"id": "n1", "session": "w1", "kind": "start-failure", "workflow": "improv-worker-v2",
         "message": "x.yaml:255: unknown precheck 'fork'", "status": "pending"},
        {"id": "n2", "session": "w2", "kind": "flow", "message": "pick one", "status": "pending"},
    ]}
    asyncio.run(Collector(stub, led).requests())
    assert led.event("nudge:n1")["title"] == "런 시작 실패 (improv-worker-v2)"
    assert "unknown precheck" in led.event("nudge:n1")["body"]
    assert led.event("nudge:n2")["title"] == "사람 응답 재촉 (flow_nudge)"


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


def test_lanes_carry_their_spawn_parent_and_category_path(tmp_path):
    """The page's tier walk (user, th-352803 2026-11-16) measures a distance
    between lanes: the spawn path plus the category path. Both are sent per
    lane because the page cannot derive them -- ``parent`` is the ordering
    parent and only exists inside one band, and the band name is the joined
    path string. A child filed under a different category than the session
    that spawned it therefore still reports that session as ``spawn_parent``;
    that crossing is exactly the jump the band-only order could not fix."""
    from claude_launcher.timeline.projection import build_view

    led = Ledger(tmp_path / "ledger.sqlite3")
    led.put_ref("sessions", "lead", _session(None, issue="x-1"))
    led.put_ref("sessions", "kid", _session("lead", issue="x-2"))
    led.put_ref("sessions", "solo", _session(None))
    led.put_ref("refs", "issues", {
        "x-1": {"id": "x-1", "title": "leader issue", "parent": None},
        "x-2": {"id": "x-2", "title": "worker issue", "parent": None},
    })
    led.put_ref("refs", "meshes", [])
    led.put_ref("refs", "categories", {
        "issue:x-1": {"label": "gates", "path": ["cflow-v2", "gates"]},
        "issue:x-2": {"label": "web", "path": ["dashboard", "web"]},
    })
    led.upsert_events([_decision("qa:q1", "kid")])

    view = build_view(led, 24, {}, {}, focus=False, group="session")
    lanes = {l["id"]: l for b in view["bands"] for l in b["lanes"]}
    assert lanes["session:lead"]["category_path"] == ["cflow-v2", "gates"]
    assert lanes["session:kid"]["category_path"] == ["dashboard", "web"]
    assert lanes["session:solo"]["category_path"] == [], "미분류 has no path"
    assert lanes["session:kid"]["spawn_parent"] == "session:lead", (
        "the spawn parent survives the band boundary")
    assert lanes["session:kid"]["parent"] is None, (
        "the ordering parent is still only the in-band one")
    assert lanes["session:lead"]["spawn_parent"] is None
    # the walk reads the row order off the bands; a lane's own band is unchanged
    assert [b["name"] for b in view["bands"]][-1] == "미분류"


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
    # saved on every move of the cursor, not only on a click on the canvas.
    # The arrow walk and the backlog block both land in selectStop (th-e526d4),
    # so that is where a move saves -- unless a filter moved the cursor.
    for fn in ("function selectCursor()", "function selectStop(", "function gotoDecision("):
        body = js[js.index(fn):]
        body = body[:body.index("\n}\n")]
        assert "saveCursor();" in body, fn
    assert js.count("saveCursor();") >= 4
    # the keyboard goes back to the canvas after a control, and not while a
    # session window is over the page
    assert "if (!force && st.win) return;" in js
    assert 'svg.setAttribute("tabindex", "0");' in js
    for hook in ('$("#group").onchange = (e) => { st.group = e.target.value; load(false, "filter").then(() => focusTimeline()); }',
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




# -- leader landing queue + test window (claunch-mlarx) ----------------------

def _freeze_view_clock(monkeypatch, iso="2026-11-12T12:00:00+00:00"):
    """Pin the clock ``build_view`` reads so the fixed 2026-11-12 events stay
    inside its 24-hour view on any day the suite runs (claunch-jih5f.1.1)."""
    from datetime import datetime as _dt
    from claude_launcher.timeline import projection

    class _Frozen(_dt):
        @classmethod
        def now(cls, tz=None):
            at = _dt.fromisoformat(iso)
            return at.astimezone(tz) if tz else at.replace(tzinfo=None)

    monkeypatch.setattr(projection, "datetime", _Frozen)


def _landing_run(**kw):
    return {"run": "r-lead", "session": "s29", "scope": "s29@main", "cwd": "/w",
            "workflow": "improv-leader-v2", "status": "running", **kw}


def test_the_landing_queue_is_collected_as_status_transitions(tmp_path, monkeypatch):
    """The user's ask of 2026-11-12: a leader's landing queue (요청 → 대기 →
    큐 → 완료/거절) on the timeline. The queue's records say what waits now;
    only the run journal says when each record entered each status, so the
    collector reads the journal and keeps one mark per transition -- two
    transitions in one second are still two marks."""
    from claude_launcher.timeline.collect import Collector
    from claude_launcher.timeline.projection import build_view

    _freeze_view_clock(monkeypatch)
    led = Ledger(tmp_path / "ledger.sqlite3")
    led.put_ref("refs", "meshes", [{"name": "m", "members": [
        {"session": "s29", "role": "leader"}, {"session": "w1", "role": "worker"}]}])
    stub = _StubClient()
    stub.answers["/api/cflow2/runs"] = {"runs": [
        _landing_run(),
        {"run": "r-w", "session": "w1", "scope": "w1@main", "cwd": "/w",
         "workflow": "improv-worker-v2", "status": "running"}]}
    journal = [
        {"ts": "2026-11-12T11:00:00+00:00", "event": "collection_pushed", "collection": "landing",
         "at": 1794481200.123456, "by": "s7203", "principal": "child", "key": "claunch-a",
         "item": {"issue": "claunch-a", "branch": "w-a", "status": "requested",
                  "pr_number": 7, "note": "r1"}},
        {"ts": "2026-11-12T11:01:00+00:00", "event": "collection_set", "collection": "landing",
         "at": 1794481260.5, "by": "s29", "principal": "driver", "key": "claunch-a",
         "fields": {"status": "waiting"}},
        # a batch moves two issues in the same second: two marks, not one
        {"ts": "2026-11-12T11:02:00+00:00", "event": "collection_set", "collection": "landing",
         "at": 1794481320.111, "by": "s29", "principal": "driver", "key": "claunch-b",
         "fields": {"status": "waiting"}},
        {"ts": "2026-11-12T11:02:00+00:00", "event": "collection_set", "collection": "landing",
         "at": 1794481320.999, "by": "daemon", "principal": "daemon", "key": "claunch-b",
         "fields": {"status": "landed"}},
    ]
    stub.answers["/api/cflow2/run"] = {
        "collections": {"landing": {"kind": "queue", "items": [
            {"issue": "claunch-a", "branch": "w-a", "status": "landed", "since": 1794481000.0}]}},
        "journal": journal}
    asyncio.run(Collector(stub, led).landing())

    rows = [dict(r) for r in led.db.execute("SELECT key,session,title,payload FROM events ORDER BY t,key")]
    assert len(rows) == 4, "one mark per transition, and the same-second pair kept apart: " \
                           + str([r["key"] for r in rows])
    assert {r["session"] for r in rows} == {"s29"}, "a mark sits on the leader's lane"
    assert any("착지 waiting" in r["title"] for r in rows), \
        "a collection_set's status is the mark's title"
    # the journal tail is read for the leader only, never for the worker's run
    reads = [c for c in stub.calls if c[1] == "/api/cflow2/run"]
    assert reads == [("GET", "/api/cflow2/run", {"cwd": "/w", "scope": "s29@main"})]
    # The journal tail slides: a later read that sees the same events in a
    # different order must key them identically, or every cycle duplicates them.
    first = {r["key"] for r in rows}
    stub.answers["/api/cflow2/run"] = {"collections": {"landing": {"items": []}},
                                       "journal": list(reversed(journal))}
    asyncio.run(Collector(stub, led).landing())
    again = {r[0] for r in led.db.execute("SELECT key FROM events")}
    assert again == first, f"re-reading the same journal must not re-key: {again ^ first}"

    view = build_view(led, 24, {}, {}, focus=False)
    assert [e["lane"] for e in view["landings"]] == ["session:s29"] * 4
    assert view["leaders"] == ["s29"]
    assert not [e for e in view["events"] if e["kind"] == "landing"], \
        "a landing mark is drawn once: it is not also a report event"


def test_a_landing_record_with_no_journal_trace_still_gets_one_mark(tmp_path):
    """The journal tail is bounded (200 events); a record whose only trace is
    its current status is still drawn, at its ``since``."""
    from claude_launcher.timeline.collect import Collector

    led = Ledger(tmp_path / "ledger.sqlite3")
    led.put_ref("refs", "meshes", [{"name": "m", "members": [{"session": "s29", "role": "leader"}]}])
    stub = _StubClient()
    stub.answers["/api/cflow2/runs"] = {"runs": [_landing_run()]}
    stub.answers["/api/cflow2/run"] = {
        "collections": {"landing": {"items": [
            {"issue": "claunch-z", "status": "waiting", "since": 1794481000.0, "branch": "b-z"}]}},
        "journal": []}
    asyncio.run(Collector(stub, led).landing())
    row = led.event("land:r-lead:claunch-z:waiting:2026-11-12T10:56:40Z:cur")
    assert row is not None, "the record's own status is still a mark"
    assert row["session"] == "s29"


def test_the_test_window_is_collected_as_wait_and_hold_spans(tmp_path, monkeypatch):
    """The user's ask of 2026-11-12: every session's test-run waiting window,
    leader-role included. One run yields two intervals -- the wait
    (requested -> acquired) and the hold (acquired -> ended) -- and an
    interval still going has no close time."""
    from claude_launcher.timeline.collect import Collector
    from claude_launcher.timeline.projection import build_view

    _freeze_view_clock(monkeypatch)
    led = Ledger(tmp_path / "ledger.sqlite3")
    stub = _StubClient()
    stub.answers["/api/window"] = {
        "holders": [{"grant_id": "g-live", "cls": "sweep", "session": None,
                     "requested_by": "s29", "requested_at": "2026-11-12T11:00:00+00:00",
                     "acquired_at": "2026-11-12T11:05:00+00:00", "label": "sweep.py run"}],
        "queue": [{"grant_id": "g-wait", "cls": "targeted", "session": "w9",
                   "enqueued_at": "2026-11-12T11:06:00+00:00",
                   "label": "changed_tests.py sampling"}]}
    stub.answers["/api/window/history"] = {"entries": [
        {"grant_id": "g-done", "cls": "targeted", "session": "w1",
         "requested_at": "2026-11-12T10:00:00+00:00", "acquired_at": "2026-11-12T10:02:00+00:00",
         "ended_at": "2026-11-12T10:04:00+00:00", "held_seconds": 120.0,
         "label": "pytest tests/test_x.py", "workers": 2, "end": "released",
         "result": {"outcome": "passed"}},
        {"grant_id": "g-gaveup", "cls": "targeted", "session": "w2",
         "requested_at": "2026-11-12T10:10:00+00:00", "acquired_at": None,
         "ended_at": "2026-11-12T10:12:00+00:00", "end": "timeout", "label": "pytest"},
        # claunch-d4klf.1: a reaped wait is not a give-up.
        {"grant_id": "g-reaped", "cls": "targeted", "session": "w3",
         "requested_at": "2026-11-12T10:20:00+00:00", "acquired_at": None,
         "ended_at": "2026-11-12T10:22:00+00:00", "end": "reaped", "label": "pytest"}]}
    asyncio.run(Collector(stub, led).window())

    def ev(key):
        return led.event(key)

    assert (ev("win:g-done:wait")["t"], ev("win:g-done:wait")["t_close"]) == \
        ("2026-11-12T10:00:00Z", "2026-11-12T10:02:00Z")
    assert (ev("win:g-done:hold")["t"], ev("win:g-done:hold")["t_close"]) == \
        ("2026-11-12T10:02:00Z", "2026-11-12T10:04:00Z")
    assert ev("win:g-done:hold")["session"] == "w1"
    # a run still holding has no end: the page draws it up to "now"
    assert ev("win:g-live:hold")["t_close"] is None
    assert ev("win:g-live:hold")["session"] == "s29", \
        "a sweep names no session; it is attributed to the session that asked for it"
    assert ev("win:g-wait:wait")["t_close"] is None, "a queued request is still waiting"
    assert ev("win:g-wait:wait")["session"] == "w9"
    assert ev("win:g-gaveup:wait")["t_close"] == "2026-11-12T10:12:00Z"

    # claunch-d4klf.1: only a ceiling hit is drawn as a give-up. Before this,
    # every grant-less row carried `gave_up` and the page painted it red and
    # said 「포기」 -- 31 of 33 rows in a measured day were mislabelled.
    #
    # These are per-row assertions, not a sum: the page draws every class on
    # one canvas, so its `gave_up` total is the UNFILTERED
    # `no_grant_ends["timeout"]`, while `window history --class targeted`
    # reports `gave_up_waiting` for one class. A sum could pass by accident.
    gaveup = ev("win:g-gaveup:wait")
    reaped = ev("win:g-reaped:wait")
    assert gaveup["title"].endswith("포기"), "a timeout did run into the ceiling"
    assert json.loads(gaveup["payload"])["gave_up"] is True
    assert reaped["title"].endswith("회수됨"), \
        "a reaped wait is drawn with its own reason, not as a give-up"
    assert not json.loads(reaped["payload"]).get("gave_up")
    # The raw reason stays in the payload; only the title is translated.
    assert json.loads(reaped["payload"])["end"] == "reaped"
    assert json.loads(gaveup["payload"])["end"] == "timeout"
    # `grantless` is what tells the page this `end` is a WAIT reason
    # (claunch-d4klf.1 review). A grant-acquired wait carries `end` too --
    # the hold's end, `released` for almost all of them -- so without this
    # flag the page painted raw English on nearly every row it reads. No
    # count is pinned here: the ledger moves.
    assert json.loads(reaped["payload"])["grantless"] is True
    assert json.loads(gaveup["payload"])["grantless"] is True
    # The grant-acquired row must NOT carry it: its `end` is the hold's.
    assert "grantless" not in json.loads(ev("win:g-done:wait")["payload"])

    view = build_view(led, 24, {}, {}, focus=False)
    by = {s["key"]: s for s in view["spans"]}
    assert by["win:g-done:wait"]["payload"]["phase"] == "wait"
    assert by["win:g-done:hold"]["payload"]["phase"] == "hold"
    assert by["win:g-done:hold"]["payload"]["result"] == "passed"
    assert by["win:g-live:hold"]["state"] == "open"
    assert not [e for e in view["events"] if e["kind"] == "span"]


def test_the_page_draws_the_landing_queue_and_the_window():
    """Both marks are on the canvas and both can be switched off: the person
    asked for them, and a lane that has both plus reports must stay readable."""
    js = (STATIC / "timeline" / "app.js").read_text(encoding="utf-8")
    html = (STATIC / "timeline" / "index.html").read_text(encoding="utf-8")
    css = (STATIC / "timeline" / "style.css").read_text(encoding="utf-8")
    assert 'id="ov-window"' in html and 'id="ov-landing"' in html
    assert "for (const k of [\"project\", \"mesh\", \"reports\", \"window\", \"landing\"])" in js
    for needle in ("st.ov.window", "v.spans", "st.ov.landing", "v.landings",
                   "spanBand(", "landingMark(", "LANDING_LABEL", "leader"):
        assert needle in js, needle
    assert ".span-wait" in css and ".span-hold" in css and ".landing-mark" in css
    assert "g-land" in html and "g-span" in html
    # the session detail feed reads every kind of that session's events, so
    # the two sources need a label there too (otherwise the raw key shows)
    assert 'landing: "착지 큐"' in js and 'window: "테스트 창"' in js
    # a lane kept only by a mark is still drawn
    assert "for (const e of v.landings || []) keep.add(e.lane);" in js


def test_the_span_tooltip_reads_a_duration_not_a_pixel_width():
    """A band's width is a drawing length: 5 minutes at a 24-hour zoom is
    4px, and the tooltip said "0분" for it. tests/timeline_spanms.test.mjs
    runs the page's own spanMs and fmtDur against that, lifted from app.js
    (a classic script that touches the DOM at load, so it cannot be
    imported here). claunch-mlarx review pointed at the pixel width."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    result = subprocess.run(
        [node, "--test", str(Path(__file__).with_name("timeline_spanms.test.mjs"))],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_grant_less_wait_is_drawn_with_its_reason():
    """The reason a wait ended must reach the page, not just the ledger
    (claunch-d4klf.1). The first attempt put it in the span's `title`, which
    no render path reads, so a reaped row stopped being painted as a give-up
    and started looking like an ordinary wait.

    tests/timeline_spanlabel.test.mjs lifts spanBand out of app.js and asserts
    the markup it returns -- a `payload` assertion cannot catch this. Wired
    here so it runs in the normal suite rather than only when invoked by
    hand.

    Both files run here: the reviewer's second pass found two more defects
    that the spanBand-only test could not see -- a hold band's reason leaking
    into the hover, and the card body losing its pytest command -- so
    timeline_markbody.test.mjs covers the card's body expression."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    tests = Path(__file__).parent
    result = subprocess.run(
        [node, "--test",
         str(tests / "timeline_spanlabel.test.mjs"),
         str(tests / "timeline_markbody.test.mjs")],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_gutter_row_is_built_so_the_canvas_draws_lanes():
    """render() throws on its first lane if the row builder breaks, and then
    the canvas draws no lanes at all. When the duplicate `lane-leader` badge
    was deleted the `tx` its title line reads went with it, and the page went
    blank while every test stayed green (claunch-mlarx review, s6535-rev).

    tests/timeline_lanerow.test.mjs runs the page's own laneRowHtml, lifted
    from app.js. The browser harness that catches this end to end
    (tests/web/timelinecursor_browser.cjs) is in BROWSER_CHECKS, which
    test_browser_harness skips when it finds no Playwright install and which
    carries the `browser` marker every targeted run deselects -- so without
    this test the regression is invisible to the targeted gate.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    result = subprocess.run(
        [node, "--test", str(Path(__file__).with_name("timeline_lanerow.test.mjs"))],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_walk_stays_inside_the_displayed_range():
    """「표시 기간」 is a filter, not only a way to look further back (user,
    th-e526d4 2026-11-15: 「구간에서 필터링 했으면 화살표를 왼쪽으로 해도
    이동하지 않도록」). The walk's stops are the range's decisions plus one
    block for everything before it, and it ends at both ends instead of
    wrapping.

    tests/timeline_walk.test.mjs lifts the walk out of app.js and runs it
    against a fake page state. The browser harness measures the same rules end
    to end (tests/web/timelinecursor_browser.cjs) but carries the `browser`
    marker every targeted run deselects; this runs in the targeted gate.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    result = subprocess.run(
        [node, "--test", str(Path(__file__).with_name("timeline_walk.test.mjs"))],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_an_automatic_move_stops_at_the_ranges_own_from():
    """The floor under revealSelected is the range's `from` itself, with no
    margin (s6535-rev, peer review of claunch-ue1q6.3, 2026-11-15). An earlier
    draft kept a tenth of the view left of `from` so the shaded strip stayed
    on screen, and the browser harness pinned that margin -- so the page moved
    outside the filter the person had set and the test agreed with it. The
    strip belongs to hand panning, which is not limited.

    The glide itself needs requestAnimationFrame and a laid-out canvas, so the
    end-to-end rule is measured by tests/web/timelinecursor_browser.cjs. That
    harness is in BROWSER_CHECKS, whose test_browser_harness carries the
    `browser` marker every targeted run deselects; this source pin keeps the
    rule in the gate that runs without it.
    """
    src = (STATIC / "timeline" / "app.js").read_text(encoding="utf-8")
    assert "function rangeFloor() { return Date.parse(st.view.from); }" in src
    assert "RANGE_FLOOR" not in src


def test_an_ignored_decision_leaves_the_waiting_walk_only(tmp_path):
    """th-e526d4: 「무시하고 싶은 '결정'도 쉬프트+화살표에 선택되지 않도록
    ignore 버튼」. Ignoring is a view preference: the decision keeps its state,
    stays on the canvas and in ←/→, and leaves the waiting walk. Nothing is
    sent to the daemon, and the ledger keeps the mark so a reload and a second
    tab agree."""
    from claude_launcher.timeline import commands
    from claude_launcher.timeline.projection import build_view

    led = Ledger(tmp_path / "ledger.sqlite3")
    led.put_ref("sessions", "w1", {"status": "running", "category": "running"})
    led.upsert_events([_decision("qa:q1"), _decision("qa:q2")])

    res = asyncio.run(commands.run(None, led, "decision.ignore", {"key": "qa:q1"}))
    assert res["ok"] and res["daemon_path"] is None, "a local command names no daemon path"
    assert led.ignored_keys() == {"qa:q1"}
    assert led.event("qa:q1")["state"] == "open", "ignoring does not answer the decision"

    by = {d["key"]: d for d in build_view(led, 24, {}, {}, focus=False)["decisions"]}
    assert by["qa:q1"]["ignored"] is True
    assert by["qa:q2"]["ignored"] is False

    asyncio.run(commands.run(None, led, "decision.ignore", {"key": "qa:q1", "ignored": False}))
    assert led.ignored_keys() == set()
    assert {d["key"]: d for d in build_view(led, 24, {}, {}, focus=False)["decisions"]}["qa:q1"]["ignored"] is False

    with pytest.raises(commands.CommandError):
        asyncio.run(commands.run(None, led, "decision.ignore", {"key": "qa:nope"}))
    with pytest.raises(commands.CommandError):
        asyncio.run(commands.run(None, led, "decision.ignore", {"key": ""}))


def test_a_thread_the_person_read_closes_its_decision(tmp_path):
    """th-e526d4: the dashboard's thread panel is where the person reads a
    thread, and the timeline follows at once. The collector closes the report
    at or below the thread's user read position with the moment a read first
    reached it; a read position short of it leaves the decision waiting."""
    from datetime import datetime, timedelta, timezone

    from claude_launcher.timeline.collect import Collector

    now = datetime.now(timezone.utc)
    up = (now - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    read_at = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    led = Ledger(tmp_path / "ledger.sqlite3")
    stub = _StubClient()
    messages = [
        {"seq": 1, "kind": "message", "author": "agent", "body": "첫 보고", "at": up, "data": None},
        {"seq": 2, "kind": "message", "author": "agent", "body": "둘째 보고", "at": up, "data": None},
    ]

    def answer(user_read, at=None, reads=None):
        stub.answers["/api/threads/index"] = {"threads": [
            {"id": "th-1", "session": "w1", "title": "T", "status": "open", "updated_at": up}]}
        stub.answers["/api/threads/th-1"] = {
            "thread": {"id": "th-1", "session": "w1", "status": "open", "user_read": user_read,
                       "user_read_at": at, "user_reads": reads or []},
            "messages": messages}
        asyncio.run(Collector(stub, led).threads())

    answer(0)
    assert led.event("tmsg:th-1:2")["state"] == "open"
    # the person read the first message only: the report on the second still waits
    answer(1, read_at, [{"seq": 1, "at": read_at}])
    assert led.event("tmsg:th-1:2")["state"] == "open"
    answer(2, read_at, [{"seq": 2, "at": read_at}])
    row = led.event("tmsg:th-1:2")
    assert (row["state"], row["closer"], row["t_close"]) == ("user", "사용자가 thread를 읽음", read_at)
    # a later read moves user_read_at; the report keeps the read that covered
    # it (claunch-ue1q6.3.1)
    later = (now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    answer(3, later, [{"seq": 2, "at": read_at}, {"seq": 3, "at": later}])
    row = led.event("tmsg:th-1:2")
    assert row["t_close"] == read_at, f"the close stayed at the read that covered it: {row['t_close']}"
    # a later cycle that no longer carries the read position does not reopen it
    answer(0)
    assert led.event("tmsg:th-1:2")["state"] == "user"


def test_a_report_written_after_a_read_closes_at_the_read_that_reached_it(tmp_path):
    """The rework a reviewer measured on claunch-ue1q6.3.1: with one first-read
    time, a report written AFTER the first read closed at that earlier time --
    its ``t_close`` came out before the message existed. The read log closes
    each report at the first read that reached its own position: read (08:04)
    -> new report (08:14) -> read again (08:32) leaves the new report closed at
    08:32 and the older one at 08:04."""
    from datetime import datetime, timedelta, timezone

    from claude_launcher.timeline.collect import Collector

    now = datetime.now(timezone.utc)

    def stamp(minutes):
        return (now - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")

    first_read, report_at, second_read = stamp(28), stamp(18), stamp(3)
    led = Ledger(tmp_path / "ledger.sqlite3")
    stub = _StubClient()
    messages = [
        {"seq": 1, "kind": "message", "author": "agent", "body": "첫 보고", "at": stamp(31), "data": None},
    ]

    def pass_at(updated, user_read, reads, extra=None):
        shown = messages + ([extra] if extra else [])
        stub.answers["/api/threads/index"] = {"threads": [
            {"id": "th-1", "session": "w1", "title": "T", "status": "open", "updated_at": updated}]}
        stub.answers["/api/threads/th-1"] = {
            "thread": {"id": "th-1", "session": "w1", "status": "open", "user_read": user_read,
                       "user_read_at": reads[-1]["at"] if reads else None, "user_reads": reads},
            "messages": shown}
        asyncio.run(Collector(stub, led).threads())

    # the person reads the thread, then an agent writes a second report
    pass_at(stamp(31), 1, [{"seq": 1, "at": first_read}])
    assert led.event("tmsg:th-1:1")["t_close"] == first_read
    second = {"seq": 2, "kind": "message", "author": "agent", "body": "둘째 보고", "at": report_at,
              "data": None}
    pass_at(report_at, 1, [{"seq": 1, "at": first_read}], second)
    assert led.event("tmsg:th-1:2")["state"] == "open", "the new report is not read yet"
    # reading again reaches it; it closes at THAT read, after it was written
    pass_at(second_read, 2, [{"seq": 1, "at": first_read}, {"seq": 2, "at": second_read}], second)
    row = led.event("tmsg:th-1:2")
    assert row["t_close"] == second_read, f"closed at the read that reached it: {row['t_close']}"
    assert row["t_close"] > report_at, "a report cannot close before it was written"
