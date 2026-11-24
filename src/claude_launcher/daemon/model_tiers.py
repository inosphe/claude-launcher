"""Model tier presets: named tiers of ``(profile, model, harness)`` tuples.

A *tier* names a routing slot (``economy`` / ``standard`` / ``heavy``...);
its *entries* are ordered ``(profile, model, harness)`` tuples, the first
(unless ``active`` says otherwise) being what the tier resolves to today.
Consumers (a workflow's delegation step, the shim, a future switcher UI)
call :func:`resolve` and get one concrete tuple; editing the config — the
table or the active pointer — takes effect on the next call, no restart.

Storage is the top-level ``model_tiers:`` block of ``~/.claude-launcher/.claunch.yaml``::

    model_tiers:
      version: 1
      tiers:
        - id: economy
          entries:
            - {profile: glm-flash, model: small, harness: claude}
      active:
        economy: 0

``model`` may be a :data:`provider_spec.MODEL_ROLES` word or a model name the
harness takes; ``harness`` defaults to the profile's effective harness and
``model`` to the ``default`` role. Validation refuses combinations that
cannot launch (unknown profile, a harness the profile's policy denies, a
model the harness has no route for) — possible combinations only.
``default`` is always one of those combinations: a profile that declares no
id for the role runs the harness's own default, launched with no model
argument (claunch-61vj3).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .. import harness_policy, harnesses, input_options, lineage, profile as profile_mod, provider_spec, providers, store

#: The block's version. One reader exists; a newer file fails loudly here
#: rather than being half-read.
VERSION = 1

#: Tier ids: lowercase alphanumerics and hyphens, short enough for a select.
TIER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")

#: The settings editor keeps this many tiers; the request was "about three".
MAX_TIERS = 5

#: The model word an entry without one resolves to: the profile's id for the
#: role when it declares one, else the harness's own default (no model
#: argument) — see :func:`claude_launcher.spawn._resolve_model_preset`.
DEFAULT_MODEL = "default"


class TierError(Exception):
    """A ``model_tiers:`` block or one of its entries does not validate."""


@dataclass(frozen=True)
class TierEntry:
    """One ``(profile, model, harness)`` tuple; the last two may default."""

    profile: str
    model: Optional[str] = None
    harness: Optional[str] = None

    def as_dict(self) -> Dict[str, object]:
        out: Dict[str, object] = {"profile": self.profile}
        if self.model:
            out["model"] = self.model
        if self.harness:
            out["harness"] = self.harness
        return out


@dataclass(frozen=True)
class Tier:
    id: str
    entries: Tuple[TierEntry, ...] = ()

    def as_dict(self) -> Dict[str, object]:
        return {"id": self.id, "entries": [e.as_dict() for e in self.entries]}


# --------------------------------------------------------------------------- #
# cleaning (never raises — a corrupt block reads as empty)
# --------------------------------------------------------------------------- #

def _clean_entry(raw: object) -> Optional[TierEntry]:
    if not isinstance(raw, dict):
        return None
    profile = str(raw.get("profile") or "").strip()
    if not profile:
        return None
    model = str(raw.get("model") or "").strip() or None
    harness = str(raw.get("harness") or "").strip() or None
    return TierEntry(profile=profile, model=model, harness=harness)


def _clean(raw: object) -> Dict[str, object]:
    """The block as a well-shaped document, dropping what makes no sense."""
    out: Dict[str, object] = {"version": VERSION, "tiers": [], "active": {}}
    if not isinstance(raw, dict):
        return out
    tiers: List[Dict[str, object]] = []
    seen = set()
    for item in raw.get("tiers") or []:
        if not isinstance(item, dict):
            continue
        tier_id = str(item.get("id") or "").strip()
        if not TIER_ID_RE.match(tier_id) or tier_id in seen:
            continue
        seen.add(tier_id)
        entries = tuple(
            e for e in (_clean_entry(x) for x in item.get("entries") or []) if e
        )
        tiers.append({"id": tier_id, "entries": [e.as_dict() for e in entries]})
    out["tiers"] = tiers
    index_by_tier = {t["id"]: t for t in tiers}
    active: Dict[str, int] = {}
    raw_active = raw.get("active")
    if isinstance(raw_active, dict):
        for name, value in raw_active.items():
            tier = index_by_tier.get(str(name))
            if tier is None:
                continue
            try:
                index = int(value)
            except (TypeError, ValueError):
                continue
            if 0 <= index < len(tier["entries"]):
                active[str(name)] = index
    out["active"] = active
    return out


# --------------------------------------------------------------------------- #
# validation (raises TierError with the field and the reason)
# --------------------------------------------------------------------------- #

def _require_profile(name: str, what: str):
    try:
        return profile_mod.require(name)
    except profile_mod.ProfileError as exc:
        raise TierError(f"{what}: {exc}") from None


def _model_choices(profile: profile_mod.Profile, harness: str, doc: dict) -> List[str]:
    """The models ``harness`` for ``profile`` may be asked for.

    The same rule the spawn gate applies (``claude``: every preset plus the
    harness's choices; other harnesses: presets with a declared model plus
    choices), so a tier entry is exactly what a spawn could carry out.
    """
    entry = harnesses.registry(doc).get(harness)
    spec = providers.spec_for(profile, doc=doc)
    rule = input_options._MODEL_RULES.get(harness, input_options.declared_models)
    return rule(spec, entry)


def _check_entry(raw_entry: object, where: str, doc: dict) -> Tuple[str, str, str]:
    """``(profile, harness, model)`` an entry launches as, or :class:`TierError`.

    The one per-entry rule :func:`validate` and :func:`diagnose` share: the
    profile must exist, the harness must be one the profile's policy allows,
    and the model must be one that harness can resolve for the profile.
    """
    entry = _clean_entry(raw_entry)
    if entry is None:
        raise TierError(f"{where}: an entry needs a profile")
    prof = _require_profile(entry.profile, where)
    try:
        harness = entry.harness or lineage.effective_harness(prof, doc)
    except lineage.LineageError as exc:
        raise TierError(f"{where}: {exc}") from None
    allowed = harness_policy.allowed_names(prof, doc)
    if harness not in allowed:
        raise TierError(
            f"{where}: harness {harness!r} is not allowed for "
            f"profile {prof.name!r} (allowed: {', '.join(allowed)})"
        )
    model = entry.model or DEFAULT_MODEL
    choices = _model_choices(prof, harness, doc)
    if model not in choices:
        raise TierError(
            f"{where}: model {model!r} is not one harness {harness!r} "
            f"accepts for profile {prof.name!r} (choose from: "
            f"{', '.join(choices)})"
        )
    return entry.profile, harness, model


def _entry_key(raw_entry: object) -> Optional[Tuple[str, str, str]]:
    """An entry as stored, for telling an untouched entry from an edited one."""
    entry = _clean_entry(raw_entry)
    if entry is None:
        return None
    return (entry.profile, entry.model or "", entry.harness or "")


def validate(
    raw: object,
    doc: Optional[dict] = None,
    *,
    tolerate: Optional[set] = None,
) -> Dict[str, object]:
    """``raw`` as a storable block, or :class:`TierError` naming the field.

    Every entry must be a combination that can actually launch (see
    :func:`_check_entry`). ``tolerate`` holds :func:`_entry_key` values of
    entries already stored: such an entry that no longer launches (its profile
    was deleted, its provider lost a model) is let through unchanged, so one
    stale entry does not refuse every other edit of the block -- the editor
    shows it as invalid (:func:`diagnose`) until it is fixed or removed
    (claunch-jih5f.1). A new or edited entry is always checked.

    The set is keyed by the entry alone, not by its tier or position: a
    stored stale entry also passes after it is moved to another tier,
    duplicated with its tier, or brought back by a YAML import of the
    exported block. That is intended -- those edits do not make the entry
    any less launchable than it already was, and the editor keeps marking
    it invalid wherever it lands.
    """
    doc = store.load() if doc is None else doc
    tolerate = tolerate or set()
    block = _clean(raw)
    tiers: List[dict] = block["tiers"]  # type: ignore[assignment]
    if not tiers:
        raise TierError("at least one tier is required")
    if len(tiers) > MAX_TIERS:
        raise TierError(f"at most {MAX_TIERS} tiers, got {len(tiers)}")
    for tier in tiers:
        what = f"tier {tier['id']!r}"
        entries = tier["entries"]
        if not entries:
            raise TierError(f"{what}: at least one entry is required")
        seen = set()
        for position, raw_entry in enumerate(entries):
            where = f"{what} entry {position + 1}"
            try:
                profile, harness, model = _check_entry(raw_entry, where, doc)
            except TierError:
                stored = _entry_key(raw_entry)
                if stored is None or stored not in tolerate:
                    raise
                key = ("stale", stored[0], stored[2], stored[1])
            else:
                key = (profile, harness, model)
            if key in seen:
                profile, harness, model = key[-3:]
                raise TierError(
                    f"{where}: duplicate of ({profile!r}, {harness!r}, "
                    f"{model!r}) in this tier"
                )
            seen.add(key)
    return block


# --------------------------------------------------------------------------- #
# diagnosis (what the editor shows next to each entry)
# --------------------------------------------------------------------------- #

#: Claude Code's own tier aliases per role word (``small`` -> ``haiku``...),
#: read off the provider-spec tables the way the spawn path reads them.
_CLAUDE_ROLE_ALIASES: Dict[str, str] = {
    role: alias
    for role, variables in provider_spec.CLAUDE_MODEL_VARS.items()
    for alias, var in provider_spec.CLAUDE_ALIAS_VARS.items()
    if var in variables
}


def resolved_model(profile: str, harness: str, model: str, doc: dict) -> Dict[str, object]:
    """What model id the tuple actually launches with, for the editor preview.

    ``{"model": <id or None>, "source": ...}`` where source is ``named`` (the
    entry names a model itself), ``provider`` (the profile's provider
    ``models:`` table declares an id for the role word), ``alias`` (a claude
    entry with no declared id: Claude Code's own tier alias), or
    ``harness-default`` (no id anywhere: the harness's own default model).

    A declared id comes first because that is what the launch ends up on:
    spawn passes claude a role alias (or no ``--model``) and the provider's
    environment maps it to the declared id. With nothing declared the order
    is :func:`claude_launcher.spawn._resolve_model_preset`'s: claude with
    ``default`` passes no ``--model`` (harness default), any other role word
    passes Claude Code's alias.
    """
    if model not in provider_spec.MODEL_ROLES:
        return {"model": model, "source": "named"}
    declared = None
    try:
        spec = providers.launch_spec(profile_mod.require(profile), doc=doc)
        declared = spec.model(model)
    except (profile_mod.ProfileError, providers.ProviderError):
        declared = None
    if declared:
        return {"model": declared, "source": "provider"}
    if harness == harnesses.CLAUDE_HARNESS and model != "default":
        role = model if model in _CLAUDE_ROLE_ALIASES else provider_spec.ROLE_FALLBACKS.get(model, "")
        if role in _CLAUDE_ROLE_ALIASES:
            return {"model": _CLAUDE_ROLE_ALIASES[role], "source": "alias"}
    return {"model": None, "source": "harness-default"}


def diagnose(raw: object, doc: Optional[dict] = None) -> Dict[str, List[Dict[str, object]]]:
    """Per tier, per entry: does it launch, why not, and what it resolves to.

    ``{tier_id: [{"valid": bool, "error": str, "harness": str, "model": str,
    "resolved": {...}}, ...]}`` in entry order. Never raises: this is what
    lets the editor show a stale entry instead of refusing the whole card.
    """
    doc = store.load() if doc is None else doc
    block = _clean(raw)
    out: Dict[str, List[Dict[str, object]]] = {}
    for tier in block["tiers"]:  # type: ignore[union-attr]
        rows: List[Dict[str, object]] = []
        for position, raw_entry in enumerate(tier["entries"]):
            where = f"entry {position + 1}"
            try:
                profile, harness, model = _check_entry(raw_entry, where, doc)
            except TierError as exc:
                rows.append({"valid": False, "error": str(exc), "harness": "",
                             "model": "", "resolved": None})
                continue
            rows.append({"valid": True, "error": "", "harness": harness, "model": model,
                         "resolved": resolved_model(profile, harness, model, doc)})
        out[str(tier["id"])] = rows
    return out


def references(doc: Optional[dict] = None) -> Dict[str, List[Dict[str, str]]]:
    """Where each tier id is used: ``{tier_id: [{kind, name, where, label}]}``.

    A list per tier, each row naming its ``kind``: fleet preset groups that
    set ``tier:`` (``fleet-preset``, :mod:`claude_launcher.fleet`) and routing
    slots that inherit the tier (``slot``, :func:`.routing_slots.references`
    -- those follow a rename, see :func:`save`). Ids that no stored tier has
    are kept -- a reference to a tier that does not exist is worth seeing too.
    """
    from .. import fleet
    from . import routing_slots

    out: Dict[str, List[Dict[str, str]]] = {}
    try:
        for tier, rows in routing_slots.references(doc).items():
            out.setdefault(tier, []).extend(rows)
    except Exception:  # noqa: BLE001 - unreadable slot settings reference nothing
        pass
    try:
        rows = fleet.list_presets()
    except Exception:  # an unreadable presets folder references nothing
        return out
    for row in rows:
        if not row.get("yaml"):
            continue
        try:
            preset = fleet.load(row["yaml"])
            groups = fleet.groups(preset)
        except Exception:
            continue
        for group in groups:
            tier = str(group.get("tier") or "")
            if not tier:
                continue
            out.setdefault(tier, []).append({
                "kind": "fleet-preset",
                "name": str(row.get("name") or ""),
                "where": str(group.get("id") or ""),
                "label": str(group.get("label") or group.get("id") or ""),
            })
    return out


# --------------------------------------------------------------------------- #
# YAML export / import
# --------------------------------------------------------------------------- #

def to_yaml(block: object) -> str:
    """The block as the YAML a user copies out (``model_tiers:`` at the top)."""
    import yaml

    return yaml.safe_dump({"model_tiers": _clean(block)}, allow_unicode=True,
                          sort_keys=False, width=100)


def from_yaml(text: str) -> Dict[str, object]:
    """Parse an import: ``model_tiers: {...}`` or the block itself.

    Only the shape is checked here; what the block holds goes through
    :func:`save` (:func:`validate`), the same path as the editor's PUT.
    """
    import yaml

    try:
        doc = yaml.safe_load(text or "")
    except yaml.YAMLError as exc:
        raise TierError(f"not valid YAML: {exc}") from None
    if isinstance(doc, dict) and "model_tiers" in doc:
        doc = doc["model_tiers"]
    if not isinstance(doc, dict) or "tiers" not in doc:
        raise TierError("the YAML must be a model_tiers block with 'tiers'")
    if not isinstance(doc.get("tiers"), list):
        raise TierError("'tiers' must be a list")
    return doc


# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #

def load(doc: Optional[dict] = None) -> Dict[str, object]:
    """The stored block, cleaned. Absent or corrupt reads as empty."""
    doc = store.load() if doc is None else doc
    return _clean(doc.get("model_tiers"))


def save(raw: object, renames: Optional[Dict[str, str]] = None) -> Dict[str, object]:
    """Validate ``raw`` and replace the stored block with it.

    Entries already stored are tolerated as they are (see :func:`validate`):
    a stale entry the user has not touched does not refuse the save.

    ``renames`` (``{old_id: new_id}``) says which tiers the editor renamed:
    the routing slots inheriting the old id are pointed at the new one in the
    same write (claunch-cvife.1, :func:`.routing_slots.rename_tiers`). Only a
    pair whose new id is in the saved block and whose old id is not is applied.
    """
    doc = store.load()
    stored = {
        key
        for tier in load(doc)["tiers"]  # type: ignore[union-attr]
        for key in (_entry_key(e) for e in tier["entries"])
        if key is not None
    }
    block = validate(raw, doc, tolerate=stored)
    ids = {t["id"] for t in block["tiers"]}  # type: ignore[union-attr]
    moves = {
        str(old): str(new) for old, new in (renames or {}).items()
        if new in ids and old not in ids and old != new
    }

    def _mutate(doc: dict) -> None:
        doc["model_tiers"] = block
        if moves:
            from . import routing_slots

            routing_slots.rename_tiers(doc, moves)

    store.update(_mutate)
    return block


# --------------------------------------------------------------------------- #
# resolution
# --------------------------------------------------------------------------- #

def resolve(tier_id: str, doc: Optional[dict] = None) -> Optional[Tuple[str, str, str]]:
    """``(profile, harness, model)`` for ``tier_id`` right now, or ``None``.

    The active pointer picks the entry (default: the first); a missing
    ``model`` resolves to the ``default`` role word and a missing ``harness``
    to the profile's effective harness. Only ``store.load`` state is read,
    so every call sees the freshest config — that is what lets a caller
    switch entries inside one tier live.
    """
    doc = store.load() if doc is None else doc
    block = _clean(doc.get("model_tiers"))
    for tier in block["tiers"]:  # type: ignore[index]
        if tier["id"] != tier_id:
            continue
        entries = tier["entries"]
        if not entries:
            return None
        index = block["active"].get(tier_id, 0)  # type: ignore[union-attr]
        if index >= len(entries):
            index = 0
        entry = _clean_entry(entries[index])
        if entry is None:
            return None
        try:
            prof = profile_mod.require(entry.profile)
            harness = entry.harness or lineage.effective_harness(prof, doc)
        except (profile_mod.ProfileError, lineage.LineageError):
            return None
        return (entry.profile, harness, entry.model or DEFAULT_MODEL)
    return None


def tier_ids(doc: Optional[dict] = None) -> List[str]:
    """Every tier id currently stored, in order."""
    doc = store.load() if doc is None else doc
    return [t["id"] for t in _clean(doc.get("model_tiers"))["tiers"]]  # type: ignore[index]
