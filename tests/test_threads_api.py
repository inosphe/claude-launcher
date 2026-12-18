"""HTTP routes for session threads (daemon/threads_api.py, claunch-doj98):
caller identity, and the [claunch thread <id>] block typed into the owning
session when the user writes."""

import asyncio
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web
from aiohttp import ClientSession
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.cflow2 import frontend as cflow_frontend
from claude_launcher.cflow2 import runtime as cflow_runtime
from claude_launcher.cflow2 import store as cflow_store
from claude_launcher.daemon import (actors, ask_nudge, shared_reads, thread_gates,
                                    threads_api)
from claude_launcher.threads import store as S



class FakeDef(SimpleNamespace):
    """A session definition with the one method the fork check reads."""

    def to_dict(self):
        return {"name": self.name}


class FakeSession:
    def __init__(self, name, parent="", cwd=""):
        self.sdef = FakeDef(name=name, parent=parent, cwd=cwd)
        self.exited = False
        self.held_at = None
        self.delivered = []
        self.draft = False
        self.typing = False
        # What a pause leaves on the record (claunch-nfj9a); the hooks read
        # these, and a FakeSession with none of them is an ending as before.
        self.paused_at = None
        self.ended_by = None
        self._fault = None

    def fault(self):
        return self._fault

    def draft_open(self):
        return self.draft

    def keyboard_busy(self):
        return self.draft or self.typing

    def queue_delivery(self, text):
        if self.exited:
            return False
        self.delivered.append(text)
        return True


class FakeManager:
    def __init__(self, sessions):
        self.sessions = {s.sdef.name: s for s in sessions}
        self.woken = []
        self.exit_hooks = []
        self.settle_hooks = []
        self.launch_hooks = []
        self.spawn_blocked = []   # what spawn policy would refuse a child with

    def get(self, name):
        if name not in self.sessions:
            raise KeyError(name)
        return self.sessions[name]

    def children(self, name):
        """Direct children, as the daemon's manager answers them -- the set
        `flow_gates` and a child-gate post both read (claunch-sfyz8)."""
        return [n for n, s in self.sessions.items()
                if getattr(s.sdef, "parent", "") == name and n != name]

    def wake_soon(self, name, *, by="", deliver=""):
        s = self.sessions.get(name)
        if s is None or not s.held_at:
            return False
        self.woken.append((name, by, deliver))
        return True

    def list(self):
        return list(self.sessions.values())

    def spawn_capabilities(self, parent):
        # What the daemon answers for a session with nothing in the way; a
        # test that wants a refusal fills ``blocked_by``.
        return {"can_spawn": not self.spawn_blocked, "blocked_by": list(self.spawn_blocked)}


def run(tmp_path, scenario, names=("s1", "s2"), sessions=None, shared=None, auth=False, app_keys=None):
    """Serve the thread routes over a throwaway store and run ``scenario``.

    ``shared`` puts a :class:`daemon.shared_reads.SharedReads` behind the app,
    the way the daemon's own ``build_app`` does -- including its middleware, so
    a write the rules name drops a stored answer (claunch-628aj). Without it
    the routes run as written, as they do in every test that predates it.

    ``auth`` adds the one thing the real app's middleware leaves behind: how
    the request authenticated (``actors.AUTH_VIA_KEY``). Tests that exercise
    the bearer/cookie branch of the actor judgement turn it on; the rest are
    served without it, as before."""
    mgr = FakeManager(list(sessions) if sessions is not None else [FakeSession(n) for n in names])
    middlewares = []
    if auth:
        from claude_launcher.daemon import actors

        @web.middleware
        async def auth_via(request, handler):
            bearer = request.headers.get("Authorization", "").startswith("Bearer ")
            request[actors.AUTH_VIA_KEY] = actors.AUTH_BEARER if bearer else actors.AUTH_COOKIE
            return await handler(request)

        middlewares.append(auth_via)
    if shared:
        middlewares.append(shared_reads.build_middleware())
    app = web.Application(middlewares=middlewares)
    app["manager"] = mgr
    if shared:
        app["shared_reads"] = shared
    for key, value in (app_keys or {}).items():
        app[key] = value
    threads_api.install(app, S.ThreadStore(tmp_path / "threads.sqlite3"))

    async def go():
        async with TestClient(TestServer(app)) as client:
            async def req(method, path, body=None, status=200, headers=None):
                resp = await client.request(method, path, json=body, headers=headers)
                if resp.status == 304:                     # a 304 carries no body
                    assert status == 304, dict(resp.headers)
                    body = await resp.read()               # and the socket says so
                    assert body == b"", body
                    # header names are case-insensitive and the client
                    # canonicalises them (`ETag` arrives as `Etag`)
                    return {k.lower(): v for k, v in resp.headers.items()}
                data = await resp.json()
                assert resp.status == status, data
                return data
            # The raw-response reader in the gzip test needs the served base;
            # `req`'s own answers are decoded for it.
            req.base_url = str(client.make_url("")).rstrip("/") + "/"
            await scenario(req, mgr)

    asyncio.run(go())


def test_user_opens_and_writes_and_the_session_is_told(tmp_path):
    async def scenario(req, mgr):
        res = await req("POST", "/api/threads", {"to": "s1", "title": "Log format", "text": "why json?"})
        tid = res["thread"]["id"]
        assert res["delivered"] is True
        block = mgr.sessions["s1"].delivered[-1]
        assert block.startswith(f'{threads_api.PREFIX} {tid} "Log format"]')
        assert "opened a new thread" in block and "  > why json?" in block
        assert f'thread_reply(thread_id="{tid}"' in block
        assert "in markdown" in block                      # the reply format is said (claunch-5usj6)

        await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": "because tools"})
        assert len(mgr.sessions["s1"].delivered) == 1       # the agent's own reply is not typed back
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "ok, and yaml?"})
        assert res["delivered"] is True and "wrote in this thread" in mgr.sessions["s1"].delivered[-1]

        await req("POST", f"/api/threads/{tid}/close", {})
        await req("POST", f"/api/threads/{tid}/messages", {"text": "one more"})
        assert "reopened this thread" in mgr.sessions["s1"].delivered[-1]
        assert mgr.sessions["s2"].delivered == []

        read = await req("GET", f"/api/threads/{tid}")
        assert [m["author"] for m in read["messages"]] == ["user", "agent", "user", "user"]
        assert read["thread"]["agent_unread"] == 2
        read = await req("GET", f"/api/threads/{tid}?reader=s1&after={read['messages'][1]['seq']}")
        assert len(read["messages"]) == 2 and read["thread"]["agent_unread"] == 0

        listed = await req("GET", "/api/threads?session=s1")
        assert listed["open"] == 1 and listed["agent_seq"] > 0
        assert (await req("GET", "/api/threads/rail"))["sessions"]["s1"]["open"] == 1
        await req("POST", f"/api/threads/{tid}/title", {"title": "Log format v2"})
        assert (await req("GET", "/api/threads?session=s1&closed=0"))["threads"][0]["title"] == "Log format v2"
    run(tmp_path, scenario)


def test_the_list_answer_states_how_many_messages_one_delivery_carries(tmp_path):
    """claunch-lzqdw.1.1: the pane words the "skipped" marker's tooltip with
    the carry window, so the list answer says it -- the constant itself, not a
    number the pane has to copy."""
    async def scenario(req, mgr):
        await req("POST", "/api/threads", {"to": "s1", "title": "T", "text": "first"})
        listed = await req("GET", "/api/threads?session=s1")
        assert listed["carry_max"] == threads_api.CARRY_MAX
    run(tmp_path, scenario)


def test_a_read_pages_from_a_message_id(tmp_path):
    """claunch-ioter: the route takes the name a reader is given -- a
    message id -- where it used to take only the cursor behind it."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "T", "text": "first"}))["thread"]["id"]
        for text in ("second", "third"):
            await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": text})
        whole = await req("GET", f"/api/threads/{tid}")
        first = whole["messages"][0]
        by_id = await req("GET", f"/api/threads/{tid}?after={first['id']}")
        assert [m["body"] for m in by_id["messages"]] == ["second", "third"]
        assert by_id["messages"] == (await req("GET", f"/api/threads/{tid}?after={first['seq']}"))["messages"]
    run(tmp_path, scenario)


def test_a_read_says_where_the_next_page_starts(tmp_path):
    """claunch-trh9f.16: the route passes the store's ``next`` through -- the
    id of the last message an answer returned while ``more`` is true -- so a
    paging caller never unpacks the last message to find its cursor."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "T", "text": "m0"}))["thread"]["id"]
        for i in range(1, 4):
            await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": f"m{i}"})
        first = await req("GET", f"/api/threads/{tid}?limit=2")
        assert first["more"] is True and first["next"] == first["messages"][-1]["id"]
        rest = await req("GET", f"/api/threads/{tid}?after={first['next']}")
        assert [m["body"] for m in rest["messages"]] == ["m2", "m3"]
        assert rest["more"] is False and "next" not in rest
    run(tmp_path, scenario)


def test_a_read_pages_from_the_end(tmp_path):
    """claunch-jfb6u: the route takes ``before`` and ``limit``, so the pane
    reads a long conversation at its newest page instead of the first 500."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "T", "text": "m0"}))["thread"]["id"]
        for i in range(1, 5):
            await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": f"m{i}"})
        last = await req("GET", f"/api/threads/{tid}?before=0&limit=2")
        assert [m["body"] for m in last["messages"]] == ["m3", "m4"], "before=0 is the conversation's end"
        assert last["has_older"] is True
        back = await req("GET", f"/api/threads/{tid}?before={last['messages'][0]['seq']}&limit=2")
        assert [m["body"] for m in back["messages"]] == ["m1", "m2"]
        assert back["has_older"] is True
        top = await req("GET", f"/api/threads/{tid}?before={back['messages'][0]['seq']}&limit=2")
        assert [m["body"] for m in top["messages"]] == ["m0"] and top["has_older"] is False
    run(tmp_path, scenario)


def test_the_quote_line_keeps_its_id_and_button_on_one_line():
    """claunch-ioter: a narrow quote used to split the id at its hyphen and
    the 원문 button at its two characters (flex shrinks every item by
    default). The id, the author and the button hold their line; only the
    excerpt gives way, with an ellipsis."""
    static = Path(__file__).resolve().parent.parent / "src" / "claude_launcher" / "web" / "static"
    rules = dict(re.findall(r"(\.th-quote(?:-[a-z]+)?)\s*\{([^}]*)\}",
                            (static / "style.css").read_text(encoding="utf-8")))
    for cls in (".th-quote-id", ".th-quote-who", ".th-quote-go"):
        assert "white-space: nowrap" in rules[cls], cls
        assert "flex: 0 0 auto" in rules[cls], cls
    assert "flex: 1 1 auto" in rules[".th-quote-text"]
    assert "min-width: 0" in rules[".th-quote-text"] and "ellipsis" in rules[".th-quote-text"]


def test_an_untitled_empty_thread_is_opened_quietly_and_written_later(tmp_path):
    """claunch-bvbmi: neither a title nor a first message is required; an
    empty thread types nothing into the session until its first message."""
    async def scenario(req, mgr):
        res = await req("POST", "/api/threads", {"to": "s1", "title": ""})
        tid = res["thread"]["id"]
        assert res["thread"]["title"] == "Thread #1" and res["message"] is None
        assert "delivered" not in res and mgr.sessions["s1"].delivered == []
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "now the question"})
        assert res["delivered"] is True
        assert mgr.sessions["s1"].delivered[-1].startswith(f'{threads_api.PREFIX} {tid} "Thread #1"]')
        assert (await req("POST", "/api/threads", {"to": "s1"}))["thread"]["title"] == "Thread #2"
    run(tmp_path, scenario)


def test_a_thread_is_opened_from_a_message_of_another_thread(tmp_path):
    """claunch-vkkmp.1.1.1: `from: {thread, message}` names the message the new
    thread starts from; the route checks that the thread holds it and writes
    what it said onto the new thread, so both screens draw the box without a
    second read. A quote that names no message there is refused."""
    async def scenario(req, mgr):
        source = (await req("POST", "/api/threads", {"to": "s1", "title": "원본", "text": "여기서 시작합니다\n둘째 줄"}))
        stid, mid = source["thread"]["id"], source["message"]["id"]

        made = await req("POST", "/api/threads", {"to": "s1", "title": "이어서",
                                                  "from": {"thread": stid, "message": mid}})
        q = made["thread"]["quote"]
        assert q["thread"] == stid and q["id"] == mid
        assert q["author"] == "user" and q["text"] == "여기서 시작합니다"
        assert q["at"] == source["message"]["at"]
        # the copy is the thread's, so a thread with no first message keeps it
        assert made["message"] is None
        got = await req("GET", f"/api/threads/{made['thread']['id']}")
        assert got["thread"]["quote"]["id"] == mid
        # ... and nothing was typed into the session for a thread with no message
        assert mgr.sessions["s1"].delivered[-1].startswith('[claunch thread ' + stid)

        # with a first message, the session is told which message the thread
        # came from -- the new thread's block, not the source's
        told = await req("POST", "/api/threads", {"to": "s1", "title": "이어서", "text": "이렇게 봅시다",
                                                  "from": {"thread": stid, "message": mid}})
        assert told["thread"]["quote"]["id"] == mid
        block = mgr.sessions["s1"].delivered[-1]
        assert block.startswith('[claunch thread ' + told["thread"]["id"]), block
        assert "started this thread from message " + mid in block, block
        assert "of thread " + stid in block and "여기서 시작합니다" in block, block

        # no quote when the request names none
        plain = await req("POST", "/api/threads", {"to": "s1", "title": "그냥"})
        assert plain["thread"]["quote"] is None

        # refused: a message id the named thread does not hold, an unknown
        # thread, a half-specified or malformed `from`
        other = (await req("POST", "/api/threads", {"to": "s1", "title": "다른", "text": "x"}))["thread"]["id"]
        other_mid = (await req("GET", f"/api/threads/{other}"))["messages"][0]["id"]
        # The message must belong to the thread named -- not merely exist.
        # The error says which check refused, so a guard that only stumbled
        # on an empty record would not answer for this one.
        wrong = await req("POST", "/api/threads", {"to": "s1", "from": {"thread": stid, "message": other_mid}},
                          status=400)
        assert "holds no message" in wrong["error"], wrong
        ghost = await req("POST", "/api/threads", {"to": "s1", "from": {"thread": "th-none", "message": mid}},
                          status=404)
        assert "no thread" in ghost["error"], ghost
        assert "both thread and message" in (await req(
            "POST", "/api/threads", {"to": "s1", "from": {"thread": stid}}, status=400))["error"]
        assert "from must be an object" in (await req(
            "POST", "/api/threads", {"to": "s1", "from": stid}, status=400))["error"]
        # a refused quote writes no thread
        titles = [t["title"] for t in (await req("GET", "/api/threads/index?session=s1"))["threads"]]
        assert titles.count("Thread #1") == 0
    run(tmp_path, scenario)


def test_an_ask_is_answered_and_quoted_like_any_message(tmp_path):
    """claunch-xo3bu: the ask card takes the reply and quote actions a plain
    bubble has, and neither route is ask-specific -- ``reply_to`` names an ask
    like any message of the thread, and ``from`` starts a thread from one.
    The quote names the kind first, so a thread started from a question says
    so."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "진행", "text": "시작합니다"}))["thread"]["id"]
        ask = await req("POST", f"/api/threads/{tid}/asks", {"session": "s1", "text": "이대로 갈까요?"})
        amsg, amid = ask["message"], ask["message"]["id"]

        # reply_to an ask: recorded on the new message and the origin rides along
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"text": "그렇게 합시다", "reply_to": amid})
        assert res["message"]["reply_to"] == amid
        assert res["message"]["reply_to_message"]["kind"] == "ask"
        assert res["message"]["reply_to_message"]["body"] == "이대로 갈까요?"

        # from an ask: the copy names the kind, then the question
        made = await req("POST", "/api/threads", {"to": "s1", "title": "이어서",
                                                  "from": {"thread": tid, "message": amid}})
        q = made["thread"]["quote"]
        assert q["id"] == amid and q["thread"] == tid
        assert q["text"] == "[승인 요청] 이대로 갈까요?", q
        # a first message carries the origin's line into the block the session reads
        told = await req("POST", "/api/threads", {"to": "s1", "title": "이어서", "text": "이야기해 봅시다",
                                                  "from": {"thread": tid, "message": amid}})
        block = mgr.sessions["s1"].delivered[-1]
        assert "started this thread from message " + amid in block, block
        assert "[승인 요청] 이대로 갈까요?" in block, block
    run(tmp_path, scenario)


def test_identity_rules(tmp_path):
    async def scenario(req, mgr):
        await req("POST", "/api/threads", {"title": "no target"}, status=400)
        await req("POST", "/api/threads", {"to": "ghost", "title": "t"}, status=404)
        await req("POST", "/api/threads", {"session": "ghost", "title": "t"}, status=404)
        own = (await req("POST", "/api/threads", {"session": "s1", "title": "side topic", "text": "fyi"}))
        assert own["thread"]["opened_by"] == "agent" and "delivered" not in own
        assert mgr.sessions["s1"].delivered == []            # the agent's own words are not typed back
        tid = own["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/messages", {"session": "s2", "text": "x"}, status=403)
        await req("POST", f"/api/threads/{tid}/close", {"session": "s2"}, status=403)
        await req("POST", f"/api/threads/{tid}/messages", {"text": ""}, status=400)
        await req("POST", "/api/threads/th-none/messages", {"text": "x"}, status=404)
        await req("GET", "/api/threads", status=400)
        await req("GET", "/api/threads/th-none", status=404)
    run(tmp_path, scenario)


def test_history_lists_every_sessions_threads(tmp_path):
    async def scenario(req, mgr):
        one = (await req("POST", "/api/threads", {"to": "s1", "title": "one", "text": "hi"}))["thread"]["id"]
        two = (await req("POST", "/api/threads", {"session": "s2", "title": "two", "text": "fyi"}))["thread"]["id"]
        h = await req("GET", "/api/threads/history")
        assert {t["id"] for t in h["threads"]} == {one, two} and h["total"] == 2
        assert {t["session"]: t["messages"][0]["body"] for t in h["threads"]} == {"s1": "hi", "s2": "fyi"}
        assert {s["session"] for s in h["sessions"]} == {"s1", "s2"}
        h = await req("GET", "/api/threads/history?session=s2&per_page=1&page=1")
        assert [t["id"] for t in h["threads"]] == [two] and h["per_page"] == 1
        await req("POST", f"/api/threads/{one}/close", {})
        assert [t["id"] for t in (await req("GET", "/api/threads/history?status=closed"))["threads"]] == [one]
        await req("GET", "/api/threads/history?page=x", status=400)
        await req("GET", "/api/threads/history?status=nope", status=400)
        assert mgr.sessions["s2"].delivered == []      # reading the history types nothing anywhere
    run(tmp_path, scenario)


def test_history_carries_the_per_thread_message_count(tmp_path):
    """claunch-8aw16.4: the feed draws a few messages per thread and reads the
    rest on demand, so ``GET /api/threads/history?messages=N`` carries N per
    thread plus how many it left out (``omitted``) and how many one thread
    read can still add (``more``). The store layer is measured by
    tests/test_threads_store.py T8; this is the route's own pass-through."""
    async def scenario(req, mgr):
        long = (await req("POST", "/api/threads", {"to": "s1", "title": "long", "text": "m0"}))["thread"]["id"]
        short = (await req("POST", "/api/threads", {"session": "s2", "title": "short", "text": "x0"}))["thread"]["id"]
        for i in range(1, 5):
            await req("POST", f"/api/threads/{long}/messages", {"session": "s1", "text": f"m{i}"})

        h = await req("GET", "/api/threads/history?messages=2")
        by_id = {t["id"]: t for t in h["threads"]}
        t = by_id[long]
        assert [m["body"] for m in t["messages"]] == ["m3", "m4"], "the newest N, in reading order"
        assert t["total_messages"] == 5
        assert t["omitted"] == 3
        assert t["more"] == 3, "one thread read can still add up to HISTORY_MESSAGES"
        u = by_id[short]
        assert [m["body"] for m in u["messages"]] == ["x0"]
        assert (u["omitted"], u["more"], u["total_messages"]) == (0, 0, 1)

        # Without messages= the answer keeps the preview, and a thread shorter
        # than it loses nothing.
        h = await req("GET", "/api/threads/history")
        t = {x["id"]: x for x in h["threads"]}[long]
        assert len(t["messages"]) == 5 and t["omitted"] == 0
        assert t["more"] == 0, "the whole conversation is in the answer"

        res = await req("GET", "/api/threads/history?messages=abc", status=400)
        assert "messages" in res["error"], "the refusal names the field it read: " + res["error"]
        assert mgr.sessions["s2"].delivered == []   # reading the history types nothing
    run(tmp_path, scenario)


def test_index_lists_threads_without_messages_grouped_by_session(tmp_path, monkeypatch):
    clock = iter(f"2026-10-15T10:{m:02d}:00+00:00" for m in range(60))
    monkeypatch.setattr(S, "_now", lambda: next(clock))

    async def scenario(req, mgr):
        one = (await req("POST", "/api/threads", {"to": "s1", "title": "one", "text": "hi"}))["thread"]["id"]
        two = (await req("POST", "/api/threads", {"session": "s2", "title": "two", "text": "fyi\nmore"}))["thread"]["id"]
        three = (await req("POST", "/api/threads", {"to": "s1", "title": "three", "text": "x"}))["thread"]["id"]
        await req("POST", f"/api/threads/{one}/messages", {"text": "again"})   # one is now the newest
        ix = await req("GET", "/api/threads/index")
        assert [t["id"] for t in ix["threads"]] == [one, three, two]
        assert ix["total"] == 3 and ix["truncated"] is False
        first = ix["threads"][0]
        assert first["messages"] == 2 and first["excerpt"] == "again" and "last" not in first
        assert ix["threads"][2]["excerpt"] == "fyi"
        assert [(g["session"], g["threads"], g["open"]) for g in ix["sessions"]] == [("s1", 2, 2), ("s2", 1, 1)]
        await req("POST", f"/api/threads/{three}/close", {})
        assert [s["session"] for s in ix["all_sessions"]] == ["s1", "s2"]
        ix = await req("GET", "/api/threads/index?status=open&session=s1")
        assert [t["id"] for t in ix["threads"]] == [one]
        # The filter narrows the threads and their groups, never the session list it picks from.
        assert [g["session"] for g in ix["sessions"]] == ["s1"]
        assert {s["session"]: s["threads"] for s in ix["all_sessions"]} == {"s1": 2, "s2": 1}
        closed = await req("GET", "/api/threads/index?status=closed")
        assert [t["id"] for t in closed["threads"]] == [three]
        assert [(g["session"], g["threads"], g["open"]) for g in closed["sessions"]] == [("s1", 1, 0)]
        assert {s["session"] for s in closed["all_sessions"]} == {"s1", "s2"}
        await req("GET", "/api/threads/index?status=nope", status=400)
        assert mgr.sessions["s2"].delivered == []
    run(tmp_path, scenario)


def test_index_says_which_threads_have_unanswered_asks(tmp_path):
    """claunch-8a47v: the threads page's list panel has to say that a card
    waits, and which card to jump to. A conversation is read a page at a
    time, so a waiting ask older than the first page is otherwise never
    named on the page."""
    async def scenario(req, mgr):
        one = (await req("POST", "/api/threads", {"to": "s1", "title": "one", "text": "hi"}))["thread"]["id"]
        two = (await req("POST", "/api/threads", {"to": "s1", "title": "two", "text": "hi"}))["thread"]["id"]
        ask = await req("POST", f"/api/threads/{one}/asks", {"session": "s1", "text": "이대로 갈까요?"})
        seq, mid = ask["message"]["seq"], ask["message"]["id"]
        ix = {t["id"]: t for t in (await req("GET", "/api/threads/index"))["threads"]}
        assert ix[one]["open_asks"] == 1
        assert ix[one]["open_ask_seq"] == seq and ix[one]["open_ask_id"] == mid
        assert ix[two]["open_asks"] == 0 and ix[two]["open_ask_seq"] is None
        await req("POST", f"/api/threads/{one}/asks/{seq}/answer", {"decision": "approve"})
        ix = {t["id"]: t for t in (await req("GET", "/api/threads/index"))["threads"]}
        assert ix[one]["open_asks"] == 0
        assert ix[one]["open_ask_seq"] is None and ix[one]["open_ask_id"] is None
        # A withdrawn ask is settled the same way the answer is: the index
        # stops naming it (claunch-8a47v.1).
        later = await req("POST", f"/api/threads/{two}/asks", {"session": "s1", "text": "취소할까요?"})
        lseq = later["message"]["seq"]
        ix = {t["id"]: t for t in (await req("GET", "/api/threads/index"))["threads"]}
        assert ix[two]["open_asks"] == 1 and ix[two]["open_ask_seq"] == lseq
        await req("POST", f"/api/threads/{two}/asks/{lseq}/withdraw", {})
        ix = {t["id"]: t for t in (await req("GET", "/api/threads/index"))["threads"]}
        assert ix[two]["open_asks"] == 0
        assert ix[two]["open_ask_seq"] is None and ix[two]["open_ask_id"] is None
    run(tmp_path, scenario)


def test_index_and_history_take_since(tmp_path):
    """claunch-8vofx: the threads page polls with the last stamp and is told
    only that nothing changed until something does."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "one", "text": "hi"}))["thread"]["id"]
        ix = await req("GET", "/api/threads/index")
        mark = ix["stamp"]
        assert await req("GET", f"/api/threads/index?since={mark}") == {"unchanged": True, "stamp": mark}
        # the index's stamp also covers its gate state (claunch-6vnkx), so the
        # feed keeps a stamp of its own
        hmark = (await req("GET", "/api/threads/history?page=1"))["stamp"]
        assert await req("GET", f"/api/threads/history?page=1&since={hmark}") == {"unchanged": True, "stamp": hmark}
        await req("POST", f"/api/threads/{tid}/messages", {"text": "again"})
        fresh = await req("GET", f"/api/threads/index?since={mark}")
        assert fresh["stamp"] != mark and fresh["threads"][0]["excerpt"] == "again"
        assert (await req("GET", f"/api/threads/history?since={hmark}"))["threads"]
    run(tmp_path, scenario)


def test_a_held_session_is_woken_and_an_exited_one_queues_the_block(home, tmp_path):
    """claunch-sgxfh: an exited session has no terminal, so the block waits
    in the notice journal until it is launched again — it is not dropped."""
    from claude_launcher.daemon import thread_notices

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "t"}))["thread"]["id"]
        s1 = mgr.sessions["s1"]
        s1.exited, s1.held_at = True, "now"
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "wake up"})
        assert res["delivered"] is True and res["hold"] == "asleep"
        assert mgr.woken[0][:2] == ("s1", "thread") and threads_api.PREFIX in mgr.woken[0][2]
        assert thread_notices.pending("s1") == []
        s1.held_at = None
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "anyone?"})
        assert res["delivered"] is True and res["hold"] == "exited"
        queued = thread_notices.pending("s1")
        assert len(queued) == 1 and "anyone?" in queued[0]["text"]
        assert queued[0]["thread"] == tid
        assert [m["body"] for m in (await req("GET", f"/api/threads/{tid}"))["messages"]] == ["wake up", "anyone?"]
    run(tmp_path, scenario)


def test_a_message_held_behind_the_terminal_says_why(tmp_path):
    """s29, 2026-10-14: a thread question sat ~100 s behind an unsent line in
    that terminal's composer while the pane showed nothing (claunch-a41i5)."""
    async def scenario(req, mgr):
        s1 = mgr.sessions["s1"]
        res = await req("POST", "/api/threads", {"to": "s1", "title": "t", "text": "plain"})
        assert res["delivered"] is True and res["hold"] is None
        tid = res["thread"]["id"]
        s1.draft = True
        res = await req("POST", "/api/threads", {"to": "s1", "title": "t2", "text": "behind a draft"})
        assert res["delivered"] is True and res["hold"] == "draft"
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "still behind it"})
        assert res["hold"] == "draft"
        s1.draft, s1.typing = False, True
        assert (await req("POST", f"/api/threads/{tid}/messages", {"text": "keys"}))["hold"] == "typing"
        s1.typing = False
        assert (await req("POST", f"/api/threads/{tid}/messages", {"text": "clear"}))["hold"] is None
        assert len(s1.delivered) == 5                       # every one was accepted for delivery
    run(tmp_path, scenario)


def test_the_thread_list_reports_the_live_hold(tmp_path):
    """claunch-pb2gk: a post's ``hold`` is a snapshot at accept time, so the
    pane's note about a waking session outlived the wake and nothing in the
    list read the session again. The list now answers the hold on every read
    -- ``null`` when nothing is in the way, the key always present so a
    reader can tell "none" from a daemon that does not answer it."""
    async def scenario(req, mgr):
        await req("POST", "/api/threads", {"to": "s1", "title": "t"})
        s1 = mgr.sessions["s1"]
        doc = await req("GET", "/api/threads?session=s1")
        assert "hold" in doc and doc["hold"] is None
        s1.exited, s1.held_at = True, "now"
        assert (await req("GET", "/api/threads?session=s1"))["hold"] == "asleep"
        s1.held_at = None
        assert (await req("GET", "/api/threads?session=s1"))["hold"] == "exited"
        s1.exited, s1.draft = False, True
        assert (await req("GET", "/api/threads?session=s1"))["hold"] == "draft"
        s1.draft, s1.typing = False, True
        assert (await req("GET", "/api/threads?session=s1"))["hold"] == "typing"
        s1.typing = False
        assert (await req("GET", "/api/threads?session=s1"))["hold"] is None
        # a name this daemon does not know has nothing in the way
        assert (await req("GET", "/api/threads?session=ghost"))["hold"] is None
    run(tmp_path, scenario)


# -- images on a user message (claunch-shl2r) --------------------------------
PNG = bytes.fromhex("89504e470d0a1a0a") + b"a pretend png body"


def _stage():
    from claude_launcher.daemon import opening_images
    return opening_images.stage([PNG], "image/png")


def test_the_list_answers_an_unchanged_cursor_without_the_rows(tmp_path):
    """claunch-8aw16.9: a poll that finds nothing changed costs a short answer
    instead of the whole list, and anything that does change -- a message, a
    close -- moves the cursor so the full answer comes back. A request with no
    cursor keeps the shape it always had."""

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "Log", "text": "why"}))["thread"]["id"]
        full = await req("GET", "/api/threads?session=s1")
        rev = full["rev"]
        assert rev and "unchanged" not in full
        # no cursor: every part of the answer is still there
        for key in ("threads", "guest_threads", "asks", "open", "hold"):
            assert key in full

        same = await req("GET", f"/api/threads?session=s1&since={rev}")
        assert same == {"session": "s1", "rev": rev, "unchanged": True}
        # `If-None-Match` is the browser's revalidation, not a cursor a client
        # hands over: it is answered with 304 and the browser serves its own
        # copy, so a caller holding no copy can never be told "unchanged"
        # (claunch-8aw16.9 review finding 1).
        heads = await req("GET", "/api/threads?session=s1",
                          headers={"If-None-Match": f'"{rev}"'}, status=304)
        assert heads["etag"] == f'"{rev}"'
        # and a short answer is only ever given to a caller that sent `since`:
        # a cursor-less read comes back whole even when it carries the header
        whole = await req("GET", "/api/threads?session=s1",
                          headers={"If-None-Match": '"stale-from-a-proxy"'})
        assert "unchanged" not in whole and [t["id"] for t in whole["threads"]] == [tid]

        await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": "because"})
        moved = await req("GET", f"/api/threads?session=s1&since={rev}")
        assert "unchanged" not in moved and moved["rev"] != rev
        assert [t["id"] for t in moved["threads"]] == [tid]

        # a close is a change like any other: the pane replaces its copy, so
        # nothing has to be tombstoned for it
        await req("POST", f"/api/threads/{tid}/close", {})
        closed = await req("GET", f"/api/threads?session=s1&since={moved['rev']}")
        assert "unchanged" not in closed and closed["rev"] != moved["rev"]
        assert closed["threads"][0]["status"] == "closed"

        # another session's cursor never matches: the hash covers the answer,
        # and the answer names its session
        assert (await req("GET", "/api/threads?session=s2&since=" + closed["rev"]))["rev"] != closed["rev"]

    run(tmp_path, scenario)


def test_images_are_kept_listed_in_the_block_and_served(tmp_path):
    from claude_launcher.daemon import opening_images, thread_images

    async def scenario(req, mgr):
        first, second = _stage(), _stage()
        res = await req("POST", "/api/threads", {"to": "s1", "title": "Bug", "images": [first]})
        tid = res["thread"]["id"]
        img = res["message"]["images"][0]
        assert res["message"]["body"] == "" and img["name"] == first and img["type"] == "image/png"
        kept = thread_images.folder() / first
        assert img["path"] == str(kept) and kept.read_bytes() == PNG
        assert not (opening_images.stage_dir() / first).exists()
        block = mgr.sessions["s1"].delivered[-1]
        assert "  > (images only)" in block and "attached 1 image(s)" in block and f"  - {kept}" in block

        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "and this one", "images": [second]})
        assert "  > and this one" in mgr.sessions["s1"].delivered[-1]
        assert str(thread_images.folder() / second) in mgr.sessions["s1"].delivered[-1]

        # the record keeps them: a read (the agent's thread_read too) carries the paths
        got = await req("GET", f"/api/threads/{tid}?reader=s1")
        assert [[i["name"] for i in m["images"]] for m in got["messages"]] == [[first], [second]]
        assert got["messages"][1]["images"][0]["path"] == str(thread_images.folder() / second)

    run(tmp_path, scenario)


def test_the_agent_attaches_images_to_its_own_message(tmp_path):
    """A session's thread_reply / thread_open carries staged images too
    (claunch-euaz6): they are kept and served like the user's, and nothing
    is typed into the session for its own message."""
    from claude_launcher.daemon import thread_images

    async def scenario(req, mgr):
        first, second = _stage(), _stage()
        res = await req("POST", "/api/threads", {"session": "s1", "title": "Chart", "text": "see",
                                                 "images": [first]})
        tid = res["thread"]["id"]
        assert res["message"]["author"] == "agent"
        assert res["message"]["images"][0]["path"] == str(thread_images.folder() / first)
        res = await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "images": [second]})
        assert res["message"]["body"] == "" and [i["name"] for i in res["message"]["images"]] == [second]
        assert mgr.sessions["s1"].delivered == []
        got = await req("GET", f"/api/threads/{tid}")
        assert [[i["name"] for i in m["images"]] for m in got["messages"]] == [[first], [second]]
        assert (thread_images.folder() / second).read_bytes() == PNG

    run(tmp_path, scenario)


def test_image_route_serves_only_a_threads_own_images(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    mgr = FakeManager([FakeSession("s1")])
    app = web.Application()
    app["manager"] = mgr
    threads_api.install(app, S.ThreadStore(tmp_path / "threads.sqlite3"))

    async def go():
        async with TestClient(TestServer(app)) as client:
            name = _stage()
            res = await (await client.post("/api/threads", json={"to": "s1", "text": "x", "images": [name]})).json()
            other = await (await client.post("/api/threads", json={"to": "s1", "text": "y"})).json()
            tid, oid = res["thread"]["id"], other["thread"]["id"]
            resp = await client.get(f"/api/threads/{tid}/images/{name}")
            assert resp.status == 200 and resp.headers["Content-Type"] == "image/png"
            assert await resp.read() == PNG
            assert (await client.get(f"/api/threads/{oid}/images/{name}")).status == 404
            assert (await client.get(f"/api/threads/{tid}/images/..%2Fthreads.sqlite3")).status == 404

    asyncio.run(go())


def test_bad_images_are_refused_and_leave_nothing_kept(tmp_path):
    from claude_launcher.daemon import opening_images, thread_images

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "text": "hi"}))["thread"]["id"]
        before = len(mgr.sessions["s1"].delivered)
        err = await req("POST", f"/api/threads/{tid}/messages",
                        {"images": ["0123456789abcdef0123.png"]}, status=400)
        assert "not on this daemon" in err["error"]
        name = _stage()
        # refused by the store after the move: the file goes back to staging
        await req("POST", f"/api/threads/{tid}/messages", {"session": "s2", "text": "x", "images": [name]},
                  status=403)
        assert (opening_images.stage_dir() / name).is_file()
        await req("POST", "/api/threads/th-nope00/messages", {"text": "x", "images": [name]}, status=404)
        assert (opening_images.stage_dir() / name).is_file()
        assert not (thread_images.folder() / name).exists()
        assert len(mgr.sessions["s1"].delivered) == before

    run(tmp_path, scenario)


def test_a_live_session_that_takes_images_gets_them_pasted_first(tmp_path, monkeypatch):
    from claude_launcher import harnesses
    from claude_launcher.daemon import api as api_mod

    class Registry(dict):
        def get(self, name, default=None):
            return SimpleNamespace(takes_images=name == "claude")

    monkeypatch.setattr(harnesses, "registry", lambda: Registry())
    steps = []

    def fake_step(session, images, text, *, what="opening images"):
        async def step():
            pass
        steps.append(([str(i.path) for i in images], [i.media_type for i in images], what))
        return step, lambda: text + "\n(pasted)"

    monkeypatch.setattr(api_mod, "_opening_image_step", fake_step)
    befores = []

    class PasteSession(FakeSession):
        def queue_delivery(self, text, before=None):
            befores.append(before)
            return super().queue_delivery(text() if callable(text) else text)

    async def scenario(req, mgr):
        mgr.sessions["s1"] = live = PasteSession("s1")
        live.sdef.harness = "claude"
        mgr.sessions["s2"].sdef.harness = "other"
        name = _stage()
        res = await req("POST", "/api/threads", {"to": "s1", "text": "see", "images": [name]})
        assert steps == [([res["message"]["images"][0]["path"]], ["image/png"], "thread images")]
        assert callable(befores[-1]) and live.delivered[-1].endswith("(pasted)")
        await req("POST", "/api/threads", {"to": "s1", "text": "no picture"})
        assert befores[-1] is None and len(steps) == 1          # a text-only message pastes nothing
        await req("POST", "/api/threads", {"to": "s2", "text": "see", "images": [_stage()]})
        assert len(steps) == 1                                  # a harness without images: paths only

    run(tmp_path, scenario)


def test_a_guest_is_invited_told_its_role_and_listed_apart(tmp_path):
    """claunch-p9wes: the user invites s2 into s1's thread; s2 is told it is a
    reviewer and advisor only, s1 is told who joined, and s2's list carries
    the thread under guest_threads."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "Plan", "text": "draft"}))["thread"]["id"]
        res = await req("POST", f"/api/threads/{tid}/guests", {"guest": "s2"})
        assert res["added"] is True and res["delivered"] is True and res["owner_delivered"] is True
        block = mgr.sessions["s2"].delivered[-1]
        assert block.startswith(f'{threads_api.PREFIX} {tid} "Plan"]') and "guest" in block
        assert "reviewer and advisor only" in block and "Do not use the QA tools" in block
        assert "Do not carry out the thread's work yourself" in block
        assert "invited session s2" in mgr.sessions["s1"].delivered[-1]
        again = await req("POST", f"/api/threads/{tid}/guests", {"guest": "s2"})
        assert again["added"] is False and "delivered" not in again   # nobody is told twice
        doc = await req("GET", "/api/threads?session=s2")
        assert doc["threads"] == [] and [t["id"] for t in doc["guest_threads"]] == [tid]
        assert doc["guest_threads"][0]["guest"]["invited_by"] == "user"
        assert doc["guest_threads"][0]["guest"]["owner_unread"] == 0      # claunch-p9wes.1
        owner = await req("GET", "/api/threads?session=s1")
        assert [g["session"] for g in owner["threads"][0]["guests"]] == ["s2"]
        await req("POST", f"/api/threads/{tid}/guests", {"guest": "ghost"}, status=404)
        await req("POST", f"/api/threads/{tid}/guests", {"guest": "s1"}, status=400)
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s2", "guest": "s3"}, status=403)
    run(tmp_path, scenario, names=("s1", "s2", "s3"))


def test_a_guest_invited_with_a_brief_is_told_that_role(tmp_path):
    """claunch-c6uni: the invite carries a role. A preset is typed into the
    guest in its own words with the owner named, the owner is told the
    role, and the guest's list row and the thread's guests carry it."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "Plan", "text": "draft"}))["thread"]["id"]
        res = await req("POST", f"/api/threads/{tid}/guests", {"guest": "s2", "preset": "collaborator"})
        assert res["added"] is True
        block = mgr.sessions["s2"].delivered[-1]
        assert "role written for you (collaborator)" in block
        assert "Your role here is collaborator" in block and "never in s1's checkout" in block
        assert "reviewer and advisor only" not in block and "{owner}" not in block
        assert "cannot close, rename or invite" in block
        owner = mgr.sessions["s1"].delivered[-1]
        assert "with the role collaborator" in owner and "reviewer and advisor" not in owner
        doc = await req("GET", "/api/threads?session=s2")
        g = doc["guest_threads"][0]["guest"]
        assert g["preset"] == "collaborator" and g["role"] == "협업(직접 작업)" and "{owner}" in g["brief"]
        assert g["brief_by"] == "user" and g["brief_at"]
        # own words: kept as written, the preset read as custom
        tid2 = (await req("POST", "/api/threads", {"to": "s1", "title": "B", "text": "x"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid2}/guests", {"guest": "s3", "brief": "Fix the parser yourself."})
        assert "Fix the parser yourself." in mgr.sessions["s3"].delivered[-1]
        row = (await req("GET", f"/api/threads/{tid2}"))["thread"]["guests"][0]
        assert row["preset"] == "custom" and row["brief"] == "Fix the parser yourself."
        # unknown preset, empty custom, oversize brief: refused, nobody seated
        await req("POST", f"/api/threads/{tid2}/guests", {"guest": "s2", "preset": "boss"}, status=400)
        await req("POST", f"/api/threads/{tid2}/guests", {"guest": "s2", "preset": "custom"}, status=400)
        await req("POST", f"/api/threads/{tid2}/guests", {"guest": "s2", "brief": "x" * 4001}, status=400)
        assert [g["session"] for g in (await req("GET", f"/api/threads/{tid2}"))["thread"]["guests"]] == ["s3"]
        presets = await req("GET", "/api/threads/guest-presets")
        assert [p["id"] for p in presets["presets"]] == ["reviewer", "investigator", "collaborator", "custom"]
        assert presets["default"] == "reviewer"
    run(tmp_path, scenario, names=("s1", "s2", "s3"))


def test_an_invite_carries_the_guests_first_request_as_a_message(tmp_path):
    """claunch-8aw16.13: the invite box's first request is posted to the
    thread as the inviter's message naming the guest once it is seated, so the
    guest is typed it as a mention and everyone else reads it in the history.
    The invite block does not repeat the words, empty text invites as before,
    and an invite that seats nobody reports the words as skipped."""
    ask = "Review the plan and answer by tomorrow."

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "Plan", "text": "draft"}))["thread"]["id"]
        before = len(mgr.sessions["s2"].delivered)
        res = await req("POST", f"/api/threads/{tid}/guests", {"guest": "s2", "first_request": ask})
        assert res["added"] is True and res["first_request_delivered"] is True
        assert res["first_request_message"]
        # Seat then post: the message is the user's, and it names the guest.
        thread = await req("GET", f"/api/threads/{tid}")
        last = thread["messages"][-1]
        assert last["id"] == res["first_request_message"] and last["author"] == "user"
        assert last["body"] == f"@s2 {ask}"
        # The guest is typed the invite block first, then the mention -- the
        # request words appear once, in the mention block.
        block, mention = mgr.sessions["s2"].delivered[before], mgr.sessions["s2"].delivered[-1]
        assert block.startswith(f'{threads_api.PREFIX} {tid} "Plan"]')
        assert ask not in block
        assert "The user wrote in this thread:" in mention and ask in mention
        assert sum(ask in text for text in mgr.sessions["s2"].delivered[before:]) == 1
        # An invite with no text posts nothing and is typed as before.
        tid2 = (await req("POST", "/api/threads", {"to": "s1", "title": "B", "text": "x"}))["thread"]["id"]
        plain = await req("POST", f"/api/threads/{tid2}/guests", {"guest": "s2", "first_request": "   "})
        assert plain["added"] is True and "first_request_message" not in plain
        assert len((await req("GET", f"/api/threads/{tid2}"))["messages"]) == 1
        # An invite that seats nobody posts nothing either -- and says so, so
        # the typed words do not vanish in silence.
        again = await req("POST", f"/api/threads/{tid}/guests", {"guest": "s2", "first_request": ask})
        assert again["added"] is False and "first_request_message" not in again
        assert again["first_request_skipped"] == "already a guest"
        assert len((await req("GET", f"/api/threads/{tid}"))["messages"]) == 2
        # ...and an invite that carries no text reports nothing to skip.
        quiet = await req("POST", f"/api/threads/{tid}/guests", {"guest": "s2"})
        assert quiet["added"] is False and "first_request_skipped" not in quiet
        # Over the cap is refused before the seat: nobody joins, nothing posts.
        tid3 = (await req("POST", "/api/threads", {"to": "s1", "title": "C", "text": "y"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid3}/guests",
                  {"guest": "s3", "first_request": "x" * 4001}, status=400)
        assert (await req("GET", f"/api/threads/{tid3}"))["thread"]["guests"] == []
        assert len((await req("GET", f"/api/threads/{tid3}"))["messages"]) == 1
        # An owner session that invites writes as the thread's agent, not the
        # user -- the message is that session's, named by its `by`.
        tid4 = (await req("POST", "/api/threads", {"to": "s1", "title": "D", "text": "z"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid4}/guests",
                  {"session": "s1", "guest": "s2", "first_request": "do step 2"})
        msg = (await req("GET", f"/api/threads/{tid4}"))["messages"][-1]
        assert msg["author"] == "agent" and msg["body"] == "@s2 do step 2"

    run(tmp_path, scenario, names=("s1", "s2", "s3"))


def test_a_rewritten_brief_is_typed_into_the_guest(tmp_path):
    """claunch-c6uni: rewriting a guest's role mid-thread tells the guest the
    new role in full (and that it overrides the old one); the user's change
    is also told to the owner; the same words again tell nobody; later
    mention blocks carry the new role; only the user or the owner may."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "Plan", "text": "draft"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"guest": "s2"})
        n2, n1 = len(mgr.sessions["s2"].delivered), len(mgr.sessions["s1"].delivered)
        res = await req("POST", f"/api/threads/{tid}/guests/s2/brief", {"preset": "investigator"})
        assert res["changed"] is True and res["delivered"] is True and res["owner_delivered"] is True
        assert res["previous"]["preset"] == "reviewer" and res["brief"]["preset"] == "investigator"
        block = mgr.sessions["s2"].delivered[-1]
        assert len(mgr.sessions["s2"].delivered) == n2 + 1
        assert "changed your role" in block and "was: reviewer and advisor; now: investigator" in block
        assert "this one counts" in block and "Your role here is investigator" in block
        assert len(mgr.sessions["s1"].delivered) == n1 + 1
        assert "changed guest s2's role in this thread to investigator" in mgr.sessions["s1"].delivered[-1]
        same = await req("POST", f"/api/threads/{tid}/guests/s2/brief", {"preset": "investigator"})
        assert same["changed"] is False and "delivered" not in same
        assert len(mgr.sessions["s2"].delivered) == n2 + 1
        # the owner rewrites it: the guest is told, the owner is not told its own change
        n1 = len(mgr.sessions["s1"].delivered)
        await req("POST", f"/api/threads/{tid}/guests/s2/brief", {"session": "s1", "brief": "Implement step 3."})
        assert "Session s1 changed your role" in mgr.sessions["s2"].delivered[-1]
        assert "Implement step 3." in mgr.sessions["s2"].delivered[-1]
        assert len(mgr.sessions["s1"].delivered) == n1
        # a later block that names the guest carries the new role, not the reviewer's
        await req("POST", f"/api/threads/{tid}/messages", {"text": "@s2 go ahead"})
        g = mgr.sessions["s2"].delivered[-1]
        assert "Implement step 3." in g and "reviewer and advisor only" not in g
        # empty: back to the default reviewer role
        await req("POST", f"/api/threads/{tid}/guests/s2/brief", {})
        assert "Your role here is reviewer and advisor only" in mgr.sessions["s2"].delivered[-1]
        # the guest may not set its own role; a stranger may not; a non-guest is 404
        await req("POST", f"/api/threads/{tid}/guests/s2/brief", {"session": "s2", "preset": "collaborator"},
                  status=403)
        await req("POST", f"/api/threads/{tid}/guests/s2/brief", {"session": "s3", "preset": "collaborator"},
                  status=403)
        await req("POST", f"/api/threads/{tid}/guests/s3/brief", {"preset": "collaborator"}, status=404)
    run(tmp_path, scenario, names=("s1", "s2", "s3"))


def test_a_mesh_handle_is_not_a_session_name(tmp_path):
    """claunch-u3hmg: the invite fence is the SESSION NAME, not a mesh handle.

    A mesh handle is unique only inside one mesh, and this request carries no
    mesh — so the daemon refuses anything that is not a session it hosts
    rather than guessing which mesh a handle came from. That refusal is what
    the workflow's `review-invite` reads before it names a guest: it maps the
    handle to a session through its own roster first.

    Measured (s7358, 2026-11-16): `thread_invite(session="s6535-rev")` — a
    handle — was refused with exactly this message, and the reviewer's
    judgement never reached the thread.
    """
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "Plan",
                                                  "text": "draft"}))["thread"]["id"]
        # s1 and s2 are sessions here; "s1-rev" is a handle-shaped name that
        # no session on this daemon answers to.
        res = await req("POST", f"/api/threads/{tid}/guests",
                        {"guest": "s1-rev"}, status=404)
        assert res["error"] == "no session 's1-rev' on this daemon"
        # ...and the real session name still works, so the fence is the name
        # and not the dash.
        ok = await req("POST", f"/api/threads/{tid}/guests", {"guest": "s2"})
        assert ok["added"] is True
    run(tmp_path, scenario, names=("s1", "s2"))


def test_a_message_without_a_mention_reaches_the_owner_alone(tmp_path):
    """claunch-p9wes.1.1: with no mention a thread with guests behaves like
    one without them -- the owner is typed into, the guests read the thread
    later; a guest's message still reaches the owner as advice, and the
    owner's reply reaches nobody."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Design"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s2"})
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s3"})
        assert mgr.sessions["s1"].delivered == []        # the owner invited them itself
        base = {n: len(s.delivered) for n, s in mgr.sessions.items()}   # after the two invite blocks
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "which way?"})
        assert res["delivered"] is True
        assert "guests_delivered" not in res and "mentions" not in res
        assert "  > which way?" in mgr.sessions["s1"].delivered[-1]
        assert len(mgr.sessions["s2"].delivered) == base["s2"] and len(mgr.sessions["s3"].delivered) == base["s3"]
        res = await req("POST", f"/api/threads/{tid}/messages", {"session": "s2", "text": "option B"})
        assert res["message"]["author"] == "guest" and res["message"]["guest"] == "s2"
        o = mgr.sessions["s1"].delivered[-1]
        assert "Guest session s2 (reviewer and advisor) wrote" in o and "  > option B" in o
        assert len(mgr.sessions["s3"].delivered) == base["s3"]        # guests do not hear each other unasked
        counts = {n: len(s.delivered) for n, s in mgr.sessions.items()}
        await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": "going with B"})
        assert {n: len(s.delivered) for n, s in mgr.sessions.items()} == counts
        await req("POST", f"/api/threads/{tid}/close", {"session": "s2"}, status=403)
        await req("POST", f"/api/threads/{tid}/title", {"session": "s2", "title": "x"}, status=403)
        read = await req("GET", f"/api/threads/{tid}?reader=s2")
        assert [m["author"] for m in read["messages"]] == ["user", "guest", "agent"]
    run(tmp_path, scenario, names=("s1", "s2", "s3"))


def test_a_closed_thread_still_delivers_and_keeps_its_replies(tmp_path):
    """claunch-8aw16.16.2: closing a thread changes nothing about delivery.
    A guest's @owner reply in a closed thread is typed into the owner's
    terminal, stays in the closed thread (``new_posts`` grows) and comes back
    in the read; the owner's @guest reply reaches the guest the same way.
    Only the person's own message reopens the thread."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Design"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s2"})
        await req("POST", f"/api/threads/{tid}/close", {"session": "s1"})

        def counts():
            return {n: len(s.delivered) for n, s in mgr.sessions.items()}

        # the guest names the owner: it is typed there and the thread stays closed
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s2", "text": "@s1 닫힌 채로 답합니다"})
        assert res["thread"]["status"] == "closed" and res["thread"]["new_posts"] == 1
        assert res["message"]["author"] == "guest" and res["reopened"] is False
        assert counts() == {**base, "s1": base["s1"] + 1}
        assert "  > @s1 닫힌 채로 답합니다" in mgr.sessions["s1"].delivered[-1]
        read = await req("GET", f"/api/threads/{tid}?reader=s2")
        assert read["thread"]["status"] == "closed"
        assert read["messages"][-1]["body"] == "@s1 닫힌 채로 답합니다"

        # the owner names the guest: it reaches the guest, still closed
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s1", "text": "@s2 닫힌 채로 받았습니다"})
        assert res["thread"]["status"] == "closed" and res["thread"]["new_posts"] == 2
        assert res["guests_delivered"] == {"s2": True}
        assert counts() == {**base, "s2": base["s2"] + 1}
        assert "  > @s2 닫힌 채로 받았습니다" in mgr.sessions["s2"].delivered[-1]

        # ...and the person's own message is the one that reopens it
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "다시 엽니다"})
        assert res["reopened"] is True and res["thread"]["status"] == "open"
        assert res["thread"]["new_posts"] == 0
    run(tmp_path, scenario, names=("s1", "s2"))


def test_mentions_route_a_message_to_the_sessions_it_names(tmp_path):
    """claunch-p9wes.1.1: @<session> names one, @all names the owner and every
    guest; nobody hears its own message, a name that is no participant is
    reported instead of delivered, and @all with names is still one delivery
    each."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Design"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s2"})
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s3"})

        def counts():
            return {n: len(s.delivered) for n, s in mgr.sessions.items()}

        # the user names one guest: it goes there and not to the owner
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "@s2 무게는 어디에 두나요?"})
        assert res["mentions"] == {"all": False, "targets": ["s2"]}
        assert res["guests_delivered"] == {"s2": True} and "delivered" not in res
        g = mgr.sessions["s2"].delivered[-1]
        assert "(you are a guest of session s1 here)" in g and "  > @s2 무게는" in g
        assert "names you with an @-mention" in g and "reviewer and advisor only" in g
        assert counts() == {**base, "s2": base["s2"] + 1}

        # a guest names another guest: that one only, never the owner
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages", {"session": "s2", "text": "@s3 의견 주세요"})
        assert res["guests_delivered"] == {"s3": True} and counts() == {**base, "s3": base["s3"] + 1}
        assert "Guest session s2 named you" in mgr.sessions["s3"].delivered[-1]

        # the owner names a guest: its terminal gets the reply
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": "@s3 확인 부탁"})
        assert res["guests_delivered"] == {"s3": True} and counts() == {**base, "s3": base["s3"] + 1}
        block = mgr.sessions["s3"].delivered[-1]
        assert "Session s1, the owner of this thread, named you" in block and "  > @s3 확인 부탁" in block

        # @all names the owner and every guest
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "@all 모두 봐 주세요"})
        assert res["mentions"] == {"all": True, "targets": ["s1", "s2", "s3"]}
        assert res["delivered"] is True and res["guests_delivered"] == {"s2": True, "s3": True}
        assert counts() == {n: c + 1 for n, c in base.items()}

        # @all from a guest: the owner and the other guest, not itself
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages", {"session": "s2", "text": "@all 정리했습니다"})
        assert counts() == {**base, "s1": base["s1"] + 1, "s3": base["s3"] + 1}
        assert "Guest session s2 (reviewer and advisor) wrote" in mgr.sessions["s1"].delivered[-1]

        # @all with a name is one delivery each, not two
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "@all @s2 하나씩만"})
        assert counts() == {n: c + 1 for n, c in base.items()}
        assert res["guests_delivered"] == {"s2": True, "s3": True}

        # a name that is no participant: reported, delivered to nobody
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "@ghost 봐 주세요"})
        assert res["unknown_mentions"] == ["ghost"] and res["mentions"] == {"all": False, "targets": []}
        assert "delivered" not in res and "guests_delivered" not in res
        assert counts() == base

        # its own name does not bring the message back to the writer
        base = counts()
        await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": "@s1 메모"})
        assert counts() == base

        # an address is not a mention, so the message goes to the owner
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "bob@example.com 에게 물어보세요"})
        assert "mentions" not in res and "unknown_mentions" not in res
        assert counts() == {**base, "s1": base["s1"] + 1}
    run(tmp_path, scenario, names=("s1", "s2", "s3"))


def test_a_failed_delivery_is_reported_in_one_map_for_every_kind_of_session(tmp_path):
    """claunch-lzqdw (the user's request on th-ce0757): a session that could
    not be sent a message says so in the answer, and the owner, a local guest
    and a remote guest all land in the same map -- one shape, not three. The
    owner here is a session the daemon does not have."""
    async def scenario(req, mgr):
        # s1 owns the thread; s0 and s2 are guests, and s0 is one the daemon
        # does not have (a session that ended and was removed while it stayed
        # a guest).
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "T"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s2"})
        with S.ThreadStore(tmp_path / "threads.sqlite3")._write() as db:
            db.execute("INSERT INTO guests (thread, session, invited_by, invited_at)"
                       " VALUES (?, 's0', 's1', '2026-12-09T00:00:00Z')", (tid,))
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "@all 모두"})
        # s0 could not be reached; s2 could
        assert res["delivery"]["s0"] == {"ok": False, "why": "no such session"}
        assert res["delivery"]["s2"] == {"ok": True}
        # the old key still answers per guest, now covering every guest the
        # route named -- an unreachable one included, as False
        assert res["guests_delivered"] == {"s0": False, "s2": True}
    sessions = [FakeSession("s1"), FakeSession("s2")]
    run(tmp_path, scenario, sessions=sessions)


def test_a_delivered_block_names_who_the_message_was_typed_into(tmp_path):
    """claunch-jr04t: every block a thread message is typed in as carries
    one line naming the participants it was typed into and those it was not,
    each with its seat, so the reader can decide whether to forward it. The
    line sits right under the head (the head stays one line for chat_stream)
    and follows the route: no mention -> the owner, @<guest> -> that guest,
    @all -> everyone but the writer."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Design"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s2"})
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s3"})

        def line(name):
            block = mgr.sessions[name].delivered[-1].splitlines()
            assert block[0].startswith("[claunch thread ")
            assert block[1].startswith("  (recipients: ")
            return block[1]

        # the user, no mention: the owner alone; both guests are left out
        await req("POST", f"/api/threads/{tid}/messages", {"text": "which way?"})
        assert line("s1") == ("  (recipients: typed into s1 (owner, you); not typed into s2 (guest), "
                              "s3 (guest) -- they see it only by reading the thread; "
                              "the user reads every message in the pane)")

        # the user names one guest: that guest is told it alone has it
        await req("POST", f"/api/threads/{tid}/messages", {"text": "@s2 어느 쪽?"})
        assert line("s2").startswith("  (recipients: typed into s2 (guest, you); "
                                     "not typed into s1 (owner), s3 (guest)")

        # @all from the user: everyone has it, nobody is left out
        await req("POST", f"/api/threads/{tid}/messages", {"text": "@all 모두"})
        for name, me in (("s1", "s1 (owner, you)"), ("s2", "s2 (guest, you)"), ("s3", "s3 (guest, you)")):
            ln = line(name)
            assert me in ln and "not typed into" not in ln
            assert ln.startswith("  (recipients: typed into s1 (owner")

        # a guest writes to the owner: the writer is in neither list
        await req("POST", f"/api/threads/{tid}/messages", {"session": "s2", "text": "option B"})
        ln = line("s1")
        assert ln.startswith("  (recipients: typed into s1 (owner, you); not typed into s3 (guest)")
        assert "s2" not in ln

        # a guest names the other guest: the owner is listed as not typed into
        await req("POST", f"/api/threads/{tid}/messages", {"session": "s2", "text": "@s3 의견?"})
        ln = line("s3")
        assert ln.startswith("  (recipients: typed into s3 (guest, you); not typed into s1 (owner)")
        assert "s2" not in ln

        # the owner names both guests with @all: both lists skip the owner
        await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": "@all 정리"})
        for name in ("s2", "s3"):
            ln = line(name)
            assert "typed into s2 (guest" in ln and "s3 (guest" in ln
            assert "s1" not in ln and "not typed into" not in ln
    run(tmp_path, scenario, names=("s1", "s2", "s3"))


def test_recipients_line_without_guests_names_only_the_reader():
    from claude_launcher.daemon import threads_api
    thread = {"id": "th-x", "title": "t", "session": "s1", "guests": []}
    assert threads_api.recipients_line(thread, ["s1"], "s1") == (
        "  (recipients: typed into s1 (owner, you); the user reads every message in the pane)")
    assert threads_api.with_recipients("head", "L") == "head\nL"
    assert threads_api.with_recipients("head\nbody", "L") == "head\nL\nbody"


def test_user_mention_keeps_a_guest_message_out_of_the_owner_terminal(tmp_path):
    """claunch-ikcvw: ``@user`` names the person reading the thread and no
    session. A guest writes it to answer the user alone -- with no mention the
    owner would be typed into -- and a body carrying only ``@user`` reaches
    nobody's terminal. It is not an unknown name, and naming a session or
    ``@all`` alongside it still reaches those sessions."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Design"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s2"})
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s3"})

        def counts():
            return {n: len(s.delivered) for n, s in mgr.sessions.items()}

        # a guest answers the user alone: no terminal is typed into
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s2", "text": "@user 결정은 사용자가 하십니다"})
        assert res["mentions"] == {"all": False, "targets": [], "user": True}
        assert "delivered" not in res and "guests_delivered" not in res
        assert "unknown_mentions" not in res
        assert counts() == base
        read = await req("GET", f"/api/threads/{tid}?reader=user")
        assert read["messages"][-1]["body"].startswith("@user 결정은")

        # the same body without the mention still types into the owner
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s2", "text": "결정은 사용자가 하십니다"})
        assert "mentions" not in res and counts() == {**base, "s1": base["s1"] + 1}

        # @user adds no session: a named guest is still reached
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s2", "text": "@user @s3 의견 주세요"})
        assert res["mentions"] == {"all": False, "targets": ["s3"], "user": True}
        assert res["guests_delivered"] == {"s3": True} and counts() == {**base, "s3": base["s3"] + 1}
        assert "unknown_mentions" not in res                 # 'user' is no unknown name

        # @all is the wider claim: it still names the owner and every guest
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s2", "text": "@user @all 정리했습니다"})
        assert res["mentions"] == {"all": True, "targets": ["s1", "s3"], "user": True}
        assert counts() == {**base, "s1": base["s1"] + 1, "s3": base["s3"] + 1}
    run(tmp_path, scenario, names=("s1", "s2", "s3"))


def test_user_mention_stays_the_user_even_with_a_session_named_user(tmp_path):
    """claunch-ikcvw: the alias is reserved. A guest literally named ``user``
    -- or any thread that has one -- must not turn ``@user`` into that
    session's name: the token still names the person reading the thread, and
    the build has to keep that, not only its docs. ``@all`` is a different
    claim and still reaches that session, because it is a real participant."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Design"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "user"})

        def counts():
            return {n: len(s.delivered) for n, s in mgr.sessions.items()}

        # @user names the person, not the guest of that name
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s1", "text": "@user 이건 사용자에게만"})
        assert res["mentions"] == {"all": False, "targets": [], "user": True}
        assert "guests_delivered" not in res and counts() == base
        assert "unknown_mentions" not in res

        # @all is every participant, and that guest is one of them
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s1", "text": "@all 모두 봐 주세요"})
        assert res["mentions"] == {"all": True, "targets": ["user"]}
        assert res["guests_delivered"] == {"user": True}
        assert counts() == {**base, "user": base["user"] + 1}
    run(tmp_path, scenario, names=("s1", "user"))


def test_a_named_guest_that_cannot_take_it_now_says_why(home, tmp_path):
    """claunch-p9wes.1.1: a mention types the message into the guest, and the
    response carries the guest's ``hold`` the way the owner's ``hold`` is
    carried -- a caller that reads "delivered" as "typed into a terminal"
    (mega threads' ledger) has to tell a queued guest from a typed one."""
    from claude_launcher.daemon import thread_notices

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "t"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s2"})
        typed_before = list(mgr.sessions["s2"].delivered)      # the invite block
        mgr.sessions["s2"].exited = True
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "@s2 이어서 봐 주세요"})
        assert res["mentions"] == {"all": False, "targets": ["s2"]}
        assert res["guests_delivered"] == {"s2": True} and res["guests_hold"] == {"s2": "exited"}
        assert "delivered" not in res and mgr.sessions["s2"].delivered == typed_before
        queued = thread_notices.pending("s2")
        assert len(queued) == 1 and "이어서 봐 주세요" in queued[0]["text"]
        assert queued[0]["thread"] == tid

        # a live guest has nothing in the way, so no hold is reported
        mgr.sessions["s2"].exited = False
        before = len(mgr.sessions["s2"].delivered)
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "@s2 확인 부탁"})
        assert res["guests_delivered"] == {"s2": True} and "guests_hold" not in res
        assert len(mgr.sessions["s2"].delivered) == before + 1
        assert "@s2 확인 부탁" in mgr.sessions["s2"].delivered[-1]
    run(tmp_path, scenario)


def test_a_guest_delivery_that_raises_is_not_swallowed(home, tmp_path, caplog):
    """claunch-0ccn4.1: the guest path ran off the loop, so every guest
    delivery raised "no running event loop" and ``except Exception: pass``
    ate it. The daemon log showed only a never-awaited warning; the thread
    row said the message was accepted.

    What this pins is the *reporting* half: a delivery that raises is on the
    record (an ERROR line naming the session) and the thread row says
    ``False`` rather than claiming the message went in. The typing half --
    that a worker-thread delivery is actually typed -- is
    ``tests/test_pending_deliveries.py::
    test_a_delivery_from_a_worker_thread_is_still_typed``, which drives the
    real ``queue_delivery``; this test replaces it with a raising double on
    purpose, so it never observes a message arriving.
    """
    import logging

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "t"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s2"})
        before = len(mgr.sessions["s2"].delivered)

        # The real handler path: mention_delivery reaches queue_delivery
        # through asyncio.to_thread. The fake below is a plain double and
        # would pass either way, so it stands in for a session that raises
        # the way the real one raised off the loop.
        def off_loop(text, **kwargs):
            raise RuntimeError("no running event loop")

        original = mgr.sessions["s2"].queue_delivery
        mgr.sessions["s2"].queue_delivery = off_loop
        with caplog.at_level(logging.ERROR):
            res = await req("POST", f"/api/threads/{tid}/messages",
                            {"text": "@s2 확인 부탁"})
        mgr.sessions["s2"].queue_delivery = original

        assert res["guests_delivered"] == {"s2": False}
        assert len(mgr.sessions["s2"].delivered) == before
        # The failure is on the record now. Before, the swallow left nothing:
        # the only trace in the daemon log was Python's own never-awaited
        # warning from deep inside asyncio.
        raised = [r for r in caplog.records
                  if r.levelno >= logging.ERROR and "delivering to s2 raised" in r.getMessage()]
        assert raised, [r.getMessage() for r in caplog.records]

    run(tmp_path, scenario)


def test_a_guest_is_removed_or_leaves(tmp_path):
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "Plan"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"guest": "s2"})
        await req("POST", f"/api/threads/{tid}/guests", {"guest": "s3"})
        res = await req("POST", f"/api/threads/{tid}/guests/s2/remove", {})
        assert res["removed"] is True and res["delivered"] is True
        assert "no longer a guest" in mgr.sessions["s2"].delivered[-1]
        await req("POST", f"/api/threads/{tid}/messages", {"session": "s2", "text": "x"}, status=403)
        n = len(mgr.sessions["s3"].delivered)
        res = await req("POST", f"/api/threads/{tid}/guests/s3/remove", {"session": "s3"})
        assert "delivered" not in res and len(mgr.sessions["s3"].delivered) == n   # leaving is not announced back
        await req("POST", f"/api/threads/{tid}/guests/s3/remove", {}, status=404)
        assert (await req("GET", "/api/threads?session=s3"))["guest_threads"] == []
    run(tmp_path, scenario, names=("s1", "s2", "s3"))


def test_an_ended_guest_leaves_its_threads(tmp_path):
    # claunch-tee5g: the exit hook drops the session from every thread it was a guest in.
    # claunch-p9wes.1: each thread says so, and each owner is told once.
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "Plan"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"guest": "s2"})
        await req("POST", f"/api/threads/{tid}/guests", {"guest": "s3"})
        before = len(mgr.sessions["s1"].delivered)
        for hook in mgr.exit_hooks:
            hook(mgr.sessions["s2"])
        got = (await req("GET", f"/api/threads/{tid}"))["thread"]["guests"]
        assert [g["session"] for g in got] == ["s3"]
        read = await req("GET", f"/api/threads/{tid}")
        assert read["messages"][-1]["author"] == "system" and "s2" in read["messages"][-1]["body"]
        told = mgr.sessions["s1"].delivered[before:]
        assert len(told) == 1 and "Guest session s2 ended" in told[0]
        n = len(mgr.sessions["s2"].delivered)
        await req("POST", f"/api/threads/{tid}/messages", {"text": "still there?"})
        assert len(mgr.sessions["s2"].delivered) == n          # no longer typed into
    run(tmp_path, scenario, names=("s1", "s2", "s3"))


def test_a_paused_guest_keeps_its_seat_and_leaves_a_silent_record(tmp_path):
    """claunch-nfj9a: a pause is not an ending. The exit hook keeps the guest
    rows and leaves one silent system message per thread -- stored, typed
    nowhere, no card -- and the settle hooks return the seat when the pause
    becomes an ending."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "Plan"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"guest": "s2"})
        guest = mgr.sessions["s2"]
        guest.paused_at = "2026-12-11T09:00:00+00:00"
        guest.ended_by = {"kind": "daemon", "reason": "usage-limit"}
        guest._fault = {"kind": "usage_limit", "label": "usage limit",
                        "reset": "2026-12-18T00:00:00+00:00", "active": True}
        owner_told = len(mgr.sessions["s1"].delivered)
        guest_told = len(guest.delivered)

        for hook in mgr.exit_hooks:
            hook(guest)
        # The seat is kept, and neither session's terminal was typed into.
        assert [g["session"] for g in (await req("GET", f"/api/threads/{tid}"))["thread"]["guests"]] == ["s2"]
        assert len(mgr.sessions["s1"].delivered) == owner_told
        assert len(guest.delivered) == guest_told
        read = await req("GET", f"/api/threads/{tid}")
        last = read["messages"][-1]
        assert last["author"] == "system" and last["kind"] == "system"
        assert last["data"]["silent"] is True
        assert last["data"]["pause"] == {"session": "s2", "at": guest.paused_at}
        assert "was paused" in last["body"] and "usage limit" in last["body"]

        # The exit hook running again (a restart offering the paused record)
        # writes nothing a second time.
        for hook in mgr.exit_hooks:
            hook(guest)
        again = await req("GET", f"/api/threads/{tid}")
        assert len(again["messages"]) == len(read["messages"])

        # The pause becomes an ending (unpause/archive/remove): the seat goes
        # and the owner hears it once.
        for hook in mgr.settle_hooks:
            hook(guest)
        got = (await req("GET", f"/api/threads/{tid}"))["thread"]["guests"]
        assert got == []
        told = mgr.sessions["s1"].delivered[owner_told:]
        assert len(told) == 1 and "Guest session s2 ended" in told[0]
        # A second settle is a no-op: nothing left to leave or announce.
        for hook in mgr.settle_hooks:
            hook(guest)
        assert len(mgr.sessions["s1"].delivered) == owner_told + 1
    run(tmp_path, scenario, names=("s1", "s2"))


def test_a_settled_session_that_was_not_a_guest_is_a_no_op(tmp_path):
    """The settle hook returns whatever seats are left; a session that was
    never a guest has none, so the call is harmless."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "Plan"}))["thread"]["id"]
        other = mgr.sessions["s2"]                    # never invited anywhere
        for hook in mgr.settle_hooks:
            hook(other)
        assert (await req("GET", f"/api/threads/{tid}"))["thread"]["guests"] == []
    run(tmp_path, scenario, names=("s1", "s2"))


def test_a_kill_settles_the_pause_and_returns_the_seat(tmp_path):
    """claunch-nfj9a (review finding 1): the operator's kill of a paused
    record runs ``SessionManager.unpause``, which clears ``paused_at`` BEFORE
    it runs the settle hooks. The hook must not read that marker, or the seat
    is leaked for good. This walks the real ordering: the marker goes first,
    then the hooks -- so it is red if the hook returns on a missing marker."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "Plan"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"guest": "s2"})
        guest = mgr.sessions["s2"]
        guest.paused_at = "2026-12-11T09:00:00+00:00"
        for hook in mgr.exit_hooks:                  # the pause itself kept the seat
            hook(guest)
        assert [g["session"] for g in (await req("GET", f"/api/threads/{tid}"))["thread"]["guests"]] == ["s2"]
        owner_told = len(mgr.sessions["s1"].delivered)
        # `manager.unpause` order: clear the marker, then settle (manager.py:3084, :3091).
        guest.paused_at = None
        for hook in mgr.settle_hooks:
            hook(guest)
        assert (await req("GET", f"/api/threads/{tid}"))["thread"]["guests"] == []
        told = mgr.sessions["s1"].delivered[owner_told:]
        assert len(told) == 1 and "Guest session s2 ended" in told[0]
    run(tmp_path, scenario, names=("s1", "s2"))


def test_the_user_withdraws_an_ask_and_the_session_is_told(tmp_path):
    """claunch-c6wtt: the pane's 질문 취소 / 재논의 요청 call an unanswered ask
    off instead of answering it. The withdrawal is recorded on the entry and
    a block is typed into the owning session; the entry then refuses an
    answer, and a run gate is refused outright (the run is its owner)."""
    async def scenario(req, mgr):
        res = await req("POST", "/api/threads", {"session": "s1", "title": "Landing"})
        tid = res["thread"]["id"]
        ask = await req("POST", f"/api/threads/{tid}/asks", {"session": "s1", "text": "이대로 갈까요?"})
        seq = ask["message"]["seq"]

        await req("POST", f"/api/threads/{tid}/asks/{seq}/withdraw", {"session": "s9", "text": "x"}, status=403)
        await req("POST", f"/api/threads/{tid}/asks/{seq}/withdraw", {"kind": "rediscuss"}, status=400)
        await req("POST", f"/api/threads/{tid}/asks/{seq}/withdraw", {"kind": "nope"}, status=400)

        out = await req("POST", f"/api/threads/{tid}/asks/{seq}/withdraw",
                        {"kind": "rediscuss", "text": "다시 설계해 주세요"})
        assert out["message"]["data"]["withdrawal"]["kind"] == "rediscuss"
        block = mgr.sessions["s1"].delivered[-1]
        assert block.startswith(f'{threads_api.PREFIX} {tid} "Landing"]')
        assert "withdrew your ask and wants to discuss it again" in block
        assert "  > 다시 설계해 주세요" in block

        await req("POST", f"/api/threads/{tid}/asks/{seq}/answer", {"decision": "approve"}, status=409)
        await req("POST", f"/api/threads/{tid}/asks/{seq}/withdraw", {"kind": "cancel"}, status=409)

        # a plain cancel needs no comment, and says so in the block
        other = await req("POST", f"/api/threads/{tid}/asks", {"session": "s1", "text": "다른 질문"})
        got = await req("POST", f"/api/threads/{tid}/asks/{other['message']['seq']}/withdraw", {})
        assert got["message"]["data"]["withdrawal"]["kind"] == "cancel"
        assert "withdrew your ask instead of answering it" in mgr.sessions["s1"].delivered[-1]

        read = await req("GET", f"/api/threads/{tid}")
        assert read["messages"][-2]["data"]["withdrawal"]["kind"] == "rediscuss"
        assert read["messages"][-2]["data"]["answer"] is None
    run(tmp_path, scenario)


def test_the_asking_session_withdraws_its_ask_quietly(tmp_path):
    """claunch-8aw16.14: the session that asked calls its ask off with a
    reason, naming the entry by its message id (the only name the MCP tools
    hand out). The withdrawal says it was the agent's; nothing is typed back
    into the session and no notice is queued (the user's decision
    d-notify: quiet). Another session, a missing reason and an unknown id
    are refused."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Landing"}))["thread"]["id"]
        ask = await req("POST", f"/api/threads/{tid}/asks", {"session": "s1", "text": "이대로 갈까요?"})
        mid, seq = ask["message"]["id"], ask["message"]["seq"]
        before = len(mgr.sessions["s1"].delivered)

        await req("POST", f"/api/threads/{tid}/asks/{mid}/withdraw", {"session": "s1"}, status=400)
        await req("POST", f"/api/threads/{tid}/asks/{mid}/withdraw",
                  {"session": "s2", "text": "x"}, status=403)
        await req("POST", f"/api/threads/{tid}/asks/m-00000000/withdraw",
                  {"session": "s1", "text": "x"}, status=404)

        out = await req("POST", f"/api/threads/{tid}/asks/{mid}/withdraw",
                        {"session": "s1", "kind": "cancel", "text": "다른 경로로 답을 얻음"})
        wd = out["message"]["data"]["withdrawal"]
        assert (wd["kind"], wd["text"], wd["by"]) == ("cancel", "다른 경로로 답을 얻음", "agent")
        assert "delivered" not in out
        assert len(mgr.sessions["s1"].delivered) == before        # not typed back to the asker

        await req("POST", f"/api/threads/{tid}/asks/{seq}/answer", {"decision": "approve"}, status=409)
        read = await req("GET", f"/api/threads/{tid}")
        assert read["messages"][-1]["data"]["withdrawal"]["by"] == "agent"
    run(tmp_path, scenario, names=("s1", "s2"))


def test_the_user_stops_an_asks_nudges(tmp_path):
    """claunch-8aw16.2: an unanswered ask is re-announced on a fibonacci
    schedule; the card's 「nudge 끄기」 calls that off through the route. Only
    the user stops them (a session pressing it is refused), and an ask already
    answered or withdrawn has nothing left to nudge."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Nudge"}))["thread"]["id"]
        ask = await req("POST", f"/api/threads/{tid}/asks", {"session": "s1", "text": "이대로 갈까요?"})
        seq = ask["message"]["seq"]
        assert ask["message"]["data"]["nudge"]["count"] == 0, "a new ask has a schedule, nothing sent"

        await req("POST", f"/api/threads/{tid}/asks/{seq}/nudge-stop", {"session": "s1"}, status=403)
        out = await req("POST", f"/api/threads/{tid}/asks/{seq}/nudge-stop", {})
        assert out["message"]["data"]["nudge"]["stopped_at"] is not None

        # stopping twice is the same state; the question still waits
        again = await req("POST", f"/api/threads/{tid}/asks/{seq}/nudge-stop", {})
        assert again["message"]["data"]["nudge"]["stopped_at"] == out["message"]["data"]["nudge"]["stopped_at"]
        assert again["message"]["data"]["answer"] is None

        other = await req("POST", f"/api/threads/{tid}/asks", {"session": "s1", "text": "다른 질문"})
        oseq = other["message"]["seq"]
        await req("POST", f"/api/threads/{tid}/asks/{oseq}/answer", {"decision": "approve"})
        await req("POST", f"/api/threads/{tid}/asks/{oseq}/nudge-stop", {}, status=409)
        third = await req("POST", f"/api/threads/{tid}/asks", {"session": "s1", "text": "세 번째"})
        await req("POST", f"/api/threads/{tid}/asks/{third['message']['seq']}/withdraw", {"kind": "cancel"})
        await req("POST", f"/api/threads/{tid}/asks/{third['message']['seq']}/nudge-stop", {}, status=409)
    run(tmp_path, scenario)


def test_the_rail_is_gzipped_when_the_client_accepts_it(tmp_path, monkeypatch):
    """claunch-d5yp4.1: the rail rode the relay uplink raw on every dashboard
    tick (1.6 MB, a five-second poll). It now asks the daemon's JSON answer
    path to compress: a client that accepts gzip gets a deflated answer, one
    that asks for identity gets the same bytes uncompressed.

    ``JSON_GZIP_MIN`` is lowered so a small test rail crosses the size the
    daemon compresses above -- the live 1.6 MB answer is far past it either
    way, and the property under test is that this route reaches the
    compressing helper. Read raw (``auto_decompress=False``) so the test sees
    the encoding the daemon chose rather than what aiohttp undoes for it."""
    from claude_launcher.daemon import api as api_mod
    monkeypatch.setattr(api_mod, "JSON_GZIP_MIN", 0)

    async def scenario(req, mgr):
        await req("POST", "/api/threads", {"to": "s1", "title": "t", "text": "hello"})

        import gzip as _gzip
        async with ClientSession(auto_decompress=False) as raw:
            gz = await raw.get(req.base_url + "api/threads/rail",
                               headers={"Accept-Encoding": "gzip"})
            assert gz.status == 200
            assert gz.headers.get("Content-Encoding") == "gzip"
            gz_body = await gz.read()

            # An explicit `identity`: aiohttp's default Accept-Encoding asks
            # for gzip, so a plain GET would be compressed too.
            plain = await raw.get(req.base_url + "api/threads/rail",
                                  headers={"Accept-Encoding": "identity"})
            assert plain.status == 200
            assert plain.headers.get("Content-Encoding") in (None, "identity")
            plain_body = await plain.read()

        assert gz_body != plain_body
        assert json.loads(_gzip.decompress(gz_body)) == json.loads(plain_body)
    run(tmp_path, scenario)


def test_the_rail_says_when_the_nudge_read_failed(tmp_path, monkeypatch):
    """claunch-8aw16.2 review: the dashboard takes a nudge card down for an
    ask missing from the rail's answer, so a failed nudge read must say so
    (``nudges_error``) rather than answer with an empty list -- an error is
    not the ask having settled."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Nudge"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/asks", {"session": "s1", "text": "이대로 갈까요?"})
        rail = await req("GET", "/api/threads/rail")
        assert rail["nudges_error"] is False and "s1" in rail["sessions"]

        def boom(self, **_kw):
            raise S.ThreadError("nudges unreadable")

        monkeypatch.setattr(S.ThreadStore, "rail_nudges", boom)
        rail = await req("GET", "/api/threads/rail")
        assert rail["nudges_error"] is True
        assert "nudges" not in rail["sessions"]["s1"]
    run(tmp_path, scenario)


def test_the_rail_leaves_out_a_card_for_a_session_that_ended(tmp_path):
    """claunch-dq4e5: a nudge card belongs to the session that asked. When
    that session ends (here: fails on its own), the next rail poll leaves its
    card out -- the request path re-asks the category every answer, so no
    tick and no thread write is needed, and an ``unchanged`` answer carries
    the filtered list. A running session's card keeps its count."""
    async def scenario(req, mgr):
        st = S.ThreadStore(tmp_path / "threads.sqlite3")
        for name in ("s1", "s2"):
            tid = (await req("POST", "/api/threads",
                             {"session": name, "title": "Nudge"}))["thread"]["id"]
            await req("POST", f"/api/threads/{tid}/asks",
                      {"session": name, "text": "이대로 갈까요?"})
        assert len(ask_nudge.tick(st, now=time.time() + S.NUDGE_BASE + 1)) == 2

        rail = await req("GET", "/api/threads/rail")
        assert set(rail["nudges"]) == {"s1", "s2"}
        counts = {name: rows[0]["count"] for name, rows in rail["nudges"].items()}
        assert counts == {"s1": 1, "s2": 1}

        # The asking session ends by itself; the threads store is not touched.
        mgr.sessions["s1"].exited = True
        mgr.sessions["s1"].failed_at = time.time()
        again = await req("GET", f"/api/threads/rail?since={rail['stamp']}")
        assert again.get("unchanged") is True
        assert "s1" not in again["nudges"], "a failed session's card is down"
        assert again["nudges"]["s2"][0]["count"] == counts["s2"], "the live card keeps its count"
    run(tmp_path, scenario)


def test_a_run_gate_cannot_be_withdrawn_in_the_thread(tmp_path):
    """claunch-c6wtt: a gate entry's question belongs to the run -- calling it
    off here would leave the run waiting with no card to answer it on."""
    _gate_run(tmp_path, ["askme"])

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Gate"}))["thread"]["id"]
        st = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)
        (ask,) = st["asks"]
        posted = await req("POST", f"/api/threads/{tid}/asks",
                           {"session": "s1", "gate": ask["ask"], "cwd": str(tmp_path)})
        out = await req("POST", f"/api/threads/{tid}/asks/{posted['message']['seq']}/withdraw",
                        {"kind": "cancel"}, status=400)
        assert "run gate" in out["error"]
        assert mgr.sessions["s1"].delivered == []
    run(tmp_path, scenario)


def test_the_agent_asks_in_a_thread_and_the_user_answers(tmp_path):
    """claunch-etw0s: thread_ask posts a kind 'ask' entry (typed back to
    nobody -- the agent wrote it), the pane's answer is recorded on the
    entry and typed into the owning session as one thread block."""
    async def scenario(req, mgr):
        res = await req("POST", "/api/threads", {"session": "s1", "title": "Landing", "text": "준비됐습니다"})
        tid = res["thread"]["id"]

        ask = await req("POST", f"/api/threads/{tid}/asks", {"session": "s1", "text": "이대로 착지할까요?"})
        m = ask["message"]
        assert m["kind"] == "ask" and m["data"]["type"] == "approve"
        assert mgr.sessions["s1"].delivered == []        # its own ask is not typed back
        assert "delivered" not in ask

        await req("POST", f"/api/threads/{tid}/asks", {"text": "user cannot ask"}, status=400)
        await req("POST", f"/api/threads/{tid}/asks", {"session": "s1", "text": "", "type": "approve"},
                  status=400)
        await req("POST", f"/api/threads/{tid}/asks", {"session": "s1", "text": "x", "type": "choice"},
                  status=400)
        await req("POST", f"/api/threads/{tid}/asks",
                  {"session": "s1", "text": "x", "type": "choice", "choices": ["only"]}, status=400)

        answered = await req("POST", f"/api/threads/{tid}/asks/{m['seq']}/answer",
                             {"decision": "approve", "text": "go"})
        assert answered["message"]["data"]["answer"]["decision"] == "approve"
        block = mgr.sessions["s1"].delivered[-1]
        assert block.startswith(f'{threads_api.PREFIX} {tid} "Landing"]')
        assert "answered your ask" in block and "decision: approved" in block and "  > go" in block

        await req("POST", f"/api/threads/{tid}/asks/{m['seq']}/answer", {"decision": "deny"}, status=409)
        await req("POST", f"/api/threads/{tid}/asks/{m['seq']}/answer", {"decision": "approve"},
                  status=409)
        await req("POST", f"/api/threads/{tid}/asks/{m['seq']}/answer",
                  {"decision": "approve", "session": "s1"}, status=403)

        read = await req("GET", f"/api/threads/{tid}")
        assert read["messages"][-1]["data"]["answer"]["text"] == "go"
    run(tmp_path, scenario)


def test_a_choice_ask_and_the_open_ask_bound(tmp_path):
    async def scenario(req, mgr):
        res = await req("POST", "/api/threads", {"session": "s1", "title": "Pick one"})
        tid = res["thread"]["id"]
        ask = await req("POST", f"/api/threads/{tid}/asks",
                        {"session": "s1", "text": "어느 쪽?", "type": "choice",
                         "choices": ["a", "b"], "extra": "ignored"})
        seq = ask["message"]["seq"]
        await req("POST", f"/api/threads/{tid}/asks/{seq}/answer", {"decision": "c"}, status=400)
        out = await req("POST", f"/api/threads/{tid}/asks/{seq}/answer", {"decision": "a"})
        assert out["message"]["data"]["answer"]["decision"] == "a"

        for i in range(S.MAX_OPEN_ASKS):
            await req("POST", f"/api/threads/{tid}/asks", {"session": "s1", "text": f"q{i}"})
        await req("POST", f"/api/threads/{tid}/asks", {"session": "s1", "text": "one too many"},
                  status=400)
    run(tmp_path, scenario)


def test_the_list_carries_the_waiting_asks(tmp_path):
    """claunch-6djkn: GET /api/threads carries the session's unanswered asks,
    one row each, with the thread's title and the message's id/seq -- what the
    pane's ask tab draws and what it scrolls to. An answered ask leaves the
    list on the next read, the same read that frees its slot in the bound."""
    async def scenario(req, mgr):
        res = await req("POST", "/api/threads", {"session": "s1", "title": "Ship"})
        tid = res["thread"]["id"]
        ask = await req("POST", f"/api/threads/{tid}/asks",
                        {"session": "s1", "text": "첫 줄\n둘째 줄", "type": "approve"})
        seq = ask["message"]["seq"]
        # A choice ask's options ride the list (claunch-6djkn.2): the card
        # answers in place, so the options it needs come with the row.
        pick = await req("POST", f"/api/threads/{tid}/asks",
                         {"session": "s1", "text": "고르세요", "type": "choice",
                          "choices": ["a", "b"]})
        listed = await req("GET", "/api/threads?session=s1")
        asks = listed["asks"]
        assert len(asks) == 2
        assert (asks[0]["thread"], asks[0]["seq"], asks[0]["title"], asks[0]["type"]) == (
            tid, seq, "Ship", "approve")
        assert asks[0]["id"] == ask["message"]["id"]
        assert asks[0]["text"] == "첫 줄"
        assert asks[0]["at"] and asks[0]["gate"] is None
        assert asks[0]["choices"] == [] and asks[1]["choices"] == ["a", "b"]
        await req("POST", f"/api/threads/{tid}/asks/{seq}/answer", {"decision": "approve"})
        await req("POST", f"/api/threads/{tid}/asks/{pick['message']['seq']}/answer",
                  {"decision": "b"})
        assert (await req("GET", "/api/threads?session=s1"))["asks"] == []
    run(tmp_path, scenario)


def test_a_guest_cannot_ask_in_a_thread(tmp_path):
    """claunch-etw0s rework (reviewer s1389-rev): only the thread's owner
    asks -- a guest's ask would be unanswerable (store.answer takes the
    agent's asks only), so h_ask refuses before the entry exists."""
    async def scenario(req, mgr):
        res = await req("POST", "/api/threads", {"to": "s1", "title": "Review me"})
        tid = res["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"guest": "s2"})
        out = await req("POST", f"/api/threads/{tid}/asks", {"session": "s2", "text": "advice?"},
                        status=403)
        assert "guest" in out["error"]
        await req("POST", f"/api/threads/{tid}/asks", {"session": "s1", "text": "owner asks"})
        read = await req("GET", f"/api/threads/{tid}")
        assert [m for m in read["messages"] if m["kind"] == "ask"][0]["author"] == "agent"
    run(tmp_path, scenario)


def test_asking_in_an_unknown_thread_is_a_404_not_a_500(tmp_path):
    """claunch-etw0s rework (reviewer s1389-rev): the owner check reads the
    thread outside call(), so an unknown thread's ask must map the store's
    NotFound to 404 itself -- otherwise the ThreadError reaches the
    middleware and the route 500s."""
    async def scenario(req, mgr):
        out = await req("POST", "/api/threads/th-nope/asks", {"session": "s1", "text": "anyone?"},
                        status=404)
        assert "th-nope" in out["error"]
    run(tmp_path, scenario)


# --------------------------------------------------------------------------- #
# fork mode (claunch-uaxp8): the thread starts in a copy of the session's
# conversation, the copy owns it, and the origin is seated as its guest.
# --------------------------------------------------------------------------- #

def test_fork_mode_opens_the_thread_in_a_copy_and_seats_the_origin_as_guest(tmp_path, monkeypatch):
    """The user checks fork mode: a quick-fork `<origin>-qf<n>` is started, the
    thread is written under the copy's name with the origin as its guest, the
    first message is typed into the copy, and the answer names the copy so the
    pane can follow it."""
    from claude_launcher import spawn as spawn_mod
    from claude_launcher.daemon import api as api_mod

    monkeypatch.setattr(spawn_mod, "can_fork", lambda definition: True)
    seen = {}

    async def scenario(req, mgr):
        async def fake_stage(request, parent, body, **kw):
            seen.update(body)
            made = FakeSession(body["name"])
            mgr.sessions[body["name"]] = made
            return {"session": {"name": body["name"]}, "origin": parent,
                    "marker": "--- forked from here ---",
                    "forked_at": "2026-10-23T00:00:00+00:00"}

        monkeypatch.setattr(api_mod, "stage_quick_fork", fake_stage)
        res = await req("POST", "/api/threads",
                        {"to": "s1", "title": "Design", "text": "why json?", "fork": True})
        tid = res["thread"]["id"]
        # The name is the quick-fork rule, and the fork is told what it owns.
        assert seen["name"] == "s1-qf1"
        assert tid in seen["task"], "the fork's opening names the thread it owns"
        assert "copy of s1's conversation" in seen["task"] and "s1 is a guest" in seen["task"]
        assert res["thread"]["session"] == "s1-qf1"
        assert [g["session"] for g in res["thread"]["guests"]] == ["s1"]
        assert res["fork"] == {**res["fork"], "session": "s1-qf1", "origin": "s1", "thread": tid}
        # The message goes to the copy; the origin is not typed into.
        assert res["delivered"] is True
        assert "why json?" in mgr.sessions["s1-qf1"].delivered[-1]
        assert mgr.sessions["s1"].delivered == []
        # The origin lists it apart, as a guest thread; the copy owns it.
        origin = await req("GET", "/api/threads?session=s1")
        assert origin["threads"] == [] and [t["id"] for t in origin["guest_threads"]] == [tid]
        copy = await req("GET", "/api/threads?session=s1-qf1")
        assert [t["id"] for t in copy["threads"]] == [tid]
    run(tmp_path, scenario, names=("s1",))


def test_fork_mode_can_keep_the_thread_with_the_origin_and_seat_the_copy_as_guest(tmp_path, monkeypatch):
    """``fork_owner: "origin"`` (claunch-x0q1f): the origin keeps the thread
    and does the work, the quick-fork sits in it as a guest to investigate and
    review. The first message is typed into the origin, with a line naming the
    copy; the copy's opening is a guest's brief; the answer says which side
    owns it so the pane stays put."""
    from claude_launcher import spawn as spawn_mod
    from claude_launcher.daemon import api as api_mod

    monkeypatch.setattr(spawn_mod, "can_fork", lambda definition: True)
    seen = {}

    async def scenario(req, mgr):
        async def fake_stage(request, parent, body, **kw):
            seen.update(body)
            mgr.sessions[body["name"]] = FakeSession(body["name"])
            return {"session": {"name": body["name"]}, "origin": parent}

        monkeypatch.setattr(api_mod, "stage_quick_fork", fake_stage)
        res = await req("POST", "/api/threads",
                        {"to": "s1", "title": "Review", "text": "is the cache right?",
                         "fork": True, "fork_owner": "origin"})
        tid = res["thread"]["id"]
        assert seen["name"] == "s1-qf1"
        assert res["thread"]["session"] == "s1"
        assert [g["session"] for g in res["thread"]["guests"]] == ["s1-qf1"]
        assert res["fork"] == {**res["fork"], "session": "s1-qf1", "origin": "s1", "thread": tid,
                               "owner": "origin"}
        # The copy is briefed as a guest: read, advise, do not do the work.
        assert f"You are a guest in thread {tid}, which s1 owns" in seen["task"]
        assert "thread_read" in seen["task"] and "no edits, commits" in seen["task"]
        # The origin is typed into, and told who sits beside it.
        assert res["delivered"] is True
        typed = mgr.sessions["s1"].delivered[-1]
        assert "is the cache right?" in typed and "s1-qf1, a copy of your conversation" in typed
        assert mgr.sessions["s1-qf1"].delivered == []
        origin = await req("GET", "/api/threads?session=s1")
        assert [t["id"] for t in origin["threads"]] == [tid]
        copy = await req("GET", "/api/threads?session=s1-qf1")
        assert copy["threads"] == [] and [t["id"] for t in copy["guest_threads"]] == [tid]
    run(tmp_path, scenario, names=("s1",))


def test_fork_owner_is_checked_and_needs_fork_mode(tmp_path, monkeypatch):
    """An unknown ``fork_owner`` and one sent without ``fork`` are refused with
    the reason, not dropped; nothing is written. Leaving it out keeps the copy
    as the owner (claunch-uaxp8's behaviour)."""
    from claude_launcher import spawn as spawn_mod
    from claude_launcher.daemon import api as api_mod

    monkeypatch.setattr(spawn_mod, "can_fork", lambda definition: True)
    staged = []

    async def scenario(req, mgr):
        async def fake_stage(request, parent, body, **kw):
            staged.append(body["name"])
            mgr.sessions[body["name"]] = FakeSession(body["name"])
            return {"session": {"name": body["name"]}, "origin": parent}

        monkeypatch.setattr(api_mod, "stage_quick_fork", fake_stage)
        out = await req("POST", "/api/threads",
                        {"to": "s1", "title": "x", "fork": True, "fork_owner": "both"}, status=400)
        assert "fork_owner must be one of copy, origin" in out["error"]
        out = await req("POST", "/api/threads", {"to": "s1", "title": "x", "fork_owner": "origin"}, status=400)
        assert "needs fork: true" in out["error"]
        assert staged == [] and (await req("GET", "/api/threads?session=s1"))["threads"] == []
        res = await req("POST", "/api/threads", {"to": "s1", "title": "x", "fork": True, "fork_owner": "copy"})
        assert res["thread"]["session"] == "s1-qf1" and res["fork"]["owner"] == "copy"
    run(tmp_path, scenario, names=("s1",))


def test_fork_mode_refuses_a_thread_about_a_qa_question(tmp_path, monkeypatch):
    """A QA question belongs to the origin and the thread will belong to the
    copy, so the two cannot be the same thread -- refused, nothing written."""
    from claude_launcher import spawn as spawn_mod
    from claude_launcher.daemon import api as api_mod

    monkeypatch.setattr(spawn_mod, "can_fork", lambda definition: True)
    called = []

    async def scenario(req, mgr):
        async def fake_stage(request, parent, body, **kw):
            called.append(body)
            return {}

        monkeypatch.setattr(api_mod, "stage_quick_fork", fake_stage)
        out = await req("POST", "/api/threads",
                        {"to": "s1", "title": "qa-12345678: plan", "qa": "qa-12345678", "fork": True},
                        status=400)
        assert "cannot be forked" in out["error"]
        assert called == []
        assert (await req("GET", "/api/threads?session=s1"))["threads"] == []
    run(tmp_path, scenario, names=("s1",))


def test_fork_mode_is_the_users_and_needs_a_forkable_live_session(tmp_path, monkeypatch):
    """A session may not fork itself into a thread (that is deep_think's job),
    an exited session cannot be copied, and a session with no conversation on
    disk has nothing to copy -- each refused with its reason, nothing written."""
    from claude_launcher import spawn as spawn_mod

    async def scenario(req, mgr):
        monkeypatch.setattr(spawn_mod, "can_fork", lambda definition: True)
        out = await req("POST", "/api/threads", {"session": "s1", "title": "x", "fork": True}, status=400)
        assert "fork is the user's" in out["error"]

        mgr.sessions["s1"].exited = True
        out = await req("POST", "/api/threads", {"to": "s1", "title": "x", "fork": True}, status=400)
        assert "exited" in out["error"]

        mgr.sessions["s1"].exited = False
        monkeypatch.setattr(spawn_mod, "can_fork", lambda definition: False)
        out = await req("POST", "/api/threads", {"to": "s1", "title": "x", "fork": True}, status=400)
        assert "no conversation to copy" in out["error"]
        assert (await req("GET", "/api/threads?session=s1"))["threads"] == []

        mgr.spawn_blocked = ["spawning is disabled (spawn.enabled)"]
        monkeypatch.setattr(spawn_mod, "can_fork", lambda definition: True)
        out = await req("POST", "/api/threads", {"to": "s1", "title": "x", "fork": True}, status=400)
        assert "spawning is disabled" in out["error"]
    run(tmp_path, scenario, names=("s1",))


def test_a_refused_fork_leaves_no_thread_and_forkable_says_why(tmp_path, monkeypatch):
    """The fork can still refuse after the thread is written (a name taken
    between the two writes, a spawn gate): the thread goes with it, so a
    refused fork never leaves a thread nobody owns."""
    from claude_launcher import spawn as spawn_mod
    from claude_launcher.daemon import api as api_mod

    monkeypatch.setattr(spawn_mod, "can_fork", lambda definition: True)

    async def scenario(req, mgr):
        async def fake_stage(request, parent, body, **kw):
            raise api_mod.QuickForkError(403, "spawning is disabled (spawn.enabled)")

        monkeypatch.setattr(api_mod, "stage_quick_fork", fake_stage)
        out = await req("POST", "/api/threads", {"to": "s1", "title": "x", "fork": True}, status=403)
        assert "spawning is disabled" in out["error"]
        assert (await req("GET", "/api/threads?session=s1-qf1"))["threads"] == []

        # The pane's checkbox asks the same question the route refuses on.
        doc = await req("GET", "/api/threads/forkable?session=s1")
        assert doc == {"session": "s1", "ok": True, "why": ""}
        monkeypatch.setattr(spawn_mod, "can_fork", lambda definition: False)
        doc = await req("GET", "/api/threads/forkable?session=s1")
        assert doc["ok"] is False and "no conversation to copy" in doc["why"]
        doc = await req("GET", "/api/threads/forkable?session=ghost")
        assert doc["ok"] is False and "no session" in doc["why"]
        await req("GET", "/api/threads/forkable", status=400)
    run(tmp_path, scenario, names=("s1",))


def test_a_user_message_is_resent_and_reverted(tmp_path):
    """claunch-tpbqz: the pane's resend re-types a stored user message into
    the sessions its mentions name, down the same route as the post, and
    records the mark on the message; a revert is that resend with the
    message marked and a note in the block to disregard the earlier copy."""

    async def scenario(req, mgr):
        res = await req("POST", "/api/threads", {"to": "s1", "title": "T", "text": "잘 도착했나?"})
        tid, seq = res["thread"]["id"], res["message"]["seq"]
        assert len(mgr.sessions["s1"].delivered) == 1

        again = await req("POST", f"/api/threads/{tid}/messages/{seq}/resend", {})
        assert again["delivered"] is True and again["hold"] is None
        assert len(mgr.sessions["s1"].delivered) == 2
        assert "wrote in this thread" in mgr.sessions["s1"].delivered[-1]
        assert len(again["message"]["data"]["resent_at"]) == 1
        assert "reverted_at" not in again["message"]["data"]

        back = await req("POST", f"/api/threads/{tid}/messages/{seq}/revert", {})
        assert back["delivered"] is True
        assert len(mgr.sessions["s1"].delivered) == 3
        assert "disregard the earlier copy" in mgr.sessions["s1"].delivered[-1]
        assert back["message"]["data"]["reverted_at"]
        assert len(back["message"]["data"]["resent_at"]) == 2

        # A resend moves no read cursor: the owner's agent_read stays where a
        # reader=s1 read put it.
        read = await req("GET", f"/api/threads/{tid}?reader=s1")
        assert read["thread"]["agent_read"] == seq
        await req("POST", f"/api/threads/{tid}/messages/{seq}/resend", {})
        after = await req("GET", f"/api/threads/{tid}")
        assert after["thread"]["agent_read"] == seq

        # Who may not, and what cannot be resent.
        await req("POST", f"/api/threads/{tid}/messages/{seq}/resend", {"session": "s1"}, status=403)
        await req("POST", f"/api/threads/{tid}/messages/{seq}/revert", {"session": "s1"}, status=403)
        await req("POST", f"/api/threads/{tid}/messages/9999/resend", {}, status=404)
        await req("POST", f"/api/threads/{tid}/messages/abc/resend", {}, status=400)
        reply = await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": "agent words"})
        agent_seq = reply["message"]["seq"]
        before = len(mgr.sessions["s1"].delivered)
        await req("POST", f"/api/threads/{tid}/messages/{agent_seq}/resend", {}, status=403)
        assert len(mgr.sessions["s1"].delivered) == before

    run(tmp_path, scenario)


def test_a_resent_message_follows_its_mentions(tmp_path):
    """A message that named a guest is resent to the guest alone, the way it
    was delivered the first time (claunch-p9wes.1.1, claunch-tpbqz)."""

    async def scenario(req, mgr):
        res = await req("POST", "/api/threads", {"to": "s1", "title": "T", "text": " opener"})
        tid = res["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"guest": "s2"})
        s1_before = len(mgr.sessions["s1"].delivered)
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "@s2 이것 좀 봐줘"})
        seq = res["message"]["seq"]
        assert res["guests_delivered"] == {"s2": True}
        assert len(mgr.sessions["s1"].delivered) == s1_before   # the mention routed it to the guest alone
        assert len(mgr.sessions["s2"].delivered) == 2           # the invite block, then the named message

        again = await req("POST", f"/api/threads/{tid}/messages/{seq}/resend", {})
        assert len(mgr.sessions["s1"].delivered) == s1_before   # the resend takes the same route
        assert len(mgr.sessions["s2"].delivered) == 3
        assert "you are a guest of session s1 here" in mgr.sessions["s2"].delivered[-1]

    run(tmp_path, scenario)


def test_a_resent_message_keeps_the_paths_of_its_images_and_files(tmp_path):
    """claunch-sp0ut: a resend/revert rebuilds the block from the stored
    message, and what ``record_delivery`` returns is the message itself --
    ``call``'s attach pass only reaches a ``{"message": ...}`` envelope. So
    the rebuilt block read ``img["path"]`` off a stored record that has none
    (a 500 on every resend of an image message) while ``_file_lines``
    silently dropped the attachment lines of a message with files."""

    def stage_file(name="capture.utrace", body=b"a pretend trace"):
        from claude_launcher.daemon import uploads

        writer = uploads.stage_writer(name)
        writer.write(body)
        return writer.finish().id

    async def scenario(req, mgr):
        from claude_launcher.daemon import thread_images, uploads

        image, file_id = _stage(), stage_file()
        res = await req("POST", "/api/threads", {"to": "s1", "title": "Perf", "text": "look",
                                                 "images": [image], "files": [file_id]})
        tid, seq = res["thread"]["id"], res["message"]["seq"]
        kept = str(thread_images.folder() / image)
        file_path = str(uploads.thread_dir() / file_id / "capture.utrace")
        first = mgr.sessions["s1"].delivered[-1]
        assert kept in first and file_path in first

        # The resend answers 200 (500 before the fix) and the block carries
        # both the image's path and the attachment line.
        again = await req("POST", f"/api/threads/{tid}/messages/{seq}/resend", {})
        block = mgr.sessions["s1"].delivered[-1]
        assert "attached 1 image(s)" in block and f"  - {kept}" in block
        assert f"[claunch attachment] capture.utrace (15 B) {file_path}" in block
        # The answer says where the files are, the way a post's answer does.
        assert again["message"]["images"][0]["path"] == kept
        assert again["message"]["files"][0]["path"] == file_path

        # A revert is the same rebuilt block, with its note.
        back = await req("POST", f"/api/threads/{tid}/messages/{seq}/revert", {})
        block = mgr.sessions["s1"].delivered[-1]
        assert "disregard the earlier copy" in block
        assert f"  - {kept}" in block and file_path in block
        assert back["message"]["data"]["reverted_at"]

    run(tmp_path, scenario)


def test_a_resend_to_an_exited_session_queues_its_own_notice(home, tmp_path):
    """claunch-tpbqz (review): the notice journal dedupes on a record with the
    id existing at all -- a settled one included -- so a resend rides its own
    attempt id (<tid>:m<seq>:r<k>) and lands in the durable queue again after
    the original notice failed or was sent. A target whose notice did not get
    in says so in hold instead of calling it queued."""
    from claude_launcher.daemon import thread_notices

    async def scenario(req, mgr):
        res = await req("POST", "/api/threads", {"to": "s1", "title": "T", "text": "first"})
        tid, seq = res["thread"]["id"], res["message"]["seq"]
        s1 = mgr.sessions["s1"]
        s1.exited, s1.held_at = True, None
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "lost on the way"})
        seq2 = res["message"]["seq"]
        assert res["delivered"] is True and res["hold"] == "exited"
        nid = f"{tid}:m{seq2}"
        queued = thread_notices.pending("s1")
        assert [q["notice"] for q in queued] == [nid] and "lost on the way" in queued[0]["text"]

        # The original attempt settles failed; a resend must re-queue under
        # its own attempt id, not be swallowed by the dedupe.
        thread_notices._settle("s1", nid, "notice_failed", "failed", queued[0]["text"])
        assert thread_notices.pending("s1") == []
        again = await req("POST", f"/api/threads/{tid}/messages/{seq2}/resend", {})
        assert again["delivered"] is True and again["hold"] == "exited"
        rid = f"{tid}:m{seq2}:r1"
        queued = thread_notices.pending("s1")
        assert [q["notice"] for q in queued] == [rid] and "lost on the way" in queued[0]["text"]

        # A sent notice is settled too -- the next attempt still gets its own id.
        thread_notices._settle("s1", rid, "notice_sent", "sent", queued[0]["text"])
        assert thread_notices.pending("s1") == []
        again = await req("POST", f"/api/threads/{tid}/messages/{seq2}/revert", {})
        assert [q["notice"] for q in thread_notices.pending("s1")] == [f"{tid}:m{seq2}:r2"]
        assert "disregard the earlier copy" in thread_notices.pending("s1")[0]["text"]
        assert again["message"]["data"]["reverted_at"]

    run(tmp_path, scenario)


def test_a_resend_whose_notice_cannot_be_queued_reports_exited_unqueued(home, tmp_path):
    """claunch-tpbqz.1: hold must not call a queue entry what the journal
    does not hold. The reachable shape is the journal's dedupe swallow:
    queue() returns True because a record with the attempt id already exists
    -- a settled one -- without writing a queued record, so the response
    says delivered but pending() is empty, and the exited target is
    reported hold "exited-unqueued" (owner and named guest alike). A
    queue() that outright returns False is a different shape: deliver()
    passes that falseness through as delivered False and hold None."""
    from claude_launcher.daemon import thread_notices

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "T", "text": "first"}))["thread"]["id"]
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "lost on the way"})
        seq = res["message"]["seq"]
        s1 = mgr.sessions["s1"]
        s1.exited, s1.held_at = True, None
        # The first resend's attempt id (<tid>:m<seq>:r1) is consumed by a
        # settled record: queue() will call it recorded while the durable
        # queue stays empty.
        thread_notices._settle("s1", f"{tid}:m{seq}:r1", "notice_sent", "sent", "lost on the way")
        again = await req("POST", f"/api/threads/{tid}/messages/{seq}/resend", {})
        assert again["delivered"] is True and again["hold"] == "exited-unqueued"
        assert thread_notices.pending("s1") == []

        # The same downgrade names a guest whose notice did not get in.
        await req("POST", f"/api/threads/{tid}/guests", {"guest": "s2"})
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "@s2 도와줘"})
        seq2 = res["message"]["seq"]
        mgr.sessions["s2"].exited = True
        thread_notices._settle("s2", f"{tid}:m{seq2}:r1", "notice_sent", "sent", "@s2 도와줘")
        again = await req("POST", f"/api/threads/{tid}/messages/{seq2}/resend", {})
        assert again["guests_hold"] == {"s2": "exited-unqueued"}
        assert thread_notices.pending("s2") == []

    run(tmp_path, scenario)


def test_a_resend_whose_notice_queue_refuses_reports_not_delivered(home, tmp_path, monkeypatch):
    """claunch-tpbqz.1.1: queue() returning False -- the notice not recorded
    at all -- is the other shape of 'the queue did not take it'. deliver()
    passes that falseness through as delivered False and hold None, and the
    pane reads delivered === false as its '전달하지 못했습니다' line
    (web/static/threads-pane.js). The journal holds no record, so hold must
    not name a queue state the journal does not have either."""
    from claude_launcher.daemon import thread_notices
    monkeypatch.setattr(thread_notices, "queue", lambda *a, **k: False)

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "T", "text": "first"}))["thread"]["id"]
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "lost on the way"})
        seq = res["message"]["seq"]
        s1 = mgr.sessions["s1"]
        s1.exited, s1.held_at = True, None
        again = await req("POST", f"/api/threads/{tid}/messages/{seq}/resend", {})
        assert again["delivered"] is False and again["hold"] is None
        assert thread_notices.requests("s1") == []

        # The same falseness names a guest whose notice did not get in.
        await req("POST", f"/api/threads/{tid}/guests", {"guest": "s2"})
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "@s2 도와줘"})
        seq2 = res["message"]["seq"]
        mgr.sessions["s2"].exited = True
        again = await req("POST", f"/api/threads/{tid}/messages/{seq2}/resend", {})
        assert again["guests_delivered"] == {"s2": False}
        assert "guests_hold" not in again
        assert thread_notices.requests("s2") == []

    run(tmp_path, scenario)


def test_a_resend_after_its_notice_settled_still_gets_its_own_queue_slot(home, tmp_path):
    """claunch-tpbqz.1.1 (dedupe-swallow investigation): the settled-:r1
    record the exited-unqueued test seeds by hand cannot arise on the product
    path -- a resend's attempt id is minted from resent_at's length after
    record_delivery appends, so ids grow monotonically and flush only settles
    ids a queue() already wrote. The reachable loss-and-retry flow is: resend
    queues :r1, a respawn flushes it (settled sent), the message is still
    lost, the user resends -- and the retry must land in the queue under its
    own :r2, never swallowed by the settled :r1. This pins that invariant so
    a future id-scheme change cannot silently reopen the swallow."""
    from claude_launcher.daemon import thread_notices

    class Flushable:
        def __init__(self, name):
            self.sdef = SimpleNamespace(name=name)
            self.exited = False
            self.typed = []

        async def deliver(self, text, *, wait_for_draft=False):
            self.typed.append(text)
            return True

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "T", "text": "first"}))["thread"]["id"]
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "lost on the way"})
        seq = res["message"]["seq"]
        s1 = mgr.sessions["s1"]
        s1.exited, s1.held_at = True, None

        again = await req("POST", f"/api/threads/{tid}/messages/{seq}/resend", {})
        assert again["delivered"] is True and again["hold"] == "exited"
        assert [q["notice"] for q in thread_notices.pending("s1")] == [f"{tid}:m{seq}:r1"]

        # A respawn flush types the notice and settles it -- the product path
        # that produces a settled record for a resend attempt id.
        s1.exited = False
        assert await thread_notices.flush(Flushable("s1")) == 1
        assert [(r["notice"], r["status"]) for r in thread_notices.requests("s1")] == [
            (f"{tid}:m{seq}:r1", "sent")]
        assert thread_notices.pending("s1") == []

        # The message is still lost (the pane cannot know the harness took
        # it), so the user resends: the settled :r1 must not swallow :r2.
        s1.exited = True
        again = await req("POST", f"/api/threads/{tid}/messages/{seq}/resend", {})
        assert again["delivered"] is True and again["hold"] == "exited"
        assert [q["notice"] for q in thread_notices.pending("s1")] == [f"{tid}:m{seq}:r2"]

    run(tmp_path, scenario)


# -- a cflow run gate posted into a thread (claunch-1kd6q) -------------------

def _gate_run(tmp_path, body, scope="s1", *, force=False):
    """A live v2 run in ``tmp_path`` (scope ``s1`` unless given) whose body is
    ``body``. ``force`` replaces the run already in that slot, as a restart
    does (claunch-52tf7's restarted-slot test).

    A ``choose`` node is a body item with its own id (as in a compiled chart),
    not a task key; ``askme`` is a task that parks on a person's ask."""
    flow = {"cflow": 2, "name": "gates", "returns": {"ok": {}},
            "nodes": {"askme": {"ask": {"prompt": "approve?", "otherwise": "human"}}},
            "body": body}
    chart = cflow_frontend.compile_text(json.dumps(flow, ensure_ascii=False))
    cflow_runtime.start(chart, caps={}, now=1_000.0, cwd=str(tmp_path), scope=scope, force=force)


#: A choice only the person can take.
_PICKME = {"id": "pickme", "choose": {
    "chooser": "user", "prompt": "which?",
    "options": {"a": {"then": [{"return": "ok"}]}, "b": {"then": [{"return": "ok"}]}}}}


def test_an_ask_gate_is_posted_and_the_answer_moves_the_run(tmp_path):
    """claunch-1kd6q: thread_ask(gate=...) posts the run's own ask -- its
    description and buttons come from the run -- and the user's press answers
    the run through the person path the run panel uses."""
    _gate_run(tmp_path, ["askme"])

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Gate"}))["thread"]["id"]
        st = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)
        (ask,) = st["asks"]
        posted = await req("POST", f"/api/threads/{tid}/asks",
                           {"session": "s1", "gate": ask["ask"], "cwd": str(tmp_path)})
        m = posted["message"]
        assert m["kind"] == "ask" and m["data"]["type"] == "approve"
        assert m["data"]["gate"]["ask"] == ask["ask"]
        assert m["data"]["gate"]["prompt"] == "approve?" and m["data"]["gate"]["result"] is None
        assert "approve?" in m["body"] and "cflow2 런" in m["body"]
        assert mgr.sessions["s1"].delivered == []          # its own gate post is not typed back

        read = await req("GET", f"/api/threads/{tid}")
        gate = read["messages"][-1]["data"]["gate"]
        assert gate["state"] == "open"                     # the run still waits on it

        out = await req("POST", f"/api/threads/{tid}/asks/{m['seq']}/answer",
                        {"decision": "approve", "text": "go"})
        receipt = out["message"]["data"]["gate"]["result"]
        assert receipt["kind"] == "ask" and receipt["run_status"] == "running"
        assert out["message"]["data"]["answer"]["decision"] == "approve"
        st = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)
        assert [t["label"] for t in st["tasks"]] == ["askme"]
        block = mgr.sessions["s1"].delivered[-1]
        assert "answered the cflow2 gate you posted" in block and "the run took it" in block

        await req("POST", f"/api/threads/{tid}/asks/{m['seq']}/answer", {"decision": "deny"}, status=409)
        read = await req("GET", f"/api/threads/{tid}")
        assert read["messages"][-1]["data"]["gate"]["state"] == "answered"

        # a gate ask takes its text from the run; free-form fields are refused
        await req("POST", f"/api/threads/{tid}/asks",
                  {"session": "s1", "gate": ask["ask"], "text": "x"}, status=400)
        await req("POST", f"/api/threads/{tid}/asks",
                  {"session": "s1", "gate": "ask2-nope", "cwd": str(tmp_path)}, status=400)
    run(tmp_path, scenario)


def test_a_gate_whose_option_is_named_approve_is_answerable_from_the_thread(tmp_path):
    """claunch-q8wgu: an ask with ``options`` may offer one named ``approve``
    (improv-worker-v2's landing-channel-join-gate does). ``thread_gates.apply``
    folded that name into the approval default, so the run refused the press
    the thread card itself offered ("is a decision: name an option ..."). An
    answer the ask names is that option; only a name it does not offer reads
    as the card's shorthand."""
    flow = {"cflow": 2, "name": "gates", "returns": {"ok": {}, "no-join": {}},
            "nodes": {"askme": {"ask": {"prompt": "join?", "otherwise": "human",
                                        "options": {"approve": {"outcome": "ok"},
                                                    "reject": {"outcome": "no-join"}}}}},
            "body": ["askme"]}
    chart = cflow_frontend.compile_text(json.dumps(flow, ensure_ascii=False))
    cflow_runtime.start(chart, caps={}, now=1_000.0, cwd=str(tmp_path), scope="s1")

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Gate"}))["thread"]["id"]
        (ask,) = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)["asks"]
        m = (await req("POST", f"/api/threads/{tid}/asks",
                       {"session": "s1", "gate": ask["ask"], "cwd": str(tmp_path)}))["message"]
        assert m["data"]["type"] == "choice" and m["data"]["choices"] == ["approve", "reject"]

        out = await req("POST", f"/api/threads/{tid}/asks/{m['seq']}/answer",
                        {"decision": "approve", "text": "join it"})
        receipt = out["message"]["data"]["gate"]["result"]
        assert receipt["kind"] == "ask" and receipt["decision"] == "approve"
        assert receipt["run_status"] == "done"
        st = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)
        assert st["outcome"] == "ok"
    run(tmp_path, scenario)


def test_a_user_choice_gate_and_one_answered_elsewhere(tmp_path):
    """claunch-1kd6q: a `chooser: user` choice is posted with its options, and
    a gate the person answered in the run panel stops offering buttons here
    (the read annotates it) while a press on it is refused."""
    _gate_run(tmp_path, [_PICKME])

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Pick"}))["thread"]["id"]
        st = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)
        (choice,) = st["choices"]
        posted = await req("POST", f"/api/threads/{tid}/asks",
                           {"session": "s1", "gate": choice["instance"], "cwd": str(tmp_path)})
        m = posted["message"]
        assert m["data"]["type"] == "choice" and m["data"]["choices"] == ["a", "b"]
        assert m["data"]["gate"]["kind"] == "choice"

        # answered in the run panel instead: the entry says so on the next read
        cflow_runtime.select(choice["instance"], "a", caller=cflow_runtime.CALLER_USER,
                             cwd=str(tmp_path), scope="s1")
        read = await req("GET", f"/api/threads/{tid}")
        assert read["messages"][-1]["data"]["gate"]["state"] == "closed"
        out = await req("POST", f"/api/threads/{tid}/asks/{m['seq']}/answer",
                        {"decision": "b"}, status=409)
        assert out["error"]
        # nothing was recorded on the entry: the person's press never landed
        assert read["messages"][-1]["data"]["answer"] is None
    run(tmp_path, scenario)


def test_a_closed_gate_ask_leaves_the_waiting_lists(tmp_path):
    """claunch-8aw16.1: an ask whose gate the run no longer waits on is not in
    the 「답변 대기」 list or count, while the card inside the thread stays and
    keeps saying the gate was handled.

    The message itself has no answer -- the person answered the run, not the
    thread -- so the database's predicate alone kept it counted. The run is the
    authority, and the read that draws the card and the lists that count it now
    ask the same judgement."""
    _gate_run(tmp_path, [_PICKME])

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Pick"}))["thread"]["id"]
        plain = await req("POST", f"/api/threads/{tid}/asks", {"session": "s1", "text": "free?"})
        st = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)
        (choice,) = st["choices"]
        gated = await req("POST", f"/api/threads/{tid}/asks",
                          {"session": "s1", "gate": choice["instance"], "cwd": str(tmp_path)})

        # while the run still waits on it: both the list and the count carry it
        listed = await req("GET", "/api/threads?session=s1")
        assert [a["seq"] for a in listed["asks"]] == [plain["message"]["seq"], gated["message"]["seq"]]
        assert listed["asks"][1]["gate"] is not None
        ix = {t["id"]: t for t in (await req("GET", "/api/threads/index?session=s1"))["threads"]}
        assert ix[tid]["open_asks"] == 2 and ix[tid]["open_ask_id"]

        # answered in the run panel instead: the run no longer waits on it
        cflow_runtime.select(choice["instance"], "a", caller=cflow_runtime.CALLER_USER,
                             cwd=str(tmp_path), scope="s1")
        listed = await req("GET", "/api/threads?session=s1")
        assert [a["seq"] for a in listed["asks"]] == [plain["message"]["seq"]]
        ix = {t["id"]: t for t in (await req("GET", "/api/threads/index?session=s1"))["threads"]}
        assert ix[tid]["open_asks"] == 1
        assert ix[tid]["open_ask_id"] == plain["message"]["id"]
        # the card inside the thread is still there, and says the gate was handled
        read = await req("GET", f"/api/threads/{tid}")
        assert read["messages"][-1]["data"]["gate"]["state"] == "closed"
        # the plain ask is untouched by the change
        assert read["messages"][-2]["data"].get("gate") is None
    run(tmp_path, scenario)


def test_an_unreadable_run_keeps_the_gate_ask_counted(tmp_path, monkeypatch):
    """claunch-8aw16.1 review (s7448-16): a run this host cannot read is
    ``unknown``, so the ask stays in the 「답변 대기」 list and count.

    The status read takes no lock (``tick=False``), so a driver writing state
    at that moment can raise. Folding that into ``closed`` would drop a
    question that may still be open from every aggregate the person uses, and
    the card would say the gate was handled when nobody knows it was."""
    _gate_run(tmp_path, [_PICKME])

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Pick"}))["thread"]["id"]
        st = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)
        (choice,) = st["choices"]
        gated = await req("POST", f"/api/threads/{tid}/asks",
                          {"session": "s1", "gate": choice["instance"], "cwd": str(tmp_path)})

        def boom(*a, **kw):
            raise RuntimeError("run state is being written")

        monkeypatch.setattr(thread_gates.cflow_runtime, "status", boom)
        listed = await req("GET", "/api/threads?session=s1")
        assert [a["seq"] for a in listed["asks"]] == [gated["message"]["seq"]]
        ix = {t["id"]: t for t in (await req("GET", "/api/threads/index?session=s1"))["threads"]}
        assert ix[tid]["open_asks"] == 1 and ix[tid]["open_ask_id"] == gated["message"]["id"]
        read = await req("GET", f"/api/threads/{tid}")
        assert read["messages"][-1]["data"]["gate"]["state"] == "unknown"
    run(tmp_path, scenario)


# -- the run-state read behind the gate judgement is reused (claunch-52tf7) ---

def _reads(monkeypatch):
    """Count the real run status reads ``staes_of`` makes, without changing
    what they return. Returns the list the count goes in."""
    calls = []
    real = thread_gates.cflow_runtime.status

    def counted(*a, **kw):
        calls.append(kw.get("scope") or (a[1] if len(a) > 1 else a))
        return real(*a, **kw)

    monkeypatch.setattr(thread_gates.cflow_runtime, "status", counted)
    return calls


def test_a_poll_reuses_the_run_state_it_read_before(tmp_path, monkeypatch):
    """claunch-52tf7: the pane asks ``GET /api/threads/index`` every 3 s, and
    each ask used to read every waiting run again -- 55 reads (4.0 s) for the
    100 open gate asks the issue measured. Two polls with nothing changed read
    each run once, and both answers come out the same."""
    _gate_run(tmp_path, [_PICKME])

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Pick"}))["thread"]["id"]
        st = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)
        (choice,) = st["choices"]
        await req("POST", f"/api/threads/{tid}/asks",
                  {"session": "s1", "gate": choice["instance"], "cwd": str(tmp_path)})
        thread_gates.clear_run_state_cache()

        calls = _reads(monkeypatch)
        first = await req("GET", "/api/threads/index?session=s1")
        after_first = len(calls)
        second = await req("GET", "/api/threads/index?session=s1")
        assert after_first >= 1                              # the first poll read it
        assert len(calls) == after_first                     # the second did not
        assert first == second
        assert {t["id"]: t for t in first["threads"]}[tid]["open_asks"] == 1
    run(tmp_path, scenario)


def _judged(monkeypatch):
    """Count the calls to the gate judgement (``states_of``), without changing
    what it answers."""
    calls = []
    real = thread_gates.states_of

    def counted(gates):
        calls.append(len(gates))
        return real(gates)

    monkeypatch.setattr(thread_gates, "states_of", counted)
    return calls


def test_an_unchanged_index_poll_does_not_judge_the_gates(tmp_path, monkeypatch):
    """claunch-6vnkx: the pane's poll judged every open gate ask against its
    run (3.4-6.0 s cold) before ``since`` was compared. A poll whose stamp
    still holds is answered without that judgement; once the cached run state
    ages out, the same stamp gets the whole answer again (claunch-52tf7's
    ceiling, kept)."""
    _gate_run(tmp_path, [_PICKME])

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Pick"}))["thread"]["id"]
        (choice,) = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)["choices"]
        await req("POST", f"/api/threads/{tid}/asks",
                  {"session": "s1", "gate": choice["instance"], "cwd": str(tmp_path)})

        calls = _judged(monkeypatch)
        ix = await req("GET", "/api/threads/index?session=s1")
        assert len(calls) == 1 and ix["stamp"]
        same = await req("GET", f"/api/threads/index?session=s1&since={ix['stamp']}")
        assert same == {"unchanged": True, "stamp": ix["stamp"]}
        assert len(calls) == 1                               # answered before the gate read

        clock = [thread_gates._clock()]
        monkeypatch.setattr(thread_gates, "_clock", lambda: clock[0])
        clock[0] += thread_gates.RUN_STATE_MAX_AGE           # the cached run state aged out
        whole = await req("GET", f"/api/threads/index?session=s1&since={ix['stamp']}")
        assert "unchanged" not in whole and len(calls) == 2
        assert whole == ix                                   # the run answered as before
        again = await req("GET", f"/api/threads/index?session=s1&since={ix['stamp']}")
        assert again["unchanged"] is True and len(calls) == 2
    run(tmp_path, scenario)


def test_a_gate_settled_in_the_run_moves_the_index_stamp(tmp_path):
    """claunch-6vnkx: the store's stamp aggregates the threads table, and a
    gate answered in the run panel writes no thread -- so the old stamp held
    and a poll with it was told "unchanged" while the 「답변 대기」 count was
    one too high. The index's stamp covers the gate state too: the next poll
    with the old stamp gets the whole answer, without the settled ask."""
    _gate_run(tmp_path, [_PICKME])

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Pick"}))["thread"]["id"]
        (choice,) = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)["choices"]
        await req("POST", f"/api/threads/{tid}/asks",
                  {"session": "s1", "gate": choice["instance"], "cwd": str(tmp_path)})
        for query in ("session=s1", ""):
            ix = await req("GET", f"/api/threads/index?{query}")
            assert {t["id"]: t for t in ix["threads"]}[tid]["open_asks"] == 1
        old = ix["stamp"]
        assert (await req("GET", f"/api/threads/index?since={old}"))["unchanged"] is True

        cflow_runtime.select(choice["instance"], "a", caller=cflow_runtime.CALLER_USER,
                             cwd=str(tmp_path), scope="s1")
        moved = await req("GET", f"/api/threads/index?since={old}")
        assert "unchanged" not in moved and moved["stamp"] != old
        assert {t["id"]: t for t in moved["threads"]}[tid]["open_asks"] == 0
        assert (await req("GET", f"/api/threads/index?since={moved['stamp']}"))["unchanged"] is True
    run(tmp_path, scenario)


def test_an_index_answer_with_an_unreadable_run_is_not_promised_unchanged(tmp_path, monkeypatch):
    """claunch-6vnkx: an ``unknown`` gate (a run read that raised) keeps its
    ask counted and is retried on the next poll; a stamp that let that poll
    short-circuit would keep the failed read until something else moved."""
    _gate_run(tmp_path, [_PICKME])

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Pick"}))["thread"]["id"]
        (choice,) = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)["choices"]
        await req("POST", f"/api/threads/{tid}/asks",
                  {"session": "s1", "gate": choice["instance"], "cwd": str(tmp_path)})
        cflow_runtime.select(choice["instance"], "a", caller=cflow_runtime.CALLER_USER,
                             cwd=str(tmp_path), scope="s1")
        thread_gates.clear_run_state_cache()
        real = thread_gates.cflow_runtime.status

        def boom(*a, **kw):
            raise RuntimeError("run state is being written")

        monkeypatch.setattr(thread_gates.cflow_runtime, "status", boom)
        failed = await req("GET", "/api/threads/index?session=s1")
        assert {t["id"]: t for t in failed["threads"]}[tid]["open_asks"] == 1
        monkeypatch.setattr(thread_gates.cflow_runtime, "status", real)
        read = await req("GET", f"/api/threads/index?session=s1&since={failed['stamp']}")
        assert "unchanged" not in read
        assert {t["id"]: t for t in read["threads"]}[tid]["open_asks"] == 0
    run(tmp_path, scenario)


def test_a_run_that_moves_is_read_again_on_the_next_poll(tmp_path, monkeypatch):
    """The reuse is bounded by the run's own files, not a clock: when the run
    answers the gate in the panel, the next poll reads it and the 「답변 대기」
    list drops the ask (claunch-8aw16.1's judgement, kept -- claunch-52tf7)."""
    _gate_run(tmp_path, [_PICKME])

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Pick"}))["thread"]["id"]
        st = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)
        (choice,) = st["choices"]
        await req("POST", f"/api/threads/{tid}/asks",
                  {"session": "s1", "gate": choice["instance"], "cwd": str(tmp_path)})
        thread_gates.clear_run_state_cache()

        calls = _reads(monkeypatch)
        listed = await req("GET", "/api/threads?session=s1")
        assert [a["gate"] is not None for a in listed["asks"]] == [True]
        before = len(calls)

        # the person answers in the run panel: a write to the run, not to this
        # process's cache -- the next poll must see it
        cflow_runtime.select(choice["instance"], "a", caller=cflow_runtime.CALLER_USER,
                             cwd=str(tmp_path), scope="s1")
        listed = await req("GET", "/api/threads?session=s1")
        assert listed["asks"] == []
        assert len(calls) > before                           # read again, not reused
    run(tmp_path, scenario)


def test_a_run_restarted_in_the_same_slot_is_read_again(tmp_path):
    """claunch-52tf7 review (s7458 condition 2): the cache is keyed by
    ``(cwd, scope)`` and holds no run id, so a slot whose run restarted must
    still be seen -- it is, because the restart rewrites the state the
    signature is taken from."""
    _gate_run(tmp_path, [_PICKME])

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Pick"}))["thread"]["id"]
        first_run = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)["run"]
        (choice,) = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)["choices"]
        await req("POST", f"/api/threads/{tid}/asks",
                  {"session": "s1", "gate": choice["instance"], "cwd": str(tmp_path)})
        listed = await req("GET", "/api/threads?session=s1")
        assert [a["gate"] is not None for a in listed["asks"]] == [True]

        # a second run in the same slot: new run id, the old choice is gone
        _gate_run(tmp_path, ["askme"], force=True)
        restarted = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)["run"]
        assert restarted != first_run
        listed = await req("GET", "/api/threads?session=s1")
        assert listed["asks"] == []                          # the old gate is closed
        ix = {t["id"]: t for t in (await req("GET", "/api/threads/index?session=s1"))["threads"]}
        assert ix[tid]["open_asks"] == 0
    run(tmp_path, scenario)


def test_an_unchanged_list_poll_does_not_judge_the_gates(tmp_path, monkeypatch):
    """claunch-6vnkx: the list poll judged every open gate ask against its run
    before it could say whether anything had changed -- the 「답변 대기」 cards
    and the rows came out of the same step. A poll whose cheap cursor still
    holds is now answered without that judgement and without the rows; once
    the cached run state ages out, the same cursor gets the whole answer again
    (claunch-52tf7's ceiling, kept)."""
    _gate_run(tmp_path, [_PICKME])

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Pick"}))["thread"]["id"]
        (choice,) = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)["choices"]
        await req("POST", f"/api/threads/{tid}/asks",
                  {"session": "s1", "gate": choice["instance"], "cwd": str(tmp_path)})

        calls = _judged(monkeypatch)
        full = await req("GET", "/api/threads?session=s1")
        assert len(calls) == 1 and full["rev"]
        same = await req("GET", f"/api/threads?session=s1&since={full['rev']}")
        assert same == {"session": "s1", "rev": full["rev"], "unchanged": True}
        assert len(calls) == 1                               # answered before the gate read

        clock = [thread_gates._clock()]
        monkeypatch.setattr(thread_gates, "_clock", lambda: clock[0])
        clock[0] += thread_gates.RUN_STATE_MAX_AGE           # the cached run state aged out
        whole = await req("GET", f"/api/threads?session=s1&since={full['rev']}")
        assert "unchanged" not in whole and len(calls) == 2
        assert whole == full                                 # the run answered as before
        again = await req("GET", f"/api/threads?session=s1&since={full['rev']}")
        assert again["unchanged"] is True and len(calls) == 2
    run(tmp_path, scenario)


def test_a_gate_settled_in_the_run_moves_the_list_cursor(tmp_path):
    """claunch-6vnkx: a gate answered in the run panel writes no thread, so a
    cursor built from the store alone would hold while the answer's 「답변
    대기」 list changed. The list's cursor covers the gate state too: the next
    poll with the old cursor gets the whole answer, without the settled ask."""
    _gate_run(tmp_path, [_PICKME])

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Pick"}))["thread"]["id"]
        (choice,) = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)["choices"]
        await req("POST", f"/api/threads/{tid}/asks",
                  {"session": "s1", "gate": choice["instance"], "cwd": str(tmp_path)})
        full = await req("GET", "/api/threads?session=s1")
        old = full["rev"]
        assert [a["gate"] is not None for a in full["asks"]] == [True]
        assert (await req("GET", f"/api/threads?session=s1&since={old}"))["unchanged"] is True

        cflow_runtime.select(choice["instance"], "a", caller=cflow_runtime.CALLER_USER,
                             cwd=str(tmp_path), scope="s1")
        moved = await req("GET", f"/api/threads?session=s1&since={old}")
        assert "unchanged" not in moved and moved["rev"] != old
        assert moved["asks"] == []
        assert (await req("GET", f"/api/threads?session=s1&since={moved['rev']}"))["unchanged"] is True
    run(tmp_path, scenario)


def test_a_list_answer_with_an_unreadable_run_is_not_promised_unchanged(tmp_path, monkeypatch):
    """claunch-6vnkx: a run read that raised is retried on the next poll; a
    cursor that let that poll short-circuit would keep the failed read until
    something else moved."""
    _gate_run(tmp_path, [_PICKME])

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Pick"}))["thread"]["id"]
        (choice,) = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)["choices"]
        await req("POST", f"/api/threads/{tid}/asks",
                  {"session": "s1", "gate": choice["instance"], "cwd": str(tmp_path)})
        thread_gates.clear_run_state_cache()
        real = thread_gates.cflow_runtime.status

        def boom(*a, **kw):
            raise RuntimeError("run state is being written")

        monkeypatch.setattr(thread_gates.cflow_runtime, "status", boom)
        failed = await req("GET", "/api/threads?session=s1")
        assert [a["gate"] is not None for a in failed["asks"]] == [True]
        monkeypatch.setattr(thread_gates.cflow_runtime, "status", real)
        read = await req("GET", f"/api/threads?session=s1&since={failed['rev']}")
        assert "unchanged" not in read                       # a failed read is not a promise
        assert [a["gate"] is not None for a in read["asks"]] == [True]
    run(tmp_path, scenario)


def test_a_retopic_is_not_answered_unchanged(tmp_path):
    """claunch-6vnkx review: ``set_topic`` deliberately leaves ``updated_at``
    alone, so a cursor built from the store stamp alone answered "unchanged"
    over a row whose summary the pane draws. The poll's cursor carries the
    topic fields too."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Plan"}))["thread"]["id"]
        full = await req("GET", "/api/threads?session=s1")
        assert full["threads"][0]["topic_summary"] is None
        assert (await req("GET", f"/api/threads?session=s1&since={full['rev']}"))["unchanged"] is True

        await req("POST", f"/api/threads/{tid}/topic", {"session": "s1", "summary": "레일 정렬"})
        moved = await req("GET", f"/api/threads?session=s1&since={full['rev']}")
        assert "unchanged" not in moved and moved["rev"] != full["rev"]
        assert moved["threads"][0]["topic_summary"] == "레일 정렬"
    run(tmp_path, scenario)


def test_a_mute_is_not_answered_unchanged(tmp_path):
    """claunch-6vnkx review: ``set_muted`` leaves ``updated_at`` alone and the
    row draws its muted mark -- the poll's cursor carries ``muted``."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Plan"}))["thread"]["id"]
        full = await req("GET", "/api/threads?session=s1")
        assert full["threads"][0]["muted"] is False

        await req("POST", f"/api/threads/{tid}/mute", {"session": "s1"})
        moved = await req("GET", f"/api/threads?session=s1&since={full['rev']}")
        assert "unchanged" not in moved and moved["threads"][0]["muted"] is True
    run(tmp_path, scenario)


def test_an_agents_read_is_not_answered_unchanged(tmp_path):
    """claunch-6vnkx review: the read path moves ``agent_read`` without
    ``updated_at``, and the row draws the unread count from it."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Plan"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/messages", {"text": "what is the plan?"})
        full = await req("GET", "/api/threads?session=s1")
        assert full["threads"][0]["agent_unread"] == 1

        await req("GET", f"/api/threads/{tid}?reader=s1")      # the agent catches up
        moved = await req("GET", f"/api/threads?session=s1&since={full['rev']}")
        assert "unchanged" not in moved and moved["threads"][0]["agent_unread"] == 0
    run(tmp_path, scenario)


def test_a_local_guests_read_is_not_answered_unchanged(tmp_path):
    """claunch-6vnkx review: a guest's ``read_seq`` moves with no write to the
    thread, and the guest's own list row draws its unread count from it."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Plan"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"guest": "s2"})
        await req("POST", f"/api/threads/{tid}/messages", {"text": "for the guest"})
        full = await req("GET", "/api/threads?session=s2")
        assert full["guest_threads"][0]["guest"]["unread"] == 1

        await req("GET", f"/api/threads/{tid}?reader=s2")
        moved = await req("GET", f"/api/threads?session=s2&since={full['rev']}")
        assert "unchanged" not in moved and moved["guest_threads"][0]["guest"]["unread"] == 0
    run(tmp_path, scenario)


def test_a_nudge_tick_is_not_answered_unchanged(tmp_path):
    """claunch-6vnkx review (s7458 condition): the nudge clock writes an ask's
    count onto its own message row and does not touch the thread, so a cursor
    built from thread writes would hold while the ask card's count moved. The
    poll's cursor carries the open asks' nudge state."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Plan"}))["thread"]["id"]
        ask = (await req("POST", f"/api/threads/{tid}/asks",
                         {"session": "s1", "text": "어느 쪽으로 갈까요?"}))["message"]
        full = await req("GET", "/api/threads?session=s1")
        assert (full["asks"][0]["nudge"] or {}).get("count", 0) == 0

        store = S.ThreadStore(tmp_path / "threads.sqlite3")     # the clock's write
        store.stamp_nudge(tid, ask["seq"], count=1, last_at=1796116000.0, next_at=1796116100.0)
        moved = await req("GET", f"/api/threads?session=s1&since={full['rev']}")
        assert "unchanged" not in moved
        assert moved["asks"][0]["nudge"]["count"] == 1
    run(tmp_path, scenario)


def _as_path(target):
    """The file a read or a sqlite connection names, from a path or a URI.

    A ``file:`` URI is handed to :meth:`Path.from_uri` rather than stripped
    here: it drops the query, decodes the escaping **and knows what a Windows
    file URI looks like**. A hand-rolled strip kept the slash before the
    drive (``file:///C:/x`` -> ``/C:/x``), which the Windows path then read as
    a root-relative name with no drive, so ``resolve()`` put the drive back on
    a path that already had one (``C:\\C:\\t\\...``) and the comparison
    against the real path never matched. That is what made this test red on
    the Windows pool alone (claunch-2kfj8)."""
    text = os.fspath(target)
    if isinstance(text, bytes):
        text = text.decode()
    if text.startswith("file:"):
        return Path.from_uri(text)
    return Path(text)


def _record_opened_reads(monkeypatch, opened):
    """Collect every file the code under test opens while the patch is on.

    ``pathlib`` covers the JSON projections; ``sqlite3.connect`` covers the
    checkpoint, which is opened as a ``file:`` URI
    (:func:`claude_launcher.cflow2.checkpoint.connect`)."""
    real_text, real_bytes, real_open = Path.read_text, Path.read_bytes, Path.open
    real_connect = sqlite3.connect

    def note(target):
        try:
            opened.add(_as_path(target).resolve())
        except (TypeError, ValueError):
            pass

    def read_text(self, *a, **kw):
        note(self)
        return real_text(self, *a, **kw)

    def read_bytes(self, *a, **kw):
        note(self)
        return real_bytes(self, *a, **kw)

    def open_(self, *a, **kw):
        note(self)
        return real_open(self, *a, **kw)

    def connect(target, *a, **kw):
        note(target)
        return real_connect(target, *a, **kw)

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    monkeypatch.setattr(Path, "open", open_)
    monkeypatch.setattr(sqlite3, "connect", connect)


def _assert_opened_are_named(opened, store, where):
    named = {p.resolve() for p in thread_gates._signature_paths(store)}
    assert opened, f"{where}: the probe saw nothing opened -- it is not measuring"
    extra = opened - named
    assert not extra, (
        f"{where}: a status read opened files the signature does not name, so a "
        f"write to them would not be noticed: {sorted(map(str, extra))} -- add "
        "them to thread_gates._signature_paths")


def test_the_signature_covers_the_files_a_status_read_opens(tmp_path, monkeypatch):
    """claunch-52tf7 review: the cache lives on a signature of the run's files,
    so a loader that grows a fourth file would leave a write it forgot unless
    the signature grows with it. Measure the paths a status read *actually
    opens* and require the signature to name every one.

    The earlier version of this test compared ``_signature_paths`` to the same
    four attributes, a tautology that stayed green if the loader opened
    another file. Both loader branches are measured: the checkpoint
    (``load_state``/``load_chart`` prefer it) and the JSON projections
    (a run with no checkpoint)."""
    _gate_run(tmp_path, [_PICKME])
    st = cflow_store.RunStore(str(tmp_path), "s1")

    opened = set()
    with monkeypatch.context() as m:
        _record_opened_reads(m, opened)
        thread_gates.clear_run_state_cache()
        thread_gates.states_of([{"kind": "ask", "ask": "ask2-x",
                                 "cwd": str(tmp_path), "scope": "s1"}])
    _assert_opened_are_named(opened, st, "checkpoint branch")
    # the branch really taken: the modern run has a checkpoint and it is read
    assert st.checkpoint_path.resolve() in opened

    # The other branch: a run with no checkpoint, whose state and chart are
    # read from the JSON projections. They must be named too.
    alt = tmp_path / "no-checkpoint"
    slot = alt / cflow_store.BASE_DIR / "runs" / "s1"
    slot.mkdir(parents=True)
    for name in (cflow_store.STATE_FILE, cflow_store.CHART_FILE):
        (slot / name).write_bytes((st.dir / name).read_bytes())
    alt_store = cflow_store.RunStore(str(alt), "s1")
    assert not alt_store.checkpoint_path.exists()

    opened = set()
    with monkeypatch.context() as m:
        _record_opened_reads(m, opened)
        thread_gates.clear_run_state_cache()
        thread_gates.states_of([{"kind": "ask", "ask": "ask2-y",
                                 "cwd": str(alt), "scope": "s1"}])
    _assert_opened_are_named(opened, alt_store, "projection branch")
    assert alt_store.state_path.resolve() in opened
    assert alt_store.chart_path.resolve() in opened


def test_a_file_appearing_beside_a_run_moves_the_signature(tmp_path):
    """The slot directory is in the signature, so a run that appears where the
    cache remembered none (or a file that lands beside one) is not served from
    the previous answer (claunch-52tf7 review, condition 4)."""
    _gate_run(tmp_path, [_PICKME])
    thread_gates.clear_run_state_cache()
    before = thread_gates._signature(str(tmp_path), "s1")
    thread_gates.states_of([{"kind": "ask", "ask": "ask2-x", "cwd": str(tmp_path),
                             "scope": "s1"}])
    assert thread_gates._signature(str(tmp_path), "s1") == before

    (cflow_store.RunStore(str(tmp_path), "s1").dir / "a-receipt.json").write_text("{}")
    after = thread_gates._signature(str(tmp_path), "s1")
    assert after != before


def test_a_quiet_tick_and_a_journal_append_do_not_move_the_signature(tmp_path):
    """claunch-52tf7 review (s7458): the slot directory is in the signature, so
    a journal append could look like it invalidates every busy run. Measured,
    it does not -- an append to an existing ``journal.jsonl`` moves that file's
    mtime, not the directory's, and a commit that appends rewrites the
    checkpoint too. A clock pass over a run with nothing to do writes nothing
    at all. Both are pinned here, because losing either would turn the reuse
    off for exactly the runs that are alive."""
    _gate_run(tmp_path, ["askme"])
    st = cflow_store.RunStore(str(tmp_path), "s1")
    before = thread_gates._signature(str(tmp_path), "s1")

    cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=True)   # a clock pass
    assert thread_gates._signature(str(tmp_path), "s1") == before

    with open(st.journal_path, "a", encoding="utf-8") as fh:          # an append
        fh.write('{"ts": "2020-01-01T00:00:00.000Z", "event": "probe"}\n')
    assert thread_gates._signature(str(tmp_path), "s1") == before

    # and what a real commit does move is the checkpoint, which is covered
    (ask,) = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)["asks"]
    from claude_launcher.cflow2 import asks as cflow_asks
    cflow_asks.human_approve(ask["instance"], decision=None, decline=False, reason="t",
                             by="user", cwd=str(tmp_path), scope="s1")
    assert thread_gates._signature(str(tmp_path), "s1") != before


def test_a_cached_answer_carries_nothing_computed_from_now(tmp_path, monkeypatch):
    """claunch-52tf7 review (s7458 condition 1): only facts stored on the run
    are kept, so a deadline that passes while the files stand still is still
    computed by the run's own reader on every call."""
    _gate_run(tmp_path, [_PICKME])
    thread_gates.clear_run_state_cache()
    values = []
    real = thread_gates.cflow_runtime.status

    def spy(*a, **kw):
        payload = real(*a, **kw)
        values.append(payload)
        thread_gates._read_run_state(str(tmp_path), "s1")   # the second call hits
        return payload

    monkeypatch.setattr(thread_gates.cflow_runtime, "status", spy)
    readable, live, asks, choices = thread_gates._read_run_state(str(tmp_path), "s1")
    assert readable and live and len(asks) == 0 and len(choices) == 1
    # the cached tuple holds the ids only -- no payload key, no timestamp
    signature, _at, value = thread_gates._RUN_STATE[(str(tmp_path), "s1")]
    assert isinstance(value, tuple) and value == (True, True, frozenset(), frozenset(choices))
    assert all(not isinstance(part, dict) for part in value)


def test_the_run_state_cache_ages_out_even_when_nothing_changed(tmp_path, monkeypatch):
    """claunch-52tf7: :data:`thread_gates.RUN_STATE_MAX_AGE` is the backstop
    for what a stat cannot see (a filesystem that stamps mtime coarser than a
    write). Past it a slot is read again even with an identical signature."""
    _gate_run(tmp_path, [_PICKME])

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Pick"}))["thread"]["id"]
        (choice,) = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)["choices"]
        await req("POST", f"/api/threads/{tid}/asks",
                  {"session": "s1", "gate": choice["instance"], "cwd": str(tmp_path)})
        thread_gates.clear_run_state_cache()

        calls = _reads(monkeypatch)
        clock = [thread_gates._clock()]
        monkeypatch.setattr(thread_gates, "_clock", lambda: clock[0])
        await req("GET", "/api/threads?session=s1")
        before = len(calls)
        clock[0] += thread_gates.RUN_STATE_MAX_AGE / 2
        await req("GET", "/api/threads?session=s1")
        assert len(calls) == before                          # still within the ceiling
        clock[0] += thread_gates.RUN_STATE_MAX_AGE          # now past it
        await req("GET", "/api/threads?session=s1")
        assert len(calls) > before
    run(tmp_path, scenario)


def test_the_cache_does_not_change_what_the_index_answers(tmp_path):
    """claunch-52tf7 완료 기준: the answer is the same with and without the
    reuse -- every field the pane draws compares equal."""
    _gate_run(tmp_path, [_PICKME], scope="s1")
    _gate_run(tmp_path, ["askme"], scope="s2")

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Pick"}))["thread"]["id"]
        plain = await req("POST", f"/api/threads/{tid}/asks", {"session": "s1", "text": "free?"})
        st = cflow_runtime.status(cwd=str(tmp_path), scope="s1", tick=False)
        (choice,) = st["choices"]
        await req("POST", f"/api/threads/{tid}/asks",
                  {"session": "s1", "gate": choice["instance"], "cwd": str(tmp_path)})

        thread_gates.clear_run_state_cache()
        cold = await req("GET", "/api/threads/index")
        warm = await req("GET", "/api/threads/index")          # every slot reused
        thread_gates.clear_run_state_cache()
        cold_again = await req("GET", "/api/threads/index")
        assert warm == cold and cold_again == cold
        row = {t["id"]: t for t in cold["threads"]}[tid]
        assert row["open_asks"] == 2 and row["open_ask_id"] == plain["message"]["id"]
    run(tmp_path, scenario)


# -- the rail is one stored answer between thread writes (claunch-628aj) ------

def _run_shared(tmp_path):
    """``run`` with the daemon's real invalidation rules, handing the scenario
    the store and the cache it also needs."""
    store = S.ThreadStore(tmp_path / "threads.sqlite3")
    shared = shared_reads.SharedReads(60.0)     # long: only a write may drop it

    def helper(scenario):
        async def go():
            mgr = FakeManager([FakeSession(n) for n in ("s1", "s2")])
            app = web.Application(middlewares=[shared_reads.build_middleware()])
            app["manager"] = mgr
            app["shared_reads"] = shared
            threads_api.install(app, store)
            async with TestClient(TestServer(app)) as client:
                async def req(method, path, body=None, status=200):
                    resp = await client.request(method, path, json=body)
                    data = await resp.json()
                    assert resp.status == status, data
                    return data
                await scenario(req, mgr, store, shared)
        asyncio.run(go())

    return helper


def test_the_rail_is_served_from_one_answer_until_a_thread_write(tmp_path):
    """claunch-628aj: the dashboard polls ``GET /api/threads/rail`` and got the
    same 1.4 MB rebuilt every time. Two polls now come from one build, and a
    thread write drops it at once -- so a card is never a poll behind."""
    @_run_shared(tmp_path)
    async def scenario(req, mgr, store, shared):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Rail"}))["thread"]["id"]
        first = await req("GET", "/api/threads/rail")
        second = await req("GET", "/api/threads/rail")
        assert first == second
        assert shared.stats()["routes"]["threads-rail"]["computes"] == 1

        await req("POST", f"/api/threads/{tid}/asks", {"session": "s1", "text": "a question"})
        third = await req("GET", "/api/threads/rail")
        assert third != first
        assert shared.stats()["routes"]["threads-rail"]["computes"] == 2


def test_a_nudge_drops_the_rail_answer_without_a_thread_write(tmp_path):
    """The rail's nudge cards come from the nudge clock's own store writes,
    which never pass through the HTTP middleware; the clock drops the rail
    itself (claunch-628aj, the reviewer's condition 1)."""
    from claude_launcher.daemon import ask_nudge

    @_run_shared(tmp_path)
    async def scenario(req, mgr, store, shared):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Rail"}))["thread"]["id"]
        asked = await req("POST", f"/api/threads/{tid}/asks",
                          {"session": "s1", "text": "please answer"})
        first = await req("GET", "/api/threads/rail")
        assert "nudges" not in first["sessions"]["s1"]     # nothing sent yet
        assert shared.stats()["routes"]["threads-rail"]["computes"] == 1

        # the clock's own loop, one tick: the same hook ask_nudge.install
        # builds, then the rail is asked again
        clock = ask_nudge.Clock(store, wrote=lambda: shared.wrote("POST", "/api/threads", 200))
        sent = await asyncio.to_thread(ask_nudge.tick, store, now=time.time() + 31 * 60)
        assert sent, "the tick stamped nothing; the ask was not due"
        clock._wrote()

        second = await req("GET", "/api/threads/rail")
        assert [n["seq"] for n in second["sessions"]["s1"]["nudges"]] == [asked["message"]["seq"]]
        assert shared.stats()["routes"]["threads-rail"]["computes"] == 2


def test_the_rail_answer_is_the_same_with_and_without_the_reuse(tmp_path):
    """claunch-628aj 완료 기준: every field the dashboard draws compares equal
    whether the answer came from the store or from the cache."""
    @_run_shared(tmp_path)
    async def scenario(req, mgr, store, shared):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Rail"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/asks", {"session": "s1", "text": "hello"})
        warm_a = await req("GET", "/api/threads/rail")
        warm_b = await req("GET", "/api/threads/rail")
        shared.wrote("POST", "/api/threads", 200)          # force the next one to rebuild
        cold = await req("GET", "/api/threads/rail")
        assert warm_a == warm_b == cold


def test_a_gate_spec_cannot_name_another_sessions_run(tmp_path):
    """claunch-1kd6q.1: the object form of `gate` carries a `scope`, and that
    scope must be one of the asking session's own slots. s2's ask posted into
    s1's thread just because the body named s2 was the hole; the asking
    session's own nested run stays allowed, so the rule is the session and not
    the exact scope."""
    _gate_run(tmp_path, ["askme"])                       # s1's own run
    _gate_run(tmp_path, ["askme"], scope="s2")           # another session's
    _gate_run(tmp_path, ["askme"], scope="s1~c1")        # s1's nested run

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Mine"}))["thread"]["id"]
        (their_ask,) = cflow_runtime.status(cwd=str(tmp_path), scope="s2", tick=False)["asks"]

        out = await req("POST", f"/api/threads/{tid}/asks",
                        {"session": "s1", "gate": {"gate": their_ask["ask"], "cwd": str(tmp_path),
                                                   "scope": "s2"}},
                        status=400)
        # the message names the two runs that are postable (own and a child's),
        # so a caller that read it knows which door it missed (claunch-sfyz8)
        assert "own run" in out["error"] and "child" in out["error"]
        assert "s2@main" in out["error"]
        read = await req("GET", f"/api/threads/{tid}")
        assert read["messages"] == []                                   # nothing posted

        # the session's own slots, named explicitly, still pass
        for scope in ("s1", "s1~c1"):
            (ask,) = cflow_runtime.status(cwd=str(tmp_path), scope=scope, tick=False)["asks"]
            posted = await req("POST", f"/api/threads/{tid}/asks",
                               {"session": "s1", "gate": {"gate": ask["ask"], "cwd": str(tmp_path),
                                                          "scope": scope}})
            gate = posted["message"]["data"]["gate"]
            assert gate["ask"] == ask["ask"] and gate["scope"] == cflow_store.normalize_scope(scope)
    run(tmp_path, scenario)


def test_a_store_failure_after_the_run_took_the_answer_is_reported_not_lost(tmp_path, monkeypatch):
    """claunch-1kd6q.2: the run is applied before the entry is written, so a
    store failure there leaves the run answered and the entry unanswered.
    A press must not read as lost: the write is retried once, and a failure
    that persists is answered as ``recorded: false`` with the run's receipt
    while the pane's next read annotates the card from the run."""
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir(), second.mkdir()
    _gate_run(first, ["askme"])
    _gate_run(second, ["askme"])

    real = S.ThreadStore.answer
    state = {"fail": 0}

    def flaky(self, *args, **kwargs):
        if state["fail"]:
            state["fail"] -= 1
            raise S.ThreadError("disk is busy")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(S.ThreadStore, "answer", flaky)

    async def scenario(req, mgr):
        # one failure: the retry records it and the press reads as normal
        state["fail"] = 1
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Retry"}))["thread"]["id"]
        (ask,) = cflow_runtime.status(cwd=str(second), scope="s1", tick=False)["asks"]
        m = (await req("POST", f"/api/threads/{tid}/asks",
                       {"session": "s1", "gate": ask["ask"], "cwd": str(second)}))["message"]
        out = await req("POST", f"/api/threads/{tid}/asks/{m['seq']}/answer", {"decision": "approve"})
        assert out["message"]["data"]["answer"]["decision"] == "approve"
        assert "recorded" not in out                       # the normal answer is unchanged
        assert not cflow_runtime.status(cwd=str(second), scope="s1", tick=False).get("asks")

        # both attempts fail: the run keeps the answer, and the response says so
        state["fail"] = 5
        tid2 = (await req("POST", "/api/threads", {"session": "s1", "title": "Lost"}))["thread"]["id"]
        (ask,) = cflow_runtime.status(cwd=str(first), scope="s1", tick=False)["asks"]
        m2 = (await req("POST", f"/api/threads/{tid2}/asks",
                        {"session": "s1", "gate": ask["ask"], "cwd": str(first)}))["message"]
        out = await req("POST", f"/api/threads/{tid2}/asks/{m2['seq']}/answer", {"decision": "approve"})
        assert out["recorded"] is False and out["run_applied"] is True
        assert out["gate_result"]["kind"] == "ask" and out["gate_result"]["decision"] == "approve"
        assert "the run took this answer" in out["error"]
        assert not cflow_runtime.status(cwd=str(first), scope="s1", tick=False).get("asks")
        # the card reconciles on the next read: the run no longer waits on it
        read = await req("GET", f"/api/threads/{tid2}")
        assert read["messages"][-1]["data"]["gate"]["state"] == "closed"
        assert read["messages"][-1]["data"]["answer"] is None
    run(tmp_path, scenario)


# -- a child's gate posted by its parent (claunch-sfyz8) ---------------------

def _parent_and_child(tmp_path, body=("askme",), scope="kid", **kid):
    """Two directories, a parent session and a child of it, and a live run in
    the child's own directory -- the shape a parent posts a child's gate from."""
    parent_dir, child_dir = tmp_path / "parent", tmp_path / "child"
    parent_dir.mkdir(), child_dir.mkdir()
    _gate_run(child_dir, list(body), scope=scope)
    sessions = [FakeSession("boss", cwd=str(parent_dir)),
                FakeSession(scope, parent="boss", cwd=str(child_dir), **kid)]
    return parent_dir, child_dir, sessions


def test_a_childs_gate_is_posted_and_answered_from_the_parents_thread(tmp_path):
    """claunch-sfyz8: a parent posts a waiting child's ask into its thread --
    the card names the child, the run is read from the child's own directory,
    and the person's press moves the child's run through the person path."""
    _, child_dir, sessions = _parent_and_child(tmp_path)

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "boss", "title": "Team"}))["thread"]["id"]
        (ask,) = cflow_runtime.status(cwd=str(child_dir), scope="kid", tick=False)["asks"]
        posted = await req("POST", f"/api/threads/{tid}/asks",
                           {"session": "boss", "gate": ask["ask"], "scope": "kid"})
        m = posted["message"]
        gate = m["data"]["gate"]
        assert gate["child"] == "kid" and gate["scope"] == cflow_store.normalize_scope("kid")
        assert gate["ask"] == ask["ask"] and gate["cwd"] == str(child_dir)
        assert "**kid**" in m["body"] and "approve?" in m["body"]
        assert mgr.sessions["boss"].delivered == []

        out = await req("POST", f"/api/threads/{tid}/asks/{m['seq']}/answer",
                        {"decision": "approve", "text": "go"})
        assert out["message"]["data"]["gate"]["result"]["run_status"] == "running"
        st = cflow_runtime.status(cwd=str(child_dir), scope="kid", tick=False)
        assert [t["label"] for t in st["tasks"]] == ["askme"]      # the child moved
        assert "answered the cflow2 gate you posted" in mgr.sessions["boss"].delivered[-1]

        # the same card cannot be answered twice
        await req("POST", f"/api/threads/{tid}/asks/{m['seq']}/answer", {"decision": "deny"},
                  status=409)
    run(tmp_path, scenario, sessions=sessions)


def test_a_childs_gate_answered_elsewhere_reads_closed_here(tmp_path):
    """claunch-sfyz8: the card in the thread reflects a resolution that
    happened on another surface -- here the child's run panel -- instead of
    keeping buttons the gate no longer takes."""
    _, child_dir, sessions = _parent_and_child(tmp_path, body=[_PICKME])

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "boss", "title": "Team"}))["thread"]["id"]
        (choice,) = cflow_runtime.status(cwd=str(child_dir), scope="kid", tick=False)["choices"]
        m = (await req("POST", f"/api/threads/{tid}/asks",
                       {"session": "boss", "gate": choice["instance"], "scope": "kid"}))["message"]
        assert m["data"]["type"] == "choice" and m["data"]["choices"] == ["a", "b"]

        # answered in the child's run panel / notification card instead
        cflow_runtime.select(choice["instance"], "a", caller=cflow_runtime.CALLER_USER,
                             cwd=str(child_dir), scope="kid")
        read = await req("GET", f"/api/threads/{tid}")
        gate = read["messages"][-1]["data"]["gate"]
        assert gate["state"] == "closed" and gate["child"] == "kid"
        out = await req("POST", f"/api/threads/{tid}/asks/{m['seq']}/answer",
                        {"decision": "b"}, status=409)
        assert out["error"]
        assert read["messages"][-1]["data"]["answer"] is None
    run(tmp_path, scenario, sessions=sessions)


def test_a_childs_gate_is_only_posted_for_a_child_the_parent_may_answer(tmp_path):
    """claunch-sfyz8: the range is `flow_gates`' own -- a live child and a held
    one, and only its main run. A sibling session, an ended child and a
    child's side slot are refused, and nothing is posted for them."""
    parent_dir, child_dir, sessions = _parent_and_child(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _gate_run(elsewhere, ["askme"], scope="stranger")          # nobody's child
    _gate_run(child_dir, ["askme"], scope="kid~c1")            # the child's nested run
    sessions.append(FakeSession("stranger", cwd=str(elsewhere)))

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "boss", "title": "Team"}))["thread"]["id"]
        (theirs,) = cflow_runtime.status(cwd=str(elsewhere), scope="stranger", tick=False)["asks"]
        out = await req("POST", f"/api/threads/{tid}/asks",
                        {"session": "boss", "gate": theirs["ask"], "scope": "stranger"},
                        status=400)
        assert "child" in out["error"] and "flow_gates" in out["error"]

        (nested,) = cflow_runtime.status(cwd=str(child_dir), scope="kid~c1", tick=False)["asks"]
        out = await req("POST", f"/api/threads/{tid}/asks",
                        {"session": "boss", "gate": nested["ask"], "scope": "kid~c1"},
                        status=400)
        assert "main run" in out["error"]

        # an ended child is not waiting on anybody: its gate is refused too
        (kid_ask,) = cflow_runtime.status(cwd=str(child_dir), scope="kid", tick=False)["asks"]
        mgr.sessions["kid"].exited = True
        out = await req("POST", f"/api/threads/{tid}/asks",
                        {"session": "boss", "gate": kid_ask["ask"], "scope": "kid"}, status=400)
        assert "child" in out["error"]

        # a held child's run is still waiting, so its gate is still postable
        mgr.sessions["kid"].held_at = "2026-11-15T00:00:00Z"
        posted = await req("POST", f"/api/threads/{tid}/asks",
                           {"session": "boss", "gate": kid_ask["ask"], "scope": "kid"})
        assert posted["message"]["data"]["gate"]["child"] == "kid"
    run(tmp_path, scenario, sessions=sessions)


def test_every_message_carries_an_id_and_a_reply_reaches_its_author(tmp_path):
    """claunch-vkkmp: a message has a referenceable id (``m-xxxxxxxx``), the
    block typed into a session names it, and a reply to it carries that id --
    delivered to the author of the message it answers when it names nobody,
    and to the sessions a mention names when it carries one."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Design"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s2"})
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s3"})

        def counts():
            return {n: len(s.delivered) for n, s in mgr.sessions.items()}

        # The user's message: its id is in the block the owner reads, and the
        # block says how to answer it.
        first = await req("POST", f"/api/threads/{tid}/messages", {"text": "which way?"})
        mid = first["message"]["id"]
        assert mid.startswith("m-") and len(mid) == 10
        block = mgr.sessions["s1"].delivered[-1]
        assert f"(message {mid})" in block.splitlines()[0]
        assert f'reply_to="{mid}"' in block
        read = await req("GET", f"/api/threads/{tid}")
        assert read["messages"][0]["id"] == mid

        # The owner answers the user's message with no mention: the user reads
        # it in the pane, so no session is typed into.
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s1", "text": "B", "reply_to": mid})
        assert res["message"]["reply_to"] == mid
        assert res["message"]["reply_to_message"]["id"] == mid     # the quoted message rides along
        assert counts() == base

        # The user answers the guest's message (no mention): the guest is the
        # message's author, so it is typed there and not into the owner.
        asked = await req("POST", f"/api/threads/{tid}/messages", {"session": "s2", "text": "무게는 어디에?"})
        s2_mid = asked["message"]["id"]
        assert asked["message"]["author"] == "guest"
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"text": "여기로 하죠", "reply_to": s2_mid})
        assert "delivered" not in res
        assert res["guests_delivered"] == {"s2": True} and counts() == {**base, "s2": base["s2"] + 1}
        g = mgr.sessions["s2"].delivered[-1]
        assert f"(a reply to message {s2_mid}" in g and "  > 여기로 하죠" in g

        # A guest answers the owner's message with no mention: the owner is
        # the author of that message.
        owner_msg = await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": "plan A"})
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s2", "text": "동의", "reply_to": owner_msg["message"]["id"]})
        assert counts() == {**base, "s1": base["s1"] + 1}
        assert "(a reply to message" in mgr.sessions["s1"].delivered[-1]

        # A reply carries the whole conversation it answers (claunch-lzqdw):
        # s2 names s3 AND answers s1's message, so both hear it. The user
        # asked for exactly this on th-ce0757 -- a reply that named one
        # session used to drop the session whose message it quoted.
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s2", "text": "@s3 봐 주세요", "reply_to": owner_msg["message"]["id"]})
        assert res["mentions"] == {"all": False, "targets": ["s1", "s3"]}
        assert counts() == {**base, "s3": base["s3"] + 1, "s1": base["s1"] + 1}

        # The author of the reply never receives its own message, even when
        # it both wrote the reply and is named in the quoted one.
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s1", "text": "@s2 확인", "reply_to": owner_msg["message"]["id"]})
        assert res["mentions"] == {"all": False, "targets": ["s2"]}

        # A reply to a message of another thread is refused, not silently kept.
        other = (await req("POST", "/api/threads", {"session": "s1", "title": "Other"}))["thread"]["id"]
        await req("POST", f"/api/threads/{other}/messages",
                  {"text": "x", "reply_to": s2_mid}, status=404)
        # ... and so is one to a message that does not exist.
        await req("POST", f"/api/threads/{tid}/messages",
                  {"text": "x", "reply_to": "m-00000000"}, status=404)
    run(tmp_path, scenario, names=("s1", "s2", "s3"))


def test_a_reply_reaches_everyone_the_message_it_answers_reached(tmp_path):
    """claunch-lzqdw (the user's reply-all request, th-ce0757): a reply keeps
    the conversation it answers whole. Its audience is the names it carries,
    the author of the message it answers, and the sessions that message's own
    body named -- so a reply that names one session no longer silences the
    other sessions the quoted message was sent to."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Design"}))["thread"]["id"]
        for g in ("s2", "s3"):
            await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": g})

        def counts():
            return {n: len(s.delivered) for n, s in mgr.sessions.items()}

        # A user message naming both guests.
        original = await req("POST", f"/api/threads/{tid}/messages",
                             {"text": "@s2 @s3 어느 쪽이 나을까요"})
        mid = original["message"]["id"]
        assert original["mentions"]["targets"] == ["s2", "s3"]

        # s2 answers it naming nobody: reply-all reaches the author of the
        # quoted message (the user -- no session) AND s3, which the quoted
        # message named. Before this, only the user's message's author
        # mattered, so s3 would have been left out.
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s2", "text": "저는 A입니다", "reply_to": mid})
        assert res["mentions"] == {"all": False, "targets": ["s3"], "reply": True}
        assert counts() == {**base, "s3": base["s3"] + 1}

        # The guest that now has it answers, naming nobody: its audience is
        # the author of the message it answers (s2) plus what that message
        # named (the user) -- one session.
        base = counts()
        s2_mid = res["message"]["id"]
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s3", "text": "동의합니다", "reply_to": s2_mid})
        assert res["mentions"]["targets"] == ["s2"]
        assert counts() == {**base, "s2": base["s2"] + 1}

        # @all anywhere in the conversation still means everyone.
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s3", "text": "@all 정리합니다", "reply_to": mid})
        assert res["mentions"]["all"] is True
        assert set(res["mentions"]["targets"]) == {"s1", "s2"}
        assert counts() == {**base, "s1": base["s1"] + 1, "s2": base["s2"] + 1}
    run(tmp_path, scenario, names=("s1", "s2", "s3"))


def test_a_reply_to_a_message_that_named_nobody_adds_nobody(tmp_path):
    """claunch-lzqdw: reply-all widens the audience only by what the quoted
    message actually reached. A quoted message that named no session (typed
    into the owner alone) adds nothing beyond its author."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "T"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s2"})
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s3"})
        quiet = await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": "생각해 볼까요"})

        def counts():
            return {n: len(s.delivered) for n, s in mgr.sessions.items()}

        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s2", "text": "네", "reply_to": quiet["message"]["id"]})
        # The quoted message was the owner's and named nobody: its author is
        # s1 and nothing else joins, so the owner hears the answer and s3
        # does not.
        assert res["mentions"]["targets"] == ["s1"]
        assert counts() == {**base, "s1": base["s1"] + 1}

        # A reply to the user's message that named nobody reaches no session
        # at all -- the user reads it in the pane, exactly as before.
        asked = await req("POST", f"/api/threads/{tid}/messages", {"text": "한 줄만"})
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s3", "text": "알겠습니다", "reply_to": asked["message"]["id"]})
        assert counts() == base
        assert "mentions" not in res
    run(tmp_path, scenario, names=("s1", "s2", "s3"))


def test_messages_a_guest_was_not_sent_arrive_with_the_next_one(tmp_path):
    """claunch-lzqdw: a guest is typed only the messages that name it, so a
    thread where two guests talk past each other leaves holes. The next
    delivery carries the skipped messages ahead of itself, marked as earlier
    messages and quoting each with its id, author and time."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Carry"}))["thread"]["id"]
        for g in ("s2", "s3"):
            await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": g})

        # The invite block is the only thing s3 was typed: the thread was
        # empty when it joined, so nothing precedes it.
        assert len(mgr.sessions["s3"].delivered) == 1
        assert "invited" in mgr.sessions["s3"].delivered[0]

        # One message for s2 only: s3 is not sent it.
        await req("POST", f"/api/threads/{tid}/messages", {"text": "@s2 하나만 봐 주세요"})
        assert len(mgr.sessions["s3"].delivered) == 1        # still only the invite

        # Another for s2 only: still nothing new to s3.
        await req("POST", f"/api/threads/{tid}/messages", {"text": "@s2 그리고 이것도"})
        assert len(mgr.sessions["s3"].delivered) == 1

        # Now one that names s3: the two it was not sent ride ahead of it.
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "@s3 이제 봐 주세요"})
        assert res["carried"] == {"s3": {"messages": 2, "more": 0}}
        block = mgr.sessions["s3"].delivered[-1]
        lines = block.splitlines()
        # The head line still names the one message this delivery is about,
        # and the recipients line still sits right under it.
        assert lines[0].startswith("[claunch thread ")
        assert "The user wrote in this thread:" in lines[0]
        assert lines[1].lstrip().startswith("(recipients:")
        joined = "\n".join(lines[1:])
        assert "earlier messages" in joined or "Earlier in this thread" in joined
        assert "하나만 봐 주세요" in joined and "그리고 이것도" in joined
        assert "  > @s2 하나만 봐 주세요" in joined

        # It has now been typed all three: the next message to it carries
        # nothing.
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "@s3 하나 더"})
        assert "carried" not in res
        block = mgr.sessions["s3"].delivered[-1]
        assert "하나만 봐 주세요" not in block and "그리고 이것도" not in block
    run(tmp_path, scenario, names=("s1", "s2", "s3"))


def test_the_carry_stops_at_ten_and_says_where_to_read_the_rest(tmp_path):
    """claunch-lzqdw: at most CARRY_MAX (10) earlier messages ride one
    delivery; past that the block carries one line naming thread_read instead
    of pasting the whole history into the receiving agent's context."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Cap"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s2"})
        for i in range(15):
            await req("POST", f"/api/threads/{tid}/messages", {"text": f"@s1 메시지 {i}"})
        assert len(mgr.sessions["s2"].delivered) == 1         # the invite block alone

        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "@s2 모두 봐 주세요"})
        assert res["carried"] == {"s2": {"messages": threads_api.CARRY_MAX, "more": 5}}
        block = mgr.sessions["s2"].delivered[-1]
        assert block.count("  --- message ") == threads_api.CARRY_MAX
        assert "메시지 14" in block and "메시지 5" in block   # the window is the newest ten (5..14)
        assert "메시지 4" not in block        # the five older ones are not pasted
        assert "5 earlier message(s) are not included" in block
        assert 'thread_read(thread_id="' in block and 'bodies="full"' in block
    run(tmp_path, scenario, names=("s1", "s2"))


def test_the_thread_answer_carries_each_sessions_delivery_cursor(tmp_path):
    """claunch-lzqdw.1: the thread's answer names, per session, how far
    messages were typed into it (``typed_seq``) and the newest message the
    carry window left out (``typed_skipped_to``), so a screen can draw one
    marker per session and not a state per message. The cursor moves past a
    skipped stretch; the second field is what says it was not delivered."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Cursor"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s2"})
        view = (await req("GET", f"/api/threads/{tid}"))["thread"]
        g = {x["session"]: x for x in view["guests"]}["s2"]
        # A guest that has been typed nothing since it joined: a position,
        # and no skipped stretch.
        assert g["typed_seq"] is not None and g["typed_skipped_to"] is None
        assert view["typed_skipped_to"] is None
        for i in range(15):
            await req("POST", f"/api/threads/{tid}/messages", {"text": f"@s1 메시지 {i}"})
        res = await req("POST", f"/api/threads/{tid}/messages", {"text": "@s2 모두 봐 주세요"})
        assert res["carried"]["s2"]["more"] == 5
        msgs = (await req("GET", f"/api/threads/{tid}"))["messages"]
        by_body = {m["body"]: m["seq"] for m in msgs}
        view = (await req("GET", f"/api/threads/{tid}"))["thread"]
        g = {x["session"]: x for x in view["guests"]}["s2"]
        # Typed up to the message of this delivery ...
        assert g["typed_seq"] == by_body["@s2 모두 봐 주세요"]
        # ... and the five older messages the window dropped end at message 4.
        assert g["typed_skipped_to"] == by_body["@s1 메시지 4"]
        # The owner was never skipped over: its own delivery carried nothing out.
        assert view["typed_skipped_to"] is None
    run(tmp_path, scenario, names=("s1", "s2"))


def test_a_cursor_only_moves_forward_and_a_clean_delivery_keeps_the_skipped_mark(tmp_path):
    """claunch-lzqdw.1: ``set_typed_seq`` takes the skipped boundary in the
    same write as the position that passes over it, and neither goes back."""
    st = S.ThreadStore(tmp_path / "threads.sqlite3")
    tid = st.open("s1", "s1", "Fwd")["thread"]["id"]
    st.invite("s1", tid, "s2")
    for i in range(6):
        st.post("s1", tid, f"m{i}")
    st.set_typed_seq(tid, "s2", 6, skipped_to=3)
    st.set_typed_seq(tid, "s2", 8)                         # a later delivery that skipped nothing
    g = {x["session"]: x for x in st.get(tid)["guests"]}["s2"]
    assert (g["typed_seq"], g["typed_skipped_to"]) == (8, 3)
    st.set_typed_seq(tid, "s2", 7, skipped_to=2)           # neither moves back
    g = {x["session"]: x for x in st.get(tid)["guests"]}["s2"]
    assert (g["typed_seq"], g["typed_skipped_to"]) == (8, 3)
    st.set_typed_seq(tid, "s1", 5, skipped_to=4)           # the owner has the same pair
    t = st.get(tid)
    assert (t["typed_seq"], t["typed_skipped_to"]) == (5, 4)


def test_messages_typed_before_the_column_existed_are_not_carried(tmp_path):
    """claunch-lzqdw: typed_seq is NULL on a row written before the column,
    and NULL means "nothing recorded". Reading it as 0 would paste a whole
    thread's history into the first delivery after an upgrade."""
    st = S.ThreadStore(tmp_path / "threads.sqlite3")
    tid = st.open("s1", "s1", "Old")["thread"]["id"]
    for i in range(4):
        st.post("s1", tid, f"m{i}")
    st.invite("s1", tid, "s2")
    # Simulate a database upgraded from before the column: clear the position
    # the invite opened, which is what a pre-upgrade row holds.
    with st._write() as db:
        db.execute("UPDATE guests SET typed_seq = NULL WHERE thread = ? AND session = ?", (tid, "s2"))
    assert st.typed_seq(tid, "s2") is None
    assert st.untyped_messages(tid, "s2") == ([], 0)
    # Recording one advances the position and everything after is carried.
    newest = st.read(tid)["messages"][-1]
    st.set_typed_seq(tid, "s2", newest["seq"])
    st.post("s1", tid, "after")
    rows, more = st.untyped_messages(tid, "s2")
    assert [(m["body"], more) for m in rows] == [("after", 0)]


def test_a_chain_of_replies_between_guests_stops_widening(tmp_path):
    """claunch-lzqdw: reply-all widens an audience, and two guests answering
    each other would widen it forever. Past REPLY_WIDEN_DEPTH replies the
    widening stops -- the reply's own names decide again -- so the exchange
    ends instead of waking each other without limit (the loop
    claunch-p9wes.1.1 kept out by never typing a guest's reply into a guest)."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Chain"}))["thread"]["id"]
        for g in ("s2", "s3"):
            await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": g})
        seed = await req("POST", f"/api/threads/{tid}/messages", {"text": "@s2 @s3 시작"})
        cur = seed["message"]["id"]

        def counts():
            return {n: len(s.delivered) for n, s in mgr.sessions.items()}

        # Reply back and forth, naming nobody: each turn reaches the other
        # guest (reply-all) until the depth bound, then reaches nobody.
        who = ["s2", "s3"]
        reached = []
        for i in range(5):
            speaker = who[i % 2]
            base = counts()
            res = await req("POST", f"/api/threads/{tid}/messages",
                            {"session": speaker, "text": f"왕복 {i}", "reply_to": cur})
            cur = res["message"]["id"]
            delta = {n: counts()[n] - base[n] for n in counts() if counts()[n] != base[n]}
            reached.append(sorted(delta))
        # The first three widening turns reach the other guest; after the
        # bound the reply is not typed anywhere it did not name.
        assert reached[0] == ["s3"]
        assert reached[1] == ["s2"]
        assert reached[2] == ["s3"]
        # Past the bound the reply goes only where a reply went before
        # reply-all existed: to the author of the message it quotes. It no
        # longer fans out to the rest of the quoted message's audience.
        assert reached[3] == ["s2"] and reached[4] == ["s3"]
        before = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s2", "text": "@s3 직접 부름", "reply_to": cur})
        assert res["mentions"]["targets"] == ["s3"]           # an explicit name still decides
    run(tmp_path, scenario, names=("s1", "s2", "s3"))


def test_a_user_mention_only_reply_still_reaches_no_session(tmp_path):
    """claunch-lzqdw: an ``@user``-only reply is the guest answering the
    person, and it stays out of every terminal even when the quoted message
    named sessions -- the explicit mention outranks reply-all."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "T"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s2"})
        asked = await req("POST", f"/api/threads/{tid}/messages", {"text": "@s2 같이 봐 주세요"})

        def counts():
            return {n: len(s.delivered) for n, s in mgr.sessions.items()}

        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s2", "text": "@user 제 의견은 다릅니다",
                         "reply_to": asked["message"]["id"]})
        assert res["mentions"] == {"all": False, "targets": [], "user": True}
        assert res["mentions"]["user"] is True
        assert counts() == base
    run(tmp_path, scenario, names=("s1", "s2"))


def test_a_users_reply_to_its_own_message_reaches_the_owner(tmp_path):
    """claunch-vkkmp (s29 review): who wrote the reply decides it, not only
    who wrote the message it answers. A user's message carries one id for both
    sides -- a session answering it is typed into nobody (the user reads the
    pane), and the user answering it is typed into the owner, the session that
    acts on it."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Design"}))["thread"]["id"]

        def counts():
            return {n: len(s.delivered) for n, s in mgr.sessions.items()}

        first = (await req("POST", f"/api/threads/{tid}/messages", {"text": "first"}))["message"]
        assert first["author"] == "user"

        # The user answers its own message: the owner receives it.
        base = counts()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"text": "again", "reply_to": first["id"]})
        assert res["message"]["reply_to"] == first["id"]
        assert counts() == {**base, "s1": base["s1"] + 1}
        block = mgr.sessions["s1"].delivered[-1]
        assert f"(a reply to message {first['id']}" in block and "again" in block

        # The owner answers that same message with no mention: nobody is typed
        # into -- the user reads the answer in the pane.
        base = counts()
        await req("POST", f"/api/threads/{tid}/messages",
                  {"session": "s1", "text": "B", "reply_to": first["id"]})
        assert counts() == base
    run(tmp_path, scenario, names=("s1",))


def test_a_thread_write_declares_its_actor_or_is_refused(tmp_path):
    """claunch-lgpaw: an agent that lost MCP posted over direct HTTP with
    ``X-Claunch-Session`` and no ``X-Claunch-Actor``; the write was recorded
    as the person and the session was told "the user wrote". The session
    header is a declaration now, and a bearer MESSAGE that declares nothing
    is refused instead of stored as a person's row. The dashboard's cookie
    write is still the person, and the person's own shell (a bearer with no
    declaration) still mutes its threads."""
    bearer = {"Authorization": "Bearer sekrit"}

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "T", "text": "hi"}))[
            "thread"]["id"]

        async def messages():
            read = await req("GET", f"/api/threads/{tid}")
            return read["messages"]

        assert [m["author"] for m in await messages()] == ["user"]
        typed = len(mgr.sessions["s1"].delivered)

        # The fallback, as measured: a session header and no actor header.
        await req("POST", f"/api/threads/{tid}/messages", {"text": "fallback report"},
                  headers={**bearer, actors.SESSION_HEADER: "s1"})
        assert [m["author"] for m in await messages()] == ["user", "agent"]
        assert len(mgr.sessions["s1"].delivered) == typed, \
            "the session's own reply is not typed back as the user's"

        # No declaration at all over a bearer write: refused, nothing stored.
        refused = await req("POST", f"/api/threads/{tid}/messages",
                            {"text": "who am i"}, status=400, headers=bearer)
        assert "declare" in refused["error"]
        assert [m["author"] for m in await messages()] == ["user", "agent"]

        # The session the header names is the writer, not just "some agent":
        # s2 is a guest here, so the store records it as one.
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s2"})
        await req("POST", f"/api/threads/{tid}/messages", {"text": "guest fallback"},
                  headers={**bearer, actors.SESSION_HEADER: "s2"})
        last = (await messages())[-1]
        assert (last["author"], last.get("guest")) == ("guest", "s2")

        # The actor header answers first, even when the session header disagrees.
        await req("POST", f"/api/threads/{tid}/messages", {"text": "by header"},
                  headers={**bearer, actors.HEADER: "agent:s1",
                           actors.SESSION_HEADER: "s2"})
        last = (await messages())[-1]
        assert (last["author"], last.get("guest")) == ("agent", None)

        # A person's own shell sends the bearer and NO declaration (that is
        # `claunch thread mute`'s shape: `actors.env_header` is empty outside
        # a session). The refusal above belongs to the message post, whose
        # author the store keeps -- this route must not start refusing it.
        muted = await req("POST", f"/api/threads/{tid}/mute", {}, headers=bearer)
        assert muted["thread"]["muted"] is True

        # The dashboard's cookie write is the person, and it types as before.
        before_person = len(mgr.sessions["s1"].delivered)
        await req("POST", f"/api/threads/{tid}/messages", {"text": "person"})
        assert (await messages())[-1]["author"] == "user"
        assert len(mgr.sessions["s1"].delivered) == before_person + 1

    run(tmp_path, scenario, auth=True)


def test_only_the_persons_read_marks_a_thread_read(tmp_path):
    """th-e526d4: the dashboard's thread panel reads with ``mark_read=1``, and
    the timeline closes the report the person has now seen. A read without it
    (an agent's context fetch, the timeline's own thread page) leaves the
    position alone, and an agent that asks to mark it is refused."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "T", "text": "hi"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": "the report"})

        assert (await req("GET", f"/api/threads/{tid}"))["thread"]["user_read"] == 0
        assert (await req("GET", f"/api/threads/{tid}?reader=s1"))["thread"]["user_read"] == 0

        marked = await req("GET", f"/api/threads/{tid}?mark_read=1")
        assert marked["thread"]["user_read"] == marked["thread"]["last_seq"] == 2
        assert marked["thread"]["user_read_at"]

        await req("GET", f"/api/threads/{tid}?mark_read=1", status=403,
                  headers={"X-Claunch-Actor": "agent:s1"})
        assert (await req("GET", f"/api/threads/{tid}"))["thread"]["user_read"] == 2

    run(tmp_path, scenario)


def test_a_guest_unread_window_over_the_route(tmp_path):
    """claunch-2ybw3.10: ``unread=1&context=&tail=&limit=`` reach the store --
    the guest's first window is the newest tail, the next starts after its
    read position, and the answer carries ``window`` and ``thread.guest``."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Design"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": "s2"})
        for i in range(4):
            await req("POST", f"/api/threads/{tid}/messages", {"text": f"m{i}"})
        q = "reader=s2&unread=1&context=2&tail=3&limit=50"
        first = await req("GET", f"/api/threads/{tid}?{q}")
        assert [m["body"] for m in first["messages"]] == ["m1", "m2", "m3"]
        assert first["window"]["kind"] == "tail" and first["thread"]["guest"]["read_seq"] == 4
        await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": "o1"})
        nxt = await req("GET", f"/api/threads/{tid}?{q}")
        assert [m["body"] for m in nxt["messages"]] == ["m2", "m3", "o1"]
        assert nxt["window"] == {"kind": "unread", "context": 2, "unread": 1}
        plain = await req("GET", f"/api/threads/{tid}?reader=s1")
        assert "window" not in plain and "guest" not in plain["thread"]
        await req("GET", f"/api/threads/{tid}?reader=s2&unread=1&context=x", status=400)
    run(tmp_path, scenario, names=("s1", "s2"))


def test_a_thread_is_opened_muted_and_muted_or_unmuted_by_its_owner_or_the_user(tmp_path):
    """claunch-1a6ol: ``muted`` on open, the two toggle routes, and who may
    use them. The rail keeps the reply and marks it no-notice."""
    async def scenario(req, mgr):
        plain = await req("POST", "/api/threads", {"to": "s1", "title": "plain"})
        assert plain["thread"]["muted"] is False
        quiet = await req("POST", "/api/threads", {"session": "s1", "title": "review", "muted": True})
        tid = quiet["thread"]["id"]
        assert quiet["thread"]["muted"] is True
        await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": "verdict: pass"})
        rail = await req("GET", "/api/threads/rail")
        assert [r["notify"] for r in rail["sessions"]["s1"]["replies"]] == [False]
        await req("POST", f"/api/threads/{tid}/unmute", {"session": "s2"}, status=403)
        res = await req("POST", f"/api/threads/{tid}/unmute", {})
        assert res["thread"]["muted"] is False
        res = await req("POST", f"/api/threads/{tid}/mute", {"session": "s1"})
        assert res["thread"]["muted"] is True
        await req("POST", "/api/threads/th-none/mute", {}, status=404)
        listed = await req("GET", "/api/threads?session=s1")
        assert {t["id"]: t["muted"] for t in listed["threads"]}[tid] is True
    run(tmp_path, scenario)


def test_the_topic_route_records_the_summary_beside_the_title(tmp_path):
    """claunch-f9q9z: ``POST /api/threads/{id}/topic`` writes the agent's
    summary; the title the user set is unchanged, and the list and the read
    both carry the two fields."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "사용자 제목",
                                                  "text": "first"}))["thread"]["id"]
        res = await req("POST", f"/api/threads/{tid}/topic",
                        {"session": "s1", "summary": "로그 형식을 json으로 바꿀지 정하는 중"})
        assert res["thread"]["title"] == "사용자 제목"
        assert res["thread"]["topic_summary"] == "로그 형식을 json으로 바꿀지 정하는 중"
        assert res["thread"]["topic_by"] == "agent"
        listed = (await req("GET", "/api/threads?session=s1"))["threads"][0]
        assert listed["topic_summary"] == res["thread"]["topic_summary"]
        assert listed["title"] == "사용자 제목"
        read = await req("GET", f"/api/threads/{tid}")
        assert read["thread"]["topic_summary"] == res["thread"]["topic_summary"]
        # Another session may not write there; an empty summary clears it.
        await req("POST", f"/api/threads/{tid}/topic", {"session": "s2", "summary": "x"}, status=403)
        cleared = await req("POST", f"/api/threads/{tid}/topic", {"session": "s1", "summary": ""})
        assert cleared["thread"]["topic_summary"] is None
        await req("POST", "/api/threads/th-none/topic", {"summary": "x"}, status=404)
    run(tmp_path, scenario, names=("s1", "s2"))


def test_the_refresh_route_asks_the_owner_for_a_new_summary(tmp_path):
    """claunch-f9q9z.1: ``POST /api/threads/{id}/topic-refresh`` is the
    pane's ↻. It types the request into the thread's session and writes no
    message -- the summary itself is the session's ``thread_topic`` -- and a
    second press inside the cooldown types nothing, so the owner does not
    read the same request twice."""
    async def scenario(req, mgr):
        res = await req("POST", "/api/threads", {"to": "s1", "title": "Log format", "text": "why json?"})
        tid = res["thread"]["id"]
        typed = len(mgr.sessions["s1"].delivered)
        out = await req("POST", f"/api/threads/{tid}/topic-refresh", {})
        assert out["ok"] is True and out["delivered"] is True and out["again"] is False
        assert out["session"] == "s1"
        assert len(mgr.sessions["s1"].delivered) == typed + 1
        block = mgr.sessions["s1"].delivered[-1]
        assert block.startswith(f'{threads_api.PREFIX} {tid} "Log format"]')
        assert "topic refresh" in block and f'thread_topic(thread_id="{tid}"' in block
        assert "no summary yet" in block, "a thread with none is asked for a first summary"
        # Nothing is written: the request is not a message, so the
        # conversation and its last_seq are where they were.
        read = await req("GET", f"/api/threads/{tid}")
        assert [m["body"] for m in read["messages"]] == ["why json?"]
        assert read["thread"]["topic_summary"] is None
        # The cooldown: the same press types nothing and says why.
        again = await req("POST", f"/api/threads/{tid}/topic-refresh", {})
        assert again["again"] is True and again["delivered"] is False
        assert len(mgr.sessions["s1"].delivered) == typed + 1
        # A thread that already carries one is asked to rewrite it, and the
        # block says what it says now -- a fresh thread, so not in cooldown.
        other = (await req("POST", "/api/threads", {"to": "s1", "title": "Second"}))["thread"]["id"]
        await req("POST", f"/api/threads/{other}/topic", {"session": "s1", "summary": "지금 요약"})
        await req("POST", f"/api/threads/{other}/topic-refresh", {})
        assert "지금 요약" in mgr.sessions["s1"].delivered[-1]
        # The button is the person's: the block says the user pressed it, and
        # a session has thread_topic to write the summary itself. An agent
        # actor -- the header, or a body naming its session -- is refused, the
        # way an agent's mark_read and favorite are.
        typed = len(mgr.sessions["s1"].delivered)
        refused = await req("POST", f"/api/threads/{other}/topic-refresh", {},
                            status=403, headers={"X-Claunch-Actor": "agent:s1"})
        assert "thread_topic" in refused["error"]
        assert len(mgr.sessions["s1"].delivered) == typed, "a refused request types nothing"
        await req("POST", f"/api/threads/th-none/topic-refresh", {}, status=404)
    run(tmp_path, scenario)


def test_a_work_report_posts_a_card_message(tmp_path):
    """claunch-z9bx5: ``work`` on a post makes the message a work report --
    the rows in ``data["work_report"]``, the same rows as text in the body --
    and the thread list, which is polled, carries the rows' count only."""

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "Status"}))["thread"]["id"]
        work = {"heading": "진행 상황", "items": [
            {"title": "서기 장부 회귀", "state": "doing", "issue": "gds6-acsq", "sessions": ["s2"], "note": "코딩 중"},
            {"title": "메뉴 위계", "state": "landed"}]}
        res = await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": "한 건 착지", "work": work})
        assert res["message"]["data"]["work_report"] == {**work, "lead": "한 건 착지"}
        read = await req("GET", f"/api/threads/{tid}")
        msg = read["messages"][-1]
        assert msg["author"] == "agent" and msg["kind"] == "message"
        assert msg["data"]["work_report"]["items"][0]["sessions"] == ["s2"]
        assert msg["body"].startswith("한 건 착지\n\n**진행 상황** (2건)\n- [진행 중] 서기 장부 회귀 (gds6-acsq, s2)")
        listed = await req("GET", "/api/threads?session=s1")
        assert listed["threads"][0]["last"]["data"] == {"work_report": {"items": 2}}, \
            "the list row counts the rows; the rows stay in the message"
        # A report the store refuses is a 400 with its reason, and writes nothing.
        bad = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s1", "work": {"items": [{"title": "x", "state": "coding"}]}}, status=400)
        assert "state is one of" in bad["error"]
        assert len((await req("GET", f"/api/threads/{tid}"))["messages"]) == len(read["messages"])
        # A post without ``work`` is what it was.
        plain = await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": "plain"})
        assert "data" not in plain["message"]
    run(tmp_path, scenario)


class FakeShell:
    """A session shell's proposal queue, as ``clipty.SessionShell`` answers it."""

    def __init__(self, rows):
        self.rows = rows

    def suggestions(self, state=None):
        return [dict(r) for r in self.rows if not state or r["state"] == state]


class FakeShells:
    def __init__(self, shells):
        self.shells = shells

    def get(self, name):
        return self.shells.get(name)


def test_a_shell_request_posts_a_card_from_the_proposal_record(tmp_path):
    """claunch-ontps: ``shell`` on a post names a proposal in the posting
    session's own shell; the card's input and reason come from that record,
    the same input in the body as text, and only a waiting proposal gets one."""
    shells = FakeShells({
        "s1": FakeShell([
            {"id": "sh-0a1b2c", "state": "pending", "text": "claunch daemon status", "why": "데몬 상태 확인"},
            {"id": "sh-0d0d0d", "state": "accepted", "text": "ls", "why": ""}]),
        "s2": FakeShell([{"id": "sh-222222", "state": "pending", "text": "rm -rf build", "why": ""}]),
    })

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "Run this"}))["thread"]["id"]
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s1", "text": "확인이 필요합니다", "shell": "sh-0a1b2c"})
        card = res["message"]["data"]["shell_request"]
        assert card == {"session": "s1", "suggestion": "sh-0a1b2c", "text": "claunch daemon status",
                        "why": "데몬 상태 확인", "lead": "확인이 필요합니다"}
        msg = (await req("GET", f"/api/threads/{tid}"))["messages"][-1]
        assert msg["body"].startswith("확인이 필요합니다\n\n**실행 요청**")
        assert "```sh\nclaunch daemon status\n```" in msg["body"]
        assert "이유: 데몬 상태 확인" in msg["body"]
        before = len((await req("GET", f"/api/threads/{tid}"))["messages"])
        # Another session's proposal, one that does not exist, one already
        # decided, the user as poster, and a malformed id: refused, nothing written.
        bad = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s1", "shell": "sh-222222"}, status=404)
        assert "not a proposal in s1's shell" in bad["error"]
        await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "shell": "sh-ffffff"}, status=404)
        done = await req("POST", f"/api/threads/{tid}/messages",
                         {"session": "s1", "shell": "sh-0d0d0d"}, status=409)
        assert "already accepted" in done["error"]
        await req("POST", f"/api/threads/{tid}/messages", {"text": "x", "shell": "sh-0a1b2c"}, status=400)
        await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "shell": "rm -rf /"}, status=400)
        # A work report and a shell request in one message is refused too.
        both = await req("POST", f"/api/threads/{tid}/messages",
                         {"session": "s1", "shell": "sh-0a1b2c",
                          "work": {"items": [{"title": "x", "state": "todo"}]}}, status=400)
        assert "not both" in both["error"]
        assert len((await req("GET", f"/api/threads/{tid}"))["messages"]) == before
    run(tmp_path, scenario, app_keys={"session_shells": shells})


def test_a_shell_request_without_a_shell_registry_is_a_404(tmp_path):
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "Run this"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "shell": "sh-0a1b2c"}, status=404)
    run(tmp_path, scenario)


def test_a_message_embeds_another_threads_message_as_a_card(tmp_path):
    """claunch-8aw16.10: an embed keeps the reference and the read resolves it.

    The user chose a live reference over a snapshot, so the card is built on
    the read path -- and only there: the list answer is hashed into the
    8aw16.9 change cursor, and a card in it would move that cursor whenever
    the original changed shape between polls."""

    async def scenario(req, mgr):
        a = await req("POST", "/api/threads", {"to": "s1", "title": "Source", "text": "the original text"})
        source_tid = a["thread"]["id"]
        src = await req("GET", f"/api/threads/{source_tid}")
        src_mid = src["messages"][0]["id"]

        b = await req("POST", "/api/threads", {"to": "s2", "title": "Host", "text": "look at this"})
        host_tid = b["thread"]["id"]
        await req("POST", f"/api/threads/{host_tid}/messages",
                  {"session": "s2", "text": "quoting it", "embeds": [src_mid, "m-deadbeef"]})

        # The stored message carries references only -- no copy of the text.
        host = await req("GET", f"/api/threads/{host_tid}?reader=s2")
        msg = [m for m in host["messages"] if m.get("embeds")][0]
        assert msg["embeds"] == [{"thread": "", "id": src_mid}, {"thread": "", "id": "m-deadbeef"}]
        cards = msg["embed_cards"]
        assert [c["status"] for c in cards] == ["ok", "missing"]
        assert cards[0]["thread"] == source_tid and cards[0]["session"] == "s1"
        assert cards[0]["excerpt"].startswith("the original text")
        assert "excerpt" not in cards[1]                   # nothing to show, but the place is named
        assert cards[1]["id"] == "m-deadbeef"

        # A reference to a message of a thread named explicitly resolves too,
        # and a body that is only a reference is still a message.
        await req("POST", f"/api/threads/{host_tid}/messages",
                  {"session": "s2", "text": "named", "embeds": [f"{source_tid}/{src_mid}"]})
        host = await req("GET", f"/api/threads/{host_tid}?reader=s2")
        named = [m for m in host["messages"] if m.get("embeds")][-1]
        assert named["embeds"] == [{"thread": source_tid, "id": src_mid}]
        assert named["embed_cards"][0]["status"] == "ok"

        # A reference to a thread of another daemon (the user's permission
        # branch): the reader holds a guest pointer for it here, so the card
        # is the remote shape -- title and owner session only, no text this
        # daemon never read. Without the pointer the same reference is
        # missing, so the two branches are told apart by the store row.
        S.ThreadStore(tmp_path / "threads.sqlite3").remote_guest_put(
            "s2", "pcB", "th-abcdef01", owner="s9", title="Elsewhere")
        await req("POST", f"/api/threads/{host_tid}/messages",
                  {"session": "s2", "text": "remote", "embeds": ["th-abcdef01/m-5a6b7c8d"]})
        await req("POST", f"/api/threads/{host_tid}/messages",
                  {"session": "s2", "text": "no pointer",
                   "embeds": ["th-baadf00d/m-5a6b7c8d"]})
        host = await req("GET", f"/api/threads/{host_tid}?reader=s2")
        far = [m for m in host["messages"]
               if (m.get("embeds") or [{}])[0].get("thread") == "th-abcdef01"][-1]
        card = far["embed_cards"][0]
        assert card["status"] == "remote"
        assert card["thread"] == "th-abcdef01" and card["id"] == "m-5a6b7c8d"
        assert card["session"] == "s9" and card["title"] == "Elsewhere"
        assert "excerpt" not in card and "author" not in card     # nothing it never read
        lone = [m for m in host["messages"]
                if (m.get("embeds") or [{}])[0].get("thread") == "th-baadf00d"][-1]
        assert lone["embed_cards"][0]["status"] == "missing"

        # A reference that names no message is refused where it is written.
        await req("POST", f"/api/threads/{host_tid}/messages",
                  {"session": "s2", "text": "bad", "embeds": ["th-abcdef"]}, status=400)

        # The list keeps the deterministic shape: two polls of the same state
        # answer the same rev, because resolution never runs on that path.
        one = await req("GET", "/api/threads?session=s2")
        two = await req("GET", "/api/threads?session=s2")
        assert one["rev"] and one["rev"] == two["rev"]
        assert all("embed_cards" not in m for t in one["threads"] for m in (t.get("last") or {},))

    run(tmp_path, scenario)


def test_a_message_embeds_a_plan_item_as_a_card(tmp_path):
    """claunch-8aw16.11: a plan item reference resolves to a live card.

    The parent note's rule for 8aw16.10 applies to plan items too -- a live
    reference (the item's own title, kind and state as they stand now), and a
    card that cannot be resolved still names the session it was written for
    so its link works. The reference grammar is `plan:<session>/<item-id>`,
    and a malformed one is refused where it is written."""

    from claude_launcher.daemon import paths as daemon_paths
    from claude_launcher.plan import store as plan_store

    async def scenario(req, mgr):
        plans = plan_store.PlanStore(daemon_paths.plan_db())
        plans.set("s1", "s1", 0, title="Ship X", steps=[
            {"id": "p-read", "title": "기존 경로 읽기", "detail": "app.js 파서", "status": "doing"},
        ])

        b = await req("POST", "/api/threads", {"to": "s2", "title": "Host", "text": "look"})
        host_tid = b["thread"]["id"]
        await req("POST", f"/api/threads/{host_tid}/messages",
                  {"session": "s2", "text": "the plan item",
                   "embeds": ["plan:s1/p-read", "plan:s1/n-gone", {"plan": {"session": "s1", "item": "p-read"}}]})

        host = await req("GET", f"/api/threads/{host_tid}?reader=s2")
        msg = [m for m in host["messages"] if m.get("embeds")][0]
        # References only, and the duplicate reference is folded: the same
        # item named twice is one card.
        assert msg["embeds"] == [{"plan": {"session": "s1", "item": "p-read"}},
                                 {"plan": {"session": "s1", "item": "n-gone"}}]
        cards = msg["embed_cards"]
        assert [c["status"] for c in cards] == ["ok", "missing"]
        assert cards[0]["title"] == "기존 경로 읽기"
        assert cards[0]["kind"] == "step" and cards[0]["state"] == "doing"
        assert cards[0]["detail"].startswith("app.js 파서")
        # A card that cannot be resolved names its session and nothing it
        # could not read, and the client still links it to that pane.
        assert cards[1]["session"] == "s1" and "title" not in cards[1]
        assert cards[1]["plan"] == {"session": "s1", "item": "n-gone"}

        # An item the plan does not have is a missing card, not an error.
        await req("POST", f"/api/threads/{host_tid}/messages",
                  {"session": "s2", "text": "gone", "embeds": ["plan:s9/p-read"]})
        host = await req("GET", f"/api/threads/{host_tid}?reader=s2")
        gone = [m for m in host["messages"] if m.get("embeds")][-1]
        assert gone["embed_cards"][0]["status"] == "missing"
        assert gone["embed_cards"][0]["session"] == "s9"

        # Malformed plan references are refused where they are written.
        for bad in ("plan:", "plan:s1/", "plan:/p-read"):
            await req("POST", f"/api/threads/{host_tid}/messages",
                      {"session": "s2", "text": "bad", "embeds": [bad]}, status=400)

    run(tmp_path, scenario, names=("s1", "s2"))


def test_the_persons_routes_read_a_session_in_the_body(tmp_path):
    """claunch-ra1vt: ``mark_read``, ``topic-refresh`` and ``favorite`` decide
    their 403 through ``actors.for_request``, which reads the body as well as
    the header. Their docstrings say a request that names a session there is
    that agent; two of the three never read a body before, so the rule was
    unenforced wherever a caller sent one."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "T", "text": "hi"}))["thread"]["id"]

        await req("POST", f"/api/threads/{tid}/favorite", {"session": "s1"}, status=403)
        await req("POST", f"/api/threads/{tid}/topic-refresh", {"session": "s1"}, status=403)
        await req("GET", f"/api/threads/{tid}?mark_read=1", {"session": "s1"}, status=403)

        # the person names nothing: all three are theirs
        await req("POST", f"/api/threads/{tid}/favorite", {})
        await req("POST", f"/api/threads/{tid}/topic-refresh", {})
        marked = await req("GET", f"/api/threads/{tid}?mark_read=1")
        assert marked["thread"]["user_read"] == marked["thread"]["last_seq"]

    run(tmp_path, scenario)


def test_a_post_logs_its_segments_so_the_persons_wait_can_be_split(tmp_path, caplog):
    """claunch-7v2e7: the pane draws the text the person just sent only after
    this handler answers, and reads the thread again right after. So the wait
    is the post plus that read, and from outside the two look the same. The
    log line names every leg the post spends time in -- without it, a slow
    post and a slow read cannot be told apart on a live daemon."""
    seen = []

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "Segments", "text": "one"}))["thread"]["id"]
        with caplog.at_level("INFO", logger="claude_launcher.daemon.threads_api"):
            await req("POST", f"/api/threads/{tid}/messages", {"text": "two"})
        seen.extend(r.getMessage() for r in caplog.records if "threads.post timing" in r.getMessage())
        assert tid in seen[0]

    run(tmp_path, scenario)
    assert len(seen) == 1, seen
    line = seen[0]
    for leg in ("pointer=", "operator=", "attachments=", "store=", "link=", "deliver=", "encode="):
        assert leg in line, line
    assert "total=" in line, line


def test_a_read_is_one_hop_however_many_replies_it_carries(tmp_path):
    """claunch-jh22y: the read's cost was event-loop hops, not queries -- one
    per reply (71 on the 200-message page that took 42.5 s) plus four fixed
    ones. Now the page and everything drawn on it (pointer check, read,
    replies' origins, gate cards, embed cards, QA links) is one hop, and the
    count does not move with the number of replies in either direction."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "Hops", "text": "m0"}))["thread"]["id"]
        origin = (await req("GET", f"/api/threads/{tid}"))["messages"][0]

        # a page with no reply at all
        threads_api.HOPS.clear()
        plain = await req("GET", f"/api/threads/{tid}?limit=20")
        assert list(threads_api.HOPS) == ["read"]
        assert "reply_to_message" not in plain["messages"][0]

        # and a page where every message but the first answers one
        for i in range(1, 13):
            await req("POST", f"/api/threads/{tid}/messages",
                      {"session": "s1", "text": f"m{i}", "reply_to": origin["id"]})
        for limit in (20, 200):
            threads_api.HOPS.clear()
            page = await req("GET", f"/api/threads/{tid}?limit={limit}")
            assert list(threads_api.HOPS) == ["read"], (limit, list(threads_api.HOPS))
            replies = [m for m in page["messages"] if m.get("reply_to")]
            assert len(replies) == 12
            assert [m["reply_to_message"]["id"] for m in replies] == [origin["id"]] * 12
            assert [m["body"] for m in page["messages"]] == [f"m{i}" for i in range(13)]
    run(tmp_path, scenario)


def test_a_remote_thread_is_relayed_without_reading_it_here(tmp_path, monkeypatch):
    """claunch-jh22y: folding the read's hops must not reorder its branches.
    The pointer check comes first, so a thread of another daemon is relayed
    and never read (nor annotated, nor linked) on this one; the person's
    ``mark_read`` refusal comes next, before a read that would move their
    position -- that order is what the hop and the 403 keep."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "T", "text": "m0"}))["thread"]["id"]
        seen = []

        def spy_read(self, *a, **kw):
            seen.append("read")
            raise AssertionError("a remote thread must not be read here")

        async def relay(app, reader, pointer, path, out):
            seen.append("relay")
            return web.json_response({"relayed": path, "reader": reader})

        monkeypatch.setattr(S.ThreadStore, "read", spy_read)
        monkeypatch.setattr(threads_api.shadow_threads, "remote_pointer",
                            lambda app, actor, tid_: {"machine": "m", "thread": tid_})
        monkeypatch.setattr(threads_api.shadow_threads, "relay_guest", relay)
        threads_api.HOPS.clear()
        res = await req("GET", f"/api/threads/{tid}?reader=s2&limit=20")
        assert res == {"relayed": "/peer/shadow/guest/read", "reader": "s2"}
        assert seen == ["relay"] and list(threads_api.HOPS) == ["read"]
    run(tmp_path, scenario)


def test_a_refused_mark_read_costs_a_hop_and_reads_nothing(tmp_path):
    """claunch-jh22y: the refusal stays ahead of the store read, so the hop
    it costs moves no read position and answers 403 as before."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "T", "text": "m0"}))["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": "m1"})
        threads_api.HOPS.clear()
        await req("GET", f"/api/threads/{tid}?mark_read=1", status=403,
                  headers={"X-Claunch-Actor": "agent:s1"})
        assert list(threads_api.HOPS) == ["read"]
        assert (await req("GET", f"/api/threads/{tid}"))["thread"]["user_read"] == 0
    run(tmp_path, scenario)


# -- the rail's since answer (claunch-ke84b) ---------------------------------

def test_the_rail_since_answers_only_the_sessions_that_moved(tmp_path):
    """The dashboard sends its stamp back as `since`; a poll that finds
    nothing changed costs `unchanged` with no rows at all, and a poll after a
    write costs that session's whole row -- never the 1.4 MB rail."""
    @_run_shared(tmp_path)
    async def scenario(req, mgr, store, shared):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Rail"}))["thread"]["id"]
        await req("POST", "/api/threads", {"session": "s2", "title": "Other"})
        # The window is `updated_at >=` so a same-second write is never missed;
        # aging s2 keeps "only the changed session" a fact of the test rather
        # than a race with the clock.
        with sqlite3.connect(str(store.path)) as raw:
            raw.execute("UPDATE threads SET updated_at = '2020-01-01T00:00:00+00:00'"
                        " WHERE session = 's2'")
        first = await req("GET", "/api/threads/rail")
        assert first["partial"] is False and isinstance(first["stamp"], str)
        assert set(first["sessions"]) == {"s1", "s2"}

        quiet = await req("GET", f"/api/threads/rail?since={first['stamp']}")
        assert quiet["unchanged"] is True and "sessions" not in quiet
        # The nudge map rides every answer: its clock can move it without
        # moving the watermark the rows are keyed on.
        assert quiet["nudges_error"] is False and isinstance(quiet["nudges"], dict)

        await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": "an answer"})
        part = await req("GET", f"/api/threads/rail?since={first['stamp']}")
        assert part["partial"] is True and set(part["sessions"]) == {"s1"}
        assert part["stamp"] != first["stamp"]

        # A whole answer is unchanged by the incremental one, and the two
        # live in the cache side by side (the query is part of the key).
        whole = await req("GET", "/api/threads/rail")
        assert whole["partial"] is False and set(whole["sessions"]) == {"s1", "s2"}
        assert whole["sessions"]["s1"] == part["sessions"]["s1"]


def test_the_rail_since_a_stale_stamp_gets_the_whole_answer(tmp_path):
    @_run_shared(tmp_path)
    async def scenario(req, mgr, store, shared):
        await req("POST", "/api/threads", {"session": "s1", "title": "Rail"})
        res = await req("GET", "/api/threads/rail?since=not-a-stamp")
        assert res["partial"] is False and set(res["sessions"]) == {"s1"}
        assert isinstance(res["stamp"], str)


def test_reply_all_stops_fanning_out_after_the_depth_bound(tmp_path):
    """claunch-lzqdw: with three guests the bound is visible. A nameless
    reply widens to the quoted message's whole audience for
    REPLY_WIDEN_DEPTH replies and then reaches only the author it quotes."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Bound"}))["thread"]["id"]
        for g in ("s2", "s3", "s4"):
            await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": g})
        seed = await req("POST", f"/api/threads/{tid}/messages", {"text": "@s2 @s3 @s4 start"})
        cur = seed["message"]["id"]

        def counts():
            return {n: len(s.delivered) for n, s in mgr.sessions.items()}

        who = ["s2", "s3"]
        widened = []
        for i in range(9):
            base = counts()
            res = await req("POST", f"/api/threads/{tid}/messages",
                            {"session": who[i % 2], "text": f"왕복 {i}", "reply_to": cur})
            cur = res["message"]["id"]
            widened.append(bool((res.get("mentions") or {}).get("reply")))
        assert widened[:3] == [True, True, True]
        assert not any(widened[3:]), widened
    run(tmp_path, scenario, names=("s1", "s2", "s3", "s4"))


def test_the_owner_carries_what_it_was_not_typed(tmp_path):
    """claunch-lzqdw: the owner's typed position is open from the thread's
    creation, so a message routed past it between two guests is carried into
    the next block it is typed -- not only a guest's."""
    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"session": "s1", "title": "Owner"}))["thread"]["id"]
        for g in ("s2", "s3"):
            await req("POST", f"/api/threads/{tid}/guests", {"session": "s1", "guest": g})
        await req("POST", f"/api/threads/{tid}/messages", {"session": "s2", "text": "@s3 하나"})
        await req("POST", f"/api/threads/{tid}/messages", {"session": "s2", "text": "@s3 둘"})
        res = await req("POST", f"/api/threads/{tid}/messages", {"session": "s3", "text": "@s1 셋"})
        assert res["carried"] == {"messages": 2, "more": 0}
        assert "하나" in mgr.sessions["s1"].delivered[-1] and "둘" in mgr.sessions["s1"].delivered[-1]
    run(tmp_path, scenario, names=("s1", "s2", "s3"))


def test_a_link_card_is_refused_for_an_unknown_workspace_and_read_with_its_addresses(tmp_path, monkeypatch):
    """claunch-qssy1: ``link`` on a post makes a gds6 page link card. Its
    workspace must be one a milestone planner block names, its route must stay
    under the planner screen, and the read joins the route to every public
    address the setting names for the workspace's server."""
    from claude_launcher import store as cfg_store
    from claude_launcher import thread_link_cards

    server = "http://127.0.0.1:8888"
    monkeypatch.setattr(thread_link_cards, "server_for",
                        lambda ws, wait=0.0: (server, "") if ws == "shelter-zero" else (None, "no planner block"))
    monkeypatch.setattr(cfg_store, "daemon_config", lambda: {"fleet_planner_public": {server: [
        {"name": "LAN", "url": "https://yusanghyun-d06:8443/t/gds6"},
        {"name": "relay", "url": "https://relay.example/t/gds6"}]}})
    route = "#/frames/f1?tab=delivery&decision=impl.44b7e02213e3"

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "gds6"}))["thread"]["id"]
        bad = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s1", "link": {"workspace": "nowhere", "path": route, "title": "t"}}, status=400)
        assert "not a known gds6 planner workspace" in bad["error"] and "no planner block" in bad["error"]
        bad = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s1", "link": {"workspace": "shelter-zero", "path": "https://x/#/a",
                                                   "title": "t"}}, status=400)
        assert "hash route" in bad["error"]
        bad = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s1", "link": {"path": route, "title": "t"}}, status=400)
        assert "workspace is required" in bad["error"]
        before = len((await req("GET", f"/api/threads/{tid}"))["messages"])
        link = {"workspace": "shelter-zero", "path": route, "title": "결정 하나", "question": "앞점 연장?",
                "recommendation": "extend-front-point"}
        res = await req("POST", f"/api/threads/{tid}/messages", {"session": "s1", "text": "봐 주세요", "link": link})
        assert res["message"]["data"]["link_card"] == {**link, "lead": "봐 주세요"}
        read = await req("GET", f"/api/threads/{tid}")
        assert len(read["messages"]) == before + 1
        card = read["messages"][-1]["data"]["link_card"]
        assert card["links"] == [
            {"name": "LAN", "url": "https://yusanghyun-d06:8443/t/gds6/w/shelter-zero/plane/" + route},
            {"name": "relay", "url": "https://relay.example/t/gds6/w/shelter-zero/plane/" + route}]
        body = read["messages"][-1]["body"]
        assert "앞점 연장?" in body and "extend-front-point" in body and "/w/shelter-zero/plane/" + route in body
        listed = await req("GET", "/api/threads?session=s1")
        assert "links" not in listed["threads"][0]["last"]["data"]["link_card"], \
            "the polled list carries no addresses"

    run(tmp_path, scenario)


def test_the_first_link_card_after_a_start_waits_for_the_cold_server_table(tmp_path, monkeypatch):
    """claunch-5ms4g: right after a daemon start the gds6 server table is
    still being built (18.8 s for 12 boards measured), and the first post
    used to give up after 5 s. A cold table is now waited for: the build
    here finishes after 1 s, and the post waits for it and lands."""
    import threading
    from claude_launcher import store as cfg_store
    from claude_launcher import thread_cards_gds6 as G

    server = "https://gds6.example.com"
    gate = threading.Event()

    def build():
        gate.wait(10)
        return {"shelter-zero": [server]}

    monkeypatch.setattr(G, "SERVERS", G.ServerTable(build))
    monkeypatch.setattr(cfg_store, "daemon_config", lambda: {})
    route = "#/frames/f1?tab=delivery"

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "gds6"}))["thread"]["id"]
        threading.Timer(1.0, gate.set).start()
        t0 = time.monotonic()
        res = await req("POST", f"/api/threads/{tid}/messages",
                        {"session": "s1", "link": {"workspace": "shelter-zero", "path": route, "title": "t"}})
        assert time.monotonic() - t0 >= 0.9, "the post waited for the build"
        assert res["message"]["data"]["link_card"]["workspace"] == "shelter-zero"
        read = await req("GET", f"/api/threads/{tid}")
        assert read["messages"][-1]["data"]["link_card"]["links"] == [
            {"name": "gds6.example.com", "url": f"{server}/w/shelter-zero/plane/{route}"}]

    run(tmp_path, scenario)


def test_a_person_rechecks_one_link_card_now_and_a_press_within_the_gap_is_refused(tmp_path, monkeypatch):
    """claunch-qssy1.2: 다시 확인 reads the card's gds6 status now and
    answers the card as a read draws it. Only the person presses it; the
    same card is read at most once per gap; an unreachable gds6 is a 502
    with the card unchanged."""
    from claude_launcher import store as cfg_store
    from claude_launcher import thread_cards_gds6 as G
    from claude_launcher.daemon import actors
    from claude_launcher.daemon import link_card_clock as lcc

    server = "https://gds6.example.com"
    monkeypatch.setattr(G, "SERVERS", G.ServerTable(lambda: {"shelter-zero": [server]}))
    assert G.SERVERS.lookup("shelter-zero", 10.0)[0] == server
    monkeypatch.setattr(cfg_store, "daemon_config", lambda: {})
    route = "#/frames/f1?tab=delivery"
    said = {"state": {"status": "waiting", "kind": "decision"}}
    reads, told, now = [], [], [1000.0]

    def read(srv, ws, routes):
        reads.append((srv, ws, list(routes)))
        if isinstance(said["state"], Exception):
            raise said["state"]
        return {r: said["state"] for r in routes}

    clock = lcc.Clock(threads=S.ThreadStore(tmp_path / "threads.sqlite3"), server_for=lambda ws: server,
                      read=read, notify=lambda s, k, x: told.append(s) or True, cfg={}, clock=lambda: now[0])

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "gds6"}))["thread"]["id"]
        mid = (await req("POST", f"/api/threads/{tid}/messages",
                         {"session": "s1", "link": {"workspace": "shelter-zero", "path": route,
                                                    "title": "t"}}))["message"]["id"]
        plain = (await req("POST", f"/api/threads/{tid}/messages", {"text": "글"}))["message"]["id"]
        path = f"/api/threads/{tid}/messages/{mid}/link-recheck"

        await req("POST", path, {}, status=403, headers={actors.SESSION_HEADER: "s1"})
        await req("POST", path, {"session": "s1"}, status=403)
        await req("POST", path, {}, status=403, headers={"Authorization": "Bearer x"})
        await req("POST", f"/api/threads/{tid}/messages/{plain}/link-recheck", {}, status=404)
        assert reads == []

        got = await req("POST", path, {})
        assert got["result"] == "changed" and got["card"]["state"]["status"] == "waiting"
        assert got["card"]["links"] == [{"name": "gds6.example.com",
                                         "url": f"{server}/w/shelter-zero/plane/{route}"}]
        assert got["checked_at"]
        again = await req("POST", path, {}, status=429)
        assert again["retry_after"] == 10 and len(reads) == 1, "a press within the gap does not read"

        now[0] += 10
        said["state"] = {"status": "answered", "kind": "decision", "answer": {"option": "x"}}
        got = await req("POST", path, {})
        assert got["result"] == "changed" and got["card"]["state"]["status"] == "answered"
        assert told == ["s1"], "the answer's notice goes out once"
        read_back = await req("GET", f"/api/threads/{tid}")
        card = [m for m in read_back["messages"] if m["id"] == mid][0]["data"]["link_card"]
        assert card["state"]["status"] == "answered"

        now[0] += 10
        said["state"] = OSError("connection refused")
        down = await req("POST", path, {}, status=502)
        assert down["result"] == "unreachable" and "connection refused" in down["error"]
        now[0] += 10
        said["state"] = {"status": "answered", "kind": "decision", "answer": {"option": "x"}}
        assert (await req("POST", path, {}))["result"] == "unchanged"
        assert told == ["s1"]

    run(tmp_path, scenario, names=("s1",), auth=True, app_keys={"link_card_clock": clock})


def test_a_recheck_never_waits_for_a_cold_server_table(tmp_path, monkeypatch):
    """claunch-qssy1.2 (s1433's note): the post's cold wait (claunch-5ms4g)
    is not the recheck's: with no table built yet the answer is a 503 at
    once, and the press is not counted against the card's gap. A daemon
    without the status clock answers 503 too."""
    import threading
    from claude_launcher import store as cfg_store
    from claude_launcher import thread_cards_gds6 as G
    from claude_launcher.daemon import link_card_clock as lcc

    gate = threading.Event()

    def build():
        gate.wait(10)
        return {"shelter-zero": ["https://gds6.example.com"]}

    monkeypatch.setattr(G, "SERVERS", G.ServerTable(build))
    monkeypatch.setattr(cfg_store, "daemon_config", lambda: {})
    clock = lcc.Clock(threads=S.ThreadStore(tmp_path / "threads.sqlite3"), server_for=lambda ws: None,
                      read=lambda *a: {}, notify=lambda *a: True, cfg={})

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "gds6"}))["thread"]["id"]
        # posted through the store: the API's post would wait for the table
        mid = S.ThreadStore(tmp_path / "threads.sqlite3").post(
            "s1", tid, "", link={"workspace": "shelter-zero", "path": "#/frames/f1", "title": "t"})["message"]["id"]
        assert G.SERVERS.cold
        t0 = time.monotonic()
        cold = await req("POST", f"/api/threads/{tid}/messages/{mid}/link-recheck", {}, status=503)
        assert time.monotonic() - t0 < 3, "no cold wait"
        assert "읽는 중" in cold["error"]
        assert clock.rechecked == {}, "a refused press is not counted"
        gate.set()

    try:
        run(tmp_path, scenario, names=("s1",), auth=True, app_keys={"link_card_clock": clock})
    finally:
        gate.set()

    async def no_clock(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "x"}))["thread"]["id"]
        mid = S.ThreadStore(other / "threads.sqlite3").post(
            "s1", tid, "", link={"workspace": "shelter-zero", "path": "#/frames/f1", "title": "t"})["message"]["id"]
        await req("POST", f"/api/threads/{tid}/messages/{mid}/link-recheck", {}, status=503)

    other = tmp_path / "b"
    other.mkdir()
    monkeypatch.setattr(G, "SERVERS", G.ServerTable(lambda: {"shelter-zero": ["https://gds6.example.com"]}))
    G.SERVERS.lookup("shelter-zero", 10.0)
    run(other, no_clock, names=("s1",), auth=True)


def test_a_link_card_post_waits_the_cold_wait_and_a_table_still_unread_is_a_503(tmp_path, monkeypatch):
    """s1433-bl's review of claunch-5ms4g: the post looks the server up
    with POST_COLD_WAIT (measured here, not inferred from a fast fake), and
    a server list that is still unread after it is a 503 that says so, not a
    400 that calls the workspace unknown."""
    from claude_launcher import store as cfg_store
    from claude_launcher import thread_cards_gds6 as G
    from claude_launcher import thread_link_cards as tlc

    monkeypatch.setattr(cfg_store, "daemon_config", lambda: {})
    waits = []
    real = tlc.server_for

    def spy(ws, wait=0.0):
        waits.append(wait)
        return real(ws, 0.0)

    monkeypatch.setattr(tlc, "server_for", spy)

    def build():
        raise RuntimeError("boards unreadable")

    monkeypatch.setattr(G, "SERVERS", G.ServerTable(build))
    route = "#/frames/f1"

    async def scenario(req, mgr):
        tid = (await req("POST", "/api/threads", {"to": "s1", "title": "gds6"}))["thread"]["id"]
        cold = await req("POST", f"/api/threads/{tid}/messages",
                         {"session": "s1", "link": {"workspace": "shelter-zero", "path": route, "title": "t"}},
                         status=503)
        assert waits == [tlc.POST_COLD_WAIT]
        assert "아직 읽지 못했다" in cold["error"] and "not a known" not in cold["error"]
        monkeypatch.setattr(G, "SERVERS", G.ServerTable(lambda: {"shelter-zero": ["https://gds6.example.com"]}))
        G.SERVERS.lookup("shelter-zero", 10.0)
        unknown = await req("POST", f"/api/threads/{tid}/messages",
                            {"session": "s1", "link": {"workspace": "nowhere", "path": route, "title": "t"}},
                            status=400)
        assert "not a known gds6 planner workspace" in unknown["error"]

    run(tmp_path, scenario)
