"""Context summaries (claunch-5cijd.1): the ledger, exchanges built from chat
messages, the Jev decision and its fallback to the caps, the two summary
calls, the clock's turn-end edge and the HTTP routes.

No test reaches a real endpoint: ``jev.system_one`` and ``briefing.call_llm``
are replaced, except the one test that stands up a local server to read what
``call_llm`` meters. The ledger and the settings live under the ``home``
fixture's launcher home (``tests/conftest.py``).
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time

import pytest

import _wallclock
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import cli_sessions, store
from claude_launcher.daemon import briefing, ctxsum, ctxsum_store, jev, llm_usage
from claude_launcher.daemon import mesh as _mesh
from claude_launcher.daemon import session as _session
from claude_launcher.daemon import transcript_view as tv
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.mesh import MeshManager

BEARER = {"Authorization": "Bearer sekrit"}
SEGMENT_JSON = json.dumps({"title": "버그 수정", "summary": "사용자가 버그 수정을 요청했고 고쳤다.",
                           "decisions": ["방안 A"], "open": []}, ensure_ascii=False)
SESSION_JSON = json.dumps({"goal": "버그를 고친다", "state": "수정 완료",
                           "progress": ["버그 수정"], "open": ["배포 확인"]}, ensure_ascii=False)


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------- #
# fakes
# --------------------------------------------------------------------------- #
class FakeDef:
    def __init__(self, name="s1", harness="claude", task=None, parent=None):
        self.name = name
        self.harness = harness
        self.task = task
        self.parent = parent


@pytest.fixture
def transcript(tmp_path, monkeypatch):
    """A claude transcript the summarizer reads; ``add`` appends turns."""
    box = {"src": tmp_path / "conv.jsonl"}
    sessions = tmp_path / "sessions"
    monkeypatch.setattr(tv, "locate_transcript", lambda sdef, **kw: box["src"])
    monkeypatch.setattr(tv.paths, "session_dir", lambda name: sessions / name)

    class T:
        def add(self, *records):
            with box["src"].open("a", encoding="utf-8") as fh:
                fh.write("".join(records))

        def turn(self, ask, answer):
            self.add(_user(ask), _agent(answer))

        def switch(self, name):
            box["src"] = tmp_path / name

        @property
        def path(self):
            return box["src"]
    return T()


def _rec(kind, content, **extra):
    doc = {"type": kind, "timestamp": "2026-11-16T00:00:00Z",
           "message": {"role": kind, "content": content}}
    doc.update(extra)
    return json.dumps(doc, ensure_ascii=False) + "\n"


def _user(text):
    return _rec("user", text)


def _agent(text, *tools):
    blocks = [{"type": "tool_use", "id": f"t{i}", "name": name, "input": {}}
              for i, name in enumerate(tools)]
    return _rec("assistant", blocks + [{"type": "text", "text": text}])


def _delivery():
    return _session.delivery_stamp() + "\n" + _mesh.format_delivery("claunch", "s1", [
        {"id": "msg-1", "from": "s29", "type": "ack", "body": "착수 확인"}])


@pytest.fixture
def ledger(tmp_path):
    led = ctxsum_store.Ledger(tmp_path / "ledger" / "ctxsum.sqlite")
    yield led
    led.close()


@pytest.fixture
def jev_fake(monkeypatch):
    """``jev.system_one`` replaced; ``answers`` is consumed one per call (the
    last one repeats). A key is present unless the test removes it."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "sk-test")
    box = {"answers": [("continue", 0.9)], "calls": [], "raise": None}

    async def system_one(cfg, state, questions, *, key=None, model=None, **kw):
        box["calls"].append({"state": state, "questions": questions, "key": key,
                             "model": model, **kw})
        if box["raise"]:
            raise jev.JevError(box["raise"])
        choice, confidence = (box["answers"].pop(0) if len(box["answers"]) > 1
                              else box["answers"][0])
        return {"model": "jev-test", "usage": {"input_tokens": 7},
                "answers": {"segment": {"choice": choice, "confidence": confidence,
                                        "probabilities": {choice: confidence}}}}
    monkeypatch.setattr(jev, "system_one", system_one)
    return box


@pytest.fixture
def llm_fake(monkeypatch):
    """The ``llm:`` backend replaced: configured, answering canned JSON."""
    box = {"calls": [], "segment": SEGMENT_JSON, "session": SESSION_JSON,
           "configured": True, "raise": None}

    def llm_config(*_a, **_kw):
        if not box["configured"]:
            return {"endpoint": "", "model": "", "api_key": ""}
        return {"endpoint": "http://llm.invalid/v1", "model": "sum-model",
                "api_key": "k", "provider": "local", "max_tokens": 512}

    async def call_llm(cfg, prompt, **kw):
        box["calls"].append({**kw, "content": prompt, "prompt": kw.get("system", "") + prompt})
        if box["raise"]:
            raise briefing.BriefingError(box["raise"])
        return briefing.LlmAnswer(box[kw["purpose"]], "stop", 42)
    monkeypatch.setattr(briefing, "llm_config", llm_config)
    monkeypatch.setattr(briefing, "call_llm", call_llm)
    return box


def _cfg(**overrides):
    # These tests write their transcript before the first pass, so they read
    # it the way every first read did before claunch-5cijd.8 (``tail``); the
    # default ``none`` has its own tests.
    return {**store.DAEMON_DEFAULTS, "ctxsum_backfill": "tail", **overrides}


def _pass(summarizer, sdef=None, *, turn_ended=True, close=False, **overrides):
    sdef = sdef or FakeDef()
    return run(summarizer.process(sdef.name, sdef, turn_ended=turn_ended,
                                  cfg=_cfg(**overrides), close=close))


# --------------------------------------------------------------------------- #
# settings and registrations
# --------------------------------------------------------------------------- #
def test_the_feature_is_off_by_default_and_registered_everywhere():
    assert store.DAEMON_DEFAULTS["ctxsum"] is False
    pol = ctxsum.policy(store.DAEMON_DEFAULTS)
    assert pol == {
        "enabled": False, "segment_max_chars": 20000, "segment_max_exchanges": 12,
        "segment_max_age": 7200.0, "segment_idle": 300.0, "segment_idle_min_chars": 3000,
        "exchange_max_chars": 4000, "jev_min_confidence": 0.6, "jev_max_chars": 8000,
        "jev_boundary": "before", "summary_length": "default",
        "scope": "all", "scope_sessions": [], "jev_openers": "person",
        "budget_tokens": 5_000_000, "budget_jev_share": 0.8, "llm_timeout": 180.0,
        "llm_preset": "", "backfill": "none",
    }
    assert "ctxsum" in jev.FEATURES and "ctxsum" in llm_usage.FEATURES
    assert store.DAEMON_DEFAULTS["jev_model_ctxsum"] == ""
    # Every key the summarizer reads is a declared default and is read live.
    keys = [k for k in store.DAEMON_DEFAULTS if k.startswith("ctxsum")] + ["jev_model_ctxsum"]
    assert len(keys) == 25
    assert set(keys) <= set(cli_sessions._LIVE_KEYS)


def test_policy_falls_back_on_values_it_cannot_read():
    pol = ctxsum.policy({"ctxsum_segment_max_chars": "many", "ctxsum_jev_boundary": "sideways",
                         "ctxsum_summary_length": "epic"})
    assert pol["segment_max_chars"] == 20000
    assert pol["jev_boundary"] == "before" and pol["summary_length"] == "default"


# --------------------------------------------------------------------------- #
# the ledger
# --------------------------------------------------------------------------- #
def test_the_ledger_is_versioned_and_refuses_a_newer_file(tmp_path):
    path = tmp_path / "ctxsum.sqlite"
    led = ctxsum_store.Ledger(path)
    assert led.cursor("nobody") is None
    led.close()
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == ctxsum_store.SCHEMA_VERSION
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"cursors", "exchanges", "segments", "segment_summaries",
                "session_summaries", "judgments"} <= tables
        db.execute(f"PRAGMA user_version = {ctxsum_store.SCHEMA_VERSION + 1}")
    with pytest.raises(ctxsum_store.LedgerError):
        ctxsum_store.Ledger(path)


def test_the_default_ledger_lives_under_the_isolated_daemon_dir(home):
    from claude_launcher.daemon import paths
    assert ctxsum_store.ledger_path() == paths.daemon_dir() / "ctxsum.sqlite"
    assert str(home) in str(ctxsum_store.ledger_path())


def _exchange(seq, digest="d" * 10):
    return {"seq_start": seq, "seq_end": seq + 1, "ts_start": "a", "ts_end": "b",
            "opener": "user", "family": "", "senders": [], "tools": {"Bash": 2},
            "user_chars": 3, "agent_chars": 4, "digest": digest}


def test_an_exchange_is_filed_once_and_a_noise_only_segment_closes_empty(ledger):
    seg = ledger.new_segment("s1", "src", 0, "a", 100.0)
    first = ledger.add_exchange(seg, "s1", "src", _exchange(0), noise=False, now=101.0)
    assert first is not None
    assert ledger.add_exchange(seg, "s1", "src", _exchange(0), noise=False, now=102.0) is None
    row = ledger.open_segment("s1")
    assert (row["exchange_count"], row["chars"], row["seq_end"]) == (1, 10, 1)
    assert row["touched_at"] == 101.0
    assert ledger.exchanges(seg)[0]["tools"] == {"Bash": 2}
    assert ledger.close_segment(seg, "manual", 103.0) == "closed"
    assert ledger.open_segment("s1") is None
    assert [s["id"] for s in ledger.unsummarized("s1")] == [seg]

    noisy = ledger.new_segment("s1", "src", 2, "a", 104.0)
    assert ledger.segment(noisy)["ordinal"] == 2
    ledger.add_exchange(noisy, "s1", "src", _exchange(2), noise=True, now=105.0)
    assert ledger.open_segment("s1")["chars"] == 0
    assert ledger.close_segment(noisy, "jev", 106.0) == "empty"
    assert [s["id"] for s in ledger.unsummarized("s1")] == [seg]


def test_a_failed_summary_row_leaves_the_segment_unsummarized(ledger):
    seg = ledger.new_segment("s1", "src", 0, "a", 1.0)
    ledger.add_exchange(seg, "s1", "src", _exchange(0), noise=False, now=1.0)
    ledger.close_segment(seg, "manual", 2.0)
    ledger.add_segment_summary(seg, "s1", fmt=1, ok=False, now=3.0, body="???", error="unparsable")
    assert ledger.segment_summary(seg) is None
    assert [s["id"] for s in ledger.unsummarized("s1")] == [seg]
    ledger.add_segment_summary(seg, "s1", fmt=1, ok=True, now=4.0, title="t", body="b",
                               fields={"summary": "b"})
    assert ledger.segment_summary(seg)["fields"] == {"summary": "b"}
    assert ledger.unsummarized("s1") == []
    assert [s["id"] for s in ledger.unfolded("s1")] == [seg]
    assert ledger.add_session_summary("s1", seg, fmt=1, ok=False, now=5.0, error="x") == 1
    assert ledger.session_summary("s1") is None
    assert ledger.add_session_summary("s1", seg, fmt=1, ok=True, now=6.0, body="B",
                                      fields={"goal": "g"}) == 2
    assert ledger.session_summary("s1")["revision"] == 2
    assert ledger.unfolded("s1") == []


# --------------------------------------------------------------------------- #
# exchanges
# --------------------------------------------------------------------------- #
def _msg(seq, role, *blocks, **extra):
    return {"id": f"m{seq}", "role": role, "ts": f"t{seq}", "seq": seq, "last_seq": seq,
            "sidechain": False, "blocks": list(blocks), **extra}


def _text(t):
    return {"type": "text", "text": t}


def test_exchanges_pair_each_opening_with_the_agent_turn_after_it():
    mesh_origin = {"source": "claunch", "family": "mesh", "label": "mesh",
                   "senders": ["s29"], "preview": "착수 확인"}
    messages = [
        _msg(0, "assistant", _text("left over from before the read")),
        _msg(1, "user", _text("fix the bug")),
        _msg(2, "assistant", _text("looking"), {"type": "tool", "name": "Bash"},
             {"type": "tool", "name": "Bash"}, {"type": "thinking", "text": "hm"}),
        _msg(3, "assistant", _text("sub-agent chatter"), sidechain=True),
        _msg(4, "assistant", _text("fixed"), last_seq=6),
        _msg(7, "system", _text("body"), origin=mesh_origin),
        _msg(8, "user", _text("and also this"), {"type": "pasted", "text": "x\ny", "lines": 2}),
        _msg(9, "assistant", _text("ok")),
        _msg(10, "system", _text("whole conversation again"),
             origin={"source": "harness", "label": "compaction summary", "preview": "p"}),
    ]
    whole = ctxsum.build_exchanges(messages)
    assert [e["opener"] for e in whole] == ["none", "user", "user", "harness"]
    first, second, third = ctxsum.build_exchanges(messages, skip_leading=True)
    assert (first["seq_start"], first["seq_end"]) == (1, 6)
    assert first["agent_texts"] == ["looking", "fixed"] and first["tools"] == {"Bash": 2}
    # A delivery and a typed message in a row are one opening; the person wins.
    assert (second["opener"], second["family"], second["senders"]) == ("user", "mesh", ["s29"])
    assert len(second["opening"]) == 2 and "[pasted, 2 lines]" in second["opening"][1]
    assert third["opening"] == [] and third["has_agent"] is False


def test_a_digest_keeps_the_last_answer_and_stays_near_its_cap():
    raw = ctxsum.build_exchanges([
        _msg(0, "user", _text("Q" * 5000)),
        _msg(1, "assistant", _text("first step"), {"type": "tool", "name": "Read"}),
        _msg(2, "assistant", _text("A" * 9000 + " THE END")),
    ])[0]
    out = ctxsum.digest_of(raw, 1000)
    assert out["user_chars"] == len("[user] ") + 5000 and out["agent_chars"] == 9000 + 8 + len("first step")
    assert "THE END" in out["digest"] and "[agent, earlier] first step" in out["digest"]
    assert "[tools] Read×1" in out["digest"] and "characters omitted" in out["digest"]
    assert len(out["digest"]) < 1400
    assert "agent_texts" not in out and "opening" not in out


TASK = ("세션이 많아 맥락 관리가 어렵다. 대화 맥락을 자동으로 요약하는 체계를 만든다.\n"
        "- jev decision model 이용 여부\n" + "세부 항목 " * 200
        + "\n일단 바로 작업하기보다 더 논의한다.")


def _opening(task):
    """A session's opening as the daemon types it: the stamp, tens of
    thousands of characters of prompt packs and briefings, then the task."""
    pack = ("---\n# claunch prompt pack: test-isolation -- this workspace's own prompt\n"
            "text id: c0e2fc8b76e7\n---\n" + "규칙 한 줄.\n" * 5000)
    mesh = ("---\n# claunch mesh: join briefing -- machine-generated, not typed by the user\n"
            "mesh: claunch\nyou: worker-1 (role: worker)\n---\n")
    body = _session.delivery_stamp() + "\n" + pack + "\n" + mesh + "\n" + task
    return '<pasted_content id="bde4">\n' + body + '\n</pasted_content id="bde4">'


def _first_digest(transcript, sdef, cap=4000):
    read = ctxsum.read_messages(sdef.name, sdef, None)
    exchanges = ctxsum.build_exchanges(
        read["messages"], opening_task=sdef.task or "", task_from=sdef.parent or "user")
    return exchanges, ctxsum.digest_of(exchanges[0], cap)


def test_the_opening_task_survives_the_prompt_packs_in_front_of_it(transcript):
    """claunch-5cijd.1 R1: the opening delivery is ~36k characters with the
    task last, so a head+tail clip of the body kept none of the task's start."""
    transcript.add(_user(_opening(TASK)), _agent("조사하겠습니다."))
    assert len(_opening(TASK)) > 30000

    exchanges, digest = _first_digest(transcript, FakeDef(task=TASK))
    assert exchanges[0]["task"] is True
    assert (digest["opener"], digest["family"], digest["senders"]) == ("user", "task", ["user"])
    assert "[opening task from user] 세션이 많아 맥락 관리가 어렵다" in digest["digest"]
    assert "jev decision model" in digest["digest"]
    assert "더 논의한다" in digest["digest"] and "규칙 한 줄" not in digest["digest"]
    assert len(digest["digest"]) < 4400

    # Without the recorded task the same input is an ordinary clipped delivery.
    exchanges, digest = _first_digest(transcript, FakeDef())
    assert exchanges[0]["task"] is False and digest["opener"] == "delivery"
    assert "세션이 많아 맥락 관리가 어렵다" not in digest["digest"]


def test_a_spawned_sessions_task_is_its_parents_and_is_taken_once(transcript):
    transcript.add(_user(_opening(TASK)), _agent("시작."),
                   _user(_opening(TASK)), _agent("다시 받음."))
    exchanges, digest = _first_digest(transcript, FakeDef(task=TASK, parent="s7341"))
    assert (digest["opener"], digest["senders"]) == ("delivery", ["s7341"])
    assert "[opening task from s7341]" in digest["digest"]
    assert [e["task"] for e in exchanges] == [True, False]
    # A typed message that merely quotes the task is not the opening delivery.
    quoted = ctxsum.build_exchanges(
        [_msg(0, "user", _text(TASK))], opening_task=TASK)
    assert quoted[0]["task"] is False and quoted[0]["opening"][0].startswith("[user] ")


def _queued(prompt):
    """Input that arrived mid-turn, as Claude Code files it."""
    return json.dumps({
        "type": "attachment", "timestamp": "2026-11-16T05:16:17Z", "isSidechain": False,
        "attachment": {"type": "queued_command", "prompt": prompt, "commandMode": "prompt"},
    }, ensure_ascii=False) + "\n"


def test_input_that_arrives_mid_turn_opens_an_exchange(transcript):
    """claunch-5cijd.1 R2: mid-turn input is an ``attachment`` record, which
    ``chat_stream`` does not read; the message was in no exchange."""
    other = json.dumps({"type": "attachment", "attachment": {"type": "date"}}) + "\n"
    transcript.add(_user("버그를 고쳐 줘"), _agent("보는 중", "Bash"),
                   _queued("(예를 들면 오퍼레이터 기능들)"), other,
                   _queued(_delivery()), _agent("반영했습니다."))
    sdef = FakeDef()
    read = ctxsum.read_messages(sdef.name, sdef, None)
    first, second = ctxsum.build_exchanges(read["messages"])
    assert first["opening"] == ["[user] 버그를 고쳐 줘"] and first["agent_texts"] == ["보는 중"]
    assert second["opener"] == "user" and second["senders"] == ["s29"]
    assert second["opening"][0] == "[user] (예를 들면 오퍼레이터 기능들)"
    assert second["opening"][1].startswith("[mesh from s29]")
    assert second["agent_texts"] == ["반영했습니다."]
    # The queued records take the seq of the content record after them, so a
    # read that resumes there has them once, and one that resumes later has none.
    assert (first["seq_start"], first["seq_end"], second["seq_start"]) == (0, 1, 2)
    resumed = ctxsum.build_exchanges(ctxsum.read_messages(sdef.name, sdef, 2)["messages"])
    assert [e["opening"] for e in resumed] == [second["opening"]]
    assert ctxsum.read_messages(sdef.name, sdef, 3)["messages"] == []
    # Input queued after the last content record waits at the next seq.
    transcript.add(_queued("하나 더"))
    tail = ctxsum.read_messages(sdef.name, sdef, 3)["messages"]
    assert [(m["role"], m["seq"]) for m in tail] == [("user", 3)]
    assert ctxsum._queued_input({"type": "attachment", "attachment": {"type": "date"}}) \
        == {"type": "attachment", "attachment": {"type": "date"}}
    assert ctxsum._queued_input({"type": "attachment",
                                 "attachment": {"type": "queued_command", "prompt": ""}}
                                )["type"] == "attachment"


def test_parse_json_reads_fenced_and_surrounded_answers():
    assert ctxsum.parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert ctxsum.parse_json('Here it is: {"a": {"b": 2}} done') == {"a": {"b": 2}}
    assert ctxsum.parse_json("no object") is None and ctxsum.parse_json("[1]") is None
    assert ctxsum.segment_fields({"title": "t"}) is None
    assert ctxsum.session_fields({"progress": ["x"]}, "default") is None


# --------------------------------------------------------------------------- #
# the Jev request and decision
# --------------------------------------------------------------------------- #
def test_the_request_lists_the_do_nothing_option_first_for_every_boundary():
    for boundary, keys in (("before", ["continue", "close", "nothing"]),
                           ("after", ["continue", "close", "nothing"]),
                           ("both", ["continue", "close_before", "close_after", "nothing"])):
        state, questions = ctxsum.build_request(["one", "two"], "latest", 8000, boundary)
        assert list(questions["segment"]["criteria"]) == keys
        assert questions["segment"]["type"] == "choice"
        assert state == {"segment_so_far": "1. one\n2. two", "latest_exchange": "latest"}
    state, _ = ctxsum.build_request([], "x", 8000, "before")
    assert state["segment_so_far"] == "(empty)"
    # The cap keeps the newest exchanges of the segment.
    state, _ = ctxsum.build_request([f"exchange {i} " + "x" * 300 for i in range(40)],
                                    "y" * 9000, 2000, "before")
    assert len(state["latest_exchange"]) < 1100
    assert len(state["segment_so_far"]) <= 1000
    assert state["segment_so_far"].startswith("39. ") or state["segment_so_far"].startswith("38. ")
    assert "40. exchange 39" in state["segment_so_far"]


def _answer(choice, confidence):
    return {"answers": {"segment": {"choice": choice, "confidence": confidence}}}


def test_decide_maps_the_choice_per_boundary_and_holds_under_the_threshold():
    d = ctxsum.decide
    assert d(_answer("close", 0.9), 0.6, "before", False)[0] == "close_before"
    assert d(_answer("close", 0.9), 0.6, "after", False)[0] == "close_after"
    assert d(_answer("close_after", 0.9), 0.6, "both", False)[0] == "close_after"
    assert d(_answer("nothing", 0.9), 0.6, "before", False)[0] == "nothing"
    assert d(_answer("close", 0.59), 0.6, "before", False)[0] == "continue"
    assert d(_answer("close", None), 0.6, "before", False)[0] == "continue"
    assert d(_answer("explode", 0.99), 0.6, "before", False)[0] == "continue"
    assert d({}, 0.6, "before", False)[0] == "continue"
    # Nothing to close before the first exchange of a segment.
    assert d(_answer("close", 0.9), 0.6, "before", True)[0] == "continue"
    assert d(_answer("close", 0.9), 0.6, "after", True)[0] == "close_after"


# --------------------------------------------------------------------------- #
# a pass over a transcript
# --------------------------------------------------------------------------- #
def test_turns_collect_into_one_segment_while_jev_says_continue(
        transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    transcript.turn("fix the bug", "fixed it")
    out = _pass(s)
    assert out["exchanges"] == 1 and out["closed"] == []
    assert out["judgments"] == [{"judge": "jev", "action": "continue", "choice": "continue",
                                 "confidence": 0.9, "reason": None}]
    transcript.turn("now add a test", "added")
    assert _pass(s)["exchanges"] == 1
    assert _pass(s)["exchanges"] == 0          # nothing new: nothing asked
    seg = ledger.open_segment("s1")
    assert seg["exchange_count"] == 2 and seg["ordinal"] == 1
    assert [e["seq_start"] for e in ledger.exchanges(seg["id"])] == [0, 2]
    assert len(jev_fake["calls"]) == 2
    call = jev_fake["calls"][1]
    assert call["key"] == "sk-test" and call["feature"] == "ctxsum" and call["session"] == "s1"
    assert call["model"] == "jev-latest"
    assert "fix the bug" in call["state"]["segment_so_far"]
    assert "now add a test" in call["state"]["latest_exchange"]
    assert llm_fake["calls"] == []
    cursor = ledger.cursor("s1")
    assert cursor["next_seq"] == 4 and cursor["source"] == str(transcript.path)
    rows = ledger.judgments("s1", 10)
    assert {r["judge"] for r in rows} == {"jev"} and all(r["exchange_id"] for r in rows)
    assert rows[0]["model"] == "jev-test" and rows[0]["usage"] == {"input_tokens": 7}


def test_a_subject_change_closes_the_segment_before_the_latest_exchange(
        transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    transcript.turn("fix the bug", "fixed it")
    _pass(s)
    jev_fake["answers"] = [("close", 0.8)]
    transcript.turn("unrelated: write the release notes", "written")
    out = _pass(s)
    assert [(c["by"], c["status"]) for c in out["closed"]] == [("jev", "closed")]
    assert out["summaries"] == {"segments": 1, "revisions": 1}
    first, second = ledger.segments("s1")
    assert (first["status"], first["closed_by"], first["exchange_count"]) == ("closed", "jev", 1)
    assert (second["status"], second["exchange_count"], second["seq_start"]) == ("open", 1, 2)

    assert [(c["purpose"], c["feature"], c["session"]) for c in llm_fake["calls"]] == [
        ("segment", "ctxsum", "s1"), ("session", "ctxsum", "s1")]
    assert "fix the bug" in llm_fake["calls"][0]["prompt"]
    assert "release notes" not in llm_fake["calls"][0]["prompt"]
    assert "(없음: 첫 구간이다)" in llm_fake["calls"][1]["prompt"]
    summary = ledger.segment_summary(first["id"])
    assert summary["title"] == "버그 수정" and "결정:\n- 방안 A" in summary["body"]
    assert (summary["provider"], summary["model"], summary["format"]) == ("local", "sum-model",
                                                                     ctxsum.FORMAT)
    assert summary["usage"] == {"completion_tokens": 42, "finish_reason": "stop",
                                "prompt_tokens": None, "cached_tokens": None}
    total = ledger.session_summary("s1")
    assert total["revision"] == 1 and total["through_segment"] == first["id"]
    assert total["fields"]["goal"] == "버그를 고친다" and "대기:\n- 배포 확인" in total["body"]

    view = s.session_view("s1")
    assert [g["title"] for g in view["segments"]] == ["버그 수정", ""]
    assert view["summary"]["revision"] == 1
    detail = s.segment_view("s1", first["id"])
    assert detail["summary"]["title"] == "버그 수정" and len(detail["exchanges"]) == 1
    assert s.segment_view("other", first["id"]) is None


def test_the_second_revision_is_written_from_the_first(transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    jev_fake["answers"] = [("close", 0.9)]
    transcript.turn("one", "done one")
    _pass(s, ctxsum_jev_boundary="after")
    transcript.turn("two", "done two")
    out = _pass(s, ctxsum_jev_boundary="after")
    assert [c["by"] for c in out["closed"]] == ["jev"]
    assert ledger.session_summary("s1")["revision"] == 2
    assert [g["status"] for g in ledger.segments("s1")] == ["closed", "closed"]
    last_session_prompt = llm_fake["calls"][-1]["prompt"]
    assert '"goal": "버그를 고친다"' in last_session_prompt
    assert "세션의 목표: 버그를 고친다" in llm_fake["calls"][-2]["prompt"]


def test_an_exchange_judged_as_nothing_is_kept_out_of_the_summary(
        transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    jev_fake["answers"] = [("nothing", 0.95)]
    transcript.turn("ok thanks", "you're welcome")
    out = _pass(s)
    assert out["judgments"][0]["action"] == "nothing"
    seg = ledger.open_segment("s1")
    assert seg["chars"] == 0 and ledger.exchanges(seg["id"])[0]["noise"] == 1
    out = _pass(s, close=True)
    assert [(c["by"], c["status"]) for c in out["closed"]] == [("manual", "empty")]
    assert llm_fake["calls"] == [] and ledger.session_summary("s1") is None


def test_a_low_confidence_close_keeps_collecting(transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    transcript.turn("one", "a")
    _pass(s)
    jev_fake["answers"] = [("close", 0.4)]
    transcript.turn("two", "b")
    out = _pass(s)
    assert out["closed"] == []
    assert out["judgments"][0] == {"judge": "jev", "action": "continue", "choice": "close",
                                   "confidence": 0.4, "reason": None}
    assert ledger.open_segment("s1")["exchange_count"] == 2


def test_without_a_jev_key_the_caps_alone_close_segments(
        transcript, ledger, jev_fake, llm_fake, monkeypatch):
    monkeypatch.delenv("TYPESAFE_API_KEY")
    s = ctxsum.Summarizer(ledger)
    transcript.turn("one", "a")
    out = _pass(s, ctxsum_segment_max_exchanges=2)
    assert out["judgments"] == [{"judge": "fallback", "action": "continue", "choice": None,
                                 "confidence": None, "reason": "no_key"}]
    assert out["closed"] == []
    transcript.turn("two", "b")
    out = _pass(s, ctxsum_segment_max_exchanges=2)
    assert [(c["by"], c["status"]) for c in out["closed"]] == [("exchange_cap", "closed")]
    assert out["summaries"] == {"segments": 1, "revisions": 1}
    assert jev_fake["calls"] == []
    rows = ledger.judgments("s1", 10)
    assert [(r["judge"], r["reason"]) for r in rows if r["judge"] == "cap"] == [
        ("cap", "exchange_cap")]
    assert ledger.session_summary("s1")["ok"] == 1


def test_a_failed_jev_call_falls_back_to_the_caps(transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    jev_fake["raise"] = "HTTP 503"
    transcript.turn("explain " + "x" * 600, "y" * 600)
    out = _pass(s, ctxsum_segment_max_chars=1000)
    assert len(jev_fake["calls"]) == 1
    assert out["judgments"][0]["judge"] == "fallback"
    assert out["judgments"][0]["reason"] == "jev_error: HTTP 503"
    assert [(c["by"], c["status"]) for c in out["closed"]] == [("char_cap", "closed")]
    assert ledger.session_summary("s1")["revision"] == 1


def test_an_unfinished_turn_is_not_filed_until_it_ends(transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    transcript.turn("one", "a")
    transcript.add(_user("two"), _agent("working on it", "Bash"))
    out = _pass(s, turn_ended=False)
    assert out["exchanges"] == 1 and out["judgments"] == []      # mid-turn: no Jev call
    assert ledger.cursor("s1")["next_seq"] == 2
    transcript.add(_agent("done with two"))
    out = _pass(s)
    assert out["exchanges"] == 1 and len(jev_fake["calls"]) == 1
    rows = ledger.exchanges(ledger.open_segment("s1")["id"])
    assert [r["seq_start"] for r in rows] == [0, 2]
    assert "done with two" in rows[1]["digest"] and rows[1]["tools"] == {"Bash": 1}
    # An input with no answer yet is not an exchange, even between turns.
    transcript.add(_user("three"))
    assert _pass(s)["exchanges"] == 0
    assert ledger.cursor("s1")["next_seq"] == 5


def test_a_delivery_is_an_exchange_with_its_family_and_senders(
        transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    transcript.add(_user(_delivery()), _agent("noted"))
    _pass(s)
    [row] = ledger.exchanges(ledger.open_segment("s1")["id"])
    assert (row["opener"], row["family"], row["senders"]) == ("delivery", "mesh", ["s29"])
    assert row["digest"].startswith("[mesh from s29] 착수 확인")


def test_a_harness_without_a_chat_strategy_is_skipped_with_a_reason(ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    out = _pass(s, FakeDef("c1", harness="codex"))
    assert out["skipped"] == "unsupported_harness:codex"
    cursor = ledger.cursor("c1")
    assert cursor["skip_reason"] == "unsupported_harness:codex" and cursor["harness"] == "codex"
    assert ledger.segments("c1") == [] and jev_fake["calls"] == []


def test_a_session_with_no_transcript_is_skipped(ledger, jev_fake, llm_fake, monkeypatch, tmp_path):
    monkeypatch.setattr(tv, "locate_transcript", lambda sdef, **kw: None)
    monkeypatch.setattr(tv.paths, "session_dir", lambda name: tmp_path / "sessions" / name)
    out = _pass(ctxsum.Summarizer(ledger))
    assert out["skipped"] == "no_transcript"


def test_a_new_transcript_file_closes_the_open_segment(transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    transcript.turn("one", "a")
    _pass(s)
    transcript.switch("resumed.jsonl")
    transcript.turn("after the resume", "b")
    out = _pass(s)
    assert out["closed"][0]["by"] == "source_change" and out["exchanges"] == 1
    first, second = ledger.segments("s1")
    assert first["source"] != second["source"] and second["seq_start"] == 0
    assert ledger.cursor("s1")["source"] == str(transcript.path)


def test_the_first_read_starts_at_the_tail_of_a_long_transcript(
        transcript, ledger, jev_fake, llm_fake, monkeypatch):
    monkeypatch.setattr(ctxsum, "BACKFILL_RECORDS", 3)
    for i in range(4):
        transcript.turn(f"ask {i}", f"answer {i}")
    out = _pass(ctxsum.Summarizer(ledger))
    # Records 5..7: the tail of turn 2 (dropped, its opening is not in the
    # read) and turn 3.
    assert out["exchanges"] == 1
    [row] = ledger.exchanges(ledger.open_segment("s1")["id"])
    assert row["seq_start"] == 6 and "ask 3" in row["digest"]


# --------------------------------------------------------------------------- #
# summaries that fail
# --------------------------------------------------------------------------- #
def test_an_unparsable_summary_is_kept_as_a_failure_and_retried(
        transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    transcript.turn("one", "a")
    llm_fake["segment"] = "I cannot answer in JSON."
    out = _pass(s, close=True)
    assert out["summaries"] == {"segments": 0, "revisions": 0, "error": "unparsable"}
    [seg] = ledger.segments("s1")
    assert ledger.segment_summary(seg["id"]) is None and ledger.session_summary("s1") is None
    assert [c["purpose"] for c in llm_fake["calls"]] == ["segment"]

    llm_fake["segment"] = SEGMENT_JSON
    llm_fake["session"] = "{}"
    out = _pass(s, close=True)
    assert out["summaries"] == {"segments": 1, "revisions": 0, "error": "unparsable"}
    assert ledger.segment_summary(seg["id"])["ok"] == 1

    llm_fake["session"] = SESSION_JSON
    out = _pass(s, close=True)
    assert out["summaries"] == {"segments": 0, "revisions": 1}
    assert ledger.session_summary("s1")["revision"] == 2      # the failed row is revision 1
    assert [c["purpose"] for c in llm_fake["calls"]] == [
        "segment", "segment", "session", "session"]


def test_a_backend_error_is_recorded_and_stops_the_fold(transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    transcript.turn("one", "a")
    llm_fake["raise"] = "HTTP 500"
    out = _pass(s, close=True)
    assert out["summaries"]["error"] == "HTTP 500"
    assert ledger.unsummarized("s1") != [] and len(llm_fake["calls"]) == 1


def test_without_an_llm_backend_segments_wait_unsummarized(
        transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    llm_fake["configured"] = False
    transcript.turn("one", "a")
    out = _pass(s, close=True)
    assert out["summaries"] == {"segments": 0, "revisions": 0, "error": "llm_not_configured"}
    assert llm_fake["calls"] == [] and len(ledger.unsummarized("s1")) == 1
    llm_fake["configured"] = True
    out = _pass(s, close=True)
    assert out["summaries"] == {"segments": 1, "revisions": 1}


# --------------------------------------------------------------------------- #
# caps on the clock
# --------------------------------------------------------------------------- #
def test_the_idle_cap_closes_a_segment_only_past_its_minimum_size(
        transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    transcript.turn("one " + "x" * 200, "a")
    _pass(s)

    def sweep(live=True, **overrides):
        return run(s.sweep("s1", live=live, cfg=_cfg(**overrides)))
    assert sweep()["closed"] == []                                  # 300 s not passed
    assert sweep(ctxsum_segment_idle=0)["closed"] == []             # under 3000 chars
    out = sweep(ctxsum_segment_idle=0, ctxsum_segment_idle_min_chars=100)
    assert [(c["by"], c["status"]) for c in out["closed"]] == [("idle_cap", "closed")]
    assert out["summaries"] == {"segments": 1, "revisions": 1}
    assert sweep(ctxsum_segment_idle=0, ctxsum_segment_idle_min_chars=0) == {
        "session": "s1", "closed": []}                              # nothing open


def test_the_age_cap_and_the_session_end_close_whatever_is_open(
        transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    transcript.turn("one", "a")
    _pass(s)
    out = run(s.sweep("s1", live=True, cfg=_cfg(ctxsum_segment_max_age=0)))
    assert out["closed"][0]["by"] == "age_cap"
    transcript.turn("two", "b")
    _pass(s)
    out = run(s.sweep("s1", live=False, cfg=_cfg()))
    assert out["closed"][0]["by"] == "session_end"
    assert [g["closed_by"] for g in ledger.segments("s1")] == ["age_cap", "session_end"]
    assert ledger.session_summary("s1")["revision"] == 2


# --------------------------------------------------------------------------- #
# the clock
# --------------------------------------------------------------------------- #
class _FakeSession:
    def __init__(self, name, status="idle"):
        self.sdef = FakeDef(name)
        self.status_value = status
        self.idle_for = 60.0

    def status(self, threshold=None):
        return self.status_value

    def idle_since(self):
        return self.idle_for if self.status_value == "idle" else None


class _FakeManager:
    def __init__(self, *sessions):
        self.sessions = {s.sdef.name: s for s in sessions}

    def list(self):
        return list(self.sessions.values())

    def get(self, name):
        return self.sessions[name]


def test_the_clock_fires_once_per_settled_busy_to_idle_edge(ledger):
    a, b = _FakeSession("a"), _FakeSession("b", status="busy")
    clock = ctxsum.ContextSummaryClock(_FakeManager(a, b), ctxsum.Summarizer(ledger))
    due, statuses = clock.scan()
    assert due == [] and statuses == {"a": "idle", "b": "busy"}    # a was never seen busy
    b.status_value, b.idle_for = "idle", 1.0
    assert clock.scan()[0] == []                                   # not settled yet
    b.idle_for = 6.0
    assert [s.sdef.name for s in clock.scan()[0]] == ["b"]
    assert clock.scan()[0] == []                                   # once per edge
    b.status_value = "busy"
    clock.scan()
    b.status_value = "idle"
    clock._running.add("b")
    assert clock.scan()[0] == []                                   # a pass is still running
    clock._running.clear()
    assert [s.sdef.name for s in clock.scan()[0]] == ["b"]


def test_a_tick_does_nothing_while_the_feature_is_off(
        home, transcript, ledger, jev_fake, llm_fake):
    sess = _FakeSession("s1", status="busy")
    s = ctxsum.Summarizer(ledger)
    clock = ctxsum.ContextSummaryClock(_FakeManager(sess), s)
    transcript.turn("one", "a")

    async def scenario():
        await clock.tick()
        sess.status_value = "idle"
        await clock.tick()
        await asyncio.gather(*clock._jobs)
    run(scenario())
    assert ledger.cursor("s1") is None and jev_fake["calls"] == []


def test_a_session_summarized_before_the_switch_went_off_is_not_summarized_again_on_return(
        home, transcript, ledger, jev_fake, llm_fake):
    """claunch-64kom: off makes no model call; on again judges only the
    exchanges the cursor has not filed, and a pass after that calls nothing."""
    s = ctxsum.Summarizer(ledger)
    sess = _FakeSession("s1", status="busy")
    clock = ctxsum.ContextSummaryClock(_FakeManager(sess), s)
    transcript.turn("one", "a")
    assert _pass(s)["exchanges"] == 1
    assert len(jev_fake["calls"]) == 1
    cursor = ledger.cursor("s1")["next_seq"]

    store.set_daemon_field("ctxsum", False)
    transcript.turn("two", "b")

    async def while_off():
        await clock.tick()
        sess.status_value = "idle"
        await clock.tick()
        await asyncio.gather(*clock._jobs)
    run(while_off())
    assert len(jev_fake["calls"]) == 1 and llm_fake["calls"] == []
    assert ledger.cursor("s1")["next_seq"] == cursor

    store.set_daemon_field("ctxsum", True)
    assert _pass(s)["exchanges"] == 1                  # "two" only, never "one" again
    assert len(jev_fake["calls"]) == 2
    assert _pass(s)["exchanges"] == 0
    assert len(jev_fake["calls"]) == 2


def test_a_tick_runs_a_pass_at_the_turn_end_and_sweeps_ended_sessions(
        home, transcript, ledger, jev_fake, llm_fake):
    store.set_daemon_field("ctxsum", True)
    store.set_daemon_field("ctxsum_backfill", "tail")
    sess = _FakeSession("s1", status="busy")
    mgr = _FakeManager(sess)
    s = ctxsum.Summarizer(ledger)
    clock = ctxsum.ContextSummaryClock(mgr, s)
    transcript.turn("one", "a")

    async def scenario():
        await clock.tick()                       # busy: the edge is armed
        assert clock._jobs == set()
        sess.status_value = "idle"
        await clock.tick()
        await asyncio.gather(*clock._jobs)
        assert ledger.open_segment("s1")["exchange_count"] == 1
        assert clock._running == set()
        await clock.tick()                       # idle, under the caps: stays open
        await asyncio.gather(*clock._jobs)
        assert ledger.open_segment("s1") is not None
        mgr.sessions.clear()                     # the session is gone
        await clock.tick()
        await asyncio.gather(*clock._jobs)
    run(scenario())
    [seg] = ledger.segments("s1")
    assert (seg["status"], seg["closed_by"]) == ("closed", "session_end")
    assert ledger.session_summary("s1")["revision"] == 1
    assert len(jev_fake["calls"]) == 1


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def test_the_api_reads_settings_and_summaries_and_refreshes_by_hand(
        home, transcript, jev_fake, llm_fake, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    sess = _FakeSession("s1")
    mgr = _FakeManager(sess)

    async def scenario():
        app = web.Application()
        app["manager"] = mgr
        ctxsum.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            body = await (await client.get("/api/ctxsum")).json()
            s = body["settings"]
            assert s["enabled"] is False and s["jev_key_set"] is True
            assert s["jev_key_source"] == "env:TYPESAFE_API_KEY"
            assert s["llm_configured"] is True and s["llm_model"] == "sum-model"
            assert s["segment_idle"] == 300.0 and s["jev_model"] == "jev-latest"
            assert body["sessions"] == [] and "sk-test" not in json.dumps(body)

            resp = await client.put("/api/ctxsum", json={
                "enabled": True, "segment_max_exchanges": 6, "segment_idle": 600,
                "jev_boundary": "both", "summary_length": "short", "jev_model": "jev-1.14.0"})
            s = (await resp.json())["settings"]
            assert resp.status == 200
            assert (s["enabled"], s["segment_max_exchanges"], s["segment_idle"]) == (True, 6, 600.0)
            assert (s["jev_boundary"], s["summary_length"]) == ("both", "short")
            assert (s["jev_model"], s["jev_model_pin"]) == ("jev-1.14.0", "jev-1.14.0")
            cfg = store.daemon_config()
            assert cfg["ctxsum"] is True and cfg["ctxsum_segment_max_exchanges"] == 6
            assert cfg["ctxsum_segment_max_chars"] == 20000          # untouched

            for bad in ({"segment_max_chars": 5}, {"jev_min_confidence": 1.5},
                        {"jev_boundary": "never"}, {"segment_idle": "soon"},
                        {"jev_model": 3}, ["enabled"]):
                resp = await client.put("/api/ctxsum", json=bad)
                assert resp.status == 400, bad
            assert store.daemon_config()["ctxsum_jev_boundary"] == "both"
            resp = await client.put("/api/ctxsum", json={"enabled": False, "jev_model": ""})
            assert (await resp.json())["settings"]["jev_model_pin"] == ""

            # The manual refresh works while the feature is off.
            assert store.daemon_config()["ctxsum"] is False
            transcript.turn("fix the bug", "fixed it")
            resp = await client.post("/api/ctxsum/sessions/s1/refresh")
            body = await resp.json()
            assert resp.status == 200 and body["result"]["exchanges"] == 1
            assert body["summary"] is None and body["segments"][0]["status"] == "open"
            resp = await client.post("/api/ctxsum/sessions/s1/refresh", json={"close": True})
            body = await resp.json()
            assert body["result"]["closed"][0]["by"] == "manual"
            assert body["summary"]["fields"]["state"] == "수정 완료"
            seg = body["segments"][0]
            assert seg["title"] == "버그 수정" and seg["summarized"] is True

            body = await (await client.get("/api/ctxsum/sessions/s1")).json()
            assert body["cursor"]["next_seq"] == 2 and body["summary"]["revision"] == 1
            body = await (await client.get(f"/api/ctxsum/sessions/s1/segments/{seg['id']}")).json()
            assert body["summary"]["title"] == "버그 수정"
            assert body["exchanges"][0]["opener"] == "user"
            assert (await client.get("/api/ctxsum/sessions/s1/segments/999")).status == 404
            assert (await client.get("/api/ctxsum/sessions/s1/segments/x")).status == 400
            body = await (await client.get("/api/ctxsum/sessions/s1/judgments?limit=1")).json()
            assert len(body["judgments"]) == 1
            assert (await client.get("/api/ctxsum/sessions/s1/judgments?limit=x")).status == 400
            body = await (await client.get("/api/ctxsum/sessions/unknown")).json()
            assert body == {"session": "unknown", "cursor": None, "summary": None, "segments": [],
                            "events": [], "unanswered": []}
            assert (await client.post("/api/ctxsum/sessions/unknown/refresh")).status == 404
            body = await (await client.get("/api/ctxsum")).json()
            assert [c["session"] for c in body["sessions"]] == ["s1"]

            # A busy session's last exchange is left for its turn end.
            sess.status_value = "busy"
            transcript.add(_user("next"), _agent("thinking"))
            body = await (await client.post("/api/ctxsum/sessions/s1/refresh")).json()
            assert body["result"]["exchanges"] == 0
        finally:
            await client.close()
            app["ctxsum"].ledger.close()
    run(scenario())


def test_the_daemon_app_installs_the_routes_and_the_clock(home, monkeypatch):
    from claude_launcher.daemon.manager import SessionManager
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)

    async def scenario():
        app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr))
        assert isinstance(app["ctxsum_clock"], ctxsum.ContextSummaryClock)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            assert (await client.get("/api/ctxsum")).status == 401
            resp = await client.get("/api/ctxsum", headers=BEARER)
            assert (await resp.json())["settings"]["enabled"] is False
        finally:
            await client.close()
    run(scenario())


# --------------------------------------------------------------------------- #
# metering
# --------------------------------------------------------------------------- #
def test_call_llm_meters_under_the_feature_it_is_given(home):
    async def scenario():
        async def chat(request):
            return web.json_response({
                "choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 2}})
        app = web.Application()
        app.router.add_post("/v1/chat/completions", chat)
        server = TestServer(app)
        await server.start_server()
        cfg = {"endpoint": str(server.make_url("/v1/chat/completions")), "model": "bm",
               "api_key": "k", "max_tokens": 64, "params": {}, "provider": ""}
        try:
            await briefing.call_llm(cfg, "p", session="s7", purpose="segment", feature="ctxsum")
            await briefing.call_llm(cfg, "p", session="s7", purpose="card")
        finally:
            await server.close()
    run(scenario())
    now = time.time()
    lines = llm_usage.load(now - 3600, now + 60)
    assert [(e["feature"], e["purpose"]) for e in lines] == [
        ("ctxsum", "segment"), ("briefing", "card")]


# --------------------------------------------------------------------------- #
# what the feature may spend (claunch-5cijd.4): scope, Jev openers, the budget
# --------------------------------------------------------------------------- #
def _thread_delivery(text="배포 일정을 바꾸자"):
    return (_session.delivery_stamp() + "\n[claunch thread th-1 · 배포] The user wrote:\n"
            f'"{text}"')


def test_the_ledger_counts_spend_inside_the_window_and_by_kind(ledger):
    now = 1_000_000.0
    ledger.add_spend("jev_segment", 100, now=now - 90000, session="old")   # outside 24h
    ledger.add_spend("jev_segment", 30, now=now - 10, session="s1")
    ledger.add_spend("segment", 70, now=now - 5, session="s1", estimated=True)
    used = ledger.spend_since(now - ctxsum_store.BUDGET_WINDOW)
    assert (used["tokens"], used["calls"]) == (100, 2)
    assert used["by_kind"]["segment"] == {"calls": 1, "tokens": 70, "estimated_calls": 1}

    def state(**cfg):
        b = ledger.budget(cfg, now)
        return b["limit_tokens"], b["jev_limit_tokens"], b["jev_exceeded"], b["exceeded"]
    assert state() == (5_000_000, 4_000_000, False, False)               # the defaults
    assert state(ctxsum_budget_tokens=120) == (120, 96, True, False)     # Jev stops first
    assert state(ctxsum_budget_tokens=100) == (100, 80, True, True)
    assert state(ctxsum_budget_tokens=0) == (0, 0, False, False)         # no limit
    assert state(ctxsum_budget_tokens=120, ctxsum_budget_jev_share=1) == (120, 120, False, False)
    assert state(ctxsum_budget_tokens="lots", ctxsum_budget_jev_share=7)[:2] == (
        5_000_000, 5_000_000)
    # Rows past the keep time go when the next one is filed.
    ledger.add_spend("bundle", 1, now=now + ctxsum_store.SPEND_KEEP)
    assert ledger.spend_since(0)["calls"] == 1


def test_tokens_are_the_reported_usage_or_an_estimate_from_the_prompt():
    assert ctxsum_store.tokens_of({"prompt_tokens": 11, "completion_tokens": 2}) == (13, False)
    assert ctxsum_store.tokens_of({"input_tokens": 7}) == (7, False)
    assert ctxsum_store.tokens_of(None, prompt_chars=300, completion_tokens=42) == (142, True)
    assert ctxsum_store.tokens_of({}, prompt_chars=2) == (0, True)


def test_an_answered_call_is_filed_as_spend(transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    transcript.turn("fix the bug", "fixed")
    _pass(s, close=True)
    used = ledger.spend_since(0)["by_kind"]
    assert used["jev_segment"] == {"calls": 1, "tokens": 7, "estimated_calls": 0}
    # The fake backend reports no usage: the prompt's length stands in.
    assert used["segment"]["calls"] == 1 and used["segment"]["estimated_calls"] == 1
    assert used["segment"]["tokens"] == len(llm_fake["calls"][0]["prompt"]) // 3 + 42
    assert used["session"]["calls"] == 1


def test_a_reported_usage_is_what_a_summary_call_costs(
        transcript, ledger, jev_fake, llm_fake, monkeypatch):
    async def call_llm(cfg, prompt, **kw):
        return briefing.LlmAnswer(llm_fake[kw["purpose"]], "stop", 42,
                                  {"prompt_tokens": 900, "completion_tokens": 42})
    monkeypatch.setattr(briefing, "call_llm", call_llm)
    s = ctxsum.Summarizer(ledger)
    transcript.turn("fix the bug", "fixed")
    _pass(s, close=True)
    assert ledger.spend_since(0)["by_kind"]["segment"] == {
        "calls": 1, "tokens": 942, "estimated_calls": 0}


def test_summary_calls_get_their_own_time_limit(transcript, ledger, jev_fake, llm_fake):
    """Both summary calls of a pass carry ``ctxsum_llm_timeout``, not the
    briefing's 60 s (claunch-5cijd.6)."""
    assert store.DAEMON_DEFAULTS["ctxsum_llm_timeout"] == 180.0 > briefing.LLM_TIMEOUT
    s = ctxsum.Summarizer(ledger)
    transcript.turn("fix the bug", "fixed")
    _pass(s, close=True)
    assert [(c["purpose"], c["timeout"]) for c in llm_fake["calls"]] == [
        ("segment", 180.0), ("session", 180.0)]
    llm_fake["calls"].clear()
    transcript.turn("and the other one", "fixed too")
    _pass(s, close=True, ctxsum_llm_timeout=300)
    assert [c["timeout"] for c in llm_fake["calls"]] == [300.0, 300.0]
    # An unreadable value falls back to the default; a readable one is held to the range.
    limit = ctxsum_store.llm_timeout
    assert [limit({"ctxsum_llm_timeout": v}) for v in (None, "soon", float("nan"))] == [180.0] * 3
    assert [limit({"ctxsum_llm_timeout": v}) for v in (0, 1, "45", 99999)] == [
        10.0, 10.0, 45.0, 1800.0]


def test_a_timed_out_summary_is_filed_with_its_cause(
        transcript, ledger, jev_fake, llm_fake):
    llm_fake["raise"] = "llm call timed out after 180s"
    s = ctxsum.Summarizer(ledger)
    transcript.turn("fix the bug", "fixed")
    out = _pass(s, close=True)
    assert out["summaries"]["error"] == "llm call timed out after 180s"
    assert ledger.unsummarized("s1") != []


def test_past_jevs_share_of_the_budget_the_caps_alone_close_segments(
        transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    ledger.add_spend("jev_segment", 8500, now=time.time())
    transcript.turn("one", "a")
    out = _pass(s, ctxsum_budget_tokens=10_000, ctxsum_segment_max_exchanges=2)
    assert out["judgments"] == [{"judge": "fallback", "action": "continue", "choice": None,
                                 "confidence": None, "reason": "budget"}]
    transcript.turn("two", "b")
    out = _pass(s, ctxsum_budget_tokens=10_000, ctxsum_segment_max_exchanges=2)
    assert jev_fake["calls"] == []
    assert [(c["by"], c["status"]) for c in out["closed"]] == [("exchange_cap", "closed")]
    # 8500 of 10000: Jev is over its 8000, the summaries still have room.
    assert out["summaries"] == {"segments": 1, "revisions": 1}
    # Without a limit the same spend stops nothing.
    transcript.turn("three", "c")
    _pass(s, ctxsum_budget_tokens=0)
    assert len(jev_fake["calls"]) == 1


def test_over_the_budget_summaries_wait_and_file_no_failure(
        transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    ledger.add_spend("segment", 100, now=time.time())
    transcript.turn("one", "a")
    out = _pass(s, close=True, ctxsum_budget_tokens=100)
    assert out["closed"][0]["by"] == "manual"                 # the manual pass obeys it too
    assert out["summaries"] == {"segments": 0, "revisions": 0, "error": "budget_exceeded"}
    assert llm_fake["calls"] == [] and jev_fake["calls"] == []
    [segment] = ledger.unsummarized("s1")
    with sqlite3.connect(ledger.path) as db:
        assert db.execute("SELECT COUNT(*) FROM segment_summaries").fetchone()[0] == 0
    assert list(ledger.states(ctxsum_store.DEFERRED_PREFIX)) == ["s1"]

    # Room again: the catch-up writes both summaries and clears the mark.
    out = run(s.catch_up("s1", _cfg(ctxsum_budget_tokens=10_000)))
    assert out["summaries"] == {"segments": 1, "revisions": 1}
    assert ledger.states(ctxsum_store.DEFERRED_PREFIX) == {}
    assert ledger.segment_summary(segment["id"])["ok"] == 1


def test_the_budget_can_run_out_between_the_two_summary_calls(
        transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    transcript.turn("one", "a")
    # The segment summary's own estimated cost carries the total past 60.
    out = _pass(s, close=True, ctxsum_budget_tokens=60)
    assert out["summaries"] == {"segments": 1, "revisions": 0, "error": "budget_exceeded"}
    assert [c["purpose"] for c in llm_fake["calls"]] == ["segment"]
    assert ledger.session_summary("s1") is None and len(ledger.unfolded("s1")) == 1
    run(s.catch_up("s1", _cfg(ctxsum_budget_tokens=0)))
    assert ledger.session_summary("s1")["revision"] == 1


def test_a_failure_other_than_the_budget_clears_the_deferred_mark(
        transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    ledger.add_spend("segment", 100, now=time.time())
    transcript.turn("one", "a")
    _pass(s, close=True, ctxsum_budget_tokens=100)
    llm_fake["raise"] = "HTTP 500"
    out = run(s.catch_up("s1", _cfg(ctxsum_budget_tokens=0)))
    assert out["summaries"]["error"].startswith("HTTP 500")
    assert ledger.states(ctxsum_store.DEFERRED_PREFIX) == {}     # not retried every minute


def test_the_clock_catches_up_deferred_summaries_once_the_budget_has_room(
        home, transcript, ledger, jev_fake, llm_fake):
    store.set_daemon_field("ctxsum", True)
    store.set_daemon_field("ctxsum_budget_tokens", 100)
    s = ctxsum.Summarizer(ledger)
    clock = ctxsum.ContextSummaryClock(_FakeManager(), s)
    ledger.add_spend("segment", 100, now=time.time())
    transcript.turn("one", "a")
    _pass(s, close=True, ctxsum_budget_tokens=100)

    async def scenario():
        await clock.tick()                                   # still over: nothing starts
        await asyncio.gather(*clock._jobs)
        assert ledger.session_summary("s1") is None
        await clock.tick()                                   # and not looked at again yet
        store.set_daemon_field("ctxsum_budget_tokens", 100_000)
        await clock.tick()
        assert clock._jobs == set()
        clock._deferred_at = float("-inf")                   # DEFERRED_POLL later
        await clock.tick()
        await asyncio.gather(*clock._jobs)
    run(scenario())
    assert ledger.session_summary("s1")["revision"] == 1
    assert ledger.states(ctxsum_store.DEFERRED_PREFIX) == {}


def test_jev_is_asked_only_about_exchanges_a_person_opened(
        transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    transcript.add(_user(_delivery()), _agent("noted"))
    out = _pass(s)
    assert out["judgments"] == [{"judge": "rule", "action": "continue", "choice": None,
                                 "confidence": None, "reason": "machine_opener"}]
    assert jev_fake["calls"] == []
    [row] = ledger.exchanges(ledger.open_segment("s1")["id"])
    assert row["noise"] == 0                                  # kept in the summary input
    transcript.add(_user(_thread_delivery()), _agent("일정을 옮겼다"))
    out = _pass(s)
    assert out["judgments"][0]["judge"] == "jev" and len(jev_fake["calls"]) == 1
    assert ledger.exchanges(ledger.open_segment("s1")["id"])[1]["family"] == "thread"
    transcript.turn("typed by a person", "answer")
    _pass(s)
    assert len(jev_fake["calls"]) == 2
    # user: typed input only. all: the behaviour before this setting.
    transcript.add(_user(_thread_delivery("다음")), _agent("ok"))
    assert _pass(s, ctxsum_jev_openers="user")["judgments"][0]["reason"] == "machine_opener"
    transcript.add(_user(_delivery()), _agent("noted again"))
    assert _pass(s, ctxsum_jev_openers="all")["judgments"][0]["judge"] == "jev"
    assert len(jev_fake["calls"]) == 3
    assert ledger.spend_since(0)["by_kind"]["jev_segment"]["calls"] == 3


def test_the_opener_rule_reads_every_family_of_a_merged_opening():
    def wanted(openers, **exchange):
        return ctxsum.jev_wanted(exchange, openers)
    assert wanted("person", opener="delivery", family="mesh", families=["mesh", "plan"])
    assert not wanted("person", opener="delivery", family="mesh", families=["mesh", "cflow"])
    assert not wanted("person", opener="delivery", family="task", families=[])   # a parent's task
    assert not wanted("person", opener="harness", family="")
    assert wanted("user", opener="user") and not wanted("user", opener="delivery", family="qa")
    assert wanted("all", opener="harness")
    assert ctxsum.policy({"ctxsum_jev_openers": "everyone"})["jev_openers"] == "person"
    built = ctxsum.build_exchanges([
        {"seq": 0, "last_seq": 0, "role": "system", "blocks": [{"type": "text", "text": "a"}],
         "origin": {"source": "claunch", "family": "mesh"}},
        {"seq": 1, "last_seq": 1, "role": "system", "blocks": [{"type": "text", "text": "b"}],
         "origin": {"source": "claunch", "family": "qa"}},
        {"seq": 2, "last_seq": 2, "role": "assistant", "blocks": [{"type": "text", "text": "c"}]},
    ])
    assert (built[0]["family"], built[0]["families"]) == ("mesh", ["mesh", "qa"])
    assert ctxsum.jev_wanted(ctxsum.digest_of(built[0], 4000), "person")


def test_a_session_outside_the_listed_scope_is_not_read(transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    transcript.turn("one", "a")
    out = _pass(s, ctxsum_scope="listed", ctxsum_scope_sessions=["other"])
    assert out == {"session": "s1", "exchanges": 0, "closed": [], "judgments": [],
                   "skipped": "out_of_scope:not_listed"}
    cursor = ledger.cursor("s1")
    assert (cursor["skip_reason"], cursor["source"]) == ("out_of_scope:not_listed", "")
    assert ledger.segments("s1") == [] and jev_fake["calls"] == []
    # Named (a list, or the "a,b" string `daemon config set` writes): read from the start.
    out = _pass(s, ctxsum_scope="listed", ctxsum_scope_sessions="other, s1")
    assert out["exchanges"] == 1 and ledger.cursor("s1")["skip_reason"] == ""
    assert ctxsum.policy({"ctxsum_scope": "mine"})["scope"] == "all"
    assert ctxsum.policy({"ctxsum_scope_sessions": 3})["scope_sessions"] == []


def test_a_session_comes_into_the_user_scope_with_its_first_typed_input(
        transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    sdef = FakeDef(parent="lead")
    transcript.add(_user(_delivery()), _agent("noted"))
    out = _pass(s, sdef, ctxsum_scope="user_origin")
    assert out["skipped"] == "out_of_scope:no_user_exchange"
    assert ledger.segments("s1") == [] and ledger.cursor("s1")["source"] == ""
    scan = ledger.state(ctxsum_store.SCOPE_SCAN_PREFIX + "s1")
    assert scan["seq"] == 2
    # Only what is new is scanned the next time.
    read = []
    real = ctxsum.read_messages

    def spy(name, sdef, start, since=None):
        read.append(start)
        return real(name, sdef, start, since)
    ctxsum.read_messages = spy
    try:
        transcript.add(_user(_delivery()), _agent("noted again"))
        assert _pass(s, sdef, ctxsum_scope="user_origin")["skipped"]
        assert read == [2]
        transcript.turn("a person typed this", "answer")
        out = _pass(s, sdef, ctxsum_scope="user_origin")
    finally:
        ctxsum.read_messages = real
    # In scope: the first real read starts where a fresh one does, so the
    # deliveries before the typed input are on file too.
    assert out["exchanges"] == 3 and "skipped" not in out
    assert ledger.state(ctxsum_store.SCOPE_SCAN_PREFIX + "s1") is None
    assert [r["opener"] for r in ledger.exchanges(ledger.open_segment("s1")["id"])] == [
        "delivery", "delivery", "user"]
    # And it stays in scope: a machine delivery is filed from now on.
    transcript.add(_user(_delivery()), _agent("third"))
    assert _pass(s, sdef, ctxsum_scope="user_origin")["exchanges"] == 1


def test_a_task_a_person_gave_puts_the_session_in_the_user_scope(
        transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    task = "결제 모듈의 환불 경로를 고친다"
    transcript.add(_user(_opening(task)), _agent("시작한다"))
    assert _pass(s, FakeDef("child", task=task, parent="lead"),
                 ctxsum_scope="user_origin")["skipped"] == "out_of_scope:no_user_exchange"
    out = _pass(s, FakeDef(task=task), ctxsum_scope="user_origin")   # no parent: the user's
    assert out["exchanges"] == 1 and len(jev_fake["calls"]) == 1


def test_the_manual_refresh_ignores_the_scope(transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    transcript.add(_user(_delivery()), _agent("noted"))
    cfg = _cfg(ctxsum_scope="listed")
    out = run(s.process("s1", FakeDef(), turn_ended=True, cfg=cfg, scoped=False))
    assert out["exchanges"] == 1
    # What is already open is still closed by the clock's sweep.
    out = run(s.sweep("s1", live=False, cfg=cfg))
    assert out["closed"][0]["by"] == "session_end"


def test_the_api_reads_and_writes_the_spend_settings(home, transcript, jev_fake, llm_fake,
                                                     monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    mgr = _FakeManager(_FakeSession("s1"))

    async def scenario():
        app = web.Application()
        app["manager"] = mgr
        ctxsum.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            body = await (await client.get("/api/ctxsum")).json()
            s = body["settings"]
            assert (s["scope"], s["scope_sessions"], s["jev_openers"]) == ("all", [], "person")
            assert (s["budget_tokens"], s["budget_jev_share"]) == (5_000_000, 0.8)
            assert body["budget"] == {
                "limit_tokens": 5_000_000, "jev_limit_tokens": 4_000_000, "jev_share": 0.8,
                "window": 86400.0, "used_tokens": 0, "calls": 0, "by_kind": {},
                "exceeded": False, "jev_exceeded": False,
                "cache": {"calls": 0, "reported_calls": 0, "prompt_tokens": None,
                          "cached_tokens": None, "hit_ratio": None, "by_kind": {}}}
            resp = await client.put("/api/ctxsum", json={
                "scope": "listed", "scope_sessions": ["s2", " s1 ", "s2", ""],
                "jev_openers": "user", "budget_tokens": 5, "budget_jev_share": 1,
                "llm_timeout": 240})
            s = (await resp.json())["settings"]
            assert resp.status == 200
            assert (s["scope"], s["scope_sessions"], s["jev_openers"]) == (
                "listed", ["s1", "s2"], "user")
            assert (s["budget_tokens"], s["budget_jev_share"]) == (5, 1.0)
            assert s["llm_timeout"] == 240.0
            assert store.daemon_config()["ctxsum_llm_timeout"] == 240.0
            assert store.daemon_config()["ctxsum_scope_sessions"] == ["s1", "s2"]
            for bad in ({"scope": "mine"}, {"jev_openers": "nobody"}, {"budget_tokens": -1},
                        {"budget_jev_share": 2}, {"scope_sessions": "s1"},
                        {"llm_timeout": 5}, {"llm_timeout": 3600}, {"llm_timeout": "x"},
                        {"scope_sessions": [1]}):
                assert (await client.put("/api/ctxsum", json=bad)).status == 400, bad

            # s3 is not listed: the manual refresh reads it all the same, and
            # the 5-token budget, spent by the Jev call, holds its summaries back.
            mgr.sessions["s3"] = _FakeSession("s3")
            transcript.turn("fix the bug", "fixed it")
            resp = await client.post("/api/ctxsum/sessions/s3/refresh", json={"close": True})
            body = await resp.json()
            assert body["result"]["exchanges"] == 1
            assert body["result"]["judgments"][0]["judge"] == "jev"
            assert body["result"]["summaries"]["error"] == "budget_exceeded"
            body = await (await client.get("/api/ctxsum")).json()
            assert body["budget"]["exceeded"] is True and body["budget"]["used_tokens"] == 7
            assert body["budget"]["by_kind"]["jev_segment"]["calls"] == 1
        finally:
            await client.close()
            app["ctxsum"].ledger.close()
    run(scenario())


# --------------------------------------------------------------------------- #
# claunch-5cijd.8: cache-friendly requests, the summary preset, first reads,
# the settings PUT
# --------------------------------------------------------------------------- #
def _stamped(kind, content, at):
    return _rec(kind, content, timestamp=time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)))


def test_every_summary_call_opens_with_the_same_instructions(
        transcript, ledger, jev_fake, llm_fake):
    """The fixed part goes first and alone in the system message, so two
    calls of one purpose share a byte-identical prefix whatever they
    summarize: the provider's prompt cache can serve it."""
    s = ctxsum.Summarizer(ledger)
    transcript.turn("fix the bug", "fixed")
    _pass(s, close=True)
    transcript.turn("now write the docs", "written")
    _pass(s, close=True)
    calls = llm_fake["calls"]
    segments = [c for c in calls if c["purpose"] == "segment"]
    sessions = [c for c in calls if c["purpose"] == "session"]
    assert len(segments) == 2 and len(sessions) == 2
    assert segments[0]["system"] == segments[1]["system"]
    assert sessions[0]["system"] == sessions[1]["system"]
    assert segments[0]["content"] != segments[1]["content"]
    for call in calls:
        assert "fix the bug" not in call["system"] and "docs" not in call["system"]
    # the session call puts what changes least (the summary so far) before
    # the new segment
    second = sessions[1]["content"]
    assert second.index("버그를 고친다") < second.index("버그 수정")


def test_the_instructions_depend_only_on_the_length():
    a = ctxsum.segment_parts(["x"], "goal a", "default")[0]
    b = ctxsum.segment_parts(["y", "z"], "", "default", ["qa-1 [qa, user] q"])[0]
    assert a == b != ctxsum.segment_parts(["x"], "", "short")[0]
    seg = {"title": "t", "summary": "s", "decisions": [], "open": []}
    assert ctxsum.session_parts(None, seg, "default")[0] == ctxsum.session_parts(
        {"goal": "g", "state": "x", "progress": [], "open": []},
        {**seg, "title": "u"}, "default")[0]


@pytest.mark.parametrize("usage, expected", [
    ({"input_tokens": 10, "cache_read_input_tokens": 80,
      "cache_creation_input_tokens": 5, "output_tokens": 3}, (95, 80)),
    ({"prompt_tokens": 100, "completion_tokens": 4,
      "prompt_tokens_details": {"cached_tokens": 64}}, (100, 64)),
    ({"prompt_tokens": 100, "prompt_cache_hit_tokens": 32,
      "prompt_cache_miss_tokens": 68}, (100, 32)),
    ({"prompt_tokens": 100, "completion_tokens": 4}, (100, None)),
    (None, (None, None)),
    ({}, (None, None)),
])
def test_the_cached_part_is_read_from_each_provider_shape(usage, expected):
    assert ctxsum_store.cache_of(usage) == expected


def test_the_hit_ratio_counts_only_calls_that_reported_both(ledger):
    assert ledger.cache_since(0)["hit_ratio"] is None
    ledger.add_spend("segment", 10, now=1.0, estimated=True)
    assert ledger.cache_since(0)["hit_ratio"] is None              # unknown, not 0
    ledger.add_spend("segment", 104, now=2.0, usage={
        "prompt_tokens": 100, "completion_tokens": 4,
        "prompt_tokens_details": {"cached_tokens": 0}})
    assert ledger.cache_since(0)["hit_ratio"] == 0.0               # known: no hit
    ledger.add_spend("session", 304, now=3.0, usage={
        "prompt_tokens": 300, "completion_tokens": 4,
        "prompt_tokens_details": {"cached_tokens": 200}})
    cache = ledger.cache_since(0)
    assert (cache["calls"], cache["reported_calls"]) == (3, 2)
    assert (cache["prompt_tokens"], cache["cached_tokens"]) == (400, 200)
    assert cache["hit_ratio"] == 0.5
    assert cache["by_kind"]["session"]["hit_ratio"] == pytest.approx(2 / 3)
    assert ledger.cache_since(2.5)["reported_calls"] == 1


def test_a_version_4_ledger_gains_the_cache_columns(tmp_path):
    path = tmp_path / "old.sqlite"
    ctxsum_store.Ledger(path).close()
    db = sqlite3.connect(path)
    db.execute("ALTER TABLE spend DROP COLUMN cached_tokens")
    db.execute("ALTER TABLE spend DROP COLUMN prompt_tokens")
    db.execute("INSERT INTO spend (at, kind, tokens) VALUES (1.0, 'segment', 50)")
    db.execute("PRAGMA user_version = 4")
    db.commit()
    db.close()
    led = ctxsum_store.Ledger(path)
    try:
        led.add_spend("segment", 104, now=2.0, usage={
            "prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 40}})
        cache = led.cache_since(0)
        assert (cache["calls"], cache["reported_calls"], cache["hit_ratio"]) == (2, 1, 0.4)
        assert led.spend_since(0)["tokens"] == 154
    finally:
        led.close()
    db = sqlite3.connect(path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == ctxsum_store.SCHEMA_VERSION
    db.close()


def test_the_summary_calls_use_their_own_preset_or_the_briefing_one(home, monkeypatch):
    store.update(lambda doc: doc.update({"llm": {"preset": "brief", "presets": [
        {"id": "brief", "endpoint": "https://brief.example/v1/chat/completions",
         "model": "brief-model", "api_key": "sk-b"},
        {"id": "sum", "endpoint": "https://sum.example/v1/chat/completions",
         "model": "sum-model", "api_key": "sk-s"}]}}))
    assert ctxsum.llm_for(_cfg())["model"] == "brief-model"
    assert ctxsum.llm_for(_cfg(ctxsum_llm_preset="sum"))["model"] == "sum-model"
    # a preset that was deleted falls back to what the briefing uses
    assert ctxsum.llm_for(_cfg(ctxsum_llm_preset="gone"))["model"] == "brief-model"
    store.set_daemon_field("ctxsum_llm_preset", "gone")
    view = ctxsum.settings_view()
    assert view["llm_preset"] == "gone" and view["llm_preset_missing"] is True
    assert [p["id"] for p in view["llm_presets"]] == ["brief", "sum"]
    assert all("api_key" not in p for p in view["llm_presets"])


def test_by_default_a_first_read_takes_only_what_came_after_the_switch(
        transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    now = time.time()
    ledger.set_state(ctxsum.ENABLED_AT_KEY, now - 60, now)
    transcript.add(_stamped("user", "old work", now - 3600),
                   _stamped("assistant", [{"type": "text", "text": "done"}], now - 3590))
    transcript.add(_stamped("user", "new work", now - 30),
                   _stamped("assistant", [{"type": "text", "text": "on it"}], now - 20))
    out = _pass(s, close=True, ctxsum_backfill="none")
    assert out["exchanges"] == 1
    segment = llm_fake["calls"][0]["content"]
    assert "new work" in segment and "old work" not in segment


def test_a_first_read_without_a_recorded_switch_starts_at_the_end(
        transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    transcript.turn("written before", "yes")
    out = _pass(s, ctxsum_backfill="none")
    assert out["exchanges"] == 0
    assert ledger.state(ctxsum.ENABLED_AT_KEY) is not None
    assert ledger.cursor("s1")["next_seq"] == 2
    # the tail keeps the old first read for whoever asks for it
    s2 = ctxsum.Summarizer(ctxsum_store.Ledger(ledger.path.parent / "other.sqlite"))
    try:
        assert _pass(s2, ctxsum_backfill="tail")["exchanges"] == 1
    finally:
        s2.ledger.close()


def test_a_switch_off_outside_the_put_still_gives_the_next_switch_on_a_fresh_time(
        home, transcript, ledger, jev_fake, llm_fake):
    s = ctxsum.Summarizer(ledger)
    clock = ctxsum.ContextSummaryClock(_FakeManager(), s)
    now = time.time()
    store.set_daemon_field("ctxsum", True)                   # the CLI, not PUT
    ledger.set_state(ctxsum.ENABLED_AT_KEY, now - 3600, now - 3600)
    store.set_daemon_field("ctxsum", False)
    run(clock.tick())
    assert ledger.state(ctxsum.ENABLED_AT_KEY) is None
    # a session that started while it was off, then the CLI turns it on again
    transcript.add(_stamped("user", "while off", now - 1800),
                   _stamped("assistant", [{"type": "text", "text": "ok"}], now - 1790))
    store.set_daemon_field("ctxsum", True)
    run(clock.tick())
    out = _pass(s, close=True, ctxsum_backfill="none")
    assert out["exchanges"] == 0 and llm_fake["calls"] == []
    # the clock's own ``time.time()``, which may read up to one host step back
    # earlier than ``now`` (claunch-gkdp7); an hour-old stamp is still refused
    assert ledger.state(ctxsum.ENABLED_AT_KEY) >= now - _wallclock.BACKSTEP_S


def test_the_put_validates_in_korean_and_tracks_the_switch(home, transcript, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    store.update(lambda doc: doc.update({"llm": {"presets": [
        {"id": "sum", "endpoint": "https://sum.example/v1/chat/completions",
         "model": "sum-model", "api_key": "sk-s"}]}}))
    mgr = _FakeManager(_FakeSession("s1"), _FakeSession("s2"))

    async def scenario():
        app = web.Application()
        app["manager"] = mgr
        ctxsum.install(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            body = await (await client.get("/api/ctxsum")).json()
            assert body["targets"] == {"scope": "all", "live": 2, "pending": 0, "sessions": 2}
            assert body["settings"]["enabled_at"] is None
            resp = await client.put("/api/ctxsum", json={"enabled": True, "llm_preset": "sum",
                                                         "backfill": "tail"})
            assert resp.status == 200
            s = (await resp.json())["settings"]
            assert (s["enabled"], s["llm_preset"], s["backfill"]) == (True, "sum", "tail")
            body = await (await client.get("/api/ctxsum")).json()
            first_on = body["settings"]["enabled_at"]
            assert first_on is not None
            # a second "on" while it is on (a double click, a second window)
            # starts nothing over: the time the first read counts from stays
            resp = await client.put("/api/ctxsum", json={"enabled": True})
            assert resp.status == 200
            body = await (await client.get("/api/ctxsum")).json()
            assert body["settings"]["enabled_at"] == first_on
            # one refused field writes nothing, and says why in Korean
            before = store.daemon_config()
            for bad in ({"llm_preset": "nope"}, {"backfill": "all"}, {"enabled": "yes"},
                        {"budget_tokens": float("nan")}, {"scope": "listed", "llm_timeout": 1}):
                resp = await client.put("/api/ctxsum", json=bad)
                assert resp.status == 400, bad
                error = (await resp.json())["error"]
                assert any("가" <= ch <= "힣" for ch in error), error
            assert store.daemon_config() == before
            resp = await client.put("/api/ctxsum", json={"enabled": False})
            body = await (await client.get("/api/ctxsum")).json()
            assert body["settings"]["enabled_at"] is None
        finally:
            await client.close()
    run(scenario())


@pytest.mark.parametrize("provider, endpoint, model, expected", [
    ("opengateway", "https://apis.opengateway.ai/v1/chat/completions", "deepseek/x", "measured"),
    ("anthropic", "https://api.anthropic.com/v1/messages", "claude-x", "no_marker"),
    ("", "https://gw.example/v1/chat/completions", "claude-sonnet-5-5", "no_marker"),
    ("ds", "https://api.deepseek.com/v1/chat/completions", "deepseek-chat", "unknown"),
    ("", "https://apis.opengateway.ai/v1/chat/completions", "deepseek/x", "measured"),
    ("", "", "", "unknown"),
])
def test_each_backend_is_shown_with_its_cache_state(provider, endpoint, model, expected):
    assert ctxsum.cache_state(provider, endpoint, model) == expected
