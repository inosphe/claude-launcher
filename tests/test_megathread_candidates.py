"""The mega thread picker's candidates (daemon/megathread_api.py, claunch-e303z.2).

The page used to read ``/api/sessions?view=rail&state=all`` on every visit --
13,392 rows, 17.5 MB, 25.6 s for the first read after a boot (2026-12-14) --
for a picker that opens on the running sessions. ``GET
/api/megathreads/candidates?status=<chips>`` answers each status chip from
the rail's own partition read, cut to the fields the picker draws.

C1 each chip answers exactly the records ``session_category`` files under it
C2 no status is the running chip; an unknown one is a 400, not an empty list
C3 a row keeps the keys the page reads and drops the rest
C4 every key the page reads off a row is a key the cut keeps
C5 the mesh roster is joined for the rows answered
C6 with the shared-reads store on, a transition between two reads is in the
   second read: in-daemon state writes invalidate the stored session list
   this route reads through (the user's rule in th-48d96d m-ffa94729), for
   each transition a record can make
"""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import megathread_api, session as session_mod
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.mesh import Member, MeshManager
from claude_launcher.daemon.session import DeadSession
from test_daemon_e2e import _manager

T0 = "2026-12-01T00:00:00+00:00"
BEARER = {"Authorization": "Bearer sekrit"}
PAGE = (Path(__file__).resolve().parents[1] / "src" / "claude_launcher" / "web" / "static"
        / "megathread-page.js")
CHIPS = list(megathread_api.CANDIDATE_STATES)


def _record(mgr, name, *, running=False, **kw):
    record = DeadSession(SessionDef(name=name, harness="claude", cwd="/w"), created_at=T0, **kw)
    mgr._sessions[name] = record
    if running:
        record.exited = False
    return record


def _fleet(mgr):
    """One record per partition, named after it."""
    _record(mgr, "running", running=True)
    _record(mgr, "killed", exit_code=0)
    _record(mgr, "paused", exit_code=0, paused_at=T0)
    _record(mgr, "hold", exit_code=0, held_at=T0)
    _record(mgr, "delayed", exit_code=0, held_at=T0, delayed_at=T0)
    _record(mgr, "failed", exit_code=1, failed_at=T0)
    _record(mgr, "archived", exit_code=0, archived_at=T0)


async def _client(mgr, tmp_path, *, max_age=0.0):
    app = build_app(mgr, "sekrit", started_at=time.monotonic(),
                    mesh=MeshManager(mgr, root=tmp_path / "mesh"),
                    shared_read_max_age=max_age)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


async def _candidates(client, status=None):
    path = "/api/megathreads/candidates"
    if status is not None:
        path += f"?status={status}"
    resp = await client.get(path, headers=BEARER)
    return resp.status, await resp.json()


def _by_chip(mgr) -> dict:
    """The oracle: each chip's names, from ``session_category`` itself."""
    out = {chip: set() for chip in CHIPS}
    for name, record in mgr._sessions.items():
        out[session_mod.session_category(record)].add(name)
    return out


# ------------------------------------------------------------------ C1, C2


@pytest.mark.parametrize("chip", CHIPS)
def test_each_chip_answers_its_partition(home, tmp_path, chip):
    async def run():
        mgr = _manager()
        _fleet(mgr)
        client = await _client(mgr, tmp_path)
        try:
            status, doc = await _candidates(client, chip)
            assert status == 200, doc
            assert {row["name"] for row in doc["sessions"]} == _by_chip(mgr)[chip] == {chip}
            assert doc["statuses"] == [chip]
        finally:
            await client.close()

    asyncio.run(run())


def test_several_chips_are_one_read_without_repeats(home, tmp_path):
    async def run():
        mgr = _manager()
        _fleet(mgr)
        client = await _client(mgr, tmp_path)
        try:
            status, doc = await _candidates(client, "paused,running,paused")
            assert status == 200, doc
            names = [row["name"] for row in doc["sessions"]]
            assert sorted(names) == ["paused", "running"]
            assert doc["statuses"] == ["paused", "running"]
        finally:
            await client.close()

    asyncio.run(run())


def test_no_status_is_the_running_chip(home, tmp_path):
    async def run():
        mgr = _manager()
        _fleet(mgr)
        client = await _client(mgr, tmp_path)
        try:
            status, doc = await _candidates(client)
            assert status == 200, doc
            assert [row["name"] for row in doc["sessions"]] == ["running"]
        finally:
            await client.close()

    asyncio.run(run())


def test_an_unknown_status_is_refused(home, tmp_path):
    async def run():
        mgr = _manager()
        _fleet(mgr)
        client = await _client(mgr, tmp_path)
        try:
            status, doc = await _candidates(client, "running,exited")
            assert status == 400
            assert "exited" in doc["error"]
        finally:
            await client.close()

    asyncio.run(run())


def test_the_chips_are_the_pages_categories():
    """The route's chips and the page's are one list: a chip the page draws
    and the route refuses would answer 400 on every click."""
    src = PAGE.read_text(encoding="utf-8")
    m = re.search(r"const CATEGORIES = \[([^\]]*)\]", src)
    assert m, "CATEGORIES is in megathread-page.js"
    assert re.findall(r'"([a-z]+)"', m.group(1)) == CHIPS


# ------------------------------------------------------------------ C3, C4


def test_a_row_keeps_what_the_page_reads():
    row = {
        "name": "s1", "status": "idle", "project": "p", "branch": "b", "issue": "i",
        "cwd": "/w", "conversation_id": "c", "created_by": "x", "ended_by": "y",
        "progress": {"text": "3/5", "steps": [1, 2, 3]},
        "briefing": {"one_line": "o", "now": "n", "state": "working", "digest": "d" * 400},
        "last_activity_at": T0,
    }
    out = megathread_api.candidate_row(row)
    assert set(out) == {"name", "status", "project", "branch", "issue", "progress",
                        "briefing", "last_activity_at"}
    assert out["progress"] == {"text": "3/5"}
    assert out["briefing"] == {"one_line": "o", "now": "n"}
    assert megathread_api.candidate_row({"name": "s", "briefing": "digest"})["briefing"] == "digest"
    assert megathread_api.candidate_row({"name": "s", "progress": {}})["progress"] is None


#: The page's functions that take a session record (``s``/``row``) apart.
ROW_READERS = ("sessionCategory", "sessionLine", "metaLine", "roleOf", "briefLine",
               "matchesFilter", "sortRows", "hierarchyOrder", "keepsRow", "pickerRows",
               "filterChoices", "sessionNames", "mergeCandidates")


def _function(src: str, name: str) -> str:
    start = src.index(f"function {name}(")
    depth = 0
    for j in range(src.index("{", start), len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if not depth:
                return src[start:j + 1]
    raise AssertionError(f"unbalanced {name}")


def test_every_row_key_the_page_reads_is_kept():
    """Read the page for the keys it takes off a session row -- ``s.<key>``,
    ``row.<key>``, the sort keys -- and hold them against the cut. A key the
    page reads that the cut drops draws an empty column on every row."""
    src = PAGE.read_text(encoding="utf-8")
    keys = set(re.findall(r'key: "([a-z_]+)"', src))  # SORTS
    for name in ROW_READERS:
        body = _function(src, name)
        keys |= set(re.findall(r"\b(?:s|row)\.([a-z_]+)\b", body))
    assert {"name", "status", "parent", "archived_at", "last_activity_at"} <= keys, sorted(keys)
    assert keys <= set(megathread_api.CANDIDATE_FIELDS), sorted(
        keys - set(megathread_api.CANDIDATE_FIELDS))
    brief = re.search(r"function briefLine\(session\) \{(.*?)\n  \}", src, re.S).group(1)
    read = re.findall(r'b(?:\.([a-z_]+)|\["([a-z-]+)"\])', brief)
    briefing_keys = {a or b for a, b in read} - {""}
    assert briefing_keys == set(megathread_api.CANDIDATE_BRIEFING)


# ------------------------------------------------------------------ C5


def test_the_roster_is_joined_for_the_rows_answered(home, tmp_path):
    async def run():
        mgr = _manager()
        _fleet(mgr)
        client = await _client(mgr, tmp_path)
        mm = client.server.app["mesh"]
        mesh = mm.create("crew")
        mesh.members = {
            "lead": Member("lead", "running", role="leader"),
            "w": Member("w", "killed", role="worker"),
        }
        mm._persist_def(mesh)
        try:
            status, doc = await _candidates(client, "running")
            assert status == 200, doc
            assert set(doc["mesh_of"]) == {"running"}, "a member not answered is not joined"
            assert doc["mesh_of"]["running"]["mesh"] == "crew"
            assert "crew" in doc["mesh_names"]
            status, doc = await _candidates(client, "running,killed")
            assert doc["mesh_of"]["killed"] == {"mesh": "crew", "role": "worker"}
        finally:
            await client.close()

    asyncio.run(run())


# ------------------------------------------------------------------ C6


def _set(record, **fields):
    for key, value in fields.items():
        setattr(record, key, value)


#: (description, the record's fields before, the write, the chip it ends in)
TRANSITIONS = [
    ("running -> killed", {"running": True}, {"exited": True}, "killed"),
    ("killed -> paused", {"exit_code": 0}, {"paused_at": T0}, "paused"),
    ("paused -> killed (unpause)", {"exit_code": 0, "paused_at": T0}, {"paused_at": None}, "killed"),
    ("killed -> hold", {"exit_code": 0}, {"held_at": T0}, "hold"),
    ("hold -> delayed", {"exit_code": 0, "held_at": T0}, {"delayed_at": T0}, "delayed"),
    ("killed -> failed", {"exit_code": 1}, {"failed_at": T0}, "failed"),
    ("killed -> archived", {"exit_code": 0}, {"archived_at": T0}, "archived"),
    ("archived -> killed (restore)", {"exit_code": 0, "archived_at": T0},
     {"archived_at": None}, "killed"),
    ("killed -> running (respawn)", {"exit_code": 0}, {"exited": False}, "running"),
]


@pytest.mark.parametrize("why,before,write,after", TRANSITIONS, ids=[t[0] for t in TRANSITIONS])
def test_a_transition_between_two_reads_is_in_the_second(home, tmp_path, why, before, write, after):
    """The store is on (a long ``max_age``, so only an invalidation can make
    the second read differ). Every chip is read before the write -- each
    stored -- and again after it: the record is under its new chip, and
    under no other, in the second read."""

    async def run():
        mgr = _manager()
        _fleet(mgr)
        record = _record(mgr, "moving", **before)
        start = session_mod.session_category(record)
        client = await _client(mgr, tmp_path, max_age=300.0)
        try:
            for chip in CHIPS:
                status, doc = await _candidates(client, chip)
                assert status == 200, doc
                assert ("moving" in {r["name"] for r in doc["sessions"]}) == (chip == start), chip
            _set(record, **write)
            assert session_mod.session_category(record) == after, why
            for chip in CHIPS:
                status, doc = await _candidates(client, chip)
                names = {r["name"] for r in doc["sessions"]}
                assert ("moving" in names) == (chip == after), (why, chip, sorted(names))
                assert names == _by_chip(mgr)[chip], (why, chip)
        finally:
            await client.close()

    asyncio.run(run())


def test_the_store_is_what_the_second_read_would_have_served(home, tmp_path):
    """The control for C6: with the store on and no write between them, the
    second read is the stored answer -- so the transition tests above pass
    because the write invalidated it, not because nothing was stored."""

    async def run():
        mgr = _manager()
        _fleet(mgr)
        client = await _client(mgr, tmp_path, max_age=300.0)
        try:
            _status, doc = await _candidates(client, "killed")
            assert {r["name"] for r in doc["sessions"]} == {"killed"}
            # A record put in place with no write the daemon hears of: the
            # stored answer is what is served.
            mgr._sessions["ghost"] = DeadSession(
                SessionDef(name="ghost", harness="claude", cwd="/w"), created_at=T0, exit_code=0)
            _status, doc = await _candidates(client, "killed")
            assert "ghost" not in {r["name"] for r in doc["sessions"]}
        finally:
            await client.close()

    asyncio.run(run())
