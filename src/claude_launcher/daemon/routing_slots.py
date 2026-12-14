"""Routing slots: where a workflow spawns a session, and which profile it gets.

A workflow declares its *slots* in its definition (``routing_slots:``, parsed
by :func:`claude_launcher.cflow2.frontend._routing_slots`): improv-worker-v2's
delegated child (``delegate``) and reviewer (``reviewer``), improv-leader-v2's
sweep watcher (``sweep-watch``). A slot's id is ``<workflow>/<slot>``.

The settings page picks, per slot, one of three modes (claunch-cvife.1):

- ``profile`` -- one fixed ``(profile, model, harness)``;
- ``session`` -- the spawning session's own profile, with only the model
  role fixed (``{mode: session, model: large}``): the same shape a workflow
  declares as ``default: {model: large}`` (claunch-diyqv), now settable. No
  profile is named, so the word is checked against
  :data:`provider_spec.MODEL_ROLES` and resolved against the child's own
  profile at spawn (:func:`claude_launcher.spawn._resolve_model_preset`);
- ``tier``    -- the slot's own entry list plus a strategy;
- ``inherit`` -- a global model tier (:mod:`.model_tiers`) by id: the entries
  are the tier's, read at every resolution (editing the tier applies at once),
  and the slot keeps only its strategy and its rotation cursor.

Strategies (:data:`STRATEGIES`): ``manual`` (the active entry: the slot's own
``active`` in tier mode, the global tier's ``active`` pointer in inherit
mode), ``rotation`` (the next usable entry after a stored cursor) and
``random`` (any usable entry). Every strategy first drops the entries that
cannot be used (:func:`unusable`): an entry that does not launch
(:func:`.model_tiers._check_entry` -- unknown profile, denied harness, model
the harness has no route for), or one whose profile's quota reader has a
cached reading with a spent window (:func:`claude_launcher.profile_usage.peek`
-- the cache only, a resolution never calls the provider). An entry whose
quota cannot be read is usable. ``manual`` does not move on: when the active
entry is unusable the resolution fails, because a person pinned that entry.
When no entry is left the resolution fails and says why each was dropped.

Precedence for one spawn: the run's start input (:func:`parse_selection`:
``tier:<id>`` or ``PROFILE[:HARNESS][@MODEL]``) -> the slot's setting -> the
slot's declared default (``session``: the spawning session's own profile,
nothing passed; a fixed ``{profile, model, harness}`` such as
improv-worker-v2's ``delegate`` default ``ds4``/``small``; or ``{model}``
without a profile -- the spawning session's own profile with a fixed model
tier, improv-worker-v2's ``reviewer`` default ``large``, claunch-diyqv).

The daemon's former ``delegate_profile`` / ``delegate_model`` keys (the
"Delegated child session" card, removed by claunch-cvife.1) are moved once
into the ``improv-worker-v2/delegate`` slot's profile setting by
:func:`migrate_delegate_setting`; the old keys are deleted.

Storage is the top-level ``routing_slots:`` block of ``.claunch.yaml``::

    routing_slots:
      version: 1
      slots:
        improv-worker-v2/delegate: {mode: profile, profile: ds4, model: small}
        improv-worker-v2/reviewer:
          mode: tier
          strategy: rotation
          entries: [{profile: work}, {profile: work, harness: codex}]
          active: 0
        improv-leader-v2/sweep-watch: {mode: inherit, tier: economy, strategy: random}
      cursors:
        improv-worker-v2/reviewer: 1
"""

from __future__ import annotations

import random as _random
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from .. import store
from . import model_tiers

VERSION = 1

MODE_PROFILE = "profile"
MODE_SESSION = "session"
MODE_TIER = "tier"
MODE_INHERIT = "inherit"
MODES = (MODE_PROFILE, MODE_SESSION, MODE_TIER, MODE_INHERIT)

STRATEGIES = ("manual", "rotation", "random")

#: A slot id: ``<workflow>/<slot>``.
SLOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[a-z][a-z0-9-]{0,31}$")

#: The prefix a run input uses to name a global tier.
TIER_PREFIX = "tier:"

#: Where a resolution's answer came from.
SOURCE_INPUT = "input"
SOURCE_SETTING = "setting"
SOURCE_DEFAULT = "default"

#: The declared default that passes no profile (``frontend.ROUTING_SLOT_SESSION``).
DEFAULT_SESSION = "session"

#: The slot the daemon's former ``delegate_profile``/``delegate_model`` keys
#: are moved into, and those keys.
DELEGATE_SLOT = "improv-worker-v2/delegate"
LEGACY_DELEGATE_KEYS = ("delegate_profile", "delegate_model")


class SlotError(Exception):
    """A ``routing_slots:`` setting or a run input does not validate."""


# --------------------------------------------------------------------------- #
# declarations (read off the installed workflows)
# --------------------------------------------------------------------------- #

def declared(cwd: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """``{slot_id: declaration}`` for every slot an installed workflow declares.

    A declaration is the frontend's normalized entry plus ``workflow`` and
    ``slot``. A workflow that does not compile is skipped (the cflow listing
    reports it); a file that never mentions ``routing_slots`` is not compiled.
    """
    from ..cflow2 import layers

    out: Dict[str, Dict[str, Any]] = {}
    for name, hits in sorted(layers._candidates(cwd).items()):
        path = hits[0][1]
        try:
            if "routing_slots" not in path.read_text(encoding="utf-8"):
                continue
            chart = layers.load(name, cwd)
        except Exception:  # noqa: BLE001 - one broken workflow must not hide the rest
            continue
        for slot, decl in ((chart.meta or {}).get("routing_slots") or {}).items():
            out[f"{name}/{slot}"] = {**decl, "workflow": name, "slot": slot}
    return out


def declaration(slot_id: str, cwd: Optional[str] = None) -> Optional[Dict[str, Any]]:
    return declared(cwd).get(slot_id)


# --------------------------------------------------------------------------- #
# run input: ``tier:<id>`` or ``PROFILE[:HARNESS][@MODEL]``
# --------------------------------------------------------------------------- #

def parse_selection(value: object) -> Optional[Dict[str, str]]:
    """A run input's value as ``{"tier": id}`` or ``{"profile", "harness",
    "model"}``; ``None`` for an empty value. :class:`SlotError` on a value
    that has no shape (an empty tier id, an empty profile)."""
    text = str(value or "").strip()
    if not text:
        return None
    if text.startswith(TIER_PREFIX):
        tier = text[len(TIER_PREFIX):].strip()
        if not model_tiers.TIER_ID_RE.match(tier):
            raise SlotError(f"{text!r}: 'tier:' must be followed by a tier id")
        return {"tier": tier}
    selector, _, model = text.partition("@")
    profile, _, harness = selector.partition(":")
    profile, harness, model = profile.strip(), harness.strip(), model.strip()
    if not profile:
        raise SlotError(f"{text!r}: name a profile (PROFILE[:HARNESS][@MODEL]) "
                        f"or a tier (tier:<id>)")
    return {"profile": profile, "harness": harness, "model": model}


def selection_error(value: object, doc: Optional[dict] = None) -> Optional[str]:
    """Why a run input's value cannot route, or ``None`` (empty is fine)."""
    doc = store.load() if doc is None else doc
    try:
        sel = parse_selection(value)
    except SlotError as exc:
        return str(exc)
    if sel is None:
        return None
    if "tier" in sel:
        if sel["tier"] not in model_tiers.tier_ids(doc):
            known = ", ".join(model_tiers.tier_ids(doc)) or "none"
            return f"tier {sel['tier']!r} does not exist (tiers: {known})"
        return None
    try:
        model_tiers._check_entry(_entry_dict(sel), str(value), doc)
    except model_tiers.TierError as exc:
        return str(exc)
    return None


def choices(doc: Optional[dict] = None) -> List[str]:
    """What a run input's combobox offers: ``tier:<id>`` per tier, then
    every profile name (a ``:HARNESS`` / ``@MODEL`` suffix is typed)."""
    from .. import profile as profile_mod

    doc = store.load() if doc is None else doc
    tiers = [TIER_PREFIX + t for t in model_tiers.tier_ids(doc)]
    try:
        profiles = sorted(p.name for p in profile_mod.list_all())
    except Exception:  # noqa: BLE001 - an unreadable profile dir offers tiers only
        profiles = []
    return tiers + profiles


def _entry_dict(sel: Dict[str, str]) -> Dict[str, str]:
    return {k: v for k, v in (("profile", sel.get("profile", "")),
                              ("model", sel.get("model", "")),
                              ("harness", sel.get("harness", ""))) if v}


# --------------------------------------------------------------------------- #
# settings: clean, validate, store
# --------------------------------------------------------------------------- #

def _clean_slot(raw: object) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    mode = str(raw.get("mode") or "").strip()
    if mode not in MODES:
        return None
    strategy = str(raw.get("strategy") or "manual").strip()
    if strategy not in STRATEGIES:
        strategy = "manual"
    if mode == MODE_PROFILE:
        entry = model_tiers._clean_entry(raw)
        if entry is None:
            return None
        return {"mode": mode, **entry.as_dict()}
    if mode == MODE_INHERIT:
        tier = str(raw.get("tier") or "").strip()
        if not model_tiers.TIER_ID_RE.match(tier):
            return None
        return {"mode": mode, "tier": tier, "strategy": strategy}
    if mode == MODE_SESSION:
        # Kept exactly as stored, unvalidated against the role list: a value
        # that is no role -- or no value at all (a hand-edited file, a word
        # the list lost) -- must not vanish on read. Dropping it here would
        # make ``resolve`` never see the broken setting and quietly answer
        # the declared default; kept, ``resolve`` fails and says why
        # (claunch-zys4q, claunch-zys4q review).
        return {"mode": mode, "model": str(raw.get("model") or "").strip()}
    entries = [e.as_dict() for e in (model_tiers._clean_entry(x) for x in raw.get("entries") or []) if e]
    try:
        active = int(raw.get("active") or 0)
    except (TypeError, ValueError):
        active = 0
    if not 0 <= active < max(1, len(entries)):
        active = 0
    return {"mode": mode, "entries": entries, "active": active, "strategy": strategy}


def _clean(raw: object) -> Dict[str, Any]:
    out: Dict[str, Any] = {"version": VERSION, "slots": {}, "cursors": {}}
    if not isinstance(raw, dict):
        return out
    slots = raw.get("slots")
    if isinstance(slots, dict):
        for slot_id, value in slots.items():
            slot_id = str(slot_id)
            if not SLOT_ID_RE.match(slot_id):
                continue
            clean = _clean_slot(value)
            if clean is not None:
                out["slots"][slot_id] = clean
    cursors = raw.get("cursors")
    if isinstance(cursors, dict):
        for key, value in cursors.items():
            try:
                out["cursors"][str(key)] = max(0, int(value))
            except (TypeError, ValueError):
                continue
    return out


def load(doc: Optional[dict] = None) -> Dict[str, Any]:
    doc = store.load() if doc is None else doc
    return _clean(doc.get("routing_slots"))


def _model_roles() -> Tuple[str, ...]:
    """The role words a session-mode model may be (read off the one table)."""
    from .. import provider_spec

    return tuple(provider_spec.MODEL_ROLES)


def _check_session_setting(raw: object, where: str) -> str:
    """The model role a ``session`` setting stores, or :class:`SlotError`.

    The mode keeps the spawning session's own profile and fixes only the
    model, so there is no profile to check the word against -- the one rule
    that can be applied here is that the word is a role
    (:data:`provider_spec.MODEL_ROLES`), which the child's harness resolves
    against that profile at spawn (``spawn._resolve_model_preset``). A
    ``profile`` or ``harness`` sent with the setting is refused rather than
    dropped: the mode means the opposite of naming a profile.
    """
    if not isinstance(raw, dict):
        raise SlotError(f"{where}: a session setting must be a mapping")
    for key in ("profile", "harness"):
        if str(raw.get(key) or "").strip():
            raise SlotError(f"{where}: session mode takes no {key!r} -- it keeps the "
                            f"spawning session's own profile; name the model only")
    model = str(raw.get("model") or "").strip()
    if not model:
        raise SlotError(f"{where}: session mode needs a model role")
    roles = _model_roles()
    if model not in roles:
        raise SlotError(f"{where}: model {model!r} is not a model role "
                        f"(choose from: {', '.join(roles)})")
    return model


def validate(slots: object, doc: Optional[dict] = None,
             *, tolerate: Optional[set] = None) -> Dict[str, Dict[str, Any]]:
    """``slots`` (``{slot_id: setting}``) as storable settings, or
    :class:`SlotError` naming the slot and the field.

    An entry must launch (the model tier rule); ``tolerate`` holds
    :func:`.model_tiers._entry_key` values already stored, let through
    unchanged so one stale entry does not refuse every other edit. An
    inherited tier must exist when the setting is saved.
    """
    doc = store.load() if doc is None else doc
    tolerate = tolerate or set()
    if not isinstance(slots, dict):
        raise SlotError("'slots' must be a mapping of slot id -> setting")
    tiers = set(model_tiers.tier_ids(doc))
    out: Dict[str, Dict[str, Any]] = {}

    def check(raw_entry: object, where: str) -> None:
        try:
            model_tiers._check_entry(raw_entry, where, doc)
        except model_tiers.TierError as exc:
            if model_tiers._entry_key(raw_entry) not in tolerate:
                raise SlotError(str(exc)) from None

    for slot_id, raw in slots.items():
        slot_id = str(slot_id)
        if not SLOT_ID_RE.match(slot_id):
            raise SlotError(f"slot id {slot_id!r} must be <workflow>/<slot>")
        if raw is None:
            continue  # cleared: the slot falls back to its default
        if not isinstance(raw, dict):
            raise SlotError(f"slot {slot_id!r}: the setting must be a mapping")
        mode = str(raw.get("mode") or "")
        if mode not in MODES:
            raise SlotError(f"slot {slot_id!r}: mode must be one of {', '.join(MODES)}")
        strategy = str(raw.get("strategy") or "manual")
        if mode in (MODE_TIER, MODE_INHERIT) and strategy not in STRATEGIES:
            raise SlotError(f"slot {slot_id!r}: strategy must be one of "
                            f"{', '.join(STRATEGIES)}")
        clean = _clean_slot(raw)
        if mode == MODE_PROFILE:
            if clean is None:
                raise SlotError(f"slot {slot_id!r}: profile mode needs a profile")
            check(clean, f"slot {slot_id!r}")
        elif mode == MODE_SESSION:
            _check_session_setting(raw, f"slot {slot_id!r}")
        elif mode == MODE_INHERIT:
            if clean is None:
                raise SlotError(f"slot {slot_id!r}: inherit mode needs a tier id")
            if clean["tier"] not in tiers:
                raise SlotError(f"slot {slot_id!r}: tier {clean['tier']!r} does not "
                                f"exist (tiers: {', '.join(sorted(tiers)) or 'none'})")
        else:
            if clean is None or not clean["entries"]:
                raise SlotError(f"slot {slot_id!r}: tier mode needs at least one entry")
            seen = set()
            for position, entry in enumerate(clean["entries"]):
                check(entry, f"slot {slot_id!r} entry {position + 1}")
                key = model_tiers._entry_key(entry)
                if key in seen:
                    raise SlotError(f"slot {slot_id!r} entry {position + 1}: duplicate entry")
                seen.add(key)
        out[slot_id] = clean
    return out


def save(slots: object) -> Dict[str, Any]:
    """Validate ``slots`` and replace the stored settings (cursors are kept,
    and dropped for slots that no longer have a setting)."""
    doc = store.load()
    current = load(doc)
    stored = set()
    for setting in current["slots"].values():
        if setting["mode"] in (MODE_SESSION, MODE_INHERIT):
            continue
        for raw in ([setting] if setting["mode"] == MODE_PROFILE else setting.get("entries") or []):
            key = model_tiers._entry_key(raw)
            if key is not None:
                stored.add(key)
    clean = validate(slots, doc, tolerate=stored)

    def _mutate(doc: dict) -> None:
        block = _clean(doc.get("routing_slots"))
        block["slots"] = clean
        block["cursors"] = {k: v for k, v in block["cursors"].items()
                            if k.split("|", 1)[0] in clean}
        doc["routing_slots"] = block

    store.update(_mutate)
    return load()


def rename_tiers(doc: dict, renames: Dict[str, str]) -> None:
    """Point inherited slots at a renamed tier (``{old: new}``), in place.

    Called by :func:`.model_tiers.save` inside the same store write as the
    rename, so the slot never names the old id in between.
    """
    if not renames:
        return
    block = _clean(doc.get("routing_slots"))
    changed = False
    for setting in block["slots"].values():
        new = renames.get(setting.get("tier") or "") if setting["mode"] == MODE_INHERIT else None
        if new:
            setting["tier"] = new
            changed = True
    cursors: Dict[str, int] = {}
    for key, value in block["cursors"].items():
        slot, sep, rest = key.partition("|")
        if sep and rest.startswith(TIER_PREFIX) and rest[len(TIER_PREFIX):] in renames:
            key = f"{slot}|{TIER_PREFIX}{renames[rest[len(TIER_PREFIX):]]}"
            changed = True
        cursors[key] = value
    block["cursors"] = cursors
    if changed:
        doc["routing_slots"] = block


def migrate_delegate_setting(doc: dict) -> bool:
    """Move the daemon's former ``delegate_profile``/``delegate_model`` into
    the :data:`DELEGATE_SLOT` profile setting, in place; ``True`` if it wrote.

    Once: the old keys are deleted in the same write. A slot that already has
    a setting keeps it (the slot is the newer word) and the keys are only
    deleted. A value is copied as it was, unvalidated: a profile that no
    longer exists is shown as the setting's error, not dropped silently.
    """
    daemon = doc.get("daemon")
    if not isinstance(daemon, dict) or not any(k in daemon for k in LEGACY_DELEGATE_KEYS):
        return False
    profile = str(daemon.pop("delegate_profile", "") or "").strip()
    model = str(daemon.pop("delegate_model", "") or "").strip()
    block = _clean(doc.get("routing_slots"))
    if (profile or model) and DELEGATE_SLOT not in block["slots"]:
        setting: Dict[str, Any] = {"mode": MODE_PROFILE, "profile": profile or "ds4"}
        if model:
            setting["model"] = model
        block["slots"][DELEGATE_SLOT] = setting
        doc["routing_slots"] = block
    return True


def migrate_once() -> bool:
    """:func:`migrate_delegate_setting` against the stored file, writing
    only when there is something to move (a read never writes otherwise)."""
    doc = store.load()
    daemon = doc.get("daemon")
    if not isinstance(daemon, dict) or not any(k in daemon for k in LEGACY_DELEGATE_KEYS):
        return False
    wrote = []

    def _mutate(doc: dict) -> None:
        wrote.append(migrate_delegate_setting(doc))

    store.update(_mutate)
    return any(wrote)


def references(doc: Optional[dict] = None) -> Dict[str, List[Dict[str, str]]]:
    """``{tier_id: [{kind: 'slot', ...}]}`` for every slot inheriting a tier --
    the rows :func:`.model_tiers.references` adds for the card's warning."""
    out: Dict[str, List[Dict[str, str]]] = {}
    for slot_id, setting in load(doc)["slots"].items():
        if setting["mode"] != MODE_INHERIT:
            continue
        out.setdefault(setting["tier"], []).append({
            "kind": "slot", "name": slot_id, "where": setting["strategy"],
            "label": slot_id,
        })
    return out


# --------------------------------------------------------------------------- #
# usability (the filter every strategy runs first)
# --------------------------------------------------------------------------- #

def _parse_time(value: object) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value) / (1000.0 if value > 1e12 else 1.0)
    try:
        text = str(value).strip().replace("Z", "+00:00")
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def spent_window(payload: Optional[dict], now: Optional[float] = None) -> str:
    """The name of a spent window in a cached usage payload, or ``""``.

    The spent rule is :func:`claude_launcher.usage._window_spent` (100% or
    more, a spent status word, nothing remaining). A window whose
    ``resets_at`` has already passed is not spent any more, whatever the
    cached reading said.
    """
    from .. import usage

    if not isinstance(payload, dict):
        return ""
    now = time.time() if now is None else now
    for raw in payload.get("windows") or []:
        if not isinstance(raw, dict):
            continue
        reset = _parse_time(raw.get("resets_at"))
        if reset is not None and reset <= now:
            continue
        try:
            window = usage.UsageWindow(
                name=str(raw.get("name") or ""),
                utilization=float(raw.get("utilization") or 0.0),
                resets_at=raw.get("resets_at"),
                status=raw.get("status"),
                remaining_dollars=raw.get("remaining_dollars"),
            )
        except (TypeError, ValueError):
            continue
        if usage._window_spent(window):
            return window.name or "window"
    return ""


def _default_peek(selector: str) -> Optional[dict]:
    from .. import profile_usage

    return profile_usage.peek(selector)


def unusable(entry: Dict[str, Any], doc: dict,
             peek: Optional[Callable[[str], Optional[dict]]] = None,
             now: Optional[float] = None) -> str:
    """Why ``entry`` cannot be routed to now, or ``""`` when it can."""
    try:
        profile, harness, _model = model_tiers._check_entry(entry, "entry", doc)
    except model_tiers.TierError as exc:
        return str(exc)
    peek = peek or _default_peek
    try:
        payload = peek(f"{profile}:{harness}")
    except Exception:  # noqa: BLE001 - an unreadable quota counts as usable
        payload = None
    window = spent_window(payload, now)
    if window:
        return f"quota spent: window {window!r} of {profile} (cached reading)"
    return ""


# --------------------------------------------------------------------------- #
# resolution
# --------------------------------------------------------------------------- #

def _answer(entry: Dict[str, Any]) -> Dict[str, str]:
    profile = str(entry.get("profile") or "")
    harness = str(entry.get("harness") or "")
    return {"profile": profile, "harness": harness, "model": str(entry.get("model") or ""),
            "selector": f"{profile}:{harness}" if harness else profile}


def _pick(entries: List[Dict[str, Any]], strategy: str, active: int, cursor: int,
          doc: dict, peek, rng, now) -> Tuple[Optional[int], List[Dict[str, Any]], Optional[int], str]:
    """``(index, skipped, new_cursor, error)`` for one entry list."""
    reasons = [unusable(e, doc, peek, now) for e in entries]
    skipped = [{"index": i, **_answer(e), "reason": r}
               for i, (e, r) in enumerate(zip(entries, reasons)) if r]
    usable = [i for i, r in enumerate(reasons) if not r]
    if not entries:
        return None, skipped, None, "the entry list is empty"
    if strategy == "manual":
        index = active if 0 <= active < len(entries) else 0
        if reasons[index]:
            return None, skipped, None, (f"manual: the active entry {index + 1} is "
                                         f"unusable ({reasons[index]})")
        return index, skipped, None, ""
    if not usable:
        return None, skipped, None, "no usable entry: " + "; ".join(
            f"entry {s['index'] + 1} {s['selector']}: {s['reason']}" for s in skipped)
    if strategy == "random":
        return rng.choice(usable), skipped, None, ""
    n = len(entries)
    start = cursor % n
    for step in range(n):
        index = (start + step) % n
        if index in usable:
            return index, skipped, (index + 1) % n, ""
    return None, skipped, None, "no usable entry"  # unreachable


def resolve(slot_id: str, selection: object = "", *,
            decl: Optional[Dict[str, Any]] = None,
            doc: Optional[dict] = None,
            commit: bool = True,
            peek: Optional[Callable[[str], Optional[dict]]] = None,
            rng: Optional[_random.Random] = None,
            now: Optional[float] = None) -> Dict[str, Any]:
    """The profile a spawn into ``slot_id`` gets now.

    ``selection`` is the run's start input (empty: the setting, then the
    default). ``decl`` is the slot's declaration (``default`` is what it
    reads; ``None`` means ``session``). ``commit`` stores a rotation's new
    cursor; a preview passes ``False``.

    Returns ``{"ok", "slot", "source", "mode", "strategy", "tier", "index",
    "profile", "harness", "model", "selector", "skipped", "error"}``. An empty
    ``profile`` with ``ok`` means: pass no profile (the session's own). A
    non-empty ``model`` alongside an empty ``profile`` is a model tier fixed
    by a ``{model}`` default (claunch-diyqv) or by a ``session`` setting
    (claunch-zys4q) -- pass the model, not a profile.
    """
    doc = store.load() if doc is None else doc
    rng = rng or _random.Random()
    out: Dict[str, Any] = {"ok": False, "slot": slot_id, "source": "", "mode": "",
                           "strategy": "", "tier": "", "index": None, "profile": "",
                           "harness": "", "model": "", "selector": "",
                           "skipped": [], "error": ""}
    block = load(doc)
    setting = block["slots"].get(slot_id)
    try:
        sel = parse_selection(selection)
    except SlotError as exc:
        out.update(source=SOURCE_INPUT, error=str(exc))
        return out

    entries: Optional[List[Dict[str, Any]]] = None
    active = 0
    cursor_key = slot_id
    if sel is not None:
        out["source"] = SOURCE_INPUT
        if "tier" in sel:
            strategy = (setting or {}).get("strategy") if (setting or {}).get("mode") != MODE_PROFILE else None
            out.update(mode=MODE_INHERIT, tier=sel["tier"], strategy=strategy or "manual")
        else:
            out.update(mode=MODE_PROFILE)
            entries = [_entry_dict(sel)]
    elif setting is not None:
        out["source"] = SOURCE_SETTING
        out["mode"] = setting["mode"]
        if setting["mode"] == MODE_PROFILE:
            entries = [{k: setting[k] for k in ("profile", "model", "harness") if setting.get(k)}]
        elif setting["mode"] == MODE_SESSION:
            # The spawning session's own profile, one model role fixed -- the
            # same answer a ``{model}`` default gives (claunch-diyqv). A
            # stored word that is no role fails here with its reason: falling
            # through to the declared default would hide the broken setting.
            model = str(setting.get("model") or "").strip()
            roles = _model_roles()
            if model not in roles:
                out["error"] = (f"session setting: model {model!r} is not a model role "
                                f"(choose from: {', '.join(roles)})")
                return out
            out.update(ok=True, mode=MODE_SESSION, model=model)
            return out
        elif setting["mode"] == MODE_INHERIT:
            out.update(tier=setting["tier"], strategy=setting["strategy"])
        else:
            entries = list(setting["entries"])
            active = int(setting.get("active") or 0)
            out["strategy"] = setting["strategy"]
    else:
        out["source"] = SOURCE_DEFAULT
        default = (decl or {}).get("default") or DEFAULT_SESSION
        if not isinstance(default, dict):
            out.update(ok=True, mode=DEFAULT_SESSION)
            return out
        if not str(default.get("profile") or "").strip():
            # ``{model: large}``: the spawning session's own profile, with a
            # fixed model tier (claunch-diyqv). No profile is passed, so there
            # is nothing to check the model against -- the tier is a preset
            # word the child's harness resolves against the profile it
            # inherits. ``frontend._routing_slots`` refuses a mapping with
            # neither profile nor model, so ``model`` is here.
            out.update(ok=True, mode=DEFAULT_SESSION,
                       model=str(default.get("model") or "").strip())
            return out
        out["mode"] = MODE_PROFILE
        entries = [dict(default)]

    if out["mode"] == MODE_INHERIT:
        tiers = {t["id"]: t for t in model_tiers.load(doc)["tiers"]}  # type: ignore[index]
        tier = tiers.get(out["tier"])
        if tier is None:
            out["error"] = f"tier {out['tier']!r} does not exist"
            return out
        entries = list(tier["entries"])
        active = int((model_tiers.load(doc)["active"] or {}).get(out["tier"], 0))  # type: ignore[union-attr]
        cursor_key = f"{slot_id}|{TIER_PREFIX}{out['tier']}"

    if out["mode"] == MODE_PROFILE:
        # One fixed choice: it must launch; the quota filter is for choosing
        # among entries, and there is nothing to choose here.
        try:
            model_tiers._check_entry(entries[0], "profile", doc)  # type: ignore[index]
        except model_tiers.TierError as exc:
            out["error"] = str(exc)
            return out
        out.update(ok=True, index=0, **_answer(entries[0]))  # type: ignore[index]
        return out

    cursor = int(block["cursors"].get(cursor_key, 0))
    index, skipped, new_cursor, error = _pick(entries or [], out["strategy"], active,
                                              cursor, doc, peek, rng, now)
    out["skipped"] = skipped
    if index is None:
        out["error"] = error
        return out
    out.update(ok=True, index=index, **_answer(entries[index]))  # type: ignore[index]
    if commit and new_cursor is not None:
        def _mutate(doc: dict) -> None:
            fresh = _clean(doc.get("routing_slots"))
            fresh["cursors"][cursor_key] = new_cursor
            doc["routing_slots"] = fresh

        store.update(_mutate)
    return out
