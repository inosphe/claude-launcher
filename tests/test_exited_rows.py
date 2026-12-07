"""An exited session's list row is read once and kept while its files hold.

``daemon/exited_rows.py`` (claunch-0gysk): the session list re-ran every
per-row read for exited sessions on each poll. The tests pin the three things
the user decided -- the row is read once after the exit, later polls answer
from the kept row without touching the readers, and a change to a source file
reads it again -- and that the kept answer equals the live one. The files
are looked at once every ``CHECK_TTL`` seconds, not on every poll
(claunch-lcwv3).
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import pytest

from claude_launcher import transcripts
from claude_launcher.daemon import (
    ctxsize, exited_rows, paths, session_prs, tokenusage, work_checkout,
)
from claude_launcher.daemon.harness import SessionDef

CID = "cafe0000-0000-0000-0000-0000000000aa"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    # Most tests below pin what a look at the files sees, so they look at
    # every poll; the wait between looks (claunch-lcwv3) has its own tests.
    monkeypatch.setattr(exited_rows, "CHECK_TTL", 0.0)
    ctxsize.forget()
    exited_rows.forget()
    yield
    ctxsize.forget()
    exited_rows.forget()


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def _turn(mid: str, at: float, *, read: int, out: int, tools: int = 0) -> str:
    return json.dumps({
        "type": "assistant", "isSidechain": False, "timestamp": _iso(at),
        "message": {
            "id": mid, "role": "assistant", "model": "claude-opus-5",
            "content": [{"type": "text", "text": "x"}] + [
                {"type": "tool_use", "id": f"{mid}-{i}", "name": "Bash", "input": {}}
                for i in range(tools)
            ],
            "usage": {"input_tokens": 10, "cache_read_input_tokens": read,
                      "cache_creation_input_tokens": 0, "output_tokens": out},
        },
    })


class _Session:
    def __init__(self, sdef, exited_at="2026-10-14T06:00:00+00:00"):
        self.sdef = sdef
        self.exited = True
        self.exited_at = exited_at

    def info(self):
        return {"name": self.sdef.name, "status": "exited", "exited_at": self.exited_at}


def _transcript(tmp_path):
    cwd = tmp_path / "work"
    cwd.mkdir(exist_ok=True)
    pdir = transcripts.project_dir(tmp_path / ".claude-config", str(cwd))
    pdir.mkdir(parents=True, exist_ok=True)
    return cwd, pdir / f"{CID}.jsonl"


def _session(tmp_path, *lines):
    cwd, path = _transcript(tmp_path)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    sdef = SessionDef(name="old", harness="claude", cwd=str(cwd), conversation_id=CID)
    return _Session(sdef), path


def _live(session, cwd):
    """What the list's live path attaches, for comparison."""
    spend = tokenusage.budget()
    try:
        info = ctxsize.attach(session)
        tokenusage.attach(info, session.sdef, spend)
        work_checkout.attach(info, session.sdef)
        info["prs"] = session_prs.for_session(cwd, info["name"])
    finally:
        spend.release()
    return info


def _kept(session, cwd, **kw):
    spend = tokenusage.budget()
    try:
        return exited_rows.attach(session, spend, cwd, **kw)
    finally:
        spend.release()


def _count_reads(monkeypatch):
    calls = []
    for mod, fn in ((ctxsize, "attach"), (tokenusage, "attach"),
                    (work_checkout, "attach"), (session_prs, "for_session")):
        real = getattr(mod, fn)

        def spy(*a, _real=real, _name=f"{mod.__name__}.{fn}", **kw):
            calls.append(_name)
            return _real(*a, **kw)
        monkeypatch.setattr(mod, fn, spy)
    return calls


def test_the_kept_row_answers_what_the_live_path_answers(home, tmp_path):
    now = time.time()
    session, _ = _session(tmp_path, _turn("m1", now - 30, read=42_000, out=300, tools=2))
    cwd = session.sdef.cwd
    live = _live(session, cwd)
    first = _kept(session, cwd)
    again = _kept(session, cwd)
    assert first == live and again == live
    assert live["context"]["tokens"] > 0
    assert live["tool_calls"] == 2 and live[tokenusage.INFO_KEY]["output"] == 300


def test_the_list_does_not_pay_for_readings_it_drops(home, tmp_path, monkeypatch):
    """``skip``: a caller that drops ``context``/``token_usage`` does not read
    the transcript for them (claunch-md4we). On this machine's first build
    after a restart that was 2,740 ended rows' whole transcripts, read and
    then popped from every rail row."""
    now = time.time()
    session, _ = _session(tmp_path, _turn("m1", now - 30, read=42_000, out=300, tools=2))
    reads = []
    real_ctx = ctxsize.for_session
    real_tok = tokenusage.for_session
    monkeypatch.setattr(ctxsize, "for_session",
                        lambda sdef: reads.append("context") or real_ctx(sdef))
    monkeypatch.setattr(tokenusage, "for_session",
                        lambda sdef, spend=None: reads.append("token_usage")
                        or real_tok(sdef, spend))
    row = _kept(session, session.sdef.cwd, skip={"context", tokenusage.INFO_KEY})
    assert reads == []                       # neither transcript read ran
    assert "context" not in row and tokenusage.INFO_KEY not in row
    # What the list does draw is still there: the tool count comes off the
    # same parse without the context figure, and the rest are their own reads.
    assert row["tool_calls"] == 2
    # The rest of the row is unchanged: only the two dropped readings are
    # missing, so the list's answer for this row is what it was before.
    full = _kept(session, session.sdef.cwd)
    for key in ("context", tokenusage.INFO_KEY):
        full.pop(key, None)
    assert row == full


def test_a_row_read_without_a_reading_is_read_again_for_a_caller_that_wants_it(
        home, tmp_path, monkeypatch):
    """A kept row holds what its first reader asked for. A later caller that
    wants a skipped reading gets a fresh read, not the thin row."""
    now = time.time()
    session, _ = _session(tmp_path, _turn("m1", now - 30, read=42_000, out=300, tools=2))
    cwd = session.sdef.cwd
    thin = _kept(session, cwd, skip={"context", tokenusage.INFO_KEY})
    assert tokenusage.INFO_KEY not in thin
    full = _kept(session, cwd)
    assert full[tokenusage.INFO_KEY]["output"] == 300
    assert full["context"]["tokens"] > 0
    # The same caller again answers from the kept full row -- a row that
    # holds more than asked is served, not read again.
    assert _kept(session, cwd, skip={"context", tokenusage.INFO_KEY}) == full


def test_a_skipped_row_still_answers_everything_the_list_draws(home, tmp_path):
    """The list's answer for an ended row is the same with and without the
    skip: the two readings it omits are the two it already popped
    (``api.EXITED_ROW_AGGREGATES``)."""
    now = time.time()
    session, _ = _session(tmp_path, _turn("m1", now - 30, read=42_000, out=300, tools=2))
    cwd = session.sdef.cwd
    thin = _kept(session, cwd, skip={"context", tokenusage.INFO_KEY})
    kept = _kept(session, cwd)
    for row in (thin, kept):
        row.pop("context", None)
        row.pop(tokenusage.INFO_KEY, None)
    assert thin == kept


def _restart():
    """An empty daemon: nothing in the row table, nothing in the parsers."""
    exited_rows.forget()
    ctxsize.forget()


def test_a_restarted_daemon_answers_an_exited_row_from_its_file(
        home, tmp_path, monkeypatch):
    """The row is kept in the session's directory, so the first list after a
    restart answers from a stat check and a small read instead of reading the
    transcript again (claunch-67mtx)."""
    now = time.time()
    session, _ = _session(tmp_path, _turn("m1", now - 30, read=42_000, out=300, tools=2))
    cwd = session.sdef.cwd
    live = _live(session, cwd)
    assert _kept(session, cwd) == live
    row_file = exited_rows._row_path(session.sdef.name)
    assert row_file.is_file()
    _restart()
    reads = _count_reads(monkeypatch)
    assert _kept(session, cwd) == live
    assert reads == []           # no reader ran: the file answered the row


def test_the_row_file_lives_in_the_session_directory(home, tmp_path):
    """Removing or archiving a session removes its directory
    (``manager.clear`` and ``_take_session_dir``), so the cache goes with the
    record it describes and nothing here has to delete it."""
    now = time.time()
    session, _ = _session(tmp_path, _turn("m1", now - 30, read=1_000, out=5))
    _kept(session, session.sdef.cwd)
    row_file = exited_rows._row_path(session.sdef.name)
    assert row_file.parent == paths.session_dir(session.sdef.name)
    assert row_file.name == exited_rows.ROW_FILE


def test_a_changed_transcript_rewrites_the_row_file(home, tmp_path):
    now = time.time()
    session, path = _session(tmp_path, _turn("m1", now - 30, read=42_000, out=300))
    cwd = session.sdef.cwd
    _kept(session, cwd)
    row_file = exited_rows._row_path(session.sdef.name)
    before = json.loads(row_file.read_text(encoding="utf-8"))
    assert before["fields"][tokenusage.INFO_KEY]["output"] == 300
    with path.open("a", encoding="utf-8") as fh:
        fh.write(_turn("m2", now - 10, read=1_000, out=7) + "\n")
    _restart()
    row = _kept(session, cwd)
    assert row[tokenusage.INFO_KEY]["output"] == 307
    after = json.loads(row_file.read_text(encoding="utf-8"))
    assert after["fields"][tokenusage.INFO_KEY]["output"] == 307
    assert after["stamps"] != before["stamps"]


def test_a_row_file_from_another_version_is_read_again(home, tmp_path, monkeypatch):
    """A release that changes what is kept bumps ``ROW_VERSION``; every cache
    the older code wrote fails the check and is rewritten."""
    now = time.time()
    session, _ = _session(tmp_path, _turn("m1", now - 30, read=42_000, out=300))
    cwd = session.sdef.cwd
    _kept(session, cwd)
    row_file = exited_rows._row_path(session.sdef.name)
    record = json.loads(row_file.read_text(encoding="utf-8"))
    record["v"] = exited_rows.ROW_VERSION + 1
    row_file.write_text(json.dumps(record), encoding="utf-8")
    _restart()
    reads = _count_reads(monkeypatch)
    row = _kept(session, cwd)
    assert reads                          # the stale cache was not served
    assert row["context"]["tokens"] > 0
    assert json.loads(row_file.read_text(encoding="utf-8"))["v"] == exited_rows.ROW_VERSION


def test_an_unreadable_row_file_is_read_again(home, tmp_path, monkeypatch):
    now = time.time()
    session, _ = _session(tmp_path, _turn("m1", now - 30, read=42_000, out=300))
    cwd = session.sdef.cwd
    _kept(session, cwd)
    row_file = exited_rows._row_path(session.sdef.name)
    row_file.write_text("{not json", encoding="utf-8")
    _restart()
    reads = _count_reads(monkeypatch)
    assert _kept(session, cwd)[tokenusage.INFO_KEY]["output"] == 300
    assert reads
    assert json.loads(row_file.read_text(encoding="utf-8"))["v"] == exited_rows.ROW_VERSION


def test_a_row_file_built_without_a_reading_is_not_served_to_a_caller_that_wants_it(
        home, tmp_path):
    """The ``skipped`` set is kept with the row, so a caller that wants a
    reading the cache was built without reads the row again."""
    now = time.time()
    session, _ = _session(tmp_path, _turn("m1", now - 30, read=42_000, out=300))
    cwd = session.sdef.cwd
    thin = {"context", tokenusage.INFO_KEY}
    assert tokenusage.INFO_KEY not in _kept(session, cwd, skip=thin)
    row_file = exited_rows._row_path(session.sdef.name)
    assert sorted(json.loads(row_file.read_text(encoding="utf-8"))["skipped"]) == sorted(thin)
    _restart()
    full = _kept(session, cwd)
    assert full[tokenusage.INFO_KEY]["output"] == 300
    assert full["context"]["tokens"] > 0
    assert json.loads(row_file.read_text(encoding="utf-8"))["skipped"] == []


def test_later_polls_do_not_run_the_readers_until_a_file_changes(home, tmp_path, monkeypatch):
    now = time.time()
    session, path = _session(tmp_path, _turn("m1", now - 30, read=1_000, out=5))
    cwd = session.sdef.cwd
    calls = _count_reads(monkeypatch)
    _kept(session, cwd)
    assert len(calls) == 4  # read once after the exit
    for _ in range(3):
        row = _kept(session, cwd)
    assert len(calls) == 4  # kept: no reader ran
    assert row[tokenusage.INFO_KEY]["output"] == 5
    # The transcript changed: the row is read again and shows the change.
    with path.open("a", encoding="utf-8") as fh:
        fh.write(_turn("m2", now - 10, read=2_000, out=7) + "\n")
    row = _kept(session, cwd)
    assert len(calls) == 8
    assert row[tokenusage.INFO_KEY]["output"] == 12


def test_a_new_subagent_file_or_pr_record_reads_the_row_again(home, tmp_path, monkeypatch):
    now = time.time()
    session, path = _session(tmp_path, _turn("m1", now - 30, read=1_000, out=5))
    cwd = session.sdef.cwd
    _kept(session, cwd)
    calls = _count_reads(monkeypatch)
    sub = path.parent / path.stem / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-1.jsonl").write_text(_turn("a1", now - 20, read=1, out=40) + "\n",
                                       encoding="utf-8")
    row = _kept(session, cwd)
    assert len(calls) == 4
    assert row[tokenusage.INFO_KEY]["subagents"]["output"] == 40
    session_prs.record("old", {"ok": True, "branch": "b", "base": "master",
                               "pr": {"url": "https://h/o/r/pull/7"}}, {"title": "t"})
    row = _kept(session, cwd)
    assert len(calls) == 8 and [p["number"] for p in row["prs"]] == [7]
    _kept(session, cwd)
    assert len(calls) == 8


def test_a_new_exit_reads_the_row_again(home, tmp_path, monkeypatch):
    session, _ = _session(tmp_path, _turn("m1", time.time() - 30, read=1_000, out=5))
    cwd = session.sdef.cwd
    _kept(session, cwd)
    calls = _count_reads(monkeypatch)
    session.exited_at = "2026-10-14T07:00:00+00:00"  # resumed and exited again
    _kept(session, cwd)
    assert len(calls) == 4


def test_the_tool_count_still_moves_with_the_clock(home, tmp_path, monkeypatch):
    now = time.time()
    session, _ = _session(tmp_path, _turn("m1", now - 30, read=1_000, out=5, tools=3))
    cwd = session.sdef.cwd
    assert _kept(session, cwd)["tool_calls"] == 3
    later = now + 2 * ctxsize.TOOL_WINDOW
    monkeypatch.setattr(ctxsize.time, "time", lambda: later)
    assert _kept(session, cwd)["tool_calls"] == 0


def test_a_kept_row_is_not_shared_with_its_readers(home, tmp_path):
    session, _ = _session(tmp_path, _turn("m1", time.time() - 30, read=1_000, out=5))
    cwd = session.sdef.cwd
    _kept(session, cwd)["context"]["tokens"] = -1
    _kept(session, cwd)[tokenusage.INFO_KEY]["output"] = -1
    row = _kept(session, cwd)
    assert row["context"]["tokens"] > 0 and row[tokenusage.INFO_KEY]["output"] == 5


def test_the_configured_windows_follow_the_configuration(home, tmp_path, monkeypatch):
    """``compact_window`` and ``model_context_window`` come from the config
    store, not the transcript: a kept row shows a changed value as the live
    path does (s463-rev, CHANGES REQUESTED @ 5553fb13)."""
    session, _ = _session(tmp_path, _turn("m1", time.time() - 30, read=1_000, out=5))
    cwd = session.sdef.cwd
    monkeypatch.setattr(ctxsize, "compact_window_of", lambda sdef: 100_000)
    monkeypatch.setattr(ctxsize, "declared_context_window", lambda sdef: 400_000)
    first = _kept(session, cwd)
    assert first["context"]["compact_window"] == 100_000
    assert first["context"]["model_context_window"] == 400_000
    monkeypatch.setattr(ctxsize, "compact_window_of", lambda sdef: 200_000)
    monkeypatch.setattr(ctxsize, "declared_context_window", lambda sdef: 1_000_000)
    kept = _kept(session, cwd)
    live = _live(session, cwd)
    assert kept["context"] == live["context"]
    assert kept["context"]["compact_window"] == 200_000
    assert kept["context"]["model_context_window"] == 1_000_000


def test_a_partial_spend_reading_is_not_kept(home, tmp_path, monkeypatch):
    session, _ = _session(tmp_path, _turn("m1", time.time() - 30, read=1_000, out=5))
    cwd = session.sdef.cwd
    monkeypatch.setattr(tokenusage, "INLINE_BUDGET", 0)
    first = _kept(session, cwd)
    assert first[tokenusage.INFO_KEY].get("partial")
    tokenusage.drain(timeout=10)
    monkeypatch.setattr(tokenusage, "INLINE_BUDGET", 4 * 1024 * 1024)
    row = _kept(session, cwd)
    assert not row[tokenusage.INFO_KEY].get("partial")
    assert row[tokenusage.INFO_KEY]["output"] == 5


def test_a_transcript_appearing_after_a_miss_reads_the_row_again(home, tmp_path, monkeypatch):
    cwd, path = _transcript(tmp_path)
    sdef = SessionDef(name="old", harness="claude", cwd=str(cwd), conversation_id=CID)
    session = _Session(sdef)
    row = _kept(session, str(cwd))
    assert "context" not in row and tokenusage.INFO_KEY not in row
    path.write_text(_turn("m1", time.time() - 30, read=1_000, out=5) + "\n", encoding="utf-8")
    monkeypatch.setattr(ctxsize, "MISS_TTL", 0.0)
    row = _kept(session, str(cwd))
    assert row[tokenusage.INFO_KEY]["output"] == 5


def test_the_session_list_reads_an_exited_row_once(home, tmp_path, monkeypatch):
    """Through ``GET /api/sessions``: the running row is read on every poll,
    the exited row once after its exit, and both polls answer the same."""
    import asyncio
    import sys

    from claude_launcher import store
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    store.update(lambda doc: doc.update({"harnesses": {
        "py": {"command": [sys.executable, "-u", "-c", "import time; time.sleep(60)"]},
        "quick": {"command": [sys.executable, "-u", "-c", "pass"]},
    }}))
    bearer = {"Authorization": "Bearer sekrit"}
    reads = []
    real = ctxsize.attach
    monkeypatch.setattr(ctxsize, "attach",
                        lambda s: reads.append(s.sdef.name) or real(s))
    # The exited row's transcript is no longer read for the two readings the
    # rail drops (claunch-md4we): the per-row read that remains is the tool
    # count's parse, once after the exit.
    exited_reads = []
    real_times = ctxsize.tool_times_for_session
    monkeypatch.setattr(ctxsize, "tool_times_for_session",
                        lambda sdef: exited_reads.append(sdef.name) or real_times(sdef))
    spend_reads = []
    real_spend = tokenusage.for_session
    monkeypatch.setattr(tokenusage, "for_session",
                        lambda sdef, spend=None: spend_reads.append(sdef.name)
                        or real_spend(sdef, spend))

    async def run():
        from aiohttp.test_utils import TestClient, TestServer

        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = TestClient(TestServer(build_app(
            mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr)
        )))
        await client.start_server()
        try:
            mgr.create(SessionDef(name="live", harness="py", cwd=str(tmp_path)))
            mgr.create(SessionDef(name="done", harness="quick", cwd=str(tmp_path)))
            for _ in range(200):
                if mgr.get("done").exited:
                    break
                await asyncio.sleep(0.05)
            assert mgr.get("done").exited
            session_prs.record("done", {"ok": True, "branch": "b", "base": "master",
                                        "pr": {"url": "https://h/o/r/pull/3"}}, {"title": "t"})
            bodies = []
            for _ in range(3):
                # state=all: the rail's own poll leaves exited rows out now
                # (claunch-9d4ll); this check is about the exited row's
                # readings, so it asks for them by name.
                resp = await client.get("/api/sessions?view=rail&state=all",
                                        headers=bearer)
                assert resp.status == 200
                bodies.append({s["name"]: s for s in (await resp.json())["sessions"]})
            assert reads.count("live") == 3
            assert reads.count("done") == 0       # not read through the live path
            assert exited_reads.count("done") == 1
            assert spend_reads.count("done") == 0  # its spend is never read
            assert "context" not in bodies[2]["done"]
            assert tokenusage.INFO_KEY not in bodies[2]["done"]
            assert bodies[0]["done"]["prs"] == bodies[2]["done"]["prs"]
            assert [p["number"] for p in bodies[2]["done"]["prs"]] == [3]
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


class _Clock:
    def __init__(self, at=1000.0):
        self.at = at

    def __call__(self):
        return self.at


def _waits(monkeypatch, *, ttl=30.0, spread=0.5, draw=1.0):
    """A ``CHECK_TTL`` of ``ttl`` on a clock the test moves; every drawn
    spread is ``draw``. Returns the clock and the list of looks at a file."""
    clock = _Clock()
    monkeypatch.setattr(exited_rows, "CHECK_TTL", ttl)
    monkeypatch.setattr(exited_rows, "CHECK_SPREAD", spread)
    monkeypatch.setattr(exited_rows, "_now", clock)
    monkeypatch.setattr(exited_rows.random, "random", lambda: draw)
    looks = []
    real = exited_rows._stat
    monkeypatch.setattr(exited_rows, "_stat",
                        lambda p: looks.append(p) or real(p))
    return clock, looks


def test_a_kept_row_is_not_looked_at_until_its_wait_is_over(home, tmp_path, monkeypatch):
    now = time.time()
    session, path = _session(tmp_path, _turn("m1", now - 30, read=1_000, out=5))
    cwd = session.sdef.cwd
    clock, looks = _waits(monkeypatch)
    _kept(session, cwd)
    looks.clear()
    with path.open("a", encoding="utf-8") as fh:
        fh.write(_turn("m2", now - 10, read=2_000, out=7) + "\n")
    clock.at += 44.0  # inside 30s stretched by the drawn 50%
    for _ in range(5):
        row = _kept(session, cwd)
    assert looks == []
    assert row[tokenusage.INFO_KEY]["output"] == 5
    clock.at += 1.0  # the wait is over: the files are looked at
    row = _kept(session, cwd)
    assert looks
    assert row[tokenusage.INFO_KEY]["output"] == 12


def test_an_unchanged_row_waits_again_after_a_look(home, tmp_path, monkeypatch):
    session, _ = _session(tmp_path, _turn("m1", time.time() - 30, read=1_000, out=5))
    cwd = session.sdef.cwd
    clock, looks = _waits(monkeypatch, draw=0.0)
    calls = _count_reads(monkeypatch)
    _kept(session, cwd)
    clock.at += 30.0
    looks.clear()
    _kept(session, cwd)
    assert looks and len(calls) == 4  # looked, unchanged, not read again
    looks.clear()
    clock.at += 29.0
    _kept(session, cwd)
    assert looks == []


def test_the_spread_keeps_each_wait_between_the_ttl_and_its_stretch(home, tmp_path, monkeypatch):
    session, _ = _session(tmp_path, _turn("m1", time.time() - 30, read=1_000, out=5))
    clock, _ = _waits(monkeypatch, draw=0.25)
    _kept(session, session.sdef.cwd)
    assert exited_rows._rows["old"].due == clock.at + 30.0 * 1.125


def test_expire_looks_at_the_files_on_the_next_poll(home, tmp_path, monkeypatch):
    session, _ = _session(tmp_path, _turn("m1", time.time() - 30, read=1_000, out=5))
    cwd = session.sdef.cwd
    _waits(monkeypatch)
    assert _kept(session, cwd)["prs"] == []
    session_prs.record("old", {"ok": True, "branch": "b", "base": "master",
                               "pr": {"url": "https://h/o/r/pull/9"}}, {"title": "t"})
    assert _kept(session, cwd)["prs"] == []  # inside the wait
    exited_rows.expire("old")
    assert [p["number"] for p in _kept(session, cwd)["prs"]] == [9]
    exited_rows.expire("nobody")  # no kept row: nothing to do


def test_expire_during_a_look_is_not_lost(home, tmp_path, monkeypatch):
    """A write and its :func:`expire` landing while another poll looks at the
    files (and finds them unchanged) still reach the next poll."""
    session, _ = _session(tmp_path, _turn("m1", time.time() - 30, read=1_000, out=5))
    cwd = session.sdef.cwd
    clock, _ = _waits(monkeypatch)
    _kept(session, cwd)
    clock.at += 60.0
    real = exited_rows._fresh

    def racing(row, sdef):
        fresh = real(row, sdef)
        exited_rows.expire("old")
        return fresh
    monkeypatch.setattr(exited_rows, "_fresh", racing)
    _kept(session, cwd)
    assert exited_rows._rows["old"].due == 0.0


def test_a_new_exit_inside_the_wait_reads_the_row_again(home, tmp_path, monkeypatch):
    session, _ = _session(tmp_path, _turn("m1", time.time() - 30, read=1_000, out=5))
    cwd = session.sdef.cwd
    _waits(monkeypatch)
    _kept(session, cwd)
    calls = _count_reads(monkeypatch)
    session.exited_at = "2026-10-14T07:00:00+00:00"
    _kept(session, cwd)
    assert len(calls) == 4


def test_a_pr_the_wizard_records_shows_on_the_next_list_poll(home, tmp_path, monkeypatch):
    """Through ``POST /api/sessions/<name>/pr``: the wizard's record expires
    the kept row (:func:`exited_rows.expire`), so the list shows the PR on
    its next poll instead of after ``CHECK_TTL`` (claunch-lcwv3)."""
    import asyncio
    import sys

    from claude_launcher import prflow, store
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    monkeypatch.setattr(exited_rows, "CHECK_TTL", 3600.0)
    store.update(lambda doc: doc.update({"harnesses": {
        "quick": {"command": [sys.executable, "-u", "-c", "pass"]},
    }}))
    monkeypatch.setattr(prflow, "run", lambda cwd, request, *, session="": {
        "ok": True, "cwd": cwd, "remote": "gh", "base": "master",
        "branch": "done-pr-1", "pr": {"url": "https://h/o/r/pull/5", "number": 5},
        "steps": []})
    bearer = {"Authorization": "Bearer sekrit"}

    async def run():
        from aiohttp.test_utils import TestClient, TestServer

        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = TestClient(TestServer(build_app(
            mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr)
        )))
        await client.start_server()
        try:
            mgr.create(SessionDef(name="done", harness="quick", cwd=str(tmp_path)))
            for _ in range(200):
                if mgr.get("done").exited:
                    break
                await asyncio.sleep(0.05)
            assert mgr.get("done").exited

            async def prs():
                # state=all: the rail's live poll leaves ended rows out
                # (claunch-9d4ll); the kept row's PR still has to show.
                resp = await client.get("/api/sessions?view=rail&state=all",
                                        headers=bearer)
                assert resp.status == 200
                rows = (await resp.json())["sessions"]
                return next(s for s in rows if s["name"] == "done")["prs"]

            assert await prs() == []  # kept, and not looked at for an hour
            resp = await client.post("/api/sessions/done/pr",
                                     json={"remote": "gh", "branch": "done-pr-1"},
                                     headers=bearer)
            assert resp.status == 200
            assert [p["number"] for p in await prs()] == [5]
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# the card's commit chips, kept on disk (claunch-ork3b)
# --------------------------------------------------------------------------- #
def _git(*args, cwd):
    import subprocess
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                          text=True, check=True).stdout.strip()


@pytest.fixture
def chips_repo(tmp_path, monkeypatch, repo_template):
    from claude_launcher import session_commits

    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setattr(session_commits, "_rail_dirs", {})
    monkeypatch.setattr(session_commits, "_rail_snaps", {})
    monkeypatch.setattr(session_commits, "_kept_refs", {})

    def build(r):
        _git("init", "-q", "-b", "master", cwd=r)
        _git("config", "user.email", "t@example.com", cwd=r)
        _git("config", "user.name", "t", cwd=r)

    return repo_template("exited-rows-chips", build, tmp_path / "work")


def _stamped(repo, subject, session="old"):
    (repo / f"{subject}.txt").write_text(subject, encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-q", "-m", f"{subject}\n\nClaunch-Session: {session}", cwd=repo)
    return _git("rev-parse", "--short", "HEAD", cwd=repo)


def _chips_session(cwd, name="old", created_at="2026-10-14T05:00:00+00:00"):
    session = _Session(SessionDef(name=name, harness="claude", cwd=str(cwd)))
    session.created_at = created_at
    return session


def test_an_exited_row_carries_its_commit_chips_and_keeps_them_on_disk(
        home, chips_repo, monkeypatch):
    from claude_launcher import session_commits
    from claude_launcher.daemon import paths

    a = _stamped(chips_repo, "feat-a")
    session = _chips_session(chips_repo)
    info = _kept(session, str(chips_repo))
    assert [(c["short"], c["state"]) for c in info["rail_commits"]["commits"]] == [(a, "merged")]
    assert (paths.session_dir("old") / exited_rows.RAIL_FILE).is_file()
    # A later poll, and a restarted daemon (nothing in memory), answer from
    # the record without asking git: every commit in it is merged.
    monkeypatch.setattr(session_commits, "_git", lambda *a, **k: pytest.fail("git ran"))
    assert _kept(session, str(chips_repo))["rail_commits"] == info["rail_commits"]
    exited_rows.forget()
    assert _kept(session, str(chips_repo))["rail_commits"] == info["rail_commits"]


def test_a_reused_name_does_not_show_the_old_sessions_record(home, chips_repo, monkeypatch):
    _stamped(chips_repo, "feat-a")
    assert _kept(_chips_session(chips_repo), str(chips_repo)).get("rail_commits")
    exited_rows.forget()
    monkeypatch.setattr(exited_rows, "FILL_LIMIT", 0)
    again = _chips_session(chips_repo, created_at="2026-10-15T05:00:00+00:00")
    assert "rail_commits" not in _kept(again, str(chips_repo))


def test_first_readings_are_spread_over_polls(home, chips_repo, monkeypatch):
    """Hundreds of exited rows have no record the first time a daemon with
    this code lists them; one poll reads at most FILL_LIMIT of them."""
    monkeypatch.setattr(exited_rows, "FILL_LIMIT", 1)
    _stamped(chips_repo, "feat-a", session="one")
    _stamped(chips_repo, "feat-b", session="two")
    one = _chips_session(chips_repo, name="one")
    two = _chips_session(chips_repo, name="two")
    assert _kept(one, str(chips_repo)).get("rail_commits")
    assert "rail_commits" not in _kept(two, str(chips_repo))
    monkeypatch.setattr(exited_rows, "_now", lambda: time.monotonic() + exited_rows.FILL_WINDOW + 1)
    assert _kept(two, str(chips_repo)).get("rail_commits")
    # A kept record is no first reading: it spends nothing.
    assert _kept(one, str(chips_repo)).get("rail_commits")


def test_rows_with_nothing_to_read_do_not_spend_the_first_reading_budget(
        home, chips_repo, tmp_path, monkeypatch):
    """A session whose directories are gone has no repository to read; it
    must not take the poll's slots, or every readable row listed after
    enough of those never gets its chips (s917-rev's starvation repro)."""
    monkeypatch.setattr(exited_rows, "FILL_LIMIT", 1)
    _stamped(chips_repo, "feat-a", session="real")
    gone = [_chips_session(tmp_path / f"gone-{n}", name=f"gone{n}") for n in range(2)]
    real = _chips_session(chips_repo, name="real")
    for session in gone:
        assert "rail_commits" not in _kept(session, str(tmp_path / "gone"))
    assert _kept(real, str(chips_repo)).get("rail_commits")


# --------------------------------------------------------------------------- #
# more ended rows than the tables' bound (claunch-zb4uy)
# --------------------------------------------------------------------------- #
def _many(tmp_path, count):
    cwd, path = _transcript(tmp_path)
    path.write_text(_turn("m1", time.time() - 30, read=1_000, out=5) + "\n",
                    encoding="utf-8")
    return [_Session(SessionDef(name=f"s{i}", harness="claude", cwd=str(cwd),
                                conversation_id=CID))
            for i in range(count)], str(cwd)


def test_a_list_with_more_ended_rows_than_the_bound_reads_no_row_file_twice(
        home, tmp_path, monkeypatch):
    """The live table was emptied whenever it reached ``MAX_ROWS``: with
    4,340 ended rows against 4,096, every ``GET /api/sessions`` build read
    each row's file off the disk again (1-2 s of ``row.exited``). A build
    over more rows than the bound now answers the next build from memory."""
    monkeypatch.setattr(exited_rows, "MAX_ROWS", 3)
    exited_rows.forget()
    sessions, cwd = _many(tmp_path, 5)
    first = [_kept(s, cwd) for s in sessions]
    loads = []
    real = exited_rows._load_row
    monkeypatch.setattr(exited_rows, "_load_row",
                        lambda name: loads.append(name) or real(name))
    again = [_kept(s, cwd) for s in sessions]
    assert loads == []
    assert again == first


def test_a_row_no_build_asks_for_is_shed_when_the_table_fills(home, tmp_path, monkeypatch):
    """The bound's purpose stays: a removed record's row goes the next time
    the table fills, while the rows the builds keep asking for stay."""
    monkeypatch.setattr(exited_rows, "MAX_ROWS", 3)
    exited_rows.forget()
    sessions, cwd = _many(tmp_path, 7)
    for s in sessions[:4]:
        _kept(s, cwd)  # fills past 3: nothing unread yet, the bound grows to 6
    for s in sessions[1:4]:
        _kept(s, cwd)  # s0 is no longer asked for (its record was removed)
    for s in sessions[4:]:
        _kept(s, cwd)  # s6 finds the table full again
    assert "s0" not in exited_rows._rows
    assert {f"s{i}" for i in range(1, 7)} == set(exited_rows._rows)


def _merged_rail(name, created_at, exited_at):
    from claude_launcher import session_commits

    return {"v": session_commits.KEPT_VERSION, "session": name,
            "created_at": created_at, "exited_at": exited_at, "common": None,
            "stamp": "x", "prs": "[]",
            "rows": [{"sha": "a" * 40, "short": "aaaaaaa", "state": "merged"}]}


def test_priming_more_ended_rows_than_the_bound_reads_each_record_once(
        home, tmp_path, monkeypatch):
    """``prime_rails`` read every unchanged record off the disk and kept
    none of them, so each build's ``_attach_rail`` read the file again, and
    the next build primed from the disk once more (claunch-zb4uy)."""
    monkeypatch.setattr(exited_rows, "MAX_ROWS", 3)
    exited_rows.forget()
    sessions = []
    for i in range(5):
        s = _Session(SessionDef(name=f"r{i}", harness="claude", cwd=str(tmp_path)))
        s.created_at = "2026-10-14T05:00:00+00:00"
        exited_rows._save_rail(s.sdef.name,
                               _merged_rail(s.sdef.name, s.created_at, s.exited_at))
        sessions.append(s)
    loads = []
    real = exited_rows._load_rail
    monkeypatch.setattr(exited_rows, "_load_rail",
                        lambda name: loads.append(name) or real(name))
    assert exited_rows.prime_rails(sessions) == 5
    assert sorted(loads) == [f"r{i}" for i in range(5)]
    for s in sessions:
        exited_rows._attach_rail(s, {"name": s.sdef.name}, str(tmp_path))
    assert exited_rows.prime_rails(sessions) == 5
    assert len(loads) == 5  # neither the attach nor the second build read a file
