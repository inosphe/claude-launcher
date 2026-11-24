"""The model tiers settings endpoints: GET/PUT /api/model-tiers."""

from __future__ import annotations

import asyncio
import json

import pytest

from claude_launcher import lineage, profile as profile_mod, store
from claude_launcher.daemon import api, model_tiers
from claude_launcher.profile import create as create_profile


class _Request:
    def __init__(self, payload=None):
        self._payload = payload

    async def json(self):
        if self._payload is None:
            raise ValueError("no body")
        return self._payload


def get():
    resp = asyncio.run(api.h_model_tiers_get(_Request()))
    return resp.status, json.loads(resp.text)


def put(payload):
    resp = asyncio.run(api.h_model_tiers_put(_Request(payload)))
    return resp.status, json.loads(resp.text)


def _setup_profile(name: str = "a") -> None:
    def _mutate(doc: dict) -> None:
        doc.setdefault("providers", {})["ds"] = {
            "api_key": "k",
            "endpoints": {"anthropic": "https://ds.example.com"},
            "models": {"default": "ds4", "small": "ds4"},
        }

    store.update(_mutate)
    prof = create_profile(name)
    store.set_profile_field(prof.name, "provider", "ds")


def _setup_codex_profile(name: str = "cx") -> None:
    """A codex profile whose provider declares no role models: the first
    profile the settings card's Add tier would seed (claunch-61vj3)."""
    from claude_launcher import lineage

    prof = create_profile(name)
    lineage.set_harness(prof, "codex")
    store.set_profile_field(name, "allowed_harnesses", ["codex"])


_BLOCK = {"tiers": [{"id": "economy",
                     "entries": [{"profile": "a", "model": "small"}]}],
          "active": {}}


def test_get_returns_the_cleaned_block_and_catalogs(home):
    _setup_profile()
    assert get()[1]["block"]["tiers"] == []
    status, body = put(_BLOCK)
    assert status == 200
    assert body["block"]["tiers"][0]["id"] == "economy"
    assert "a" in body["profiles"]
    assert "claude" in body["harnesses"]["a"]
    assert "small" in body["models"]["a"]
    assert "small" in body["presets"]
    assert body["max_tiers"] == model_tiers.MAX_TIERS


def test_put_replaces_the_whole_block(home):
    _setup_profile()
    assert put(_BLOCK)[0] == 200
    other = {"tiers": [{"id": "heavy",
                        "entries": [{"profile": "a"}]}]}
    status, body = put(other)
    assert status == 200
    assert [t["id"] for t in body["block"]["tiers"]] == ["heavy"]


def test_put_refuses_an_invalid_combination_naming_the_field(home):
    _setup_profile()
    bad = {"tiers": [{"id": "t",
                      "entries": [{"profile": "ghost", "model": "small"}]}]}
    status, body = put(bad)
    assert status == 400
    assert "entry 1" in body["error"]


def test_put_refuses_a_body_without_tiers(home):
    _setup_profile()
    status, body = put({"active": {}})
    assert status == 400
    assert "tiers" in body["error"]


def test_put_accepts_the_block_add_tier_makes_for_a_codex_profile(home):
    """Add tier seeds ``entries: [{profile}]`` with no model; the PUT must
    land instead of answering 400 (claunch-61vj3)."""
    _setup_codex_profile()
    status, body = put({"tiers": [{"id": "misc",
                                   "entries": [{"profile": "cx"}]}]})
    assert status == 200
    assert body["block"]["tiers"][0]["entries"] == [{"profile": "cx"}]
    # The editor's Model select is built from this list.
    assert "default" in body["models"]["cx"]
    assert body["block"]["tiers"][0]["id"] == "misc"


def test_the_editor_model_choices_are_the_validation_list_per_entry_harness(home):
    """The card's Model select asks per (profile, entry harness): ``validate``
    reads the entry's own harness, so one list per profile would hide valid
    presets and offer invalid ones (claunch-61vj3 review)."""
    _setup_profile("a")
    store.set_profile_field("a", "allowed_harnesses", ["claude", "codex"])
    _setup_codex_profile("cx")
    status, body = get()
    assert status == 200
    doc = store.load()
    by = body["models_by_harness"]
    for name in ("a", "cx"):
        prof = profile_mod.require(name)
        effective = lineage.effective_harness(prof, doc)
        assert by[name][""] == model_tiers._model_choices(prof, effective, doc)
        for harness in body["harnesses"][name]:
            assert by[name][harness] == model_tiers._model_choices(prof, harness, doc)
    # The lists really differ for 'a' (claude default, codex also allowed).
    assert by["a"]["claude"] != by["a"]["codex"]


def test_put_validation_error_does_not_touch_the_stored_block(home):
    _setup_profile()
    assert put(_BLOCK)[0] == 200
    put({"tiers": [{"id": "t", "entries": [{"profile": "ghost"}]}]})
    status, body = get()
    assert [t["id"] for t in body["block"]["tiers"]] == ["economy"]


# --- management (claunch-jih5f.1) ---------------------------------------------

def _yaml_put(text):
    resp = asyncio.run(api.h_model_tiers_yaml_put(_Request({"yaml": text})))
    return resp.status, json.loads(resp.text)


def _drop_profile(name):
    import shutil
    from claude_launcher import config
    shutil.rmtree(config.profiles_dir() / name)


def test_get_carries_diagnostics_references_and_yaml(home):
    _setup_profile()
    assert put(_BLOCK)[0] == 200
    status, body = get()
    assert status == 200
    [row] = body["diagnostics"]["economy"]
    assert row["valid"] is True
    assert row["resolved"] == {"model": "ds4", "source": "provider"}
    assert body["references"] == {}
    assert body["yaml"].startswith("model_tiers:")


def test_a_deleted_profile_no_longer_blocks_the_card(home):
    """The case ④ removes: a profile deleted under a stored entry made every
    PUT 400, so the card could not change anything -- not even delete that
    entry. GET marks it, and other edits (and its own removal) land."""
    _setup_profile("a")
    _setup_profile("b")
    two = {"tiers": [{"id": "economy", "entries": [{"profile": "a"}, {"profile": "b"}]},
                     {"id": "heavy", "entries": [{"profile": "a", "model": "small"}]}],
           "active": {"economy": 1}}
    assert put(two)[0] == 200
    _drop_profile("b")
    status, body = get()
    assert status == 200
    stale = body["diagnostics"]["economy"][1]
    assert stale["valid"] is False and "b" in stale["error"]
    # Rename heavy -> big and reorder the tiers with the stale entry untouched.
    moved = {"tiers": [{"id": "big", "entries": [{"profile": "a", "model": "small"}]},
                       {"id": "economy", "entries": [{"profile": "a"}, {"profile": "b"}]}],
             "active": {"economy": 1}}
    status, body = put(moved)
    assert status == 200, body
    assert [t["id"] for t in body["block"]["tiers"]] == ["big", "economy"]
    # Removing the stale entry lands too.
    status, body = put({"tiers": [{"id": "economy", "entries": [{"profile": "a"}]}]})
    assert status == 200
    assert body["diagnostics"]["economy"][0]["valid"] is True


def test_references_name_the_fleet_presets_that_use_a_tier(home):
    from claude_launcher import fleet
    _setup_profile()
    assert put(_BLOCK)[0] == 200
    fleet.save_preset("fleet: 1\nname: cheap\nroot:\n  id: coord\n  kind: coordinator\n"
                      "  tier: economy\n")
    body = get()[1]
    assert body["references"]["economy"] == [
        {"kind": "fleet-preset", "name": "cheap", "where": "coord", "label": "coord"}]


def test_yaml_import_goes_through_validation(home):
    _setup_profile()
    status, body = _yaml_put("model_tiers:\n  tiers:\n    - id: imported\n"
                             "      entries:\n        - {profile: a, model: small}\n")
    assert status == 200, body
    assert [t["id"] for t in body["block"]["tiers"]] == ["imported"]
    # An exported block imports back unchanged.
    status, again = _yaml_put(body["yaml"])
    assert status == 200 and again["block"] == body["block"]


@pytest.mark.parametrize("text, reason", [
    ("tiers:\n  - id: t\n    entries:\n      - {profile: ghost}\n", "entry 1"),
    ("tiers: [", "not valid YAML"),
    ("tiers: []\n", "at least one tier"),
])
def test_yaml_import_refuses_with_the_reason_and_keeps_the_store(home, text, reason):
    _setup_profile()
    assert put(_BLOCK)[0] == 200
    status, body = _yaml_put(text)
    assert status == 400
    assert reason in body["error"]
    assert [t["id"] for t in get()[1]["block"]["tiers"]] == ["economy"]


def test_yaml_import_needs_a_text_body(home):
    resp = asyncio.run(api.h_model_tiers_yaml_put(_Request({"yaml": 3})))
    assert resp.status == 400
