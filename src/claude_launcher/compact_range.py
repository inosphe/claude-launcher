"""A session's compaction range, ``CLAUNCH_COMPACT_RANGE=<min>,<max>``.

A fixed auto-compact threshold compacts a long session at the same point
whether its prompt cache is warm or about to expire. The range lets the
point move with the cache (claunch-iod34):

* While the session keeps working, claude compacts on its own at ``max`` —
  the range writes ``max`` as ``CLAUDE_CODE_AUTO_COMPACT_WINDOW``, over the
  session's own window and the profile's ``auto_compact_at``.
* Once the context is past ``min`` and the session sits idle until its cache
  is about to expire, the keep-warm clock types ``/compact`` instead of
  letting the cache go cold with the whole context in it
  (:func:`claude_launcher.daemon.keepwarm.compact_decision`).

The range lives in env like the auto-compact answer it refines: a profile's
or template's env sets the default, the session's own env (the spawn option,
the detail panel) overrides it, and a running session needs a restart to
see a change.

Auto compact switched off wins over the range: a session whose env says
``DISABLE_AUTO_COMPACT`` (or ``DISABLE_COMPACT``) gets neither the threshold
nor the daemon's ``/compact`` — the user turned compaction off on purpose.

Only the claude harness is driven this way. Another harness keeps the
threshold its translator wrote from ``auto_compact_at``.

Pure functions only.
"""

from __future__ import annotations

import logging
from typing import Dict, Optional, Tuple

from .auto_compact import COMPACT_WINDOW_ENV, auto_compact_off

RANGE_ENV = "CLAUNCH_COMPACT_RANGE"


class RangeError(ValueError):
    """A range value that cannot be used."""


def parse(raw, *, context_window: Optional[int] = None) -> Optional[Tuple[int, int]]:
    """``raw`` (``"400000,600000"``, ``"[400000, 600000]"``, a list) as
    ``(min, max)``; ``None`` for an unset or empty value.

    Raises :class:`RangeError` for anything else, and when ``min >= max``.
    A ``max`` above ``context_window`` is cut to it (claude cannot compact
    past the model's window); a ``min`` that is then not below it is an error.
    """
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        parts = [str(p) for p in raw]
    else:
        text = str(raw).strip().strip("[]()").strip()
        if not text:
            return None
        parts = [p for p in text.replace(";", ",").split(",")]
    parts = [p.strip().replace("_", "") for p in parts if p.strip()]
    if len(parts) != 2:
        raise RangeError(f"{RANGE_ENV} needs two numbers, min and max: {raw!r}")
    try:
        lo, hi = (int(p) for p in parts)
    except ValueError:
        raise RangeError(f"{RANGE_ENV} is not two integers: {raw!r}") from None
    if lo <= 0 or hi <= 0:
        raise RangeError(f"{RANGE_ENV} values must be positive: {raw!r}")
    if context_window and hi > context_window:
        hi = int(context_window)
    if lo >= hi:
        raise RangeError(f"{RANGE_ENV} needs min < max: {raw!r}")
    return lo, hi


def of_env(env: Dict[str, str], *, context_window: Optional[int] = None) -> Optional[Tuple[int, int]]:
    """The usable range in ``env``, ``None`` when unset, garbled, or when
    auto compact is switched off there (off wins over the range)."""
    if auto_compact_off(env):
        return None
    try:
        return parse(env.get(RANGE_ENV), context_window=context_window)
    except RangeError:
        return None


def apply(env: Dict[str, str], *, claude: bool, context_window: Optional[int] = None) -> Dict[str, str]:
    """Write the range's threshold into a claude child's ``env`` in place.

    With a usable range and auto compact on, ``CLAUDE_CODE_AUTO_COMPACT_WINDOW``
    becomes ``max`` — the range wins over a window the session or its profile
    pinned. Without one, ``env`` is left as it was.
    """
    if not claude:
        return env
    rng = of_env(env, context_window=context_window)
    if rng is not None:
        env[COMPACT_WINDOW_ENV] = str(rng[1])
        asked = of_env(env)
        if asked is not None and asked[1] != rng[1]:
            logging.getLogger(__name__).warning(
                "%s max %d is above the model's context window; compacting at %d",
                RANGE_ENV, asked[1], rng[1])
    return env


def with_range(env: Dict[str, str], value: Optional[Tuple[int, int]]) -> Dict[str, str]:
    """``env`` with a session's own range written (``None`` removes it, so
    the profile's range applies again)."""
    out = {str(k): str(v) for k, v in env.items()}
    if value is None:
        out.pop(RANGE_ENV, None)
    else:
        lo, hi = value
        out[RANGE_ENV] = f"{int(lo)},{int(hi)}"
    return out


def from_request(body) -> Tuple[bool, Optional[Tuple[int, int]]]:
    """A request's ``range`` key (in the ``auto_compact`` body): whether it
    was given, and the range it names (``None`` drops the session's own).

    Raises :class:`ValueError` for a value that is not a usable range.
    """
    if not isinstance(body, dict) or "range" not in body:
        return False, None
    raw = body.get("range")
    if raw is None:
        return True, None
    try:
        value = parse(raw)
    except RangeError as exc:
        raise ValueError(str(exc)) from None
    if value is None:
        return True, None
    return True, value
