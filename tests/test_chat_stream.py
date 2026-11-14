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


# --------------------------------------------------------------------------- #
# user text: a person, a paste, a claunch delivery (claunch-w4264.2)
# --------------------------------------------------------------------------- #
from claude_launcher.daemon import mesh as _mesh  # noqa: E402
from claude_launcher.daemon import session as _session  # noqa: E402


def _delivered(body: str) -> str:
    """A delivery as ``Session.deliver`` types it: the stamp, then the text."""
    return _session.delivery_stamp() + "\n" + body


def _mesh_block():
    return _mesh.format_delivery("claunch", "s1", [
        {"id": "msg-1", "from": "s29", "type": "ack", "body": "착수 확인"},
        {"id": "msg-2", "from": "s6535-rev", "type": "fyi", "body": "line one\nline two"},
    ])


def _system(messages):
    return [m for m in messages if m["role"] == "system"]


def test_a_mesh_delivery_is_a_system_message_naming_its_senders():
    msgs = cs.ChatAssembler().feed_all(
        [cs.ChatEvent("user_text", seq=0, text=_delivered(_mesh_block()))]).messages
    assert [m["role"] for m in msgs] == ["system"]
    o = msgs[0]["origin"]
    assert (o["source"], o["family"], o["label"]) == ("claunch", "mesh", "mesh")
    assert o["senders"] == ["s29", "s6535-rev"]
    assert o["preview"] == "착수 확인"
    assert "[claunch delivered" not in msgs[0]["blocks"][0]["text"]


def test_a_delivery_wrapped_in_a_paste_is_the_delivery_not_a_paste():
    # Claude Code files a delivery as a paste; the wrapper is the envelope.
    text = '<pasted_content id="ab12">\n' + _delivered(_mesh_block()) + '\n</pasted_content id="ab12">'
    msgs = cs.ChatAssembler().feed_all([cs.ChatEvent("user_text", seq=0, text=text)]).messages
    assert [m["role"] for m in msgs] == ["system"]
    assert all(b["type"] == "text" for b in msgs[0]["blocks"])


def test_a_turn_holding_a_person_and_two_deliveries_splits_in_order():
    text = ("please look\n" + _delivered("[claunch thread th-1 \"Topic\"] The user wrote in this thread:\n  > hi")
            + "\n" + _delivered("---\n# claunch cflow2: the run moved -- machine-generated, not typed by the user\nrun: s1@main\n---"))
    msgs = cs.ChatAssembler().feed_all([cs.ChatEvent("user_text", seq=0, text=text)]).messages
    assert [m["role"] for m in msgs] == ["user", "system", "system"]
    assert msgs[0]["blocks"] == [{"type": "text", "text": "please look"}]
    thread, cflow = msgs[1]["origin"], msgs[2]["origin"]
    assert (thread["family"], thread["label"], thread["senders"], thread["preview"]) == \
        ("thread", "thread · Topic", ["user"], "hi")
    assert (cflow["family"], cflow["label"], cflow["preview"]) == \
        ("cflow", "cflow2: the run moved", "run: s1@main")


@pytest.mark.parametrize("head, family, senders", [
    ('[claunch thread th-9 "T"] Session s5861, the owner of this thread, named you in a message:',
     "thread", ["s5861"]),
    ('[claunch plan] The user chose "A" on your plan\'s decision d1:', "plan", ["user"]),
    ("[claunch qa] The user answered your question q-1 (revision 1):", "qa", ["user"]),
    ("[cflow2] a person answered an ask of your run (end). Call flow_status and continue.",
     "cflow", ["user"]),
    ("---\n# claunch handoff: from s159 (machine-generated, not typed by the user)\nfrom: s159",
     "notice", ["s159"]),
    ("---\n# claunch: the session that created you -- machine-generated\nparent: s6451",
     "notice", ["s6451"]),
    ("---\n# claunch window: release reminder -- machine-generated\ngrant: 1 (targeted)",
     "notice", []),
])
def test_each_channel_is_named_with_its_sender(head, family, senders):
    o = cs.split_user_text(_delivered(head + "\n  > x"))[0]
    assert o["source"] == "claunch"
    assert (o["family"], o["senders"]) == (family, senders)
    assert o["label"]


def test_a_stamp_inside_a_persons_paste_is_not_a_delivery():
    text = 'look at this\n<pasted_content id="p1">\n' + _delivered("# claunch mesh: x") + '\n</pasted_content id="p1">'
    # The wrapper's body opens with a stamp, so it is unwrapped -- that is
    # the harness's paste of a delivery. A paste with prose before the
    # stamp stays a paste, and the stamp inside it starts nothing.
    inner = 'look at this\n<pasted_content id="p2">\nnote\n' + _delivered("# claunch mesh: x") + '\n</pasted_content id="p2">'
    parts = cs.split_user_text(inner)
    assert [p["source"] for p in parts] == ["user"]
    blocks = cs.text_blocks(parts[0]["text"])
    assert [b["type"] for b in blocks] == ["text", "pasted"]
    assert blocks[1]["lines"] == 3
    assert [p["source"] for p in cs.split_user_text(text)] == ["user", "claunch"]


def test_pasted_text_is_its_own_block_in_the_users_bubble():
    text = 'fix this\n<pasted_content id="z">\nTraceback\n  File x\n</pasted_content id="z">\nplease'
    msgs = cs.ChatAssembler().feed_all([cs.ChatEvent("user_text", seq=0, text=text)]).messages
    assert msgs[0]["role"] == "user"
    assert msgs[0]["blocks"] == [
        {"type": "text", "text": "fix this"},
        {"type": "pasted", "text": "Traceback\n  File x", "lines": 2},
        {"type": "text", "text": "please"},
    ]


def test_plain_typing_is_still_one_user_text_block():
    msgs = cs.ChatAssembler().feed_all([cs.ChatEvent("user_text", seq=0, text="thanks")]).messages
    assert msgs == [{**msgs[0], "role": "user", "blocks": [{"type": "text", "text": "thanks"}]}]
    assert "origin" not in msgs[0]


def test_claude_harness_inputs_are_system_messages():
    s = cs.ClaudeStreamStrategy()
    compact = {"type": "user", "isCompactSummary": True,
               "message": {"role": "user", "content": "This session is being continued"}}
    note = {"type": "user", "message": {"role": "user", "content":
            "<task-notification>\n<summary>Background command finished</summary>\n</task-notification>"}}
    msgs = cs.ChatAssembler().feed_all(s.events(compact, 0) + s.events(note, 1)).messages
    assert [(m["role"], m["origin"]["source"], m["origin"]["label"]) for m in msgs] == [
        ("system", "harness", "compaction summary"),
        ("system", "harness", "task notification"),
    ]
    assert msgs[1]["origin"]["preview"] == "Background command finished"
