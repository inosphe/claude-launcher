"""Per-request throughput records for API-key providers.

The pure parts (the SSE/JSON reader, the config switches, the session header,
the aggregation) are asserted directly. The part that earns its keep is the
end-to-end one: a real shim in front of a throwaway upstream that streams an
Anthropic-shaped (or, for the ``pi`` harness, an OpenAI-shaped) completion,
and a record with this session's name, its token counts and a TPS lands in
the launcher home.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from claude_launcher import (
    cli,
    credentials,
    harnesses,
    lineage,
    metering,
    pi_provider,
    profile,
    routing,
    runner,
    settings,
    store,
)


# --------------------------------------------------------------------------- #
# the reader
# --------------------------------------------------------------------------- #
def _sse(events):
    out = b""
    for ev in events:
        out += f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n".encode()
    return out


STREAM = [
    {
        "type": "message_start",
        "message": {
            "model": "deepseek-chat",
            "usage": {"input_tokens": 120, "cache_read_input_tokens": 30, "output_tokens": 1},
        },
    },
    {"type": "content_block_start", "index": 0},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hi"}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "!"}},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 40}},
    {"type": "message_stop"},
]


def _openai_sse(chunks):
    out = b""
    for ch in chunks:
        out += b"data: " + (ch if isinstance(ch, bytes) else json.dumps(ch).encode()) + b"\n\n"
    return out


def _oa(**kw):
    return {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "deepseek-flash", **kw}


OPENAI_STREAM = [
    _oa(choices=[{"index": 0, "delta": {"role": "assistant", "content": ""}}]),
    _oa(choices=[{"index": 0, "delta": {"content": "Hi"}}]),
    _oa(choices=[{"index": 0, "delta": {"content": "!"}, "finish_reason": "stop"}]),
    # the usage-only chunk a backend sends for stream_options.include_usage
    _oa(
        choices=[],
        usage={
            "prompt_tokens": 90,
            "completion_tokens": 25,
            "total_tokens": 115,
            "prompt_tokens_details": {"cached_tokens": 64},
        },
    ),
    b"[DONE]",
]


class _Headers(dict):
    def get(self, key, default=None):  # aiohttp headers are case-insensitive
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


def test_reader_follows_an_sse_stream_split_at_arbitrary_points():
    m = metering.Meter(session="s1", path="/v1/messages")
    m.headers(200, _Headers({"content-type": "text/event-stream"}))
    body = _sse(STREAM)
    for i in range(0, len(body), 7):  # chunks that cut events anywhere
        m.chunk(body[i:i + 7])
    rec = m.finish()
    assert rec["model"] == "deepseek-chat"
    assert rec["input_tokens"] == 120 and rec["cache_read"] == 30
    assert rec["output_tokens"] == 40  # message_delta overrides message_start's 1
    assert rec["stream"] is True and rec["counted"] is True
    assert rec["ttft_ms"] is not None and rec["tps"] is not None
    assert rec["session"] == "s1" and rec["status"] == 200


def _stream_record(events):
    m = metering.Meter(session="s1", path="/v1/messages")
    m.headers(200, _Headers({"content-type": "text/event-stream"}))
    m.chunk(_sse(events))
    return m.finish()


def test_a_complete_anthropic_stream_records_its_final_usage_and_stop():
    rec = _stream_record(STREAM)
    assert (rec["final_usage"], rec["message_stop"]) == (True, True)


def test_a_stream_cut_before_message_delta_says_so_on_the_record():
    """An output count of 0 left by ``message_start`` reads the same as an
    upstream that reported 0 in ``message_delta``; the two flags tell them
    apart (claunch-8jcu5.1)."""
    start = dict(STREAM[0], message=dict(STREAM[0]["message"], usage={
        "input_tokens": 120, "output_tokens": 0}))
    cut = _stream_record([start, STREAM[1], STREAM[2]])
    assert cut["output_tokens"] == 0
    assert (cut["final_usage"], cut["message_stop"]) == (False, False)

    zero = dict(STREAM[4], usage={"output_tokens": 0})
    reported = _stream_record([start, STREAM[1], STREAM[2], zero, STREAM[5]])
    assert reported["output_tokens"] == 0
    assert (reported["final_usage"], reported["message_stop"]) == (True, True)


def test_a_record_that_is_not_an_anthropic_stream_grows_no_framing_fields():
    m = metering.Meter(session="s1", path="/v1/chat/completions")
    m.headers(200, _Headers({"content-type": "text/event-stream"}))
    m.chunk(_openai_sse(OPENAI_STREAM))
    rec = m.finish()
    assert "final_usage" not in rec and "message_stop" not in rec


def test_reader_measures_time_to_first_token_from_the_first_delta():
    m = metering.Meter(session=None, path="/v1/messages")
    m.headers(200, _Headers({"content-type": "text/event-stream"}))
    m.chunk(_sse(STREAM[:2]))  # message_start + block start: no token yet
    assert m.first_token is None
    time.sleep(0.03)
    m.chunk(_sse(STREAM[2:3]))
    assert m.first_token is not None
    time.sleep(0.03)
    m.chunk(_sse(STREAM[3:]))
    rec = m.finish()
    assert rec["ttft_ms"] >= 25
    # 40 tokens over the ~30ms after the first token: well above 40 tok/s
    assert rec["tps"] > rec["tps_total"] > 0


def test_reader_reads_a_non_streamed_json_answer():
    m = metering.Meter(session="s2", path="/v1/messages")
    m.headers(200, _Headers({"content-type": "application/json"}))
    doc = {"model": "glm-5", "usage": {"input_tokens": 7, "output_tokens": 12}}
    raw = json.dumps(doc).encode()
    m.chunk(raw[:5])
    m.chunk(raw[5:])
    rec = m.finish()
    assert rec["stream"] is False
    assert rec["model"] == "glm-5" and rec["output_tokens"] == 12
    assert rec["ttfb_ms"] is not None
    assert rec["counted"] is True


def test_a_non_streamed_answer_reports_no_generation_rate(home):
    """The body arrives whole, so there is no generation to time.

    Dividing the token count by the sliver the finished body took to cross
    the socket is how a five-token answer was recorded as 26709 tok/s; the
    record says null instead. What every call does have is its own whole-call
    rate, and that is what a reader is shown.
    """
    m = metering.Meter(session="s2", path="/v1/messages")
    time.sleep(0.4)  # the upstream thinks, before a byte of body exists
    m.headers(200, _Headers({"content-type": "application/json"}))
    m.chunk(json.dumps({"model": "m", "usage": {"output_tokens": 5}}).encode())
    rec = m.finish()
    assert rec["stream"] is False and rec["streamed"] is False
    assert rec["tps"] is None and rec["counted"] is True
    assert rec["tps_total"] is not None and rec["tps_total"] < 100
    assert metering.generation_tps(rec) is None
    assert metering.reported_tps(rec) == rec["tps_total"]


def test_a_streamed_answer_keeps_its_generation_rate(home):
    m = metering.Meter(session="s1", path="/v1/messages")
    m.headers(200, _Headers({"content-type": "text/event-stream"}))
    for ev in STREAM:
        m.chunk(_sse([ev]))
        time.sleep(0.02)
    rec = m.finish()
    assert rec["stream"] is True and rec["streamed"] is True
    assert metering.generation_tps(rec) == rec["tps"]
    # The window is the span the content was seen over, and the rate is the
    # count divided by it. `generation_ms` is that window truncated to whole
    # milliseconds, so the rate falls in the band the truncation allows.
    ms = rec["generation_ms"]
    assert ms is not None and ms >= 20  # two 20ms sleeps, the second being content
    assert rec["output_tokens"] * 1000 / (ms + 1) < rec["tps"] <= rec["output_tokens"] * 1000 / ms


def test_the_shown_rate_is_the_whole_call_even_when_generation_was_timed(home):
    """One definition over every row, whatever the row's answer looked like.

    The generation rate is kept and reported as itself, but the number the
    rail shows is the whole call's -- otherwise a row whose answer streamed
    and a row whose answer did not would be showing two different
    measurements side by side, and a reader could not compare them.
    """
    m = metering.Meter(session="s1", path="/v1/messages")
    m.headers(200, _Headers({"content-type": "text/event-stream"}))
    for ev in STREAM:
        m.chunk(_sse([ev]))
        time.sleep(0.02)
    rec = m.finish()
    assert metering.generation_tps(rec) is not None
    assert metering.reported_tps(rec) == rec["tps_total"]
    assert rec["tps_total"] < rec["tps"]  # the wait for the first token is inside it
    assert metering.reported_tps({"stream": False, "output_tokens": 5, "tps_total": 2.0}) == 2.0


def test_content_that_arrived_in_one_read_has_no_generation_rate(home):
    """A streamed answer can still be untimeable, and says so the same way.

    Every event of the answer, deltas included, arrives in a single read --
    what a backend that generates and then flushes looks like from here. The
    content was never observed to take any time, so the window is zero and
    dividing by it invents a rate; the record reports none. This is the shape
    behind the recorded 435483 tok/s.
    """
    m = metering.Meter(session="s1", path="/v1/messages")
    m.headers(200, _Headers({"content-type": "text/event-stream"}))
    m.chunk(_sse(STREAM))  # the whole answer, one read
    rec = m.finish()
    assert rec["stream"] is True and rec["streamed"] is True
    assert rec["tps"] is None and rec["generation_ms"] is None
    assert metering.generation_tps(rec) is None
    assert metering.reported_tps(rec) == rec["tps_total"]


def test_a_record_written_before_the_fix_is_read_by_its_own_shape(home):
    """The inflated numbers are still in the old records; the reader ignores them.

    Two residues have to be turned away and neither can be recognised by the
    presence of ``tps``: the records of answers that did not stream, whose
    denominator was the socket rather than the model, and the records of
    answers whose content arrived in one read. Reading is decided from the
    record's own shape, so none of them needs a rewrite. A record that says
    nothing either way keeps its generation rate.
    """
    whole = {"stream": False, "output_tokens": 5, "tps": 26709.41, "tps_total": 0.98}
    assert metering.generation_tps(whole) is None
    assert metering.reported_tps(whole) == 0.98
    # A record with no `stream` at all is read as one that did not stream.
    assert metering.generation_tps({"output_tokens": 5, "tps": 99.0}) is None
    # Streamed, but the call did not outlast its own ttft: the window the rate
    # was divided by is inside the rounding error of the two fields that record
    # it, so the rate is not one the record establishes.
    flushed = {"stream": True, "output_tokens": 27, "tps": 435483.83,
               "tps_total": 10.49, "total_ms": 2575, "ttft_ms": 2575}
    assert metering.generation_tps(flushed) is None
    # One millisecond of difference is still rounding; two establish a window.
    assert metering.generation_tps({**flushed, "ttft_ms": 2574}) is None
    assert metering.generation_tps({**flushed, "ttft_ms": 2500}) == 435483.83
    s = metering.summarize([whole, flushed, {"stream": True, "output_tokens": 5, "tps": 50.0,
                                             "tps_total": 40.0, "generation_ms": 200}])
    # The shown rates include every counted call, and none of them is 435483.
    assert s["counted"] == 3 and s["tps_max"] == 40.0
    # The generation median is over the one call that has a generation rate.
    assert s["generation_n"] == 1 and s["generation_median"] == 50.0


def test_a_final_event_with_no_blank_line_is_read_at_finish(home):
    """The last event of a stream often arrives without its blank line."""
    m = metering.Meter(session="s1", path="/v1/messages")
    m.headers(200, _Headers({"content-type": "text/event-stream"}))
    m.chunk(_sse(STREAM[:3]))  # through the first content delta
    time.sleep(0.03)
    m.chunk(_sse([STREAM[3]]))  # the second content delta, terminated
    tail = _sse([STREAM[4], STREAM[5]])
    m.chunk(tail[:-2])  # the closing events, with no blank line after them
    assert m._sse_tail.strip()
    rec = m.finish()
    assert rec["output_tokens"] == 40  # message_delta in the tail was read
    assert rec["tps"] is not None and rec["generation_ms"] >= 25


def test_reader_follows_an_openai_chat_completion_stream():
    m = metering.Meter(session="s1", path="/v1/chat/completions")
    m.headers(200, _Headers({"content-type": "text/event-stream"}))
    m.chunk(_openai_sse(OPENAI_STREAM[:1]))  # role-only delta: no token yet
    assert m.first_token is None
    body = _openai_sse(OPENAI_STREAM[1:])
    for i in range(0, len(body), 5):
        m.chunk(body[i:i + 5])
    rec = m.finish()
    assert rec["model"] == "deepseek-flash"
    assert rec["input_tokens"] == 90 and rec["cache_read"] == 64
    assert rec["cache_write"] is None  # OpenAI has no such count
    assert rec["output_tokens"] == 25 and rec["counted"] is True
    assert rec["stream"] is True and rec["ttft_ms"] is not None and rec["tps"]


def test_reader_leaves_an_openai_stream_without_usage_uncounted():
    m = metering.Meter(session=None, path="/v1/chat/completions")
    m.headers(200, _Headers({"content-type": "text/event-stream"}))
    m.chunk(_openai_sse(OPENAI_STREAM[:3] + [b"[DONE]"]))  # no include_usage
    rec = m.finish()
    assert rec["model"] == "deepseek-flash"
    assert rec["output_tokens"] is None and rec["counted"] is False
    assert rec["ttft_ms"] is not None  # timing is still there


def test_reader_reads_a_non_streamed_openai_answer():
    m = metering.Meter(session="s2", path="/v1/chat/completions")
    m.headers(200, _Headers({"content-type": "application/json"}))
    doc = {
        "object": "chat.completion",
        "model": "glm-5",
        "choices": [{"message": {"role": "assistant", "content": "x"}}],
        "usage": {"prompt_tokens": 7, "completion_tokens": 12},
    }
    m.chunk(json.dumps(doc).encode())
    rec = m.finish()
    assert rec["stream"] is False
    assert rec["model"] == "glm-5" and rec["output_tokens"] == 12 and rec["input_tokens"] == 7
    assert rec["cache_read"] is None and rec["counted"] is True


def test_reader_records_a_compressed_or_error_body_without_counts():
    m = metering.Meter(session=None, path="/v1/messages")
    m.headers(200, _Headers({"content-type": "application/json", "content-encoding": "gzip"}))
    m.chunk(b"\x1f\x8b garbage")
    rec = m.finish()
    assert rec["counted"] is False and rec["tps"] is None
    assert rec["total_ms"] >= 0

    m = metering.Meter(session=None, path="/v1/messages")
    m.headers(429, _Headers({"content-type": "application/json"}))
    m.chunk(b'{"type":"error","error":{"type":"rate_limit_error"}}')
    rec = m.finish()
    assert rec["status"] == 429 and rec["counted"] is False


# --------------------------------------------------------------------------- #
# the error an answer carried inside itself (claunch-waakh.1)
# --------------------------------------------------------------------------- #
def test_reader_keeps_the_error_a_200_answer_ended_with():
    """A backend that answers 200 and then sends an error event has no failing
    status to report -- the harness shows the session a plain "API error" and
    the status says the call went through. The record keeps the error itself,
    which is the only place the cause survives.
    """
    m = metering.Meter(session="s1", path="/v1/messages")
    m.headers(200, _Headers({"content-type": "text/event-stream"}))
    m.chunk(b'event: error\n'
            b'data: {"type":"error","error":{"type":"overloaded_error",'
            b'"message":"Overloaded"}}\n\n')
    rec = m.finish()
    assert rec["status"] == 200
    assert rec["streamed"] is False and rec["counted"] is False
    assert rec["error"] == {"type": "overloaded_error", "message": "Overloaded"}


def test_reader_keeps_the_error_behind_a_failing_status():
    """A 429 that explains itself in the body keeps both facts: the status the
    shim forwarded and the backend's own words (a real record shape from
    2026-10-21 carries `status: 429, counted: false, tps: null`)."""
    m = metering.Meter(session="s1", path="/v1/messages")
    m.headers(429, _Headers({"content-type": "application/json"}))
    m.chunk(json.dumps({"type": "error", "error": {
        "type": "rate_limit_error", "message": "rate limit exceeded, retry in 30s",
    }}).encode())
    rec = m.finish()
    assert rec["status"] == 429 and rec["counted"] is False
    assert rec["error"] == {"type": "rate_limit_error",
                            "message": "rate limit exceeded, retry in 30s"}


def test_a_call_that_went_through_records_no_error():
    m = metering.Meter(session="s1", path="/v1/messages")
    m.headers(200, _Headers({"content-type": "application/json"}))
    m.chunk(json.dumps({"model": "m", "usage": {"input_tokens": 3,
                                                "output_tokens": 4}}).encode())
    rec = m.finish()
    assert rec["error"] is None and rec["counted"] is True


def test_the_error_message_is_kept_short():
    """A gateway that answers with an HTML page must not put it in a line the
    dashboard rewrites four times a second."""
    m = metering.Meter(session="s1", path="/v1/messages")
    m.headers(500, _Headers({"content-type": "application/json"}))
    m.chunk(json.dumps({"error": {"message": "x" * 900}}).encode())
    err = m.finish()["error"]
    assert len(err["message"]) == metering.ERROR_MESSAGE_LIMIT


# --------------------------------------------------------------------------- #
# the budget warning a gateway sends in a response header (claunch-smlcx.3)
# --------------------------------------------------------------------------- #
def test_the_budget_warning_a_gateway_sent_is_kept_in_the_record():
    """The warning rides on the response header. The shim forwards the
    response untouched and keeps nothing of it, so once the call is over the
    record is the only place the account's own notice still exists."""
    m = metering.Meter(session="s1", path="/v1/messages")
    m.headers(200, _Headers({"content-type": "application/json",
                             "X-OG-Budget-Warn": "  80% of budget used "}))
    m.chunk(json.dumps({"model": "m", "usage": {"input_tokens": 3,
                                                "output_tokens": 4}}).encode())

    assert m.finish()["budget_warn"] == "80% of budget used"


def test_a_response_without_the_warning_grows_no_field():
    """Every other record keeps the shape it had: "no warning" is the absence
    of the key, not a null a reader has to tell apart from an empty one."""
    m = metering.Meter(session="s1", path="/v1/messages")
    m.headers(200, _Headers({"content-type": "application/json"}))
    m.chunk(json.dumps({"model": "m", "usage": {"input_tokens": 3,
                                                "output_tokens": 4}}).encode())

    assert "budget_warn" not in m.finish()


def test_a_budget_warning_value_is_kept_short():
    """Same reasoning as the error message: the value lands on a line the
    dashboard rewrites several times a second."""
    m = metering.Meter(session="s1", path="/v1/messages")
    m.headers(200, _Headers({"content-type": "application/json",
                             "x-og-budget-warn": "x" * 900}))

    assert len(m.finish()["budget_warn"]) == metering.BUDGET_WARN_VALUE_LIMIT


def test_session_summary_carries_the_last_calls_error(home):
    """The row's `error` is the same call's status read beside it -- a 200
    that failed says so through this field and nowhere else."""
    metering.append("fp1", _rec(session="s1", tps=40.0, ts=_ago(21)))
    metering.append("fp1", _rec(session="s1", tps=None, counted=False, status=429,
                                 output_tokens=None,
                                 error={"type": "rate_limit_error"},
                                 ts=_ago(20)))
    got = metering.session_summary("s1")
    assert got["status"] == 429
    assert got["error"] == {"type": "rate_limit_error"}
    # A record written before the field existed carries no error at all.
    metering.append("fp1", _rec(session="s2", tps=40.0, ts=_ago(20)))
    assert metering.session_summary("s2")["error"] is None


# --------------------------------------------------------------------------- #
# config switches and the session header
# --------------------------------------------------------------------------- #
def test_metering_is_on_unless_switched_off(home, monkeypatch):
    monkeypatch.delenv("CLAUNCH_METERING", raising=False)
    assert metering.enabled({}) is True
    assert metering.enabled({"metering": False}) is False
    assert metering.enabled({"metering": {"enabled": False}}) is False
    doc = {"providers": {"a": {"metering": False}, "b": {}}}
    assert metering.provider_enabled("a", doc) is False
    assert metering.provider_enabled("b", doc) is True
    assert metering.provider_enabled("b", {"metering": False, "providers": {"b": {}}}) is False
    monkeypatch.setenv("CLAUNCH_METERING", "0")
    assert metering.enabled({}) is False
    monkeypatch.setenv("CLAUNCH_METERING", "1")
    assert metering.enabled({"metering": False}) is True


def test_session_url_names_the_session_in_the_path_and_replaces_an_old_name():
    base = routing.local_url(routing.candidate_ports(routing.fingerprint("https://u/", {}))[0])
    named = routing.session_url(base, "s9")
    assert named == base + "s/s9/"  # Claude's base URL keeps its slash
    assert routing.session_url(named, "s10") == base + "s/s10/"
    assert routing.session_url(base.rstrip("/"), "s9") == base + "s/s9"  # Pi's has none
    assert routing.is_shim_url(named)


def test_split_session_path_reads_the_prefix_and_leaves_other_paths_alone():
    assert routing.split_session_path("/s/s1/v1/messages") == ("s1", "/v1/messages")
    assert routing.split_session_path("/s/s1/chat/completions") == ("s1", "/chat/completions")
    assert routing.split_session_path("/s/a%20b/v1/messages") == ("a b", "/v1/messages")
    assert routing.split_session_path("/v1/messages") == (None, "/v1/messages")
    assert routing.split_session_path("/s//v1") == (None, "/s//v1")


def test_fork_affinity_is_separate_from_the_calling_session_and_does_not_leak():
    base = routing.local_url(routing.candidate_ports(routing.fingerprint("https://u/", {}))[0])
    named = routing.session_url(base, "fork", affinity="parent / root")
    from urllib.parse import urlsplit

    assert routing.split_session_route(urlsplit(named).path + "v1/messages") == (
        "fork", "parent / root", "/v1/messages")
    assert routing.session_url(named, "fork") == named
    assert routing.session_url(named, "unrelated") == base + "s/unrelated/"
    env = {"ANTHROPIC_BASE_URL": named}
    routing.apply_session(env, "fork")
    assert env["ANTHROPIC_BASE_URL"] == named
    routing.apply_session(env, "unrelated")
    assert env["ANTHROPIC_BASE_URL"] == base + "s/unrelated/"


def test_apply_session_rewrites_only_shim_base_urls():
    shim = routing.local_url(routing.candidate_ports(routing.fingerprint("https://u/", {}))[0])
    env = {"ANTHROPIC_BASE_URL": shim, pi_provider.ENV_BASE_URL: "https://direct.example"}
    routing.apply_session(env, "s9")
    assert env["ANTHROPIC_BASE_URL"] == shim + "s/s9/"
    assert env[pi_provider.ENV_BASE_URL] == "https://direct.example"
    env = {"ANTHROPIC_BASE_URL": shim}
    routing.apply_session(env, None)
    assert env["ANTHROPIC_BASE_URL"] == shim


def test_is_shim_url_recognises_only_the_shim_window():
    fp = routing.fingerprint("https://u/", {})
    assert routing.is_shim_url(routing.local_url(routing.candidate_ports(fp)[0]))
    assert not routing.is_shim_url("http://127.0.0.1:8080/")
    assert not routing.is_shim_url("https://api.deepseek.com/anthropic")
    assert not routing.is_shim_url(None)


# --------------------------------------------------------------------------- #
# routing.apply: which providers go through a shim, and what a failure means
# --------------------------------------------------------------------------- #
def _doc(**entry):
    return {"providers": {"deepseek": {"env": {"ANTHROPIC_BASE_URL": "https://d/anthropic"}, **entry}}}


@pytest.fixture
def metering_on(monkeypatch):
    monkeypatch.setenv("CLAUNCH_METERING", "1")


def test_apply_fronts_an_api_key_provider_with_a_metering_shim(monkeypatch, metering_on):
    seen = []
    monkeypatch.setattr(
        routing, "ensure_shim", lambda upstream, block, provider=None: seen.append((upstream, block)) or "http://127.0.0.1:31600/"
    )
    env = {"ANTHROPIC_BASE_URL": "https://d/anthropic"}
    routing.apply(env, "deepseek", _doc())
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:31600/"
    assert seen == [("https://d/anthropic", {})]


def test_apply_leaves_a_provider_alone_when_metering_is_off(monkeypatch):
    monkeypatch.delenv("CLAUNCH_METERING", raising=False)  # the config decides
    monkeypatch.setattr(routing, "ensure_shim", lambda *_: pytest.fail("no shim expected"))
    env = {"ANTHROPIC_BASE_URL": "https://d/anthropic"}
    routing.apply(env, "deepseek", _doc(metering=False))  # one provider opted out
    assert env["ANTHROPIC_BASE_URL"] == "https://d/anthropic"
    doc = _doc()
    doc["metering"] = False  # or the whole feature
    routing.apply(env, "deepseek", doc)
    assert env["ANTHROPIC_BASE_URL"] == "https://d/anthropic"
    monkeypatch.setenv("CLAUNCH_METERING", "0")  # or this process
    routing.apply(env, "deepseek", _doc())
    assert env["ANTHROPIC_BASE_URL"] == "https://d/anthropic"


def test_apply_without_a_base_url_is_a_no_op_for_metering_only(metering_on):
    env = {}
    routing.apply(env, "deepseek", {"providers": {"deepseek": {}}})
    assert "ANTHROPIC_BASE_URL" not in env


def test_a_metering_shim_that_will_not_start_falls_back_to_the_upstream(monkeypatch, capsys, metering_on):
    def _boom(*_):
        raise routing.RoutingError("port window exhausted")

    monkeypatch.setattr(routing, "ensure_shim", _boom)
    env = {"ANTHROPIC_BASE_URL": "https://d/anthropic"}
    routing.apply(env, "deepseek", _doc())
    assert env["ANTHROPIC_BASE_URL"] == "https://d/anthropic"
    assert "no TPS records" in capsys.readouterr().err


def test_a_routing_shim_that_will_not_start_still_fails_the_launch(monkeypatch, metering_on):
    def _boom(*_):
        raise routing.RoutingError("port window exhausted")

    monkeypatch.setattr(routing, "ensure_shim", _boom)
    env = {"ANTHROPIC_BASE_URL": "https://d/anthropic"}
    with pytest.raises(routing.RoutingError):
        routing.apply(env, "deepseek", _doc(routing={"order": ["x"]}))


def _pi_profile(home, base="https://omlx.example/"):
    p = profile.create("omlx")
    store.update(
        lambda doc: doc.setdefault("providers", {}).update(
            {"omlx": {"env": {"ANTHROPIC_BASE_URL": base, "ANTHROPIC_MODEL": "solar-main"}}}
        )
    )
    store.set_profile_field(p.name, "provider", "omlx")
    credentials.save_token(p, "stored-omlx-token")
    return profile.require_selector("omlx:pi")


def test_pi_projection_goes_through_the_metering_shim_and_asks_for_stream_usage(home, monkeypatch, metering_on):
    seen = []
    shim_url = routing.local_url(routing.candidate_ports(routing.fingerprint("https://omlx.example", {}))[0])
    monkeypatch.setattr(routing, "ensure_shim", lambda upstream, block, provider=None: seen.append((upstream, block)) or shim_url)
    p = _pi_profile(home)
    env = runner.harness_child_env(p, harnesses.get("pi"), base_env={})
    # the upstream the shim fronts is the declared OpenAI root; Pi gets
    # the shim without a trailing slash (its client appends /chat/completions)
    assert seen == [("https://omlx.example", {})]
    assert env[pi_provider.ENV_BASE_URL] == shim_url.rstrip("/")
    assert env[pi_provider.ENV_STREAM_USAGE] == "1"
    assert pi_provider.ENV_HEADERS not in env  # only the daemon names a session
    # metering off: the direct URL, and no usage request either
    monkeypatch.setenv("CLAUNCH_METERING", "0")
    env = runner.harness_child_env(p, harnesses.get("pi"), base_env={})
    assert env[pi_provider.ENV_BASE_URL] == "https://omlx.example"
    assert pi_provider.ENV_STREAM_USAGE not in env


def test_pi_extension_registers_the_headers_and_the_usage_flag():
    extension = pi_provider.extension_path().read_text(encoding="utf-8")
    assert 'env[`${prefix}STREAM_USAGE`] === "1"' in extension
    assert "env[`${prefix}HEADERS`]" in extension
    assert "...(headers ? { headers } : {})" in extension


def test_merge_body_with_an_empty_spec_is_the_identity():
    raw = b'{"model":"m"}'
    assert routing.merge_body(raw, {}) is raw


# --------------------------------------------------------------------------- #
# records and the aggregation `claunch tps` prints
# --------------------------------------------------------------------------- #
def _ago(secs):
    """A record timestamp ``secs`` seconds in the past, in the shim's format.

    ``session_summary``'s window is bounded in time, so how old a record is
    is part of what these tests assert. A literal date cannot say that: it is
    a fixed distance from whenever the suite happens to run, and every such
    record reads as idle.
    """
    return time.strftime(metering.TS_FORMAT, time.localtime(time.time() - secs))


def _rec(**kw):
    base = {
        "ts": _ago(0), "session": "s1", "model": "m", "status": 200,
        # The call's own path: the cache ratio reads the input counts'
        # meaning off it (prompt_tokens), so a record without one has no
        # ratio at all.
        "path": "/v1/messages",
        "output_tokens": 100, "input_tokens": 10, "cache_read": 0, "stream": True,
        "ttft_ms": 200, "tps": 50.0, "tps_total": 40.0, "counted": True,
    }
    base.update(kw)
    return base


def test_records_append_load_filter_and_summarize(home):
    metering.append("fp1", _rec(), upstream="https://d/")
    metering.append("fp1", _rec(session="s2", tps=70.0, ttft_ms=400, model="n"), upstream="https://d/")
    metering.append("fp2", _rec(session="s1", tps=None, counted=False, output_tokens=None), upstream="https://e/")
    assert len(metering.load()) == 3
    assert [r["session"] for r in metering.load(session="s2")] == ["s2"]
    assert len(metering.load(upstream="e/")) == 1
    assert len(metering.load(limit=2)) == 2
    s = metering.summarize(metering.load())
    assert s["requests"] == 3 and s["counted"] == 2
    # The shown rates are the whole-call ones. The third call was never counted
    # (no output count), so it has no rate either; the two that do are both 40.0.
    assert s["tps_median"] == 40.0 and s["tps_min"] == 40.0 and s["tps_max"] == 40.0
    # The same two calls' own generation rates are kept in their own column.
    assert s["generation_n"] == 2 and s["generation_median"] == 60.0
    assert s["ttft_ms_median"] == 200
    assert s["output_tokens"] == 200
    assert set(metering.by_key(metering.load(), "model")) == {"m", "n"}
    assert metering.clear() == 2
    assert metering.load() == []


def test_cli_tps_prints_the_summary_and_the_last_rows(home, capsys):
    metering.append("fp1", _rec(), upstream="https://d/")
    assert cli.main(["tps"]) == 0
    out = capsys.readouterr().out
    assert "requests 1 (counted 1)" in out
    assert "tps median 40.0" in out  # the whole-call rate the record carries
    assert "s1" in out and "last 10:" in out
    assert cli.main(["tps", "--json", "-n", "0"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["tps"] == 50.0
    assert cli.main(["tps", "--session", "nobody"]) == 0
    assert "no records yet" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# end to end: a real shim, a streamed answer, a record with the session name
# --------------------------------------------------------------------------- #
class _Upstream:
    def __init__(self):
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_POST(self):
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append({"path": self.path, "body": body, "headers": dict(self.headers)})
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("transfer-encoding", "chunked")
                self.end_headers()
                if self.path.endswith("/chat/completions"):
                    pieces = [_openai_sse([ch]) for ch in OPENAI_STREAM]
                else:
                    pieces = [_sse([ev]) for ev in STREAM]
                for chunk in pieces:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    self.wfile.flush()
                    time.sleep(0.01)
                self.wfile.write(b"0\r\n\r\n")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}/anthropic/"

    @property
    def openai_url(self):
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def upstream():
    s = _Upstream()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture
def shims(home, monkeypatch):
    monkeypatch.setenv("CLAUNCH_METERING", "1")  # conftest turns it off by default
    monkeypatch.setattr(routing, "_OWNER", True)  # standing in for the daemon
    yield
    routing.stop()


def _assert_generation_rate_is_consistent(rec):
    """A generation rate exists only when the body was observed arriving in
    more than one read.

    ``metering.Meter.finish`` reports no rate and no window when all the
    content arrived in one read -- there is no interval to divide by, and
    inventing one is what once recorded a 27-token answer at 435483 tok/s.
    ``_Upstream`` paces its chunks with a sleep, but a loaded machine can still
    hand the shim the whole body in a single read, so demanding a rate here
    made these tests fail in sweeps and under ``-n`` (claunch-trh9f.17.1.1,
    and the same shape as claunch-yzroa). Assert that the record's pair is
    consistent, and keep the whole-call rate, which always exists.
    """
    assert rec["ttft_ms"] is not None
    assert rec["tps_total"] and rec["tps_total"] > 0
    if rec["tps"] is None:
        assert rec["generation_ms"] is None
    else:
        # ``generation_ms`` is ``int(gen_s * 1000)``, so a sub-millisecond
        # window rounds to 0 while the rate is real: check presence, not > 0.
        assert rec["generation_ms"] is not None
        assert rec["tps"] > 0


def _wait_for_record(fp, n=1, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        recs = [r for r in metering.load() if r["fingerprint"] == fp]
        if len(recs) >= n:
            return recs
        time.sleep(0.05)
    raise AssertionError("no metering record appeared")


@pytest.mark.slow_shim
def test_a_metering_shim_takes_the_session_off_the_path_and_records_it(home, upstream, shims):
    base = routing.session_url(routing.ensure_shim(upstream.url, {}), "s1")
    fp = routing.fingerprint(upstream.url, {})
    req = urllib.request.Request(
        base + "v1/messages",
        data=json.dumps({"model": "m", "stream": True}).encode(),
        headers={"content-type": "application/json", "x-api-key": "sk-test"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        assert b"message_stop" in resp.read()
    # the upstream sees its own path, with no trace of the session prefix
    assert upstream.requests[-1]["path"] == "/anthropic/v1/messages"
    (rec,) = _wait_for_record(fp)
    assert rec["session"] == "s1" and rec["path"] == "/v1/messages"


@pytest.mark.slow_shim
def test_a_metering_shim_still_reads_the_legacy_session_header(home, upstream, shims):
    # A session launched before the path prefix existed names itself in a
    # header; the shim reads it during the changeover and strips it.
    base = routing.ensure_shim(upstream.url, {})
    fp = routing.fingerprint(upstream.url, {})
    req = urllib.request.Request(
        base + "v1/messages",
        data=json.dumps({"model": "m", "stream": True}).encode(),
        headers={
            "content-type": "application/json",
            "accept-encoding": "gzip",
            "X-Claunch-Session": "s77",
            "x-api-key": "sk-test",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        streamed = resp.read()
    assert b"message_stop" in streamed  # the client got the whole stream
    # the upstream never saw our header, and was asked for a plain body
    seen = {k.lower(): v for k, v in upstream.requests[-1]["headers"].items()}
    assert "x-claunch-session" not in seen
    assert seen.get("accept-encoding") == "identity"
    assert seen.get("x-api-key") == "sk-test"
    assert json.loads(upstream.requests[-1]["body"]) == {"model": "m", "stream": True}
    (rec,) = _wait_for_record(fp)
    assert rec["session"] == "s77"
    assert rec["model"] == "deepseek-chat"
    assert rec["output_tokens"] == 40 and rec["input_tokens"] == 120
    _assert_generation_rate_is_consistent(rec)
    assert rec["upstream"] == upstream.url
    assert rec["stream"] is True and rec["status"] == 200


@pytest.mark.slow_shim
def test_a_metering_shim_records_an_openai_completion_the_way_pi_sends_it(home, upstream, shims):
    base = pi_provider.fronted_base_url(upstream.openai_url, "omlx")
    assert routing.is_shim_url(base) and not base.endswith("/")
    fp = routing.fingerprint(upstream.openai_url, {})
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps({"model": "m", "stream": True, "stream_options": {"include_usage": True}}).encode(),
        headers={
            "content-type": "application/json",
            "accept-encoding": "gzip",
            "X-Claunch-Session": "s78",
            "authorization": "Bearer sk-test",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        streamed = resp.read()
    assert b"[DONE]" in streamed
    seen = {k.lower(): v for k, v in upstream.requests[-1]["headers"].items()}
    assert upstream.requests[-1]["path"] == "/v1/chat/completions"
    assert "x-claunch-session" not in seen
    assert seen.get("accept-encoding") == "identity"
    assert seen.get("authorization") == "Bearer sk-test"
    (rec,) = _wait_for_record(fp)
    assert rec["session"] == "s78" and rec["path"] == "/chat/completions"
    assert rec["model"] == "deepseek-flash"
    assert rec["output_tokens"] == 25 and rec["input_tokens"] == 90 and rec["cache_read"] == 64
    _assert_generation_rate_is_consistent(rec)
    assert rec["upstream"] == upstream.openai_url


@pytest.mark.slow_shim
def test_child_env_of_an_api_key_provider_points_at_a_metering_shim(home, upstream, shims, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)  # a run outside a session

    def _mutate(doc):
        doc["providers"] = {
            "deepseek": {"env": {"ANTHROPIC_BASE_URL": upstream.url, "ANTHROPIC_AUTH_TOKEN": "sk-x"}}
        }

    store.update(_mutate)
    p = profile.create("work")
    credentials.save_token(p, "sk-stored")
    store.set_profile_field("work", "provider", "deepseek")
    env = runner.child_env(p, with_token=True)
    assert env["ANTHROPIC_BASE_URL"] == routing.ensure_shim(upstream.url, {})
    assert routing.is_shim_url(env["ANTHROPIC_BASE_URL"])
    assert env["ANTHROPIC_AUTH_TOKEN"] == "sk-stored"
    # the OAuth route is never fronted
    # a run from inside a managed session meters under that session
    monkeypatch.setenv("CLAUNCH_SESSION", "s5")
    env = runner.child_env(p, with_token=True)
    assert env["ANTHROPIC_BASE_URL"] == routing.session_url(routing.ensure_shim(upstream.url, {}), "s5")
    # the OAuth route is never fronted
    store.set_profile_field("work", "provider", "default")
    env = runner.child_env(p, with_token=True)
    assert not routing.is_shim_url(env.get("ANTHROPIC_BASE_URL"))


# --------------------------------------------------------------------------- #
# the daemon names the session in the requests it launches
# --------------------------------------------------------------------------- #
def test_daemon_launch_names_the_session_in_the_shim_url_and_sets_no_header(home, tmp_path, monkeypatch, metering_on):
    from claude_launcher.daemon import harness
    from claude_launcher.daemon.session import SessionDef

    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    # ``build_command`` builds the child env from ``os.environ``, and a
    # metering-on managed session exports its own ``ANTHROPIC_CUSTOM_HEADERS``
    # (the daemon injects it). Without this the "not in env" assertion below
    # measures the shell the suite happens to run in, not what the daemon
    # injects.
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    shim_url = routing.local_url(routing.candidate_ports(routing.fingerprint("https://d/anthropic", {}))[0])
    monkeypatch.setattr(routing, "ensure_shim", lambda upstream, block, provider=None: shim_url)

    def _mutate(doc):
        doc["providers"] = {
            "deepseek": {"env": {"ANTHROPIC_BASE_URL": "https://d/anthropic", "ANTHROPIC_AUTH_TOKEN": "sk-x"}}
        }

    store.update(_mutate)
    p = profile.create("work")
    credentials.save_token(p, "sk-stored")
    store.set_profile_field("work", "provider", "deepseek")
    sdef = harness.normalize(SessionDef(name="s42", profile="work", cwd=str(tmp_path)))
    _, env, _ = harness.build_command(sdef)
    assert env["ANTHROPIC_BASE_URL"] == shim_url + "s/s42/"
    assert env["CLAUNCH_SESSION"] == "s42"
    assert "ANTHROPIC_CUSTOM_HEADERS" not in env

    # metering off: direct upstream, and no session prefix on it
    monkeypatch.setenv("CLAUNCH_METERING", "0")
    _, env, _ = harness.build_command(sdef)
    assert env["ANTHROPIC_BASE_URL"] == "https://d/anthropic"
    assert "ANTHROPIC_CUSTOM_HEADERS" not in env


def test_daemon_pi_launch_names_the_session_in_the_shim_url(home, tmp_path, monkeypatch, metering_on):
    import sys

    from claude_launcher.daemon import harness
    from claude_launcher.daemon.session import SessionDef

    # Same ambient leak as the test above. This one currently passes with the
    # variable set as well -- ``finalize_harness_env`` drops ``ANTHROPIC_*``
    # for a declared (non-builtin) harness -- so the line is here to keep the
    # assertion hermetic rather than to repair a live failure.
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    shim_url = routing.local_url(routing.candidate_ports(routing.fingerprint("https://omlx.example", {}))[0])
    monkeypatch.setattr(routing, "ensure_shim", lambda upstream, block, provider=None: shim_url)
    # a declared pi-adapter harness pointed at an executable that exists
    store.update(
        lambda doc: doc.setdefault("harnesses", {}).update(
            {
                "keyed": {
                    "command": sys.executable,
                    "auth": "api-key",
                    "token_env": "KEYED_API_KEY",
                    "home_env": "KEYED_HOME",
                    "provider_adapter": "pi",
                }
            }
        )
    )
    p = profile.create("work")
    lineage.set_harness(p, "keyed")
    credentials.save_token(p, "provider-secret")
    store.update(
        lambda doc: doc.setdefault("providers", {}).update(
            {"omlx": {"env": {"ANTHROPIC_BASE_URL": "https://omlx.example/", "ANTHROPIC_MODEL": "solar-main"}}}
        )
    )
    store.set_profile_field("work", "provider", "omlx")
    sdef = harness.normalize(SessionDef(name="s43", profile="work:keyed", cwd=str(tmp_path)))
    _, env, _ = harness.build_command(sdef)
    assert env[pi_provider.ENV_BASE_URL] == shim_url + "s/s43"
    assert env[pi_provider.ENV_STREAM_USAGE] == "1"
    assert pi_provider.ENV_HEADERS not in env
    assert "ANTHROPIC_CUSTOM_HEADERS" not in env  # that one is Claude Code's

    monkeypatch.setenv("CLAUNCH_METERING", "0")
    _, env, _ = harness.build_command(sdef)
    assert env[pi_provider.ENV_BASE_URL] == "https://omlx.example"
    assert pi_provider.ENV_HEADERS not in env and pi_provider.ENV_STREAM_USAGE not in env


# --------------------------------------------------------------------------- #
# what the web UI shows: a session's latest throughput
# --------------------------------------------------------------------------- #
def test_session_summary_is_the_last_call_plus_a_rolling_median(home):
    for i in range(12):
        metering.append("fp1", _rec(session="s1", tps=10.0 + i, tps_total=40.0 + i,
                                     ttft_ms=100 + i, output_tokens=5,
                                     ts=_ago(60 - i)))
    newest = _ago(40)
    metering.append("fp2", _rec(session="s1", tps=99.0, tps_total=99.0, ttft_ms=50,
                                 model="other", output_tokens=7,
                                 ts=newest))  # newest, on another shim
    metering.append("fp1", _rec(session="s2", tps=1.0, tps_total=1.0, ts=_ago(30)))
    got = metering.session_summary("s1")
    assert got["tps"] == 99.0 and got["model"] == "other" and got["ts"] == newest
    assert got["window"] == metering.SUMMARY_WINDOW  # the last 10 of 13, across both files
    # Median of the whole-call rates in the window: the last nine of the run
    # (43..51) and the newest 99, of which the middle pair is 47 and 48.
    assert got["tps_median"] == 47.5
    assert got["tps_median_n"] == metering.SUMMARY_WINDOW
    assert got["counted"] is True and got["ttft_ms"] == 50
    assert got["idle"] is False and got["max_age_s"] == int(metering.SUMMARY_MAX_AGE)
    assert metering.session_summary("s3") is None  # never measured: absence, not zero
    recs = metering.recent("s1", limit=3)
    assert [r["tps"] for r in recs] == [20.0, 21.0, 99.0]


def test_session_summary_keeps_an_uncounted_last_call_visible(home):
    metering.append("fp1", _rec(session="s1", tps=40.0, ts=_ago(21)))
    metering.append("fp1", _rec(session="s1", tps=None, counted=False, status=502, output_tokens=None,
                                 ts=_ago(20)))
    got = metering.session_summary("s1")
    assert got["counted"] is False and got["status"] == 502 and got["tps"] is None
    assert got["tps_median"] == 40.0  # the median is over the counted calls in the window


def test_the_cache_hit_ratio_reads_each_protocols_input_count_its_own_way(home):
    """The two wire formats disagree about whether the cached part is inside
    the input count, and the record keeps whichever number the backend sent.

    Values are from a real record on this machine. Anthropic's three counts
    are separate: 3,823 fresh + 124,570 cached + 0 written = 128,393 prompt
    tokens, 97.0% of it cached. OpenAI's ``prompt_tokens`` (kept in
    ``input_tokens``) already counts the cached part: 36,486 prompt tokens of
    which 34,688 were cached, 95.1%. Adding ``cache_read`` there would count
    it twice and halve the figure.
    """
    anthropic = {"path": "/v1/messages", "input_tokens": 3823,
                 "cache_read": 124570, "cache_write": 0}
    openai = {"path": "/v1/chat/completions", "input_tokens": 36486,
              "cache_read": 34688, "cache_write": None}
    assert metering.prompt_tokens(anthropic) == 128393
    assert metering.cache_hit_ratio(anthropic) == 0.9702
    assert metering.prompt_tokens(openai) == 36486
    assert metering.cache_hit_ratio(openai) == 0.9507


def test_a_cache_the_call_never_touched_is_zero_percent_not_absent():
    """A measured 0% and "cannot say" are different facts and get different
    values: the first is drawn, the second is drawn as nothing."""
    fresh = {"path": "/v1/messages", "input_tokens": 500, "cache_read": 0,
             "cache_write": 0}
    assert metering.cache_hit_ratio(fresh) == 0.0
    for unknown in ({"input_tokens": 500, "cache_read": 0},          # no path
                    {"path": "/v1/messages", "input_tokens": None,
                     "cache_read": None, "cache_write": None},        # uncounted
                    {"path": "/some/other/route", "input_tokens": 5,
                     "cache_read": 5}):                              # other protocol
        assert metering.cache_hit_ratio(unknown) is None
        assert metering.prompt_tokens(unknown) is None


def test_the_window_ratio_weights_calls_by_their_prompt_not_by_call_count(home):
    """One small cold call among big warm ones must not move the window.

    A mean of per-call ratios would give the 100-token call the same weight
    as the 100,000-token one and read 50%; the share over the summed counts
    is what the session actually paid for.
    """
    metering.append("fp1", _rec(session="s1", ts=_ago(30),
                                 input_tokens=1000, cache_read=99_000, cache_write=0))
    metering.append("fp1", _rec(session="s1", ts=_ago(20),
                                 input_tokens=100, cache_read=0, cache_write=0))
    got = metering.session_summary("s1")
    assert got["cache_hit_n"] == 2
    assert got["cache_hit_ratio"] == 0.0        # the last call paid full price
    assert got["cache_hit_ratio_window"] == 0.989  # 99,000 of 100,100 prompt tokens
    assert got["prompt_tokens"] == 100 and got["cache_read"] == 0
    assert got["cache_write"] == 0
    assert got["cache_miss_n"] == 1


def test_a_prefix_break_is_counted_as_a_miss_while_the_window_share_stays_high(home):
    """One cold call among warm ones leaves the window share near 90%; the
    miss count is what keeps that single break visible in the summary."""
    metering.append("fp1", _rec(session="s1", ts=_ago(30),
                                 input_tokens=1000, cache_read=99_000, cache_write=0))
    metering.append("fp1", _rec(session="s1", ts=_ago(20),
                                 input_tokens=300_000, cache_read=30_000, cache_write=0))
    metering.append("fp1", _rec(session="s1", ts=_ago(10),
                                 input_tokens=1000, cache_read=320_000, cache_write=0))
    got = metering.session_summary("s1")
    assert got["cache_hit_n"] == 3
    assert got["cache_hit_ratio"] == round(320_000 / 321_000, 4)  # last call warm
    assert got["cache_hit_ratio_window"] > 0.5                    # window still high
    assert got["cache_miss_n"] == 1                               # the cold call is counted
    # A call that cannot measure a share is not a miss.
    metering.append("fp1", _rec(session="s1", ts=_ago(5),
                                 input_tokens=None, cache_read=0, cache_write=None))
    assert metering.session_summary("s1")["cache_miss_n"] == 1


def test_an_idle_summary_carries_no_cache_ratio_either(home):
    """Same rule as the rate: a share from a call outside the window describes
    no moment, so the idle row keeps the counts empty rather than the number."""
    metering.append("fp1", _rec(session="s1", input_tokens=10, cache_read=90,
                                 ts=_ago(metering.SUMMARY_MAX_AGE + 60)))
    got = metering.session_summary("s1")
    assert got["idle"] is True
    assert got["cache_hit_ratio"] is None and got["cache_hit_ratio_window"] is None
    assert got["cache_hit_n"] == 0 and got["prompt_tokens"] is None
    assert got["cache_write"] is None
    assert got["cache_miss_n"] == 0


def test_the_summary_carries_the_mean_time_to_first_token_and_its_count(home):
    """The row shows the last call's first-token wait; the window's mean is
    what says whether that number is this session's normal (claunch-k196e.1).
    A call that arrived in one piece has no first token and enters no mean."""
    metering.append("fp1", _rec(session="s1", ttft_ms=100, ts=_ago(30)))
    metering.append("fp1", _rec(session="s1", ttft_ms=500, ts=_ago(20)))
    metering.append("fp1", _rec(session="s1", ttft_ms=None, ttfb_ms=250, ts=_ago(10)))
    got = metering.session_summary("s1")
    assert got["ttft_ms"] is None and got["ttfb_ms"] == 250  # the last call did not stream
    assert got["ttft_ms_mean"] == 300 and got["ttft_ms_n"] == 2
    # One call is still one call: the mean is reported, the UI decides that an
    # average of one is not worth drawing.
    metering.append("fp1", _rec(session="s2", ttft_ms=700, ts=_ago(5)))
    one = metering.session_summary("s2")
    assert one["ttft_ms_mean"] == 700 and one["ttft_ms_n"] == 1


def test_an_idle_summary_carries_no_mean_first_token_time(home):
    metering.append("fp1", _rec(session="s1", ttft_ms=100,
                                 ts=_ago(metering.SUMMARY_MAX_AGE + 60)))
    got = metering.session_summary("s1")
    assert got["idle"] is True
    assert got["ttft_ms_mean"] is None and got["ttft_ms_n"] == 0


def test_summarize_carries_a_cache_hit_ratio_over_the_records_it_counted(home):
    metering.append("fp1", _rec(input_tokens=1000, cache_read=3000, cache_write=50))
    metering.append("fp1", _rec(session="s2", input_tokens=4000, cache_read=1000,
                                 path="/v1/chat/completions", cache_write=None))
    # A record that cannot give a denominator is left out of both halves: a
    # zero counted into the denominator would read as a colder cache.
    metering.append("fp1", _rec(session="s3", input_tokens=None, cache_read=700,
                                 cache_write=None))
    got = metering.summarize(metering.load())
    assert got["cache_read"] == 4700 and got["cache_write"] == 50
    # (3,000 + 1,000) cached of (4,050 + 4,000) prompt tokens.
    assert got["cache_hit_ratio"] == round(4000 / 8050, 4)


def test_session_summary_reports_a_whole_body_call_with_its_first_byte(home):
    """A session whose last call did not stream still shows a rate.

    The row is not left blank. What it shows is the call's own whole-call
    rate, and the latency beside it is the first byte -- there is no first
    token to have timed for an answer that arrived in one piece.
    """
    metering.append("fp1", _rec(session="s1", stream=False, tps=None, tps_total=2.41,
                                 ttft_ms=None, ttfb_ms=200, ts=_ago(20)))
    got = metering.session_summary("s1")
    assert got["tps"] == 2.41
    assert got["ttft_ms"] is None and got["ttfb_ms"] == 200
    assert got["tps_median"] == 2.41 and got["tps_median_n"] == 1


def test_the_summary_window_is_bounded_in_time_and_not_only_in_count(home):
    """The median is over recent calls, not over the last ten whenever they were.

    Measured on this machine before the bound existed: a live session's "last
    10 calls" spanned 124349 seconds (34.5 hours), and the UI labelled the
    median of them "over the last 10 calls". Count alone is not a window.
    """
    for i in range(7):  # yesterday's run, fast
        metering.append("fp1", _rec(session="s1", tps_total=500.0, ts=_ago(40000 + i)))
    for i in range(3):  # this minute, slow
        metering.append("fp1", _rec(session="s1", tps_total=20.0, ts=_ago(30 - i)))
    got = metering.session_summary("s1")
    assert got["idle"] is False
    assert got["window"] == 3 and got["tps_median_n"] == 3
    assert got["tps_median"] == 20.0  # yesterday's 500s are outside the window
    # The records themselves are untouched: `recent` is the raw reader that
    # the /api/metering listing uses, and it still hands back all ten.
    assert len(metering.recent("s1")) == 10


def test_a_session_that_went_quiet_reports_none_instead_of_its_last_number(home):
    """The reported defect: an idle session kept showing an old rate.

    What the row keeps is when it last called out and on what. What it must
    not keep is the number, which measured a call that is over.
    """
    metering.append("fp1", _rec(session="s1", tps_total=42.5, model="deepseek-flash",
                                 ts=_ago(metering.SUMMARY_MAX_AGE + 60)))
    got = metering.session_summary("s1")
    assert got["idle"] is True
    assert got["tps"] is None and got["tps_median"] is None and got["tps_median_n"] == 0
    assert got["ttft_ms"] is None and got["output_tokens"] is None
    assert got["window"] == 0
    assert got["model"] == "deepseek-flash"  # still says what it last talked to
    assert got["age_s"] >= metering.SUMMARY_MAX_AGE
    assert got["max_age_s"] == int(metering.SUMMARY_MAX_AGE)
    # The same records with the bound switched off are what the row used to
    # show, and what was reported: an hour-old number standing as a rate.
    unbounded = metering.session_summary("s1", max_age=0)
    assert unbounded["idle"] is False and unbounded["tps"] == 42.5


def test_gone_quiet_and_never_measured_are_two_states_not_one(home):
    """``attach`` must tell them apart: one draws "none", the other nothing."""
    metering.append("fp1", _rec(session="quiet", ts=_ago(metering.SUMMARY_MAX_AGE + 1)))
    metering.append("fp1", _rec(session="busy", ts=_ago(5)))
    quiet = metering.attach({"name": "quiet"})
    assert quiet["tps"]["idle"] is True and quiet["tps"]["tps"] is None
    assert metering.attach({"name": "busy"})["tps"]["idle"] is False
    assert "tps" not in metering.attach({"name": "never"})  # OAuth route, no shim


def test_one_fresh_call_reopens_the_window_on_a_session_that_was_idle(home):
    metering.append("fp1", _rec(session="s1", tps_total=42.5,
                                 ts=_ago(metering.SUMMARY_MAX_AGE + 60)))
    assert metering.session_summary("s1")["idle"] is True
    metering.append("fp1", _rec(session="s1", tps_total=7.5, ts=_ago(1)))
    got = metering.session_summary("s1")
    assert got["idle"] is False and got["tps"] == 7.5
    # The call from before the quiet stretch does not come back with it.
    assert got["window"] == 1 and got["tps_median"] == 7.5


def test_the_window_bound_is_configurable_and_zero_switches_it_off(home):
    assert metering.summary_max_age() == metering.SUMMARY_MAX_AGE
    store.update(lambda doc: doc.update({"metering": {"enabled": True, "summary_max_age": 30}}))
    assert metering.summary_max_age() == 30.0
    metering.append("fp1", _rec(session="s1", tps_total=42.5, ts=_ago(120)))
    assert metering.session_summary("s1")["idle"] is True  # 120s > the configured 30
    # Zero is the opt-out: the count-only window this had before.
    store.update(lambda doc: doc.update({"metering": {"summary_max_age": 0}}))
    assert metering.summary_max_age() == 0.0
    got = metering.session_summary("s1")
    assert got["idle"] is False and got["tps"] == 42.5 and got["max_age_s"] is None
    # A value that is not a number is ignored, not raised: this is read on the
    # daemon's session poll and must not stop the list being served.
    store.update(lambda doc: doc.update({"metering": {"summary_max_age": "soon"}}))
    assert metering.summary_max_age() == metering.SUMMARY_MAX_AGE
    # Metering switched off wholesale still parses as a max age.
    store.update(lambda doc: doc.update({"metering": False}))
    assert metering.summary_max_age() == metering.SUMMARY_MAX_AGE


def test_record_age_reads_the_offset_and_gives_up_on_an_unreadable_stamp(home):
    from datetime import datetime, timedelta, timezone

    now = datetime(2026, 9, 21, 12, 0, 0, tzinfo=timezone.utc)
    assert metering.record_age({"ts": "2026-09-21T20:55:00+0900"}, now=now) == 300.0
    assert metering.record_age({"ts": "2026-09-21T11:55:00+0000"}, now=now) == 300.0
    for bad in ({"ts": "nonsense"}, {"ts": "2026-09-21T11:55:00"}, {"ts": ""}, {}):
        assert metering.record_age(bad, now=now) is None
    # A record with no readable stamp stays in the window rather than being
    # thrown out: an unreadable clock is not evidence that the call was old.
    metering.append("fp1", _rec(session="s1", tps_total=11.0, ts="nonsense"))
    got = metering.session_summary("s1")
    assert got["idle"] is False and got["tps"] == 11.0 and got["age_s"] is None


def test_tail_reader_only_reads_the_end_and_rereads_on_change(home, monkeypatch):
    monkeypatch.setattr(metering, "TAIL_BYTES", 600)
    for i in range(20):
        metering.append("fp1", _rec(session="s1", tps=float(i), ts=_ago(60 - i)))
    path = metering.record_file("fp1")
    recs = metering._tail_records(path)
    assert 0 < len(recs) < 20 and recs[-1]["tps"] == 19.0  # a bounded read off the end
    assert metering._tail_records(path) is recs  # unchanged file: the cached parse
    metering.append("fp1", _rec(session="s1", tps=77.0, ts=_ago(10)))
    assert metering._tail_records(path)[-1]["tps"] == 77.0  # it grew: re-read


def test_attach_hangs_tps_on_a_session_record_only_when_there_is_one(home):
    metering.append("fp1", _rec(session="s1", tps=33.0, tps_total=33.0))
    info = metering.attach({"name": "s1", "status": "busy"})
    assert info["tps"]["tps"] == 33.0 and info["status"] == "busy"
    assert "tps" not in metering.attach({"name": "s2"})
    assert "tps" not in metering.attach({})


def test_metering_api_serves_a_sessions_records_and_the_session_list_carries_them(home, tmp_path):
    import asyncio
    import sys

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.harness import SessionDef
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    store.update(lambda doc: doc.update({
        "harnesses": {"py": {"command": [sys.executable, "-u", "-c", "import time; time.sleep(60)"]}}
    }))
    metering.append("fp1", _rec(session="s1", tps=42.5, tps_total=42.5, ttft_ms=800,
                                 model="deepseek-flash",
                                 ts=_ago(6)), upstream="https://d/v1")
    metering.append("fp1", _rec(session="other", tps=5.0, ts=_ago(5)))
    bearer = {"Authorization": "Bearer sekrit"}

    async def run():
        from aiohttp.test_utils import TestClient, TestServer

        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = TestClient(TestServer(build_app(
            mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr)
        )))
        await client.start_server()
        try:
            mgr.create(SessionDef(name="s1", harness="py", cwd=str(tmp_path)))
            one = await client.get("/api/metering?session=s1", headers=bearer)
            assert one.status == 200
            body = await one.json()
            assert body["session"] == "s1" and body["summary"]["tps"] == 42.5
            assert [r["session"] for r in body["records"]] == ["s1"]
            assert body["records"][0]["upstream"] == "https://d/v1"
            everything = await client.get("/api/metering?limit=1", headers=bearer)
            body = await everything.json()
            assert body["session"] is None and body["summary"]["requests"] == 2
            assert len(body["records"]) == 1 and body["records"][0]["session"] == "other"
            bad = await client.get("/api/metering?limit=x", headers=bearer)
            assert bad.status == 400
            rail = await client.get("/api/sessions?view=rail&state=current", headers=bearer)
            rows = {s["name"]: s for s in (await rail.json())["sessions"]}
            assert rows["s1"]["tps"]["tps"] == 42.5 and rows["s1"]["tps"]["model"] == "deepseek-flash"
            detail = await client.get("/api/sessions/s1/meta", headers=bearer)
            assert (await detail.json())["session"]["tps"]["tps"] == 42.5
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_one_snapshot_answers_every_row_without_rereading_the_files(home, monkeypatch):
    """claunch-vyw9s: the session list asked once per row, and each ask walked
    every cached record of every file -- 850 rows by 2,824 records held the
    GIL for about 160ms per list build. The index is built with the parse,
    and a row given a snapshot touches no file at all."""
    for i in range(3):
        metering.append("fp1", _rec(session="s1", tps_total=10.0 + i, ts=_ago(30 - i)))
    metering.append("fp2", _rec(session="s1", tps_total=99.0, ts=_ago(5)))  # newest, other shim
    metering.append("fp1", _rec(session="s2", tps_total=5.0, ts=_ago(20)))
    snap = metering.snapshot()
    assert [r["tps_total"] for r in snap["s1"]] == [10.0, 11.0, 12.0, 99.0]  # merged, oldest first
    assert [r["tps_total"] for r in snap["s2"]] == [5.0]
    # The same answers as the reader that takes its own look.
    assert metering.recent("s1", limit=2, index=snap) == metering.recent("s1", limit=2)
    assert metering.session_summary("s1", index=snap) == metering.session_summary("s1")

    reads = []
    real = metering._tail
    monkeypatch.setattr(metering, "_tail", lambda p: reads.append(p) or real(p))
    rows = [metering.attach({"name": n}, snap) for n in ("s1", "s2", "never")]
    assert reads == []  # the rows are answered off the snapshot
    assert rows[0]["tps"]["tps"] == 99.0 and rows[1]["tps"]["tps"] == 5.0
    assert "tps" not in rows[2]
    # A slice handed out is the caller's: trimming it leaves the snapshot whole.
    metering.recent("s1", limit=0, index=snap).clear()
    assert len(snap["s1"]) == 4


def test_the_per_session_index_is_rebuilt_only_when_a_file_changes(home):
    metering.append("fp1", _rec(session="s1", tps_total=1.0, ts=_ago(10)))
    path = metering.record_file("fp1")
    first = metering._tail(path)
    assert metering._tail(path) is first  # unchanged file: same parse, same index
    metering.append("fp1", _rec(session="s2", tps_total=2.0, ts=_ago(5)))
    again = metering._tail(path)
    assert again is not first and set(again[2]) == {"s1", "s2"}


def test_the_session_list_skips_the_per_row_reads_for_an_archived_record(home, tmp_path):
    """An archived row carries no ``tps`` or ``context`` in the list: the reads
    are worker time holding the GIL on every poll, for sessions nobody is
    watching (claunch-vyw9s). Its detail panel still reads them."""
    import asyncio
    import sys

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.harness import SessionDef
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    store.update(lambda doc: doc.update({
        "harnesses": {"py": {"command": [sys.executable, "-u", "-c", "import time; time.sleep(60)"]}}
    }))
    metering.append("fp1", _rec(session="live", tps=42.5, tps_total=42.5, ts=_ago(6)))
    metering.append("fp1", _rec(session="old", tps=7.0, tps_total=7.0, ts=_ago(6)))
    bearer = {"Authorization": "Bearer sekrit"}

    async def run():
        from aiohttp.test_utils import TestClient, TestServer

        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = TestClient(TestServer(build_app(
            mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr)
        )))
        await client.start_server()
        try:
            mgr.create(SessionDef(name="live", harness="py", cwd=str(tmp_path)))
            mgr.create(SessionDef(name="old", harness="py", cwd=str(tmp_path)))
            mgr.get("old").archived_at = "2026-09-28T00:00:00+00:00"
            live = await client.get("/api/sessions?view=rail&state=current", headers=bearer)
            rows = {s["name"]: s for s in (await live.json())["sessions"]}
            assert rows["live"]["tps"]["tps"] == 42.5
            archived = await client.get("/api/sessions?view=rail&state=archived", headers=bearer)
            rows = {s["name"]: s for s in (await archived.json())["sessions"]}
            assert "old" in rows
            assert "tps" not in rows["old"] and "context" not in rows["old"]
            assert "tool_calls" not in rows["old"]
            detail = await client.get("/api/sessions/old/meta", headers=bearer)
            assert (await detail.json())["session"]["tps"]["tps"] == 7.0
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_the_session_list_reads_checks_and_the_age_bound_off_the_loop_once(home, tmp_path, monkeypatch):
    """The status-check digests were read on the event loop -- a file read and
    a pass over every session's reports on the thread that pumps every
    terminal -- and each metering row read ``summary_max_age`` for itself, a
    copy of the whole config document per row (claunch-2t37a). Both now happen
    once per list, in the list's worker; the rows answer as before."""
    import asyncio
    import sys
    import threading

    from claude_launcher.daemon import status_checks
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.harness import SessionDef
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    store.update(lambda doc: doc.update({
        "harnesses": {"py": {"command": [sys.executable, "-u", "-c", "import time; time.sleep(60)"]}}
    }))
    rows = status_checks.set_entries([{"name": "T", "question": "Tests passed?"}])
    status_checks.report("a", [{"id": rows[0]["id"], "answer": "yes"}])
    for name, rate in (("a", 11.0), ("b", 22.0), ("c", 33.0)):
        metering.append("fp1", _rec(session=name, tps=rate, tps_total=rate, ts=_ago(6)))
    bearer = {"Authorization": "Bearer sekrit"}

    digest_threads = []
    real_digests = status_checks.digests
    monkeypatch.setattr(status_checks, "digests", lambda names: (
        digest_threads.append(threading.current_thread()) or real_digests(names)
    ))
    age_reads = []
    real_age = metering.summary_max_age
    monkeypatch.setattr(metering, "summary_max_age", lambda *a, **k: (
        age_reads.append(1) or real_age(*a, **k)
    ))

    async def run():
        from aiohttp.test_utils import TestClient, TestServer

        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = TestClient(TestServer(build_app(
            mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr)
        )))
        await client.start_server()
        try:
            for name in ("a", "b", "c"):
                mgr.create(SessionDef(name=name, harness="py", cwd=str(tmp_path)))
            resp = await client.get("/api/sessions?view=rail&state=current", headers=bearer)
            got = {s["name"]: s for s in (await resp.json())["sessions"]}
            assert {n: got[n]["tps"]["tps"] for n in "abc"} == {"a": 11.0, "b": 22.0, "c": 33.0}
            assert got["a"]["status_checks"][0]["answer"] == "yes"
            assert digest_threads and threading.main_thread() not in digest_threads
            assert len(age_reads) == 1
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


def test_web_page_draws_tps_in_the_rail_the_card_and_over_the_pty():
    from pathlib import Path

    static = Path(metering.__file__).with_name("web") / "static"
    html = (static / "index.html").read_text(encoding="utf-8")
    js = (static / "app.js").read_text(encoding="utf-8")
    css = (static / "style.css").read_text(encoding="utf-8")
    assert 'id="term-tps-overlay"' in html
    # The header tps badges were removed (claunch-nj8xk): the header keeps
    # its room and the overlay carries the reading once (claunch-nj8xk.1).
    assert 'id="term-tps"' not in html and 'id="term-tps-state"' not in html
    for fn in ("tpsRailLine", "tpsChip", "renderTermTps", "tpsTooltip"):
        assert f"function {fn}(" in js
    assert 'typeof tpsRailLine === "function" ? tpsRailLine(s)' in js  # on every rail row
    assert 'typeof tpsChip === "function" ? tpsChip(name)' in js  # on the open card's head
    assert 'if (typeof renderTermTps === "function") renderTermTps();' in js  # every poll
    for sel in ("#session-list .rail-tps-line", ".sess-brief-tps", "#term-tps-overlay"):
        assert sel in css
    # the base rule, anchored at line start: theme-scoped copies of the
    # selector (html[data-theme="light"] #term-tps-overlay) also contain
    # this text and must not satisfy the parse
    block = re.search(r"^#term-tps-overlay\s*\{([^}]*)\}", css, re.M)
    assert block and "pointer-events: none" in block.group(1)


def test_the_rail_line_folds_and_the_overlay_is_two_stacked_areas():
    """Both are layout decisions a stylesheet edit can silently undo.

    The rail's reading (rate, latency with its average, cache share) is wider
    than a 260px row, so its span must be shrinkable rather than `flex: none`
    -- a clipped tail loses the unit of the number that survives. The overlay
    draws what is running above and how the last finished call went below,
    with the divider only where both areas exist (claunch-k196e.2).
    """
    from pathlib import Path

    static = Path(metering.__file__).with_name("web") / "static"
    css = (static / "style.css").read_text(encoding="utf-8")
    js = (static / "app.js").read_text(encoding="utf-8")
    rail = re.search(r"^#session-list \.rail-tps \{([^}]*)\}", css, re.M)
    assert rail and "flex: 1 1 auto" in rail.group(1) and "min-width: 0" in rail.group(1)
    assert "#term-tps-overlay .term-tps-rate + .term-tps-state" in css  # divider, both present
    assert ("#term-tps-overlay .term-tps-rate,\n#term-tps-overlay .term-tps-state {"
            in css)  # the shared column rule
    assert 'el("div", "term-tps-rate")' in js and 'el("div", "term-tps-state")' in js
    assert "const rateBox = rateHas ?" in js  # the rate block stays while state changes
    # The duplicated glance block is gone (claunch-nj8xk.1): the overlay
    # draws the rate and state in their existing blocks, once.
    assert "term-tps-glance" not in css and "term-tps-glance" not in js
    assert ('el("div", "term-tps-rate")' in js and 'el("div", "term-tps-state")' in js
            and "[rateBox, stateBox, usageBox, chart]" in js)
    # An idle state word carries the overlay's muted pill; the overlay's own
    # `idle` class also covers busy harnesses between calls (claunch-nj8xk.1).
    assert "#term-tps-overlay .term-tps-state-text.term-tps-state-idle" in css
    assert "#term-tps-overlay.idle .term-tps-state-text" not in css
    assert 'parts.state === "idle"' in js
    assert '"term-tps-state-text term-tps-state-idle"' in js


def test_web_page_draws_an_idle_session_as_none_rather_than_its_last_number():
    """The three surfaces all read `idle` before they read `tps`.

    The rail line, the card chip and the PTY overlay all go through `tpsText`,
    so the word is written once; the overlay has its
    own branch for the big number and is asserted separately. The stylesheet
    gets the `idle` class so the row can be told from a number that is merely
    getting old.
    """
    from pathlib import Path

    static = Path(metering.__file__).with_name("web") / "static"
    js = (static / "app.js").read_text(encoding="utf-8")
    css = (static / "style.css").read_text(encoding="utf-8")
    assert 'if (t.idle) return "idle";' in js  # the one-line glance
    assert 'if (t && t.idle) return " stale idle";' in js  # and its class
    assert "!t.idle && t.counted && Number.isFinite(t.tps)" in js  # the PTY overlay's big number
    assert "no call in the last ${fmtAge(t.max_age_s)}" in js  # the tooltip says why
    assert "`median over ${t.tps_median_n} calls`" in js  # no longer "the last 10 calls"
    assert "in the last ${fmtAge(t.max_age_s)}" in js  # the median names its time bound too
    assert ".sess-brief-tps.idle" in css
    assert "#term-tps-overlay .term-tps-state-text.term-tps-state-idle" in css
    assert "#term-tps-overlay .term-tps-state-text.term-tps-state-idle::before" in css
    assert "#session-list .rail-tps-line.idle .rail-tps" in css
    assert "#term-tps-overlay.idle" in css


# --------------------------------------------------------------------------- #
# live view: calls in flight (claunch-2fut4)
# --------------------------------------------------------------------------- #
def _delta(text):
    return _sse([{"type": "content_block_delta", "index": 0,
                  "delta": {"type": "text_delta", "text": text}}])


class _Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def _streaming_meter(session="s1"):
    m = metering.Meter(session=session, path="/v1/messages")
    m.headers(200, _Headers({"content-type": "text/event-stream"}))
    return m


def test_a_call_in_flight_reads_waiting_until_content_arrives(home):
    clock = _Clock()
    board = metering.LiveBoard("fp", clock=clock)
    m = _streaming_meter()
    board.begin(m)
    board.flush()
    clock.t += 1.5
    board.flush()
    live = metering.live_summary("s1", now=clock.t)
    assert live["state"] == "waiting" and live["inflight"] == 1
    assert live["since_s"] == 1.5 and live["rate"] == 0.0


def test_streamed_characters_become_a_short_window_rate_and_a_series(home):
    clock = _Clock()
    board = metering.LiveBoard("fp", clock=clock)
    m = _streaming_meter()
    board.begin(m)
    for _ in range(8):  # 40 chars every 0.25s: 160 chars/s, 40 tok/s at 0.25
        clock.t += 0.25
        m.chunk(_delta("x" * 40))
        board.flush()
    live = metering.live_summary("s1", now=clock.t)
    assert live["state"] == "streaming" and live["estimated"] is True
    assert live["rate"] == 40.0
    assert len(live["series"]) == int(metering.LIVE_SPAN_S / metering.LIVE_BIN_S)
    assert live["series"][-3:-1] == [40.0, 40.0]  # full bins, tokens/s


def test_the_live_window_is_the_window_it_names(home):
    """claunch-v4jgh: a steady stream must read its own rate, not 1.25x.

    Bins are half a second wide and the rate is taken over
    ``LIVE_RATE_WINDOW_S``. A bin that only touched the window at its tail
    was summed in full, so the reading covered up to one slot more than the
    window it named: a steady 200 tok/s stream read 250 at a mid-slot ``now``.
    """
    now = 1004.3
    bins = []
    active = []
    t = 998.0
    while t <= 1004.0:
        bins.append([round(t, 3), 100.0])   # 0.5s of a 200 tok/s stream
        active.append([round(t, 3), 0.5])
        t += 0.5
    bins[-1][1] = 60.0                      # the slot still filling holds 0.3s
    active[-1][1] = 0.3
    doc = {"session": "s1", "fingerprint": "fp", "live_format": metering.LIVE_FORMAT,
           "updated": now, "inflight": 1,
           "waiting": 0, "since": now - 3, "model": "m",
           "bin_s": metering.LIVE_BIN_S, "bins": bins, "active": active,
           "tokens_per_char": 0.25}
    live = metering.live_summary("s1", now=now, docs=[doc])
    assert live["rate"] == 200.0
    # The shared-shim figures come from the same window, not a second copy of it.
    assert round(metering._doc_activity(doc, now)[1], 1) == 200.0


def test_nothing_in_flight_is_idle_and_the_rate_drains_with_the_window(home):
    clock = _Clock()
    board = metering.LiveBoard("fp", clock=clock)
    m = _streaming_meter()
    board.begin(m)
    clock.t += 0.25
    m.chunk(_delta("x" * 400))
    board.end(m, {"output_tokens": 100})
    board.flush()
    live = metering.live_summary("s1", now=clock.t)
    assert live["state"] == "idle" and live["inflight"] == 0
    later = metering.live_summary("s1", now=clock.t + metering.LIVE_RATE_WINDOW_S + 1)
    assert later["state"] == "idle" and later["rate"] == 0.0
    board.flush()  # nothing new: no write, but the bins are kept for the chart
    assert board.active()
    clock.t += metering.LIVE_SPAN_S + 1
    board.flush()  # the bins have left the span: now the board forgets it
    assert not board.active()


def test_the_chart_keeps_the_previous_call_when_the_next_one_begins(home):
    """s312-rev on f0560da9: the board dropped a quiet session's bins, so the
    next call's file was written from empty bins and the chart showed only it."""
    clock = _Clock()
    board = metering.LiveBoard("fp", clock=clock)
    a = _streaming_meter()
    board.begin(a)
    clock.t += 0.25
    a.chunk(_delta("x" * 4000))
    board.end(a, {"output_tokens": 1000})
    for _ in range(20):  # 5 quiet seconds: a tool run between two calls
        clock.t += 0.25
        board.flush()
    b = _streaming_meter()
    board.begin(b)
    clock.t += 0.25
    b.chunk(_delta("x" * 400))
    board.flush()
    series = metering.live_summary("s1", now=clock.t)["series"]
    assert len([v for v in series if v]) == 2  # call A and call B


def test_a_finished_call_calibrates_the_tokens_per_character(home):
    board = metering.LiveBoard("fp", clock=_Clock())
    m = _streaming_meter()
    board.begin(m)
    m.chunk(_delta("x" * 1000))
    board.end(m, {"output_tokens": 500})  # 0.5 tok/char measured
    assert board._ratio["s1"] == (metering.LIVE_TOKENS_PER_CHAR + 0.5) / 2
    tiny = _streaming_meter()
    board.begin(tiny)
    tiny.chunk(_delta("x" * 10))
    board.end(tiny, {"output_tokens": 50})  # too few characters to learn from
    assert board._ratio["s1"] == (metering.LIVE_TOKENS_PER_CHAR + 0.5) / 2


def test_a_live_file_whose_shim_stopped_writing_is_not_in_flight(home):
    clock = _Clock()
    board = metering.LiveBoard("fp", clock=clock)
    board.begin(_streaming_meter())
    board.flush()
    live = metering.live_summary("s1", now=clock.t + metering.LIVE_STALE_S + 0.5)
    assert live["state"] == "idle" and live["inflight"] == 0


def test_a_call_silent_past_the_bound_stops_reading_as_in_flight(home):
    """claunch-7tnid: an upstream that never answers leaves a call on the board.

    The handler sits in ``iter_any()`` with ``sock_read=None``, so ``end``
    never runs, and every flush keeps stamping the file fresh -- the shim is
    alive, only its call is not. Measured on this machine: one shim held five
    such entries (11 hours to 19 days) and the dashboard read "waiting
    39096s" for a session that had finished many calls since. The bound is on
    silence, so a long generation that keeps producing stays in flight.
    """
    clock = _Clock()
    board = metering.LiveBoard("fp", clock=clock)
    board.begin(_streaming_meter())
    # The shim keeps flushing the whole time: the file never goes stale.
    for _ in range(int(metering.LIVE_SILENT_MAX_S / 10) + 2):
        clock.t += 10
        board.flush()
    live = metering.live_summary("s1", now=clock.t)
    assert live["inflight"] == 0 and live["state"] == "idle"
    assert live["since_s"] is None  # nothing to say how long it has waited
    # The last file the shim wrote says the same, so a reader of the file
    # alone is not told a different story.
    doc = json.loads(metering.live_file("fp", "s1").read_text(encoding="utf-8"))
    assert doc["inflight"] == 0 and doc["since"] is None and doc["moved"] is None


def test_the_live_file_carries_when_its_call_last_produced_anything(home):
    """The reader cannot infer silence from bins: a call that never produced
    anything leaves none, and its ``since`` is its start (claunch-7tnid)."""
    clock = _Clock()
    board = metering.LiveBoard("fp", clock=clock)
    m = _streaming_meter()
    board.begin(m)
    board.flush()
    first = json.loads(metering.live_file("fp", "s1").read_text(encoding="utf-8"))
    assert first["moved"] == clock.t and first["since"] == clock.t
    clock.t += 5
    m.chunk(_delta("x" * 40))
    board.flush()
    doc = json.loads(metering.live_file("fp", "s1").read_text(encoding="utf-8"))
    assert doc["since"] == 1000.0 and doc["moved"] == clock.t  # start vs. last output


def test_a_long_generation_that_keeps_producing_stays_in_flight(home):
    """The bound is silence, not age: 2186s is a real call on this machine."""
    clock = _Clock()
    board = metering.LiveBoard("fp", clock=clock)
    m = _streaming_meter()
    board.begin(m)
    for _ in range(300):  # 3000s, well past LIVE_SILENT_MAX_S
        clock.t += 10
        m.chunk(_delta("x" * 40))
        board.flush()
    live = metering.live_summary("s1", now=clock.t)
    assert live["state"] == "streaming" and live["inflight"] == 1


def test_a_stale_waiting_call_is_not_counted_against_its_siblings(home):
    """One hung call must not make a session that is streaming read as waiting.

    ``waiting >= inflight`` decides "waiting", so a years-old entry counted
    alongside a fresh streaming call flips the state: the session is
    producing, and the glance would still say it is waiting on the endpoint.
    """
    now = 10_000.0
    old = {"session": "s1", "fingerprint": "fp", "updated": now, "inflight": 1,
           "waiting": 1, "since": now - 39_000, "moved": now - 39_000,
           "model": None, "bin_s": metering.LIVE_BIN_S, "bins": [],
           "tokens_per_char": 0.25}
    new = {"session": "s1", "fingerprint": "fp", "updated": now, "inflight": 1,
           "waiting": 0, "since": now - 2, "moved": now - 1, "model": "m",
           "bin_s": metering.LIVE_BIN_S,
           "bins": [[now - 1.0, 80.0]], "tokens_per_char": 0.25}
    live = metering.live_summary("s1", now=now, docs=[old, new])
    assert live["inflight"] == 1 and live["waiting"] == 0
    assert live["state"] == "streaming"
    assert live["since_s"] == 2.0  # the live call's, not the hung one's


def test_ending_a_call_twice_or_one_that_never_began_is_harmless(home):
    board = metering.LiveBoard("fp", clock=_Clock())
    m = _streaming_meter()
    board.end(m)
    board.begin(m)
    board.end(m)
    board.end(m)
    board.flush()
    assert metering.live_summary("s1")["inflight"] == 0


def test_two_shims_serving_one_session_add_up(home):
    clock = _Clock()
    a, b = metering.LiveBoard("fpa", clock=clock), metering.LiveBoard("fpb", clock=clock)
    ma, mb = _streaming_meter(), _streaming_meter()
    a.begin(ma)
    b.begin(mb)
    clock.t += 0.25
    ma.chunk(_delta("x" * 40))
    mb.chunk(_delta("x" * 40))
    a.flush()
    b.flush()
    live = metering.live_summary("s1", now=clock.t)
    # Two parallel 40 tok/s calls: 20 tokens over the 0.25s active span the
    # two shims share is 80 tok/s; the denominator is active time, not the
    # 30s window (claunch-7tehu).
    assert live["inflight"] == 2 and live["rate"] == 80.0


def test_openai_chunks_count_content_reasoning_and_tool_arguments():
    m = metering.Meter(session="s1", path="/chat/completions")
    m.headers(200, _Headers({"content-type": "text/event-stream"}))
    m.chunk(_openai_sse([
        _oa(choices=[{"index": 0, "delta": {"reasoning_content": "abc"}}]),
        _oa(choices=[{"index": 0, "delta": {"content": "hello"}}]),
        _oa(choices=[{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": "{\"a\":1}"}}]}}]),
    ]))
    assert m.out_chars == 3 + 5 + 7


def test_a_session_without_a_live_file_has_no_live_view(home):
    assert metering.live_summary("nobody") is None
    info = {"name": "nobody"}
    metering.attach(info, live=metering.live_index())
    assert "tps" not in info


def test_attach_carries_live_without_the_series_even_before_the_first_record(home):
    board = metering.LiveBoard("fp")
    board.begin(_streaming_meter("s9"))
    board.flush()
    info = {"name": "s9"}
    metering.attach(info, live=metering.live_index())
    assert info["tps"] == {"live": info["tps"]["live"]}
    assert info["tps"]["live"]["state"] == "waiting" and "series" not in info["tps"]["live"]
    metering.append("fp", _rec(session="s9", tps_total=33.0))
    info = {"name": "s9"}
    metering.attach(info, live=metering.live_index())
    assert info["tps"]["tps"] == 33.0 and info["tps"]["live"]["inflight"] == 1


def test_metering_live_api_answers_one_session(home, tmp_path):
    import asyncio

    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.manager import SessionManager
    from claude_launcher.daemon.mesh import MeshManager

    bearer = {"Authorization": "Bearer sekrit"}

    async def run():
        from aiohttp.test_utils import TestClient, TestServer

        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        client = TestClient(TestServer(build_app(
            mgr, "sekrit", started_at=time.monotonic(), mesh=MeshManager(mgr)
        )))
        await client.start_server()
        try:
            # Stamp the file just before the request: written before the app
            # was built, a loaded machine could age it out of
            # LIVE_RATE_WINDOW_S first and read rate 0. Advance the clock so
            # the active span is the 0.5s the tokens are counted over.
            clock = _Clock(time.time() - 1.0)
            board = metering.LiveBoard("fp", clock=clock)
            m = _streaming_meter("s1")
            board.begin(m)
            clock.t += 0.25
            m.chunk(_delta("x" * 80))
            clock.t += 0.25
            board.flush()
            one = await client.get("/api/metering/live?session=s1", headers=bearer)
            assert one.status == 200
            body = await one.json()
            assert body["session"] == "s1" and body["live"]["state"] == "streaming"
            assert body["live"]["rate"] > 0 and len(body["live"]["series"]) == 60
            none = await client.get("/api/metering/live?session=other", headers=bearer)
            assert (await none.json())["live"] is None
            bad = await client.get("/api/metering/live", headers=bearer)
            assert bad.status == 400
        finally:
            await mgr.shutdown_all()
            await client.close()

    asyncio.run(run())


@pytest.mark.slow_shim
def test_a_metering_shim_writes_the_live_file_and_ends_the_call(home, upstream, shims):
    base = routing.ensure_shim(upstream.url, {})
    fp = routing.fingerprint(upstream.url, {})
    req = urllib.request.Request(
        base + "v1/messages",
        data=json.dumps({"model": "m", "stream": True}).encode(),
        headers={"content-type": "application/json", "X-Claunch-Session": "s79"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()
    _wait_for_record(fp)
    deadline = time.monotonic() + 10
    live = None
    while time.monotonic() < deadline:
        live = metering.live_summary("s79")
        if live and live["inflight"] == 0:
            break
        time.sleep(0.05)
    assert live is not None and live["state"] == "idle"
    assert metering.live_file(fp, "s79").exists()


def test_web_page_draws_the_live_view_over_the_pty():
    from pathlib import Path

    static = Path(metering.__file__).with_name("web") / "static"
    js = (static / "app.js").read_text(encoding="utf-8")
    css = (static / "style.css").read_text(encoding="utf-8")
    for fn in ("tpsLiveText", "pollTermLive", "tpsSparkline", "termTpsReading"):
        assert f"function {fn}(" in js
    assert "/api/metering/live?session=" in js
    assert "const TPS_LIVE_POLL_MS = 500;" in js
    assert 'if (l.state === "idle") return "idle";' in js
    assert 'if (t && t.live) return t.live.state === "idle" ? " stale idle" : " live";' in js
    assert "#term-tps-overlay.live" in css and ".term-tps-chart polyline" in css


def test_the_hostile_wait_is_the_last_object_the_overlay_is_drawing():
    """A `waiting Ns` line is measured against this session's own first token
    (claunch-xzaza), and a busy session's local work carries how long it has
    run. Both facts ride the data the daemon already sends -- the rolling
    median time to first token (`ttft_ms_median`, `ttft_ms_n`) and the
    session's `last_activity_at` -- so nothing here reads a new endpoint.

    The baseline is this session's median and not an absolute threshold: a
    normal first token runs from 0.7 s to several seconds across sessions and
    models, so any single bound would be permanently crossed for some
    sessions and never for others. A session with fewer than two timed calls
    has no median, and its line stays exactly as it was -- one call is not a
    baseline (the same rule `tpsAvgLatencyText` already follows).
    """
    from pathlib import Path

    static = Path(metering.__file__).with_name("web") / "static"
    js = (static / "app.js").read_text(encoding="utf-8")
    for fn in ("tpsTtftBaseline", "tpsWaitBaselineText", "tpsSpan", "tpsWorkingText"):
        assert f"function {fn}(" in js
    # The baseline is the median, and it needs more than one call behind it.
    assert "!Number.isFinite(t.ttft_ms_median) || !(t.ttft_ms_n > 1)" in js
    # Below the line the wait is the session being itself; at it the multiple
    # is the finding. Compact callers keep the multiple and drop the words.
    assert "const TPS_WAIT_SLOW_RATIO = 1.5;" in js
    assert '` · ${times}× usual ${baseText}`' in js and "compact ? ` · ${times}×`" in js
    # The wait is drawn with the baseline; the live glance is not the only
    # reader, so the tooltip names the baseline and its sample count.
    assert "head + (typeof tpsWaitBaselineText === \"function\"" in js
    assert "this session's usual first token ${baseText}" in js
    # Local work carries its elapsed time, from the record's activity stamp,
    # and says nothing when there is no stamp to measure from.
    assert 'const ms = Date.parse((s && s.last_activity_at) || "");' in js
    assert 'if (secs < 10) return "working";' in js
    assert "return `working ${tpsSpan(secs)}`;" in js
    # The state reading is one function, with local work drawn from the
    # session's stamp, and the overlay draws its state block from that.
    assert "function tpsStateText(s, t, compact) {" in js
    assert js.count("tpsWorkingText(s)") >= 1
    assert 'el("div", "term-tps-state")' in js


def test_a_keystroke_prompt_is_the_fault_record_and_not_a_screen_parse():
    """A session parked on a tool approval draws `idle` otherwise
    (claunch-xzaza.1): the prompt drops the turn marker the daemon reads, and
    the overlay had no other way to see the stop. It reads the fault record,
    whose grade says what clears it -- the same source the rail's pill uses,
    so the two cannot disagree about one screen.

    The overlay's line is scoped to `resolved_by: "input"`: an account or
    provider fault is the rail's, and drawing it here would put two words
    where the pill already says more."""
    from pathlib import Path

    static = Path(metering.__file__).with_name("web") / "static"
    js = (static / "app.js").read_text(encoding="utf-8")
    assert "function tpsAwaiting(s) {" in js
    assert 'if (!f || !f.active || f.resolved_by !== "input") return null;' in js
    # The state reading names the prompt before any other state, and the
    # overlay draws its state block from that; the badge hover carries the
    # same awaiting title.
    assert "function tpsStateText(s, t, compact) {" in js
    assert "if (awaiting) return awaiting.text;" in js
    assert "const awaitingText = typeof tpsAwaiting === \"function\" ? tpsAwaiting(s) : null;" in js
    assert 'stateBadge.title = awaiting ? awaiting.title : tpsTooltip(t);' in js
    # The live branch had no tooltip at all; the prompt's hover is what
    # needed one. It is assigned every pass with the empty string included:
    # a prompt that was answered must take its hover with it, and the earlier
    # `if (parts.title) ...` form left the last one standing (peer review,
    # claunch-xzaza.1).
    assert "overlay.title = parts.title" in js and "\n        : \"\";" in js


def _two_sessions_streaming(clock, fp="fp", other_fp=None):
    """s1 and s2 streaming 40 and 80 chars every 0.25s (40 and 80 tok/s)."""
    a = metering.LiveBoard(fp, clock=clock)
    b = a if other_fp is None else metering.LiveBoard(other_fp, clock=clock)
    m1, m2 = _streaming_meter("s1"), _streaming_meter("s2")
    a.begin(m1)
    b.begin(m2)
    for _ in range(8):
        clock.t += 0.25
        m1.chunk(_delta("x" * 40))
        m2.chunk(_delta("x" * 80))
        _flush_until_written(a)
        if b is not a:
            _flush_until_written(b)
    return a, b


def _flush_until_written(board, attempts=20):
    """Flush until every live file the board owes has been replaced.

    ``flush`` swallows a failed atomic replace and leaves the session dirty
    for the next flush (a quarter of a second later in the shim): on Windows a
    scanner or indexer holding the old file open makes ``os.replace`` raise
    ``PermissionError`` for a moment. A test that flushes once per fake tick
    has no next tick, so a single failure on the last one drops that tick's
    chunk from the file (7 of 8 chunks read 35 tok/s, not 40; claunch-wgdcm).
    """
    for _ in range(attempts):
        board.flush()
        if not any(st["dirty"] for st in board._sessions.values()):
            return
        time.sleep(0.01)
    raise AssertionError("live board could not write its files")


def test_sessions_sharing_a_shim_carry_its_total_mean_and_count(home):
    """claunch-b28pp: parallel sessions on one shim show the shim's total
    throughput, the mean per session and how many sessions share it."""
    clock = _Clock()
    _two_sessions_streaming(clock)
    peers = metering.live_index()
    one = metering.live_summary("s1", now=clock.t, peers=peers)
    assert one["rate"] == 40.0
    assert one["parallel"] == {
        "sessions": 2, "total": 120.0, "mean": 60.0,
        "calls": 2, "counts": [1, 1],
        "by_session": [
            {"session": "s1", "calls": 1, "rate": 40.0, "self": True},
            {"session": "s2", "calls": 1, "rate": 80.0, "self": False},
        ],
        "estimated": True, "window_s": metering.LIVE_RATE_WINDOW_S,
    }
    assert metering.live_summary("s2", now=clock.t, peers=peers)["parallel"]["total"] == 120.0
    # Without the other sessions' files the summary cannot say, and does not.
    assert "parallel" not in metering.live_summary("s1", now=clock.t)


def test_an_uneven_split_names_each_sessions_calls_and_rate(home):
    """claunch-v4jgh: two sessions on one shim read "1+5", not an even mean.

    The card showed total ≈1249 and avg ≈624 while this session was one call
    at ≈152 and the other five at ≈1.1k; the mean alone looked like a
    contradiction. The counts are what says whose share is whose.
    """
    clock = _Clock()
    a = metering.LiveBoard("fp", clock=clock)
    b = metering.LiveBoard("fp", clock=clock)
    one = _streaming_meter("s1")
    a.begin(one)
    others = []
    for i in range(5):
        m = _streaming_meter("s2")
        b.begin(m)
        others.append(m)
    for _ in range(8):
        clock.t += 0.25
        one.chunk(_delta("x" * 40))
        for m in others:
            m.chunk(_delta("x" * 80))
        a.flush()
        b.flush()
    peers = metering.live_index()
    live = metering.live_summary("s1", now=clock.t, peers=peers)
    par = live["parallel"]
    assert par["sessions"] == 2
    assert par["counts"] == [1, 5]           # this session's calls first
    assert par["calls"] == 6
    assert par["by_session"][0]["self"] is True
    assert par["by_session"][0]["session"] == "s1"
    assert par["by_session"][0]["calls"] == 1
    assert par["by_session"][1]["calls"] == 5
    assert par["total"] == round(live["rate"] + par["by_session"][1]["rate"], 1)
    assert par["mean"] == round(par["total"] / 2, 1)
    # The other session reads the same structure with itself first.
    other = metering.live_summary("s2", now=clock.t, peers=peers)["parallel"]
    assert other["counts"] == [5, 1]
    assert other["by_session"][0]["self"] is True


def test_a_session_alone_on_its_shim_has_no_parallel_figure(home):
    clock = _Clock()
    _two_sessions_streaming(clock, fp="fpa", other_fp="fpb")
    peers = metering.live_index()
    assert "parallel" not in metering.live_summary("s1", now=clock.t, peers=peers)
    groups = metering.live_groups(peers, now=clock.t)
    assert set(groups) == {"fpa", "fpb"}
    assert groups["fpa"]["rates"] == {"s1": 40.0}


def test_a_quiet_session_does_not_count_as_parallel(home):
    clock = _Clock()
    board, _ = _two_sessions_streaming(clock)
    for m in [c["meter"] for c in board._sessions["s2"]["calls"].values()]:
        board.end(m)
    board.flush()
    later = clock.t + metering.LIVE_RATE_WINDOW_S + 1
    clock.t = later
    board.flush()  # s1 still in flight: its heartbeat keeps it fresh
    peers = metering.live_index()
    assert metering.live_groups(peers, now=later)["fp"]["rates"].keys() == {"s1"}
    assert "parallel" not in metering.live_summary("s1", now=later, peers=peers)


def test_attach_hangs_parallel_on_the_rows_live_brief(home):
    clock = _Clock()
    _two_sessions_streaming(clock)
    live = metering.live_index()
    groups = metering.live_groups(live, now=clock.t)
    info = {"name": "s2"}
    metering.attach(info, live=live, groups=groups)
    assert info["tps"]["live"]["parallel"]["sessions"] == 2
    assert info["tps"]["live"]["parallel"]["mean"] == 60.0


def test_claunch_tps_summary_line_names_the_cache_share():
    """``claunch tps`` prints the cache share and the write count on one line.

    The share rides in parentheses right after the cache reads it describes,
    so the percentage and the total under it are about the same calls
    (summarize's ratio is summed over the records it counted). The wording is
    pinned here because a summary line is what a person reads first and it
    has no renderer to test in (claunch-k196e.3).
    """
    from claude_launcher import cli

    s = metering.summarize([_rec(input_tokens=1000, cache_read=3000, cache_write=50)])
    lines = cli._tps_summary_lines("all", s)
    assert lines[0] == "  all"
    # 3,000 of (1,000 + 3,000 + 50) prompt tokens.
    assert lines[1] == (
        "    requests 1 (counted 1)  out 100 tok  in 1000 tok  "
        "cache-read 3000 tok (74.1% of prompt)  cache-write 50 tok"
    )
    # A record that cannot give a share prints none, and the parenthesis does
    # not appear even though the reads and writes are still counted.
    plain = metering.summarize([_rec(input_tokens=None, cache_read=None,
                                     cache_write=None)])
    assert plain["cache_hit_ratio"] is None
    assert "cache-read 0 tok  cache-write 0 tok" in cli._tps_summary_lines("all", plain)[1]
    assert "% of prompt" not in cli._tps_summary_lines("all", plain)[1]


def test_claunch_tps_prints_live_totals_by_proxy(home, capsys):
    from claude_launcher import cli

    clock = _Clock()
    _two_sessions_streaming(clock)
    lines = cli._tps_live_lines(metering.live_groups(metering.live_index(), now=clock.t))
    assert lines[1].split() == ["fp", "sessions", "2", "calls", "2", "total", "120.0", "mean", "60.0"]
    assert lines[2].split() == ["s1", "40.0", "(1", "calls)", "s2", "80.0", "(1", "calls)"]
    assert cli._tps_live_lines({}) == []


def test_web_page_draws_only_the_sessions_own_live_reading():
    """claunch-waakh: the dashboard no longer draws the shim's other sessions.

    The rail line, card chip, overlay and tooltip carry the session's own
    reading only. The daemon still computes and sends
    `live.parallel` (and `claunch tps` prints it), so those payload tests
    above stay; what must not come back is any dashboard code that renders
    it -- its totals made the rail line as wide as the number of peers. The
    session's own subagent calls are already inside its figures: they run
    under the same session name.
    """
    from pathlib import Path

    static = Path(metering.__file__).with_name("web") / "static"
    js = (static / "app.js").read_text(encoding="utf-8")
    assert "tpsParallelText(" not in js
    assert "tpsParallelTooltip(" not in js
    assert "term-tps-parallel" not in js


# --------------------------------------------------------------------------- #
# claunch-hmzq6: stale live files are removed
# --------------------------------------------------------------------------- #
def _live_doc(session: str, fp: str, updated: float) -> dict:
    return {"session": session, "fingerprint": fp, "updated": updated,
            "inflight": 0, "waiting": 0, "since": None, "moved": None,
            "model": None, "bin_s": metering.LIVE_BIN_S, "bins": [],
            "tokens_per_char": metering.LIVE_TOKENS_PER_CHAR}


def _put_live(session: str, fp: str, age: float, now: float):
    import os

    path = metering.live_file(fp, session)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_live_doc(session, fp, now - age)), encoding="utf-8")
    os.utime(path, (now - age, now - age))
    return path


def test_prune_live_removes_old_files_and_keeps_recent_ones(home):
    now = time.time()
    age = metering.LIVE_PRUNE_AGE_S
    old = _put_live("dead", "fp", age + 60, now)
    edge = _put_live("idle", "fp", age - 60, now)
    fresh = _put_live("busy", "fp", 1, now)
    # A rename the shim never finished leaves a .tmp beside the files.
    import os

    tmp = old.with_name(old.name + ".123.tmp")
    tmp.write_text("{}", encoding="utf-8")
    os.utime(tmp, (now - age - 60, now - age - 60))
    other = metering.live_dir() / "README"
    other.write_text("x", encoding="utf-8")
    os.utime(other, (now - age - 60, now - age - 60))

    assert metering.prune_live(now=now) == 2
    assert not old.exists() and not tmp.exists()
    assert edge.exists() and fresh.exists()
    assert other.exists()  # only the shim's own file kinds are touched
    assert metering.prune_live(now=now) == 0


def test_live_index_keeps_its_shape_after_a_prune(home):
    now = time.time()
    _put_live("dead", "fp", metering.LIVE_PRUNE_AGE_S + 60, now)
    _put_live("busy", "fp", 1, now)
    _put_live("busy", "fp2", 1, now)
    before = metering.live_index()
    assert set(before) == {"dead", "busy"}
    metering.prune_live(now=now)
    after = metering.live_index()
    assert set(after) == {"busy"}
    assert after["busy"] == before["busy"]
    assert metering.live_groups(after, now=now) == metering.live_groups(
        {"busy": before["busy"]}, now=now)
    # The reader's cache does not keep the removed file's entry.
    assert not any("dead@" in key for key in metering._live_cache)


def test_prune_live_without_a_live_directory_removes_nothing(home):
    assert not metering.live_dir().exists()
    assert metering.prune_live() == 0


def test_the_daemon_runs_the_live_prune_and_stops_it(home, monkeypatch):
    import asyncio

    from claude_launcher.daemon import api

    calls = []
    monkeypatch.setattr(metering, "prune_live", lambda: calls.append(1) or 0)
    monkeypatch.setattr(metering, "LIVE_PRUNE_INTERVAL_S", 0.01)

    async def run():
        app = {"live_prune": {"task": None}}
        await api._start_live_prune(app)
        task = app["live_prune"]["task"]
        for _ in range(200):
            if len(calls) >= 2:
                break
            await asyncio.sleep(0.01)
        await api._stop_live_prune(app)
        return task

    task = asyncio.run(run())
    assert len(calls) >= 2  # it repeats on the interval
    assert task.cancelled()


def test_build_app_registers_the_live_prune(home):
    from claude_launcher.daemon import api
    from claude_launcher.daemon.manager import SessionManager

    async def build():
        mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
        return api.build_app(mgr, "sekrit", started_at=time.monotonic())

    app = __import__("asyncio").run(build())
    assert api._start_live_prune in app.on_startup
    # Shutdown hooks are wrapped to time them; the wrapper keeps the name.
    assert "_stop_live_prune" in [h.__name__ for h in app.on_shutdown]
    assert app["live_prune"] == {"task": None}


# --------------------------------------------------------------------------- #
# cumulative window and burst TTFT cap (claunch-7tehu)
# --------------------------------------------------------------------------- #
def test_burst_provider_ttft_cap_example():
    """TTFT 5s, generation 0.1s, 100 tokens: the raw generation rate is 1000
    tok/s; the 2s of first-token wait beyond the 3000ms cap is active time, so
    100 / (0.1 + 2.0) = 47.62 tok/s."""
    rec = _rec(stream=True, ttft_ms=5000, generation_ms=100, total_ms=5100,
               output_tokens=100, tps=1000.0, tps_total=19.61)
    assert metering.TTFT_CAP_MS == 3000
    assert metering.active_seconds(rec) == 2.1
    # The same span as total - min(ttft, cap): 5.1s - 3.0s.
    assert metering.active_seconds(rec) == pytest.approx(
        rec["total_ms"] / 1000 - min(rec["ttft_ms"], metering.TTFT_CAP_MS) / 1000)
    assert metering.corrected_generation_tps(rec) == 47.62


def test_burst_ttft_cap_leaves_ordinary_calls_unchanged():
    """A first token within 3000ms keeps the generation window it measured."""
    for ttft in (0, 500, 2999, 3000):
        rec = _rec(stream=True, ttft_ms=ttft, generation_ms=100,
                   total_ms=ttft + 100, output_tokens=100, tps=1000.0)
        assert metering.active_seconds(rec) == 0.1
        assert metering.corrected_generation_tps(rec) == 1000.0
    # Just over the cap: only the excess is added.
    over = _rec(stream=True, ttft_ms=3001, generation_ms=100,
                total_ms=3101, output_tokens=100)
    assert metering.active_seconds(over) == pytest.approx(0.101)
    assert metering.corrected_generation_tps(over) == 990.1


def test_old_records_are_read_by_the_same_rule_without_migration():
    """A record written before ``generation_ms`` existed carries ``total_ms``
    and ``ttft_ms``; their difference is the generation window."""
    old = _rec(stream=True, ttft_ms=5000, total_ms=5100, output_tokens=100)
    assert "generation_ms" not in old
    assert metering.active_seconds(old) == 2.1
    assert metering.corrected_generation_tps(old) == 47.62
    old_ok = _rec(stream=True, ttft_ms=2000, total_ms=2100, output_tokens=100)
    assert metering.active_seconds(old_ok) == 0.1
    assert metering.corrected_generation_tps(old_ok) == 1000.0


def test_whole_body_and_unmeasurable_calls():
    """No first token to split off: the whole call is the active time, the
    same basis ``tps_total`` used. A record with nothing to divide gives None."""
    whole = _rec(stream=False, ttft_ms=None, ttfb_ms=1800, total_ms=2000,
                 output_tokens=100, tps=None, tps_total=50.0)
    assert metering.active_seconds(whole) == 2.0
    assert metering.corrected_generation_tps(whole) == 50.0
    assert metering.active_seconds({}) is None
    assert metering.corrected_generation_tps({"output_tokens": 0}) is None
    assert metering.corrected_generation_tps(
        {"stream": True, "output_tokens": 5, "generation_ms": 0,
         "ttft_ms": 1000}) is None


def test_window_tps_aggregates_short_turns_and_excludes_local_tool_gaps():
    """The 30-second window sums tokens and active seconds of the calls in it;
    the 20-second gap between two calls (a local tool run) is in neither half."""
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    a = _rec(ts=_ago(25), stream=True, ttft_ms=3000, generation_ms=1000,
             total_ms=4000, output_tokens=20)
    b = _rec(ts=_ago(5), stream=True, ttft_ms=2000, generation_ms=1000,
             total_ms=3000, output_tokens=40)
    burst = _rec(ts=_ago(2), stream=True, ttft_ms=5000, generation_ms=100,
                 total_ms=5100, output_tokens=100)
    outside = _rec(ts=_ago(45), stream=True, ttft_ms=1000, generation_ms=1000,
                   total_ms=2000, output_tokens=100)
    empty = _rec(ts=_ago(1), stream=True, ttft_ms=1000, generation_ms=1000,
                 total_ms=2000, output_tokens=0)
    tps, calls = metering.window_tps([a, b, burst, outside, empty], now=now)
    # 160 tokens over (1.0 + 1.0 + 2.1) = 4.1s of active time.
    assert tps == 39.02 and calls == 3
    assert metering.TPS_WINDOW_S == 30.0
    assert metering.LIVE_RATE_WINDOW_S == metering.TPS_WINDOW_S
    assert metering.window_tps([], now=now) == (None, 0)


def test_session_summary_carries_the_cumulative_window_fields(home):
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    metering.append("fp1", _rec(session="s1", ts=_ago(12), stream=True,
                                ttft_ms=2000, generation_ms=1000,
                                total_ms=3000, output_tokens=30, tps=30.0,
                                tps_total=10.0))
    metering.append("fp1", _rec(session="s1", ts=_ago(2), stream=True,
                                ttft_ms=5000, generation_ms=100,
                                total_ms=5100, output_tokens=100, tps=1000.0,
                                tps_total=19.61))
    got = metering.session_summary("s1", now=now)
    # The last call's own fields keep their old meanings: `tps` is the
    # whole-call rate `reported_tps` always returned, and `ttft_ms` the wait.
    assert got["tps"] == 19.61
    assert got["ttft_ms"] == 5000
    # The cumulative window adds its own fields: 130 tokens over 3.1s active.
    assert got["tps_window"] == 41.94
    assert got["tps_window_s"] == 30.0
    assert got["tps_window_calls"] == 2


def test_live_active_seconds_exclude_a_local_tool_gap(home):
    """After a finished call, 20s of local tool work adds no active bin, so
    the next short call's rate is not diluted by the gap."""
    clock = _Clock(1000.0)
    board = metering.LiveBoard("fp", clock=clock)
    m = _streaming_meter("s1")
    board.begin(m)
    clock.t += 1.0
    m.chunk(_delta("x" * 400))         # 100 tokens over ~1s of active time
    m.finish()
    board.end(m, {"output_tokens": 100})
    board.flush()
    clock.t += 20.0                     # local tool work: no call in flight
    board.flush()
    live = metering.live_summary("s1", now=clock.t)
    # 100 tokens over the call's active second, not over the 21s since it began.
    assert live["rate"] == 100.0
    assert live["active_s"] == 1.0


def test_live_reader_adds_only_the_burst_wait_beyond_the_cap(home):
    clock = _Clock(1000.0)
    board = metering.LiveBoard("fp", clock=clock)
    m = _streaming_meter("s1")
    # A burst provider: first token arrives 5s into the call.
    m.first_token = m.started + 5.0
    board.begin(m)
    clock.t += 5.5
    m.chunk(_delta("x" * 40))          # 10 tokens
    board.flush()
    doc = json.loads(metering.live_file("fp", "s1").read_text(encoding="utf-8"))
    # Active span is [since + 3.0s cap, now 5.5s] = 2.5s; raw generation
    # half a second would have read 20 tok/s instead of 4.
    assert doc["active"] == [[1003.0, 0.5], [1003.5, 0.5], [1004.0, 0.5],
                             [1004.5, 0.5], [1005.0, 0.5]]
    live = metering.live_summary("s1", now=clock.t)
    assert live["active_s"] == 2.5
    assert live["rate"] == 4.0


def test_old_live_file_without_active_gives_no_live_rate(home):
    """claunch-3v27g.1: a live file from a shim that predates ``active``
    cannot tell how long its tokens took. Occupied token slots are not active
    time: a burst in one slot must not become a tiny denominator."""
    now = 1012.0
    doc = {"session": "s1", "fingerprint": "fp", "updated": now, "inflight": 1,
           "waiting": 0, "since": now - 12.0, "moved": now, "model": "m",
           "bin_s": metering.LIVE_BIN_S,
           "bins": [[1000.0, 3093.83], [1010.0, 500.0]], "tokens_per_char": 0.25}
    live = metering.live_summary("s1", now=now, docs=[doc])
    assert live["state"] == "streaming" and live["inflight"] == 1
    assert live["active_s"] == 0.0
    assert live["rate"] == 0.0
    assert live["series"] == [0.0] * int(metering.LIVE_SPAN_S / metering.LIVE_BIN_S)


def test_old_live_file_tokens_stay_out_of_a_new_shims_rate(home):
    """When a new shim's file has active seconds, tokens from an old shim's
    file cannot share that denominator and inflate the rate."""
    now = 1010.0
    old = {"session": "s1", "fingerprint": "old", "updated": now, "inflight": 0,
           "waiting": 0, "since": None, "moved": None, "model": None,
           "bin_s": metering.LIVE_BIN_S,
           "bins": [[1000.0, 3000.0]], "tokens_per_char": 0.25}
    new = {"session": "s1", "fingerprint": "new",
           "live_format": metering.LIVE_FORMAT, "updated": now, "inflight": 1,
           "waiting": 0, "since": now - 2.0, "moved": now, "model": "m",
           "bin_s": metering.LIVE_BIN_S,
           "bins": [[1009.5, 50.0]], "active": [[1009.5, 0.5]],
           "tokens_per_char": 0.25}
    live = metering.live_summary("s1", now=now, docs=[old, new])
    assert live["rate"] == 100.0


def test_live_file_carries_the_format_version(home):
    clock = _Clock()
    board = metering.LiveBoard("fp", clock=clock)
    board.begin(_streaming_meter())
    board.flush()
    doc = json.loads(metering.live_file("fp", "s1").read_text(encoding="utf-8"))
    assert doc["live_format"] == metering.LIVE_FORMAT == 2
