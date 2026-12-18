"""The context reading the dashboard shows for each session.

``daemon/ctxsize.py`` reads Claude transcripts and Codex rollouts. The tests
cover selecting the correct request, excluding cumulative Codex usage and
Claude sidechains, caching unchanged files, and preserving missing readings as
missing values. Codex supplies a model context window; Claude can supply an
auto-compact threshold and has no recorded hard limit.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sys
import time

import pytest

from claude_launcher import harnesses, profile as profile_mod, transcripts
from claude_launcher.daemon import ctxsize
from claude_launcher.daemon.harness import SessionDef

CID = "cafe0000-0000-0000-0000-0000000000ff"


@pytest.fixture(autouse=True)
def _fresh_cache():
    ctxsize.forget()
    yield
    ctxsize.forget()


def turn(*, read=0, write=0, fresh=0, out=0, model="claude-opus-5",
         at="2026-08-20T12:00:00.000Z", side=False) -> str:
    """One assistant entry, shaped the way claude writes them."""
    return json.dumps({
        "type": "assistant",
        "isSidechain": side,
        "timestamp": at,
        "message": {
            "role": "assistant",
            "model": model,
            "usage": {
                "input_tokens": fresh,
                "cache_read_input_tokens": read,
                "cache_creation_input_tokens": write,
                "output_tokens": out,
            },
        },
    })


def codex_context(model="gpt-5.6-sol", at="2026-08-27T08:27:13.265Z",
                  effort=None) -> str:
    """One Codex turn context, which precedes that turn's token events.

    ``effort`` is what codex records inside the turn's collaboration-mode
    settings. It is usually a value, not ``null``: measured 2026-10-21 over
    the rollouts the daemon reads (``profiles/*/codex/**/rollout-*.jsonl``),
    133 of 137 files carry one (medium 1167, high 287, ``null`` 99 turn
    contexts). Both shapes are exercised below.
    """
    return json.dumps(
        {
            "timestamp": at,
            "type": "turn_context",
            "payload": {
                "turn_id": "turn-1",
                "model": model,
                "collaboration_mode": {
                    "mode": "default",
                    "settings": {"model": model, "reasoning_effort": effort},
                },
            },
        }
    )


def api_request(effort=None, at="2026-08-20T11:00:00.000Z") -> str:
    """One Claude ``api-request`` entry: the request a turn ran at."""
    return json.dumps({
        "type": "api-request",
        "timestamp": at,
        "params": {"model": "claude-opus-5", "output_config": {"effort": effort}},
    })


def thinking_level(level, at="2026-09-11T12:46:00.000Z") -> str:
    """One pi header entry recording the session's thinking level."""
    return json.dumps({"type": "thinking_level_change", "thinkingLevel": level,
                       "timestamp": at})


def codex_count(
    *,
    input_tokens=187_281,
    cached=186_112,
    cache_write=0,
    out=59,
    cumulative=7_283_309,
    window=258_400,
    at="2026-08-27T08:27:18.504Z",
) -> str:
    """One Codex rollout token event in the installed CLI's wire shape."""
    return json.dumps(
        {
            "timestamp": at,
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": cumulative,
                        "cached_input_tokens": max(0, cumulative - 10_000),
                        "cache_write_input_tokens": 0,
                        "output_tokens": 6_339,
                        "reasoning_output_tokens": 1_142,
                        "total_tokens": cumulative + 6_339,
                    },
                    "last_token_usage": {
                        "input_tokens": input_tokens,
                        "cached_input_tokens": cached,
                        "cache_write_input_tokens": cache_write,
                        "output_tokens": out,
                        "reasoning_output_tokens": 13,
                        "total_tokens": input_tokens + out,
                    },
                    "model_context_window": window,
                },
                "rate_limits": None,
            },
        }
    )


def pi_turn(*, fresh=0, read=0, write=0, out=0, model="deepseek-flash",
            at="2026-09-11T12:47:00.291Z", role="assistant", usage=True) -> str:
    """One pi session ``message`` entry, in the shape pi 0.73 writes (measured
    on a ds4-official:pi session, 2026-09-11): camelCase usage, ``input`` the
    uncached part, ``totalTokens`` the sum plus output."""
    msg = {
        "role": role,
        "content": [{"type": "text", "text": "OK"}],
        "timestamp": 1789123620291,
    }
    if role == "assistant":
        msg.update({
            "api": "openai-completions",
            "provider": "claunch-profile",
            "model": model,
            "stopReason": "stop",
        })
        if usage:
            msg["usage"] = {
                "input": fresh, "output": out,
                "cacheRead": read, "cacheWrite": write,
                "totalTokens": fresh + read + write + out,
                "cost": {"input": 0, "output": 0, "cacheRead": 0,
                         "cacheWrite": 0, "total": 0},
            }
    return json.dumps({
        "type": "message", "id": "41e7e9e4", "parentId": "06cb7987",
        "timestamp": at, "message": msg,
    })


def write_jsonl(tmp_path, *lines):
    path = tmp_path / "t.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# one entry: what counts as a reading
# --------------------------------------------------------------------------- #
def test_context_is_the_whole_input_side_however_it_was_billed():
    """fresh + replayed + written are one number, not three."""
    got = ctxsize.usage_of(json.loads(turn(fresh=2, read=154_073, write=631, out=210)))
    assert got["tokens"] == 154_706
    assert (got["input"], got["cache_read"], got["cache_write"]) == (2, 154_073, 631)
    assert got["output"] == 210
    assert got["model"] == "claude-opus-5"
    assert got["at"] == "2026-08-20T12:00:00.000Z"


def test_a_subagents_turn_is_not_this_conversations_size():
    """A sidechain runs on its own context; counting it mislabels the row."""
    assert ctxsize.usage_of(json.loads(turn(read=9_000, side=True))) is None


@pytest.mark.parametrize("entry", [
    {"type": "user", "message": {"role": "user", "content": "hi"}},
    {"type": "assistant", "message": {"role": "assistant"}},          # no usage
    {"type": "assistant", "message": "not a dict"},
    {"type": "system", "subtype": "compact_boundary"},
])
def test_entries_that_hold_no_reading(entry):
    assert ctxsize.usage_of(entry) is None


def test_a_turn_reporting_no_input_at_all_is_not_a_conversation_of_size_zero():
    """An interrupted record must read as "no reading", never as empty."""
    assert ctxsize.usage_of(json.loads(turn())) is None


def test_unparseable_counts_do_not_become_numbers():
    entry = json.loads(turn(read=10))
    entry["message"]["usage"]["cache_read_input_tokens"] = "lots"
    entry["message"]["usage"]["input_tokens"] = 5
    got = ctxsize.usage_of(entry)
    assert got["tokens"] == 5 and got["cache_read"] == 0


def test_codex_context_uses_the_latest_request_instead_of_cumulative_usage(
    tmp_path,
):
    path = write_jsonl(tmp_path, codex_context(), codex_count())

    got = ctxsize.read_codex_tail(path)

    assert got["tokens"] == 187_281
    assert got["tokens"] != 7_283_309
    assert (got["input"], got["cache_read"], got["cache_write"]) == (
        1_169,
        186_112,
        0,
    )
    assert got["output"] == 59
    assert got["model"] == "gpt-5.6-sol"
    assert got["model_context_window"] == 258_400
    assert got["at"] == "2026-08-27T08:27:18.504Z"


def test_codex_newest_token_event_wins_after_compaction(tmp_path):
    path = write_jsonl(
        tmp_path,
        codex_context(model="gpt-5.5"),
        codex_count(input_tokens=190_000, cached=180_000),
        json.dumps(
            {
                "timestamp": "2026-08-27T08:28:00Z",
                "type": "response_item",
                "payload": {"type": "compaction"},
            }
        ),
        codex_context(model="gpt-5.6-sol", at="2026-08-27T08:29:00Z"),
        codex_count(
            input_tokens=20_000,
            cached=18_000,
            cumulative=8_000_000,
            at="2026-08-27T08:29:05Z",
        ),
    )

    got = ctxsize.read_codex_tail(path)

    assert got["tokens"] == 20_000
    assert got["model"] == "gpt-5.6-sol"


def test_codex_model_is_from_the_turn_owning_the_selected_token_event(tmp_path):
    path = write_jsonl(
        tmp_path,
        codex_context(model="gpt-5.5"),
        codex_count(input_tokens=80_000, cached=70_000),
        # The next turn can start before it records its first token event.
        codex_context(model="gpt-5.6-sol", at="2026-08-27T08:30:00Z"),
    )

    got = ctxsize.read_codex_tail(path)

    assert got["tokens"] == 80_000
    assert got["model"] == "gpt-5.5"


def test_codex_read_widens_to_find_the_model_before_large_tool_output(tmp_path):
    filler = json.dumps(
        {
            "timestamp": "2026-08-27T08:27:15Z",
            "type": "response_item",
            "payload": {"type": "custom_tool_call_output", "output": "x" * 20_000},
        }
    )
    path = write_jsonl(
        tmp_path,
        codex_context(),
        *[filler] * 8,
        codex_count(input_tokens=90_000, cached=80_000),
    )

    got = ctxsize.read_codex_tail(path)

    assert path.stat().st_size > ctxsize.FIRST_CHUNK
    assert got["tokens"] == 90_000
    assert got["model"] == "gpt-5.6-sol"


def test_codex_model_survives_a_turn_larger_than_usage_tail(tmp_path):
    filler = json.dumps({"type": "response_item", "payload": {
        "type": "custom_tool_call_output", "output": "x" * ctxsize.MAX_TAIL,
    }})
    path = write_jsonl(
        tmp_path, codex_context(model="gpt-6.1-sol"), filler, filler,
        codex_count(input_tokens=90_000, cached=80_000),
        codex_context(model="gpt-6-astra"),
    )

    got = ctxsize.read_codex_tail(path)

    assert got["tokens"] == 90_000
    assert got["model"] == "gpt-6.1-sol"


@pytest.mark.parametrize("model", ["gpt-6.1-sol", None])
def test_codex_older_model_scan_handles_split_and_missing_records(tmp_path, monkeypatch, model):
    monkeypatch.setattr(ctxsize, "FIRST_CHUNK", 257)
    monkeypatch.setattr(ctxsize, "MAX_TAIL", 1028)
    records = [codex_context(model=model)] if model else []
    path = write_jsonl(
        tmp_path, *records,
        '{"type":"turn_context","payload":',  # malformed model entry
        json.dumps({"type": "response_item", "payload": {
            "output": "한글" * 500, "model": "unrelated-model",
        }}, ensure_ascii=False),
        codex_count(input_tokens=90_000, cached=80_000),
    )

    got = ctxsize.read_codex_tail(path)

    assert got["tokens"] == 90_000
    assert got["model"] == model


# --------------------------------------------------------------------------- #
# the pi reading: the same input-side sum under camelCase names
# --------------------------------------------------------------------------- #
def test_pi_context_is_the_whole_input_side_however_it_was_billed():
    """pi's ``input`` is the uncached part, so fresh + cacheRead + cacheWrite
    is the context sent — the reading a ds4-official:pi probe gave (14,148)."""
    got = ctxsize.pi_usage_of(json.loads(pi_turn(fresh=1_988, read=12_160, out=128)))
    assert got["tokens"] == 14_148
    assert (got["input"], got["cache_read"], got["cache_write"]) == (1_988, 12_160, 0)
    assert got["output"] == 128
    assert got["model"] == "deepseek-flash"
    assert got["at"] == "2026-09-11T12:47:00.291Z"
    assert "model_context_window" not in got     # pi records no window


@pytest.mark.parametrize("entry", [
    json.loads(pi_turn(role="user")),                       # the prompt
    json.loads(pi_turn(usage=False)),                       # assistant, no usage
    json.loads(pi_turn()),                                  # no input at all
    {"type": "session", "version": 3, "id": "x", "cwd": "/w"},
    {"type": "model_change", "provider": "claunch-profile", "modelId": "m"},
    {"type": "thinking_level_change", "thinkingLevel": "off"},
    {"type": "message", "message": "not a dict"},
    # claude's shape is not pi's: the names differ and must not cross-read
    json.loads(turn(read=9_000)),
])
def test_pi_entries_that_hold_no_reading(entry):
    assert ctxsize.pi_usage_of(entry) is None


def test_pi_tool_result_messages_are_not_readings(tmp_path):
    """A toolResult message is role ``toolResult`` with no usage; the newest
    assistant turn behind it is the reading."""
    tool = json.dumps({"type": "message", "timestamp": "2026-09-11T12:47:01Z",
                       "message": {"role": "toolResult", "toolCallId": "c1",
                                   "content": [{"type": "text", "text": "x" * 5000}]}})
    path = write_jsonl(tmp_path, pi_turn(fresh=100, read=6_000), tool)
    assert ctxsize.read_pi_tail(path)["tokens"] == 6_100


def test_pi_newest_turn_wins(tmp_path):
    path = write_jsonl(tmp_path, pi_turn(read=5_248, fresh=6_200),
                       pi_turn(read=11_520, fresh=659),
                       pi_turn(read=12_160, fresh=1_988))
    assert ctxsize.read_pi_tail(path)["tokens"] == 14_148


# --------------------------------------------------------------------------- #
# the effort: what the turn ran at, where the harness records it
# --------------------------------------------------------------------------- #
def _claude_reading(path):
    return ctxsize.read_tail(path, ctxsize.usage_of, ctxsize.claude_effort_of,
                             ctxsize.claude_effort_stop)


def test_claude_effort_comes_from_the_request_that_produced_the_reading(tmp_path):
    """The api-request line precedes its turn; the reading names the effort
    that turn ran at, not the launcher's configuration."""
    path = write_jsonl(tmp_path, api_request("high"), turn(read=9_000))
    got = _claude_reading(path)
    assert (got["tokens"], got["effort"]) == (9_000, "high")


def test_a_newer_request_does_not_lend_its_effort_to_the_last_completed_turn(tmp_path):
    """The reverse scan meets the *next* turn's request before the reading.
    Pairing it with the completed reading would report an effort that turn
    has not used yet -- the same mistake the model name guards against."""
    path = write_jsonl(tmp_path, api_request("high"), turn(read=9_000),
                       api_request("low"))
    assert _claude_reading(path)["effort"] == "high"


def test_a_request_before_the_user_entry_is_an_earlier_turns(tmp_path):
    """If this turn's request line is not in the tail, the older one belongs
    to somebody else's turn: no effort rather than the wrong one."""
    user = json.dumps({"type": "user", "message": {"role": "user",
                                                   "content": "next"}})
    path = write_jsonl(tmp_path, api_request("max"), user, turn(read=5_000))
    assert "effort" not in _claude_reading(path)


def test_a_transcript_with_no_request_line_reports_no_effort(tmp_path):
    """Older claude versions write no api-request lines; absence is absence."""
    path = write_jsonl(tmp_path, turn(read=7_000))
    assert "effort" not in _claude_reading(path)


def test_an_effortless_request_reports_no_effort(tmp_path):
    path = write_jsonl(tmp_path, api_request(None), turn(read=7_000))
    assert "effort" not in _claude_reading(path)


def test_pi_effort_is_the_level_recorded_in_the_session_header(tmp_path):
    """pi writes the level once, in the header entries at the top of the
    file, and ``off`` is a level of its own (thinking disabled)."""
    path = write_jsonl(tmp_path, thinking_level("off"),
                       pi_turn(fresh=1_988, read=12_160, out=128))
    got = ctxsize.read_pi_tail(path)
    assert (got["tokens"], got["effort"]) == (14_148, "off")


def test_a_pi_session_file_without_a_level_reports_no_effort(tmp_path):
    path = write_jsonl(tmp_path, pi_turn(fresh=100, read=6_000))
    assert "effort" not in ctxsize.read_pi_tail(path)


def test_codex_effort_comes_from_the_same_turn_context_as_the_model(tmp_path):
    path = write_jsonl(tmp_path, codex_context(effort="high"), codex_count())
    got = ctxsize.read_codex_tail(path)
    assert (got["model"], got["effort"]) == ("gpt-5.6-sol", "high")


def test_codex_recording_no_effort_reports_none(tmp_path):
    """The field can be there and ``null`` (99 of the 2026-10-21 sample's
    turn contexts, and every turn context in four older files): no effort
    rather than a guessed default."""
    path = write_jsonl(tmp_path, codex_context(), codex_count())
    assert "effort" not in ctxsize.read_codex_tail(path)


# --------------------------------------------------------------------------- #
# the file: which turn is read
# --------------------------------------------------------------------------- #
def test_the_newest_turn_wins(tmp_path):
    path = write_jsonl(
        tmp_path,
        turn(read=10_000, at="2026-08-20T10:00:00.000Z"),
        turn(read=90_000, at="2026-08-20T11:00:00.000Z"),
    )
    got = ctxsize.read_tail(path)
    assert got["tokens"] == 90_000 and got["at"] == "2026-08-20T11:00:00.000Z"


def test_a_compaction_needs_no_special_handling(tmp_path):
    """The turn after a compact reports the small context, so reading the
    newest turn already tells the truth about it."""
    path = write_jsonl(
        tmp_path,
        turn(read=168_000),
        json.dumps({"type": "system", "subtype": "compact_boundary",
                    "compactMetadata": {"trigger": "auto", "preTokens": 168_023}}),
        turn(read=9_962),
    )
    assert ctxsize.read_tail(path)["tokens"] == 9_962


def test_a_subagent_answering_last_does_not_hide_the_session(tmp_path):
    path = write_jsonl(
        tmp_path,
        turn(read=120_000),
        turn(read=4_000, side=True),
        turn(read=1_500, side=True),
    )
    assert ctxsize.read_tail(path)["tokens"] == 120_000


def test_broken_lines_are_skipped_not_fatal(tmp_path):
    path = write_jsonl(tmp_path, turn(read=7_000), "{not json", "")
    assert ctxsize.read_tail(path)["tokens"] == 7_000


def test_the_read_widens_past_a_wall_of_tool_output(tmp_path):
    """The turn is small; the tool results before it are not. The first
    window must not be mistaken for the whole file."""
    filler = json.dumps({"type": "user", "message": {"role": "user", "content": "x" * 20_000}})
    path = write_jsonl(
        tmp_path, turn(read=55_555), *[filler] * 8
    )
    assert path.stat().st_size > ctxsize.FIRST_CHUNK
    assert ctxsize.read_tail(path)["tokens"] == 55_555


def test_a_file_with_no_assistant_turn_reads_as_not_known(tmp_path):
    path = write_jsonl(tmp_path, json.dumps({"type": "user", "message": {"content": "hi"}}))
    assert ctxsize.read_tail(path) is None


def test_a_transcript_that_is_not_there_reads_as_not_known(tmp_path):
    assert ctxsize.read_tail(tmp_path / "nope.jsonl") is None


# --------------------------------------------------------------------------- #
# a session: locating, caching, and the absence of a number
# --------------------------------------------------------------------------- #
def _claude_session(tmp_path, *lines):
    """A claude session whose transcript sits where claude would keep it."""
    cwd = tmp_path / "work"
    cwd.mkdir(exist_ok=True)
    pdir = transcripts.project_dir(tmp_path / ".claude-config", str(cwd))
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / f"{CID}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return SessionDef(name="s1", harness="claude", cwd=str(cwd), conversation_id=CID)


def _codex_session(tmp_path, *lines):
    """A Codex session with its rollout under the harness profile home."""
    cwd = tmp_path / "work"
    cwd.mkdir(exist_ok=True)
    prof = profile_mod.create("codex-context")
    entry = harnesses.get("codex")
    assert entry is not None
    rollout = (
        entry.profile_home(prof.config_dir)
        / "sessions"
        / "2026"
        / "08"
        / "27"
        / f"rollout-2026-08-27T08-27-13-{CID}.jsonl"
    )
    rollout.parent.mkdir(parents=True, exist_ok=True)
    meta = json.dumps(
        {
            "timestamp": "2026-08-27T08:27:13Z",
            "type": "session_meta",
            "payload": {"id": CID, "cwd": str(cwd)},
        }
    )
    rollout.write_text(
        "\n".join((meta, *lines)) + "\n",
        encoding="utf-8",
    )
    return SessionDef(
        name="cx1",
        profile="codex-context:codex",
        harness="codex",
        cwd=str(cwd),
        conversation_id=CID,
    )


def _pi_session(tmp_path, *lines, name="pi-context"):
    """A pi session whose file sits where claunch pinned it at launch:
    ``<profile>/pi/sessions/<encoded cwd>/<conversation id>.jsonl``."""
    from claude_launcher.daemon.harness import pi_session_file

    # The cwd is the drive root: it exists (staging checks that) and it is
    # short on purpose -- the file's directory name *encodes* the whole cwd,
    # and a tmp_path-based one puts the session file past Windows' 260-char
    # path limit. Nothing is written into the cwd itself.
    cwd = pathlib.Path(tmp_path.drive + os.sep)
    prof = profile_mod.create(name)
    entry = harnesses.get("pi")
    assert entry is not None
    path = pathlib.Path(pi_session_file(
        str(entry.profile_home(prof.config_dir)), str(cwd), CID
    ))
    path.parent.mkdir(parents=True, exist_ok=True)
    head = json.dumps({"type": "session", "version": 3, "id": CID,
                       "timestamp": "2026-09-11T12:46:00Z", "cwd": str(cwd)})
    path.write_text("\n".join((head, *lines)) + "\n", encoding="utf-8")
    return SessionDef(
        name="pi1",
        profile=f"{name}:pi",
        harness="pi",
        cwd=str(cwd),
        conversation_id=CID,
    )


def test_a_session_is_read_through_the_path_claude_files_it_under(home, tmp_path):
    sdef = _claude_session(tmp_path, turn(read=42_000, write=1_000))
    assert ctxsize.for_session(sdef)["tokens"] == 43_000


def test_a_codex_session_is_read_through_its_profile_rollout(home, tmp_path):
    sdef = _codex_session(tmp_path, codex_context(), codex_count())

    got = ctxsize.for_session(sdef)

    assert got["tokens"] == 187_281
    assert got["model"] == "gpt-5.6-sol"
    assert got["model_context_window"] == 258_400


def test_many_codex_rows_resolve_from_one_reading_of_the_rollouts(
    home, tmp_path, monkeypatch
):
    """After a daemon restart nothing is cached and the session list asks
    for every exited codex row at once: one reading of the profile's
    rollouts answers them all (claunch-cb65c)."""
    from claude_launcher.daemon import codex_sessions

    first = _codex_session(tmp_path, codex_context(), codex_count())
    day = (
        harnesses.get("codex").profile_home(
            profile_mod.require_selector(first.profile).config_dir
        )
        / "sessions" / "2026" / "08" / "27"
    )
    others = []
    for n in range(4):
        cid = f"cafe0000-0000-0000-0000-00000000010{n}"
        rollout = day / f"rollout-2026-08-27T08-27-1{n}-{cid}.jsonl"
        meta = json.dumps({"timestamp": "2026-08-27T08:27:13Z",
                           "type": "session_meta",
                           "payload": {"id": cid, "cwd": first.cwd}})
        rollout.write_text(meta + "\n", encoding="utf-8")
        others.append((cid, rollout))
    reads = []
    real = codex_sessions._records
    monkeypatch.setattr(
        codex_sessions, "_records", lambda d: reads.append(d) or real(d)
    )

    got = [ctxsize.transcript_of(first)] + [
        ctxsize.transcript_of(SessionDef(
            name=f"cx{n}", profile=first.profile, harness="codex",
            cwd=first.cwd, conversation_id=cid,
        ))
        for n, (cid, _path) in enumerate(others, 2)
    ]

    assert got[1:] == [path for _cid, path in others]
    assert got[0] is not None and CID in got[0].name
    assert len(reads) == 1


def test_a_pi_session_is_read_through_its_pinned_session_file(home, tmp_path):
    sdef = _pi_session(tmp_path, pi_turn(fresh=1_988, read=12_160, out=128))

    got = ctxsize.for_session(sdef)

    assert got["tokens"] == 14_148
    assert got["model"] == "deepseek-flash"
    assert "model_context_window" not in got


def test_a_pi_session_whose_file_is_not_there_yet_reads_as_not_known(home, tmp_path):
    """pi creates the pinned file on its first turn; before that there is
    nothing to read, and the miss must not be remembered past MISS_TTL."""
    sdef = _pi_session(tmp_path, pi_turn(fresh=10, read=90))
    other = SessionDef(name="pi2", profile=sdef.profile, harness="pi",
                       cwd=sdef.cwd, conversation_id="0000-not-yet")
    assert ctxsize.for_session(other) is None


def test_a_pi_session_in_another_cwd_is_not_confused_with_this_one(home, tmp_path):
    """The file is keyed by cwd as well as id: the same id under a different
    directory is a different pi conversation."""
    sdef = _pi_session(tmp_path, pi_turn(fresh=10, read=90))
    elsewhere = SessionDef(name="pi3", profile=sdef.profile, harness="pi",
                           cwd=str(tmp_path / "elsewhere"), conversation_id=CID)
    assert ctxsize.for_session(elsewhere) is None


def test_an_unsupported_harness_has_no_context_reading(home, tmp_path):
    assert (
        ctxsize.for_session(
            SessionDef(name="s1", harness="kimi", cwd=str(tmp_path), conversation_id=CID)
        )
        is None
    )


def test_a_session_with_no_conversation_pinned_has_nothing_to_read(home, tmp_path):
    sdef = _claude_session(tmp_path, turn(read=42_000))
    assert ctxsize.for_session(SessionDef(
        name="s1", harness="claude", cwd=sdef.cwd
    )) is None


def test_an_unchanged_file_is_not_read_twice(home, tmp_path, monkeypatch):
    sdef = _claude_session(tmp_path, turn(read=42_000))
    assert ctxsize.for_session(sdef)["tokens"] == 42_000
    monkeypatch.setattr(
        ctxsize, "read_tail",
        lambda path: pytest.fail("the poll re-read a file that had not changed")
    )
    assert ctxsize.for_session(sdef)["tokens"] == 42_000


def test_a_new_turn_is_picked_up(home, tmp_path):
    sdef = _claude_session(tmp_path, turn(read=42_000))
    assert ctxsize.for_session(sdef)["tokens"] == 42_000
    pdir = transcripts.project_dir(tmp_path / ".claude-config", sdef.cwd)
    with (pdir / f"{CID}.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(turn(read=61_000) + "\n")
    assert ctxsize.for_session(sdef)["tokens"] == 61_000


class _Stub:
    """The shape ``attach`` needs from a session: its record and its facts."""

    def __init__(self, sdef, **extra):
        self.sdef = sdef
        self._extra = extra

    def info(self):
        return {"name": self.sdef.name, "status": "busy", **self._extra}


def test_attach_hangs_the_reading_on_the_session(home, tmp_path):
    sdef = _claude_session(tmp_path, turn(read=42_000, out=300))
    info = ctxsize.attach(_Stub(sdef))
    assert info["name"] == "s1" and info["status"] == "busy"
    assert info["context"]["tokens"] == 42_000
    assert info["context"]["output"] == 300


def test_attach_carries_the_recorded_effort(home, tmp_path):
    """The card draws it beside the model, so it has to reach ``context``
    through the same attach the rail reads -- not just the unit reader."""
    sdef = _claude_session(tmp_path, api_request("high"), turn(read=9_000))
    info = ctxsize.attach(_Stub(sdef))
    assert info["context"]["effort"] == "high"


def test_attach_hangs_a_codex_window_on_the_session(home, tmp_path):
    sdef = _codex_session(tmp_path, codex_context(), codex_count())

    info = ctxsize.attach(_Stub(sdef))

    assert info["name"] == "cx1"
    assert info["context"]["tokens"] == 187_281
    assert info["context"]["model_context_window"] == 258_400
    assert "compact_window" not in info["context"]


def test_attach_omits_the_key_rather_than_reporting_zero(home, tmp_path):
    """No denominator exists, so a fabricated numerator is the whole risk:
    a reader must not be able to draw "not known" as a measurement."""
    cwd = tmp_path / "work"
    cwd.mkdir(exist_ok=True)
    info = ctxsize.attach(_Stub(SessionDef(name="s2", harness="claude", cwd=str(cwd))))
    assert "context" not in info


# --------------------------------------------------------------------------- #
# the compact window: the one threshold worth drawing on the gauge
# --------------------------------------------------------------------------- #
def test_window_comes_from_the_sessions_own_env_first(home, monkeypatch):
    """Spawn precedence, mirrored: sdef.env is applied last by build_command,
    so it must win here too."""
    monkeypatch.setenv(ctxsize.COMPACT_WINDOW_ENV, "111000")
    sdef = SessionDef(name="s", harness="claude",
                      env={ctxsize.COMPACT_WINDOW_ENV: "250000"})
    assert ctxsize.compact_window_of(sdef) == 250_000


def test_window_falls_back_to_the_daemons_environment(home, monkeypatch):
    """A session whose profile cannot be resolved still inherited the daemon's
    env at spawn, so that value is the honest floor — not None."""
    monkeypatch.setenv(ctxsize.COMPACT_WINDOW_ENV, "111000")
    assert ctxsize.compact_window_of(
        SessionDef(name="s", harness="claude")) == 111_000


def test_the_profile_chain_overrides_the_daemons_environment(home, monkeypatch):
    from claude_launcher import profile as profile_mod, settings
    prof = profile_mod.create("nc")
    settings.set_env(prof, {ctxsize.COMPACT_WINDOW_ENV: "250000"})
    monkeypatch.setenv(ctxsize.COMPACT_WINDOW_ENV, "111000")
    sdef = SessionDef(name="s", harness="claude", profile="nc")
    assert ctxsize.compact_window_of(sdef) == 250_000


def test_garbage_and_absence_read_as_no_window(home, monkeypatch):
    """An unset, garbled or zero value is "no window configured" — the gauge
    must not grow a tick at zero, or at whatever int('lots') is not."""
    monkeypatch.delenv(ctxsize.COMPACT_WINDOW_ENV, raising=False)
    assert ctxsize.compact_window_of(SessionDef(name="s", harness="claude")) is None
    assert ctxsize.compact_window_of(SessionDef(
        name="s", harness="claude",
        env={ctxsize.COMPACT_WINDOW_ENV: "lots"})) is None
    assert ctxsize.compact_window_of(SessionDef(
        name="s2", harness="claude",
        env={ctxsize.COMPACT_WINDOW_ENV: "0"})) is None


def test_another_harness_has_no_window(home, monkeypatch):
    """The window is claude's knob; hanging it on a codex row would claim a
    compaction that harness will never perform."""
    monkeypatch.setenv(ctxsize.COMPACT_WINDOW_ENV, "111000")
    assert ctxsize.compact_window_of(SessionDef(name="s", harness="codex")) is None


def _pi_spec_profile(name="pi-context", *, window=1_000_000, compact=600_000):
    """A pi profile on a provider that declares the two thresholds, the way
    ds4-official does (context_window 1M, auto_compact_at 600k)."""
    from claude_launcher import credentials, lineage, store

    store.update(lambda doc: doc.setdefault("providers", {}).update({"ds": {
        "api_key": "sk-deepseek",
        "endpoints": {
            "anthropic": "https://api.example.com/anthropic",
            "openai": "https://api.example.com",
        },
        "models": {"default": "flash", "small": "flash", "large": "flash"},
        "context_window": window,
        "auto_compact_at": compact,
    }}))
    prof = profile_mod.require(name)
    store.set_profile_field(prof.name, "provider", "ds")
    lineage.set_harness(prof, "pi")
    credentials.save_token(prof, "stored")
    return prof


def test_a_pi_row_draws_the_specs_compact_point_and_window(home, tmp_path, monkeypatch):
    """pi is launched with the spec's auto_compact_at as its compaction reserve
    (settings.json compaction.reserveTokens = context_window - auto_compact_at),
    so the tick is the same fact as claude's; the ceiling is the spec's
    context_window since pi records none of its own. Claude's env var is not
    pi's knob and must not leak onto the row."""
    monkeypatch.setenv(ctxsize.COMPACT_WINDOW_ENV, "111000")
    sdef = _pi_session(tmp_path, pi_turn(fresh=1_988, read=12_160, out=128))
    _pi_spec_profile()
    info = ctxsize.attach(_Stub(sdef))
    assert info["context"]["tokens"] == 14_148
    assert info["context"]["compact_window"] == 600_000
    assert info["context"]["model_context_window"] == 1_000_000


def test_the_declared_window_is_resolved_once_per_backend_within_the_ttl(home, tmp_path, monkeypatch):
    """Every row of a poll asked the profile chain and the provider registry
    for the same ceiling again, through the config store -- the largest share
    of the GIL the session list's worker held (claunch-2t37a). It is held for
    ``WINDOW_TTL`` per (profile, borrow), as the compact window already was;
    ``forget`` drops it and the clock ages it out."""
    from claude_launcher import providers

    sdef = _pi_session(tmp_path, pi_turn(fresh=1_988, read=12_160, out=128))
    _pi_spec_profile()
    calls = []
    real = providers.spec_for
    monkeypatch.setattr(providers, "spec_for", lambda *a, **k: calls.append(1) or real(*a, **k))

    assert ctxsize.declared_context_window(sdef) == 1_000_000
    assert ctxsize.declared_context_window(sdef) == 1_000_000
    assert len(calls) == 1

    clock = [time.monotonic()]
    monkeypatch.setattr(ctxsize.time, "monotonic", lambda: clock[0])
    clock[0] += ctxsize.WINDOW_TTL + 1
    assert ctxsize.declared_context_window(sdef) == 1_000_000
    assert len(calls) == 2
    ctxsize.forget()
    assert ctxsize.declared_context_window(sdef) == 1_000_000
    assert len(calls) == 3


def test_a_pi_row_without_declared_thresholds_draws_none(home, tmp_path, monkeypatch):
    monkeypatch.setenv(ctxsize.COMPACT_WINDOW_ENV, "111000")
    sdef = _pi_session(tmp_path, pi_turn(fresh=1_988, read=12_160))
    info = ctxsize.attach(_Stub(sdef))
    assert info["context"]["tokens"] == 14_148
    assert "compact_window" not in info["context"]
    assert "model_context_window" not in info["context"]


def test_attach_hangs_the_window_beside_the_reading(home, tmp_path, monkeypatch):
    monkeypatch.setenv(ctxsize.COMPACT_WINDOW_ENV, "200000")
    sdef = _claude_session(tmp_path, turn(read=42_000))
    info = ctxsize.attach(_Stub(sdef))
    assert info["context"]["compact_window"] == 200_000
    # attach copies the cached reading before annotating it — the shared cache
    # entry must not accumulate a key the next caller did not resolve
    assert "compact_window" not in ctxsize.for_session(sdef)


def test_attach_does_not_fabricate_a_window(home, tmp_path, monkeypatch):
    monkeypatch.delenv(ctxsize.COMPACT_WINDOW_ENV, raising=False)
    sdef = _claude_session(tmp_path, turn(read=42_000))
    assert "compact_window" not in ctxsize.attach(_Stub(sdef))["context"]


# --------------------------------------------------------------------------- #
# the endpoints: what the dashboard actually receives
# --------------------------------------------------------------------------- #
CHILD = "import time\nprint('READY')\ntime.sleep(60)\n"
BEARER = {"Authorization": "Bearer sekrit"}


async def _serve(mgr):
    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.mesh import MeshManager

    app = build_app(mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr))
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


def test_both_endpoints_carry_the_reading(home, tmp_path, monkeypatch):
    """The rail reads the list, the details panel reads the meta; both must
    hold the same number, since either could be the one someone believes.

    The session here runs python rather than claude — nothing in a test can
    start the real harness — so the *name* that counts as claude is the one
    thing swapped out. The locating, reading, caching and serving are the
    shipped code, over real HTTP.
    """
    from claude_launcher import store
    from claude_launcher.daemon.manager import SessionManager

    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )
    monkeypatch.setattr(ctxsize, "CLAUDE_HARNESS", "py")

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = await _serve(mgr)
        try:
            cwd = tmp_path / "work"
            cwd.mkdir()
            mgr.create(SessionDef(name="s1", harness="py", cwd=str(cwd),
                                  conversation_id=CID))
            pdir = transcripts.project_dir(tmp_path / ".claude-config", str(cwd))
            pdir.mkdir(parents=True)
            (pdir / f"{CID}.jsonl").write_text(
                turn(fresh=2, read=154_073, write=631, out=210) + "\n",
                encoding="utf-8",
            )

            resp = await client.get("/api/sessions", headers=BEARER)
            assert resp.status == 200
            listed = (await resp.json())["sessions"][0]
            assert listed["context"]["tokens"] == 154_706
            assert listed["context"]["model"] == "claude-opus-5"

            resp = await client.get("/api/sessions/s1/meta", headers=BEARER)
            assert resp.status == 200
            meta = (await resp.json())["session"]
            assert meta["context"] == listed["context"]
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_both_endpoints_carry_a_codex_rollout_reading(home, tmp_path):
    from claude_launcher.daemon.manager import SessionManager

    sdef = _codex_session(tmp_path, codex_context(), codex_count())

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mgr.stage(sdef)
        client = await _serve(mgr)
        try:
            resp = await client.get("/api/sessions", headers=BEARER)
            assert resp.status == 200
            listed = (await resp.json())["sessions"][0]
            assert listed["context"]["tokens"] == 187_281
            assert listed["context"]["model"] == "gpt-5.6-sol"
            assert listed["context"]["model_context_window"] == 258_400

            resp = await client.get("/api/sessions/cx1/meta", headers=BEARER)
            assert resp.status == 200
            meta = (await resp.json())["session"]
            assert meta["context"] == listed["context"]
        finally:
            await client.close()
            mgr.discard("cx1")

    asyncio.run(run())


def test_both_endpoints_carry_a_pi_session_reading(home, tmp_path):
    from claude_launcher.daemon.manager import SessionManager

    from claude_launcher import store

    sdef = _pi_session(tmp_path, pi_turn(fresh=1_988, read=12_160, out=128))
    _pi_spec_profile()
    # staging resolves the harness executable; a machine without ``pi`` on PATH
    # still has to stage the row this test reads back
    store.update(lambda doc: doc.setdefault("harnesses", {}).setdefault("pi", {}).update(
        {"command": [sys.executable]}))

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        mgr.stage(sdef)
        client = await _serve(mgr)
        try:
            resp = await client.get("/api/sessions", headers=BEARER)
            assert resp.status == 200
            listed = (await resp.json())["sessions"][0]
            assert listed["harness"] == "pi"
            assert listed["context"]["tokens"] == 14_148
            assert listed["context"]["model"] == "deepseek-flash"
            assert listed["context"]["compact_window"] == 600_000
            assert listed["context"]["model_context_window"] == 1_000_000

            resp = await client.get("/api/sessions/pi1/meta", headers=BEARER)
            assert resp.status == 200
            meta = (await resp.json())["session"]
            assert meta["context"] == listed["context"]
        finally:
            await client.close()
            mgr.discard("pi1")

    asyncio.run(run())


def test_a_session_with_no_transcript_carries_no_key(home, tmp_path, monkeypatch):
    """Absence must arrive as absence — a dashboard cannot render a missing
    key as a number, but it can render a zero as one."""
    from claude_launcher import store
    from claude_launcher.daemon.manager import SessionManager

    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )
    monkeypatch.setattr(ctxsize, "CLAUDE_HARNESS", "py")

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = await _serve(mgr)
        try:
            cwd = tmp_path / "work"
            cwd.mkdir()
            mgr.create(SessionDef(name="s1", harness="py", cwd=str(cwd),
                                  conversation_id=CID))
            resp = await client.get("/api/sessions", headers=BEARER)
            assert "context" not in (await resp.json())["sessions"][0]
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


def test_both_endpoints_carry_the_git_branch(home, tmp_path, monkeypatch):
    """The rail row and the detail panel read the branch from the session's
    own checkout — the same reading, so whichever one someone believes holds.
    A directory with no git carries '' rather than a guess.

    The reading itself happens off the event loop, so it is the *second* poll
    that carries a branch for a directory nobody has read yet. That is the
    daemon's side of the bargain — a git that hangs costs a branch, never the
    loop — and every screen that shows a branch is on a 2s poll, so the cost
    is one tick rather than a blank that never fills."""
    import subprocess

    from claude_launcher import store
    from claude_launcher.daemon import api as api_mod
    from claude_launcher.daemon.manager import SessionManager

    def git(*args, cwd):
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
        )

    store.update(
        lambda doc: doc.update(
            {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", CHILD]}}}
        )
    )
    # A directory outside any repository is arranged, not assumed: pytest's
    # basetemp can sit inside a checkout, and git's discovery walks upward.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    # A real repository on a branch that already differs from master, and a
    # plain directory that is no checkout at all.
    repo = tmp_path / "repo"
    repo.mkdir()
    git("init", "-q", cwd=repo)
    git("config", "user.email", "t@example.com", cwd=repo)
    git("config", "user.name", "t", cwd=repo)
    (repo / "a.txt").write_text("hi\n", encoding="utf-8")
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "init", cwd=repo)
    git("checkout", "-qb", "s149-review", cwd=repo)
    plain = tmp_path / "plain"
    plain.mkdir()

    async def run():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = await _serve(mgr)
        try:
            mgr.create(SessionDef(name="on-branch", harness="py", cwd=str(repo),
                                  conversation_id=CID))
            mgr.create(SessionDef(name="no-repo", harness="py", cwd=str(plain),
                                  conversation_id="cafe0000-0000-0000-0000-0000000000fe"))

            # A directory nobody has read yet: the poll starts the reading
            # and is answered from the empty cache, immediately. Deterministic
            # rather than racy — the value is captured while the response is
            # built, before any worker thread can land.
            resp = await client.get("/api/sessions", headers=BEARER)
            assert resp.status == 200
            first = {s["name"]: s for s in (await resp.json())["sessions"]}
            assert first["on-branch"]["branch"] == ""

            # Wait for both readings to land — both, not merely the one with a
            # branch to show. Off the loop, an empty branch is two different
            # answers ("looked, no git there" and "not looked at yet"), and
            # only the first is worth asserting; waiting until the repository
            # answers would let the plain directory pass without ever having
            # been read. The keys come from the API's own canonicaliser so the
            # wait cannot drift from what the cache is actually keyed by.
            keys = [api_mod._session_cwd(s) for s in mgr.list()]
            assert len(keys) == 2
            deadline = time.monotonic() + 10.0
            while not all(k in api_mod._branch_cache for k in keys):
                assert time.monotonic() < deadline, (
                    f"branch readings never landed: {keys} / {api_mod._branch_cache}"
                )
                await asyncio.sleep(0.02)

            # Both endpoints now carry it, and carry the same thing — one
            # cache behind both. The plain directory's '' is a reading that
            # happened and found no git, not one still in flight.
            resp = await client.get("/api/sessions", headers=BEARER)
            assert resp.status == 200
            rows = {s["name"]: s for s in (await resp.json())["sessions"]}
            assert rows["on-branch"]["branch"] == "s149-review"
            assert rows["no-repo"]["branch"] == ""

            resp = await client.get("/api/sessions/on-branch/meta", headers=BEARER)
            assert resp.status == 200
            meta = (await resp.json())["session"]
            assert meta["branch"] == "s149-review"
        finally:
            await client.close()
            await mgr.shutdown_all()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# tool calls: how many the session made lately, for the rail's busy grade
# --------------------------------------------------------------------------- #
def _iso(epoch: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def claude_tools(n: int, at: float, side: bool = False) -> str:
    return json.dumps({
        "type": "assistant", "isSidechain": side, "timestamp": _iso(at),
        "message": {"role": "assistant", "content": (
            [{"type": "text", "text": "x"}]
            + [{"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {}} for i in range(n)]
        )},
    })


def test_tool_calls_in_reads_all_three_harnesses():
    assert ctxsize.tool_calls_in(json.loads(claude_tools(3, 0.0))) == 3
    # A subagent's calls are the subagent's, as for the context reading.
    assert ctxsize.tool_calls_in(json.loads(claude_tools(3, 0.0, side=True))) == 0
    for kind, want in (("function_call", 1), ("custom_tool_call", 1),
                       ("function_call_output", 0), ("message", 0)):
        entry = {"timestamp": _iso(0), "type": "response_item", "payload": {"type": kind}}
        assert ctxsize.tool_calls_in(entry) == want, kind
    pi = {"type": "message", "timestamp": _iso(0), "message": {
        "role": "assistant",
        "content": [{"type": "thinking", "thinking": "."}, {"type": "toolCall", "id": "a"},
                    {"type": "toolCall", "id": "b"}]}}
    assert ctxsize.tool_calls_in(pi) == 2
    # A tool's result is not a call.
    assert ctxsize.tool_calls_in({"type": "user", "message": {
        "role": "user", "content": [{"type": "tool_result", "tool_use_id": "t0"}]}}) == 0


def test_read_tool_times_stops_at_the_window(tmp_path):
    now = time.time()
    path = write_jsonl(
        tmp_path,
        claude_tools(5, now - 900),      # before the window
        claude_tools(2, now - 200),
        "not json",
        claude_tools(1, now - 10),
    )
    times = ctxsize.read_tool_times(path, now - ctxsize.TOOL_WINDOW)
    assert len(times) == 3


def test_a_session_reports_its_recent_tool_calls(home, tmp_path):
    now = time.time()
    sdef = _claude_session(
        tmp_path,
        claude_tools(4, now - 1000),
        claude_tools(2, now - 120),
        claude_tools(1, now - 5),
    )
    assert ctxsize.tool_calls_for_session(sdef, now=now) == 3
    # Counted against the moment asked, from the cached read: once the
    # window passes the calls, they stop counting without the file moving.
    assert ctxsize.tool_calls_for_session(sdef, now=now + ctxsize.TOOL_WINDOW - 60) == 1
    assert ctxsize.tool_calls_for_session(sdef, now=now + 2 * ctxsize.TOOL_WINDOW) == 0


def test_no_transcript_is_no_tool_count_not_zero(home, tmp_path):
    sdef = SessionDef(name="s1", harness="claude", cwd=str(tmp_path), conversation_id=None)
    assert ctxsize.tool_calls_for_session(sdef) is None


def test_attach_carries_tool_calls_only_when_known(home, tmp_path):
    now = time.time()
    sdef = _claude_session(tmp_path, claude_tools(2, now - 30))

    class Fake:
        def __init__(self, d):
            self.sdef = d

        def info(self):
            return {"name": self.sdef.name}

    assert ctxsize.attach(Fake(sdef))["tool_calls"] == 2
    bare = SessionDef(name="s2", harness="claude", cwd=str(tmp_path), conversation_id=None)
    assert "tool_calls" not in ctxsize.attach(Fake(bare))


# --------------------------------------------------------------------------- #
# tool pulse: the tool-call times over a short trailing window (claunch-01zv7)
# --------------------------------------------------------------------------- #
def test_tool_pulse_keeps_the_window_oldest_first():
    now = 1000.0
    times = [now - 90, now - 5, now - 40, now - 1, now - 20]
    assert ctxsize.tool_pulse(times, now=now, window=30) == [
        now - 20, now - 5, now - 1]
    assert ctxsize.tool_pulse([], now=now, window=30) == []
    assert ctxsize.tool_pulse(None, now=now, window=30) == []
    # A call stamped ahead of `now` is not yet in the window.
    assert ctxsize.tool_pulse([now + 5, now - 10], now=now) == [now - 10]


def claude_tool_use(cid: str, at: float, side: bool = False) -> str:
    return json.dumps({
        "type": "assistant", "isSidechain": side, "timestamp": _iso(at),
        "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": cid, "name": "Bash", "input": {}}]},
    })


def claude_tool_result(cid: str, at: float, side: bool = False) -> str:
    return json.dumps({
        "type": "user", "isSidechain": side, "timestamp": _iso(at),
        "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": cid, "content": ""}]},
    })


def codex_tool_item(kind: str, cid: str, at: float) -> str:
    return json.dumps({
        "timestamp": _iso(at), "type": "response_item",
        "payload": {"type": kind, "call_id": cid, "output": ""},
    })


def pi_tool_line(cid: str, at: float, result: bool = False) -> str:
    if result:
        return json.dumps({
            "type": "message", "timestamp": _iso(at),
            "message": {"role": "toolResult", "toolCallId": cid, "content": []},
        })
    return json.dumps({
        "type": "message", "timestamp": _iso(at),
        "message": {"role": "assistant", "content": [
            {"type": "toolCall", "id": cid, "name": "bash"}]},
    })


def test_tool_durations_pair_start_and_result_by_call_id(home, tmp_path):
    now = time.time()
    sdef = _claude_session(
        tmp_path,
        claude_tool_use("a", now - 100.0),
        claude_tool_result("a", now - 98.6),       # 1.4 s
        claude_tool_use("b", now - 90.0),
        claude_tool_use("c", now - 80.5),
        claude_tool_result("c", now - 80.0),       # 0.5 s
        claude_tool_use("d", now - 70.0),          # still running
        claude_tool_result("never", now - 60.0),   # a result with no start
    )
    calls = ctxsize.tool_pulse_calls_for_session(sdef)
    by_id = {c["id"]: c for c in calls}
    assert by_id["a"]["ms"] == 1400 and by_id["c"]["ms"] == 500
    assert by_id["b"]["ms"] is None and by_id["d"]["ms"] is None
    assert "never" not in by_id and len(calls) == 4
    assert all(c["ms"] is None or c["ms"] >= 0 for c in calls)


def test_tool_durations_read_codex_and_pi_transcripts(tmp_path):
    now = time.time()
    codex = [
        codex_tool_item("function_call", "c1", now - 20.0),
        codex_tool_item("function_call_output", "c1", now - 19.25),
        codex_tool_item("custom_tool_call", "c2", now - 10.0),
        codex_tool_item("custom_tool_call_output", "c2", now - 8.5),
    ]
    path = write_jsonl(tmp_path, *codex)
    calls = ctxsize._tool_read_tail(path, now - ctxsize.TOOL_WINDOW).calls
    assert [(c["id"], c["ms"]) for c in calls] == [("c1", 750), ("c2", 1500)]

    pi = [pi_tool_line("p1", now - 15.0), pi_tool_line("p1", now - 14.75, result=True),
          pi_tool_line("p2", now - 5.0)]
    path2 = tmp_path / "pi.jsonl"
    path2.write_text("\n".join(pi) + "\n", encoding="utf-8")
    calls = ctxsize._tool_read_tail(path2, now - ctxsize.TOOL_WINDOW).calls
    assert [(c["id"], c["ms"]) for c in calls] == [("p1", 250), ("p2", None)]


def test_tool_durations_follow_an_append_from_pending_to_finished(home, tmp_path):
    now = time.time()
    sdef = _claude_session(tmp_path, claude_tool_use("a", now - 40.0))
    path = ctxsize.transcript_of(sdef)
    first = ctxsize.tool_pulse_calls_for_session(sdef)
    assert first is not None and first[0]["ms"] is None
    with path.open("a", encoding="utf-8") as fh:
        fh.write(claude_tool_result("a", now - 38.0) + "\n")
    after = ctxsize.tool_pulse_calls_for_session(sdef)
    assert len(after) == 1 and after[0]["ms"] == 2000
    # The cached answer is not mutated by the caller's reading.
    assert first[0]["ms"] is None


def test_tool_durations_ignore_sidechain_calls(home, tmp_path):
    now = time.time()
    sdef = _claude_session(
        tmp_path,
        claude_tool_use("s", now - 20.0, side=True),
        claude_tool_result("s", now - 19.0, side=True),
        claude_tool_use("m", now - 10.0),
        claude_tool_result("m", now - 9.5),
    )
    calls = ctxsize.tool_pulse_calls_for_session(sdef)
    assert [(c["id"], c["ms"]) for c in calls] == [("m", 500)]


def test_tool_pulse_state_reads_times_and_calls_from_one_snapshot(home, tmp_path):
    now = time.time()
    sdef = _claude_session(
        tmp_path,
        claude_tool_use("a", now - 10.0),
        claude_tool_result("a", now - 9.5),
    )
    times, calls = ctxsize.tool_pulse_state_for_session(sdef)
    # The transcript stores timestamps as ISO strings (microseconds), so
    # compare against the value after that round trip, not the raw float.
    at = ctxsize._entry_time({"timestamp": _iso(now - 10.0)})
    assert times == [at]
    assert calls == [{"at": at, "ms": 500, "id": "a"}]
    bare = SessionDef(name="s2", harness="claude", cwd=str(tmp_path), conversation_id=None)
    assert ctxsize.tool_pulse_state_for_session(bare) is None


def test_tool_pulse_calls_keeps_the_window_oldest_first():
    now = 1000.0
    calls = [
        {"at": now - 90, "ms": 100, "id": "x"},
        {"at": now - 5, "ms": 1200, "id": "b"},
        {"at": now - 40, "ms": 50, "id": "y"},
        {"at": now - 1, "ms": None, "id": "c"},
        {"at": now - 20, "ms": 300, "id": "a"},
        {"at": now + 5, "ms": 10, "id": "z"},
    ]
    got = ctxsize.tool_pulse_calls(calls, now=now, window=30)
    assert got == [
        {"at": now - 20, "ms": 300},
        {"at": now - 5, "ms": 1200},
        {"at": now - 1, "ms": None},
    ]
    assert ctxsize.tool_pulse_calls([], now=now, window=30) == []
    assert ctxsize.tool_pulse_calls(None, now=now, window=30) == []


def test_session_tool_pulse_api(home, tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager

    times = [time.time() - 90, time.time() - 4, time.time() - 1]
    calls = [{"at": t, "ms": 500, "id": f"i{i}"} for i, t in enumerate(sorted(times))]

    def fake_state(sdef):
        if sdef.name != "a":
            return None
        return list(times), list(calls)

    monkeypatch.setattr(ctxsize, "tool_pulse_state_for_session", fake_state)

    async def run():
        manager = SessionManager(idle_threshold=0.5, scrollback=100, restore_default=False)
        known = {
            "a": SimpleNamespace(sdef=SimpleNamespace(name="a", cwd=str(tmp_path))),
            "b": SimpleNamespace(sdef=SimpleNamespace(name="b", cwd=str(tmp_path))),
        }
        real_get = manager.get
        manager.get = lambda name: known[name] if name in known else real_get(name)
        app = build_app(manager, "secret", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        headers = {"Authorization": "Bearer secret"}
        try:
            assert (await client.get("/api/sessions/a/tool-pulse")).status == 401
            resp = await client.get("/api/sessions/a/tool-pulse?window=30",
                                    headers=headers)
            assert resp.status == 200
            body = await resp.json()
            assert body["session"] == "a" and body["available"] is True
            assert len(body["times"]) == 2
            assert body["times"] == sorted(body["times"])
            assert all(abs(body["now"] - t) <= 31 for t in body["times"])
            assert len(body["calls"]) == 2
            assert [c["at"] for c in body["calls"]] == body["times"]
            assert all(c["ms"] == 500 and set(c) == {"at", "ms"} for c in body["calls"])
            # No transcript: a reading, just an empty one.
            resp = await client.get("/api/sessions/b/tool-pulse", headers=headers)
            body = await resp.json()
            assert body["available"] is False and body["times"] == []
            assert body["calls"] == []
            # Bad window values are refused.
            for bad in ("soon", "0", "9999"):
                assert (await client.get(
                    f"/api/sessions/a/tool-pulse?window={bad}",
                    headers=headers)).status == 400
            missing = await client.get("/api/sessions/zz/tool-pulse", headers=headers)
            assert missing.status == 400
        finally:
            await client.close()
            await manager.shutdown_all()

    asyncio.run(run())


def test_an_append_is_read_from_where_the_last_read_stopped(home, tmp_path, monkeypatch):
    """A transcript that only grew costs the appended lines, not the tail
    again (claunch-0ephi.22): a session that keeps writing used to have up to
    ``MAX_TAIL`` bytes decoded on every poll."""
    now = time.time()
    sdef = _claude_session(tmp_path, claude_tools(2, now - 120))
    assert ctxsize.tool_calls_for_session(sdef, now=now) == 2
    path = ctxsize.transcript_of(sdef)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(claude_tools(1, now - 10) + "\n")
    tail_reads = []
    real = ctxsize._tool_read_tail
    monkeypatch.setattr(
        ctxsize, "_tool_read_tail",
        lambda *a, **k: tail_reads.append(a) or real(*a, **k),
    )
    assert ctxsize.tool_calls_for_session(sdef, now=now) == 3
    assert tail_reads == []  # the grown file was not read from the tail


def test_a_rewritten_transcript_is_read_from_the_tail_again(home, tmp_path):
    """A file that shrank (a rewrite) must not be extended from an offset
    past its end: it is read from the tail, as before."""
    now = time.time()
    sdef = _claude_session(tmp_path, claude_tools(4, now - 100))
    assert ctxsize.tool_calls_for_session(sdef, now=now) == 4
    path = ctxsize.transcript_of(sdef)
    path.write_text(claude_tools(1, now - 5) + "\n", encoding="utf-8")
    assert ctxsize.tool_calls_for_session(sdef, now=now) == 1


def test_half_written_line_is_counted_once_it_is_whole(home, tmp_path):
    """The read stops at the last whole line: a line still being written is
    not a call yet, and is counted when the write ends."""
    now = time.time()
    sdef = _claude_session(tmp_path, claude_tools(1, now - 50))
    assert ctxsize.tool_calls_for_session(sdef, now=now) == 1
    path = ctxsize.transcript_of(sdef)
    line = claude_tools(1, now - 5)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line[: len(line) // 2])
    assert ctxsize.tool_calls_for_session(sdef, now=now) == 1
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line[len(line) // 2:] + "\n")
    assert ctxsize.tool_calls_for_session(sdef, now=now) == 2


def test_an_unchanged_transcript_is_not_read_again(home, tmp_path, monkeypatch):
    now = time.time()
    sdef = _claude_session(tmp_path, claude_tools(2, now - 60))
    assert ctxsize.tool_calls_for_session(sdef, now=now) == 2

    def boom(*args, **kwargs):
        raise AssertionError("an unchanged transcript was read again")

    monkeypatch.setattr(ctxsize, "_tool_read_tail", boom)
    monkeypatch.setattr(ctxsize, "_tool_read_appended", boom)
    assert ctxsize.tool_calls_for_session(sdef, now=now) == 2


def test_an_append_past_the_tail_budget_is_read_from_the_tail(home, tmp_path, monkeypatch):
    """An append longer than ``MAX_TAIL`` pays the same budget as the tail read
    instead of reading the whole gap (claunch-0ephi.22.2): an idle tab, then a
    busy session, used to hand the worker every byte written in between."""
    now = time.time()
    sdef = _claude_session(tmp_path, claude_tools(1, now - 100))
    assert ctxsize.tool_calls_for_session(sdef, now=now) == 1
    path = ctxsize.transcript_of(sdef)
    line = claude_tools(1, now - 5) + "\n"
    grown = (ctxsize.MAX_TAIL // len(line)) + 2
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line * grown)

    def boom(*args, **kwargs):
        raise AssertionError("the whole gap was read as an append")

    tail_reads = []
    real = ctxsize._tool_read_tail
    monkeypatch.setattr(ctxsize, "_tool_read_appended", boom)
    monkeypatch.setattr(
        ctxsize, "_tool_read_tail",
        lambda *a, **k: tail_reads.append(a) or real(*a, **k),
    )
    calls = ctxsize.tool_calls_for_session(sdef, now=now)
    assert tail_reads  # the long gap went through the bounded tail read
    assert 0 < calls <= grown


def test_the_file_is_read_outside_the_cache_lock(home, tmp_path, monkeypatch):
    """The cache lock is held for lookups and publishes, not for the file
    reads behind them: another worker reading its own transcript must not wait
    on this one (claunch-0ephi.22.2)."""
    now = time.time()
    sdef = _claude_session(tmp_path, claude_tools(2, now - 60))
    held = []
    real_tail = ctxsize._tool_read_tail

    def probing_tail(*args, **kwargs):
        held.append(ctxsize._tool_reads_lock.locked())
        return real_tail(*args, **kwargs)

    monkeypatch.setattr(ctxsize, "_tool_read_tail", probing_tail)
    assert ctxsize.tool_calls_for_session(sdef, now=now) == 2
    assert held == [False]

    path = ctxsize.transcript_of(sdef)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(claude_tools(1, now - 10) + "\n")
    real_append = ctxsize._tool_read_appended

    def probing_append(*args, **kwargs):
        held.append(ctxsize._tool_reads_lock.locked())
        return real_append(*args, **kwargs)

    monkeypatch.setattr(ctxsize, "_tool_read_appended", probing_append)
    assert ctxsize.tool_calls_for_session(sdef, now=now) == 3
    assert held[-1] is False


# --------------------------------------------------------------------------- #
# the dsh reading: zstd JSONL events, disjoint token counts, request config
# --------------------------------------------------------------------------- #
DSH_MODEL = "accounts/fireworks/models/deepseek-v4p1-flash-1214"
DSH_CID = "dae63a13-e138-4d3b-9d20-934046195ff0"


def dsh_turn(*, fresh=0, read=0, write=0, out=0, model=DSH_MODEL,
             at_ms=1797506674101, source_model=True, usage=True):
    """One dsh ``assistant/message`` event as the v4 log writes it."""
    message = {
        "role": "assistant",
        "content": [{"type": "text", "text": "OK"}],
        "id": "85ca5dac-3f2a-4971-a60d-d03e2e5bb006",
    }
    if source_model:
        message["source"] = {
            "kind": "model",
            "provider": "claunch-profile",
            "model": model,
        }
    data = {"turn": 1, "step": 1, "message": message}
    if usage:
        token_usage = {
            "inputTokens": fresh,
            "outputTokens": out,
            "totalTokens": fresh + read + write + out,
        }
        if read:
            token_usage["cacheReadTokens"] = read
        if write:
            token_usage["cacheWriteTokens"] = write
        data["usage"] = token_usage
    return json.dumps({
        "type": "assistant/message",
        "seq": 17,
        "time": at_ms,
        "data": data,
    })


def dsh_header(model=DSH_MODEL, effort=None, at_ms=1797506672506):
    """One dsh ``request/header`` event for the next request."""
    config = {"provider": "claunch-profile", "model": model}
    if effort:
        config["reasoningEffort"] = effort
    return json.dumps({
        "type": "request/header",
        "seq": 12,
        "time": at_ms,
        "data": {
            "header": {"config": config},
            "reason": "initial",
        },
    })


def dsh_selection(model=DSH_MODEL, effort=None, at_ms=1797506672500):
    """One dsh ``model/selection`` event."""
    data = {"provider": "claunch-profile", "model": model}
    if effort:
        data["reasoningEffort"] = effort
    return json.dumps({
        "type": "model/selection",
        "seq": 11,
        "time": at_ms,
        "data": data,
    })


def dsh_session_header(cwd, cid=DSH_CID):
    return json.dumps({
        "type": "session",
        "version": 4,
        "id": cid,
        "createdAt": 1797506672388,
        "cwd": str(cwd),
        "isSeeded": False,
        "delegationDepth": 0,
    })


def write_dsh_log(path, *lines):
    import compression.zstd as zstd

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(zstd.compress(("\n".join(lines) + "\n").encode("utf-8")))
    return path


def _dsh_session(tmp_path, *lines, name="dsh-context", harness="dsh-acp",
                 cid=DSH_CID):
    """A dsh session whose log sits where DSH_HOME keeps it.

    The cwd is the drive root for the same reason the pi helper uses it: the
    project directory name encodes the whole cwd, so a tmp_path-based one
    would eat the Windows path limit. Nothing is written into the cwd.
    """
    cwd = pathlib.Path(tmp_path.drive + os.sep)
    prof = profile_mod.create(name)
    entry = harnesses.get(harness)
    assert entry is not None
    home = entry.profile_home(prof.config_dir)
    path = ctxsize.dsh_session_file(home, str(cwd), cid)
    write_dsh_log(path, dsh_session_header(cwd, cid), *lines)
    return SessionDef(
        name="dsh1",
        profile=f"{name}:{harness}",
        harness=harness,
        cwd=str(cwd),
        conversation_id=cid,
    )


def test_dsh_context_is_the_whole_input_side_however_it_was_billed():
    """input + cacheRead + cacheWrite are disjoint and add up; reasoning is
    already part of output and must not be counted again."""
    entry = json.loads(dsh_turn(fresh=1_988, read=12_160, write=128, out=210))
    entry["data"]["usage"]["reasoningTokens"] = 17
    got = ctxsize.dsh_usage_of(entry)
    assert got["tokens"] == 14_276
    assert (got["input"], got["cache_read"], got["cache_write"]) == (
        1_988, 12_160, 128,
    )
    assert got["output"] == 210
    assert got["model"] == DSH_MODEL
    assert got["at"] == "2026-12-17T11:24:34.101Z"
    assert "model_context_window" not in got


@pytest.mark.parametrize("entry", [
    {"type": "user/message", "data": {"content": []}},
    {"type": "assistant/message", "data": {"message": {"role": "assistant"}}},
    {"type": "assistant/message", "data": {"usage": "not a dict"}},
    {"type": "assistant/message", "data": {"usage": {"inputTokens": 0}}},
    {"type": "model/selection", "data": {"model": DSH_MODEL}},
])
def test_dsh_entries_that_hold_no_reading(entry):
    assert ctxsize.dsh_usage_of(entry) is None


def test_dsh_newest_turn_wins_and_output_is_read_from_zstd(tmp_path):
    path = write_dsh_log(
        tmp_path / "session.v4.jsonl.zstd",
        dsh_session_header("C:\\work"),
        dsh_header(effort="low"),
        dsh_turn(read=5_000, fresh=100, out=10),
        dsh_header(effort="high"),
        dsh_turn(read=12_160, fresh=1_988, write=128, out=29),
    )
    got = ctxsize.read_dsh_tail(path)
    assert got["tokens"] == 14_276
    assert got["output"] == 29
    assert got["model"] == DSH_MODEL
    assert got["effort"] == "high"


def test_dsh_model_and_effort_come_from_the_request_header(tmp_path):
    """The reading itself may carry only a message source; the header owns
    the model and reasoning effort of the request it produced."""
    path = write_dsh_log(
        tmp_path / "session.v4.jsonl.zstd",
        dsh_header(f"other-model", effort="medium"),
        dsh_turn(read=9_000, fresh=1_000, source_model=False),
    )
    got = ctxsize.read_dsh_tail(path)
    assert got["model"] == "other-model"
    assert got["effort"] == "medium"


def test_dsh_model_selection_is_the_fallback_without_a_header(tmp_path):
    path = write_dsh_log(
        tmp_path / "session.v4.jsonl.zstd",
        dsh_selection("selected-model", effort="low"),
        dsh_turn(read=7_000, fresh=500),
    )
    got = ctxsize.read_dsh_tail(path)
    assert got["model"] == "selected-model"
    assert got["effort"] == "low"


def test_a_newer_header_after_the_reading_is_not_paired_with_it(tmp_path):
    path = write_dsh_log(
        tmp_path / "session.v4.jsonl.zstd",
        dsh_header("turn-one-model", effort="low"),
        dsh_turn(read=4_000, fresh=100),
        dsh_header("next-turn-model", effort="high"),
    )
    got = ctxsize.read_dsh_tail(path)
    assert got["model"] == "turn-one-model"
    assert got["effort"] == "low"


def test_a_dsh_header_without_effort_reports_no_effort(tmp_path):
    """dsh omits an effort its adapter defaulted; absence stays absence."""
    path = write_dsh_log(
        tmp_path / "session.v4.jsonl.zstd",
        dsh_header(effort=None),
        dsh_turn(read=4_000, fresh=100),
    )
    got = ctxsize.read_dsh_tail(path)
    assert got["model"] == DSH_MODEL
    assert "effort" not in got


def test_a_dsh_session_is_read_through_its_profile_session_log(home, tmp_path):
    sdef = _dsh_session(
        tmp_path,
        dsh_header(effort="high"),
        dsh_turn(read=12_160, fresh=1_988, write=128, out=29),
    )

    got = ctxsize.for_session(sdef)

    assert got["tokens"] == 14_276
    assert got["model"] == DSH_MODEL
    assert got["effort"] == "high"
    assert ctxsize.transcript_of(sdef) is not None


def test_a_dsh_session_in_another_cwd_is_not_confused(home, tmp_path):
    sdef = _dsh_session(tmp_path, dsh_turn(read=10, fresh=90))
    elsewhere = SessionDef(
        name="dsh2",
        profile=sdef.profile,
        harness=sdef.harness,
        cwd=str(tmp_path / "elsewhere"),
        conversation_id=sdef.conversation_id,
    )
    assert ctxsize.for_session(elsewhere) is None


def test_a_dsh_session_without_a_log_yet_reads_as_not_known(home, tmp_path):
    cwd = pathlib.Path(tmp_path.drive + os.sep)
    prof = profile_mod.create("dsh-missing")
    sdef = SessionDef(
        name="dsh-missing",
        profile="dsh-missing:dsh-acp",
        harness="dsh-acp",
        cwd=str(cwd),
        conversation_id=DSH_CID,
    )
    assert prof.config_dir.is_dir()
    assert ctxsize.for_session(sdef) is None


def test_dsh_project_key_and_session_segment_match_dsh_encoding():
    assert ctxsize.dsh_project_key(
        r"F:\works\claude-launcher\.claude\worktrees\s1463-20261217-175611"
    ) == "--F-works-claude-launcher-.claude-worktrees-s1463-20261217-175611--"
    assert ctxsize.dsh_project_key("C:\\work\\a b") == "--C-work-a~0020b--"
    assert ctxsize.dsh_encode_segment(DSH_CID) == DSH_CID
    assert ctxsize.dsh_encode_segment("a/b") == "a~002Fb"


def test_dsh_corrupt_or_truncated_log_reads_as_none(tmp_path):
    path = tmp_path / "session.v4.jsonl.zstd"
    path.write_bytes(b"not a zstd frame")
    assert ctxsize.read_dsh_tail(path) is None

    path2 = tmp_path / "plain.jsonl.zstd"
    import compression.zstd as zstd

    raw = dsh_session_header("C:\\work") + "\n" + dsh_turn(read=100, fresh=10)
    packed = zstd.compress(raw.encode("utf-8"))
    path2.write_bytes(packed[: max(1, len(packed) // 2)])
    assert ctxsize.read_dsh_tail(path2) is None


def test_dsh_tool_calls_are_unknown_not_zero(home, tmp_path):
    sdef = _dsh_session(tmp_path, dsh_turn(read=100, fresh=10))
    assert ctxsize.tool_calls_for_session(sdef) is None


def test_dsh_series_limits_use_the_provider_declared_window(home, tmp_path):
    from claude_launcher import store

    sdef = _dsh_session(tmp_path, dsh_turn(read=100, fresh=10))
    store.update(
        lambda doc: doc.setdefault("providers", {}).update(
            {
                "fireworks": {
                    "endpoints": {"openai": "https://api.fireworks.ai/inference/v1"},
                    "models": {"default": DSH_MODEL},
                    "context_window": 131072,
                    "auto_compact_at": 90000,
                }
            }
        )
    )
    store.set_profile_field("dsh-context", "provider", "fireworks")
    reading = ctxsize.for_session(sdef)
    limits = ctxsize.series_limits(sdef, reading)
    assert limits["sides"] == [
        {"label": "dsh-context:dsh-acp", "window": 131072, "compact": 90000}
    ]
    assert limits["top"] == 131072
