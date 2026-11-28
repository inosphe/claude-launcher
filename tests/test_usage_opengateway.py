"""OpenGateway usage: the reading this machine itself recorded.

OpenGateway publishes a gateway API and no usage endpoint a data-plane key can
read -- its management surface answers 401 to one, and the data plane has no
usage route (claunch-firtc). So the reader reports what the routing shim
already wrote for every request a keyed provider forwarded (``metering``),
totalled for today and for the month to date.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from claude_launcher import cli, metering, profile, profile_usage, store, usage

GATEWAY = "https://apis.opengateway.ai"


@pytest.fixture(autouse=True)
def _metered(monkeypatch):
    """The suite switches metering off process-wide (tests/conftest.py) so no
    proxy is started. This reader measures what metering wrote, so the tests
    put the switch back; ``test_metering_off_is_refused_...`` then proves the
    *config* switch is what the reader answers to."""
    monkeypatch.setenv("CLAUNCH_METERING", "1")


def _gateway_profile(name="og"):
    """A real profile whose provider is OpenGateway."""
    prof = profile.create(name)

    def write(doc):
        doc.setdefault("providers", {})["opengateway"] = {
            "endpoints": {"anthropic": GATEWAY, "openai": GATEWAY + "/v1"},
            "models": {"default": "deepseek/deepseek-v4.1-flash-ultrafast"},
        }
        doc.setdefault("profiles", {}).setdefault(name, {})["provider"] = "opengateway"

    store.update(write)
    return prof


def _stamp(delta=timedelta(0), now=None):
    """A metering stamp: local time with its offset, as the shim writes it."""
    when = (now or datetime.now(timezone.utc)) + delta
    return when.astimezone().isoformat()


def _record(ts, *, operator=True, upstream=GATEWAY, status=200, **tokens):
    record = {"ts": ts, "upstream": upstream, "status": status, "model": "deepseek/x"}
    if not operator:
        record["error"] = "boom"
    record.update(tokens)
    return record


def _read(prof, *records, now=None):
    for record in records:
        metering.append("fp", record)
    return usage._fetch_opengateway(prof, now)


def test_reader_names_the_local_reading_without_asking_an_account():
    prof = _gateway_profile()

    assert usage.reader(prof) == "opengateway-local"
    assert usage._opengateway_context(prof) == "apis.opengateway.ai"


def test_another_backend_gets_no_opengateway_reading():
    prof = profile.create("plain")
    store.update(lambda doc: doc.setdefault("providers", {}).__setitem__(
        "elsewhere", {"endpoints": {"anthropic": "https://api.example.com"}}))
    store.update(lambda doc: doc.setdefault("profiles", {}).setdefault("plain", {}).__setitem__(
        "provider", "elsewhere"))

    assert usage._opengateway_context(prof) is None


def test_reading_totals_today_and_the_month_to_date():
    prof = _gateway_profile()
    now = datetime.now(timezone.utc)
    report = _read(
        prof,
        _record(_stamp(now=now), input_tokens=1000, cache_read=500, output_tokens=10),
        _record(_stamp(now=now), input_tokens=400, output_tokens=5),
        _record(_stamp(timedelta(days=40), now=now), input_tokens=7, output_tokens=7),
        now=now,
    )

    assert report.source == "opengateway-local"
    # The four quantities stay apart: a single "input" figure would be
    # dominated by the cheapest component (claunch-ha2s9).
    today, month = report.windows
    assert (today.name, today.detail) == ("today", "2 req · in 1.4k · cache 500 · out 15")
    assert (month.name, month.detail) == ("month", "2 req · in 1.4k · cache 500 · out 15")
    # No limit and no reset time: there is no percentage to show.
    assert (today.utilization, today.resets_at) == (0.0, None)
    assert report.raw["records"] == 3
    assert report.raw["upstream"] == "apis.opengateway.ai"


def test_records_for_another_upstream_are_not_counted():
    prof = _gateway_profile()
    report = _read(
        prof,
        _record(_stamp(), input_tokens=100),
        _record(_stamp(), upstream="https://opencode.ai/zen/go", input_tokens=900),
        # ``metering.load`` matches the string, so this lookalike comes back
        # with the gateway's own records and has to be dropped by host.
        _record(_stamp(), upstream="https://apis.opengateway.ai.example/v1", input_tokens=700),
    )

    assert report.raw["records"] == 1
    assert report.windows[0].detail.startswith("1 req · in 100")


def test_a_failed_request_is_counted_and_named_in_the_totals():
    prof = _gateway_profile()
    report = _read(prof, _record(_stamp(), input_tokens=10), _record(_stamp(), status=429))

    totals = usage._opengateway_totals(metering.load(upstream="apis.opengateway.ai"))
    assert (totals["requests"], totals["failed"]) == (2, 1)
    # Named on the line when there is one; a clean reading leaves it out (the
    # exact strings above already pin that).
    assert report.windows[0].detail.endswith("· 1 failed")


def test_a_cache_write_figure_is_named_on_the_line():
    """``cache_write`` is summed, so it is printed too -- otherwise the line's
    ``cache`` figure would mean different things depending on the records."""
    prof = _gateway_profile()
    report = _read(
        prof,
        _record(_stamp(), input_tokens=1000, cache_read=200, cache_write=5000, output_tokens=10),
    )

    assert report.windows[0].detail == (
        "1 req · in 1.0k · cache 200 · out 10 · cache write 5.0k"
    )


# --------------------------------------------------------------------------- #
# the account's budget signals (claunch-smlcx.3)
# --------------------------------------------------------------------------- #
def test_a_budget_warning_from_the_gateway_is_named_on_the_line():
    """The gateway sends its warning as a response header, so the record is
    the only carrier left by the time this reader runs. A warning that is
    kept and not shown would be recorded for nothing."""
    prof = _gateway_profile()
    report = _read(
        prof,
        _record(_stamp(), input_tokens=10, budget_warn="80% of budget used"),
    )

    assert report.windows[0].detail == (
        "1 req · in 10 · cache 0 · out 0 · budget warn 80% of budget used"
    )
    assert report.raw["budget_warnings"] == 1


def test_the_newest_warning_in_a_bucket_is_the_one_shown():
    """`metering.load` returns records oldest first, so the last record
    carrying a warning is the account's latest notice; an older one would
    name a threshold that has since moved."""
    prof = _gateway_profile()
    now = datetime.now(timezone.utc)
    report = _read(
        prof,
        _record(_stamp(timedelta(minutes=-5), now=now), budget_warn="50% of budget used"),
        _record(_stamp(now=now), budget_warn="95% of budget used"),
        now=now,
    )

    assert report.windows[0].detail.endswith("· budget warn 95% of budget used")
    assert report.raw["budget_warnings"] == 2


def test_a_refused_budget_is_named_apart_from_the_failed_count():
    """A 429 is also how an ordinary rate limit arrives. Counting both as
    "failed" would leave the reader unable to tell a throttled minute from
    the account having run out of money."""
    prof = _gateway_profile()
    report = _read(
        prof,
        _record(_stamp(), status=429, error={
            "type": "budget_exceeded", "message": "budget exceeded",
        }),
        _record(_stamp(), status=429, error={"type": "rate_limit_error"}),
    )

    assert report.windows[0].detail == (
        "2 req · in 0 · cache 0 · out 0 · 2 failed · 1 budget refused"
    )
    assert report.raw["budget_refused"] == 1


def test_a_clean_reading_names_no_budget_signal():
    """The segments are conditional for the same reason "0 failed" is left
    off: a signal on every line stops being a signal."""
    prof = _gateway_profile()
    report = _read(prof, _record(_stamp(), input_tokens=5, output_tokens=2))

    assert report.windows[0].detail == "1 req · in 5 · cache 0 · out 2"
    assert (report.raw["budget_warnings"], report.raw["budget_refused"]) == (0, 0)


def test_metering_off_is_refused_instead_of_read_as_zero():
    """No shim means no records, and "0 req" would be a measurement where
    nothing was measured (peer review, claunch-firtc)."""
    prof = _gateway_profile()
    store.update(lambda doc: doc["providers"]["opengateway"].__setitem__("metering", False))

    with pytest.raises(usage.UsageError) as caught:
        usage.fetch(prof)

    message = str(caught.value)
    assert "metering is off" in message
    assert "opengateway" in message


def test_a_record_with_no_readable_time_lands_in_neither_bucket():
    prof = _gateway_profile()
    report = _read(prof, _record("not-a-time", input_tokens=10))

    assert report.raw["undated"] == 1
    assert [w.detail for w in report.windows] == [
        "0 req · in 0 · cache 0 · out 0",
        "0 req · in 0 · cache 0 · out 0",
    ]


def test_the_reading_says_why_it_cannot_measure_a_key():
    """Records carry no key identity, so a pool cannot compare keys."""
    assert "no key identity" in usage.unmeasurable_reason("opengateway-local")
    prof = _gateway_profile()
    assert usage.utilization_for_token(prof, "some-key") is None


def test_usage_command_prints_the_reader_line_and_not_a_percentage(capsys):
    windows = [
        usage.UsageWindow(
            name="today", utilization=0.0, resets_at=None,
            detail="2 req · in 1.4k · cache 500 · out 15",
        )
    ]

    cli._print_usage("og", usage.UsageReport(windows=windows, raw={}, source="opengateway-local"))

    out = capsys.readouterr().out
    assert "usage for profile 'og'  (via this machine's request records)" in out
    assert "today              2 req · in 1.4k · cache 500 · out 15" in out
    assert "%" not in out


def test_the_usage_page_payload_carries_the_line(monkeypatch):
    """``profile_usage`` builds the window dict the usage page renders, so the
    detail has to survive that translation."""
    prof = _gateway_profile()
    metering.append("fp", _record(_stamp(), input_tokens=2000, output_tokens=7))
    monkeypatch.setattr(profile_usage, "_entries", {})
    monkeypatch.setattr(profile_usage, "_locks", {})

    payload, _cached, _at = profile_usage.fetch(prof.selector)

    assert payload["source"] == "opengateway-local"
    assert [w["detail"] for w in payload["windows"]] == [
        "1 req · in 2.0k · cache 0 · out 7",
        "1 req · in 2.0k · cache 0 · out 7",
    ]


# --------------------------------------------------------------------------- #
# the cost fallback (claunch-smlcx.4.1)
#
# The gateway bills the account and only its console says what it charged, so
# the reading estimates: the tokens this machine forwarded, at the price table
# a person fills in on Settings. The estimate is marked as one, an unpriced
# model is named instead of counted as free, and an empty table stays off the
# line while the command tells the person where to fill it in.
# --------------------------------------------------------------------------- #

def _set_prices(table):
    store.update(lambda doc: doc.setdefault("daemon", {}).__setitem__(
        "model_prices", table))


def _set_fallback(on):
    store.update(lambda doc: doc.setdefault("daemon", {}).__setitem__(
        "opengateway_price_fallback", on))


def test_a_priced_model_puts_an_estimate_on_the_line():
    prof = _gateway_profile()
    _set_prices({"opengateway": {"deepseek/x": {
        "input": 1.0, "cache_read": 0.1, "output": 2.0}}})
    now = datetime.now(timezone.utc)

    report = _read(
        prof,
        _record(_stamp(now=now), input_tokens=1000, cache_read=500, output_tokens=10),
        now=now,
    )

    # (1.0 x 1000 + 0.1 x 500 + 2.0 x 10) / 1e6
    today, month = report.windows
    assert today.detail == "1 req · in 1.0k · cache 500 · out 10 · ≈ $0.0011 (추정)"
    assert month.detail == today.detail
    estimate = report.raw["cost_estimate"]["windows"][0]
    assert estimate["priced_models"] == 1
    assert estimate["unpriced_models"] == []
    assert "cost_hint" not in report.raw


def test_an_unpriced_model_is_named_and_not_counted_as_free():
    prof = _gateway_profile()
    _set_prices({"opengateway": {"other/model": {"input": 1.0}}})
    now = datetime.now(timezone.utc)

    report = _read(prof, _record(_stamp(now=now), input_tokens=1000), now=now)

    # The row exists for another model, so this is not "the table is empty":
    # the model this machine actually forwarded is named.
    assert report.windows[0].detail == "1 req · in 1.0k · cache 0 · out 0 · 1 모델 미산정(deepseek/x)"
    estimate = report.raw["cost_estimate"]["windows"][0]
    assert estimate["usd"] == 0
    assert estimate["priced_models"] == 0
    assert estimate["unpriced_models"] == ["deepseek/x"]
    assert "Settings" in report.raw["cost_hint"]


def test_the_estimate_is_switched_off_by_the_setting():
    prof = _gateway_profile()
    _set_prices({"opengateway": {"deepseek/x": {"input": 1.0}}})
    _set_fallback(False)
    now = datetime.now(timezone.utc)

    report = _read(prof, _record(_stamp(now=now), input_tokens=1000), now=now)

    assert report.windows[0].detail == "1 req · in 1.0k · cache 0 · out 0"
    assert "cost_estimate" not in report.raw
    assert "cost_hint" not in report.raw


def test_the_cache_read_and_output_rates_are_each_applied():
    prof = _gateway_profile()
    # Input left out counts as 0, so what is left is exactly these two rates.
    _set_prices({"*": {"deepseek/x": {"cache_read": 1.0, "output": 1.0}}})
    now = datetime.now(timezone.utc)

    report = _read(
        prof,
        _record(_stamp(now=now), cache_read=1_000_000, output_tokens=1_000_000),
        now=now,
    )

    assert report.windows[0].detail.endswith("· ≈ $2.00 (추정)")
    assert report.raw["cost_estimate"]["windows"][0]["usd"] == 2.0


def test_an_empty_price_table_says_where_to_fill_it_in(capsys):
    prof = _gateway_profile()
    now = datetime.now(timezone.utc)

    report = _read(prof, _record(_stamp(now=now), input_tokens=1000), now=now)
    # Nothing on the line itself -- a table nobody filled in is not a fact
    # about this model.
    assert report.windows[0].detail == "1 req · in 1.0k · cache 0 · out 0"
    assert "Settings" in report.raw["cost_hint"]
    assert "daemon.model_prices" in report.raw["cost_hint"]

    cli._print_usage("og", report)

    out = capsys.readouterr().out
    assert "Settings" in out
    assert "providers.opengateway" in out


# --------------------------------------------------------------------------- #
# the daemon's own calls to the account (claunch-8jcu5)
# --------------------------------------------------------------------------- #
def _daemon_call(feature="briefing", *, provider="opengateway", ok=True, error="",
                 at=None, extra=False, model="deepseek/x", **usage_):
    from claude_launcher.daemon import llm_usage

    return llm_usage.record(
        feature, provider=provider, model=model, ok=ok, error=error,
        usage=usage_ or None, at=at, extra=extra,
    )


def test_the_daemons_own_calls_to_the_gateway_are_added_to_the_reading():
    """Briefing and ctxsum call the gateway outside the shim, on the same
    account. A reading of the account without them falls short of what the
    account was charged."""
    prof = _gateway_profile()
    now = datetime.now(timezone.utc)
    _daemon_call(at=now.timestamp(), prompt_tokens=300, completion_tokens=20)
    _daemon_call("ctxsum", at=now.timestamp(), prompt_tokens=100, completion_tokens=5)
    # Another provider's daemon call is not this account's.
    _daemon_call("jev", provider="api.typesafe.ai", at=now.timestamp(),
                 prompt_tokens=9000, completion_tokens=900)
    report = _read(prof, _record(_stamp(now=now), input_tokens=1000, output_tokens=10), now=now)

    today, month = report.windows
    assert today.detail == "3 req (daemon 2) · in 1.4k · cache 0 · out 35"
    assert month.detail == today.detail
    assert report.raw["records"] == 1
    assert report.raw["daemon_records"] == 2
    assert report.raw["daemon_features"] == ["briefing", "ctxsum"]


def test_a_shared_daemon_request_counts_its_tokens_once_as_a_call():
    """``record_shared`` writes one line per owner; only the first is a call."""
    prof = _gateway_profile()
    now = datetime.now(timezone.utc)
    _daemon_call("ctxsum", at=now.timestamp(), prompt_tokens=60, completion_tokens=6)
    _daemon_call("ctxsum", at=now.timestamp(), extra=True, prompt_tokens=40, completion_tokens=4)
    report = _read(prof, now=now)

    assert report.windows[0].detail == "1 req (daemon 1) · in 100 · cache 0 · out 10"


def test_a_daemon_call_from_last_month_is_left_out():
    prof = _gateway_profile()
    now = datetime.now(timezone.utc)
    _daemon_call(at=(now - timedelta(days=40)).timestamp(), prompt_tokens=5, completion_tokens=5)
    report = _read(prof, _record(_stamp(now=now), input_tokens=1), now=now)

    assert report.windows[1].detail == "1 req · in 1 · cache 0 · out 0"
    assert report.raw["daemon_records"] == 0


def test_a_gateway_with_no_balance_is_named_apart_from_the_failed_count():
    """A 402 means the account has no balance and every call fails until it
    is funded -- a different problem from a backend that errored."""
    prof = _gateway_profile()
    now = datetime.now(timezone.utc)
    _daemon_call(at=now.timestamp(), ok=False, error="HTTP 402")
    _daemon_call(at=now.timestamp(), ok=False, error="timed out")
    report = _read(
        prof,
        _record(_stamp(now=now), status=402, error={
            "type": "invalid_request_error",
            "message": "Your account has no available balance.",
        }),
        now=now,
    )

    assert report.windows[0].detail == (
        "3 req (daemon 2) · in 0 · cache 0 · out 0 · 3 failed · 2 no balance (402)"
    )
    assert report.raw["no_balance"] == 2


def test_daemon_tokens_are_priced_with_the_session_tokens():
    prof = _gateway_profile()
    _set_prices({"opengateway": {"deepseek/x": {"input": 1.0, "output": 10.0}}})
    now = datetime.now(timezone.utc)
    _daemon_call(at=now.timestamp(), prompt_tokens=1_000_000, completion_tokens=100_000)
    report = _read(prof, _record(_stamp(now=now), input_tokens=1_000_000), now=now)

    month = report.raw["cost_estimate"]["windows"][1]
    assert month["usd"] == pytest.approx(3.0)
    assert month["models"][0]["requests"] == 2


def test_an_unpriced_share_names_the_feature_and_the_tokens_it_left_out():
    """A model the price table cannot price is already named in two words on
    the line. That says nothing about size: the briefing bill and one stray
    call read the same until the share is spelled out (claunch-8jcu5.1.1)."""
    prof = _gateway_profile()
    # The table prices the session's model and leaves the daemon's out.
    _set_prices({"opengateway": {"deepseek/session": {"input": 1.0}}})
    now = datetime.now(timezone.utc)
    _daemon_call("briefing", at=now.timestamp(), model="deepseek/ultrafast",
                 prompt_tokens=6_000, completion_tokens=0)
    report = _read(prof, _record(_stamp(now=now), model="deepseek/session",
                                 input_tokens=1_000), now=now)

    today, month = report.windows
    assert today.unpriced == month.unpriced
    assert today.unpriced.startswith("비용 미산정: briefing 1건 · 6.0k tokens · ")
    # 6.0k of the bucket's 7.0k tokens: the share is the point.
    assert "전체 토큰의 85.7%" in today.unpriced
    assert "추정에 들어가지 않았다" in today.unpriced
    share = report.raw["cost_estimate"]["windows"][0]["unpriced_share"]
    assert share == [{
        "model": "deepseek/ultrafast", "requests": 1, "tokens": 6_000,
        "features": ["briefing"],
    }]
    # The line itself keeps the wording it had, so the command stays one line.
    assert today.detail.endswith("· 1 모델 미산정(deepseek/ultrafast)")


def test_a_priced_reading_has_no_unpriced_line():
    prof = _gateway_profile()
    _set_prices({"opengateway": {"deepseek/x": {"input": 1.0}}})
    now = datetime.now(timezone.utc)
    report = _read(prof, _record(_stamp(now=now), input_tokens=1_000), now=now)

    assert report.windows[0].unpriced is None
    assert report.raw["cost_estimate"]["windows"][0]["unpriced_share"] == []


def test_an_empty_price_table_keeps_the_unpriced_line_off():
    """With no prices at all, ``cost_hint`` tells the person to fill the table
    in; a "share" of an estimate nobody set up would say nothing."""
    prof = _gateway_profile()
    now = datetime.now(timezone.utc)
    report = _read(prof, _record(_stamp(now=now), input_tokens=1_000), now=now)

    assert report.windows[0].unpriced is None
    assert "Settings" in report.raw["cost_hint"]


def test_the_command_prints_the_unpriced_share_under_the_line(capsys):
    prof = _gateway_profile()
    _set_prices({"opengateway": {"deepseek/session": {"input": 1.0}}})
    now = datetime.now(timezone.utc)
    _daemon_call("ctxsum", at=now.timestamp(), model="deepseek/ultrafast",
                 prompt_tokens=500, completion_tokens=0)
    _daemon_call("briefing", at=now.timestamp(), model="deepseek/ultrafast",
                 prompt_tokens=300, completion_tokens=0)
    report = _read(
        prof,
        _record(_stamp(now=now), model="deepseek/session", input_tokens=1_000),
        _record(_stamp(now=now), model="deepseek/other", input_tokens=0),
        now=now,
    )

    cli._print_usage("og", report)

    lines = [line for line in capsys.readouterr().out.splitlines()
             if "비용 미산정" in line]
    # One share line under each of the two windows.
    assert len(lines) == 2
    # The daemon's two models are named by the features that called them, and
    # the session's unnamed model says so rather than borrowing a feature.
    assert "briefing, ctxsum 2건" in lines[0]
    assert "기능 미기재" in lines[0]
