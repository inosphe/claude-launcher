"""The session-wide compaction estimate: ``daemon/compaction_state.py``.

Three signals feed one per-session verdict sequence (claunch-2ybw3.2): the
SessionStart hook and the pty notice are pushed, the context size is pulled
under a cooltime and judged by a 30% drop against the largest reading since
the last verdict. Signals for one compaction fold into one verdict, and the
verdicts carry which signals saw them -- the detection-rate record.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time

import pytest

from claude_launcher import lineage, profile, store
from claude_launcher.daemon import compacting, compaction_state, paths
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager

BEARER = {"Authorization": "Bearer sekrit"}

ON = {"compaction": {"hook": True, "pty": True, "ctxsize": True,
                     "ctx_drop": 0.3, "ctx_cooltime": 300.0}}


@pytest.fixture(autouse=True)
def fresh_tracker():
    compaction_state.TRACKER.reset()
    yield
    compaction_state.TRACKER.reset()


def _tracker():
    return compaction_state.Tracker(log_path=None)


def _reader(values):
    """A ctxsize reader returning ``values`` one call at a time."""
    seq = list(values)

    def read(_sdef):
        value = seq.pop(0)
        return None if value is None else {"tokens": value}

    return read


CLAUDE = SessionDef(name="s1", cwd="/x")
CODEX = SessionDef(name="c1", cwd="/x", harness="codex")


def test_policy_defaults_and_a_partial_block():
    pol = compaction_state.policy(store.DAEMON_DEFAULTS)
    assert pol == {"hook": True, "pty": True, "ctxsize": True,
                   "ctx_drop": 0.3, "ctx_cooltime": 300.0, "measure": False}
    # A file's block replaces the default block whole; missing keys fall back.
    pol = compaction_state.policy({"compaction": {"pty": False}})
    assert pol["pty"] is False and pol["hook"] is True
    assert pol["ctx_cooltime"] == 300.0
    assert compaction_state.policy(None)["ctx_drop"] == 0.3


def test_a_hook_opens_a_verdict_and_the_notice_corroborates_it():
    t = _tracker()
    assert t.record("s1", "pty", at=1000.0, cfg=ON) is True
    # The hook fires when the compaction the notice announced is over.
    assert t.record("s1", "hook", at=1100.0, cfg=ON, detail="SessionStart:compact") is False
    st = t.state("s1")
    assert st["seq"] == 1 and st["signal"] == "pty"
    assert st["verdicts"][0]["signals"] == ["pty", "hook"]
    assert st["counts"]["hook"] == 1 and st["counts"]["pty"] == 1
    # A later compaction, past the merge window, is its own verdict.
    assert t.record("s1", "hook", at=1100.0 + compaction_state.MERGE_WINDOW + 1, cfg=ON)
    assert t.seq("s1") == 2


def test_a_disabled_signal_is_not_recorded():
    t = _tracker()
    cfg = {"compaction": {"hook": False}}
    assert t.record("s1", "hook", at=1.0, cfg=cfg) is False
    assert t.seq("s1") == 0
    with pytest.raises(ValueError):
        t.record("s1", "ctxsize", cfg=ON)


def test_context_size_is_read_under_the_cooltime_and_judged_by_a_30pct_drop():
    t = _tracker()
    read = _reader([100_000, 360_000, 260_000, 80_000])
    assert t.observe("s1", CLAUDE, cfg=ON, at=0.0, reader=read) is False
    # Inside the cooltime: no read at all (the reader would pop a value).
    assert t.observe("s1", CLAUDE, cfg=ON, at=100.0, reader=read) is False
    assert t.observe("s1", CLAUDE, cfg=ON, at=300.0, reader=read) is False
    assert t.state("s1")["ctx"]["peak"] == 360_000
    # 360k -> 260k is a 28% drop: below the threshold.
    assert t.observe("s1", CLAUDE, cfg=ON, at=600.0, reader=read) is False
    # 360k -> 80k against the peak since the last verdict: a compaction, even
    # though the size grew after the baseline (100k) before it fell.
    assert t.observe("s1", CLAUDE, cfg=ON, at=900.0, reader=read) is True
    st = t.state("s1")
    assert st["signal"] == "ctxsize" and st["detail"] == "360000 -> 80000 tokens"
    assert st["ctx"]["peak"] == 80_000 and st["ctx"]["min"] == 80_000
    assert st["detection"]["ctxsize_only"] == 1


def test_a_size_drop_after_a_hook_counts_toward_the_detection_rate():
    t = _tracker()
    read = _reader([350_000, 70_000])
    t.observe("s1", CLAUDE, cfg=ON, at=0.0, reader=read)
    t.record("s1", "hook", at=200.0, cfg=ON)
    assert t.unconfirmed("s1") is True
    # The drop is the hook's compaction, seen on the next read: no new verdict.
    assert t.observe("s1", CLAUDE, cfg=ON, at=400.0, reader=read) is False
    st = t.state("s1")
    assert st["seq"] == 1
    assert st["verdicts"][0]["signals"] == ["hook", "ctxsize"]
    assert st["detection"] == {
        "hook_verdicts": 1, "hook_compared": 1, "hook_not_compared": 0,
        "hook_seen_by_ctxsize": 1, "ctxsize_only": 0,
    }
    assert t.unconfirmed("s1") is False


def test_a_hook_no_reading_compared_is_counted_apart_from_a_miss():
    t = _tracker()
    # No reading at all (the default: no consumer rule, no measure).
    t.record("s1", "hook", at=100.0, cfg=ON)
    det = t.state("s1")["detection"]
    assert det["hook_verdicts"] == 1 and det["hook_compared"] == 0
    assert det["hook_not_compared"] == 1 and det["hook_seen_by_ctxsize"] == 0
    # A baseline, a hook, then a reading that does not see the drop: a miss.
    t = _tracker()
    read = _reader([300_000, 280_000])
    t.observe("s1", CLAUDE, cfg=ON, at=0.0, reader=read)
    t.record("s1", "hook", at=200.0, cfg=ON)
    t.observe("s1", CLAUDE, cfg=ON, at=400.0, reader=read)
    det = t.state("s1")["detection"]
    assert det == {"hook_verdicts": 1, "hook_compared": 1, "hook_not_compared": 0,
                   "hook_seen_by_ctxsize": 0, "ctxsize_only": 0}


def test_a_disabled_size_signal_reads_nothing():
    t = _tracker()

    def boom(_sdef):
        raise AssertionError("read while disabled")

    assert t.observe("s1", CLAUDE, cfg={"compaction": {"ctxsize": False}},
                     at=0.0, reader=boom) is False


def test_consumers_acknowledge_verdicts_independently():
    t = _tracker()
    assert t.needs_full("s1", "a", CLAUDE, ON) == "first"
    t.mark_full("s1", "a")
    assert t.needs_full("s1", "a", CLAUDE, ON) is None
    t.record("s1", "hook", at=10.0, cfg=ON)
    assert t.pending("s1", "a") is True
    assert t.needs_full("s1", "a", CLAUDE, ON) == "compaction"
    # Another consumer has its own acknowledgement.
    assert t.needs_full("s1", "b", CLAUDE, ON) == "first"
    t.mark_full("s1", "a")
    assert t.needs_full("s1", "a", CLAUDE, ON) is None


def test_a_session_no_signal_can_watch_is_uncertain():
    t = _tracker()
    t.mark_full("c1", "a")
    # Codex has no hook; without a readable size nothing watches it.
    assert t.needs_full("c1", "a", CODEX, ON) == "uncertain"
    t.observe("c1", CODEX, cfg=ON, at=0.0, reader=_reader([None]))
    assert t.needs_full("c1", "a", CODEX, ON) == "uncertain"
    t.observe("c1", CODEX, cfg=ON, at=400.0, reader=_reader([50_000]))
    assert t.needs_full("c1", "a", CODEX, ON) is None
    # Claude without the hook signal and without a reading is uncertain too.
    t.mark_full("s1", "a")
    assert t.needs_full("s1", "a", CLAUDE, {"compaction": {"hook": False}}) == "uncertain"


def test_verdicts_are_appended_to_the_daemon_record(home):
    t = compaction_state.Tracker()
    t.record("s1", "hook", at=5.0, cfg=ON, detail="SessionStart:clear")
    t.record("s1", "pty", at=6.0, cfg=ON)
    rows = [
        json.loads(line)
        for line in (paths.daemon_dir() / "compaction.jsonl").read_text(
            encoding="utf-8").splitlines()
    ]
    assert [(r["event"], r["signal"], r["seq"]) for r in rows] == [
        ("verdict", "hook", 1), ("corroborate", "pty", 1),
    ]
    assert rows[0]["detail"] == "SessionStart:clear"


LIVE = (
    "\x1b[6;1H ✽ Compacting conversation… (1m 23s · ↓156.2k tokens)\r\n"
    "\x1b[7;1H▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▰▱▱▱▱▱▱▱▱▱▱▱▱▱▱▱▱▱▱▱ 53%\r\n"
).encode("utf-8")


def test_the_pty_detector_reports_the_start_once(home):
    det = compacting.Detector("claude", name=lambda: "s1")
    det.feed(LIVE)
    det.feed(LIVE)  # a repaint of the same compaction
    st = compaction_state.TRACKER.state("s1")
    assert st["seq"] == 1 and st["counts"]["pty"] == 1
    # Without a name (the old constructor) nothing is reported.
    compacting.Detector("claude").feed(LIVE)
    assert compaction_state.TRACKER.state("s1")["counts"]["pty"] == 1


CHILD = (
    "import sys\n"
    "print('READY')\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip())\n"
)


def _register_py_harness():
    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")


def test_the_hook_report_records_compact_and_clear_and_the_api_shows_it(home, tmp_path):
    _register_py_harness()
    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)

    async def scenario():
        from aiohttp.test_utils import TestClient, TestServer

        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/sessions", headers=BEARER,
                json={"name": "s1", "profile": "py", "cwd": str(tmp_path),
                      "conversation_id": "old-id"},
            )
            assert resp.status == 201, await resp.text()
            # A startup report is no compaction.
            await client.post("/api/sessions/s1/conversation", headers=BEARER,
                              json={"conversation_id": "old-id", "source": "startup"})
            assert compaction_state.TRACKER.seq("s1") == 0
            await client.post("/api/sessions/s1/conversation", headers=BEARER,
                              json={"conversation_id": "old-id", "source": "compact"})
            assert compaction_state.TRACKER.seq("s1") == 1
            resp = await client.get("/api/compaction?session=s1", headers=BEARER)
            body = await resp.json()
            row = body["sessions"]["s1"]
            assert row["signal"] == "hook" and row["detail"] == "SessionStart:compact"
            resp = await client.get("/api/compaction", headers=BEARER)
            assert "s1" in (await resp.json())["sessions"]
        finally:
            await client.close()
        await mgr.shutdown_all()

    asyncio.run(scenario())


def test_the_consume_endpoint_answers_and_acknowledges_a_flow_consumer(home, tmp_path):
    """``POST /api/compaction/consume`` (claunch-2ybw3.8): the flow_* replies
    ask it whether to answer in full; a hook verdict is answered once."""
    _register_py_harness()
    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)

    async def scenario():
        from aiohttp.test_utils import TestClient, TestServer

        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.post(
                "/api/sessions", headers=BEARER,
                json={"name": "s1", "profile": "py", "cwd": str(tmp_path)},
            )
            assert resp.status == 201, await resp.text()

            async def consume(**body):
                resp = await client.post("/api/compaction/consume", headers=BEARER,
                                         json={"session": "s1", "consumer": "flow:r", **body})
                assert resp.status == 200, await resp.text()
                return (await resp.json())["full"]

            # A harness with no hook and no readable context size: nothing
            # can see it compact, so every answer is full.
            assert await consume() == "first"
            assert await consume() == "uncertain"
            compaction_state.TRACKER.record("s1", compaction_state.SIGNAL_HOOK, detail="t")
            assert await consume() == "compaction"
            assert await consume() == "uncertain"
            resp = await client.post("/api/compaction/consume", headers=BEARER,
                                     json={"session": "nobody", "consumer": "flow:r"})
            assert (await resp.json())["full"] in ("first", "uncertain")
            resp = await client.post("/api/compaction/consume", headers=BEARER, json={})
            assert resp.status == 400
        finally:
            await client.close()
        await mgr.shutdown_all()

    asyncio.run(scenario())
