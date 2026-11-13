"""Model tier presets: storage, validation, resolution."""

from __future__ import annotations

import pytest

from claude_launcher import store
from claude_launcher.daemon import model_tiers
from claude_launcher.profile import create as create_profile


def _profiles(*names: str, provider: str = "ds") -> None:
    from claude_launcher import providers

    def _mutate(doc: dict) -> None:
        doc.setdefault("providers", {})[provider] = {
            "api_key": "k",
            "endpoints": {"anthropic": "https://ds.example.com"},
            "models": {"default": "ds4", "small": "ds4", "large": "ds4-pro"},
        }

    store.update(_mutate)
    for name in names:
        prof = create_profile(name)
        store.set_profile_field(prof.name, "provider", provider)


def _block(*tiers, active=None) -> dict:
    return {"version": 1, "tiers": list(tiers),
            "active": active or {}}


def _tier(tier_id: str, *entries) -> dict:
    return {"id": tier_id, "entries": list(entries)}


def _entry(profile: str, model=None, harness=None) -> dict:
    out = {"profile": profile}
    if model:
        out["model"] = model
    if harness:
        out["harness"] = harness
    return out


# --- cleaning -----------------------------------------------------------------

def test_a_missing_block_reads_as_empty(home):
    assert model_tiers.load() == {"version": 1, "tiers": [], "active": {}}


def test_clean_drops_what_makes_no_sense(home):
    block = model_tiers._clean({
        "version": 9,
        "tiers": [
            {"id": "ok", "entries": [{"profile": "a", "model": "small"},
                                      {"model": "no-profile"},
                                      "garbage"]},
            {"id": "Bad Id!"},
            {"id": "ok"},  # duplicate id dropped
            "garbage",
        ],
        "active": {"ok": 99, "missing": 0, "ok-list": "x"},
    })
    assert block["tiers"] == [
        {"id": "ok", "entries": [{"profile": "a", "model": "small"}]}
    ]
    assert block["active"] == {}


# --- validation ---------------------------------------------------------------

def test_a_valid_block_round_trips(home):
    _profiles("a", "b")
    block = _block(_tier("economy", _entry("a", model="small"),
                         _entry("b", model="large")))
    saved = model_tiers.save(block)
    assert saved == model_tiers.load()
    assert model_tiers.resolve("economy") == ("a", "claude", "small")


def test_validate_requires_at_least_one_tier(home):
    with pytest.raises(model_tiers.TierError, match="at least one tier"):
        model_tiers.save({"tiers": []})


def test_validate_caps_the_tier_count(home):
    _profiles("a")
    tiers = [_tier(f"t{i}", _entry("a")) for i in range(model_tiers.MAX_TIERS + 1)]
    with pytest.raises(model_tiers.TierError, match="at most"):
        model_tiers.save(_block(*tiers))


def test_an_unknown_profile_is_refused_with_the_field(home):
    _profiles("a")
    with pytest.raises(model_tiers.TierError, match="entry 1"):
        model_tiers.save(_block(_tier("t", _entry("ghost"))))


def test_a_denied_harness_is_refused(home):
    _profiles("a")
    with pytest.raises(model_tiers.TierError, match="harness 'ghost-harness'"):
        model_tiers.save(
            _block(_tier("t", _entry("a", harness="ghost-harness")))
        )


def test_an_unknown_model_is_refused_and_names_the_choices(home):
    _profiles("a")
    with pytest.raises(model_tiers.TierError, match="model 'mystery'"):
        model_tiers.save(_block(_tier("t", _entry("a", model="mystery"))))


def test_duplicate_entries_in_one_tier_are_refused(home):
    _profiles("a")
    tier = _tier("t", _entry("a", model="small"),
                 _entry("a", model="small", harness="claude"))
    with pytest.raises(model_tiers.TierError, match="duplicate"):
        model_tiers.save(_block(tier))


def test_defaults_make_an_entry_valid(home):
    _profiles("a")
    saved = model_tiers.save(_block(_tier("t", _entry("a"))))
    assert saved["tiers"][0]["entries"] == [{"profile": "a"}]


def _codex_profile(name: str = "cx") -> None:
    """A codex profile whose provider declares no role models.

    Codex has no id for the ``default`` role here, so a ``default`` model is
    not a preset it can launch with ``-c model=``; it is the harness's own
    default, launched with no model argument (claunch-61vj3).
    """
    from claude_launcher import lineage

    prof = create_profile(name)
    lineage.set_harness(prof, "codex")
    store.set_profile_field(name, "allowed_harnesses", ["codex"])


def test_defaults_make_a_codex_entry_valid_too(home):
    """The settings card's Add tier makes ``{profile}`` and saves at once;
    the first profile in the catalog's order is a codex one on this box."""
    _codex_profile()
    saved = model_tiers.save(_block(_tier("misc", _entry("cx"))))
    assert saved["tiers"][0]["entries"] == [{"profile": "cx"}]
    assert model_tiers.resolve("misc") == ("cx", "codex", "default")


def test_an_explicit_default_model_is_valid_for_codex(home):
    _codex_profile()
    saved = model_tiers.save(
        _block(_tier("misc", _entry("cx", model="default")))
    )
    assert saved["tiers"][0]["entries"] == [
        {"profile": "cx", "model": "default"}
    ]


# --- resolve ------------------------------------------------------------------

def test_resolve_applies_the_active_pointer(home):
    _profiles("a", "b")
    model_tiers.save(_block(_tier("t", _entry("a", model="small"),
                                  _entry("b", model="large")),
                            active={"t": 1}))
    assert model_tiers.resolve("t") == ("b", "claude", "large")
    # The live switch: move the pointer, the next call follows.
    model_tiers.save(_block(_tier("t", _entry("a", model="small"),
                                  _entry("b", model="large")),
                            active={"t": 0}))
    assert model_tiers.resolve("t") == ("a", "claude", "small")


def test_resolve_defaults_model_and_harness(home):
    _profiles("a")
    model_tiers.save(_block(_tier("t", _entry("a"))))
    assert model_tiers.resolve("t") == ("a", "claude", "default")


def test_resolve_of_an_unknown_or_empty_tier_is_none(home):
    _profiles("a")
    model_tiers.save(_block(_tier("t", _entry("a"))))
    assert model_tiers.resolve("nope") is None


def test_resolve_survives_a_deleted_profile(home):
    _profiles("a")
    model_tiers.save(_block(_tier("t", _entry("a"))))
    # The profile dir disappears under the stored block.
    import shutil
    from claude_launcher import config
    shutil.rmtree(config.profiles_dir() / "a")
    assert model_tiers.resolve("t") is None
    assert model_tiers.tier_ids() == ["t"]


# --- storage ------------------------------------------------------------------

def test_save_replaces_the_whole_block(home):
    _profiles("a")
    model_tiers.save(_block(_tier("one", _entry("a"))))
    model_tiers.save(_block(_tier("two", _entry("a"))))
    assert model_tiers.tier_ids() == ["two"]
    doc = store.load()
    assert "model_tiers" in doc


# --- stale entries, diagnosis, preview (claunch-jih5f.1) ----------------------

def _drop_profile(name: str) -> None:
    import shutil
    from claude_launcher import config
    shutil.rmtree(config.profiles_dir() / name)


def test_a_stored_stale_entry_does_not_refuse_other_edits(home):
    """A deleted profile used to make every PUT 400: the whole block was
    validated, so the card could not even remove the broken entry's
    neighbours. An untouched stored entry is tolerated now."""
    _profiles("a", "b")
    model_tiers.save(_block(_tier("t", _entry("a"), _entry("b")),
                            _tier("u", _entry("b"))))
    _drop_profile("a")
    # Editing tier u (and renaming t) still lands with the stale entry kept.
    block = model_tiers.save(_block(_tier("t2", _entry("a"), _entry("b")),
                                    _tier("u", _entry("b", "small"))))
    assert [t["id"] for t in block["tiers"]] == ["t2", "u"]
    assert block["tiers"][0]["entries"][0] == {"profile": "a"}


def test_a_new_or_edited_invalid_entry_is_still_refused(home):
    _profiles("a")
    model_tiers.save(_block(_tier("t", _entry("a"))))
    with pytest.raises(model_tiers.TierError, match="entry 2"):
        model_tiers.save(_block(_tier("t", _entry("a"), _entry("ghost"))))
    _drop_profile("a")
    # The stale entry edited (a model added) is a new combination: checked.
    with pytest.raises(model_tiers.TierError, match="entry 1"):
        model_tiers.save(_block(_tier("t", _entry("a", "small"))))


def test_validate_without_tolerance_still_refuses_a_stale_entry(home):
    _profiles("a")
    model_tiers.save(_block(_tier("t", _entry("a"))))
    _drop_profile("a")
    with pytest.raises(model_tiers.TierError, match="entry 1"):
        model_tiers.validate(model_tiers.load())


def test_diagnose_marks_each_entry_and_names_the_reason(home):
    _profiles("a")
    model_tiers.save(_block(_tier("t", _entry("a"), _entry("a", "small"))))
    _profiles("b")
    model_tiers.save(_block(_tier("t", _entry("a"), _entry("b", "large"))))
    _drop_profile("b")
    got = model_tiers.diagnose(model_tiers.load())
    first, second = got["t"]
    assert first["valid"] is True and first["error"] == ""
    assert first["harness"] == "claude" and first["model"] == "default"
    assert second["valid"] is False
    assert "b" in second["error"] and second["resolved"] is None


def test_resolved_model_follows_the_provider_table_then_aliases(home):
    _profiles("a")  # provider models: default ds4, small ds4, large ds4-pro
    doc = store.load()
    assert model_tiers.resolved_model("a", "claude", "large", doc) == {
        "model": "ds4-pro", "source": "provider"}
    assert model_tiers.resolved_model("a", "claude", "my-model", doc) == {
        "model": "my-model", "source": "named"}
    # No declared xlarge (falls back to large in the spec), so still provider.
    assert model_tiers.resolved_model("a", "claude", "xlarge", doc)["model"] == "ds4-pro"


def test_resolved_model_without_any_declared_id(home):
    create_profile("bare")
    doc = store.load()
    got = model_tiers.resolved_model("bare", "claude", "small", doc)
    assert got["source"] in ("provider", "alias")
    assert got["model"]
    none = model_tiers.resolved_model("bare", "codex", "default", doc)
    assert none["source"] in ("provider", "harness-default")


def test_resolved_model_matches_spawn_for_claude_default_without_a_declared_id(home):
    """claude + ``default`` with no declared id launches with no ``--model``
    (spawn._resolve_model_preset), so the preview says harness default, not
    Claude Code's sonnet alias (claunch-jih5f.1 review)."""
    from claude_launcher import spawn
    create_profile("bare")
    doc = store.load()
    assert model_tiers.resolved_model("bare", "claude", "default", doc) == {
        "model": None, "source": "harness-default"}
    child = {"harness": "claude", "model": "default", "profile": "bare"}
    spawn._resolve_model_preset(child)
    assert child["model"] is None


def test_references_list_fleet_preset_groups_by_tier(home):
    from claude_launcher import fleet
    fleet.save_preset(
        "fleet: 1\nname: tiered\nroot:\n  id: coord\n  kind: coordinator\n"
        "  tier: heavy\n  children:\n    - id: w\n      kind: worker\n"
        "      label: 워커\n      tier: economy\n")
    refs = model_tiers.references()
    assert refs["heavy"] == [{"kind": "fleet-preset", "name": "tiered",
                              "where": "coord", "label": "coord"}]
    assert refs["economy"][0]["label"] == "워커"
    assert all(r["kind"] for rows in refs.values() for r in rows)


def test_yaml_round_trips_and_accepts_the_bare_block(home):
    _profiles("a")
    block = model_tiers.save(_block(_tier("t", _entry("a", "small")), active={"t": 0}))
    text = model_tiers.to_yaml(block)
    assert text.startswith("model_tiers:")
    assert model_tiers.validate(model_tiers.from_yaml(text)) == block
    bare = "tiers:\n  - id: t\n    entries:\n      - {profile: a}\n"
    assert model_tiers.from_yaml(bare)["tiers"][0]["id"] == "t"


@pytest.mark.parametrize("text, reason", [
    ("tiers: [", "not valid YAML"),
    ("- a\n- b\n", "model_tiers block"),
    ("model_tiers: {active: {}}\n", "model_tiers block"),
    ("tiers: nope\n", "must be a list"),
])
def test_yaml_import_refuses_a_bad_shape(home, text, reason):
    with pytest.raises(model_tiers.TierError, match=reason):
        model_tiers.from_yaml(text)
