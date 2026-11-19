"""How often the session reminder repeats, and how much of it it restates.

Two opt-in rules on top of :mod:`session_reminder`'s sources (claunch-2ybw3.2):

* **backoff** -- each source (cflow, role, prompt packs, score goal) counts
  the reminders it delivered since its state last changed. The interval
  before the next one is ``base * factor ** count``, capped at ``max``
  (3000 s: below the one-hour prompt-cache TTL, past which a request
  rewrites the context). A change of the source's key -- a new cflow
  position, a rewritten stance, an edited pack -- and a compaction verdict
  (:mod:`compaction_state`) start the count again.
* **reduce** -- a reminder restates only the sections whose ids changed
  since the last one and names the rest in one line. The first reminder
  after a compaction verdict, one for a session no signal can watch, and
  every ``full_every``-th after a run of reduced ones are stated in full.

Where the settings live:

* backoff -- ``daemon.notice_delivery.kinds.session_reminder.backoff``
  ``{base, factor, max}``, a block the delivery strategy resolver of
  claunch-2ybw3.1 defines and whose ``resolve_notice`` decides whether it
  applies; this module carries the backoff out. ``base`` given
  replaces each source's interval as the start; absent, each source starts
  from its own configured interval.
* reduce -- ``daemon.session_reminder_reduce`` (bool) and
  ``daemon.session_reminder_full_every`` (store.DAEMON_DEFAULTS); a body
  format, not a delivery strategy.

Absent or off, each is the behaviour from before: a fixed interval and the
full body.
"""

from __future__ import annotations

from typing import Optional

from . import delivery_strategy

#: The notice kind this module reads its backoff under.
KIND = "session_reminder"

#: Backoff defaults used when the block enables it without naming them.
DEFAULT_FACTOR = 2.0
DEFAULT_MAX = 3000.0
#: Reduced reminders in a row before one is stated in full again.
DEFAULT_FULL_EVERY = 8
#: Bound on the exponent so a session reminded for days cannot overflow.
MAX_STEPS = 16

#: The compaction consumer names this service acknowledges under
#: (:meth:`compaction_state.Tracker.mark_full`).
CONSUMER_BODY = "session-reminder"
CONSUMER_CADENCE = "session-reminder-cadence"


def _entry(cfg: Optional[dict]) -> dict:
    """``notice_delivery.kinds.session_reminder`` when it applies, else ``{}``.

    Whether it applies is the delivery strategy resolver's answer
    (claunch-2ybw3.1, ``delivery_strategy.resolve_notice``): the block is
    enabled and valid, and the entry it resolves for ``session_reminder``
    (its own, else ``default``) is ``immediate`` with a ``backoff`` the
    resolver counts as applied (:data:`delivery_strategy.APPLIED_BACKOFF_KINDS`).
    A block that does not validate is the default (no backoff), as on the
    delivery path. The values are returned as written, so an absent ``base``
    still means "each source starts from its own interval".
    """
    raw = (cfg or {}).get("notice_delivery")
    if not isinstance(raw, dict):
        return {}
    try:
        block = delivery_strategy.normalize_notice_delivery(raw)
    except delivery_strategy.StrategyError:
        return {}
    # A disabled block resolves to a bare immediate (no marker), so the
    # switch is read here.
    if not block.get("enabled", True):
        return {}
    res = delivery_strategy.resolve_notice(KIND, block)
    if res.forced or res.fallback or res.strategy != "immediate":
        return {}
    kinds = raw.get("kinds") if isinstance(raw.get("kinds"), dict) else {}
    # Keys folded the way the normalizer folds them, so the entry read here
    # is the one the resolver judged ("Session_Reminder" is session_reminder).
    kinds = {str(k).strip().lower(): v for k, v in kinds.items()}
    entry = kinds.get(KIND) or kinds.get("default")
    if isinstance(entry, str) or not isinstance(entry, dict) or not entry.get("backoff"):
        return {}
    return entry


def _num(raw, default: float, floor: float) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value >= floor else default


def policy(cfg: Optional[dict]) -> dict:
    """The effective cadence policy; every switch is off unless set."""
    backoff = _entry(cfg).get("backoff")
    on = isinstance(backoff, dict)
    backoff = backoff if on else {}
    base = backoff.get("base")
    cfg = cfg or {}
    return {
        "backoff": on,
        "base": _num(base, 0.0, 0.0) if base is not None else None,
        "factor": _num(backoff.get("factor"), DEFAULT_FACTOR, 1.0),
        "max": _num(backoff.get("max"), DEFAULT_MAX, 0.0),
        "reduce": bool(cfg.get("session_reminder_reduce", False)),
        "full_every": int(_num(cfg.get("session_reminder_full_every"),
                               DEFAULT_FULL_EVERY, 1.0)),
    }


def active(cfg: Optional[dict]) -> bool:
    """Whether either rule is on (the coordinator's extra work runs only then)."""
    pol = policy(cfg)
    return pol["backoff"] or pol["reduce"]


def base_interval(interval: float, cfg: Optional[dict]) -> float:
    """The interval a source's backoff starts from.

    ``base`` in the block replaces the source's own interval when given;
    otherwise each source keeps its configured interval. A source whose
    interval is 0 (switched off) stays off.
    """
    pol = policy(cfg)
    if pol["backoff"] and pol["base"]:
        return pol["base"] if interval > 0 else interval
    return interval


def interval(base: float, entry: Optional[dict], cfg: Optional[dict]) -> float:
    """The interval before ``entry``'s next reminder. ``base`` unchanged when off."""
    pol = policy(cfg)
    if not pol["backoff"] or base <= 0:
        return base
    start = base_interval(base, cfg)
    steps = min(MAX_STEPS, max(0, int((entry or {}).get("backoff") or 0)))
    grown = start * (pol["factor"] ** steps)
    # A configured base above the cap is the person's interval; the cap
    # bounds growth, it never shortens what was asked for.
    return min(grown, max(start, pol["max"]))


def delivered(entry: Optional[dict]) -> None:
    """One more reminder delivered from ``entry`` without a state change."""
    if entry is None:
        return
    entry["backoff"] = min(MAX_STEPS, int(entry.get("backoff") or 0) + 1)


def changed(entry: Optional[dict]) -> None:
    """``entry``'s key changed: the delivery carrying it starts the count at 0."""
    if entry is not None:
        entry["backoff"] = -1


def reset(entry: Optional[dict]) -> None:
    """A compaction verdict: the next reminder is due at the base interval."""
    if entry is not None:
        entry["backoff"] = 0
