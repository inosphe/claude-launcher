"""Backoff retry for the daemon's own calls to an OpenAI-protocol endpoint (claunch-ldru5).

``briefing.call_llm`` and ``observer.complete`` POST to a ``chat/completions``
endpoint. A provider that answers 429, 5xx or 529 (Overloaded) for a moment
failed the whole call before this module: the briefing card stayed stale and
the observer pass was lost. :func:`run` repeats one attempt on a short
backoff instead.

A call is retried when the attempt raises :class:`Retryable`. The caller decides
what is retryable (:func:`status_retryable` for an HTTP status, a connection
error); a timeout is never retried, because one attempt already waits up to
its own timeout and repeating it would multiply that wait. After
``daemon.llm_retries`` retries (default 5, 0 turns the retry off) the last
error is raised as it would have been without retry.

The wait before retry ``n`` (n >= 1) is ``llm_retry_initial * 2**(n-1)``
seconds, capped at ``llm_retry_cap``. A ``Retry-After`` header (seconds) on
the failed response replaces that value when it is longer, still capped.
All three keys are read live on every call.

Jev (``daemon/jev.py``) speaks a different protocol and keeps its own retry.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Mapping, Optional, TypeVar

from .. import store

log = logging.getLogger(__name__)

T = TypeVar("T")

#: HTTP statuses worth another attempt: rate limit, server errors, Overloaded.
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504, 529})

DEFAULTS = {
    "llm_retries": 5,
    "llm_retry_initial": 2.0,
    "llm_retry_cap": 30.0,
}


class Retryable(Exception):
    """One failed attempt that may be repeated.

    ``error`` is what :func:`run` raises when the retries are used up.
    ``retry_after`` is the provider's ``Retry-After`` in seconds, if any.
    """

    def __init__(self, error: BaseException, retry_after: Optional[float] = None) -> None:
        super().__init__(str(error))
        self.error = error
        self.retry_after = retry_after


def status_retryable(status: int) -> bool:
    return status in RETRY_STATUSES


def parse_retry_after(value: Any) -> Optional[float]:
    """Seconds from a ``Retry-After`` header; an HTTP date or junk reads as None."""
    try:
        seconds = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if seconds != seconds or seconds < 0:
        return None
    return seconds


def _number(cfg: Mapping[str, Any], key: str) -> float:
    try:
        value = float(cfg.get(key, DEFAULTS[key]))
    except (TypeError, ValueError):
        return float(DEFAULTS[key])
    if value != value or value < 0:
        return float(DEFAULTS[key])
    return value


def max_retries(cfg: Optional[Mapping[str, Any]] = None) -> int:
    cfg = store.daemon_config() if cfg is None else cfg
    return int(_number(cfg, "llm_retries"))


def delay_before(n: int, retry_after: Optional[float] = None,
                 cfg: Optional[Mapping[str, Any]] = None) -> float:
    """Seconds to wait before retry ``n`` (n >= 1)."""
    cfg = store.daemon_config() if cfg is None else cfg
    initial = _number(cfg, "llm_retry_initial")
    cap = max(initial, _number(cfg, "llm_retry_cap"))
    wait = initial * 2 ** max(0, n - 1)
    if retry_after is not None:
        wait = max(wait, retry_after)
    return min(wait, cap)


async def run(
    attempt: Callable[[], Awaitable[T]],
    *,
    label: str,
    cfg: Optional[Mapping[str, Any]] = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> T:
    """Await ``attempt()``; on :class:`Retryable` wait and try again.

    ``label`` names the caller in the log line each retry writes. Any other
    exception leaves at once.
    """
    cfg = store.daemon_config() if cfg is None else cfg
    retries = max_retries(cfg)
    n = 0
    while True:
        try:
            return await attempt()
        except Retryable as failed:
            if n >= retries:
                raise failed.error from None
            n += 1
            wait = delay_before(n, failed.retry_after, cfg)
            log.info("%s: attempt failed (%s); retry %d/%d in %.1fs",
                     label, failed.error, n, retries, wait)
            await sleep(wait)
