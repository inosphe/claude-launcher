"""Dashboard usage endpoint normalization and error boundary."""

import asyncio
import json
from types import SimpleNamespace

from claude_launcher.daemon import api
from claude_launcher import profile_usage, usage, usage_history


def test_usage_endpoint_normalizes_report(monkeypatch):
    selected = SimpleNamespace(selector="work:codex", name="work")
    report = usage.UsageReport(
        windows=[
            usage.UsageWindow(
                name="five_hour",
                utilization=12.5,
                resets_at="2030-01-01T00:00:00+00:00",
                status="ok",
            )
        ],
        raw={"ignored": True},
        source="codex-app-server",
    )
    monkeypatch.setattr(profile_usage, "_entries", {})
    monkeypatch.setattr(profile_usage, "_locks", {})
    monkeypatch.setattr(
        profile_usage, "_resolve", lambda _: (selected, "openai", "work/openai", "codex-app-server")
    )
    monkeypatch.setattr(profile_usage.lineage, "effective_harness", lambda _p: "codex")
    monkeypatch.setattr(usage, "fetch", lambda value: report)
    request = SimpleNamespace(query={"profile": "work:codex"})

    response = asyncio.run(api.h_usage(request))

    assert response.status == 200
    body = json.loads(response.text)
    # The cache facts are in the body too: a read through /api/batch gets no
    # headers (claunch-f5w4x.1).
    assert body.pop("cached") is False
    updated_at = body.pop("updated_at")
    assert updated_at == float(response.headers["X-Usage-Updated-At"])
    # When the daemon's clock reads the key again (claunch-f5w4x.3).
    assert body.pop("next_at") == updated_at + profile_usage.PERIOD_SECONDS
    assert response.headers["X-Usage-Cached"] == "false"
    assert body == {
        "key": "work/openai",
        "profile": "work",
        "provider": "openai",
        "harness": "codex",
        "source": "codex-app-server",
        "windows": [
            {
                "name": "five_hour",
                "utilization": 12.5,
                "resets_at": "2030-01-01T00:00:00+00:00",
                "used_dollars": None,
                "limit_dollars": None,
                "remaining_dollars": None,
                "status": "ok",
                # A reader with no percentage to show names what it counted
                # instead (opengateway-local, claunch-firtc).
                "detail": None,
                # ...and the share a price-table estimate could not price,
                # worded by the reader (opengateway, claunch-8jcu5.1.1). It
                # is carried, not folded into the detail line.
                "unpriced": None,
            }
        ],
        # An account's spend split by API key; empty when the reader cannot
        # (or need not) rate keys apart (claunch-uqnek).
        "api_keys": [],
        # ...and why it is empty, worded by the reader for the page
        # (claunch-uqnek.1). A reader that does not split spend leaves "".
        "api_keys_note": "",
    }


def test_usage_endpoint_requires_profile():
    response = asyncio.run(api.h_usage(SimpleNamespace(query={})))
    assert response.status == 400
    assert json.loads(response.text)["error"] == "profile is required"


def test_usage_targets_endpoint_lists_profile_provider_rows(monkeypatch):
    rows = [{"profile": "work", "provider": "claude", "supported": True}]
    monkeypatch.setattr(profile_usage, "targets", lambda: rows)

    response = asyncio.run(api.h_usage_targets(SimpleNamespace(query={})))

    assert response.status == 200
    body = json.loads(response.text)
    assert body["targets"] == rows
    # The period the page counts down with, and what the history weighs.
    assert body["period_s"] == profile_usage.PERIOD_SECONDS
    assert body["history"]["bytes"] == 0 and body["history"]["files"] == 0


def test_usage_history_endpoint_answers_samples_and_disk_stats():
    """claunch-f5w4x.3: one key's samples (time and each window's
    utilization and reset) and what its file weighs."""
    key = "work/default/anthropic"
    window = {"name": "five_hour", "utilization": 4.0, "resets_at": "2030-01-01T00:00:00Z",
              "used_dollars": None, "limit_dollars": None, "status": "allowed"}
    for at in (1000.0, 1900.0, 2800.0):
        usage_history.append(key, {"key": key, "source": "oauth-usage", "windows": [window]}, at)

    response = asyncio.run(api.h_usage_history(
        SimpleNamespace(query={"key": key, "since": "1900"})))

    assert response.status == 200
    body = json.loads(response.text)
    assert [s["at"] for s in body["samples"]] == [1900.0, 2800.0]
    assert body["samples"][0]["windows"] == [
        {"name": "five_hour", "utilization": 4.0, "resets_at": "2030-01-01T00:00:00Z"}]
    stats = body["stats"]
    assert stats["samples"] == 3
    assert stats["bytes"] == usage_history.path_for(key).stat().st_size
    assert stats["basis"] == "projected"


def test_usage_history_samples_carry_the_dollar_amounts_a_reading_has():
    """claunch-f5w4x.5: a Fireworks sample is charted in dollars, so the
    endpoint keeps the dollar fields that are set (and only those)."""
    key = "fw/fireworks/fireworks-billing"
    windows = [
        {"name": "monthly_spend", "utilization": 0.0, "resets_at": "2026-11-01T00:00:00Z",
         "used_dollars": 247.84, "limit_dollars": None, "remaining_dollars": None},
        {"name": "credit", "utilization": 49.4, "resets_at": None,
         "used_dollars": 247.0, "limit_dollars": 500.0, "remaining_dollars": 253.0},
    ]
    usage_history.append(key, {"key": key, "source": "fireworks-billing", "windows": windows}, 1000.0)

    body = json.loads(asyncio.run(api.h_usage_history(SimpleNamespace(query={"key": key}))).text)

    assert body["samples"][0]["windows"] == [
        {"name": "monthly_spend", "utilization": 0.0, "resets_at": "2026-11-01T00:00:00Z",
         "used_dollars": 247.84},
        {"name": "credit", "utilization": 49.4, "resets_at": None,
         "used_dollars": 247.0, "limit_dollars": 500.0, "remaining_dollars": 253.0},
    ]


def test_usage_history_endpoint_rejects_a_missing_key_and_a_bad_since():
    for query, error in (({}, "key is required"),
                         ({"key": "k", "since": "soon"}, "since must be epoch seconds")):
        response = asyncio.run(api.h_usage_history(SimpleNamespace(query=query)))
        assert response.status == 400
        assert json.loads(response.text)["error"] == error


# --- the create form's Runs-as readout (claunch-yx2bd) ----------------------
#
# One answer for the form: the profile's own usage, the pool a launch of it
# selects from with each key's own usage, the key the next launch takes, and
# the strategies that can be set. Nothing here may carry a plaintext token.


def _view(**over):
    return {
        "profile": "work",
        "owner": None,
        "pooled": False,
        "keys": [],
        **over,
    }


def _body():
    return {
        "source": "oauth-usage",
        "windows": [
            {
                "name": "five_hour",
                "utilization": 12.5,
                "resets_at": None,
                "used_dollars": None,
                "limit_dollars": None,
                "remaining_dollars": None,
                "status": "ok",
            }
        ],
    }


def test_usage_keys_reads_a_single_token_profile(monkeypatch):
    prof = SimpleNamespace(name="work")
    monkeypatch.setattr(api.profile_keys, "view", lambda _p: _view())
    monkeypatch.setattr(
        api.profile_usage, "fetch", lambda _s, manual=False: (_body(), True, 1000.0)
    )
    asked = []
    monkeypatch.setattr(
        api.profile_usage,
        "key_usage",
        lambda selector, manual=False, skip=(): asked.append(skip)
        or {"owner": None, "keys": {}, "unmeasurable": None},
    )

    doc = api._credential_preview(prof, "work", False)

    assert doc["pooled"] is False
    assert doc["keys"] == []
    assert doc["strategy"] is None
    assert doc["next"] is None
    assert doc["usage"]["windows"][0]["utilization"] == 12.5
    assert doc["usage"]["cached"] is True
    # When the daemon's clock reads the account again.
    assert doc["usage"]["next_at"] == 1000.0 + profile_usage.PERIOD_SECONDS
    # No pool: nothing to skip and nothing measured per key.
    assert asked == [[]]


def test_usage_keys_preview_keeps_the_accounts_api_key_split(monkeypatch):
    """The preview's rebuilt body carries the spend split (claunch-feb3f).

    The profile usage card draws ``api_keys``/``api_keys_note`` under the
    account total, and for a pooled profile that total is this preview's
    ``usage`` body. Rebuilding the body without them made a Fireworks account
    say it did not break its spend down by API key, which it does.
    """
    prof = SimpleNamespace(name="work")
    body = dict(
        _body(),
        api_keys=[{"key_id": "key_a", "label": "ds4", "used_dollars": 5.97}],
        api_keys_note="One key of this account has spent this month.",
    )
    monkeypatch.setattr(api.profile_keys, "view", lambda _p: _view())
    monkeypatch.setattr(
        api.profile_usage, "fetch", lambda _s, manual=False: (body, True, 1000.0)
    )
    monkeypatch.setattr(
        api.profile_usage,
        "key_usage",
        lambda selector, manual=False, skip=(): {
            "owner": None,
            "keys": {},
            "unmeasurable": None,
        },
    )

    doc = api._credential_preview(prof, "work", False)

    assert doc["usage"]["api_keys"] == body["api_keys"]
    assert doc["usage"]["api_keys_note"] == body["api_keys_note"]


def test_usage_keys_marks_the_next_key_and_reuses_the_effective_reading(monkeypatch):
    prof = SimpleNamespace(name="work")
    keys = [
        {
            "id": "k-1", "label": "main", "masked": "sk-A…1111",
            "current": True, "use_count": 2,
            "last_used_at": "2026-10-23T14:40:00+00:00",
        },
        {
            "id": "k-2", "label": "spare", "masked": "sk-B…2222",
            "current": False, "use_count": 0, "last_used_at": None,
        },
    ]
    monkeypatch.setattr(
        api.profile_keys,
        "view",
        lambda _p: _view(pooled=True, owner="work", strategy="rotation", keys=keys),
    )
    monkeypatch.setattr(
        api.profile_keys,
        "peek",
        lambda _p, readings=None: SimpleNamespace(
            key=SimpleNamespace(id="k-2"), strategy="rotation", fallback=None,
            exact=True,
        ),
    )
    monkeypatch.setattr(
        api.profile_usage, "fetch", lambda _s, manual=False: (_body(), False, 900.0)
    )
    asked = []

    def key_usage(selector, manual=False, skip=()):
        asked.append(list(skip))
        return {
            "owner": "work",
            "keys": {
                "k-2": {
                    "key_id": "k-2",
                    "windows": [{"name": "five_hour", "utilization": 60.0}],
                    "source": "oauth-usage",
                    "updated_at": 950.0,
                    "error": None,
                }
            },
            "unmeasurable": None,
        }

    monkeypatch.setattr(api.profile_usage, "key_usage", key_usage)

    doc = api._credential_preview(prof, "work", False)

    # The key in the token file is the profile's own reading; it is not read
    # twice.
    assert asked == [["k-1"]]
    assert doc["next"] == {
        "key_id": "k-2", "strategy": "rotation", "fallback": None, "exact": True,
    }
    assert [row["next"] for row in doc["keys"]] == [False, True]
    assert doc["keys"][0]["usage"]["windows"][0]["utilization"] == 12.5
    assert doc["keys"][1]["usage"]["windows"][0]["utilization"] == 60.0
    # The row carries what the form draws beside the numbers: the masked token
    # and when the key was last spent (None: never).
    assert [row["masked"] for row in doc["keys"]] == ["sk-A…1111", "sk-B…2222"]
    # profile_keys._now writes an ISO string, not an epoch: the form's age
    # reader has to accept that shape (claunch-yx2bd review).
    assert [row["last_used_at"] for row in doc["keys"]] == [
        "2026-10-23T14:40:00+00:00", None]
    assert "sk-AAAA" not in json.dumps(doc)
    assert "sk-BBBB" not in json.dumps(doc)


def test_usage_keys_names_a_usage_pick_from_the_readings_it_already_has(monkeypatch):
    """A usage strategy's key is named without asking any account again (claunch-i985h).

    The answer already carries every key's numbers (its own reading for the
    key in the token file, one per-key read for the rest), so the comparison
    the launch will repeat can be made here for free. ``exact`` is False
    because the launch reads the accounts again and may land elsewhere.
    """
    prof = SimpleNamespace(name="work")
    keys = [{"id": "k-1", "masked": "sk-A…1111", "current": True},
            {"id": "k-2", "masked": "sk-B…2222", "current": False}]
    monkeypatch.setattr(
        api.profile_keys,
        "view",
        lambda _p: _view(pooled=True, owner="work", strategy="usage-min", keys=keys),
    )
    monkeypatch.setattr(
        api.profile_usage, "fetch", lambda _s, manual=False: (_body(), True, 1000.0)
    )
    monkeypatch.setattr(
        api.profile_usage,
        "key_usage",
        lambda selector, manual=False, skip=(): {
            "owner": "work",
            "keys": {
                "k-2": {
                    "key_id": "k-2",
                    "windows": [{"name": "five_hour", "utilization": 3.0}],
                    "source": "oauth-usage",
                    "updated_at": 950.0,
                    "error": None,
                }
            },
            "unmeasurable": None,
        },
    )
    seen = {}

    def peek(_p, readings=None):
        seen.update(readings or {})
        return SimpleNamespace(
            key=SimpleNamespace(id="k-2"), strategy="usage-min", fallback=None,
            exact=False,
        )

    monkeypatch.setattr(api.profile_keys, "peek", peek)

    doc = api._credential_preview(prof, "work", False)

    # The current key's peak comes from the profile's own reading (12.5), the
    # other from the per-key row — both already paid for by this request.
    assert seen == {"k-1": 12.5, "k-2": 3.0}
    assert doc["next"]["key_id"] == "k-2"
    assert doc["next"]["strategy"] == "usage-min"
    assert doc["next"]["exact"] is False
    assert doc["next_unknown"] is None
    assert [row["next"] for row in doc["keys"]] == [False, True]


def test_usage_keys_leaves_a_spent_key_out_of_the_next_pick(monkeypatch):
    """claunch-hego3: the form names a key the launch would actually take.

    A key any of whose windows is spent is not a candidate of the launch's
    pick (``usage.health_for_report``), so the preview must not hand the
    comparison its peak and let a usage-min pick name it.
    """
    prof = SimpleNamespace(name="work")
    keys = [{"id": "k-1", "masked": "sk-A…1111", "current": True},
            {"id": "k-2", "masked": "sk-B…2222", "current": False}]
    monkeypatch.setattr(
        api.profile_keys,
        "view",
        lambda _p: _view(pooled=True, owner="work", strategy="usage-min", keys=keys),
    )
    monkeypatch.setattr(
        api.profile_usage, "fetch", lambda _s, manual=False: (_body(), True, 1000.0)
    )
    monkeypatch.setattr(
        api.profile_usage,
        "key_usage",
        lambda selector, manual=False, skip=(): {
            "owner": "work",
            "keys": {
                "k-2": {
                    "key_id": "k-2",
                    "windows": [
                        {"name": "five_hour", "utilization": 0.0, "status": "ok"},
                        {"name": "seven_day", "utilization": 100.0,
                         "status": "rate_limited"},
                    ],
                    "source": "oauth-usage",
                    "updated_at": 950.0,
                    "error": None,
                }
            },
            "unmeasurable": None,
        },
    )
    seen = {}

    def peek(_p, readings=None):
        seen.update(readings or {})
        return SimpleNamespace(
            key=SimpleNamespace(id="k-1"), strategy="usage-min", fallback=None,
            exact=False,
        )

    monkeypatch.setattr(api.profile_keys, "peek", peek)

    doc = api._credential_preview(prof, "work", False)

    # k-2's five-hour window is lower than the current key's, so a peak-only
    # comparison would have named the rate-limited key as the next launch's.
    assert seen == {"k-1": 12.5, "k-2": None}
    assert doc["next"]["key_id"] == "k-1"


def test_usage_keys_explains_a_usage_strategy_that_cannot_be_compared(monkeypatch):
    """No key is measurable: the strategy falls back, and the form says why."""
    prof = SimpleNamespace(name="work")
    keys = [{"id": "k-1", "masked": "sk-A…1111", "current": False},
            {"id": "k-2", "masked": "sk-B…2222", "current": False}]
    monkeypatch.setattr(
        api.profile_keys,
        "view",
        lambda _p: _view(pooled=True, owner="work", strategy="usage-min", keys=keys),
    )
    monkeypatch.setattr(
        api.profile_usage, "fetch", lambda _s, manual=False: (_body(), True, 1000.0)
    )
    monkeypatch.setattr(
        api.profile_usage,
        "key_usage",
        lambda selector, manual=False, skip=(): {
            "owner": "work", "keys": {}, "unmeasurable": None
        },
    )
    monkeypatch.setattr(
        api.profile_keys,
        "peek",
        lambda _p, readings=None: SimpleNamespace(
            key=SimpleNamespace(id="k-1"), strategy="rotation", exact=True,
            fallback="no key's usage could be read",
        ),
    )

    doc = api._credential_preview(prof, "work", False)

    assert doc["next"]["strategy"] == "rotation"
    assert doc["next"]["fallback"] == "no key's usage could be read"


def test_usage_keys_names_a_stored_random_draw(monkeypatch):
    """A random pool's stored draw is a fact, and the form names it."""
    prof = SimpleNamespace(name="work")
    keys = [{"id": "k-1", "current": False}, {"id": "k-2", "current": False}]
    monkeypatch.setattr(
        api.profile_keys,
        "view",
        lambda _p: _view(pooled=True, owner="work", strategy="random", keys=keys),
    )
    monkeypatch.setattr(
        api.profile_keys,
        "peek",
        lambda _p, readings=None: SimpleNamespace(
            key=SimpleNamespace(id="k-2"), strategy="random", fallback=None,
            exact=True,
        ),
    )
    monkeypatch.setattr(
        api.profile_usage, "fetch", lambda _s, manual=False: (_body(), True, 1000.0)
    )
    monkeypatch.setattr(
        api.profile_usage,
        "key_usage",
        lambda selector, manual=False, skip=(): {
            "owner": "work", "keys": {}, "unmeasurable": None
        },
    )

    doc = api._credential_preview(prof, "work", False)

    assert doc["next"] == {
        "key_id": "k-2", "strategy": "random", "fallback": None, "exact": True,
    }
    assert [row["next"] for row in doc["keys"]] == [False, True]


def test_usage_keys_does_not_name_a_random_draw_that_was_never_stored(monkeypatch):
    """A pool written before the draw was stored: name nothing, ask for a roll."""
    prof = SimpleNamespace(name="work")
    keys = [{"id": "k-1", "current": False}, {"id": "k-2", "current": False}]
    monkeypatch.setattr(
        api.profile_keys,
        "view",
        lambda _p: _view(pooled=True, owner="work", strategy="random", keys=keys),
    )
    monkeypatch.setattr(
        api.profile_keys,
        "peek",
        lambda _p, readings=None: SimpleNamespace(
            key=SimpleNamespace(id="k-1"), strategy="random", fallback=None,
            exact=False,
        ),
    )
    monkeypatch.setattr(
        api.profile_usage, "fetch", lambda _s, manual=False: (_body(), True, 1000.0)
    )
    monkeypatch.setattr(
        api.profile_usage,
        "key_usage",
        lambda selector, manual=False, skip=(): {
            "owner": "work", "keys": {}, "unmeasurable": None
        },
    )

    doc = api._credential_preview(prof, "work", False)

    assert doc["next"] is None
    assert "roll" in doc["next_unknown"]


def test_usage_keys_reports_a_failed_read_without_failing_the_answer(monkeypatch):
    prof = SimpleNamespace(name="work")
    monkeypatch.setattr(api.profile_keys, "view", lambda _p: _view())

    def boom(_s, manual=False):
        raise usage.UsageError("no reader applies")

    monkeypatch.setattr(api.profile_usage, "fetch", boom)
    monkeypatch.setattr(
        api.profile_usage,
        "key_usage",
        lambda selector, manual=False, skip=(): {
            "owner": None, "keys": {}, "unmeasurable": None
        },
    )

    doc = api._credential_preview(prof, "work", False)

    assert doc["usage"] is None
    assert doc["usage_error"] == "no reader applies"


def test_usage_keys_endpoint_requires_profile():
    response = asyncio.run(api.h_usage_keys(SimpleNamespace(query={})))
    assert response.status == 400
    assert json.loads(response.text)["error"] == "profile is required"


def test_strategy_endpoint_writes_the_pools_own_profile(monkeypatch):
    prof = SimpleNamespace(name="child")
    source = SimpleNamespace(name="base")
    monkeypatch.setattr(api.profile_mod, "require_selector", lambda _s: prof)
    monkeypatch.setattr(api.profile_keys, "owner", lambda _p: source)
    written = []

    def set_strategy(profile_arg, strategy, key_id=None):
        written.append((profile_arg.name, strategy, key_id))
        return SimpleNamespace(strategy=strategy, pick=None, keys=["a", "b"])

    monkeypatch.setattr(api.profile_keys, "set_strategy", set_strategy)

    async def body(_request):
        return {"strategy": "usage-min"}

    monkeypatch.setattr(api, "_json_body", body)
    request = SimpleNamespace(match_info={"profile": "child"})

    response = asyncio.run(api.h_profile_key_strategy(request))

    assert response.status == 200
    assert json.loads(response.text) == {
        "profile": "child",
        "owner": "base",
        "strategy": "usage-min",
        "pick": None,
        "keys": 2,
    }
    # The strategy belongs to the pool, which for a child holding no token of
    # its own is its ancestor's (claunch-wllke.5.1).
    assert written == [("base", "usage-min", None)]


def test_strategy_endpoint_hands_the_manual_key_to_the_pool(monkeypatch):
    prof = SimpleNamespace(name="work")
    monkeypatch.setattr(api.profile_mod, "require_selector", lambda _s: prof)
    monkeypatch.setattr(api.profile_keys, "owner", lambda _p: prof)
    written = []

    def set_strategy(profile_arg, strategy, key_id=None):
        written.append((strategy, key_id))
        return SimpleNamespace(strategy=strategy, pick="k-2", keys=["a", "b"])

    monkeypatch.setattr(api.profile_keys, "set_strategy", set_strategy)

    async def body(_request):
        return {"strategy": "manual", "key_id": " k-2 "}

    monkeypatch.setattr(api, "_json_body", body)

    response = asyncio.run(
        api.h_profile_key_strategy(SimpleNamespace(match_info={"profile": "work"}))
    )

    assert response.status == 200
    assert json.loads(response.text)["pick"] == "k-2"
    # Trimmed, and passed on as the manual pick (claunch-i985h).
    assert written == [("manual", "k-2")]


def test_strategy_endpoint_refuses_a_non_string_key_id(monkeypatch):
    prof = SimpleNamespace(name="work")
    monkeypatch.setattr(api.profile_mod, "require_selector", lambda _s: prof)

    async def body(_request):
        return {"strategy": "manual", "key_id": 7}

    monkeypatch.setattr(api, "_json_body", body)

    response = asyncio.run(
        api.h_profile_key_strategy(SimpleNamespace(match_info={"profile": "work"}))
    )

    assert response.status == 400
    assert "key_id" in json.loads(response.text)["error"]


def test_roll_endpoint_answers_the_drawn_key(monkeypatch):
    prof = SimpleNamespace(name="work")
    owner = SimpleNamespace(name="work")
    monkeypatch.setattr(api.profile_mod, "require_selector", lambda _s: prof)
    monkeypatch.setattr(
        api.profile_keys,
        "roll",
        lambda _p: SimpleNamespace(
            key=SimpleNamespace(id="k-2", label="spare", masked=lambda: "sk-B…2222"),
            strategy="random",
            owner=owner,
        ),
    )

    response = asyncio.run(
        api.h_profile_key_roll(SimpleNamespace(match_info={"profile": "work"}))
    )

    assert response.status == 200
    assert json.loads(response.text) == {
        "profile": "work",
        "owner": "work",
        "strategy": "random",
        "pick": "k-2",
        "key": {"id": "k-2", "label": "spare", "masked": "sk-B…2222"},
    }


def test_roll_endpoint_reports_a_pool_that_cannot_draw(monkeypatch):
    prof = SimpleNamespace(name="work")
    monkeypatch.setattr(api.profile_mod, "require_selector", lambda _s: prof)

    def roll(_p):
        raise api.profile_keys.KeysError("only the random strategy draws a key")

    monkeypatch.setattr(api.profile_keys, "roll", roll)

    response = asyncio.run(
        api.h_profile_key_roll(SimpleNamespace(match_info={"profile": "work"}))
    )

    assert response.status == 409
    assert "random" in json.loads(response.text)["error"]


def test_strategy_endpoint_refuses_a_profile_without_a_pool(monkeypatch):
    prof = SimpleNamespace(name="work")
    monkeypatch.setattr(api.profile_mod, "require_selector", lambda _s: prof)
    monkeypatch.setattr(api.profile_keys, "owner", lambda _p: None)

    response = asyncio.run(
        api.h_profile_key_strategy(SimpleNamespace(match_info={"profile": "work"}))
    )

    assert response.status == 409
    assert "no key pool" in json.loads(response.text)["error"]
