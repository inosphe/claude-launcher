"""The attention event log (claunch-5cijd.11, ``daemon/attention_log.py``).

What holds: the file is append-only (a trigger refuses UPDATE/DELETE); the
dashboard's events are validated, debounced and given ``refs`` by the daemon;
the terminal input path files one row per burst of a person's typing and none
for ``send-keys``; the merge pass copies session start/end and the timeline's
person-closed decisions once each without writing either source; ``GET``
returns a time range in order; and the kinds table in
``docs/context-summary.md`` equals ``ATTN_KINDS``. Paths live under the
launcher home of the ``home`` fixture (``tests/conftest.py``).
"""
from __future__ import annotations

import asyncio
import re
import sqlite3
import sys
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import lineage, profile, store
from claude_launcher.daemon import attention_log, paths
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.timeline.ledger import Ledger as TimelineLedger

DOC = Path(__file__).resolve().parent.parent / "docs" / "context-summary.md"


class Clock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def service(tmp_path, infos=None, clock=None, timeline=None):
    log_ = attention_log.AttentionLog(tmp_path / "attention.sqlite")
    return attention_log.Attention(
        log_, sessions=lambda: dict(infos or {}), clock=clock or Clock(),
        timeline_path=(lambda: timeline) if timeline is not None else
        (lambda: tmp_path / "no-timeline.sqlite3"))


# --------------------------------------------------------------------------- #
# the kinds table
# --------------------------------------------------------------------------- #
def test_the_doc_table_lists_the_code_kinds():
    text = DOC.read_text(encoding="utf-8")
    section = text[text.index("## 주의 사건 로그"):]
    section = section[section.index("### 사건 종류"):section.index("### 수집")]
    rows = re.findall(r"^\| `([a-z.]+)` \| ([a-z]+) \| (.+?) \|$", section, re.M)
    assert {k: (src, what) for k, src, what in rows} == attention_log.ATTN_KINDS
    assert [k for k, _, _ in rows] == list(attention_log.ATTN_KINDS)


def test_the_dashboard_module_knows_the_dashboard_kinds():
    js = (Path(attention_log.__file__).resolve().parent.parent
          / "web" / "static" / "attention.js").read_text(encoding="utf-8")
    block = js[js.index("const KINDS = new Set(["):js.index("]);", js.index("const KINDS"))]
    assert tuple(re.findall(r'"([a-z.]+)"', block)) == attention_log.DASHBOARD_KINDS


# --------------------------------------------------------------------------- #
# the store
# --------------------------------------------------------------------------- #
def test_rows_are_append_only(tmp_path):
    log_ = attention_log.AttentionLog(tmp_path / "a.sqlite")
    assert log_.append([{"at": 10.0, "kind": "tile.click", "session": "s1"}]) == 1
    db = sqlite3.connect(tmp_path / "a.sqlite")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        db.execute("UPDATE events SET kind = 'tile.focus'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        db.execute("DELETE FROM events")
    db.close()
    assert [r["kind"] for r in log_.range(0)] == ["tile.click"]
    log_.close()


def test_a_keyed_row_is_filed_once_and_unknown_kinds_are_refused(tmp_path):
    log_ = attention_log.AttentionLog(tmp_path / "a.sqlite")
    row = {"at": 5.0, "kind": "session.spawn", "session": "s1", "key": "life:s1:x"}
    assert log_.append([row]) == 1
    assert log_.append([row]) == 0
    with pytest.raises(attention_log.LogError):
        log_.append([{"at": 1.0, "kind": "glance"}])
    with pytest.raises(attention_log.LogError):
        log_.append([{"at": 1.0, "kind": "tile.click", "src": "elsewhere"}])
    log_.close()


def test_range_is_in_time_order_and_bounded(tmp_path):
    log_ = attention_log.AttentionLog(tmp_path / "a.sqlite")
    log_.append([{"at": t, "kind": k, "session": s} for t, k, s in (
        (30.0, "panel.open", "b"), (10.0, "tile.click", "a"),
        (20.0, "notice.click", "a"), (40.0, "tile.click", "b"))])
    assert [r["at"] for r in log_.range(0)] == [10.0, 20.0, 30.0, 40.0]
    assert [r["at"] for r in log_.range(15, 40)] == [20.0, 30.0]
    assert [r["at"] for r in log_.range(0, kinds=["tile.click"])] == [10.0, 40.0]
    assert [r["at"] for r in log_.range(0, session="a")] == [10.0, 20.0]
    assert [r["at"] for r in log_.range(0, limit=2)] == [10.0, 20.0]
    assert log_.counts(0) == {"panel.open": 1, "tile.click": 2, "notice.click": 1}
    log_.close()


# --------------------------------------------------------------------------- #
# the dashboard's events
# --------------------------------------------------------------------------- #
def test_post_fills_refs_and_debounces(tmp_path):
    clock = Clock()
    svc = service(tmp_path, {"s1": {"name": "s1", "issue": "claunch-x1", "parent": "s0"}}, clock)
    out = svc.post([{"kind": "tile.click", "session": "s1", "pane": "canvas", "ref": "s:s1",
                     "at": clock.t}])
    assert out == {"added": 1, "debounced": 0}
    # The same target within the window: one row. Another target: its own.
    out = svc.post([{"kind": "tile.click", "session": "s1", "pane": "canvas", "ref": "s:s1",
                     "at": clock.t + 1},
                    {"kind": "tile.focus", "session": "s1", "pane": "canvas", "ref": "s:s1",
                     "at": clock.t + 1}])
    assert out == {"added": 1, "debounced": 1}
    out = svc.post([{"kind": "tile.click", "session": "s1", "pane": "canvas", "ref": "s:s1",
                     "at": clock.t + attention_log.DEBOUNCE + 1}])
    assert out["added"] == 1
    rows = svc.log.range(0)
    assert [r["kind"] for r in rows] == ["tile.click", "tile.focus", "tile.click"]
    assert rows[0]["refs"] == ["issue:claunch-x1", "parent:s0"]
    assert {r["src"] for r in rows} == {"dashboard"}


@pytest.mark.parametrize("events", [
    [], None, [{"kind": "terminal.input"}], [{"kind": "respond"}],
    [{"kind": "tile.click", "refs": ["issue:x"]}], [{"kind": "tile.click", "at": "now"}],
    ["tile.click"],
])
def test_post_refuses_what_the_dashboard_may_not_send(tmp_path, events):
    with pytest.raises(attention_log.LogError):
        service(tmp_path).post(events)


def test_a_far_off_browser_clock_takes_the_daemon_time(tmp_path):
    clock = Clock()
    svc = service(tmp_path, clock=clock)
    svc.post([{"kind": "panel.open", "session": "s1", "at": clock.t - 86400}])
    assert svc.log.range(0)[0]["at"] == clock.t


# --------------------------------------------------------------------------- #
# terminal input
# --------------------------------------------------------------------------- #
def test_terminal_input_is_one_row_per_burst(tmp_path):
    clock = Clock()
    svc = service(tmp_path, {"s1": {"name": "s1", "issue": "claunch-x1"}}, clock)
    assert svc.note_terminal_input("s1") is True
    clock.t += 5
    assert svc.note_terminal_input("s1") is False        # still typing
    clock.t += 50
    assert svc.note_terminal_input("s1") is False        # 50 s after the last key
    assert svc.note_terminal_input("s2") is True         # another session
    clock.t += attention_log.INPUT_BURST + 1
    assert svc.note_terminal_input("s1") is True         # a new burst
    rows = svc.log.range(0)
    assert [(r["kind"], r["session"], r["src"]) for r in rows] == [
        ("terminal.input", "s1", "terminal"), ("terminal.input", "s2", "terminal"),
        ("terminal.input", "s1", "terminal")]
    assert rows[0]["refs"] == ["issue:claunch-x1"]


CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    pass\n"
)


def test_a_person_typing_files_a_row_and_send_keys_does_not(home, tmp_path):
    """Through the session's own input path (``Session.note_human_input``):
    the terminal branch calls the hook, ``send-keys`` (at_terminal=False)
    does not."""
    store.update(lambda doc: doc.update(
        {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}))
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")
    svc = service(tmp_path)
    attention_log._SERVICE = svc

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        try:
            s = mgr.create(SessionDef(name="typed", harness="py", cwd=str(tmp_path)))
            s.note_human_input(at_terminal=False, data=b"hello\r")
            assert svc.log.range(0) == []
            s.note_human_input(at_terminal=True, data=b"h")
            s.note_human_input(at_terminal=True, data=b"i")
            rows = svc.log.range(0)
            assert [(r["kind"], r["session"]) for r in rows] == [("terminal.input", "typed")]
        finally:
            await mgr.shutdown_all()

    try:
        asyncio.run(run())
    finally:
        attention_log._SERVICE = None


def test_the_hook_is_silent_without_a_daemon():
    attention_log._SERVICE = None
    attention_log.note_terminal_input("s1")        # no error, nothing to file


# --------------------------------------------------------------------------- #
# the merge pass
# --------------------------------------------------------------------------- #
def test_life_rows_are_merged_once(tmp_path):
    infos = {"s1": {"name": "s1", "created_at": "2026-11-17T01:00:00Z", "exited_at": None},
             "s2": {"name": "s2", "created_at": "2026-11-17T02:00:00Z",
                    "exited_at": "2026-11-17T03:00:00Z", "issue": "claunch-y"}}
    svc = service(tmp_path, infos)
    assert svc.merge()["life"] == 3
    assert svc.merge()["life"] == 0
    # A second process (a daemon restart) reads the same stamps: the key holds.
    again = attention_log.Attention(svc.log, sessions=lambda: infos)
    assert again.merge_life(infos) == 0
    infos["s1"]["exited_at"] = "2026-11-17T04:00:00Z"
    assert svc.merge()["life"] == 1
    rows = svc.log.range(0)
    assert [(r["kind"], r["session"]) for r in rows] == [
        ("session.spawn", "s1"), ("session.spawn", "s2"), ("session.exit", "s2"),
        ("session.exit", "s1")]
    assert rows[2]["refs"] == ["issue:claunch-y"] and rows[2]["src"] == "daemon"


def test_person_closed_timeline_decisions_are_merged_and_the_ledger_is_unchanged(tmp_path):
    path = tmp_path / "timeline" / "ledger.sqlite3"
    tl = TimelineLedger(path)
    tl.upsert_events([
        {"key": "gate:r1:n1", "kind": "decision", "source": "gate", "session": "s1",
         "t": "2026-11-17T01:00:00Z", "t_close": "2026-11-17T01:05:00Z",
         "state": "user", "closer": "사용자 답변"},
        {"key": "qa:q1", "kind": "decision", "source": "qa", "session": "s1",
         "t": "2026-11-17T01:00:00Z", "t_close": "2026-11-17T01:02:00Z",
         "state": "other", "closer": "timeout"},
        {"key": "qa:q2", "kind": "decision", "source": "qa", "session": "s1",
         "t": "2026-11-17T01:10:00Z", "state": "open"},
        {"key": "life:s1:start", "kind": "life", "source": "session", "session": "s1",
         "t": "2026-11-17T01:00:00Z"},
    ])
    svc = service(tmp_path, {"s1": {"name": "s1", "issue": "claunch-z"}}, timeline=path)
    assert svc.merge_timeline({"s1": {"name": "s1", "issue": "claunch-z"}}) == 1
    assert svc.merge_timeline({}) == 0
    rows = svc.log.range(0)
    assert [(r["kind"], r["pane"], r["ref"], r["src"]) for r in rows] == [
        ("respond", "gate", "gate:r1:n1", "timeline")]
    assert rows[0]["refs"] == ["issue:claunch-z", "by:사용자 답변"]
    assert rows[0]["at"] == attention_log.iso_epoch("2026-11-17T01:05:00Z")
    # A question answered later is picked up by the next pass.
    tl.upsert_events([{"key": "qa:q2", "kind": "decision", "source": "qa", "session": "s1",
                       "t": "2026-11-17T01:10:00Z", "t_close": "2026-11-17T01:20:00Z",
                       "state": "user", "closer": "사용자 답변 (answered)"}])
    assert svc.merge_timeline({}) == 1
    # A fresh process re-reads from the start; the keys keep it at one row each.
    assert service(tmp_path, timeline=path).merge_timeline({}) == 0
    tl.db.close()
    assert len(svc.log.range(0)) == 2
    # The ledger is opened read-only (mode=ro): its rows are as they were.
    db = sqlite3.connect(path)
    assert db.execute("SELECT state FROM events WHERE key='qa:q1'").fetchone()[0] == "other"
    db.close()


def test_no_timeline_ledger_is_no_rows(tmp_path):
    assert service(tmp_path).merge_timeline({}) == 0


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class FakeSession:
    def __init__(self, name, created_at, issue=""):
        self.sdef = type("Def", (), {"name": name, "issue": issue, "parent": "", "task": "",
                                     "cwd": ""})()
        self.created_at = created_at
        self.exited_at = None
        self.last_visited_at = None
        self.last_input_at = None

    def status(self):
        return "running"

    def viewers(self):
        return 0


class FakeManager:
    def __init__(self, sessions):
        self.sessions = sessions

    def list(self):
        return list(self.sessions)


def test_the_routes(home):
    async def scenario():
        app = web.Application()
        app["manager"] = FakeManager([FakeSession("s1", "2026-11-17T01:00:00Z", "claunch-r")])
        svc = attention_log.install(app)
        assert svc.log.path == paths.daemon_dir() / "attention.sqlite"
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            assert attention_log._SERVICE is svc
            kinds = (await (await client.get("/api/attention/kinds")).json())["kinds"]
            assert [k["kind"] for k in kinds] == list(attention_log.ATTN_KINDS)
            t = svc.clock()
            resp = await client.post("/api/attention/events", json={"events": [
                {"kind": "panel.open", "session": "s1", "pane": "plan", "ref": "plan:s1", "at": t},
                {"kind": "notice.click", "session": "s1", "pane": "qa", "ref": "n1", "at": t + 1}]})
            assert resp.status == 200 and (await resp.json()) == {"added": 2, "debounced": 0}
            assert (await client.post("/api/attention/events",
                                      json={"events": [{"kind": "respond"}]})).status == 400
            assert (await client.post("/api/attention/events", data="[]")).status == 400
            await asyncio.to_thread(svc.merge)
            body = await (await client.get(f"/api/attention/events?since={t - 1}")).json()
            assert [e["kind"] for e in body["events"]] == ["panel.open", "notice.click"]
            assert body["events"][0]["refs"] == ["issue:claunch-r"]
            body = await (await client.get(
                "/api/attention/events?since=2026-11-17T00:00:00Z&kind=session.spawn")).json()
            assert [(e["kind"], e["session"]) for e in body["events"]] == [("session.spawn", "s1")]
            body = await (await client.get(
                f"/api/attention/events?since=0&until={t + 0.5}&limit=1")).json()
            assert len(body["events"]) == 1 and body["truncated"] is True
            assert (await client.get("/api/attention/events")).status == 400
            assert (await client.get("/api/attention/events?since=x")).status == 400
            assert (await client.get("/api/attention/events?since=0&kind=glance")).status == 400
        finally:
            await client.close()
        assert attention_log._SERVICE is None

    asyncio.run(scenario())
