"""Query supported subscription usage for a profile's selected harness.

Claude has two ways to read the rolling 5-hour / 7-day limits:

* ``/api/oauth/usage`` — a free, read-only endpoint, but it requires the
  ``user:profile`` scope. Interactive ``/login`` tokens have it.
* The ``anthropic-ratelimit-unified-*`` response headers on a normal API call —
  available to any inference-capable token.

``claude setup-token`` tokens (what the launcher uses) do **not** carry
``user:profile``, so the endpoint 403s for them. We therefore try the endpoint
first and, on a scope error, fall back to reading the rate-limit headers from a
minimal ``/v1/messages`` call (1 output token).

Codex exposes its account limits through the documented app-server JSONL RPC.
Kimi Code exposes managed-plan limits through its ``/usages`` endpoint; the
Kimi harness reaches it through the CLI's authenticated local web server while
a Claude-compatible Kimi provider can call it with that profile's API key.
A Fireworks provider has no plan limit; its reading is the account's spend
(claunch-f5w4x.5): the month to date from the ``monthly-spend-usd`` quota,
and, when the configuration records a credit balance, what is left of it.
The account's quota is one number however many keys spend it, so the reading
also rates each API key separately (``usageCosts:query`` grouped by
``API_KEY``) and names each key: the local profile whose launcher token is
that key when the launcher can tell, else the console's own key name
(claunch-uqnek).
An OpenCode Go provider (``opencode.ai/zen/go``) reports its plan windows --
the rolling 5 hours, the week and the month, each a percentage and a reset
time -- at ``/zen/go/v1/usage``, read with the profile's API key.
A Command Code provider (``api.commandcode.ai``) is read the way its own CLI
reads ``/usage``: ``/alpha/whoami`` for the org, then the billing credits and
subscription, with the profile's API key (claunch-j43qd). Every plan has the
monthly credit pool; the plans the CLI runs under (Go, Pro, Max, ...) add the
rolling 5-hour and weekly limits, which a Provider-plan account reports as
absent (``windowLimits.limited`` false). The reading has the windows the
account reports, so two keys of one pool on different plans read differently.
An OpenGateway provider (``apis.opengateway.ai``) has no endpoint a key can
read: its management surface answers ``401`` to a data-plane key and the data
plane carries no usage route (claunch-firtc). Its reading is therefore what
this machine itself forwarded -- the routing shim writes one record per
request for every keyed provider (:mod:`metering`), and the reader totals
those records for today and for the month to date. What it spent is a
fallback estimate: the same records at the price table a person fills in on
Settings (``daemon.model_prices``), marked as an estimate on the line and
switchable with ``daemon.opengateway_price_fallback`` (claunch-smlcx.4.1).
Harnesses without a supported equivalent are rejected explicitly.
"""

from __future__ import annotations

import json
import math
import queue
import re
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Tuple

from . import config, credentials, harnesses, lineage, metering, model_prices, providers, runner, store
from . import profile as profile_mod
from .profile import Profile

_OAUTH_BETA = "oauth-2025-04-20"
_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
_KIMI_CODE_ORIGIN = "https://api.kimi.com"
_KIMI_CODE_USAGE_URL = f"{_KIMI_CODE_ORIGIN}/coding/v1/usages"
_KIMI_WEB_READY_RE = re.compile(r"^Kimi server:\s+(https?://\S+)$")
_FIREWORKS_HOSTS = {"api.fireworks.ai", "api.fireworks.ai:443"}
_FIREWORKS_API = "https://api.fireworks.ai/v1"
#: The quota value an account without a spend limit reports.
_FIREWORKS_NO_LIMIT = 9_999_999
#: The ``usageCosts:query`` grouping that rates each API key separately.
_FIREWORKS_KEY_GROUP = "API_KEY"
#: What the page says when an account has no key-by-key rows. The three are
#: different answers and the page shows the one that holds (claunch-uqnek.1):
#: nothing has been spent yet, the API would not rate the keys, or the account
#: does not rate keys at all.
API_KEYS_NO_SPEND = (
    "No spend this month yet, so there is nothing to break down by API key."
)
API_KEYS_UNREAD = (
    "The account's key-by-key spend could not be read; only the account total is shown."
)
API_KEYS_NO_BREAKDOWN = (
    "This account did not break its spend down by API key; only the account total is shown."
)
_OPENCODE_GO_HOSTS = {"opencode.ai", "opencode.ai:443"}
_OPENCODE_GO_USAGE_URL = "https://opencode.ai/zen/go/v1/usage"
#: OpenCode Go's window names, and the names a reading gives them.
_OPENCODE_GO_WINDOWS = (("rolling", "five_hour"), ("weekly", "weekly"), ("monthly", "monthly"))
_OPENGATEWAY_HOSTS = {"apis.opengateway.ai", "apis.opengateway.ai:443"}
_COMMANDCODE_HOSTS = {"api.commandcode.ai", "api.commandcode.ai:443"}
_COMMANDCODE_API = "https://api.commandcode.ai"
#: Monthly credits (USD) each Command Code plan grants, by plan-id prefix,
#: longest first so ``individual-pro-v1`` is not read as ``individual-pro``.
#: The table and the longest-prefix lookup are the ones the ``command-code``
#: CLI (1.88.3, ``getPlanInfo``) uses for its own ``/usage`` bar. A plan id
#: that no prefix matches has no grant; its pool is the balance left plus what
#: the period has spent (``/alpha/usage/summary``), as the CLI computes it.
_COMMANDCODE_PLAN_CREDITS = {
    "individual-go-v1": 10.0,
    "individual-go": 10.0,
    "individual-goat": 70.0,
    "individual-pro-v1": 80.0,
    "individual-pro": 30.0,
    "individual-provider": 15.0,
    "individual-max": 150.0,
    "individual-ultra": 300.0,
    "teams-pro": 40.0,
}
_COMMANDCODE_PLAN_NAMES = {
    "individual-go-v1": "Go",
    "individual-go": "Go",
    "individual-goat": "Goat",
    "individual-pro-v1": "Pro",
    "individual-pro": "Pro",
    "individual-provider": "Provider",
    "individual-max": "Max",
    "individual-ultra": "Ultra",
    "teams-pro": "Teams Pro",
}
#: ``windowLimits`` keys of a credits reply, and the names a reading gives them.
_COMMANDCODE_WINDOWS = (("fiveHour", "five_hour"), ("weekly", "weekly"))
#: What :func:`metering.load` matches in a record's ``upstream``: the shim
#: records the endpoint it forwarded to, with whatever path the harness used.
_OPENGATEWAY_UPSTREAM = "apis.opengateway.ai"


class UsageError(Exception):
    """Raised when usage cannot be fetched from the API."""


class _ScopeError(Exception):
    """Internal: the OAuth usage endpoint rejected the token's scope."""


@dataclass(frozen=True)
class UsageWindow:
    """A single rate-limit window (5-hour, 7-day, per-model, ...)."""

    name: str
    utilization: float
    resets_at: Optional[str]
    used_dollars: Optional[float] = None
    limit_dollars: Optional[float] = None
    status: Optional[str] = None
    remaining_dollars: Optional[float] = None
    #: A line a reader prints when it has no percentage to show -- an account
    #: with no spend limit, or one whose usage is counted rather than rated
    #: (``opengateway-local``). ``utilization`` is then not the reading.
    detail: Optional[str] = None
    #: What a cost estimate built from the price table could not price in
    #: this bucket, worded for the page (the opengateway reading). Empty for
    #: readers that estimate nothing (:func:`_opengateway_unpriced_line`).
    unpriced: Optional[str] = None


@dataclass(frozen=True)
class UsageKeyAmount:
    """One API key's rated cost inside an account several keys share.

    A Fireworks account reports one monthly spend whoever spends it, so two
    profiles that hold different keys of that account print the same number
    until the reading names the keys (:func:`_fetch_fireworks`). ``label``
    is the local profile that holds the key when the launcher can tell,
    else the console's own name for the key, else ``key_id``.
    """

    key_id: str
    label: str
    used_dollars: float


@dataclass(frozen=True)
class UsageReport:
    windows: List[UsageWindow]
    raw: dict
    source: str = "oauth-usage"
    #: The account's spend split by API key, when its API rates keys apart.
    api_keys: List[UsageKeyAmount] = field(default_factory=list)
    #: Why ``api_keys`` is empty, worded for the page; empty when the list
    #: has rows or the reader has nothing to explain (:data:`API_KEYS_NO_SPEND`
    #: and its two siblings). A reader that does not split spend leaves it "".
    api_keys_note: str = ""


def _headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "anthropic-beta": _OAUTH_BETA,
        "anthropic-version": "2023-06-01",
        "User-Agent": "claude-launcher",
    }


def _oauth_usage(url: str, token: str) -> dict:
    req = urllib.request.Request(
        url, headers={**_headers(token), "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        if exc.code == 429:
            raise UsageError("rate limited by the API; try again later") from exc
        if exc.code == 403 and "scope" in detail.lower():
            raise _ScopeError() from exc
        if exc.code in (401, 403):
            raise UsageError(
                f"authorization failed ({exc.code}); the token may be expired — re-run 'claunch login'"
            ) from exc
        raise UsageError(f"usage request failed ({exc.code}): {detail[:200]}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise UsageError(f"could not reach usage endpoint: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise UsageError(f"unexpected (non-JSON) usage response: {exc}") from exc


def _parse_windows(payload: dict) -> List[UsageWindow]:
    windows: List[UsageWindow] = []
    for name, value in payload.items():
        if not isinstance(value, dict) or "utilization" not in value:
            continue
        windows.append(
            UsageWindow(
                name=name,
                utilization=float(value.get("utilization") or 0.0),
                resets_at=value.get("resets_at"),
                used_dollars=value.get("used_dollars"),
                limit_dollars=value.get("limit_dollars"),
            )
        )
    return windows


def _ratelimit_headers(token: str) -> dict:
    """Minimal messages call; return the unified rate-limit headers (lower-cased)."""
    body = json.dumps(
        {
            "model": config.usage_model(),
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "."}],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        _MESSAGES_URL,
        data=body,
        headers={**_headers(token), "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise UsageError("rate limited by the API; try again later") from exc
        detail = exc.read().decode("utf-8", "replace")[:200]
        raise UsageError(
            f"could not read usage headers ({exc.code}): {detail}"
        ) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise UsageError(f"could not reach the API: {exc}") from exc


def _epoch_to_iso(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _windows_from_headers(headers: dict) -> List[UsageWindow]:
    windows: List[UsageWindow] = []
    for name, prefix in (("five_hour", "5h"), ("seven_day", "7d")):
        util = headers.get(f"anthropic-ratelimit-unified-{prefix}-utilization")
        if util is None:
            continue
        windows.append(
            UsageWindow(
                name=name,
                utilization=float(util) * 100.0,
                resets_at=_epoch_to_iso(
                    headers.get(f"anthropic-ratelimit-unified-{prefix}-reset")
                ),
                status=headers.get(f"anthropic-ratelimit-unified-{prefix}-status"),
            )
        )
    return windows


def _fetch_claude(profile: Profile, token: Optional[str] = None) -> UsageReport:
    """Claude usage (token may be inherited from a parent).

    ``token`` asks about one stored key instead of the profile's effective
    token (claunch-wllke); such a key is a launcher setup-token or API key and
    carries no ``user:profile`` scope.
    """
    provider = providers.resolve_name(profile)
    if not providers.uses_anthropic_oauth(provider):
        raise UsageError(
            "Claude harness usage reporting requires an Anthropic service "
            f"provider; profile {profile.selector!r} selects provider {provider!r} "
            f"(service {providers.service(provider)!r})"
        )
    if token is None:
        token, profile_scoped = lineage.resolve_token(profile)
    else:
        profile_scoped = False
    if not token:
        raise credentials.CredentialsError(
            f"no token for profile {profile.name!r}; run 'claunch login {profile.name}' first"
        )
    # The free OAuth usage endpoint needs the user:profile scope; setup-tokens
    # don't have it, so for them we go straight to the rate-limit headers and
    # avoid a wasted (rate-limit-consuming) 403.
    if profile_scoped:
        try:
            payload = _oauth_usage(config.usage_url(), token)
            return UsageReport(
                windows=_parse_windows(payload), raw=payload, source="oauth-usage"
            )
        except _ScopeError:
            pass
    headers = _ratelimit_headers(token)
    windows = _windows_from_headers(headers)
    return UsageReport(windows=windows, raw=headers, source="ratelimit-headers")


def _number(value) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _kimi_window_name(window: object, fallback: str) -> str:
    if not isinstance(window, dict):
        return fallback
    duration_value = _number(window.get("duration"))
    if duration_value is None or duration_value <= 0:
        return fallback
    duration = int(duration_value)
    raw_unit = str(window.get("timeUnit") or window.get("unit") or "").lower()
    unit = {
        "time_unit_minute": "minute",
        "time_unit_hour": "hour",
        "time_unit_day": "day",
        "time_unit_week": "week",
        "minute": "minute",
        "hour": "hour",
        "day": "day",
        "week": "week",
    }.get(raw_unit)
    if unit is None:
        return fallback
    if unit == "week" and duration == 1:
        return "weekly"
    minutes = (
        duration
        * {
            "minute": 1,
            "hour": 60,
            "day": 1440,
            "week": 10080,
        }[unit]
    )
    known = {300: "five_hour", 10080: "seven_day"}.get(minutes)
    if known:
        return known
    return f"{duration}_{unit}"


def _kimi_usage_window(
    row: object,
    window: object,
    fallback_name: str,
) -> Optional[UsageWindow]:
    if not isinstance(row, dict):
        return None
    used = _number(row.get("used"))
    limit = _number(row.get("limit"))
    if used is None and limit is None:
        return None
    used = used or 0.0
    limit = limit or 0.0
    utilization = max(0.0, min(100.0, used / limit * 100.0)) if limit > 0 else 0.0
    reset = row.get("resetTime") or row.get("reset_at")
    return UsageWindow(
        name=_kimi_window_name(window, fallback_name),
        utilization=utilization,
        resets_at=str(reset) if reset else None,
    )


def _kimi_windows(payload: dict) -> List[UsageWindow]:
    """Normalize Kimi's public payload and local-server wire payload."""
    windows: List[UsageWindow] = []
    summary = payload.get("usage")
    if not isinstance(summary, dict):
        summary = payload.get("summary")
    if isinstance(summary, dict):
        item = _kimi_usage_window(
            summary,
            summary.get("window"),
            str(summary.get("name") or "weekly"),
        )
        if item is not None:
            windows.append(item)

    limits = payload.get("limits")
    if not isinstance(limits, list):
        return windows
    for index, raw in enumerate(limits, 1):
        if not isinstance(raw, dict):
            continue
        detail = raw.get("detail")
        if not isinstance(detail, dict):
            detail = raw
        fallback = str(raw.get("name") or detail.get("name") or f"limit_{index}")
        item = _kimi_usage_window(detail, raw.get("window"), fallback)
        if item is not None:
            windows.append(item)
    return windows


def _kimi_provider_context(
    profile: Profile, token: Optional[str] = None
) -> Optional[tuple[str, str]]:
    """Return the managed Kimi usage URL and effective bearer credential.

    ``token`` reads the endpoint for one stored key instead of the profile's
    effective token (claunch-wllke). The endpoint decision does not depend on
    the credential, so it is made the same way in both cases.
    """
    provider = providers.resolve_name(profile)
    if provider == providers.DEFAULT_PROVIDER:
        return None
    declared_env = providers.provider_env(provider)
    declared_env.update(lineage.effective_env(profile))
    raw_base = str(declared_env.get("ANTHROPIC_BASE_URL") or "").rstrip("/")
    try:
        parsed = urllib.parse.urlsplit(raw_base)
    except ValueError:
        return None
    if (
        parsed.scheme.lower() != "https"
        or parsed.netloc.lower() not in {"api.kimi.com", "api.kimi.com:443"}
        or parsed.path.rstrip("/") not in {"/coding", "/coding/v1"}
        or parsed.query
        or parsed.fragment
    ):
        return None
    if token is None:
        env = runner.child_env(profile, with_token=True, base_env={})
        token = str(
            env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY") or ""
        )
    return _KIMI_CODE_USAGE_URL, str(token).strip()


def _api_error_message(body: bytes) -> str:
    text = body.decode("utf-8", "replace").strip()
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return text[:200]
    if isinstance(payload, dict):
        message = payload.get("message")
        if isinstance(message, str):
            return message[:200]
        error = payload.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"][:200]
    return text[:200]


def _kimi_ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    # Python 3.13 enabled X509_STRICT by default. Kimi's current public chain
    # is trusted and hostname-validated, but its CA Basic Constraints extension
    # is rejected by that additional RFC-5280 conformance check. Python's 3.13
    # compatibility guidance is to clear this flag while retaining CERT_REQUIRED.
    strict = getattr(ssl, "VERIFY_X509_STRICT", 0)
    if strict:
        context.verify_flags &= ~strict
    return context


def _kimi_request(url: str, token: str) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(
            req, timeout=30, context=_kimi_ssl_context()
        ) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = _api_error_message(exc.read())
        if exc.code in (401, 403):
            raise UsageError(
                f"Kimi usage authorization failed ({exc.code}); "
                "check the profile login or token"
            ) from exc
        suffix = f": {detail}" if detail else ""
        raise UsageError(f"Kimi usage request failed ({exc.code}){suffix}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise UsageError(f"could not reach the Kimi usage endpoint: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise UsageError(f"unexpected Kimi usage response: {exc}") from exc
    if not isinstance(payload, dict):
        raise UsageError("Kimi usage endpoint returned an invalid response")
    return payload


def _fetch_kimi_provider(profile: Profile, url: str, token: str) -> UsageReport:
    if not token:
        raise credentials.CredentialsError(
            f"no Kimi token for profile {profile.name!r}; "
            f"run 'claunch set-token {profile.name}' first"
        )
    payload = _kimi_request(url, token)
    return UsageReport(
        windows=_kimi_windows(payload),
        raw=payload,
        source="kimi-managed-usage",
    )


def _fireworks_context(
    profile: Profile, token: Optional[str] = None
) -> Optional[str]:
    """The bearer credential of a profile whose provider is Fireworks, or
    ``None`` when its provider is another backend.

    ``token`` returns that stored key instead of the profile's effective token
    (claunch-wllke), after the same backend check.
    """
    provider = providers.resolve_name(profile)
    if provider == providers.DEFAULT_PROVIDER:
        return None
    declared_env = providers.provider_env(provider)
    declared_env.update(lineage.effective_env(profile))
    raw_base = str(declared_env.get("ANTHROPIC_BASE_URL") or "")
    try:
        parsed = urllib.parse.urlsplit(raw_base)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https" or parsed.netloc.lower() not in _FIREWORKS_HOSTS:
        return None
    if token is not None:
        return str(token).strip()
    env = runner.child_env(profile, with_token=True, base_env={})
    return str(env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY") or "").strip()


def _opencode_go_context(profile: Profile) -> Optional[str]:
    """The bearer credential of a profile whose provider is OpenCode Go, or
    ``None`` when its provider is another backend."""
    provider = providers.resolve_name(profile)
    if provider == providers.DEFAULT_PROVIDER:
        return None
    declared_env = providers.provider_env(provider)
    declared_env.update(lineage.effective_env(profile))
    raw_base = str(declared_env.get("ANTHROPIC_BASE_URL") or "")
    try:
        parsed = urllib.parse.urlsplit(raw_base)
    except ValueError:
        return None
    if (
        parsed.scheme.lower() != "https"
        or parsed.netloc.lower() not in _OPENCODE_GO_HOSTS
        or parsed.path.rstrip("/") not in {"/zen/go", "/zen/go/v1"}
    ):
        return None
    # Not ``runner.child_env(with_token=True)``: OpenCode Go declares a
    # session header, so that call would start the routing shim that fronts
    # the endpoint for a harness -- a listing must not.
    stored = lineage.stored_auth_token(profile)
    return str(
        stored or declared_env.get("ANTHROPIC_AUTH_TOKEN") or declared_env.get("ANTHROPIC_API_KEY") or ""
    ).strip()


def _opencode_go_windows(payload: dict) -> List[UsageWindow]:
    """The plan windows of a ``/zen/go/v1/usage`` reply, in the order 5h,
    week, month. The endpoint is not in OpenCode's published docs, so a
    reply without any of them is an error, not an empty reading."""
    rows = payload.get("usage") if isinstance(payload, dict) else None
    windows: List[UsageWindow] = []
    if isinstance(rows, dict):
        for key, name in _OPENCODE_GO_WINDOWS:
            row = rows.get(key)
            if not isinstance(row, dict):
                continue
            pct = _number(row.get("percent"))
            if pct is None:
                continue
            reset = row.get("resetsAt")
            status = row.get("status")
            windows.append(UsageWindow(
                name=name,
                utilization=max(0.0, min(100.0, pct)),
                resets_at=str(reset) if reset else None,
                status=str(status) if status else None,
            ))
    if not windows:
        raise UsageError(f"unexpected OpenCode Go usage response: {json.dumps(payload)[:200]}")
    return windows


def _fetch_opencode_go(profile: Profile, token: str) -> UsageReport:
    if not token:
        raise credentials.CredentialsError(
            f"no OpenCode API key for profile {profile.name!r}; "
            f"run 'claunch set-token {profile.name}' first"
        )
    req = urllib.request.Request(_OPENCODE_GO_USAGE_URL, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "claude-launcher",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        if exc.code in (401, 403):
            raise UsageError(
                f"OpenCode rejected the API key ({exc.code}); "
                f"run 'claunch set-token {profile.name}' with a current key"
            ) from exc
        raise UsageError(f"OpenCode Go usage request failed ({exc.code}): {detail[:200]}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise UsageError(f"could not reach the OpenCode Go usage endpoint: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise UsageError(f"unexpected (non-JSON) OpenCode Go usage response: {exc}") from exc
    return UsageReport(windows=_opencode_go_windows(payload), raw=payload, source="opencode-go")


def _commandcode_context(profile: Profile) -> Optional[str]:
    """The bearer credential of a profile whose provider is Command Code, or
    ``None`` when its provider is another backend.

    The provider is recognised by any endpoint it declares on
    ``api.commandcode.ai`` -- the OpenAI one a translated provider has
    (``anthropic_translation: openai``) as well as an Anthropic base URL --
    because the usage API is the account's, whichever protocol the harness
    speaks to it.
    """
    provider = providers.resolve_name(profile)
    if provider == providers.DEFAULT_PROVIDER:
        return None
    declared_env = providers.provider_env(provider)
    declared_env.update(lineage.effective_env(profile))
    candidates = [str(declared_env.get("ANTHROPIC_BASE_URL") or "")]
    try:
        candidates.extend(str(v or "") for v in providers.spec(provider).endpoints.values())
    except providers.ProviderError:
        pass
    if not any(_is_commandcode_url(url) for url in candidates):
        return None
    # Not ``runner.child_env(with_token=True)``: a translated provider starts
    # the routing shim for a harness, and a listing must not.
    stored = lineage.stored_auth_token(profile)
    try:
        declared_key = providers.auth_token(provider)
    except providers.ProviderError:
        declared_key = None
    return str(
        stored
        or declared_key
        or declared_env.get("ANTHROPIC_AUTH_TOKEN")
        or declared_env.get("ANTHROPIC_API_KEY")
        or ""
    ).strip()


def _is_commandcode_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme.lower() == "https" and parsed.netloc.lower() in _COMMANDCODE_HOSTS


def _commandcode_get(profile: Profile, path: str, token: str, query: Optional[dict] = None) -> dict:
    params = {k: v for k, v in (query or {}).items() if v is not None}
    url = _COMMANDCODE_API + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "claude-launcher",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        if exc.code in (401, 403):
            raise UsageError(
                f"Command Code rejected the API key ({exc.code}); "
                f"run 'claunch set-token {profile.name}' with a current key"
            ) from exc
        raise UsageError(f"Command Code {path} request failed ({exc.code}): {detail[:200]}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise UsageError(f"could not reach the Command Code API: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise UsageError(f"unexpected (non-JSON) Command Code {path} response: {exc}") from exc
    if not isinstance(payload, dict):
        raise UsageError(f"unexpected Command Code {path} response: {json.dumps(payload)[:200]}")
    return payload


def _commandcode_plan(plan_id: object) -> Optional[str]:
    """The key of :data:`_COMMANDCODE_PLAN_CREDITS` a plan id falls under."""
    text = str(plan_id or "").strip().lower().replace("_", "-")
    if not text:
        return None
    for prefix in sorted(_COMMANDCODE_PLAN_CREDITS, key=len, reverse=True):
        if text.startswith(prefix):
            return prefix
    return None


def _commandcode_reset(value: object) -> Optional[str]:
    """A window's ``resetAt`` as ISO 8601. The CLI compares it with
    ``Date.now()``, so a number is epoch milliseconds; a value small enough
    to be seconds is read as seconds, and a string is passed through."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = float(value) / 1000.0 if float(value) > 1e11 else float(value)
        try:
            return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")
        except (OverflowError, OSError, ValueError):
            return None
    return str(value)


def _commandcode_windows(
    credits_reply: dict, subscription: Optional[dict], spent: Optional[float] = None
) -> List[UsageWindow]:
    """The windows of one Command Code account: 5-hour and weekly when its
    plan has them, then the monthly credit pool.

    The pool is computed the way the CLI's ``/usage`` bar computes it: an
    active subscription's pool is its plan's grant (or the remaining monthly
    credits, if larger) plus purchased and free credits; without one, what is
    left plus what the period has spent is all the reply allows.
    """
    windows: List[UsageWindow] = []
    limits = credits_reply.get("windowLimits")
    exceeded = ""
    if isinstance(limits, dict):
        exceeded = str(limits.get("exceeded") or "").strip()
        for key, name in _COMMANDCODE_WINDOWS:
            row = limits.get(key)
            if not isinstance(row, dict):
                continue
            used = _number(row.get("used"))
            cap = _number(row.get("cap"))
            if used is None or cap is None:
                continue
            pct = 0.0 if cap <= 0 else max(0.0, min(100.0, used / cap * 100.0))
            windows.append(UsageWindow(
                name=name,
                utilization=pct,
                resets_at=_commandcode_reset(row.get("resetAt")),
                status="exceeded" if exceeded in (key, name) else None,
            ))

    balance = credits_reply.get("credits")
    if isinstance(balance, dict):
        monthly = max(0.0, _number(balance.get("monthlyCredits")) or 0.0)
        purchased = max(0.0, _number(balance.get("purchasedCredits")) or 0.0)
        free = max(0.0, _number(balance.get("freeCredits")) or 0.0)
        remaining = monthly + purchased + free
        sub = subscription if isinstance(subscription, dict) else {}
        plan = _commandcode_plan(sub.get("planId"))
        grant = _COMMANDCODE_PLAN_CREDITS.get(plan) if plan else None
        if sub.get("status") == "active" and grant is not None:
            pool = max(grant, monthly) + purchased + free
        else:
            pool = remaining + max(0.0, spent or 0.0)
        used = max(0.0, pool - remaining)
        pct = 0.0 if pool <= 0 else max(0.0, min(100.0, used / pool * 100.0))
        status = None
        if remaining <= 0 and pool > 0:
            status = "exceeded"
        elif balance.get("belowThreshold") is True:
            status = "low"
        end = sub.get("currentPeriodEnd")
        windows.append(UsageWindow(
            name="monthly",
            utilization=pct,
            resets_at=str(end) if end else None,
            used_dollars=round(used, 4),
            limit_dollars=round(pool, 4),
            remaining_dollars=round(remaining, 4),
            status=status,
        ))
    if not windows:
        raise UsageError(
            f"unexpected Command Code credits response: {json.dumps(credits_reply)[:200]}"
        )
    return windows


def _fetch_commandcode(profile: Profile, token: str) -> UsageReport:
    if not token:
        raise credentials.CredentialsError(
            f"no Command Code API key for profile {profile.name!r}; "
            f"run 'claunch set-token {profile.name}' first"
        )
    whoami = _commandcode_get(profile, "/alpha/whoami", token, {"limits": "1"})
    org = whoami.get("org") if isinstance(whoami.get("org"), dict) else None
    org_id = org.get("id") if org else None
    credits_reply = _commandcode_get(profile, "/alpha/billing/credits", token, {"orgId": org_id})
    try:
        sub_reply = _commandcode_get(
            profile, "/alpha/billing/subscriptions", token, {"orgId": org_id}
        )
    except UsageError:
        # The CLI shows the balance without a subscription too; a plan we
        # cannot name only loses the pool's plan grant, not the reading.
        sub_reply = {}
    subscription = sub_reply.get("data") if isinstance(sub_reply.get("data"), dict) else None
    spent = None
    granted = (
        subscription is not None
        and subscription.get("status") == "active"
        and _commandcode_plan(subscription.get("planId")) is not None
    )
    if not granted:
        # Without an active plan whose grant is known, the pool is "left +
        # spent this period", so the period's spend is needed; with one, the
        # plan grant fixes it. An active plan the table does not name lands
        # here too, as it does in the CLI (whose plan info is then null).
        since = subscription.get("currentPeriodStart") if subscription else None
        try:
            summary = _commandcode_get(
                profile, "/alpha/usage/summary", token, {"orgId": org_id, "since": since}
            )
            spent = _number(summary.get("totalCost"))
        except UsageError:
            spent = None
    windows = _commandcode_windows(credits_reply, subscription, spent)
    plan = _commandcode_plan(subscription.get("planId") if subscription else None)
    limits = credits_reply.get("windowLimits")
    raw = {
        "plan": plan,
        "plan_name": _COMMANDCODE_PLAN_NAMES.get(plan) if plan else None,
        "plan_status": subscription.get("status") if subscription else None,
        # "provider" when the account reports no rolling limits: the
        # Provider plan, measured by its monthly credits alone.
        "mode": (
            "windowed"
            if isinstance(limits, dict) and limits.get("limited")
            else "provider" if plan == "individual-provider" else "credits"
        ),
        "credits": credits_reply.get("credits"),
        "windowLimits": limits,
    }
    return UsageReport(windows=windows, raw=raw, source="commandcode")


def _opengateway_context(profile: Profile) -> Optional[str]:
    """The upstream whose local records a profile's OpenGateway traffic lands
    under, or ``None`` when its provider is another backend.

    No credential is read: nothing is asked of the account. OpenGateway's
    management surface needs a login session rather than a data-plane key,
    and its data plane has no usage route at all, so the only measurement
    available is the one this machine already keeps (:mod:`metering`).
    """
    provider = providers.resolve_name(profile)
    if provider == providers.DEFAULT_PROVIDER:
        return None
    declared_env = providers.provider_env(provider)
    declared_env.update(lineage.effective_env(profile))
    raw_base = str(declared_env.get("ANTHROPIC_BASE_URL") or "")
    try:
        parsed = urllib.parse.urlsplit(raw_base)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https" or parsed.netloc.lower() not in _OPENGATEWAY_HOSTS:
        return None
    return _OPENGATEWAY_UPSTREAM


def _compact_count(value: int) -> str:
    """A request or token count as a short human figure (``1.2M``)."""
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return str(value)


def _from_opengateway(record: dict) -> bool:
    """Whether this record's upstream is OpenGateway itself, by host."""
    try:
        host = urllib.parse.urlsplit(str(record.get("upstream") or "")).hostname
    except ValueError:
        return False
    return bool(host) and host.lower() == "apis.opengateway.ai"


def _record_time(record: dict) -> Optional[datetime]:
    """When a metering record was written, or ``None`` when the stamp is
    unusable. The shim writes local time with its offset."""
    try:
        stamp = datetime.fromisoformat(str(record.get("ts") or ""))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)


def _budget_refused(record: dict) -> bool:
    """Whether this request was refused because the account's budget ran out.

    OpenGateway answers ``429`` with an error body typed ``budget_exceeded``.
    The type is the signal rather than the status: a 429 is also how an
    ordinary rate limit arrives, and only a refused budget is worth naming
    apart from the failed count.
    """
    error = record.get("error")
    if not isinstance(error, dict):
        return False
    return any(
        "budget_exceeded" in str(error.get(key) or "").lower()
        for key in ("type", "code", "message")
    )


def _no_balance(record: dict) -> bool:
    """Whether the gateway refused this request because the account has no
    balance left.

    OpenGateway answers ``402`` with "Your account has no available balance.
    The API key is suspended for billing." -- every request fails until the
    account is funded, so the count is named apart from ``failed``, the same
    way a refused budget is (claunch-8jcu5).
    """
    try:
        return int(record.get("status") or 0) == 402
    except (TypeError, ValueError):
        return False


_HTTP_STATUS = re.compile(r"\bHTTP (\d{3})\b")


def _daemon_records(provider: str, now: Optional[datetime] = None) -> List[dict]:
    """The daemon's own calls to ``provider`` this month, shaped like
    metering records.

    The briefing card, the context summary and the other daemon features call
    the model themselves, outside any session and outside the shim, so the
    metering records do not hold them; :mod:`daemon.llm_usage` does
    (claunch-60y0d). They are spent on the same account, so a reading of that
    account that left them out would fall short of what it was charged
    (claunch-8jcu5). A ledger line names the provider the feature's profile
    selects, which is the same name :func:`providers.resolve_name` gives here.
    The month is read through :func:`llm_usage.provider_lines`, which keeps
    only this provider's lines and parses what was appended since the last
    read: the month file is mostly other features' lines (claunch-8jcu5.1).
    """
    from .daemon import llm_usage

    moment = (now or datetime.now(timezone.utc)).astimezone()
    start = moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    out: List[dict] = []
    for line in llm_usage.provider_lines(provider, start.timestamp(), moment.timestamp()):
        error = str(line.get("error") or "")
        found = _HTTP_STATUS.search(error)
        if line.get("ok"):
            status: Optional[int] = 200
        else:
            status = int(found.group(1)) if found else None
            error = error or "failed"
        out.append({
            "ts": datetime.fromtimestamp(float(line["ts"])).astimezone().isoformat(),
            "daemon": True,
            "feature": line.get("feature"),
            "extra": bool(line.get("extra")),
            "model": line.get("model"),
            "status": status,
            "error": error or None,
            "input_tokens": line.get("input"),
            "cache_read": line.get("cache_read"),
            "cache_write": line.get("cache_write"),
            "output_tokens": line.get("output"),
        })
    return out


def _opengateway_totals(records: List[dict]) -> dict:
    """Requests, the four token quantities and the budget signals of one
    bucket of records.

    The quantities are kept apart for the reason :mod:`tokenusage` keeps them
    apart: a session sends most of its input as cache reads, so a single
    "input" figure would be dominated by the cheapest component
    (claunch-ha2s9). Each one is printed as well (:func:`_opengateway_detail`),
    so nothing is summed here and then dropped from the line.

    ``budget_warn`` is the newest warning the gateway sent in this bucket.
    ``metering.load`` returns records oldest first, so the last one carrying a
    warning is the newest; the value is kept from a record
    (``metering.BUDGET_WARN_HEADER``) because nothing else sees that header.
    """
    def answered(record: dict) -> bool:
        status = record.get("status")
        return not record.get("error") and (status is None or 200 <= int(status) < 300)

    warned = [str(r.get("budget_warn")) for r in records if r.get("budget_warn")]
    calls = [r for r in records if not r.get("extra")]
    return {
        # A ledger line marked ``extra`` is a second share of one daemon
        # request (``llm_usage.record_shared``): its tokens count, the call
        # does not count again.
        "requests": len(calls),
        "daemon_requests": sum(1 for r in calls if r.get("daemon")),
        "no_balance": sum(1 for r in calls if _no_balance(r)),
        "failed": sum(1 for r in calls if not answered(r)),
        "budget_warn": warned[-1] if warned else None,
        "budget_refused": sum(1 for r in calls if _budget_refused(r)),
        "input_tokens": sum(int(r.get("input_tokens") or 0) for r in records),
        "cache_read": sum(int(r.get("cache_read") or 0) for r in records),
        "cache_write": sum(int(r.get("cache_write") or 0) for r in records),
        "output_tokens": sum(int(r.get("output_tokens") or 0) for r in records),
    }


def _opengateway_cost(records: List[dict], provider: str, prices: object) -> dict:
    """What a bucket of records would cost at the Settings price table.

    This is a *fallback* figure (claunch-smlcx.4.1): the gateway bills the
    account, and only its console reports what it charged. What this machine
    can measure is the tokens it forwarded, so the estimate is those tokens
    at ``daemon.model_prices`` -- the table a person fills in on Settings ▸
    Model prices, read through :func:`model_prices.rate_for` (the provider's
    own row, then the ``'*'`` row).

    The rates are per million tokens and the sum is the dashboard's
    ``readingCost`` one: a rate the table leaves out counts as 0, except
    cache write, which falls back to the input rate because most providers
    bill a cache write as plain input.

    A model with no row is *not* priced at 0. Its tokens are left out of
    ``usd`` and its name is returned in ``unpriced`` -- a silent zero would
    read as "this model was free" (claunch-smlcx.4.1).
    """
    def rate(rates: dict, key: str) -> float:
        try:
            value = float(rates.get(key) or 0)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(value) or value < 0:
            return 0.0
        return value

    per_model: Dict[str, dict] = {}
    #: model -> the daemon features that called it (briefing, ctxsum). A
    #: forwarded request from a session names no feature; a daemon ledger
    #: line does (:func:`_daemon_records`), and that is what lets the line
    #: say whose share the estimate could not price (claunch-8jcu5.1.1).
    features: Dict[str, set] = {}
    for record in records:
        model = str(record.get("model") or "")
        row = per_model.setdefault(model, {
            "model": model,
            "requests": 0,
            "input_tokens": 0,
            "cache_read": 0,
            "cache_write": 0,
            "output_tokens": 0,
            "usd": None,
        })
        if not record.get("extra"):
            row["requests"] += 1
        for key in ("input_tokens", "cache_read", "cache_write", "output_tokens"):
            row[key] += int(record.get(key) or 0)
        feature = str(record.get("feature") or "")
        if feature:
            features.setdefault(model, set()).add(feature)

    total = 0.0
    priced = 0
    unpriced: List[str] = []
    unpriced_share: List[dict] = []
    for row in per_model.values():
        rates = model_prices.rate_for(prices, provider, row["model"])
        if not rates:
            unpriced.append(row["model"])
            unpriced_share.append({
                "model": row["model"],
                "requests": row["requests"],
                "tokens": sum(int(row[key]) for key in (
                    "input_tokens", "cache_read", "cache_write", "output_tokens")),
                "features": sorted(features.get(row["model"], ())),
            })
            continue
        write = rates.get("cache_write")
        write_rate = rate(rates, "input") if write is None else rate(rates, "cache_write")
        row["usd"] = (
            rate(rates, "input") * row["input_tokens"]
            + rate(rates, "cache_read") * row["cache_read"]
            + write_rate * row["cache_write"]
            + rate(rates, "output") * row["output_tokens"]
        ) / 1e6
        total += row["usd"]
        priced += 1

    return {
        "usd": total,
        "priced_models": priced,
        # A table nobody has filled in is not the same fact as a table that
        # leaves one model out: the first says "cost estimation is not set
        # up here" and stays off the line (the command says where to fill it
        # in), the second names the model it could not price.
        "table_empty": not model_prices.normalize(prices),
        "unpriced": sorted(name for name in unpriced if name),
        # What those models spent, per model, with the daemon features that
        # called them: the estimate leaves these tokens out, and a reader
        # that only says "1 모델 미산정" cannot tell whether the gap is a
        # rounding error or the briefing bill (claunch-8jcu5.1.1).
        "unpriced_share": sorted(
            unpriced_share, key=lambda row: -row["tokens"]),
        # Every token in the bucket, priced or not, so the share the line
        # names can be read against the whole.
        "tokens": sum(
            int(record.get(key) or 0)
            for record in records
            for key in ("input_tokens", "cache_read", "cache_write", "output_tokens")
        ),
        "models": [
            row for _, row in sorted(per_model.items(), key=lambda kv: -(
                kv[1]["input_tokens"] + kv[1]["cache_read"]
                + kv[1]["cache_write"] + kv[1]["output_tokens"]))
        ],
    }


def _opengateway_money(usd: float) -> str:
    """A dollar figure at a precision that does not round a real estimate
    away: an afternoon of light use is cents or less."""
    return f"${usd:.4f}" if usd < 1 else f"${usd:,.2f}"


def _opengateway_cost_note(cost: dict) -> str:
    """The estimate as it reads on the usage line, or "" when no model in
    the bucket is priced (its own note and the hint carry that case)."""
    if not cost["priced_models"]:
        return ""
    return f"· ≈ {_opengateway_money(cost['usd'])} (추정)"


def _opengateway_unpriced_note(cost: dict) -> str:
    names = cost["unpriced"]
    if not names:
        return ""
    shown = ", ".join(names[:3])
    more = "" if len(names) <= 3 else f" 외 {len(names) - 3}"
    return f"· {len(names)} 모델 미산정({shown}{more})"


def _opengateway_unpriced_line(cost: dict) -> Optional[str]:
    """The share the estimate left out, worded as its own line.

    The usage line names how many models could not be priced; this says what
    that means in calls and tokens, and whose they are. A briefing bill and a
    single stray call with an unknown model read the same on the one-word
    note, and this is the difference (claunch-8jcu5.1.1).

    ``None`` when every model was priced, and when the price table has no rows
    at all -- there ``cost_hint`` carries the instruction to fill it in and
    naming a "share" of an estimate nobody set up would be noise.
    """
    rows = cost.get("unpriced_share") or []
    if not rows or cost.get("table_empty"):
        return None
    parts = []
    for row in rows[:3]:
        called = ", ".join(row["features"]) or "기능 미기재"
        parts.append(
            f"{called} {_compact_count(row['requests'])}건 · "
            f"{_compact_count(row['tokens'])} tokens · {row['model']}"
        )
    more = "" if len(rows) <= 3 else f" 외 {len(rows) - 3}건"
    total = int(cost.get("tokens") or 0)
    left_out = sum(int(row["tokens"]) for row in rows)
    share = f" · 전체 토큰의 {left_out / total * 100:.1f}%" if total else ""
    return (
        "비용 미산정: " + "; ".join(parts) + more + share
        + " — 단가가 없어 위 추정에 들어가지 않았다"
    )


def _opengateway_detail(totals: dict, cost: Optional[dict] = None) -> str:
    """One line naming what a bucket of records spent.

    Failures are named only when there are some: a forwarded request that
    came back 429 or 5xx is worth seeing, and "0 failed" on every reading is
    noise. The cache write figure is named the same way -- this gateway does
    not report it today, so most readings leave it out, and a reading that
    carries it must not lose it behind the cache read figure.

    The budget signals are named the same way. A warning is the account's own
    notice that it is near its limit, which the gateway sends as a response
    header and which would otherwise be lost with the response; a refusal is
    counted apart from ``failed`` because a budget that ran out is a
    different problem from a backend that errored (claunch-smlcx.3).
    """
    requests = f"{_compact_count(totals['requests'])} req"
    if totals.get("daemon_requests"):
        requests += f" (daemon {_compact_count(totals['daemon_requests'])})"
    line = (
        f"{requests} · "
        f"in {_compact_count(totals['input_tokens'])} · "
        f"cache {_compact_count(totals['cache_read'])} · "
        f"out {_compact_count(totals['output_tokens'])}"
    )
    if totals["cache_write"]:
        line += f" · cache write {_compact_count(totals['cache_write'])}"
    if totals["failed"]:
        line += f" · {_compact_count(totals['failed'])} failed"
    if totals["budget_refused"]:
        line += f" · {_compact_count(totals['budget_refused'])} budget refused"
    if totals.get("no_balance"):
        line += f" · {_compact_count(totals['no_balance'])} no balance (402)"
    if totals["budget_warn"]:
        line += f" · budget warn {totals['budget_warn']}"
    if cost is not None and not cost["table_empty"]:
        # The estimate comes last and says it is one: what the gateway
        # charged is the console's figure, not this reading's
        # (claunch-smlcx.4.1).
        note = _opengateway_cost_note(cost)
        unpriced = _opengateway_unpriced_note(cost)
        if note:
            line += f" · {note.lstrip('· ')}"
        if unpriced:
            line += f" · {unpriced.lstrip('· ')}"
    return line


def _opengateway_windows(
    records: List[dict],
    now: Optional[datetime] = None,
    provider: str = "",
    prices: object = None,
    with_cost: bool = False,
) -> "tuple[List[UsageWindow], int, List[dict]]":
    """Today's and this month's totals over ``records``, as two windows, how
    many records could not be dated, and the per-bucket cost estimates.

    A writing time that cannot be read is counted in neither bucket: a record
    placed in the wrong day is a wrong number, and the count of records that
    could not be placed travels in the report's ``raw``.

    ``with_cost`` adds the price-table estimate to each window's line
    (:func:`_opengateway_cost`); the returned list carries the same two
    figures so the caller can put them in ``raw``.
    """
    moment = (now or datetime.now(timezone.utc)).astimezone()
    today: List[dict] = []
    month: List[dict] = []
    undated = 0
    for record in records:
        stamp = _record_time(record)
        if stamp is None:
            undated += 1
            continue
        local = stamp.astimezone(moment.tzinfo)
        if local.date() == moment.date():
            today.append(record)
        if (local.year, local.month) == (moment.year, moment.month):
            month.append(record)
    windows = []
    costs: List[dict] = []
    for name, bucket in (("today", today), ("month", month)):
        totals = _opengateway_totals(bucket)
        cost = (
            _opengateway_cost(bucket, provider, prices) if with_cost else None
        )
        windows.append(UsageWindow(
            name=name,
            utilization=0.0,
            resets_at=None,
            detail=_opengateway_detail(totals, cost),
            unpriced=_opengateway_unpriced_line(cost) if cost else None,
        ))
        if cost is not None:
            costs.append({"window": name, **cost})
    return windows, undated, costs


def _fetch_opengateway(profile: Profile, now: Optional[datetime] = None) -> UsageReport:
    """OpenGateway's usage as this machine recorded it.

    The records belong to the account rather than to a profile: two profiles
    pointing at the same gateway forward through the same shim, and what they
    spend is one number. The daemon's own calls to the same provider (the
    briefing card, the context summary) are spent on that account too and are
    added from its ledger (:func:`_daemon_records`, claunch-8jcu5).

    With metering switched off for the provider there are no records to
    total, and an empty total would be printed as "0 req" -- a measurement
    of zero where nothing was measured at all. That is refused instead.
    """
    upstream = _opengateway_context(profile)
    if upstream is None:
        raise UsageError(f"profile {profile.selector!r} no longer selects OpenGateway")
    provider = providers.resolve_name(profile)
    if not metering.provider_enabled(provider):
        raise UsageError(
            f"this reading is built from the metering records, and metering is "
            f"off for provider {provider!r} or globally; turn it back on to "
            f"measure this profile"
        )
    # ``metering.load`` matches the string, so a lookalike host
    # (``apis.opengateway.ai.example``) comes back with it; the host itself is
    # what makes a record this account's.
    records = [r for r in metering.load(upstream=upstream) if _from_opengateway(r)]
    daemon_records = _daemon_records(provider, now)
    cfg = store.daemon_config()
    prices = cfg.get("model_prices")
    with_cost = bool(cfg.get("opengateway_price_fallback", True))
    windows, undated, costs = _opengateway_windows(
        records + daemon_records, now, provider=provider, prices=prices,
        with_cost=with_cost,
    )
    raw = {
        "upstream": upstream,
        "records": len(records),
        "undated": undated,
        # Both signals travel on the records rather than on any API, so they
        # are totalled over every record this reading holds, not per window:
        # a budget that ran out three days ago still explains today's 429s.
        "budget_warnings": sum(1 for r in records if r.get("budget_warn")),
        "budget_refused": sum(1 for r in records if _budget_refused(r)),
        "daemon_records": len(daemon_records),
        "daemon_features": sorted({str(r.get("feature") or "") for r in daemon_records} - {""}),
        "no_balance": sum(1 for r in records + daemon_records
                          if not r.get("extra") and _no_balance(r)),
        "accounts_for": (
            "every session on this machine that forwarded to this gateway, and "
            "the daemon's own calls to it (briefing, ctxsum, ...) this month"
        ),
    }
    if with_cost:
        # The estimate is a fallback, never the bill: what the gateway
        # charged is the console's figure (claunch-smlcx.4.1). It travels in
        # ``raw`` so the command can print the guidance the line has no room
        # for, and so a caller can see which models were left out.
        raw["cost_estimate"] = {
            "table": "daemon.model_prices",
            "per": "1M tokens",
            "windows": [
                {
                    "window": c["window"],
                    "usd": round(c["usd"], 6),
                    "priced_models": c["priced_models"],
                    "unpriced_models": c["unpriced"],
                    "unpriced_share": c["unpriced_share"],
                    "models": c["models"],
                }
                for c in costs
            ],
        }
        month = next((c for c in costs if c["window"] == "month"), None)
        if month and month["unpriced"]:
            names = ", ".join(month["unpriced"][:3])
            more = "" if len(month["unpriced"]) <= 3 else f" 외 {len(month['unpriced']) - 3}"
            raw["cost_hint"] = (
                f"이번 달 기록의 모델 {len(month['unpriced'])}개({names}{more})에 단가가 없어 "
                "비용을 추정하지 못했습니다 — Settings ▸ Model prices"
                f"(`daemon.model_prices`)의 `providers.{provider}` 아래에 "
                "`{<model>: {input, cache_read, output}}`(100만 토큰당)를 채우세요."
            )
    return UsageReport(windows=windows, raw=raw, source="opengateway-local")


def credit_setting(profile: Profile) -> Optional[tuple[float, date]]:
    """The credit balance recorded for ``profile``'s account: ``(balance in
    USD, the day it was read)``, or ``None`` when none is recorded.

    The Fireworks API does not report a prepaid balance, so a person copies
    it from the console into ``credit: {balance_usd, as_of}`` on the provider
    entry or on a profile (the profile itself, then its ancestors, then the
    provider). Raises :class:`UsageError` for a malformed entry.
    """
    doc = store.load()
    provider = providers.resolve_name(profile, doc)
    layers = [providers.entries(doc).get(provider, {})] + [
        store.profile_entry(p.name, doc) for p in lineage.chain(profile, doc)
    ]
    raw = None
    for entry in layers:
        if isinstance(entry.get("credit"), dict):
            raw = entry["credit"]
    if raw is None:
        return None
    balance = _number(raw.get("balance_usd"))
    as_of = raw.get("as_of")
    if isinstance(as_of, datetime):
        as_of = as_of.date()
    elif not isinstance(as_of, date):
        try:
            as_of = date.fromisoformat(str(as_of))
        except ValueError:
            as_of = None
    if balance is None or as_of is None:
        raise UsageError(
            "credit needs balance_usd (a number) and as_of (YYYY-MM-DD), "
            f"found {raw!r}"
        )
    return balance, as_of


def _fireworks_request(url: str, token: str, body: Optional[dict] = None) -> dict:
    """One Fireworks API call: ``GET``, or ``POST`` when ``body`` is given."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        url,
        data=data,
        headers=headers,
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = _api_error_message(exc.read())
        if exc.code in (401, 403):
            raise UsageError(
                f"Fireworks billing authorization failed ({exc.code}); "
                "check the profile's API key"
            ) from exc
        suffix = f": {detail}" if detail else ""
        raise UsageError(f"Fireworks billing request failed ({exc.code}){suffix}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise UsageError(f"could not reach the Fireworks API: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise UsageError(f"unexpected Fireworks response: {exc}") from exc
    if not isinstance(payload, dict):
        raise UsageError("Fireworks API returned an invalid response")
    return payload


def _fireworks_get(path: str, token: str, query: Optional[dict] = None) -> dict:
    url = f"{_FIREWORKS_API}/{path}"
    if query:
        url += "?" + urllib.parse.urlencode(query)
    return _fireworks_request(url, token)


def _money(value) -> float:
    """A ``google.type.Money`` value (``units`` string, ``nanos``) in units."""
    if not isinstance(value, dict):
        return 0.0
    return (_number(value.get("units")) or 0.0) + (_number(value.get("nanos")) or 0.0) / 1e9


def _fireworks_spent_since(account: str, token: str, since: date, today: date) -> float:
    """Rated cost from the start of ``since`` through ``today`` (the summary's
    end date is exclusive)."""
    summary = _fireworks_get(
        f"{account}/billing/summary",
        token,
        {
            "startTime": f"{since.isoformat()}T00:00:00Z",
            "endTime": f"{(today + timedelta(days=1)).isoformat()}T00:00:00Z",
        },
    )
    return sum(_money(item.get("totalCost")) for item in summary.get("lineItems") or [])


def _fireworks_stamp(moment: datetime) -> str:
    """``moment`` as the RFC 3339 stamp ``usageCosts:query`` takes."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _stored_tokens() -> List[tuple]:
    """``(profile name, launcher token)`` for every profile that holds one.

    The profile's *own* token file, not the token it inherits: a profile with
    no token of its own launches with its ancestor's, and naming it here
    would repeat one key under every descendant that borrows it.
    """
    pairs: List[tuple] = []
    try:
        profiles = profile_mod.list_all()
    except (OSError, profile_mod.ProfileError):
        return pairs
    for candidate in profiles:
        try:
            token = credentials.stored_token(candidate)
        except (OSError, credentials.CredentialsError, profile_mod.ProfileError):
            token = None
        token = str(token or "").strip()
        if token:
            pairs.append((candidate.name, token))
    return pairs


def _fireworks_key_owners(keys: List[dict]) -> Dict[str, List[str]]:
    """The local profiles that hold each of ``keys``, keyed by ``keyId``.

    The console names a key whatever the person typed there (``default``,
    ``rni-kimdaejin``), which answers "which key" but not "which of my
    profiles". The launcher knows that: a Fireworks key here *is* the
    launcher token of the profile that holds it, and the console reports
    each key's leading characters as ``prefix``. So a profile whose stored
    token starts with the prefix holds that key, and two profiles on one
    account come out named instead of numbered.

    Every profile is asked, not only the Fireworks ones: the prefix already
    identifies the holder, and resolving each profile's provider would read
    the configuration once per profile for a filter that cannot change the
    answer.
    """
    pairs = _stored_tokens()
    owners: Dict[str, List[str]] = {}
    if not pairs:
        return owners
    for item in keys:
        key_id = str(item.get("keyId") or "").strip()
        prefix = str(item.get("prefix") or "").strip()
        if not key_id or not prefix:
            continue
        names = [name for name, token in pairs if token.startswith(prefix)]
        if names:
            owners[key_id] = names
    return owners


def _fireworks_api_keys(account: str, token: str) -> List[dict]:
    """The account's API keys, as ``keyId``/``displayName``/``prefix``."""
    users = _fireworks_get(f"{account}/users", token).get("users") or []
    user = ""
    if users and isinstance(users[0], dict):
        user = str(users[0].get("name") or "").rsplit("/", 1)[-1].strip()
    if not user:
        return []
    reply = _fireworks_get(f"{account}/users/{user}/apiKeys", token)
    return [item for item in reply.get("apiKeys") or [] if isinstance(item, dict)]


def _fireworks_key_amounts(
    account: str, token: str, now: datetime
) -> List[UsageKeyAmount]:
    """Month-to-date rated cost per API key of ``account``.

    The account-wide quota this reader already shows cannot tell two keys
    apart, which is why two profiles on one account print the same spend.
    ``usageCosts:query`` rates each key separately, and the account's own
    total is the same answer's top-level subtotal.

    The key list is asked separately because a key with no usage this month
    has no cost row to carry its name; a failure there costs the labels, not
    the amounts.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    month_start = now.astimezone(timezone.utc).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    reply = _fireworks_request(
        f"{_FIREWORKS_API}/{account}/usageCosts:query",
        token,
        {
            "startTime": _fireworks_stamp(month_start),
            "endTime": _fireworks_stamp(now),
            "scope": "ACCOUNT",
            "groupBy": [_FIREWORKS_KEY_GROUP],
        },
    )
    totals: Dict[str, float] = {}
    for row in reply.get("rows") or []:
        if not isinstance(row, dict):
            continue
        dimensions = row.get("dimensions")
        if not isinstance(dimensions, dict):
            continue
        key_id = str(dimensions.get("apiKeyId") or "").strip()
        if not key_id:
            # A row whose usage could not be attributed to a key. It still
            # counts in the account total, which is the window above.
            continue
        totals[key_id] = totals.get(key_id, 0.0) + _money(row.get("subtotal"))
    if not totals:
        return []
    labels: Dict[str, str] = {}
    try:
        keys = _fireworks_api_keys(account, token)
        owners = _fireworks_key_owners(keys)
        for item in keys:
            key_id = str(item.get("keyId") or "").strip()
            if not key_id:
                continue
            names = owners.get(key_id)
            if names:
                labels[key_id] = ", ".join(names)
            elif item.get("displayName"):
                labels[key_id] = str(item["displayName"])
            else:
                labels[key_id] = key_id
    except (UsageError, credentials.CredentialsError, OSError):
        # The amounts are still worth showing: an unnamed key is named by its
        # id rather than dropping the breakdown over a label.
        labels = {}
    amounts = [
        UsageKeyAmount(
            key_id=key_id,
            label=labels.get(key_id, key_id),
            used_dollars=round(amount, 6),
        )
        for key_id, amount in totals.items()
    ]
    amounts.sort(key=lambda item: (-item.used_dollars, item.key_id))
    return amounts


def _fetch_fireworks(profile: Profile, token: str, now: Optional[datetime] = None) -> UsageReport:
    if not token:
        raise credentials.CredentialsError(
            f"no Fireworks API key for profile {profile.name!r}; "
            f"run 'claunch set-token {profile.name}' first"
        )
    credit = credit_setting(profile)
    now = now or datetime.now(timezone.utc)
    accounts = _fireworks_get("accounts", token).get("accounts") or []
    account = accounts[0].get("name") if accounts and isinstance(accounts[0], dict) else None
    if not account:
        raise UsageError("the Fireworks API key names no account")
    quota = _fireworks_get(f"{account}/quotas/monthly-spend-usd", token)
    spent = _number(quota.get("usage")) or 0.0
    limit = _number(quota.get("value"))
    if limit is not None and (limit <= 0 or limit >= _FIREWORKS_NO_LIMIT):
        limit = None
    month_end = (now.replace(day=28) + timedelta(days=4)).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    windows = [
        UsageWindow(
            name="monthly_spend",
            utilization=spent / limit * 100 if limit else 0.0,
            resets_at=month_end.isoformat().replace("+00:00", "Z"),
            used_dollars=spent,
            limit_dollars=limit,
            remaining_dollars=limit - spent if limit else None,
        )
    ]
    raw = {"account": account, "quota": quota}
    if credit is not None:
        balance, as_of = credit
        used = _fireworks_spent_since(account, token, as_of, now.date())
        windows.append(
            UsageWindow(
                name="credit",
                utilization=used / balance * 100 if balance > 0 else 100.0,
                resets_at=None,
                used_dollars=used,
                limit_dollars=balance,
                remaining_dollars=balance - used,
            )
        )
        raw["credit"] = {"balance_usd": balance, "as_of": as_of.isoformat(), "spent": used}
    # The account total above cannot tell two keys of one account apart, so
    # this profile's card would print the same spend as its siblings'. The
    # per-key breakdown is what separates them; when the account's API will
    # not rate keys (or the key list cannot be read) the card keeps the
    # total alone rather than failing a reading that already has a number.
    api_keys: List[UsageKeyAmount] = []
    note = ""
    try:
        api_keys = _fireworks_key_amounts(account, token, now)
    except (UsageError, credentials.CredentialsError, OSError) as exc:
        raw["api_keys_error"] = str(exc)
        note = API_KEYS_UNREAD
    if not api_keys:
        # An empty list is three different answers, and the card saying one
        # sentence for all of them hid which one it was (claunch-uqnek.1).
        # Nothing spent yet is not a failure and not a gap in the account's
        # billing: it is the month before anything ran.
        note = API_KEYS_NO_SPEND if spent <= 0 else note or API_KEYS_NO_BREAKDOWN
    return UsageReport(
        windows=windows,
        raw=raw,
        source="fireworks-billing",
        api_keys=api_keys,
        api_keys_note="" if api_keys else note,
    )


def _codex_window_name(minutes) -> str:
    try:
        value = int(minutes)
    except (TypeError, ValueError):
        return "unknown"
    return {300: "five_hour", 10080: "seven_day"}.get(value, f"{value}_minute")


def _codex_windows(payload: dict) -> List[UsageWindow]:
    by_id = payload.get("rateLimitsByLimitId")
    if isinstance(by_id, dict) and by_id:
        buckets = [
            (str(key), value) for key, value in by_id.items() if isinstance(value, dict)
        ]
    else:
        limits = payload.get("rateLimits")
        buckets = [("", limits)] if isinstance(limits, dict) else []
    windows: List[UsageWindow] = []
    qualify = len(buckets) > 1
    for bucket_id, limits in buckets:
        label = str(limits.get("limitName") or limits.get("limitId") or bucket_id)
        for slot in ("primary", "secondary"):
            value = limits.get(slot)
            if not isinstance(value, dict):
                continue
            name = _codex_window_name(value.get("windowDurationMins"))
            if qualify and label:
                name = f"{label}.{name}"
            reset = _epoch_to_iso(str(value.get("resetsAt") or ""))
            windows.append(
                UsageWindow(
                    name=name,
                    utilization=float(value.get("usedPercent") or 0.0),
                    resets_at=reset,
                    status=limits.get("rateLimitReachedType"),
                )
            )
    return windows


def _fetch_codex(profile: Profile, entry: harnesses.Harness) -> UsageReport:
    """Read ChatGPT Codex limits through the CLI's app-server RPC."""
    requests = [
        {
            "method": "initialize",
            "id": 1,
            "params": {
                "clientInfo": {
                    "name": "claude_launcher",
                    "title": "claude-launcher",
                    "version": "1",
                }
            },
        },
        {"method": "initialized", "params": {}},
        {"method": "account/rateLimits/read", "id": 2, "params": {}},
    ]
    # stdio JSONL is the documented default transport. There is no ``--stdio``
    # flag; the explicit spelling would be ``--listen stdio://``.
    cmd = [*entry.launch_command(), "app-server"]
    process = None
    try:
        process = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=1,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=runner.harness_child_env(profile, entry),
        )
    except FileNotFoundError as exc:
        raise UsageError(f"could not find Codex command {entry.program()!r}") from exc
    except OSError as exc:
        raise UsageError(f"could not start Codex app-server: {exc}") from exc

    assert process.stdin is not None and process.stdout is not None
    lines: queue.Queue = queue.Queue()

    def _read_stdout() -> None:
        assert process is not None and process.stdout is not None
        for line in process.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=_read_stdout, daemon=True).start()
    reply = None
    deadline = time.monotonic() + 30.0
    detail_lines = []
    try:
        # Keep stdin open. Closing it immediately after these writes lets the
        # app-server exit before the asynchronous rate-limit response is
        # emitted (subprocess.run therefore is not suitable here).
        for item in requests:
            process.stdin.write(json.dumps(item) + "\n")
        process.stdin.flush()
        while reply is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UsageError("Codex usage request timed out after 30 seconds")
            try:
                line = lines.get(timeout=remaining)
            except queue.Empty:
                raise UsageError("Codex usage request timed out after 30 seconds")
            if line is None:
                break
            detail_lines.append(line.strip())
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict) and item.get("id") == 2:
                reply = item
    finally:
        try:
            process.stdin.close()
        except OSError:
            pass
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
    if reply is None:
        stderr = ""
        if process.stderr is not None:
            stderr = process.stderr.read()
        detail = (stderr or "\n".join(detail_lines)).strip()[:300]
        raise UsageError(
            "Codex app-server returned no rate-limit response"
            + (f": {detail}" if detail else "")
        )
    if isinstance(reply.get("error"), dict):
        message = reply["error"].get("message") or str(reply["error"])
        raise UsageError(f"Codex usage request failed: {message}")
    payload = reply.get("result")
    if not isinstance(payload, dict):
        raise UsageError("Codex app-server returned an invalid rate-limit response")
    return UsageReport(
        windows=_codex_windows(payload), raw=payload, source="codex-app-server"
    )


def _kimi_server_location(value: str) -> Optional[tuple[str, str]]:
    match = _KIMI_WEB_READY_RE.match(value.strip())
    if match is None:
        return None
    try:
        parsed = urllib.parse.urlsplit(match.group(1))
    except ValueError:
        return None
    if parsed.scheme != "http" or parsed.hostname not in {
        "127.0.0.1",
        "localhost",
        "::1",
    }:
        return None
    values = urllib.parse.parse_qs(parsed.fragment).get("token")
    if not values or not values[0]:
        return None
    origin = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    return origin, values[0]


def _shutdown_kimi_server(origin: str, token: str) -> None:
    request = urllib.request.Request(
        f"{origin}/api/v1/shutdown",
        data=b"",
        headers={"Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(
            request, timeout=3, context=_kimi_ssl_context()
        ) as response:
            response.read()
    except (OSError, urllib.error.URLError, TimeoutError):
        # Cleanup is best-effort; the process fallback below still stops it.
        pass


def _fetch_kimi(profile: Profile, entry: harnesses.Harness) -> UsageReport:
    """Use Kimi Code's authenticated local server to refresh OAuth safely."""
    cmd = [
        *entry.launch_command(),
        "web",
        "--no-open",
        "--port",
        "0",
        "--log-level",
        "error",
    ]
    try:
        process = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=1,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=runner.harness_child_env(profile, entry),
        )
    except FileNotFoundError as exc:
        raise UsageError(f"could not find Kimi command {entry.program()!r}") from exc
    except OSError as exc:
        raise UsageError(f"could not start Kimi Code local server: {exc}") from exc

    assert process.stdout is not None
    lines: queue.Queue = queue.Queue()

    def _read_stdout() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=_read_stdout, daemon=True).start()
    location = None
    deadline = time.monotonic() + 30.0
    try:
        while location is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UsageError("Kimi Code local server timed out after 30 seconds")
            try:
                line = lines.get(timeout=remaining)
            except queue.Empty:
                raise UsageError("Kimi Code local server timed out after 30 seconds")
            if line is None:
                break
            location = _kimi_server_location(line)
        if location is None:
            stderr = (
                process.stderr.read()
                if process.poll() is not None and process.stderr is not None
                else ""
            )
            detail = stderr.strip()[:300]
            raise UsageError(
                "Kimi Code local server did not report a listening address"
                + (f": {detail}" if detail else "")
            )
        origin, server_token = location
        envelope = _kimi_request(f"{origin}/api/v1/oauth/usage", server_token)
    finally:
        if location is not None:
            _shutdown_kimi_server(*location)
        elif process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)

    data = envelope.get("data")
    if envelope.get("code") != 0 or not isinstance(data, dict):
        raise UsageError("Kimi Code local server returned an invalid usage response")
    if data.get("kind") == "error":
        message = data.get("message") or "unknown Kimi Code usage error"
        raise UsageError(f"Kimi usage request failed: {message}")
    if data.get("kind") != "ok":
        raise UsageError("Kimi Code local server returned an invalid usage response")
    return UsageReport(windows=_kimi_windows(data), raw=data, source="kimi-web-server")


def _default_usage_has_credentials(profile: Profile) -> bool:
    name = lineage.effective_harness(profile)
    if name != harnesses.CLAUDE_HARNESS:
        entry = harnesses.get(name)
        return bool(entry and entry.usage)
    kimi = _kimi_provider_context(profile)
    if kimi is not None:
        return bool(kimi[1])
    fireworks = _fireworks_context(profile)
    if fireworks is not None:
        return bool(fireworks)
    if not providers.uses_anthropic_oauth(providers.resolve_name(profile)):
        return False
    token, _profile_scoped = lineage.resolve_token(profile)
    return bool(token)


def resolve_target(profile: Profile) -> Profile:
    """Resolve a bare legacy profile to an initialized same-name harness.

    Explicit ``PROFILE:HARNESS`` selectors always win. A bare profile keeps
    its configured default whenever that path has a usable usage credential.
    The fallback covers profiles created before harness selectors existed,
    such as a ``codex`` profile whose isolated ``codex`` home is already
    logged in while the profile default still says ``claude``.
    """
    if profile.harness_override is not None:
        return profile
    current = lineage.effective_harness(profile)
    if current == profile.name or _default_usage_has_credentials(profile):
        return profile
    entry = harnesses.get(profile.name)
    if (
        entry is None
        or not entry.usage
        or not entry.profile_home(profile.config_dir).is_dir()
    ):
        return profile
    return Profile(
        name=profile.name,
        config_dir=profile.config_dir,
        harness_override=entry.name,
    )


def reader(profile: Profile) -> str:
    """Name the reader :func:`fetch` uses for ``profile``, without any I/O.

    Raises :class:`UsageError` with the reason when no reader applies, so a
    listing can tell "not available here" apart from a failed request before
    asking the account endpoint anything.
    """
    name = lineage.effective_harness(profile)
    entry = harnesses.get(name)
    if entry is None:
        raise UsageError(f"unknown harness {name!r}")
    if name == harnesses.CLAUDE_HARNESS:
        if _kimi_provider_context(profile) is not None:
            return "kimi-provider"
        if _fireworks_context(profile) is not None:
            return "fireworks-billing"
        if _opencode_go_context(profile) is not None:
            return "opencode-go"
        if _commandcode_context(profile) is not None:
            return "commandcode"
        if _opengateway_context(profile) is not None:
            return "opengateway-local"
        provider = providers.resolve_name(profile)
        if not providers.uses_anthropic_oauth(provider):
            raise UsageError(
                "Claude harness usage reporting requires an Anthropic service "
                f"provider; profile {profile.selector!r} selects provider "
                f"{provider!r} (service {providers.service(provider)!r})"
            )
        return "anthropic"
    if entry.usage in ("codex-app-server", "kimi-web-server"):
        return entry.usage
    raise UsageError(
        f"usage reporting is not available for harness {name!r}; "
        "claude, codex and kimi are currently supported"
    )


def fetch(profile: Profile) -> UsageReport:
    """Fetch usage through the API supported by the profile's harness."""
    kind = reader(profile)
    if kind == "kimi-provider":
        kimi = _kimi_provider_context(profile)
        if kimi is None:
            raise UsageError(f"profile {profile.selector!r} no longer selects Kimi Code")
        return _fetch_kimi_provider(profile, *kimi)
    if kind == "fireworks-billing":
        token = _fireworks_context(profile)
        if token is None:
            raise UsageError(f"profile {profile.selector!r} no longer selects Fireworks")
        return _fetch_fireworks(profile, token)
    if kind == "opencode-go":
        token = _opencode_go_context(profile)
        if token is None:
            raise UsageError(f"profile {profile.selector!r} no longer selects OpenCode Go")
        return _fetch_opencode_go(profile, token)
    if kind == "commandcode":
        token = _commandcode_context(profile)
        if token is None:
            raise UsageError(f"profile {profile.selector!r} no longer selects Command Code")
        return _fetch_commandcode(profile, token)
    if kind == "opengateway-local":
        return _fetch_opengateway(profile)
    if kind == "anthropic":
        return _fetch_claude(profile)
    entry = harnesses.get(lineage.effective_harness(profile))
    if kind == "codex-app-server":
        return _fetch_codex(profile, entry)
    return _fetch_kimi(profile, entry)


#: Readers that measure usage *per key*: the token the pool holds is the
#: credential the endpoint authenticates, so spreading launches over several
#: keys spreads the usage the strategy compares.
KEYED_READERS = (
    "anthropic", "kimi-provider", "fireworks-billing", "opencode-go", "commandcode",
)

#: Readers whose usage belongs to the harness login, with the sentence a
#: usage strategy quotes when it falls back to rotation. Rotating keys cannot
#: spread a login's usage, so there is nothing to compare per key.
LOGIN_SCOPED_READERS = {
    "codex-app-server": "the codex harness reports usage for its login, not for a key",
    "kimi-web-server": "the kimi harness reports usage for its login, not for a key",
    "opengateway-local": "the OpenGateway reading totals this machine's requests, and its records carry no key identity",
}


def unmeasurable_reason(kind: str) -> Optional[str]:
    """Why a usage strategy cannot compare this reader's keys, or ``None``.

    The key pool asks this before measuring anything, so the reason a profile
    falls back to rotation lives in one table instead of in a tuple literal at
    each call site. A reader that exists but has no per-key path yet reports
    as much -- the same unmeasurable answer, a different sentence to the user
    (claunch-wllke.4).
    """
    if kind in KEYED_READERS:
        return None
    if kind in LOGIN_SCOPED_READERS:
        return LOGIN_SCOPED_READERS[kind]
    return f"the {kind!r} reader has no per-key usage path"


def report_for_token(profile: Profile, token: str) -> Optional[UsageReport]:
    """Usage this one key's token reads, or ``None`` when the key cannot be asked.

    The per-key counterpart of :func:`fetch`: the report is the same shape, but
    the credential is the token passed here instead of the profile's effective
    token. That only means anything for the readers in :data:`KEYED_READERS`,
    where the launcher token *is* the account's credential. The login-scoped
    readers in :data:`LOGIN_SCOPED_READERS` answer ``None``: their usage belongs
    to the login, not to a key, and rotating keys cannot spread it.
    """
    token = str(token or "").strip()
    if not token:
        return None
    kind = reader(profile)
    if kind == "anthropic":
        return _fetch_claude(profile, token=token)
    if kind == "kimi-provider":
        context = _kimi_provider_context(profile, token=token)
        if context is None:
            return None
        return _fetch_kimi_provider(profile, *context)
    if kind == "fireworks-billing":
        return _fetch_fireworks(profile, token)
    if kind == "opencode-go":
        return _fetch_opencode_go(profile, token)
    if kind == "commandcode":
        return _fetch_commandcode(profile, token)
    return None


def utilization_for_token(profile: Profile, token: str) -> Optional[float]:
    """Peak utilization this one key shows (0-100), or ``None`` if unmeasurable.

    The key pool's usage strategies compare keys. That is only meaningful for
    the readers in :data:`KEYED_READERS`, where the launcher token *is* the
    account's credential and the token passed here is the one the request
    authenticates with. The login-scoped readers in
    :data:`LOGIN_SCOPED_READERS` answer ``None``: their usage belongs to the
    login, not to a key, and rotating keys cannot spread it.

    One peak per key is all a selection needs, so this keeps the number and
    drops the windows; :func:`report_for_token` is the same read for callers
    that display them.
    """
    health = health_for_token(profile, token)
    return None if health is None else health.peak


#: Utilization (0-100) at or above which a window counts as spent. The readers
#: report integers, so the line is the reported limit itself; a key sitting at
#: 99% is still spent by the time a restart finishes, and the switch has no
#: second chance to reconsider, so "about to stop" is not a useful answer here.
AT_LIMIT = 100.0

#: Window ``status`` words that mean the plan behind this key is spent whatever
#: the percentage says. The readers pass three different vocabularies through
#: (the OAuth header reader forwards the endpoint's own word, the balance
#: readers set their own), so this is a set of the words seen so far and not a
#: closed enum -- anything unrecognised is judged by its numbers instead.
SPENT_STATUSES = ("blocked", "rejected", "rate_limited", "exceeded", "limited")


@dataclass(frozen=True)
class KeyHealth:
    """One key's usage as a *selection* needs it.

    ``peak`` is the highest utilization across the account's windows (the same
    number :func:`utilization_for_token` has always answered) and is what the
    "usage min" comparison orders by. ``blocked`` names the window that is
    already spent, and is what makes a key unusable however low its other
    windows are: switching onto it would run straight into the same stop.
    """

    peak: float
    blocked: str = ""
    #: ``(name, utilization)`` per window, in the report's own order. Kept so
    #: two keys whose peaks tie can be told apart by the *shorter* window
    #: first (see :func:`window_rank`): the 5-hour plan comes back within
    #: hours and the monthly one does not, so the key that is lower on the
    #: short window is the better bet for the next work session.
    windows: Tuple[Tuple[str, float], ...] = ()

    @property
    def usable(self) -> bool:
        return not self.blocked


#: Substrings that place a window name on the 5-hour / week / month ladder.
#: The readers name their windows freely (``five_hour``, ``7d``,
#: ``monthly_spend``, a Codex ``duration`` spelling), so this matches substrings
#: rather than an enum, shortest window first.
_WINDOW_LADDER = (
    ("five_hour", 0), ("5h", 0), ("7d", 1), ("seven_day", 1), ("week", 1),
    ("month", 2), ("30d", 2),
)


def window_rank(name: str) -> int:
    """Where a window name sits on the 5-hour(0) / week(1) / month(2) ladder.

    ``3`` for a window this does not recognise (a credit balance, a per-model
    bucket): it takes part in the "spent" test and in the peak, but sorts
    after the three windows the operator's rule names.
    """
    text = str(name or "").strip().lower()
    for needle, rank in _WINDOW_LADDER:
        if needle in text:
            return rank
    return 3


def tie_break_key(health: "KeyHealth") -> tuple:
    """The ordering that separates two keys whose peaks are equal.

    Shorter window first, then the next: a key lower on the 5-hour plan is
    free sooner, which is what a restart is being spent on.

    The comparison is made rung by rung of the 5-hour / week / month ladder,
    so two keys whose accounts report different windows still compare like
    with like (claunch-j43qd): a pool can hold a Command Code Provider-plan
    key, which has only the monthly pool, beside a key on a plan with 5-hour
    and weekly limits. A rung a key does not report is ``0`` -- that account
    has no limit there to run into -- and several windows on one rung (a
    per-model bucket) count by the highest.
    """
    rungs = [0.0] * 4
    for name, value in health.windows:
        rank = window_rank(name)
        rungs[rank] = max(rungs[rank], float(value))
    return (health.peak, tuple(rungs))


def health_for_report(report: Optional[UsageReport]) -> Optional[KeyHealth]:
    """The selection view of one :class:`UsageReport`, or ``None`` with none.

    Peak first, then the spent windows: a key is unusable when ANY window has
    reached its limit, because the session that lands on it will hit that
    window next -- that is exactly the situation the switch exists to leave.
    """
    if report is None:
        return None
    values = [
        float(window.utilization)
        for window in report.windows
        if isinstance(window.utilization, (int, float))
    ]
    windows = tuple(
        (str(window.name or ""), float(window.utilization))
        for window in report.windows
        if isinstance(window.utilization, (int, float))
    )
    blocked = ""
    for window in report.windows:
        if _window_spent(window):
            blocked = str(window.name or "")
            break
    if not values and not blocked:
        return None
    return KeyHealth(
        peak=max(values) if values else AT_LIMIT, blocked=blocked, windows=windows
    )


def _window_spent(window: UsageWindow) -> bool:
    status = str(window.status or "").strip().lower()
    if status in SPENT_STATUSES:
        return True
    if window.remaining_dollars is not None and window.remaining_dollars <= 0:
        return True
    return isinstance(window.utilization, (int, float)) and float(
        window.utilization
    ) >= AT_LIMIT


def health_for_token(profile: Profile, token: str) -> Optional[KeyHealth]:
    """:func:`health_for_report` for one key's own token (see its docstring).

    Same reader rules as :func:`report_for_token`: only the keyed readers can
    answer, and the login-scoped ones answer ``None`` because their usage
    belongs to the login.
    """
    return health_for_report(report_for_token(profile, token))


def health_for_rows(
    windows: Optional[Iterable[dict]],
) -> Optional[KeyHealth]:
    """:func:`health_for_report` for a reading already serialized as rows.

    The create form's per-key answer (``profile_usage.key_usage``) is a list of
    dicts rather than a :class:`UsageReport`. The selection rule -- a spent
    window makes the key unusable -- is the same one the launch applies, so it
    is applied here instead of being retyped in the caller that builds the
    form's preview (claunch-hego3).
    """
    rows = []
    for window in windows or ():
        if not isinstance(window, dict):
            continue
        rows.append(
            UsageWindow(
                name=str(window.get("name") or ""),
                utilization=window.get("utilization"),
                resets_at=window.get("resets_at"),
                used_dollars=window.get("used_dollars"),
                limit_dollars=window.get("limit_dollars"),
                status=window.get("status"),
                remaining_dollars=window.get("remaining_dollars"),
                detail=window.get("detail"),
            )
        )
    return health_for_report(UsageReport(windows=rows, raw={}))
