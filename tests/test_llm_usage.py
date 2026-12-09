"""The daemon's own LLM calls, metered (claunch-60y0d, daemon/llm_usage.py).

Each feature that calls a model outside the routing shim -- briefing,
observer, search embedding/rerank, Jev -- appends one line per call to the
daemon's LLM ledger, and the Stats page reads it back per window, provider,
feature and session. The endpoints here are local aiohttp servers answering
in each protocol's shape.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import OrderedDict
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from aiohttp import web as aioweb
from aiohttp.test_utils import TestServer, make_mocked_request

from claude_launcher import store
from claude_launcher.daemon import api, briefing, jev, llm_usage, megathread_route, observer, rag


def _lines():
    now = time.time()
    return llm_usage.load(now - 86400, now + 60)


# A fixed local mid-day for the tests that read the "today" window: its lower
# bound is local midnight, so a ``now`` read off the wall clock in the first
# or last seconds of a day put the test's own lines outside it (claunch-y395o).
MIDDAY = time.mktime((2026, 6, 15, 12, 0, 0, 0, 0, -1))


# --------------------------------------------------------------------------- #
# the usage shapes
# --------------------------------------------------------------------------- #
def test_parts_of_reads_each_protocols_usage_shape():
    # OpenAI: the prompt holds the cached part, which is taken out of input.
    assert llm_usage.parts_of({"prompt_tokens": 100, "completion_tokens": 20,
                               "prompt_tokens_details": {"cached_tokens": 30}}) == {
        "input": 70, "cache_read": 30, "cache_write": 0, "output": 20}
    # DeepSeek's own cache counter (the observer's provider).
    assert llm_usage.parts_of({"prompt_tokens": 100, "completion_tokens": 5,
                               "prompt_cache_hit_tokens": 90})["input"] == 10
    # Anthropic counts the three input parts apart.
    assert llm_usage.parts_of({"input_tokens": 7, "output_tokens": 3,
                               "cache_read_input_tokens": 50,
                               "cache_creation_input_tokens": 4}) == {
        "input": 7, "cache_read": 50, "cache_write": 4, "output": 3}
    # An embeddings / rerank answer that reports only a total is all input.
    assert llm_usage.parts_of({"total_tokens": 12})["input"] == 12
    assert llm_usage.parts_of({"prompt_tokens": 9, "total_tokens": 9})["input"] == 9
    # No count at all is "not reported", never zero.
    assert llm_usage.parts_of({}) is None
    assert llm_usage.parts_of(None) is None
    assert llm_usage.parts_of({"billed_units": {"search_units": 1}}) is None


def test_split_usage_shares_sum_to_the_reported_count():
    shares = llm_usage.split_usage({"prompt_tokens": 101}, [1, 1, 1])
    assert [llm_usage.parts_of(s)["input"] for s in shares] == [33, 33, 35]
    shares = llm_usage.split_usage({"prompt_tokens": 10}, [0, 0])
    assert sum(llm_usage.parts_of(s)["input"] for s in shares) == 10
    assert llm_usage.split_usage(None, [3, 4]) == [None, None]


# --------------------------------------------------------------------------- #
# the ledger and its reading
# --------------------------------------------------------------------------- #
def test_record_and_overview_group_by_feature_provider_and_session():
    now = MIDDAY
    old = now - 40 * 86400
    llm_usage.record("briefing", provider="ds", model="m1", session="s1",
                     usage={"prompt_tokens": 10, "completion_tokens": 5}, at=now - 5)
    llm_usage.record("observer", provider="ds", model="m2", session="s1",
                     usage={"prompt_tokens": 100, "completion_tokens": 1,
                            "prompt_cache_hit_tokens": 60}, at=now - 4)
    llm_usage.record("embedding", endpoint="https://emb.example/v1", model="e",
                     purpose="index", session="s2", usage={"total_tokens": 7}, at=now - 3)
    llm_usage.record("rerank", provider="fw", model="r", purpose="query",
                     usage={"billed_units": {"search_units": 1}}, at=now - 2)
    llm_usage.record("briefing", provider="ds", model="m1", session="s2",
                     ok=False, error="HTTP 500", at=now - 1)
    llm_usage.record("briefing", provider="ds", model="m1", session="s1",
                     usage={"prompt_tokens": 1000}, at=old)

    d = llm_usage.overview("today", now=now)
    t = d["totals"]
    assert t["calls"] == 5 and t["errors"] == 1 and t["unreported"] == 2
    assert t["total"] == 15 + 101 + 7
    assert t["cache_read"] == 60 and t["input"] == 10 + 40 + 7

    features = {r["feature"]: r for r in d["features"]}
    assert [r["feature"] for r in d["features"]] == ["briefing", "observer", "embedding", "rerank"]
    assert features["briefing"]["calls"] == 2 and features["briefing"]["errors"] == 1
    assert features["rerank"]["unreported"] == 1 and features["rerank"]["total"] == 0

    providers = {r["provider"]: r for r in d["providers"]}
    # A typed endpoint belongs to no provider; its host names it.
    assert set(providers) == {"ds", "emb.example", "fw"}
    assert {m["model"] for m in providers["ds"]["models"]} == {"m1", "m2"}

    sessions = {r["session"]: r for r in d["sessions"]}
    assert sessions["s1"]["total"] == 116
    assert {f["feature"] for f in sessions["s1"]["features"]} == {"briefing", "observer"}
    assert sessions[""]["calls"] == 1          # the rerank, about no session
    assert d["days"][-1]["features"]["observer"] == 101

    # The 40-day-old line is outside every window the page offers.
    month = llm_usage.overview("month", now=now)
    assert month["totals"]["calls"] == 5
    assert len(month["days"]) == 30

    narrowed = llm_usage.overview("today", provider="ds", now=now)
    assert narrowed["totals"]["calls"] == 3
    assert {p["provider"] for p in narrowed["all_providers"]} == {"ds", "emb.example", "fw"}
    one = llm_usage.overview("today", session="s2", now=now)
    assert one["totals"]["calls"] == 2


def test_record_never_raises_and_a_torn_line_is_skipped(monkeypatch):
    llm_usage.record("briefing", provider="p", usage={"prompt_tokens": 1})
    path = next(llm_usage.ledger_dir().glob("*.jsonl"))
    with path.open("a", encoding="utf-8") as fh:
        fh.write('{"ts": 1, "feat')
    assert len(_lines()) == 1
    monkeypatch.setattr(llm_usage, "ledger_dir", lambda: (_ for _ in ()).throw(OSError("full")))
    assert llm_usage.record("briefing") is None


def test_record_shared_writes_one_line_per_owner():
    llm_usage.record_shared("embedding", ["s1", "s2", "s1", ""], [10, 10, 10, 10],
                            {"prompt_tokens": 40}, model="e", purpose="index")
    by = {l["session"]: l["input"] for l in _lines()}
    assert by == {"s1": 20, "s2": 10, "": 10}


def test_a_shared_request_counts_as_one_call():
    # Two embedding requests over three sessions' inputs, the second failed:
    # two calls and one error overall, while each session row counts each
    # request it took part in once (review of claunch-60y0d @ 038f589c).
    llm_usage.record_shared("embedding", ["s1", "s2", "s3"], [1, 1, 1],
                            {"prompt_tokens": 30}, model="e", purpose="index")
    llm_usage.record_shared("embedding", ["s1", "s2", "s3"], [1, 1, 1],
                            None, model="e", purpose="index", ok=False, error="HTTP 500")
    out = llm_usage.overview("today")
    assert out["totals"]["calls"] == 2
    assert out["totals"]["errors"] == 1
    assert out["totals"]["unreported"] == 1
    assert out["totals"]["input"] == 30
    (feature,) = [f for f in out["features"] if f["feature"] == "embedding"]
    assert (feature["calls"], feature["errors"]) == (2, 1)
    assert [(p["provider"], p["calls"]) for p in out["providers"]] == [("unknown", 2)]
    assert sum(d["calls"] for d in out["days"]) == 2
    rows = {s["session"]: (s["calls"], s["errors"], s["input"]) for s in out["sessions"]}
    assert rows == {"s1": (2, 1, 10), "s2": (2, 1, 10), "s3": (2, 1, 10)}
    # A provider-narrowed view keeps the same count; a session-narrowed view
    # counts the requests that session took part in.
    assert llm_usage.overview("today", provider="unknown")["totals"]["calls"] == 2
    one = llm_usage.overview("today", session="s3")
    assert (one["totals"]["calls"], one["totals"]["errors"], one["totals"]["input"]) == (2, 1, 10)


# --------------------------------------------------------------------------- #
# the cost estimate (claunch-60y0d.1)
# --------------------------------------------------------------------------- #
def test_overview_estimates_cost_from_the_price_table_per_model():
    now = MIDDAY
    # m1: 1000 read, 4000 cached read, 500 output; m2 has no price row.
    llm_usage.record("briefing", provider="ds", model="m1", session="s1",
                     usage={"prompt_tokens": 5000, "prompt_cache_hit_tokens": 4000,
                            "completion_tokens": 500}, at=now - 3)
    llm_usage.record("observer", provider="ds", model="m2", session="s1",
                     usage={"prompt_tokens": 200, "completion_tokens": 10}, at=now - 2)
    llm_usage.record("rerank", provider="fw", model="r", at=now - 1)   # no tokens
    prices = {"m1": {"input": 2.0, "cache_read": 0.5, "output": 8.0}}
    d = llm_usage.overview("today", now=now, prices=prices, currency="₩")
    m1_cost = (2.0 * 1000 + 0.5 * 4000 + 8.0 * 500) / 1e6
    t = d["totals"]
    assert (t["input"], t["cache_read"], t["output"]) == (1200, 4000, 510)
    assert abs(t["cost"] - m1_cost) < 1e-12
    assert (t["priced_tokens"], t["unpriced_tokens"]) == (5500, 210)
    assert d["currency"] == "₩"
    features = {r["feature"]: r for r in d["features"]}
    assert abs(features["briefing"]["cost"] - m1_cost) < 1e-12
    assert features["observer"]["cost"] == 0 and features["observer"]["unpriced_tokens"] == 210
    models = {m["model"]: m for m in d["providers"][0]["models"]}
    assert models["m1"]["priced_tokens"] == 5500 and models["m2"]["priced_tokens"] == 0
    assert abs(d["sessions"][0]["cost"] - m1_cost) < 1e-12
    assert abs(d["days"][-1]["cost"] - m1_cost) < 1e-12
    # No table: nothing is priced, every reported token is unpriced.
    bare = llm_usage.overview("today", now=now)
    assert bare["totals"]["cost"] == 0 and bare["totals"]["unpriced_tokens"] == 5710


def _local_today(hour: int, minute: int, second: float) -> float:
    t = time.localtime()
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, hour, minute, 0, 0, 0, -1)) + second


@pytest.mark.parametrize("instant", [(0, 0, 2.0), (0, 0, 45.0), (23, 59, 59.5)],
                         ids=["2s-after-midnight", "45s-after-midnight", "just-before-midnight"])
@pytest.mark.parametrize("check", [
    "test_record_and_overview_group_by_feature_provider_and_session",
    "test_overview_estimates_cost_from_the_price_table_per_model",
    "test_the_reader_folds_only_what_was_appended_and_waits_for_a_torn_tail",
    "test_a_replaced_ledger_file_is_read_again_from_the_start",
    "test_a_now_before_the_last_line_reads_the_window_afresh",
    "test_the_session_rows_are_capped_and_the_total_kept",
])
def test_the_today_window_tests_hold_at_either_edge_of_the_day(monkeypatch, check, instant):
    # These tests stamp their lines a few seconds around their ``now`` and
    # read the "today" window, whose lower bound is local midnight. Read off
    # the wall clock, a run in the first minute of a day put some lines in
    # yesterday, and one in its last second read a window that began
    # tomorrow; the totals came out short (claunch-y395o).
    at = _local_today(*instant)
    monkeypatch.setattr(time, "time", lambda: at)
    kwargs = {"monkeypatch": monkeypatch} if check.endswith("capped_and_the_total_kept") else {}
    globals()[check](**kwargs)


def test_rate_for_reads_a_flat_or_a_provider_keyed_table():
    flat = {"m": {"input": 1.0}}
    assert llm_usage.rate_for(flat, "ds", "m") == {"input": 1.0}
    assert llm_usage.rate_for(flat, "ds", "other") is None
    nested = {"ds": {"m": {"input": 3.0}}, "m": {"input": 1.0}}
    assert llm_usage.rate_for(nested, "ds", "m") == {"input": 3.0}
    assert llm_usage.rate_for(nested, "fw", "m") == {"input": 1.0}
    star = {"ds": {"m": {"input": 3.0}}, "*": {"m": {"input": 2.0}}}
    assert llm_usage.rate_for(star, "ds", "m") == {"input": 3.0}
    assert llm_usage.rate_for(star, "fw", "m") == {"input": 2.0}
    assert llm_usage.rate_for(star, "", "m") == {"input": 2.0}
    assert llm_usage.rate_for(None, "ds", "m") is None
    assert llm_usage.rate_for(flat, "ds", "") is None


def test_cache_write_is_priced_at_the_input_rate_unless_set():
    line = {"reported": True, "input": 0, "cache_read": 0, "cache_write": 1_000_000, "output": 0}
    assert llm_usage.line_cost(line, {"input": 3.0}) == 3.0
    assert llm_usage.line_cost(line, {"input": 3.0, "cache_write": 3.75}) == 3.75
    assert llm_usage.line_cost(line, {"input": 3.0, "cache_write": 0}) == 0
    assert llm_usage.line_cost({**line, "reported": False}, {"input": 3.0}) is None
    assert llm_usage.line_cost(line, None) is None


def test_a_shared_request_is_priced_once_overall_and_by_share_per_session():
    llm_usage.record_shared("embedding", ["s1", "s2"], [1, 3], {"prompt_tokens": 400},
                            provider="ds", model="e", purpose="index")
    out = llm_usage.overview("today", prices={"e": {"input": 10.0}})
    assert abs(out["totals"]["cost"] - 400 * 10.0 / 1e6) < 1e-12
    rows = {s["session"]: s["cost"] for s in out["sessions"]}
    assert abs(rows["s1"] - 100 * 10.0 / 1e6) < 1e-12
    assert abs(rows["s2"] - 300 * 10.0 / 1e6) < 1e-12


def test_route_prices_from_the_settings_table():
    llm_usage.record("observer", provider="ds", model="m", session="s1",
                     usage={"prompt_tokens": 1_000_000})
    store.set_daemon_field("model_prices", {"m": {"input": 2.5}})
    store.set_daemon_field("model_price_currency", "€")

    async def run():
        return await api.h_stats_llm_usage(make_mocked_request("GET", "/api/stats/llm-usage"))

    import json
    body = json.loads(asyncio.run(run()).text)
    assert body["currency"] == "€" and body["totals"]["cost"] == 2.5


# --------------------------------------------------------------------------- #
# the call sites
# --------------------------------------------------------------------------- #
async def _serve(handler, path):
    app = aioweb.Application()
    app.router.add_post(path, handler)
    server = TestServer(app)
    await server.start_server()
    return server


def test_briefing_call_meters_success_and_failure():
    # one failed row is the point here, so the 503 is not retried (llm_retries 0;
    # the retry itself is tests/test_llm_retry.py)
    store.set_daemon_field("llm_retries", 0)

    async def run():
        state = {"status": 200}

        async def chat(request):
            if state["status"] != 200:
                return aioweb.json_response({"error": "x"}, status=state["status"])
            return aioweb.json_response({
                "choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 2}})

        server = await _serve(chat, "/v1/chat/completions")
        cfg = {"endpoint": str(server.make_url("/v1/chat/completions")), "model": "bm",
               "api_key": "k", "max_tokens": 64, "params": {}, "provider": ""}
        try:
            await briefing.call_llm(cfg, "p", session="s7", purpose="card")
            state["status"] = 503
            try:
                await briefing.call_llm(cfg, "p", session="s7", purpose="card")
            except briefing.BriefingError:
                pass
            else:
                raise AssertionError("503 must raise")
        finally:
            await server.close()

    asyncio.run(run())
    first, second = _lines()
    assert first["feature"] == "briefing" and first["session"] == "s7"
    assert first["purpose"] == "card" and first["model"] == "bm"
    assert first["provider"] == "127.0.0.1" and first["total"] == 13 and first["ok"]
    assert second["ok"] is False and second["error"] == "HTTP 503"
    assert second["reported"] is False


def test_observer_call_meters_the_session_it_was_about():
    async def run():
        async def chat(request):
            return aioweb.json_response({
                "choices": [{"message": {"content": '{"events": [], "summary": "s"}'},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 4,
                          "prompt_cache_hit_tokens": 40}})

        server = await _serve(chat, "/v1/chat/completions")
        cfg = {"endpoint": str(server.make_url("/v1/chat/completions")), "model": "om",
               "api_key": "k", "provider": "", "profile": "p"}
        try:
            await observer.complete(cfg, [{"role": "user", "content": "x"}], session="s9")
        finally:
            await server.close()

    asyncio.run(run())
    [line] = _lines()
    assert line["feature"] == "observer" and line["session"] == "s9"
    assert line["input"] == 10 and line["cache_read"] == 40 and line["output"] == 4


def test_embedding_is_shared_over_the_documents_sessions():
    async def run():
        async def emb(request):
            body = await request.json()
            rows = [{"index": i, "embedding": [1.0, 0.0]} for i, _ in enumerate(body["input"])]
            return aioweb.json_response({"data": rows, "usage": {"prompt_tokens": 30,
                                                                 "total_tokens": 30}})

        server = await _serve(emb, "/v1/embeddings")
        cfg = dict(store.RAG_DEFAULTS)
        cfg.update({"base_url": str(server.make_url("/v1")), "api_key": "k",
                    "embedding_model": "e", "batch": 8})
        try:
            client = rag.RagClient(cfg)
            await client.embed(["aaaa", "bb", "bb"], owners=["s1", "s2", "s2"])
            await client.embed(["query"], purpose="query")
        finally:
            await server.close()

    asyncio.run(run())
    lines = _lines()
    index = {l["session"]: l["input"] for l in lines if l["purpose"] == "index"}
    assert index == {"s1": 15, "s2": 15}
    [query] = [l for l in lines if l["purpose"] == "query"]
    assert query["session"] == "" and query["input"] == 30


def test_rerank_meters_its_model_and_a_bad_body():
    async def run():
        state = {"body": None}

        async def rr(request):
            if state["body"] is not None:
                return aioweb.Response(text=state["body"], status=200)
            return aioweb.json_response({"results": [{"index": 0, "relevance_score": 0.5}],
                                         "usage": {"total_tokens": 7}})

        server = await _serve(rr, "/v1/rerank")
        cfg = dict(store.RAG_DEFAULTS)
        cfg.update({"base_url": str(server.make_url("/v1")), "api_key": "k",
                    "rerank_model": "rr-1"})
        try:
            client = rag.RagClient(cfg)
            assert await client.rerank("q", ["d"], 1) == [(0, 0.5)]
            state["body"] = "<html>"
            try:
                await client.rerank("q", ["d"], 1)
            except rag.RagError:
                pass
            else:
                raise AssertionError("a non-JSON body must raise")
        finally:
            await server.close()

    asyncio.run(run())
    good, bad = _lines()
    assert good["feature"] == "rerank" and good["purpose"] == "query"
    assert good["model"] == "rr-1" and good["ok"]
    assert bad["ok"] is False and bad["error"] == "response is not JSON"


def test_doc_session_reads_who_a_document_is_about():
    doc = rag.Doc("event:s1:e:0", "h", ["t"], {"kind": "observer", "sessions": [{"name": "s1"}]})
    assert rag.doc_session(doc) == "s1"
    assert rag.doc_session(rag.Doc("s4", "h", ["t"], {"name": "s4", "status": "running"})) == "s4"
    issue = rag.Doc("beads:x:i-1:0", "h", ["t"], {"kind": "beads", "sessions": [], "assignee": "s5"})
    assert rag.doc_session(issue) == "s5"
    assert rag.doc_session(rag.Doc("beads:x:i-2:0", "h", ["t"], {"kind": "beads"})) == ""


def test_jev_call_meters_feature_and_session():
    async def run():
        async def one(request):
            return aioweb.json_response({"model": "jev-1.13.0", "answers": {"q": {}},
                                         "usage": {"input_tokens": 8, "output_tokens": 1}})

        server = await _serve(one, "/v1/systemone")
        cfg = {"jev_base_url": str(server.make_url("")).rstrip("/")}
        try:
            await jev.system_one(cfg, {"a": 1}, {"q": {"type": "noul"}}, key="kk",
                                 feature="qa_nudge", session="s3")
        finally:
            await server.close()

    asyncio.run(run())
    [line] = _lines()
    assert line["feature"] == "jev" and line["purpose"] == "qa_nudge"
    assert line["session"] == "s3" and line["model"] == "jev-1.13.0"
    assert line["total"] == 9


def test_briefing_call_meters_a_200_whose_body_is_not_json():
    async def run():
        async def chat(request):
            return aioweb.Response(text="<html>gateway</html>", status=200)

        server = await _serve(chat, "/v1/chat/completions")
        cfg = {"endpoint": str(server.make_url("/v1/chat/completions")), "model": "bm",
               "api_key": "k", "max_tokens": 64, "params": {}, "provider": ""}
        try:
            await briefing.call_llm(cfg, "p", session="s7", purpose="card")
        except briefing.BriefingError as exc:
            assert "not JSON" in str(exc)
        else:
            raise AssertionError("a non-JSON body must raise")
        finally:
            await server.close()

    asyncio.run(run())
    [line] = _lines()
    assert line["session"] == "s7" and line["ok"] is False
    assert line["error"] == "response is not JSON"


# --------------------------------------------------------------------------- #
# the call sites pass who a call is for (claunch-60y0d)
# --------------------------------------------------------------------------- #
def test_briefing_compose_charges_the_session_it_briefs(monkeypatch):
    seen = {}

    async def fake_call(cfg, prompt, **kw):
        seen.update(kw)
        raise briefing.BriefingError("stop here")

    monkeypatch.setattr(briefing, "gather_live", lambda session: None)
    monkeypatch.setattr(briefing, "gather_faq", lambda: [])
    monkeypatch.setattr(briefing, "gather_cflow", lambda cwd, name: None)
    monkeypatch.setattr(briefing, "locate_transcript", lambda sdef: None)
    monkeypatch.setattr(briefing, "build_prompt", lambda *a: "p")
    monkeypatch.setattr(briefing, "call_llm", fake_call)
    session = SimpleNamespace(sdef=SimpleNamespace(name="s8", cwd=""))
    try:
        asyncio.run(briefing.compose(session, {}, refresh=True))
    except briefing.BriefingError:
        pass
    assert seen == {"session": "s8", "purpose": "card"}


class _Client:
    batch = 4  # what RagClient carries; _embed_group counts requests by it

    def __init__(self):
        self.calls = []

    async def embed(self, texts, **kw):
        self.calls.append((list(texts), kw))
        return [[1.0, 0.0] for _ in texts]


def test_rag_index_charges_each_chunk_to_its_documents_session():
    group = [rag.Doc("s1", "h", ["a", "b"], {"name": "s1"}),
             rag.Doc("beads:x:i-1:0", "h", ["c"], {"kind": "beads", "assignee": "s5"})]
    client = _Client()
    svc = SimpleNamespace(_put_group=lambda index, group, vecs: None,
                          _limiter=rag._RateLimiter())
    asyncio.run(rag.RagService._embed_group(svc, client, None, group, rag.Progress()))
    [(texts, kw)] = client.calls
    assert texts == ["a", "b", "c"]
    assert kw == {"owners": ["s1", "s1", "s5"]}


def test_rag_query_embedding_is_marked_as_a_query():
    client = _Client()
    svc = SimpleNamespace(_qvecs=OrderedDict())
    asyncio.run(rag.RagService._query_vector(svc, client, {}, "find me"))
    assert client.calls == [(["find me"], {"purpose": "query"})]


def test_megathread_routing_charges_the_megathread_feature(monkeypatch):
    seen = {}

    async def fake(cfg, state, qs, **kw):
        seen.update(kw)
        return {}

    monkeypatch.setattr(jev, "system_one", fake)
    asyncio.run(megathread_route.default_ask({}, {}, {}, "m"))
    assert seen == {"model": "m", "feature": "megathread"}


# --------------------------------------------------------------------------- #
# the route
# --------------------------------------------------------------------------- #
def test_route_answers_the_window_and_refuses_an_unknown_one():
    llm_usage.record("observer", provider="ds", session="s1", usage={"prompt_tokens": 3})

    async def run():
        ok = await api.h_stats_llm_usage(make_mocked_request("GET", "/api/stats/llm-usage?window=week"))
        bad = await api.h_stats_llm_usage(make_mocked_request("GET", "/api/stats/llm-usage?window=year"))
        return ok, bad

    ok, bad = asyncio.run(run())
    assert ok.status == 200 and bad.status == 400
    import json
    body = json.loads(ok.text)
    assert body["window"] == "week" and body["totals"]["calls"] == 1
    assert body["sessions"][0]["session"] == "s1"


# --------------------------------------------------------------------------- #
# reading the ledger fast (claunch-cuc7d)
# --------------------------------------------------------------------------- #
def _reference_summary(lines, days, prices):
    """The sums as the page computed them before claunch-cuc7d: every row
    re-reads the window's lines one at a time. Kept here as the oracle the
    cell sums must equal."""
    lines = llm_usage.priced(lines, prices)

    def add(acc, line, every=False):
        if every or not line.get("extra"):
            acc["calls"] += 1
            acc["errors"] += 0 if line.get("ok", True) else 1
            acc["unreported"] += 0 if line.get("reported") else 1
        if not line.get("reported"):
            return
        for k in llm_usage.PARTS:
            acc[k] += int(line.get(k) or 0)
        total = int(line.get("total") or 0)
        acc["total"] += total
        if line.get("cost") is None:
            acc["unpriced_tokens"] += total
        else:
            acc["cost"] += line["cost"]
            acc["priced_tokens"] += total

    def grouped(ls, key, every=False):
        out = {}
        for l in ls:
            add(out.setdefault(str(l.get(key) or ""), llm_usage._blank()), l, every)
        return out

    order = llm_usage._ordered
    totals = llm_usage._blank()
    for l in lines:
        add(totals, l)
    features = order(grouped(lines, "feature"), "feature", llm_usage.FEATURES)
    for row in features:
        mine = [l for l in lines if l.get("feature") == row["feature"]]
        row["purposes"] = order(grouped(mine, "purpose"), "purpose")
    providers = order(grouped(lines, "provider"), "provider")
    for row in providers:
        mine = [l for l in lines if l.get("provider") == row["provider"]]
        row["models"] = order(grouped(mine, "model"), "model")
        row["features"] = order(grouped(mine, "feature"), "feature", llm_usage.FEATURES)
    sessions = order(grouped(lines, "session", True), "session")
    for row in sessions:
        mine = [l for l in lines if (l.get("session") or "") == row["session"]]
        row["features"] = order(grouped(mine, "feature", True), "feature", llm_usage.FEATURES)
        row["providers"] = sorted({str(l.get("provider") or "") for l in mine})
        row["last_at"] = max((str(l.get("at") or "") for l in mine), default="")
    by_day = {d: {"day": d, **llm_usage._blank(), "features": {}} for d in days}
    for l in lines:
        row = by_day.get(datetime.fromtimestamp(l["ts"]).strftime("%Y-%m-%d"))
        if row is None:
            continue
        add(row, l)
        f = str(l.get("feature") or "")
        row["features"][f] = row["features"].get(f, 0) + int(l.get("total") or 0)
    return {"totals": totals, "features": features, "providers": providers,
            "sessions": sessions, "days": list(by_day.values())}


def _rounded(value):
    """Costs summed per cell and per line differ in the last float bits."""
    if isinstance(value, float):
        return round(value, 9)
    if isinstance(value, dict):
        return {k: _rounded(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_rounded(v) for v in value]
    return value


def _seed_mixed_ledger(now):
    import random
    rnd = random.Random(7)
    feats = ["briefing", "observer", "embedding", "rerank", "jev", "ctxsum"]
    for i in range(400):
        at = now - rnd.randint(0, 9 * 86400)
        feat = rnd.choice(feats)
        kw = dict(provider=rnd.choice(["ds", "oa", ""]), model=rnd.choice(["m1", "m2", ""]),
                  purpose=rnd.choice(["index", "query", ""]), at=at,
                  ok=rnd.random() > 0.1)
        usage = None if rnd.random() < 0.15 else {
            "input_tokens": rnd.randint(0, 900), "output_tokens": rnd.randint(0, 90),
            "cache_read_input_tokens": rnd.randint(0, 50)}
        if feat == "embedding" and rnd.random() < 0.5:
            owners = rnd.sample([f"s{n}" for n in range(12)], rnd.randint(1, 4))
            llm_usage.record_shared(feat, owners, [rnd.randint(1, 9) for _ in owners],
                                    usage and {"prompt_tokens": usage["input_tokens"]}, **kw)
        else:
            llm_usage.record(feat, session=rnd.choice(["", "s1", "s2", "s3", "s4"]),
                             usage=usage, **kw)


def test_cell_sums_equal_the_line_by_line_sums():
    now = time.time()
    _seed_mixed_ledger(now)
    prices = {"ds": {"m1": {"input": 2.0, "output": 8.0}}, "m2": {"input": 1.0}}
    for window in llm_usage.WINDOWS:
        start, end, days = llm_usage.window_bounds(window, now + 1)
        want = _reference_summary(llm_usage.load(start, end), days, prices)
        got = llm_usage.overview(window, now=now + 1, prices=prices)
        assert got["sessions_total"] == len(want["sessions"])
        for key in ("totals", "features", "providers", "sessions", "days"):
            assert _rounded(got[key]) == _rounded(want[key]), (window, key)
        for provider in ("ds", "oa", "unknown"):
            lines = [l for l in llm_usage.load(start, end) if l.get("provider") == provider]
            narrowed = llm_usage.overview(window, now=now + 1, prices=prices, provider=provider)
            assert _rounded(narrowed["totals"]) == _rounded(
                _reference_summary(lines, days, prices)["totals"])
        lines = [{k: v for k, v in l.items() if k != "extra"}
                 for l in llm_usage.load(start, end) if (l.get("session") or "") == "s1"]
        one = llm_usage.overview(window, now=now + 1, prices=prices, session="s1")
        assert _rounded(one["totals"]) == _rounded(_reference_summary(lines, days, prices)["totals"])


def test_the_reader_folds_only_what_was_appended_and_waits_for_a_torn_tail():
    now = MIDDAY
    llm_usage.record("observer", provider="ds", session="s1", usage={"prompt_tokens": 5}, at=now)
    assert llm_usage.overview("today", now=now + 1)["totals"]["input"] == 5
    path = llm_usage._month_file(datetime.fromtimestamp(now).astimezone())
    ledger = llm_usage._ledgers[str(path)]
    reached = ledger.offset
    assert reached == path.stat().st_size
    llm_usage.record("observer", provider="ds", session="s2", usage={"prompt_tokens": 7}, at=now)
    # A write still in progress: no newline yet, so the reader leaves it.
    whole = json.dumps({"ts": now, "at": "x", "feature": "jev", "provider": "ds",
                        "session": "s3", "ok": True, "reported": True,
                        "input": 100, "total": 100})
    with path.open("a", encoding="utf-8") as fh:
        fh.write(whole[:20])
    out = llm_usage.overview("today", now=now + 1)
    assert out["totals"]["input"] == 12 and out["totals"]["calls"] == 2
    assert ledger.offset > reached
    with path.open("a", encoding="utf-8") as fh:
        fh.write(whole[20:] + "\n")
    out = llm_usage.overview("today", now=now + 1)
    assert out["totals"]["input"] == 112 and out["totals"]["calls"] == 3


def test_a_replaced_ledger_file_is_read_again_from_the_start():
    now = MIDDAY
    for n in range(3):
        llm_usage.record("observer", provider="ds", session=f"s{n}",
                         usage={"prompt_tokens": 10}, at=now)
    assert llm_usage.overview("today", now=now + 1)["totals"]["calls"] == 3
    path = llm_usage._month_file(datetime.fromtimestamp(now).astimezone())
    first = path.read_text(encoding="utf-8").splitlines()[0]
    fresh = path.with_name(path.name + ".new")
    fresh.write_text(first + "\n", encoding="utf-8")
    fresh.replace(path)  # a rewrite: shorter, and another inode
    out = llm_usage.overview("today", now=now + 1)
    assert out["totals"]["calls"] == 1 and out["totals"]["input"] == 10



def _og(n, now, **kw):
    llm_usage.record("ctxsum", provider="og", session=f"s{n}",
                     usage={"prompt_tokens": n}, at=now, **kw)


def test_provider_lines_keep_one_provider_and_read_only_what_was_appended():
    now = MIDDAY
    _og(1, now)
    llm_usage.record("embedding", provider="omlx", session="s9",
                     usage={"prompt_tokens": 50}, at=now)
    # A provider whose name starts with the same letters is another provider.
    llm_usage.record("briefing", provider="og-2", usage={"prompt_tokens": 70}, at=now)
    got = llm_usage.provider_lines("og", now - 10, now + 10)
    assert [l["input"] for l in got] == [1]
    path = llm_usage._month_file(datetime.fromtimestamp(now).astimezone())
    tail = llm_usage._tails[(str(path), "og")]
    assert tail.offset == path.stat().st_size
    _og(2, now)
    whole = json.dumps({"ts": now, "at": "x", "feature": "ctxsum", "provider": "og",
                        "ok": True, "reported": True, "input": 3, "total": 3})
    with path.open("a", encoding="utf-8") as fh:
        fh.write(whole[:25])  # a write still in progress
    got = llm_usage.provider_lines("og", now - 10, now + 10)
    assert [l["input"] for l in got] == [1, 2]
    with path.open("a", encoding="utf-8") as fh:
        fh.write(whole[25:] + "\n")
    got = llm_usage.provider_lines("og", now - 10, now + 10)
    assert [l["input"] for l in got] == [1, 2, 3]
    # The window still bounds what comes back.
    assert llm_usage.provider_lines("og", now + 1, now + 10) == []


def test_provider_lines_read_a_replaced_or_shorter_file_from_the_start():
    now = MIDDAY
    for n in (1, 2, 3):
        _og(n, now)
    assert len(llm_usage.provider_lines("og", now - 10, now + 10)) == 3
    path = llm_usage._month_file(datetime.fromtimestamp(now).astimezone())
    first = path.read_text(encoding="utf-8").splitlines()[0]
    fresh = path.with_name(path.name + ".new")
    fresh.write_text(first + "\n", encoding="utf-8")
    fresh.replace(path)
    assert [l["input"] for l in llm_usage.provider_lines("og", now - 10, now + 10)] == [1]
    path.write_text("", encoding="utf-8")  # same inode, shorter
    assert llm_usage.provider_lines("og", now - 10, now + 10) == []


def test_provider_lines_equal_load_narrowed_to_the_provider():
    now = MIDDAY
    for n in range(1, 6):
        _og(n, now + n, ok=(n != 4), error=("HTTP 402" if n == 4 else ""))
        llm_usage.record("embedding", provider="omlx", usage={"prompt_tokens": n}, at=now + n)
    want = [l for l in llm_usage.load(now, now + 10) if l.get("provider") == "og"]
    assert llm_usage.provider_lines("og", now, now + 10) == want

def test_a_now_before_the_last_line_reads_the_window_afresh():
    now = MIDDAY
    llm_usage.record("observer", provider="ds", session="s1", usage={"prompt_tokens": 5}, at=now - 60)
    llm_usage.record("observer", provider="ds", session="s2", usage={"prompt_tokens": 7}, at=now)
    # The cells hold whole days, so a window ending before the ledger's last
    # line cannot come from them: the line stamped after it must not count.
    out = llm_usage.overview("today", now=now - 30)
    assert out["totals"]["input"] == 5 and out["totals"]["calls"] == 1


@pytest.fixture
def new_york_tz(monkeypatch):
    """The process's local zone set to one with DST; the KST default has none,
    so the day bounds across a change were never exercised."""
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is POSIX-only")
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize("start", ["2026-10-31T20:00:00-04:00",   # DST ends 11-01
                                   "2026-03-07T20:00:00-05:00"])  # DST starts 03-08
def test_day_labels_match_the_local_date_across_a_dst_change(new_york_tz, start):
    from zoneinfo import ZoneInfo
    t0 = datetime.fromisoformat(start).timestamp()
    stamps = [t0 + 300 * n for n in range(12 * 30)]  # 30 hours in 5-minute steps
    local, zoned = llm_usage._Days(), llm_usage._Days(ZoneInfo("America/New_York"))
    for ts in stamps:
        want = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
        assert local(ts) == want, datetime.fromtimestamp(ts).isoformat()
        assert zoned(ts) == want


def test_the_session_rows_are_capped_and_the_total_kept(monkeypatch):
    monkeypatch.setattr(llm_usage, "SESSION_ROWS", 3)
    now = MIDDAY
    for n in range(5):
        llm_usage.record("embedding", provider="e", session=f"s{n}",
                         usage={"prompt_tokens": 10 * (n + 1)}, at=now)
    out = llm_usage.overview("today", now=now + 1)
    assert out["sessions_total"] == 5
    assert [r["session"] for r in out["sessions"]] == ["s4", "s3", "s2"]
    # The other rows still add to every other figure.
    assert out["totals"]["input"] == 150
