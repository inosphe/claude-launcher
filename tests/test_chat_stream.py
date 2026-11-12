"""The chat mode's reading of a session's stream (daemon/chat_stream.py).

Three layers are checked apart: the provider strategy (one record -> events),
the assembler (events -> chat messages, tool calls paired with their results),
and the read of a session's transcript through the HTML view's index, with the
route the chat pane polls.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time

import pytest

from claude_launcher.daemon import chat_stream as cs
from claude_launcher.daemon import transcript_view as tv


class FakeDef:
    def __init__(self, name="s1", harness="claude"):
        self.name = name
        self.harness = harness


@pytest.fixture
def transcript(tmp_path, monkeypatch):
    src = tmp_path / "conv.jsonl"
    sessions = tmp_path / "sessions"
    monkeypatch.setattr(tv, "locate_transcript", lambda sdef, **kw: src)
    monkeypatch.setattr(tv.paths, "session_dir", lambda name: sessions / name)
    return src


def _rec(kind, content, **extra):
    doc = {"type": kind, "timestamp": "2026-11-12T00:00:00Z",
           "message": {"role": kind, "content": content}}
    doc.update(extra)
    return json.dumps(doc, ensure_ascii=False) + "\n"


def _conversation():
    """A claude turn as the transcript holds it: one record per block, the
    tool result filed as a user-role record of its own."""
    return [
        json.dumps({"type": "mode", "sessionId": "x"}) + "\n",
        _rec("user", "list the files"),
        _rec("assistant", [{"type": "thinking", "thinking": "use ls"}]),
        _rec("assistant", [{"type": "tool_use", "id": "t1", "name": "Bash",
                            "input": {"command": "ls"}}]),
        _rec("user", [{"type": "tool_result", "tool_use_id": "t1",
                       "content": "a.py\nb.py"}]),
        _rec("assistant", [{"type": "text", "text": "two files"}]),
        _rec("user", "thanks"),
    ]


# --------------------------------------------------------------------------- #
# strategy
# --------------------------------------------------------------------------- #
def test_claude_is_the_registered_strategy_and_others_have_none():
    assert isinstance(cs.strategy_for("claude"), cs.ClaudeStreamStrategy)
    # A record without a harness is the launcher's default, claude.
    assert isinstance(cs.strategy_for(None), cs.ClaudeStreamStrategy)
    assert cs.strategy_for("codex") is None
    assert cs.supported_harnesses() == ["claude"]


def test_claude_record_becomes_events_in_block_order():
    doc = json.loads(_rec("assistant", [
        {"type": "thinking", "thinking": "hm"},
        {"type": "text", "text": "ok"},
        {"type": "tool_use", "id": "t9", "name": "Read", "input": {"p": 1}},
    ]))
    evs = cs.ClaudeStreamStrategy().events(doc, 4)
    assert [e.kind for e in evs] == ["thinking", "assistant_text", "tool_call"]
    assert evs[2].name == "Read" and evs[2].call_id == "t9"
    assert all(e.seq == 4 for e in evs)


def test_claude_meta_user_text_and_bookkeeping_are_not_chat():
    s = cs.ClaudeStreamStrategy()
    assert s.events(json.loads(_rec("user", "<command-name>/x", isMeta=True))) == []
    assert s.events({"type": "system", "subtype": "init"}) == []
    assert s.events({"type": "stream_event", "event": {"type": "content_block_delta"}}) == []
    assert s.events("not a dict") == []


def test_stream_json_lines_assemble_like_the_transcript():
    """The orca path: a child's --output-format stream-json stdout, fed line
    by line, reads the same as the transcript, and `result` closes the turn."""
    lines = [
        json.dumps({"type": "system", "subtype": "init", "session_id": "x"}),
        "",
        "{not json",
        _rec("user", "hi").strip(),
        _rec("assistant", [{"type": "text", "text": "hello"}]).strip(),
        json.dumps({"type": "result", "is_error": False, "num_turns": 1,
                    "duration_ms": 12}),
        _rec("assistant", [{"type": "text", "text": "later"}]).strip().encode(),
    ]
    msgs = cs.assemble_lines(cs.ClaudeStreamStrategy(), lines)
    assert [m["role"] for m in msgs] == ["user", "assistant", "assistant"]
    assert msgs[1]["end"] == {"num_turns": 1, "duration_ms": 12, "error": False}
    assert msgs[2]["blocks"] == [{"type": "text", "text": "later"}]


# --------------------------------------------------------------------------- #
# assembly
# --------------------------------------------------------------------------- #
def test_tool_result_joins_its_call_and_the_turn_stays_one_message(transcript):
    transcript.write_text("".join(_conversation()), encoding="utf-8")
    out = cs.chat("s1", FakeDef())
    assert out["supported"] is True and out["strategy"] == "claude"
    msgs = out["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    turn = msgs[1]
    assert [b["type"] for b in turn["blocks"]] == ["thinking", "tool", "text"]
    tool = turn["blocks"][1]
    assert tool["name"] == "Bash"
    assert json.loads(tool["input"]["text"]) == {"command": "ls"}
    assert tool["result"] == {"text": "a.py\nb.py", "clipped": False, "error": False}
    # The turn spans records 1..4 of the index (the mode record is not indexed).
    assert (turn["seq"], turn["last_seq"]) == (1, 4)
    assert out["total"] == 6 and out["has_more"] is False


def test_a_result_whose_call_is_outside_the_window_is_an_orphan_card(transcript):
    transcript.write_text("".join(_conversation()), encoding="utf-8")
    out = cs.chat("s1", FakeDef(), limit=3)   # records 3..5: result, text, user
    assert out["has_more"] is True and out["start"] == 3
    first = out["messages"][0]
    assert first["role"] == "assistant"
    orphan = first["blocks"][0]
    assert orphan["orphan"] is True and orphan["input"] is None
    assert orphan["result"]["text"] == "a.py\nb.py"


def test_sidechain_records_start_their_own_message():
    asm = cs.ChatAssembler()
    asm.feed(cs.ChatEvent("assistant_text", seq=0, text="main"))
    asm.feed(cs.ChatEvent("assistant_text", seq=1, text="sub", sidechain=True))
    asm.feed(cs.ChatEvent("assistant_text", seq=2, text="sub2", sidechain=True))
    assert [(m["sidechain"], len(m["blocks"])) for m in asm.messages] == [(False, 1), (True, 2)]


def test_tool_traffic_is_clipped_like_the_html_view(transcript):
    big = "x" * (tv.TOOL_CLIP + 50)
    transcript.write_text("".join([
        _rec("assistant", [{"type": "tool_use", "id": "t", "name": "Read", "input": {}}]),
        _rec("user", [{"type": "tool_result", "tool_use_id": "t", "content": big}]),
    ]), encoding="utf-8")
    res = cs.chat("s1", FakeDef())["messages"][0]["blocks"][0]["result"]
    assert res["clipped"] is True and res["full"] == len(big)
    assert len(res["text"]) == tv.TOOL_CLIP


# --------------------------------------------------------------------------- #
# reading a session
# --------------------------------------------------------------------------- #
def test_known_total_answers_unchanged_without_reading(transcript):
    transcript.write_text("".join(_conversation()), encoding="utf-8")
    first = cs.chat("s1", FakeDef())
    again = cs.chat("s1", FakeDef(), known_total=first["total"])
    assert again["unchanged"] is True and "messages" not in again
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(_rec("assistant", [{"type": "text", "text": "more"}]))
    grown = cs.chat("s1", FakeDef(), known_total=first["total"])
    assert grown["total"] == first["total"] + 1
    assert grown["messages"][-1]["blocks"][-1]["text"] == "more"


def test_unsupported_harness_says_so_instead_of_failing(transcript):
    out = cs.chat("s1", FakeDef(harness="codex"))
    assert out["supported"] is False and out["messages"] == []
    assert "codex" in out["reason"]


def test_no_transcript_yet_is_an_empty_chat(transcript):
    out = cs.chat("s1", FakeDef())
    assert out["supported"] is True and out["messages"] == [] and out["total"] == 0


def test_a_new_strategy_plugs_in_by_harness(transcript, monkeypatch):
    """The extension point: a provider is a strategy registered for its
    harness; the reader and the assembler do not change."""
    class Upper(cs.ChatStreamStrategy):
        name = "upper"
        harnesses = ("shout",)

        def events(self, doc, seq=-1):
            msg = doc.get("message") or {}
            return [cs.ChatEvent("assistant_text", seq=seq,
                                 text=str(msg.get("content")).upper())]

    monkeypatch.setattr(cs, "_REGISTRY", dict(cs._REGISTRY))
    cs.register(Upper())
    transcript.write_text(_rec("assistant", "quiet"), encoding="utf-8")
    out = cs.chat("s1", FakeDef(harness="shout"))
    assert out["strategy"] == "upper"
    assert out["messages"][0]["blocks"] == [{"type": "text", "text": "QUIET"}]


# --------------------------------------------------------------------------- #
# the route
# --------------------------------------------------------------------------- #
def test_api_chat_route(home, tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher import lineage, profile, store
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.harness import SessionDef
    from claude_launcher.daemon.manager import SessionManager

    store.update(lambda doc: doc.update(
        {"harnesses": {"py": {"command": [sys.executable, "-u", "-c",
                                          "import time; time.sleep(30)"]}}}))
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")
    conv = tmp_path / "conv.jsonl"
    conv.write_text("".join(_conversation()), encoding="utf-8")
    monkeypatch.setattr(tv, "locate_transcript", lambda sdef, **kw: conv)
    # The test harness is "py"; read it as claude's stream.
    monkeypatch.setattr(cs, "_REGISTRY", dict(cs._REGISTRY))
    cs._REGISTRY["py"] = cs.ClaudeStreamStrategy()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        bearer = {"Authorization": "Bearer sekrit"}
        try:
            mgr.create(SessionDef(name="cx", harness="py", cwd=str(tmp_path)))
            r = await client.get("/api/sessions/cx/chat", headers=bearer)
            assert r.status == 200
            doc = await r.json()
            assert [m["role"] for m in doc["messages"]] == ["user", "assistant", "user"]
            r2 = await client.get(
                f"/api/sessions/cx/chat?known_total={doc['total']}", headers=bearer)
            assert (await r2.json())["unchanged"] is True
            bad = await client.get("/api/sessions/cx/chat?limit=x", headers=bearer)
            assert bad.status == 400
            bad2 = await client.get("/api/sessions/cx/chat?known_total=x", headers=bearer)
            assert bad2.status == 400
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())
