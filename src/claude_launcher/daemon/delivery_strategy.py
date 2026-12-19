"""Delivery strategies: how a mesh message or a daemon notice reaches a
terminal, chosen by configuration instead of by a constant in the code
(claunch-2ybw3.1, B9 steps 1-3).

Two configuration blocks name a strategy per kind of delivery:

* the mesh policy's ``delivery`` block (``mesh.json`` ``policy``), keyed by the
  message type a recipient experiences (``say``, ``fyi``, ``ack``, ...), with an
  optional per-role override (``by_role``), and its ``reply`` block, which
  holds the types that do not owe a reply;
* the daemon setting ``notice_delivery`` (``.claunch.yaml`` ``daemon:``), keyed
  by notice kind (:data:`NOTICE_KINDS`).

A strategy entry is ``{mode, window_secs?, max_delay?, backoff?, as?,
immediate_on?}``. ``mode`` is one of :data:`STRATEGIES`. Every default is
``immediate``, which is what :meth:`Session.deliver` has always done.

What this module does NOT do yet is apply every strategy everywhere:
``attach`` and ``backoff`` are accepted as configuration, but a delivery
configured with one of them is still typed in at once and its record says
``fallback: true``. ``attach`` is applied to the kinds in
:data:`APPLIED_ATTACH_KINDS` (claunch-2ybw3.7): :meth:`Session.deliver`
holds such a notice for the session's next delivery (:mod:`.notice_attach`)
unless the sender names an event of the entry's ``immediate_on``
(:data:`DEFAULT_IMMEDIATE_ON` when it names none). The exceptions for
``backoff`` are the kinds whose sender spaces its own repeats
(:data:`APPLIED_BACKOFF_KINDS`): the session reminder
(``daemon/reminder_cadence.py``, claunch-2ybw3.2) and the cflow2 driver
re-nudge (``daemon/cflow2_clock.py``, claunch-2ybw3.7), so those entries are
applied and not a fallback; a backoff
under ``kinds.default`` reaches it too when it has no entry of its own, and
the normalizer's warning then names the kinds it applies to. Two are
applied on the mesh only
(claunch-2ybw3.6, :data:`APPLIED_MESH`): ``window`` holds a recipient's block
until its oldest message has waited ``window_secs`` (the mesh worker does the
holding, see ``MeshManager._deliver_to``), and ``receipt`` on type ``ack``
(:data:`RECEIPT_TYPES`) replaces the acknowledgement with the daemon's own
record that the message reached the recipient's terminal -- a block holding
nothing but acks is then not typed in at all (:func:`record_receipt`). On a
notice kind, and ``receipt`` on any other mesh type, both remain a fallback.
``observe`` is implemented: the delivery goes out as
before and the record carries what the strategy named by ``as`` would have
done -- whether it would have started a turn of its own, how many deliveries
it would have batched, how long it would have held this one, and whether it
would have hit its cap (:class:`Estimator`).

Every delivery that goes through :meth:`Session.deliver` is written to the
delivery log (:func:`log_path`), one JSON line per delivered block; the
Stats page's delivery section (:func:`overview`) reads it back. Every change
to either configuration block is written to the change history
(:func:`history_path`) with its time and the value before and after, and the
``--revert`` commands put the previous value back from there.

The values are read at every delivery (:func:`notice_config` caches the
parsed block for :data:`CONFIG_TTL` seconds, the mesh policy is the live
object), so a change applies to the next delivery without a daemon restart.
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

log = logging.getLogger("claunch.daemon.delivery")

#: Every strategy name a configuration may use.
STRATEGIES = ("immediate", "window", "attach", "receipt", "observe")
#: The strategies :meth:`Session.deliver` carries out today. Any other mode
#: is delivered immediately and recorded as a ``fallback``.
APPLIED = frozenset({"immediate", "observe"})
#: Notice kinds whose ``backoff`` is carried out today, by the sender rather
#: than by :meth:`Session.deliver`: the session reminder spaces its repeats
#: itself (``daemon/reminder_cadence.py``, claunch-2ybw3.2). A backoff on any
#: other kind is accepted, delivered immediately and recorded as a fallback.
APPLIED_BACKOFF_KINDS = frozenset({"session_reminder", "cflow2_renudge"})
#: Notice kinds whose ``attach`` :meth:`Session.deliver` carries out
#: (claunch-2ybw3.7): the notice is held and typed in ahead of the next
#: delivery to the same session, or alone once it has waited ``max_delay``.
#: ``attach`` on any other kind stays a fallback.
APPLIED_ATTACH_KINDS = frozenset({"session_resume", "cflow_watch", "cflow2_restart"})
#: The events that send an attach-configured notice at once when its entry
#: names no ``immediate_on`` of its own. The sender names the events of each
#: delivery (:func:`delivery_context` ``notice_events``, or the text line
#: :data:`EVENT_LINES` reads).
#:
#: * ``session_resume``: a turn the restart cut off (``busy``), a session that
#:   came back empty (``blank``), an operator, and an idle session whose
#:   process was relaunched -- a background command it waited on died with it
#:   (``background``). What is left is an idle session the PTY host kept
#:   (``idle``): its commands are still running and report back by themselves.
#: * ``cflow_watch``: a gate that opened and a run that ended or went away.
#: * ``cflow2_restart``: the announcements no ``restart result`` follows.
DEFAULT_IMMEDIATE_ON: Dict[str, Tuple[str, ...]] = {
    "session_resume": ("busy", "blank", "operator", "background"),
    "cflow_watch": ("gate", "ended"),
    "cflow2_restart": ("refused", "interrupted", "missing"),
}
#: A notice whose sender cannot hand a context to the delivery (the cflow2
#: clock queues its blocks as text) names its event on a line of its own.
EVENT_LINES: Dict[str, str] = {"cflow2_restart": "restart: "}
#: What the mesh applies on top of that (claunch-2ybw3.6): a per-recipient
#: batching window. ``receipt`` is applied for :data:`RECEIPT_TYPES` only.
APPLIED_MESH = APPLIED | frozenset({"window"})
#: The one mesh type ``receipt`` is applied to: an acknowledgement is the
#: message whose whole content is "it arrived", which the daemon knows.
RECEIPT_TYPES = frozenset({"ack"})
#: What ``observe`` may estimate (``as:``).
ESTIMATES = ("immediate", "window", "attach", "receipt")
#: Entry fields and the modes they belong to.
ENTRY_FIELDS = ("mode", "window_secs", "max_delay", "backoff", "as", "immediate_on")
BACKOFF_FIELDS = ("base", "factor", "max")

#: Mesh message types that must be typed in at once: a question or a
#: decision request that waits in a batch holds up whoever asked it.
FORCED_MESH_TYPES = frozenset({"ask", "decide"})
#: Notice kinds that must be typed in at once: a parent's gate stops the
#: child's run until the parent answers.
FORCED_NOTICE_KINDS = frozenset({"parent_gate"})

#: The prompt cache keeps a context for an hour. A delay at or past it means
#: the next request rewrites the whole context instead of reading it, which
#: costs more than the turn the delay saved; configuring one draws a warning.
CACHE_TTL_SECS = 3600.0
DEFAULT_WINDOW_SECS = 60.0
DEFAULT_ATTACH_MAX_DELAY = 3000.0
_MAX_SECS = 86400.0

#: Copy of ``mesh.REPLY_OPTIONAL_TYPES`` (imported the other way round would
#: be circular: mesh -> mesh_policy -> here). A test holds the two equal.
REPLY_OPTIONAL_DEFAULT = ("ack", "decide", "fyi", "nudge", "ping")
#: Types that may never be made reply-optional.
REPLY_REQUIRED = frozenset({"ask"})

#: Daemon notices, by the header line their sender writes (the first line of
#: the block that carries words, after ``---``). Longest prefix wins. The
#: third column is the module that writes the header; a test reads that
#: module and checks the header is still there, so a reworded header shows up
#: as a failing test instead of as deliveries counted ``unclassified``.
NOTICE_KINDS: Tuple[Tuple[str, str, str], ...] = (
    ("# claunch: session resume", "session_resume", "daemon/resume.py"),
    ("# claunch: daemon restart", "daemon_restart", "daemon/restart_notice.py"),
    ("# claunch session: reminder", "session_reminder", "daemon/session_reminder.py"),
    ("# claunch session: thread report nudge", "thread_report_nudge",
     "daemon/thread_report_nudge.py"),
    ("# claunch cflow2: the run moved", "cflow2_renudge", "daemon/cflow2_clock.py"),
    ("# claunch cflow2: reminder", "cflow2_reminder", "daemon/cflow_clock.py"),
    ("# claunch cflow2: restart result", "cflow2_restart_result", "daemon/cflow2_clock.py"),
    ("# claunch cflow2: restart", "cflow2_restart", "daemon/cflow2_clock.py"),
    ("# claunch cflow2: a run you parent is waiting on you", "parent_gate",
     "daemon/cflow_clock.py"),
    ("# claunch cflow2: session ended", "cflow2_session_ended", "daemon/cflow2_clock.py"),
    ("# claunch cflow2: next round started", "cflow2_next_round", "daemon/cflow2_clock.py"),
    ("# claunch cflow2: landing request routed", "cflow2_landing_routed",
     "daemon/cflow2_clock.py"),
    ("# claunch cflow: watch", "cflow_watch", "cflow_watch.py"),
    ("# claunch cflow: reminder", "cflow_reminder", "daemon/cflow_clock.py"),
    ("# claunch cflow: run event", "cflow_run_event", "daemon/cflow_clock.py"),
    ("# claunch cflow: stall ping", "cflow_stall_ping", "daemon/cflow_clock.py"),
    ("# claunch cflow: timer fired", "cflow_timer", "daemon/cflow_clock.py"),
    ("# claunch cflow: signal", "cflow_signal", "daemon/cflow_clock.py"),
    ("# claunch window: release reminder", "window_release", "daemon/window.py"),
    ("# claunch timer: scheduled message", "timer", "daemon/agent_timers.py"),
    ("# claunch mesh policy: automated nudge", "mesh_policy_nudge", "daemon/mesh_policy.py"),
    ("# claunch loops: what you were waiting on", "loops", "daemon/loops.py"),
)
_NOTICE_BY_PREFIX = sorted(NOTICE_KINDS, key=lambda row: -len(row[0]))
#: Every kind a ``notice_delivery`` entry may name, plus ``default``.
NOTICE_KIND_NAMES = frozenset(row[1] for row in NOTICE_KINDS)

#: How long a parsed ``notice_delivery`` block is reused.
CONFIG_TTL = 1.0
#: The delivery log rotates to ``.1`` past this size.
LOG_MAX_BYTES = 16 * 1024 * 1024
LOG_NAME = "delivery-log.jsonl"
HISTORY_NAME = "delivery-config-history.jsonl"


class StrategyError(ValueError):
    """A configuration the delivery path must refuse."""


# --------------------------------------------------------------------------- #
# defaults
# --------------------------------------------------------------------------- #
def default_mesh_delivery() -> dict:
    return {
        # The switch for the whole block: false delivers every type
        # immediately, whatever ``strategies`` says.
        "enabled": True,
        "strategies": {"default": {"mode": "immediate"}},
        "attach_max_delay": DEFAULT_ATTACH_MAX_DELAY,
        "by_role": {},
    }


def default_reply() -> dict:
    return {"optional": list(REPLY_OPTIONAL_DEFAULT)}


def default_notice_delivery() -> dict:
    return {
        "enabled": True,
        "kinds": {"default": {"mode": "immediate"}},
        "attach_max_delay": DEFAULT_ATTACH_MAX_DELAY,
    }


# --------------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------------- #
def _secs(value, where: str, lo: float = 1.0) -> float:
    if isinstance(value, bool):
        raise StrategyError(f"{where}: not a number: {value!r}")
    try:
        f = float(value)
    except (TypeError, ValueError):
        raise StrategyError(f"{where}: not a number: {value!r}") from None
    if not (lo <= f <= _MAX_SECS):
        raise StrategyError(f"{where}: {f} out of range [{lo}, {_MAX_SECS}]")
    return f


def _ttl_warning(value: float, where: str, warnings: List[str]) -> None:
    if value >= CACHE_TTL_SECS:
        warnings.append(
            f"{where}={value:g}s is at or past the prompt cache's {CACHE_TTL_SECS:g}s "
            "lifetime: the next request after such a delay rewrites the context "
            "instead of reading it from the cache")


def normalize_entry(raw: Any, where: str, *, forced: bool = False,
                    warnings: Optional[List[str]] = None,
                    backoff_applied: bool = False,
                    backoff_applied_for: Iterable[str] = (),
                    applied: frozenset = APPLIED) -> dict:
    """One strategy entry, validated. ``forced`` kinds accept only
    ``immediate`` (no backoff, no observe). ``backoff_applied`` kinds
    (:data:`APPLIED_BACKOFF_KINDS`) carry out an ``immediate`` entry's
    backoff, so it draws no warning. ``backoff_applied_for`` names the
    kinds a shared entry (``default``) stands in for that carry out its
    backoff: the warning then says the backoff applies to those kinds only.
    Warnings go to ``warnings``.
    ``applied`` is the set of modes the caller's delivery path carries out
    for this kind; any other mode draws the "not applied yet" warning."""
    warnings = warnings if warnings is not None else []
    if isinstance(raw, str):
        raw = {"mode": raw}
    if not isinstance(raw, dict):
        raise StrategyError(f"{where} must be an object or a strategy name")
    unknown = set(raw) - set(ENTRY_FIELDS)
    if unknown:
        raise StrategyError(f"{where}: unknown field(s) {', '.join(sorted(unknown))}")
    mode = str(raw.get("mode") or "immediate").strip().lower()
    if mode not in STRATEGIES:
        raise StrategyError(
            f"{where}.mode: {mode!r} is not a strategy ({', '.join(STRATEGIES)})")
    if forced and (mode != "immediate" or raw.get("backoff")):
        raise StrategyError(
            f"{where}: this kind is delivered immediately only (a delayed question, "
            "decision or parent gate stops the run that waits on it)")
    out: Dict[str, Any] = {"mode": mode}
    shape = mode
    if mode == "observe":
        target = str(raw.get("as") or "").strip().lower()
        if target not in ESTIMATES:
            raise StrategyError(
                f"{where}.as: observe needs the strategy to estimate "
                f"({', '.join(ESTIMATES)}), got {target or 'nothing'!r}")
        out["as"] = target
        shape = target
    elif raw.get("as"):
        raise StrategyError(f"{where}.as: only an observe entry names a strategy to estimate")
    if "window_secs" in raw or shape == "window":
        if shape != "window":
            raise StrategyError(f"{where}.window_secs belongs to a window entry")
        out["window_secs"] = _secs(raw.get("window_secs", DEFAULT_WINDOW_SECS),
                                   f"{where}.window_secs")
        _ttl_warning(out["window_secs"], f"{where}.window_secs", warnings)
    if "max_delay" in raw:
        if shape != "attach":
            raise StrategyError(f"{where}.max_delay belongs to an attach entry")
        out["max_delay"] = _secs(raw["max_delay"], f"{where}.max_delay")
        _ttl_warning(out["max_delay"], f"{where}.max_delay", warnings)
    if raw.get("backoff") is not None:
        bo = raw["backoff"]
        if not isinstance(bo, dict):
            raise StrategyError(f"{where}.backoff must be {{base, factor, max}}")
        unknown = set(bo) - set(BACKOFF_FIELDS)
        if unknown:
            raise StrategyError(
                f"{where}.backoff: unknown field(s) {', '.join(sorted(unknown))}")
        base = _secs(bo.get("base", 600.0), f"{where}.backoff.base")
        try:
            factor = float(bo.get("factor", 2.0))
        except (TypeError, ValueError):
            raise StrategyError(f"{where}.backoff.factor: not a number") from None
        if not (1.0 <= factor <= 100.0):
            raise StrategyError(f"{where}.backoff.factor: {factor} out of range [1, 100]")
        cap = _secs(bo.get("max", max(base, 3000.0)), f"{where}.backoff.max")
        if cap < base:
            raise StrategyError(f"{where}.backoff.max ({cap:g}) is below its base ({base:g})")
        out["backoff"] = {"base": base, "factor": factor, "max": cap}
        _ttl_warning(cap, f"{where}.backoff.max", warnings)
    if raw.get("immediate_on") is not None:
        val = raw["immediate_on"]
        if not isinstance(val, list) or not all(isinstance(v, str) and v for v in val):
            raise StrategyError(f"{where}.immediate_on must be a list of event names")
        out["immediate_on"] = [v.strip() for v in val]
    applied_for = sorted(backoff_applied_for)
    if (mode == "immediate" and out.get("backoff") and not backoff_applied
            and applied_for):
        warnings.append(
            f"{where}: backoff is applied only to {', '.join(applied_for)} -- "
            "other kinds this entry covers are still typed in immediately and "
            "their records say fallback: true")
    elif mode not in applied or (out.get("backoff") and mode != "observe"
                                 and not (backoff_applied and mode == "immediate")):
        named = mode if mode not in applied else "backoff"
        warnings.append(
            f"{where}: {named} is not applied yet -- deliveries of this kind are "
            "still typed in immediately and their records say fallback: true "
            "(use mode: observe to measure it)")
    return out


def _check_kind_keys(keys: Iterable[str], allowed: Optional[frozenset], where: str) -> None:
    if allowed is None:
        return
    for key in keys:
        if key != "default" and key not in allowed:
            raise StrategyError(
                f"{where}: unknown kind {key!r} (known: default, "
                f"{', '.join(sorted(allowed))})")


def _normalize_table(raw: Any, where: str, forced: frozenset,
                     allowed: Optional[frozenset], warnings: List[str],
                     backoff_applied: frozenset = frozenset(),
                     applied: Optional[Any] = None,
                     applied_default: Optional[Any] = None) -> dict:
    """``applied`` maps a kind name to the modes applied for it (a callable);
    omitted, every kind gets :data:`APPLIED`. ``applied_default`` is the same
    for the ``default`` entry, which stands in for the kinds that have no
    entry of their own -- what it applies depends on what this table
    overrides, so it is given the table's keys (a callable)."""
    if not isinstance(raw, dict):
        raise StrategyError(f"{where} must be {{kind: strategy}}")
    _check_kind_keys(raw, allowed, where)
    keys = {str(k).strip().lower() for k in raw}
    # A ``default`` entry stands in for every kind without its own entry; of
    # those, the backoff-applied ones carry out its backoff.
    default_for = frozenset(k for k in backoff_applied if k not in keys)
    out = {}
    for k, v in raw.items():
        key = str(k).strip().lower()
        if not applied:
            modes: frozenset = APPLIED
        elif key == "default" and applied_default is not None:
            modes = applied_default(keys)
        else:
            modes = applied(key)
        out[key] = normalize_entry(
            v, f"{where}.{k}", forced=key in forced, warnings=warnings,
            backoff_applied=key in backoff_applied,
            backoff_applied_for=default_for if key == "default" else (),
            applied=modes)
    return out


def mesh_applied(message_type: str) -> frozenset:
    """The modes the mesh carries out for one message type. ``default`` is
    answered by :func:`_mesh_applied_default`, which also knows what the
    kinds it stands in for are."""
    if message_type in RECEIPT_TYPES:
        return APPLIED_MESH | frozenset({"receipt"})
    return APPLIED_MESH


def _mesh_applied_default(keys: Iterable[str]) -> frozenset:
    """What a ``strategies.default`` entry carries out, given the keys the
    table names. ``default`` stands in for every type without an entry of its
    own, so ``window`` is applied to all of them and ``receipt`` to the
    :data:`RECEIPT_TYPES` this table does not override -- the same fallback
    to ``default`` the runtime makes (see :func:`receipt_on`). An ``ack``
    entry of its own takes receipt out of its reach entirely."""
    if RECEIPT_TYPES - frozenset(keys):
        return APPLIED_MESH | frozenset({"receipt"})
    return APPLIED_MESH


def normalize_mesh_delivery(raw: Any, warnings: Optional[List[str]] = None) -> dict:
    warnings = warnings if warnings is not None else []
    if not isinstance(raw, dict):
        raise StrategyError("delivery must be an object")
    unknown = set(raw) - set(default_mesh_delivery())
    if unknown:
        raise StrategyError(f"unknown key delivery.{sorted(unknown)[0]}")
    out = default_mesh_delivery()
    out["enabled"] = bool(raw.get("enabled", True))
    if "strategies" in raw:
        out["strategies"] = _normalize_table(
            raw["strategies"], "delivery.strategies", FORCED_MESH_TYPES, None, warnings,
            applied=mesh_applied, applied_default=_mesh_applied_default)
    if "attach_max_delay" in raw:
        out["attach_max_delay"] = _secs(raw["attach_max_delay"], "delivery.attach_max_delay")
    _ttl_warning(out["attach_max_delay"], "delivery.attach_max_delay", warnings)
    by_role = raw.get("by_role") or {}
    if not isinstance(by_role, dict):
        raise StrategyError("delivery.by_role must be {role: {type: strategy}}")
    out["by_role"] = {
        str(role).strip().lower(): _normalize_table(
            table, f"delivery.by_role.{role}", FORCED_MESH_TYPES, None, warnings,
            applied=mesh_applied, applied_default=_mesh_applied_default)
        for role, table in by_role.items()
    }
    return out


def normalize_reply(raw: Any) -> dict:
    if not isinstance(raw, dict):
        raise StrategyError("reply must be an object")
    unknown = set(raw) - {"optional"}
    if unknown:
        raise StrategyError(f"unknown key reply.{sorted(unknown)[0]}")
    optional = raw.get("optional", list(REPLY_OPTIONAL_DEFAULT))
    if not isinstance(optional, list) or not all(isinstance(t, str) and t for t in optional):
        raise StrategyError("reply.optional must be a list of message types")
    types = sorted({t.strip().lower() for t in optional})
    bad = REPLY_REQUIRED.intersection(types)
    if bad:
        raise StrategyError(
            f"reply.optional: {', '.join(sorted(bad))} always expects a reply")
    return {"optional": types}


def notice_applied(kind: str) -> frozenset:
    """The modes :meth:`Session.deliver` carries out for one notice kind."""
    if kind in APPLIED_ATTACH_KINDS:
        return APPLIED | frozenset({"attach"})
    return APPLIED


def _notice_applied_default(keys: Iterable[str]) -> frozenset:
    """What a ``kinds.default`` entry carries out: ``attach`` while some
    attach kind has no entry of its own (the default stands in for it)."""
    if APPLIED_ATTACH_KINDS - frozenset(keys):
        return APPLIED | frozenset({"attach"})
    return APPLIED


def normalize_notice_delivery(raw: Any, warnings: Optional[List[str]] = None) -> dict:
    warnings = warnings if warnings is not None else []
    if raw is None:
        return default_notice_delivery()
    if not isinstance(raw, dict):
        raise StrategyError("notice_delivery must be an object")
    unknown = set(raw) - set(default_notice_delivery())
    if unknown:
        raise StrategyError(f"unknown key notice_delivery.{sorted(unknown)[0]}")
    out = default_notice_delivery()
    out["enabled"] = bool(raw.get("enabled", True))
    if "kinds" in raw:
        out["kinds"] = _normalize_table(raw["kinds"], "notice_delivery.kinds",
                                        FORCED_NOTICE_KINDS, NOTICE_KIND_NAMES, warnings,
                                        APPLIED_BACKOFF_KINDS, applied=notice_applied,
                                        applied_default=_notice_applied_default)
    if "attach_max_delay" in raw:
        out["attach_max_delay"] = _secs(raw["attach_max_delay"],
                                        "notice_delivery.attach_max_delay")
    _ttl_warning(out["attach_max_delay"], "notice_delivery.attach_max_delay", warnings)
    return out


def merge_block(base: dict, patch: Any) -> dict:
    """Deep merge of a partial edit over a block (validation is the
    normalizer's). A ``None`` value deletes that key -- the way a strategy
    entry is taken back out of a table."""
    if not isinstance(patch, dict):
        raise StrategyError("a delivery block patch must be an object")
    # A strategy entry whose mode (or estimated strategy) changes is replaced,
    # not merged: ``...ack.mode=immediate`` alone must undo an attach entry,
    # and the attach entry's ``max_delay`` would otherwise be refused on an
    # immediate one.
    if any(k in patch and k in base and patch[k] != base[k] for k in ("mode", "as")):
        return copy.deepcopy({k: v for k, v in patch.items() if v is not None})
    out = copy.deepcopy(base)
    for key, value in patch.items():
        if value is None:
            out.pop(key, None)
        elif isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge_block(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def mesh_warnings(policy: dict) -> List[str]:
    """The warnings the mesh policy's delivery block draws, recomputed."""
    warnings: List[str] = []
    with contextlib.suppress(StrategyError):
        normalize_mesh_delivery(policy.get("delivery") or {}, warnings)
    return warnings


def notice_warnings(block: Any) -> List[str]:
    warnings: List[str] = []
    with contextlib.suppress(StrategyError):
        normalize_notice_delivery(block, warnings)
    return warnings


def reply_optional(policy: Optional[dict]) -> frozenset:
    """The message types the ``reply`` block lists as owing no reply."""
    block = (policy or {}).get("reply") or {}
    try:
        return frozenset(normalize_reply(block)["optional"])
    except StrategyError:
        return frozenset(REPLY_OPTIONAL_DEFAULT)


def _mode_of(entry: Any) -> str:
    if isinstance(entry, dict):
        entry = entry.get("mode")
    return str(entry or "immediate").strip().lower()


def receipt_on(policy: Optional[dict]) -> bool:
    """Whether this mesh replaces acknowledgements with the daemon's receipt
    record: ``delivery.strategies.ack.mode`` (or the table's ``default``) is
    ``receipt`` and the block is enabled. That one key is the switch. A
    ``by_role`` entry does not move it -- it only decides whether an ack is
    typed into that role's terminal."""
    block = (policy or {}).get("delivery")
    if not isinstance(block, dict) or not block.get("enabled", True):
        return False
    table = block.get("strategies")
    if not isinstance(table, dict):
        return False
    entry = table.get("ack") or table.get("default")
    return _mode_of(entry) == "receipt"


def ack_mode(policy: Optional[dict], role: str = "") -> str:
    """What a member's ack actually gets on this mesh: ``receipt`` when the
    block would be taken on record instead of typed into a terminal, else the
    mode delivery applies (``immediate`` unless a window or attach is set).

    The sender reads this before choosing ``--type ack``: on a receipt mesh an
    ack's body never reaches the recipient's terminal, so sending one loses the
    text (claunch-uob9j). ``role`` is the RECIPIENT's, because
    ``delivery.by_role`` can keep one role's acks immediate while the rest of
    the mesh keeps receipts -- the send-time rule asks per recipient."""
    return resolve_mesh(policy, ["ack"], role).applied


#: What ``receipt`` adds to the types that owe no reply: with the receipt on
#: record, a plain message no longer needs an acknowledgement, so a reply is
#: owed by a question only.
RECEIPT_NO_REPLY = frozenset({"say"})
_NO_REPLY_CACHE: Dict[tuple, frozenset] = {}


def no_reply_types(policy: Optional[dict]) -> frozenset:
    """Every message type that owes no reply under ``policy``: the ``reply``
    block's list, plus ``say`` on a mesh with :func:`receipt_on`. This is
    what the mesh's ``expects_reply`` consults."""
    optional = ((policy or {}).get("reply") or {}).get("optional")
    receipt = receipt_on(policy)
    try:
        key = (tuple(optional) if isinstance(optional, list) else None, receipt)
        cached = _NO_REPLY_CACHE.get(key)
    except TypeError:  # an unhashable entry: the normalizer will refuse it
        key, cached = None, None
    if cached is not None:
        return cached
    types = reply_optional(policy)
    if receipt:
        types = types | RECEIPT_NO_REPLY
    types = types - REPLY_REQUIRED
    if key is not None:
        if len(_NO_REPLY_CACHE) > 64:
            _NO_REPLY_CACHE.clear()
        _NO_REPLY_CACHE[key] = types
    return types


# --------------------------------------------------------------------------- #
# reading the notice configuration at delivery time
# --------------------------------------------------------------------------- #
_notice_cache: Tuple[float, Any, dict] = (0.0, None, default_notice_delivery())
_notice_lock = threading.Lock()


def notice_config(now: Optional[float] = None) -> dict:
    """The effective ``notice_delivery`` block, re-read from the config file
    at most every :data:`CONFIG_TTL` seconds. A block that no longer parses is
    logged and treated as the default (immediate), never as an error on the
    delivery path."""
    global _notice_cache
    now = time.monotonic() if now is None else now
    with _notice_lock:
        at, raw, parsed = _notice_cache
        if now - at < CONFIG_TTL and at:
            return parsed
    try:
        from .. import store

        raw = store.daemon_config().get("notice_delivery")
    except Exception:  # noqa: BLE001 - an unreadable config delivers as before
        raw = None
    try:
        parsed = normalize_notice_delivery(raw)
    except StrategyError as exc:
        log.warning("ignoring bad daemon.notice_delivery: %s", exc)
        parsed = default_notice_delivery()
    with _notice_lock:
        _notice_cache = (now, raw, parsed)
    return parsed


def reset_cache() -> None:
    global _notice_cache
    with _notice_lock:
        _notice_cache = (0.0, None, default_notice_delivery())


# --------------------------------------------------------------------------- #
# resolution
# --------------------------------------------------------------------------- #
_RANK = {"immediate": 0, "observe": 1, "window": 2, "attach": 3, "receipt": 4}


@dataclass
class Resolution:
    """What the configuration says for one delivery, and what happens."""

    source: str                 # mesh | notice
    kind: str
    strategy: str               # the configured mode
    applied: str = "immediate"  # what Session.deliver actually does
    fallback: bool = False      # configured mode not applied yet
    forced: bool = False        # a kind that may only be immediate
    observe: List[Tuple[str, dict]] = field(default_factory=list)  # (key, entry)
    attach_max_delay: float = DEFAULT_ATTACH_MAX_DELAY
    window_secs: float = 0.0    # applied window: how long the block is held
    #: An attach entry that went out at once: the event of ``immediate_on``
    #: that released it.
    released_by: str = ""


def _immediate(source: str, kind: str) -> Resolution:
    return Resolution(source, kind, "immediate")


def _entry_for(table: dict, key: str) -> dict:
    entry = table.get(key) or table.get("default") or {"mode": "immediate"}
    return entry


def resolve_mesh(policy: Optional[dict], types: Sequence[str], role: str = "") -> Resolution:
    """The strategy for one mesh block holding messages of ``types``.

    A block is one delivery, so it gets one strategy: the most immediate of
    its messages' (a block that carries a question goes now). A forced type
    (:data:`FORCED_MESH_TYPES`) makes the whole block immediate.

    ``applied`` is what the mesh does with it: ``window`` when the block's
    strategy is a window (``window_secs`` is the shortest of its messages'),
    ``receipt`` when every message is an ack configured as a receipt (the
    block is then recorded instead of typed in), ``immediate`` otherwise."""
    types = [str(t or "say").strip().lower() for t in types] or ["say"]
    kind = "mesh:" + ",".join(sorted(set(types)))
    try:
        block = normalize_mesh_delivery((policy or {}).get("delivery") or {})
    except StrategyError as exc:
        log.warning("ignoring bad mesh delivery policy: %s", exc)
        return _immediate("mesh", kind)
    res = _immediate("mesh", kind)
    res.attach_max_delay = block["attach_max_delay"]
    if not block["enabled"]:
        return res
    if FORCED_MESH_TYPES.intersection(types):
        res.forced = True
        return res
    override = block["by_role"].get(str(role or "").strip().lower()) or {}
    entries = {}
    for t in sorted(set(types)):
        entries[t] = override.get(t) or _entry_for(block["strategies"], t)
    mode = min((e["mode"] for e in entries.values()), key=lambda m: _RANK[m])
    res.strategy = mode
    if mode == "observe":
        res.observe = [(f"mesh:{t}", e) for t, e in entries.items() if e["mode"] == "observe"]
    elif any(e.get("backoff") for e in entries.values()):
        res.fallback = True
    elif mode == "window":
        res.applied = "window"
        res.window_secs = min(float(e.get("window_secs") or DEFAULT_WINDOW_SECS)
                              for e in entries.values() if e["mode"] == "window")
    elif mode == "receipt" and RECEIPT_TYPES.issuperset(entries):
        res.applied = "receipt"
    elif mode not in APPLIED:
        res.fallback = True
    return res


def notice_kind(text: str, wake: str = "") -> str:
    """The notice kind of a delivery's text, from its header line; a header
    the table does not know is ``unclassified:<wake>:<header>``."""
    header = ""
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if stripped and stripped != "---":
            header = stripped
            break
    for prefix, kind, _module in _NOTICE_BY_PREFIX:
        if header.startswith(prefix):
            return kind
    head = header.split(" -- ")[0].split(" — ")[0][:60]
    return f"unclassified:{wake or 'message'}:{head}"


def notice_entry(kind: str, config: Optional[dict] = None) -> Optional[dict]:
    """The ``notice_delivery`` entry in force for ``kind`` -- ``None`` when
    the block is switched off or the kind is forced immediate. What a sender
    that carries out a strategy itself (the backoff of a re-nudge) reads."""
    block = config if config is not None else notice_config()
    if not block.get("enabled", True) or kind in FORCED_NOTICE_KINDS:
        return None
    lookup = kind if kind in NOTICE_KIND_NAMES else "default"
    return _entry_for(block.get("kinds") or {}, lookup)


def immediate_on(kind: str, entry: dict) -> Tuple[str, ...]:
    """The events that send an attach entry of ``kind`` at once."""
    if entry.get("immediate_on") is not None:
        return tuple(entry["immediate_on"])
    return DEFAULT_IMMEDIATE_ON.get(kind, ())


def text_events(kind: str, text: Any) -> List[str]:
    """The events a notice's own text names (:data:`EVENT_LINES`)."""
    prefix = EVENT_LINES.get(kind)
    if not prefix or not isinstance(text, str):
        return []
    for line in text.splitlines():
        if line.startswith(prefix):
            return [line[len(prefix):].strip()]
    return []


def resolve_notice(kind: str, config: Optional[dict] = None,
                   events: Optional[Sequence[str]] = None) -> Resolution:
    """The strategy for one notice. ``events`` are what the sender says this
    delivery carries: an ``attach`` entry whose ``immediate_on`` names one of
    them is typed in at once (``released_by``)."""
    block = config if config is not None else notice_config()
    res = _immediate("notice", kind)
    res.attach_max_delay = block.get("attach_max_delay", DEFAULT_ATTACH_MAX_DELAY)
    if not block.get("enabled", True):
        return res
    if kind in FORCED_NOTICE_KINDS:
        res.forced = True
        return res
    lookup = kind if kind in NOTICE_KIND_NAMES else "default"
    entry = _entry_for(block.get("kinds") or {}, lookup)
    res.strategy = entry["mode"]
    if entry["mode"] == "observe":
        res.observe = [(f"notice:{kind}", entry)]
    elif entry["mode"] == "attach" and kind in APPLIED_ATTACH_KINDS:
        if entry.get("max_delay") is not None:
            res.attach_max_delay = float(entry["max_delay"])
        hit = [e for e in (events or ()) if e in immediate_on(kind, entry)]
        if hit:
            res.released_by = hit[0]
        else:
            res.applied = "attach"
    elif entry["mode"] not in APPLIED or (
            entry.get("backoff") and kind not in APPLIED_BACKOFF_KINDS):
        res.fallback = True
    return res


# --------------------------------------------------------------------------- #
# the context a sender hands Session.deliver
# --------------------------------------------------------------------------- #
_CONTEXT: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "claunch_delivery_context", default=None)


@contextlib.contextmanager
def delivery_context(**fields):
    """Deliveries inside this block carry ``fields`` to the resolver: the mesh
    passes ``source='mesh'``, ``types``, ``policy``, ``role``, ``messages`` and
    ``since`` (the epoch the oldest message of the block arrived); for a block
    a window applied to, also ``window_wait`` (seconds the window held it),
    ``release`` (what ended the hold: ``window``, ``cap``, ``reply``,
    ``urgent`` or ``force``) and ``cap_hit``."""
    token = _CONTEXT.set(dict(fields))
    try:
        yield
    finally:
        _CONTEXT.reset(token)


def current_context() -> Optional[dict]:
    return _CONTEXT.get()


def resolve_current(text: Any, wake: str = "") -> Resolution:
    """The resolution for the delivery about to be made in this context."""
    ctx = _CONTEXT.get() or {}
    if ctx.get("source") == "mesh":
        return resolve_mesh(ctx.get("policy"), ctx.get("types") or [], ctx.get("role") or "")
    if isinstance(text, str):
        kind = notice_kind(text, wake)
    else:
        kind = f"unclassified:{wake or 'message'}:factory"
    events = list(ctx.get("notice_events") or ()) or text_events(kind, text)
    return resolve_notice(kind, events=events)


# --------------------------------------------------------------------------- #
# observe: what a strategy would have done
# --------------------------------------------------------------------------- #
class Estimator:
    """Per-recipient state for the ``observe`` estimates. In memory: it
    restarts with the daemon, which costs at most one window's worth of
    estimates."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._windows: Dict[Tuple[str, str], float] = {}
        self._backoff: Dict[Tuple[str, str], Tuple[float, int]] = {}
        #: session -> [(record id, arrived epoch, max delay)]
        self._attached: Dict[str, List[Tuple[str, float, float]]] = {}

    def reset(self) -> None:
        with self._lock:
            self._windows.clear()
            self._backoff.clear()
            self._attached.clear()

    def estimate(self, session: str, key: str, entry: dict, now: float,
                 record_id: str, attach_max_delay: float) -> dict:
        target = entry.get("as", "immediate")
        out: Dict[str, Any] = {"as": target, "key": key}
        with self._lock:
            if target == "window":
                width = float(entry.get("window_secs", DEFAULT_WINDOW_SECS))
                opened = self._windows.get((session, key))
                if opened is not None and now < opened + width:
                    out.update(turn=0, batched=True, delay=round(opened + width - now, 3))
                else:
                    self._windows[(session, key)] = now
                    out.update(turn=1, batched=False, delay=width)
                out["cap_hit"] = False
            elif target == "attach":
                limit = float(entry.get("max_delay", attach_max_delay))
                self._attached.setdefault(session, []).append((record_id, now, limit))
                out.update(pending=True, max_delay=limit)
            elif target == "receipt":
                out.update(turn=0, batched=False, delay=0.0, cap_hit=False)
            else:
                out.update(turn=1, batched=False, delay=0.0, cap_hit=False)
            bo = entry.get("backoff")
            if bo and target in ("immediate", "window"):
                last, n = self._backoff.get((session, key), (None, 0))
                interval = min(bo["base"] * (bo["factor"] ** n), bo["max"])
                if last is not None and now - last < interval:
                    out.update(turn=0, suppressed=True,
                               delay=round(interval - (now - last), 3))
                    out["cap_hit"] = interval >= bo["max"]
                    self._backoff[(session, key)] = (last, n)
                else:
                    if last is not None and now - last > 2 * bo["max"]:
                        n = 0
                    self._backoff[(session, key)] = (now, n + 1 if last is not None else 0)
                out["interval"] = interval
        return out

    def settle(self, session: str, now: float, own_turn: bool,
               exclude: str = "") -> List[dict]:
        """Close the attach estimates waiting on ``session``: a delivery that
        starts a turn of its own carries them (attached), and one that waited
        past its limit would have gone alone (cap hit). ``exclude`` is the
        delivery being recorded: its own attach estimate waits for the next."""
        if not own_turn:
            return []
        with self._lock:
            waiting = self._attached.pop(session, [])
            kept = [w for w in waiting if w[0] == exclude]
            if kept:
                self._attached[session] = kept
            waiting = [w for w in waiting if w[0] != exclude]
        out = []
        for ref, arrived, limit in waiting:
            age = now - arrived
            if age <= limit:
                out.append({"ref": ref, "turn": 0, "batched": True,
                            "delay": round(age, 3), "cap_hit": False})
            else:
                out.append({"ref": ref, "turn": 1, "batched": False,
                            "delay": limit, "cap_hit": True})
        return out


ESTIMATOR = Estimator()


# --------------------------------------------------------------------------- #
# the delivery log
# --------------------------------------------------------------------------- #
_log_lock = threading.Lock()
_log_dir_override: Optional[Path] = None


def _dir() -> Path:
    if _log_dir_override is not None:
        return _log_dir_override
    from . import paths

    return paths.daemon_dir()


def log_path() -> Path:
    return _dir() / LOG_NAME


def history_path() -> Path:
    return _dir() / HISTORY_NAME


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")


def _append(path: Path, row: dict, rotate: bool = False) -> None:
    line = json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
    with _log_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        if rotate:
            with contextlib.suppress(OSError):
                if path.stat().st_size > LOG_MAX_BYTES:
                    os.replace(path, path.with_name(path.name + ".1"))
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line)


def record(session: str, res: Resolution, *, text: Any, started: float,
           wake: str = "", now: Optional[float] = None,
           attached: Optional[Sequence[Any]] = None) -> Optional[dict]:
    """Write one delivered block to the log (and the observe estimates it
    settles). ``attached`` are the held notices (:mod:`.notice_attach`) this
    block carried: each gets an ``attached`` row naming the block it rode
    on, so the Stats page counts them apart from the turns. Never raises: a
    full disk must not fail a delivery."""
    try:
        now = time.time() if now is None else now
        ctx = _CONTEXT.get() or {}
        rid = "d-" + uuid.uuid4().hex[:12]
        since = ctx.get("since")
        begin = min(float(since), started) if since else started
        messages = int(ctx.get("messages") or 1)
        observed = [ESTIMATOR.estimate(session, key, entry, now, rid, res.attach_max_delay)
                    for key, entry in res.observe]
        # A block estimated as attach would not have started a turn itself.
        own_turn = not observed or any(
            o.get("turn", 1) for o in observed if not o.get("pending"))
        settled = ESTIMATOR.settle(session, now, own_turn, exclude=rid)
        row = {
            "v": 1, "type": "delivery", "id": rid, "at": _iso(now), "t": round(now, 3),
            "session": session, "source": res.source, "kind": res.kind,
            "wake": wake, "strategy": res.strategy, "applied": res.applied,
            "fallback": res.fallback, "forced": res.forced,
            "messages": messages, "batched": messages,
            "chars": len(text) if isinstance(text, str) else None,
            "delay": round(max(0.0, now - begin), 3),
            "cap_hit": bool(ctx.get("cap_hit")),
            "observe": observed or None,
        }
        if ctx.get("types"):
            row["types"] = sorted({str(t) for t in ctx["types"]})
        if res.released_by:
            row["released_by"] = res.released_by
        if attached:
            row["attached"] = len(attached)
        if res.applied == "window":
            row["window_secs"] = res.window_secs
            row["window_wait"] = round(max(0.0, float(ctx.get("window_wait") or 0.0)), 3)
            row["release"] = str(ctx.get("release") or "window")
        path = log_path()
        _append(path, row, rotate=True)
        for item in settled:
            _append(path, {"v": 1, "type": "observe-settle", "at": _iso(now),
                           "t": round(now, 3), "session": session, **item})
        cap = bool(ctx.get("cap_hit"))
        for held in attached or ():
            _append(path, {
                "v": 1, "type": "attached", "id": "a-" + uuid.uuid4().hex[:12],
                "at": _iso(now), "t": round(now, 3), "session": session,
                "kind": getattr(held, "kind", "?"), "carrier": rid,
                "carrier_kind": res.kind,
                "delay": round(max(0.0, now - float(getattr(held, "at", now))), 3),
                "cap_hit": cap,
            })
        return row
    except Exception:  # noqa: BLE001 - the record is never worth a delivery
        log.exception("delivery log write for %r failed", session)
        return None


def record_receipt(session: str, *, mesh: str, recipient: str, messages: int,
                   senders: Sequence[str] = (), waited: float = 0.0,
                   now: Optional[float] = None) -> Optional[dict]:
    """Write one block of acknowledgements the daemon took on record instead
    of typing into ``session``'s terminal (``receipt`` on type ``ack``). Its
    own row type, so the delivery counts stay "blocks typed in" and the
    untyped acks can be counted beside them. Never raises."""
    try:
        now = time.time() if now is None else now
        row = {
            "v": 1, "type": "receipt", "id": "r-" + uuid.uuid4().hex[:12],
            "at": _iso(now), "t": round(now, 3), "session": session,
            "source": "mesh", "kind": "mesh:ack", "strategy": "receipt",
            "applied": "receipt", "mesh": mesh, "recipient": recipient,
            "messages": int(messages), "from": sorted({str(s) for s in senders if s}),
            "delay": round(max(0.0, float(waited)), 3),
        }
        _append(log_path(), row, rotate=True)
        return row
    except Exception:  # noqa: BLE001 - the record is never worth a delivery
        log.exception("receipt log write for %r failed", session)
        return None


def read_log(since: float = 0.0, path: Optional[Path] = None) -> List[dict]:
    path = path or log_path()
    rows: List[dict] = []
    for candidate in (path.with_name(path.name + ".1"), path):
        try:
            with open(candidate, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and float(row.get("t") or 0) >= since:
                        rows.append(row)
        except OSError:
            continue
    return rows


# --------------------------------------------------------------------------- #
# change history and revert
# --------------------------------------------------------------------------- #
def record_change(scope: str, before: Any, after: Any, *, by: str = "",
                  now: Optional[float] = None) -> Optional[dict]:
    """One configuration change. ``scope`` is ``mesh:<name>`` or
    ``notice_delivery``. A change that changes nothing is not recorded."""
    if before == after:
        return None
    now = time.time() if now is None else now
    row = {"v": 1, "at": _iso(now), "t": round(now, 3), "scope": scope,
           "by": by or os.environ.get("CLAUNCH_SESSION", "") or "user",
           "before": before, "after": after}
    try:
        _append(history_path(), row)
    except OSError:
        log.exception("delivery config history write failed")
        return None
    return row


def history(scope: Optional[str] = None, path: Optional[Path] = None) -> List[dict]:
    path = path or history_path()
    out: List[dict] = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and (scope is None or row.get("scope") == scope):
                    out.append(row)
    except OSError:
        pass
    return out


def previous_value(scope: str) -> Tuple[bool, Any]:
    """``(found, value)``: the value the last change of ``scope`` replaced."""
    rows = history(scope)
    if not rows:
        return False, None
    return True, copy.deepcopy(rows[-1].get("before"))


class NoticeConflict(StrategyError):
    """The ``notice_delivery`` block in the file is not the one the caller
    read: someone else (``claunch daemon notice-delivery``, another browser)
    changed it in between. Carries the block as it is now."""

    def __init__(self, current: dict):
        super().__init__("notice_delivery changed since it was read; read it again")
        self.current = current


def save_notice_delivery(change: Callable[[dict], Any], *, expect: Any = None,
                         by: str = "") -> Tuple[dict, dict, List[str]]:
    """The one write path of ``daemon.notice_delivery``, used by ``claunch
    daemon notice-delivery`` and ``PUT /api/notice-delivery`` alike
    (claunch-2ybw3.11).

    ``change(before)`` gets the normalized block as the file holds it at
    write time and returns the new block (raw; it is normalized here, and a
    :class:`StrategyError` aborts the write). With ``expect`` (the normalized
    block the caller showed its user), a file whose block differs raises
    :class:`NoticeConflict` and writes nothing -- a screen opened before a
    CLI edit cannot put back the old value over it. The read, the check and
    the write are one ``store.update``. A block equal to the default is
    removed from the file. Returns ``(before, after, warnings)``."""
    from .. import store

    seen: Dict[str, Any] = {}

    def _mutate(doc: dict) -> None:
        block = doc.get("daemon")
        block = block if isinstance(block, dict) else {}
        try:
            before = normalize_notice_delivery(block.get("notice_delivery"))
        except StrategyError:
            # An unreadable block is what notice_config() delivers as: the
            # default. Replacing it is how it gets fixed.
            before = default_notice_delivery()
        if expect is not None and normalize_notice_delivery(expect) != before:
            raise NoticeConflict(before)
        warnings: List[str] = []
        after = normalize_notice_delivery(change(copy.deepcopy(before)), warnings)
        seen.update(before=before, after=after, warnings=warnings)
        if after == before:
            return
        if not isinstance(doc.get("daemon"), dict):
            doc["daemon"] = {}
        if after == default_notice_delivery():
            doc["daemon"].pop("notice_delivery", None)
            if not doc["daemon"]:
                doc.pop("daemon", None)
        else:
            doc["daemon"]["notice_delivery"] = after

    store.update(_mutate)
    record_change("notice_delivery", seen["before"], seen["after"], by=by)
    reset_cache()
    return seen["before"], seen["after"], seen["warnings"]


def notice_kinds_view() -> List[dict]:
    """The kinds a ``notice_delivery.kinds`` entry may name, with what each
    one carries out today: ``applied`` are the modes the delivery path
    performs for it (any other mode is recorded and delivered immediately),
    ``backoff`` whether its ``backoff`` field is read, ``forced`` whether it
    may only be immediate."""
    rows = [{"kind": "default", "header": "", "module": "",
             "forced": False, "backoff": False,
             "applied": sorted(_notice_applied_default(()), key=_RANK.get)}]
    for prefix, kind, module in NOTICE_KINDS:
        rows.append({"kind": kind, "header": prefix, "module": module,
                     "forced": kind in FORCED_NOTICE_KINDS,
                     "backoff": kind in APPLIED_BACKOFF_KINDS,
                     "applied": sorted(notice_applied(kind), key=_RANK.get)})
    return rows


def mesh_history_view(policy: dict) -> dict:
    """The parts of a mesh policy the history records: the two delivery
    blocks (the nudge sections have their own controls and no revert)."""
    return {"delivery": copy.deepcopy(policy.get("delivery")),
            "reply": copy.deepcopy(policy.get("reply"))}


# --------------------------------------------------------------------------- #
# presets (claunch-trh9f.6)
# --------------------------------------------------------------------------- #
#: The repeat spacing of the eco preset, in seconds: 600, 1200, 2400, then
#: 3000 from there on. The cap stays under :data:`CACHE_TTL_SECS`, so the
#: request after the longest wait still reads the prompt cache (a cap at
#: 3600 draws the normalizer's cache warning). The one definition of these
#: numbers: other code that wants the eco spacing (claunch-trh9f.5) reads it
#: from here. User decision d-eco, 2026-11-26.
ECO_BACKOFF: Dict[str, float] = {"base": 600.0, "factor": 2.0, "max": 3000.0}
#: The fyi batching window of the eco preset (user decision d-eco).
ECO_FYI_WINDOW_SECS = 300.0
#: The preset names, in the order the screens show them. ``performance`` is
#: the default.
PRESET_NAMES: Tuple[str, ...] = ("performance", "eco")
#: What the match reports when the block equals no preset.
PRESET_CUSTOM = "custom"
#: Per preset, the mesh ``delivery.strategies`` table. Applying a preset
#: replaces the whole table (and turns the block on with no ``by_role``
#: override); ``attach_max_delay`` is left as it is.
MESH_PRESETS: Dict[str, Dict[str, dict]] = {
    # Every type at once; an ack is recorded instead of typed in.
    "performance": {"default": {"mode": "immediate"}, "ack": {"mode": "receipt"}},
    "eco": {
        "default": {"mode": "immediate"},
        "fyi": {"mode": "window", "window_secs": ECO_FYI_WINDOW_SECS},
        "ack": {"mode": "receipt"},
    },
}
#: Per preset, the ``notice_delivery.kinds`` table, applied the same way.
#: ``session_resume`` stays immediate under eco too (user decision d-eco).
NOTICE_PRESETS: Dict[str, Dict[str, dict]] = {
    "performance": {"default": {"mode": "immediate"}},
    "eco": {
        "default": {"mode": "immediate"},
        "cflow_watch": {"mode": "attach"},
        "cflow2_renudge": {"mode": "immediate", "backoff": dict(ECO_BACKOFF)},
        "session_reminder": {"mode": "immediate", "backoff": dict(ECO_BACKOFF)},
    },
}
#: The mesh message types a preset match compares (the types the dashboard's
#: strategies editor lists). A table key outside them is compared too.
MESH_PRESET_TYPES: Tuple[str, ...] = ("say", "ask", "decide", "fyi", "ack", "ping", "nudge")


def _check_preset(name: str) -> str:
    key = str(name or "").strip().lower()
    if key not in PRESET_NAMES:
        raise StrategyError(f"unknown preset {name!r} ({', '.join(PRESET_NAMES)})")
    return key


def _effective(table: dict, key: str) -> dict:
    entry = table.get(key) or table.get("default") or {"mode": "immediate"}
    return entry if isinstance(entry, dict) else {"mode": str(entry)}


def _table_keys(*tables: dict) -> List[str]:
    keys = {"default"}
    for table in tables:
        keys.update(table)
    return sorted(keys)


def _same_table(a: dict, b: dict, keys: Iterable[str]) -> bool:
    return all(_effective(a, k) == _effective(b, k) for k in keys)


def preset_mesh_delivery(name: str, block: Any = None) -> dict:
    """The mesh ``delivery`` block after applying preset ``name`` to
    ``block``: the preset's strategies table, ``enabled`` on, no ``by_role``
    override, ``attach_max_delay`` kept. Normalized."""
    key = _check_preset(name)
    base = normalize_mesh_delivery(block if isinstance(block, dict) else {})
    base["enabled"] = True
    base["by_role"] = {}
    base["strategies"] = copy.deepcopy(MESH_PRESETS[key])
    return normalize_mesh_delivery(base)


def preset_notice_delivery(name: str, block: Any = None) -> dict:
    """The ``notice_delivery`` block after applying preset ``name``: the
    preset's kinds table, ``enabled`` on, ``attach_max_delay`` kept."""
    key = _check_preset(name)
    base = normalize_notice_delivery(block)
    base["enabled"] = True
    base["kinds"] = copy.deepcopy(NOTICE_PRESETS[key])
    return normalize_notice_delivery(base)


def mesh_preset_of(block: Any) -> str:
    """The preset a mesh ``delivery`` block carries out, compared per message
    type by the entry each type resolves to (a type without a row of its own
    resolves to ``default``), or :data:`PRESET_CUSTOM`. A block that is off,
    has a ``by_role`` override or does not parse is custom."""
    try:
        block = normalize_mesh_delivery(block if isinstance(block, dict) else {})
    except StrategyError:
        return PRESET_CUSTOM
    if not block["enabled"] or block["by_role"]:
        return PRESET_CUSTOM
    table = block["strategies"]
    for name in PRESET_NAMES:
        preset = normalize_mesh_delivery({"strategies": MESH_PRESETS[name]})["strategies"]
        if _same_table(table, preset, _table_keys(table, preset, dict.fromkeys(MESH_PRESET_TYPES))):
            return name
    return PRESET_CUSTOM


def notice_preset_of(block: Any) -> str:
    """The preset a ``notice_delivery`` block carries out, compared per
    notice kind, or :data:`PRESET_CUSTOM` (also when it is off)."""
    try:
        block = normalize_notice_delivery(block)
    except StrategyError:
        return PRESET_CUSTOM
    if not block["enabled"]:
        return PRESET_CUSTOM
    table = block["kinds"]
    for name in PRESET_NAMES:
        preset = normalize_notice_delivery({"kinds": NOTICE_PRESETS[name]})["kinds"]
        if _same_table(table, preset, _table_keys(table, preset, dict.fromkeys(NOTICE_KIND_NAMES))):
            return name
    return PRESET_CUSTOM


def preset_changes(before: dict, after: dict, table_key: str) -> List[dict]:
    """What applying a preset changes, for the confirmation a screen shows
    first: ``[{key, before, after}]`` per kind/type whose resolved entry
    differs (``before``/``after`` are entries), plus ``enabled`` and
    ``by_role`` rows when those change. ``table_key`` is ``strategies`` or
    ``kinds``."""
    rows: List[dict] = []
    if bool(before.get("enabled", True)) != bool(after.get("enabled", True)):
        rows.append({"key": "enabled", "before": bool(before.get("enabled", True)),
                     "after": bool(after.get("enabled", True))})
    if (before.get("by_role") or {}) != (after.get("by_role") or {}):
        rows.append({"key": "by_role", "before": before.get("by_role") or {},
                     "after": after.get("by_role") or {}})
    a = before.get(table_key) or {}
    b = after.get(table_key) or {}
    known = MESH_PRESET_TYPES if table_key == "strategies" else tuple(NOTICE_KIND_NAMES)
    for key in _table_keys(a, b, dict.fromkeys(known)):
        old, new = _effective(a, key), _effective(b, key)
        if old != new:
            rows.append({"key": key, "before": old, "after": new})
    return rows


def presets_view(scope: str) -> dict:
    """The preset tables for a screen: ``{name: table}`` of ``mesh`` or
    ``notice``."""
    source = MESH_PRESETS if scope == "mesh" else NOTICE_PRESETS
    return {name: copy.deepcopy(source[name]) for name in PRESET_NAMES}


def apply_notice_preset(name: str, *, dry_run: bool = False, expect: Any = None,
                        by: str = "") -> dict:
    """Apply preset ``name`` to ``daemon.notice_delivery`` through
    :func:`save_notice_delivery` (so it is recorded in the history and
    ``--revert`` puts the previous block back), or with ``dry_run`` only
    say what it would change. Returns ``{preset, before, after, changes,
    warnings, dry_run}``."""
    key = _check_preset(name)
    if dry_run:
        from .. import store

        raw = store.daemon_config().get("notice_delivery")
        try:
            before = normalize_notice_delivery(raw)
        except StrategyError:
            before = default_notice_delivery()
        after = preset_notice_delivery(key, before)
        warnings: List[str] = []
        normalize_notice_delivery(after, warnings)
    else:
        before, after, warnings = save_notice_delivery(
            lambda b: preset_notice_delivery(key, b), expect=expect, by=by)
    return {"preset": key, "before": before, "after": after,
            "changes": preset_changes(before, after, "kinds"),
            "warnings": warnings, "dry_run": bool(dry_run)}


# --------------------------------------------------------------------------- #
# statistics
# --------------------------------------------------------------------------- #
def _quantile(values: Sequence[float], q: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    pos = (len(ordered) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo), 3)


def _row() -> dict:
    return {"deliveries": 0, "turns": 0, "messages": 0, "fallback": 0,
            "cap_hits": 0, "_delays": [], "_tokens": [], "sessions": set()}


def _finish(row: dict) -> dict:
    delays = row.pop("_delays")
    tokens = row.pop("_tokens")
    row["sessions"] = len(row["sessions"])
    row["delay_median"] = _quantile(delays, 0.5)
    row["delay_p90"] = _quantile(delays, 0.9)
    row["tokens_measured"] = len(tokens)
    row["tokens_per_turn"] = round(sum(tokens) / len(tokens)) if tokens else None
    return row


def overview(since: float, *, until: Optional[float] = None,
             turn_tokens: Optional[Dict[str, List[Tuple[float, int]]]] = None,
             rows: Optional[List[dict]] = None, now: Optional[float] = None) -> dict:
    """The Stats page's delivery section over ``[since, until]``.

    ``strategies``: per configured strategy, the deliveries, the turns they
    started (each delivered block is one turn today), the messages they held,
    the fallback count, delay median and p90, and tokens per turn where a
    transcript could be matched (``turn_tokens``: session -> [(turn start
    epoch, tokens)]). ``kinds``: the same per kind, so ``unclassified:*``
    deliveries can be counted. ``observed``: per (kind, estimated strategy),
    the deliveries, the turns the strategy would have left, delay median/p90
    and cap hits; attach estimates still waiting are ``pending``.
    ``receipts``: the ack blocks recorded instead of typed in (``blocks``),
    the acks they held (``messages``) and the sessions they were for -- each
    block is a turn the receipt strategy did not start."""
    now = time.time() if now is None else now
    until = now if until is None else until
    rows = read_log(since) if rows is None else rows
    deliveries = [r for r in rows if r.get("type") == "delivery"
                  and since <= float(r.get("t") or 0) <= until]
    settles = {r.get("ref"): r for r in rows if r.get("type") == "observe-settle"}
    by_strategy: Dict[str, dict] = {}
    by_kind: Dict[str, dict] = {}
    observed: Dict[Tuple[str, str], dict] = {}
    turn_tokens = turn_tokens or {}
    for r in deliveries:
        tokens = _match_tokens(turn_tokens.get(r.get("session") or ""), float(r["t"]))
        for table, key in ((by_strategy, r.get("strategy") or "immediate"),
                           (by_kind, r.get("kind") or "?")):
            row = table.setdefault(key, _row())
            row["deliveries"] += 1
            row["turns"] += 1
            row["messages"] += int(r.get("messages") or 1)
            row["fallback"] += bool(r.get("fallback"))
            row["cap_hits"] += bool(r.get("cap_hit"))
            row["_delays"].append(float(r.get("delay") or 0.0))
            row["sessions"].add(r.get("session"))
            if tokens is not None:
                row["_tokens"].append(tokens)
        for est in r.get("observe") or []:
            key = (est.get("key") or r.get("kind") or "?", est.get("as") or "?")
            row = observed.setdefault(key, {**_row(), "pending": 0, "suppressed": 0})
            row["deliveries"] += 1
            row["messages"] += int(r.get("messages") or 1)
            row["sessions"].add(r.get("session"))
            if est.get("pending"):
                done = settles.get(r.get("id"))
                if done is None:
                    limit = float(est.get("max_delay") or DEFAULT_ATTACH_MAX_DELAY)
                    if now - float(r["t"]) <= limit:
                        row["pending"] += 1
                        continue
                    done = {"turn": 1, "delay": limit, "cap_hit": True}
                est = {**est, **done}
            row["turns"] += int(est.get("turn", 1))
            row["cap_hits"] += bool(est.get("cap_hit"))
            row["suppressed"] += bool(est.get("suppressed"))
            row["_delays"].append(float(est.get("delay") or 0.0))
            if tokens is not None and est.get("turn", 1):
                row["_tokens"].append(tokens)
    observed_rows = []
    for (kind, target), row in sorted(observed.items()):
        out = _finish(row)
        out.update(kind=kind, strategy=target,
                   turns_saved=out["deliveries"] - out["turns"] - out["pending"])
        observed_rows.append(out)
    receipts = [r for r in rows if r.get("type") == "receipt"
                and since <= float(r.get("t") or 0) <= until]
    attached_rows = [r for r in rows if r.get("type") == "attached"
                     and since <= float(r.get("t") or 0) <= until]
    attached_by_kind: Dict[str, dict] = {}
    for r in attached_rows:
        row = attached_by_kind.setdefault(
            r.get("kind") or "?", {"notices": 0, "carried": 0, "cap_hits": 0,
                                   "_delays": [], "sessions": set()})
        row["notices"] += 1
        row["cap_hits"] += bool(r.get("cap_hit"))
        row["carried"] += not r.get("cap_hit")
        row["_delays"].append(float(r.get("delay") or 0.0))
        row["sessions"].add(r.get("session"))
    for row in attached_by_kind.values():
        delays = row.pop("_delays")
        row["sessions"] = len(row["sessions"])
        row["delay_median"] = _quantile(delays, 0.5)
        row["delay_p90"] = _quantile(delays, 0.9)
    return {
        "since": _iso(since), "until": _iso(until),
        "deliveries": len(deliveries),
        "receipts": {
            "blocks": len(receipts),
            "messages": sum(int(r.get("messages") or 0) for r in receipts),
            "sessions": len({r.get("session") for r in receipts}),
        },
        # Held notices (attach): ``carried`` rode on another delivery and
        # started no turn of their own; ``cap_hits`` waited out max_delay and
        # went in as a block of their own (that block is a delivery row too).
        "attached": {
            "notices": len(attached_rows),
            "carried": sum(1 for r in attached_rows if not r.get("cap_hit")),
            "cap_hits": sum(1 for r in attached_rows if r.get("cap_hit")),
            "kinds": {k: v for k, v in sorted(attached_by_kind.items())},
        },
        "strategies": {k: _finish(v) for k, v in sorted(by_strategy.items())},
        "kinds": {k: _finish(v) for k, v in sorted(by_kind.items())},
        "observed": observed_rows,
        "unclassified": sum(1 for r in deliveries
                            if str(r.get("kind") or "").startswith("unclassified:")),
    }


#: How long after a delivery a transcript's turn may start and still be the
#: turn that delivery opened (the harness writes the user entry after the
#: paste lands; a delivery queued into a running turn has no turn of its own).
TURN_MATCH_SECS = 30.0


def _match_tokens(turns: Optional[List[Tuple[float, int]]], at: float) -> Optional[int]:
    if not turns:
        return None
    best = None
    for start, tokens in turns:
        if at - 2.0 <= start <= at + TURN_MATCH_SECS:
            if best is None or abs(start - at) < abs(best[0] - at):
                best = (start, tokens)
    return best[1] if best else None
