"""The thread a session starts in (claunch-m21yg).

A create (``POST /api/sessions``) or spawn (``POST /api/sessions/<p>/children``)
request may carry three keys — ``thread_title``, ``thread_text`` and
``thread_guests`` — and the daemon opens that thread for the new session as it
starts: the session owns it, the first message is in it, and the named
sessions are seated as guests in the same write.

Pinned here:

- The thread exists after a create, owned by the new session, with the first
  message in it and its guests registered.
- The session is told about it in the opening — the same
  ``[claunch thread <id>]`` block a thread opened from the pane produces — so
  the conversation is where it answers, not the terminal.
- An empty fence opens nothing: a request with none of the keys, and one with
  all three blank, leaves the thread store exactly as it was.
- Every wrong answer is refused before the session exists: an unknown guest, a
  guest that is the session itself, a title or message over the store's limit,
  and more guests than the store takes. A refusal leaves no session and no
  thread.
- The spawn path behaves the same way, because it shares the second half.
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import lineage, profile, store
from claude_launcher.daemon import harness as harness_mod
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.threads import store as thread_store

BEARER = {"Authorization": "Bearer sekrit"}
CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)


def _register():
    store.update(lambda doc: doc.update(
        {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}))
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")


def _run(body, names=()):
    """Build the app the way the daemon does, with ``names`` already staged as
    sessions (a guest has to exist on this daemon for the request to be
    accepted)."""
    _register()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        reaped = []
        for name in names:
            sdef = harness_mod.SessionDef.from_dict(
                {"name": name, "cwd": str(Path.cwd()), "profile": "py", "harness": "py"})
            reaped.append(mgr.stage(sdef))
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            await body(client, mgr, app)
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def _threads(app) -> thread_store.ThreadStore:
    return app["threads"]


def _openings(monkeypatch) -> dict:
    """The opening text each staged session was launched with, read off the
    harness command line rather than out of the terminal."""
    seen: dict = {}
    real = harness_mod.build_command

    def spy(sdef, **kw):
        seen[sdef.name] = kw.get("opening", "")
        return real(sdef, **kw)

    monkeypatch.setattr(harness_mod, "build_command", spy)
    return seen


def test_a_create_opens_the_thread_and_seats_its_guests(home, tmp_path, monkeypatch):
    openings = _openings(monkeypatch)
    cwd = tmp_path / "repo"
    cwd.mkdir()

    async def body(client, mgr, app):
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x1", "profile": "py", "cwd": str(cwd), "beads": False,
            "task": "start the migration",
            "thread_title": "migration plan",
            "thread_text": "where do we start?",
            "thread_guests": ["s2"],
        })
        doc = await resp.json()
        assert resp.status == 201, doc
        assert doc["thread"]["title"] == "migration plan"
        assert doc["thread"]["guests"] == ["s2"]
        tid = doc["thread"]["id"]

        threads = _threads(app)
        t = threads.get(tid)
        assert t["session"] == "x1" and t["title"] == "migration plan"
        assert [m["body"] for m in threads.read(tid)["messages"]] == ["where do we start?"]
        assert [g["session"] for g in t["guests"]] == ["s2"]

        # The session is told the same way a thread opened from the pane
        # tells it: the block names the thread and says to answer there.
        opening = openings["x1"]
        assert f"[claunch thread {tid} \"migration plan\"]" in opening
        assert "opened a new thread with you" in opening
        assert f'thread_reply(thread_id="{tid}"' in opening

    _run(body, names=("s2",))


def test_an_empty_fence_opens_nothing(home, tmp_path, monkeypatch):
    openings = _openings(monkeypatch)
    cwd = tmp_path / "repo"
    cwd.mkdir()

    async def body(client, mgr, app):
        threads = _threads(app)
        for payload in ({}, {"thread_title": "", "thread_text": "  ",
                             "thread_guests": ""}):
            name = "x%d" % len(openings)
            resp = await client.post("/api/sessions", headers=BEARER, json={
                "name": name, "profile": "py", "cwd": str(cwd), "beads": False,
                "task": "plain", **payload,
            })
            doc = await resp.json()
            assert resp.status == 201, doc
            assert "thread" not in doc, (payload, doc.get("thread"))
        assert threads.list("x0")["threads"] == []
        # Nothing was written: a session with no fence has no thread at all.
        for name in ("x0", "x1"):
            assert "claunch thread" not in openings[name]

    _run(body)


def test_the_guests_are_the_list_the_daemon_checks(home, tmp_path, monkeypatch):
    """A repeated name is one guest (the store would refuse the second row),
    spaces around the commas are not part of a name, and the order written is
    the order seated."""
    _openings(monkeypatch)
    cwd = tmp_path / "repo"
    cwd.mkdir()

    async def body(client, mgr, app):
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x1", "profile": "py", "cwd": str(cwd), "beads": False,
            "task": "look",
            "thread_title": "shared",
            "thread_guests": [" s3 ", "s2", "s3", ""],
        })
        doc = await resp.json()
        assert resp.status == 201, doc
        # The list form is taken as given; the duplicate is dropped so the
        # store sees one row per guest.
        assert doc["thread"]["guests"] == ["s3", "s2"]

    _run(body, names=("s2", "s3"))


@pytest.mark.parametrize("payload, said", [
    ({"thread_guests": ["nope"]}, "no session 'nope' on this daemon"),
    ({"thread_title": "t", "thread_guests": ["x1"]}, "x1 owns the new thread"),
    ({"thread_title": "x" * (thread_store.MAX_TITLE + 1)}, "a thread title is at most"),
    ({"thread_text": "x" * (thread_store.MAX_BODY + 1)}, "first message is at most"),
    ({"thread_title": "t",
      "thread_guests": ["s%d" % i for i in range(1, thread_store.MAX_GUESTS + 2)]},
     "at most 5 guests"),
])
def test_a_wrong_fence_is_refused_before_a_session_exists(
        home, tmp_path, payload, said):
    cwd = tmp_path / "repo"
    cwd.mkdir()

    async def body(client, mgr, app):
        resp = await client.post("/api/sessions", headers=BEARER, json={
            "name": "x1", "profile": "py", "cwd": str(cwd), "beads": False,
            "task": "look", **payload,
        })
        assert resp.status == 400, (payload, await resp.text())
        assert said in (await resp.json())["error"]
        # Neither a session nor a thread is left behind.
        assert "x1" not in {s.sdef.name for s in mgr.list()}
        assert _threads(app).list("x1")["threads"] == []

    _run(body, names=tuple("s%d" % i for i in range(1, thread_store.MAX_GUESTS + 2)))


def test_a_spawn_carries_the_fence_too(home, tmp_path, monkeypatch):
    openings = _openings(monkeypatch)
    cwd = tmp_path / "repo"
    cwd.mkdir()

    async def body(client, mgr, app):
        # The parent has to exist first: a child is spawned under it.
        parent = await client.post("/api/sessions", headers=BEARER, json={
            "name": "p1", "profile": "py", "cwd": str(cwd), "beads": False,
            "task": "parent",
        })
        assert parent.status == 201, await parent.text()
        # No profile and no cwd: a child inherits both, and naming either is
        # refused unless the spawn policy allows it.
        resp = await client.post("/api/sessions/p1/children", headers=BEARER, json={
            "name": "c1", "beads": False,
            "task": "child work",
            "thread_title": "child thread",
            "thread_text": "report here",
            "thread_guests": ["s2"],
        })
        doc = await resp.json()
        assert resp.status == 201, doc
        tid = doc["thread"]["id"]
        threads = _threads(app)
        t = threads.get(tid)
        assert t["session"] == "c1"
        assert [m["body"] for m in threads.read(tid)["messages"]] == ["report here"]
        assert [g["session"] for g in t["guests"]] == ["s2"]
        assert f"[claunch thread {tid} \"child thread\"]" in openings["c1"]

    _run(body, names=("s2",))
