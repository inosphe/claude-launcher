"""The terminal-only report nudge (claunch-4bm7l, daemon/thread_report_nudge.py).

The turn is read from synthetic Claude transcript lines: a turn is one input
to the assistant's end_turn, tool results stay inside, the report is the text
after the last tool call, and a thread write (directly or through the ``call``
dispatcher) or a short report gets no nudge. The clock half runs on fake
sessions: once per turn, one per interval, skipped for a person's input, for
the nudge's own turn, with the mode off and without a transcript.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from claude_launcher.daemon import thread_report_nudge as N

LONG = "x" * 500
STAMP = "[claunch delivered 2026-12-19 13:00:00 +0900]"


def user(text, **kw):
    return {"type": "user", "uuid": kw.pop("uuid", "u"), "message": {"role": "user", "content": text}, **kw}


def result(uuid="r"):
    return {"type": "user", "uuid": uuid, "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}}


def said(text, stop="end_turn", uuid="a"):
    return {"type": "assistant", "uuid": uuid, "message": {
        "role": "assistant", "stop_reason": stop, "content": [{"type": "text", "text": text}]}}


def tool(name, args=None, uuid="t"):
    return {"type": "assistant", "uuid": uuid, "message": {
        "role": "assistant", "stop_reason": "tool_use",
        "content": [{"type": "tool_use", "id": "t", "name": name, "input": args or {}}]}}


def delivered(body="# claunch mesh: automated message delivery"):
    return user(f'\n\n<pasted_content id="1">\n{STAMP}\n---\n{body}\n</pasted_content id="1">')


# --------------------------------------------------------------------------- #
# reading a turn
# --------------------------------------------------------------------------- #
def test_the_report_is_the_text_after_the_last_tool_call():
    turn = N.read_turn([
        delivered(), said("looking", stop="tool_use"), tool("Bash"), result(),
        said("before the last call", stop="tool_use"), tool("Read"), result(),
        said(LONG, uuid="end"),
    ])
    assert turn.reason is None and turn.key == "end"
    assert turn.report == LONG and turn.opened_by == "daemon"
    assert turn.tools == ["Bash", "Read"]
    assert N.judge(turn, 400) is None


def test_tool_results_stay_inside_the_turn_and_an_earlier_turn_is_not_read():
    turn = N.read_turn([
        delivered(), said(LONG, uuid="old"),
        delivered(), tool("Bash"), result(), said("short", uuid="new"),
    ])
    assert turn.key == "new" and turn.report == "short"
    assert N.judge(turn, 400) == "short"


@pytest.mark.parametrize("name,args", [
    ("mcp__claunch__thread_reply", {"thread": "th-1", "text": "r"}),
    ("mcp__claunch__thread_open", {"title": "t"}),
    ("mcp__claunch__thread_work_report", {}),
    ("mcp__claunch__call", {"tool": "thread_reply", "arguments": {"thread": "th-1"}}),
])
def test_a_thread_write_in_the_turn_means_no_nudge(name, args):
    turn = N.read_turn([delivered(), tool(name, args), result(), said(LONG)])
    assert turn.wrote_thread is True
    assert N.judge(turn, 400) == "wrote_thread"


def test_another_dispatched_tool_is_not_a_thread_write():
    turn = N.read_turn([delivered(), tool("mcp__claunch__call", {"tool": "qa_ask"}),
                        result(), said(LONG)])
    assert turn.wrote_thread is False and turn.tools == ["qa_ask"]


def test_a_turn_that_has_not_ended_is_not_judged():
    turn = N.read_turn([delivered(), said(LONG, stop="tool_use"), tool("Bash")])
    assert N.judge(turn, 400) == "not_ended"
    assert N.judge(N.read_turn([delivered()]), 400) == "no_assistant_reply"
    assert N.judge(N.read_turn([said(LONG)]), 400) == "turn_start_not_found"


@pytest.mark.parametrize("text,who", [
    ("please look at the build", "person"),
    (f"{STAMP}\n---\n# claunch session: reminder -- machine-generated", "daemon"),
    (f'<pasted_content id="2">\n{STAMP}\n---\n{N.HEADER}\nsession: w1', "nudge"),
    ("<task-notification>\n<task-id>b1</task-id>", "harness"),
])
def test_who_opened_the_turn(text, who):
    assert N.opened_by(text) == who


def test_a_compaction_summary_is_not_a_person():
    summary = user("This session is being continued from a previous conversation...",
                   isCompactSummary=True)
    turn = N.read_turn([summary, said(LONG)])
    assert turn.opened_by == "harness" and N.judge(turn, 400) is None


def test_a_person_or_the_nudge_opening_the_turn_means_no_nudge():
    assert N.judge(N.read_turn([user("go on"), said(LONG)]), 400) == "person_input"
    nudge = user(f"{STAMP}\n{N.nudge_text('w1')}")
    assert N.judge(N.read_turn([nudge, said(LONG)]), 400) == "nudge_turn"


def test_sidechain_records_are_not_the_sessions_voice():
    side = said(LONG, uuid="side")
    side["isSidechain"] = True
    turn = N.read_turn([delivered(), said("done", uuid="main"), side])
    assert turn.key == "main" and turn.report == "done"


def test_the_tail_read_widens_until_the_turn_start(tmp_path, monkeypatch):
    path = tmp_path / "t.jsonl"
    filler = [json.dumps(tool("Bash", {"pad": "p" * 200}, uuid=f"t{i}")) for i in range(40)]
    lines = [json.dumps(delivered())] + filler + [json.dumps(said(LONG, uuid="end")), "{broken"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(N, "TAIL_BYTES", 600)
    turn = N.turn_of(path)
    assert turn.key == "end" and turn.opened_by == "daemon"


# --------------------------------------------------------------------------- #
# the clock
# --------------------------------------------------------------------------- #
class FakeSession:
    def __init__(self, name="w1", harness="claude"):
        self.sdef = type("Sdef", (), {"name": name, "harness": harness, "prompt_packs": []})()
        self.state = "busy"
        self.idle = 10.0
        self.sent = []

    def status(self):
        return self.state

    def idle_since(self):
        return self.idle

    async def deliver(self, text):
        self.sent.append(text)
        return True


class FakeManager:
    def __init__(self, *sessions):
        self.sessions = {s.sdef.name: s for s in sessions}

    def list(self):
        return list(self.sessions.values())

    def get(self, name):
        return self.sessions[name]


@pytest.fixture
def clock(monkeypatch, tmp_path):
    session = FakeSession()
    path = tmp_path / "t.jsonl"
    state = {"on": True, "records": [delivered(), said(LONG, uuid="end1")]}

    def write():
        path.write_text("\n".join(json.dumps(r) for r in state["records"]) + "\n",
                        encoding="utf-8")

    write()
    monkeypatch.setattr(N.store, "daemon_config", lambda: {})
    monkeypatch.setattr(N.thread_reporting, "is_on", lambda name, sdef: state["on"])
    monkeypatch.setattr(N, "transcript_path",
                        lambda sdef: path if sdef.harness == "claude" else None)
    monkeypatch.setattr(N, "journal", lambda row: None)
    c = N.ThreadReportNudgeClock(FakeManager(session), settle=1.0)
    return c, session, state, write


def _turn(c, session):
    """One busy -> idle edge, then the check the scan makes due."""
    session.state = "busy"
    assert c.scan() == []
    session.state = "idle"
    due = c.scan()
    assert due == ["w1"]
    return asyncio.run(c.check("w1"))


def test_a_long_terminal_only_report_is_nudged_once(clock):
    c, session, state, write = clock
    assert _turn(c, session) == "nudged"
    assert len(session.sent) == 1 and N.HEADER in session.sent[0]
    assert "Post it to a thread" in session.sent[0]
    # The same turn seen again is not nudged twice.
    assert _turn(c, session) == "already_judged"
    assert len(session.sent) == 1


def test_a_second_turn_inside_the_interval_is_not_nudged(clock):
    c, session, state, write = clock
    assert _turn(c, session) == "nudged"
    state["records"] += [delivered(), said(LONG, uuid="end2")]
    write()
    assert _turn(c, session) == "interval"
    assert len(session.sent) == 1


def test_the_mode_off_or_no_transcript_means_no_nudge(clock):
    c, session, state, write = clock
    state["on"] = False
    assert _turn(c, session) == "mode_off"
    state["on"] = True
    session.sdef.harness = "codex"
    assert _turn(c, session) == "no_transcript"
    assert session.sent == []


def test_a_session_that_is_busy_again_is_not_nudged(clock, monkeypatch):
    c, session, state, write = clock
    session.state = "busy"
    c.scan()
    session.state = "idle"
    assert c.scan() == ["w1"]
    session.state = "busy"
    assert asyncio.run(c.check("w1")) == "no_longer_idle"
    assert session.sent == []


def test_the_scan_waits_for_the_settle_and_for_a_busy_spell(clock):
    c, session, state, write = clock
    session.state = "idle"
    assert c.scan() == [], "an idle session never seen busy is not read"
    session.state = "busy"
    c.scan()
    session.state = "idle"
    session.idle = 0.2
    assert c.scan() == []
    session.idle = 5.0
    assert c.scan() == ["w1"]


def test_the_setting_turns_the_clock_off(clock, monkeypatch):
    c, session, state, write = clock
    monkeypatch.setattr(N.store, "daemon_config", lambda: {"thread_report_nudge": False})
    session.state = "busy"
    c.scan()
    session.state = "idle"
    assert c.scan() == []


def test_the_policy_reads_the_settings():
    pol = N.policy({"thread_report_nudge_min_chars": "250", "thread_report_nudge_interval": 30})
    assert pol == {"enabled": True, "min_chars": 250, "interval": 30.0}
    assert N.policy({}) == {"enabled": N.DEFAULTS["enabled"], "min_chars": 400, "interval": 600.0}


def test_the_nudge_header_is_a_known_notice_kind():
    from claude_launcher.daemon import delivery_strategy

    assert any(N.HEADER.startswith(prefix) and kind == "thread_report_nudge"
               for prefix, kind, _ in delivery_strategy.NOTICE_KINDS)
