"""Installing a provider from Settings: presets, validation, the write, the probe.

The load-bearing claims are three, and each is a test below:

* a refusal writes nothing — the config file's bytes are compared across a 400
  (:func:`test_a_refused_entry_leaves_the_file_byte_identical`);
* a preset file that does not parse marks only itself
  (:func:`test_one_broken_preset_does_not_hide_the_others`);
* the form can express every provider shape this machine actually runs —
  endpoints anthropic-only / openai-only / both, authentication as a file key,
  a profile token or none, the model roles, the context fields, the header
  facts and the policy fields (:func:`test_every_installed_shape_round_trips`).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path

import pytest
import yaml

from claude_launcher import provider_install, provider_presets, provider_spec, routing, store
from claude_launcher.daemon import api
from claude_launcher.profile import create as create_profile

# --------------------------------------------------------------------------- #
# presets
# --------------------------------------------------------------------------- #
GOOD_PRESET = """\
label: Example gateway
note: serves both protocols
provider:
  endpoints:
    anthropic: https://gateway.example.com
    openai: https://gateway.example.com/v1
  models: {default: some/model, small: some/model}
  context_window: 200000
"""


def _write_preset(base, name, text):
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{name}.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_the_shipped_presets_live_in_the_package_not_the_launcher_home(home):
    """The default is the package's own directory; a preset is not an install target.

    ``home`` is the launcher home the autouse fixture points at a throwaway
    directory, and ``CLAUDE_LAUNCHER_PRESET_DIR`` is set beside it so a test
    that writes a preset cannot edit the source tree. That makes ``directory()``
    the redirected path here; what this pins is the *default*, which is the
    package -- and that the default is not a layer under the launcher home.
    """
    package = Path(provider_presets.__file__).resolve().parent / provider_presets.DIRNAME
    assert provider_presets.PACKAGE_DIR == package
    assert home not in package.parents, "a preset is shipped, not installed into the home"
    assert provider_presets.directory() == Path(os.environ[provider_presets.ENV_DIR])


def test_presets_load_from_their_own_directory(home):
    base = provider_presets.directory()
    assert base == Path(os.environ[provider_presets.ENV_DIR])
    _write_preset(base, "gateway", GOOD_PRESET)
    rows = provider_presets.load_all()
    assert [row.name for row in rows] == ["gateway"]
    assert rows[0].error == ""
    assert rows[0].label == "Example gateway"
    assert rows[0].entry["endpoints"]["openai"] == "https://gateway.example.com/v1"
    assert "label" not in rows[0].entry and "note" not in rows[0].entry


def test_a_preset_may_be_a_bare_entry(home):
    """A block copied out of ~/.claude-launcher/.claunch.yaml is the common case, not the broken one."""
    _write_preset(provider_presets.directory(), "copied", """\
endpoints: {openai: https://api.example.com/v1}
models: {default: m}
""")
    rows = provider_presets.load_all()
    assert rows[0].error == ""
    assert rows[0].entry["models"]["default"] == "m"


def test_one_broken_preset_does_not_hide_the_others(home):
    base = provider_presets.directory()
    _write_preset(base, "good", GOOD_PRESET)
    _write_preset(base, "broken", "provider: [unclosed\n")
    _write_preset(base, "typo", "endpionts: {openai: https://x.example.com}\n")
    by_name = {row.name: row for row in provider_presets.load_all()}
    assert by_name["good"].error == ""
    assert by_name["broken"].error, "a YAML parse failure must be reported"
    assert "endpionts" in by_name["typo"].error


def test_preset_names_cannot_escape_the_directory(home):
    import pytest

    with pytest.raises(provider_presets.PresetError):
        provider_presets.path_for("../outside")
    with pytest.raises(provider_presets.PresetError):
        provider_presets.path_for("")


# --------------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------------- #
def _valid(**over):
    entry = {
        "endpoints": {"openai": "https://api.example.com/v1"},
        "models": {"default": "some/model"},
    }
    entry.update(over)
    return entry


def test_a_valid_entry_has_no_problems(home):
    assert provider_install.validate("demo", _valid()) == []


def test_a_field_name_typo_is_refused(home):
    problems = provider_install.validate("demo", {"endpionts": {"openai": "https://x.example.com"}})
    assert problems and "endpionts" in problems[0]


def test_an_entry_without_endpoints_is_refused(home):
    problems = provider_install.validate("demo", {"models": {"default": "m"}})
    assert any("endpoint" in p for p in problems)


def test_auto_compact_above_context_is_refused(home):
    problems = provider_install.validate(
        "demo", _valid(context_window=1000, auto_compact_at=2000)
    )
    assert any("auto_compact_at" in p for p in problems)


def test_a_bad_endpoint_scheme_is_refused(home):
    problems = provider_install.validate(
        "demo", {"endpoints": {"anthropic": "ftp://api.example.com"}, "models": {"default": "m"}}
    )
    assert any("http" in p for p in problems)


def test_the_launchers_own_providers_cannot_be_shadowed(home):
    problems = provider_install.validate("default", _valid())
    assert any("default" in p for p in problems)


def test_the_known_field_list_covers_every_key_routing_writes(home):
    """The mirror guard: provider_spec spells these literals, routing owns them.

    A provider carrying one of these keys must not be reported as having an
    unknown field -- the install page lists every entry it finds, and a false
    "unknown field(s): routing" on a working provider would read as a broken
    config. The first cut of PROVIDER_EXTRA_FIELDS was missing `routing` and
    `dynamic` for exactly this reason; this fails if a later one is missed.
    """
    from claude_launcher import routing

    from claude_launcher.provider_spec import known_fields

    known = set(known_fields())
    for key in (
        routing.SPEC_KEY,
        routing.AFFINITY_KEY,
        routing.SESSION_HEADER_KEY,
        routing.ANTHROPIC_AUTH_KEY,
        routing.TRANSLATION_KEY,
        routing.OVERLOADED_RETRY_AFTER_KEY,
        routing.DYNAMIC_KEY,
    ):
        assert key in known, f"routing writes providers.<name>.{key}, the field list does not know it"


def test_a_provider_with_a_routing_spec_is_not_reported_as_broken(home):
    entry = _valid(routing={"order": ["CoreWeave"]}, dynamic=True)
    assert provider_install.validate("demo", entry) == []
    provider_install.save("demo", entry)
    rows = provider_install.listing()["providers"]
    assert rows[0]["problems"] == []


def test_the_reasoning_pair_is_checked_by_provider_spec(home):
    """The Settings ▸ Providers selects post strings; provider_spec judges them.

    Both fields are drawn in the form and validated here, so a value the launch
    could not use is refused before the config is written -- the page's only
    write path is :func:`provider_install.save`, which validates first.
    """
    import pytest

    assert provider_install.validate(
        "demo", _valid(reasoning_effort="high", openai_reasoning_format="openai")
    ) == []
    for effort in ("none", "xhigh"):
        problems = provider_install.validate("demo", _valid(reasoning_effort=effort))
        assert any("reasoning_effort" in p for p in problems), (effort, problems)
    # Clearing the select is not a value: the page leaves the key out, and an
    # empty string that arrives anyway reads as "not declared".
    assert provider_install.validate("demo", _valid(reasoning_effort="")) == []
    for fmt in ("openai-standard", "none"):
        problems = provider_install.validate("demo", _valid(openai_reasoning_format=fmt))
        assert any("openai_reasoning_format" in p for p in problems), (fmt, problems)
    # A refusal writes nothing: the file is the same before and after.
    before = store.load()
    with pytest.raises(provider_install.InstallError):
        provider_install.save("demo", _valid(openai_reasoning_format="none"))
    assert store.load() == before


def test_the_facts_other_modules_own_are_checked_by_them(home):
    """session_affinity/session_header/allowed_harnesses are not re-implemented here."""
    problems = provider_install.validate("demo", _valid(session_affinity="yes"))
    assert any("session_affinity" in p for p in problems)
    problems = provider_install.validate("demo", _valid(session_header="not a header!"))
    assert any("session_header" in p for p in problems)
    problems = provider_install.validate("demo", _valid(anthropic_auth_header="x-auth"))
    assert any("anthropic_auth_header" in p for p in problems)
    problems = provider_install.validate("demo", _valid(allowed_harnesses="claude"))
    assert any("allowed_harnesses" in p for p in problems)


# --------------------------------------------------------------------------- #
# the write
# --------------------------------------------------------------------------- #
def _config_bytes():
    return store.path().read_bytes()


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def test_save_writes_the_entry_the_readers_see(home):
    provider_install.save("demo", _valid())
    doc = store.load()
    assert doc["providers"]["demo"]["models"]["default"] == "some/model"
    # The same read `claunch providers` makes.
    assert "demo" in provider_install.listing()["providers"][0]["name"]


def test_a_refused_entry_leaves_the_file_byte_identical(home):
    provider_install.save("demo", _valid())
    before = _sha(_config_bytes())
    try:
        provider_install.save("bad", {"endpionts": {"openai": "https://x.example.com"}})
    except provider_install.InstallError as exc:
        assert "endpionts" in str(exc)
    else:  # pragma: no cover - the refusal is the point
        raise AssertionError("a typo'd entry was accepted")
    assert _sha(_config_bytes()) == before
    assert "bad" not in (store.load().get("providers") or {})


def test_save_can_pin_a_profile_in_the_same_write(home):
    profile = create_profile("work")
    provider_install.save("demo", _valid(), profile=profile.name)
    assert store.profile_entry("work")["provider"] == "demo"
    rows = {row["name"]: row for row in provider_install.listing()["profiles"]}
    assert rows["work"]["provider"] == "demo"


def test_a_pin_to_a_missing_profile_is_refused_and_nothing_is_written(home):
    import pytest

    from claude_launcher.profile import ProfileError

    before = _sha(_config_bytes()) if store.path().is_file() else ""
    with pytest.raises(ProfileError):
        provider_install.save("demo", _valid(), profile="../escape")
    after = _sha(_config_bytes()) if store.path().is_file() else ""
    assert before == after


# --------------------------------------------------------------------------- #
# a save over a stored entry keeps what the form does not draw
# --------------------------------------------------------------------------- #
def test_saving_over_a_stored_entry_keeps_the_keys_the_form_does_not_draw(home):
    """The round trip the reviewer reproduced: the form drops keys it cannot show.

    ``app.js`` draws ``provider_install.FORM_FIELDS`` and nothing else. A stored
    entry can also carry ``routing`` (written by ``claunch routing set``),
    ``dynamic``, ``capabilities`` or a legacy ``env``. Loading such a provider
    into the form and saving used to delete all of them while the page reported
    success.
    """
    stored = _valid(
        routing={"order": ["CoreWeave"]},
        dynamic=True,
        capabilities={"playwright": True},
    )
    provider_install.save("demo", stored)
    provider_install.save("demo", _valid())  # exactly what the form sends back
    entry = store.load()["providers"]["demo"]
    assert entry["routing"] == {"order": ["CoreWeave"]}
    assert entry["dynamic"] is True
    assert entry["capabilities"] == {"playwright": True}


def test_a_form_field_that_names_a_kept_key_still_wins(home):
    """Keeping is for keys the form cannot draw; one it can draw is the form's."""
    provider_install.save("demo", _valid(service="custom", routing={"order": ["A"]}))
    provider_install.save("demo", _valid(service="anthropic"))
    entry = store.load()["providers"]["demo"]
    assert entry["service"] == "anthropic"
    assert entry["routing"] == {"order": ["A"]}


def test_only_the_drawn_harness_tag_is_replaced(home):
    """``harness_options`` is drawn one leaf at a time; the rest is not the form's."""
    provider_install.save("demo", _valid(harness_options={
        "claude": {"model_tag": "old-tag", "env": {"A": "1"}},
        "pi": {"settings": {"hideThinkingBlock": True}},
    }))
    provider_install.save("demo", _valid(harness_options={"claude": {"model_tag": ""}}))
    options = store.load()["providers"]["demo"]["harness_options"]
    assert options["claude"]["model_tag"] == ""
    assert options["claude"]["env"] == {"A": "1"}
    assert options["pi"] == {"settings": {"hideThinkingBlock": True}}


def test_an_omitted_api_key_keeps_the_stored_one(home):
    """The key never reaches the browser, so an empty field means "unchanged"."""
    provider_install.save("demo", _valid(api_key="sk-stored"))
    provider_install.save("demo", _valid())
    assert store.load()["providers"]["demo"]["api_key"] == "sk-stored"
    provider_install.save("demo", _valid(api_key="sk-new"))
    assert store.load()["providers"]["demo"]["api_key"] == "sk-new"


def test_the_listing_never_carries_the_key(home):
    provider_install.save("demo", _valid(api_key="sk-secret-value"))
    body = provider_install.listing()
    assert "sk-secret-value" not in json.dumps(body)
    row = body["providers"][0]
    assert "api_key" not in row["entry"]
    # The flag says a key is stored; it belongs beside the entry, not in it.
    assert row["api_key_set"] is True
    assert "api_key_set" not in row["entry"]


def _store_raw(name, entry):
    """Put ``entry`` in the config file as written, skipping the form's own checks.

    An unmigrated config is not something :func:`provider_install.save` can
    produce, so the legacy spellings are planted the way a person typed them.
    """
    doc = store.load()
    section = dict(doc.get("providers") or {})
    section[name] = entry
    doc["providers"] = section
    store.save(doc)


def test_the_listing_never_carries_the_legacy_hyphen_key(home):
    """``api-key`` is the pre-schema spelling of ``api_key``; it is the same secret.

    ``provider_spec.from_entry`` reads either, so an unmigrated config can hold
    the credential under the hyphen. ``_public_entry`` used to drop only the
    underscore spelling, which sent the value to the browser and listed
    ``api-key`` among the keys the form leaves alone.
    """
    _store_raw("legacy", _valid(**{"api-key": "sk-legacy-secret"}))
    body = provider_install.listing()
    assert "sk-legacy-secret" not in json.dumps(body)
    row = body["providers"][0]
    assert "api-key" not in row["entry"]
    assert row["api_key_set"] is True
    # The name is still reported (kept = set(entry) - set(FORM_FIELDS)), so the
    # page can say a key it does not draw is being preserved; only the value is
    # withheld. The README's enumeration of ``kept`` says the same.
    assert "api-key" in row["kept"]


def test_the_listing_never_carries_the_legacy_env_token(home):
    """The pre-schema ``env`` block carries the token under Claude's own name."""
    _store_raw(
        "legacy",
        _valid(env={"ANTHROPIC_AUTH_TOKEN": "sk-env-token", "ANTHROPIC_BASE_URL": "x"}),
    )
    body = provider_install.listing()
    assert "sk-env-token" not in json.dumps(body)
    row = body["providers"][0]
    assert "env" not in row["entry"]
    assert row["api_key_set"] is True


def test_a_save_over_a_legacy_credential_keeps_it(home):
    """Withholding the legacy spellings costs the round trip nothing."""
    _store_raw(
        "legacy",
        _valid(**{"api-key": "sk-legacy-secret", "env": {"ANTHROPIC_AUTH_TOKEN": "t"}}),
    )
    posted = json.loads(json.dumps(provider_install.listing()["providers"][0]["entry"]))
    assert provider_install.validate("legacy", posted) == []
    provider_install.save("legacy", posted)
    entry = store.load()["providers"]["legacy"]
    assert entry["api-key"] == "sk-legacy-secret"
    assert entry["env"] == {"ANTHROPIC_AUTH_TOKEN": "t"}


def test_a_new_key_drops_the_legacy_hyphen_spelling(home):
    """One secret, two spellings: a save that writes ``api_key`` stores one copy.

    ``provider_spec.from_entry`` prefers ``api_key``, so the ``api-key`` such a
    save used to keep was never read again -- replaced as far as the launcher is
    concerned and still on disk as a second copy of the secret.
    """
    previous = _valid(**{"api-key": "sk-legacy-secret"})
    merged = provider_install.merge_entry(previous, _valid(api_key="sk-typed"))
    assert "api-key" not in merged
    assert merged["api_key"] == "sk-typed"


def test_a_save_that_names_no_key_keeps_the_legacy_hyphen_spelling(home):
    """The preservation rule still stands -- this narrows it, it does not remove it.

    The form never shows ``api-key``, and a control that does not exist cannot
    be cleared, so a save that names no key must leave the stored one alone.
    """
    previous = _valid(**{"api-key": "sk-legacy-secret"})
    # ``app.js`` omits a blank input rather than posting an empty string; a
    # whitespace value is not a key either, so neither case supersedes anything.
    for entry in (_valid(), _valid(api_key="   ")):
        merged = provider_install.merge_entry(previous, entry)
        assert merged["api-key"] == "sk-legacy-secret"


def test_a_blank_key_does_not_shadow_the_stored_one(home):
    """An API caller's blank key means "no key", not "clear the stored one".

    ``out.update(new)`` stores the blank verbatim and ``from_entry`` reads
    ``api_key`` first, so the entry held the real key and the launcher read
    nothing. The page cannot produce this save -- ``app.js`` leaves a blank
    input out -- but the write path is reachable without the page.
    """
    previous = _valid(api_key="sk-stored")
    for blank in ("", "   "):
        merged = provider_install.merge_entry(previous, _valid(api_key=blank))
        assert merged["api_key"] == "sk-stored"


def test_a_blank_key_leaves_the_legacy_spelling_readable(home):
    """With no ``api_key``, ``from_entry`` falls back to ``api-key``.

    The entry this save used to produce held both spellings and read ``None``:
    the blank shadowed the only copy of the secret.
    """
    previous = _valid(**{"api-key": "sk-legacy-secret"})
    merged = provider_install.merge_entry(previous, _valid(api_key="   "))
    assert "api_key" not in merged
    assert merged["api-key"] == "sk-legacy-secret"
    assert provider_spec.from_entry(merged, "demo").api_key == "sk-legacy-secret"


def test_an_api_save_with_a_blank_key_leaves_one_spelling(home):
    """The write path, not only the rule: save and read the file back."""
    _store_raw("legacy", _valid(**{"api-key": "sk-legacy-secret"}))
    provider_install.save("legacy", _valid(api_key="   "))
    entry = store.load()["providers"]["legacy"]
    assert "api_key" not in entry
    assert entry["api-key"] == "sk-legacy-secret"
    assert provider_spec.from_entry(entry, "legacy").api_key == "sk-legacy-secret"


def test_a_save_that_names_a_key_leaves_the_legacy_env_block_alone(home):
    """``env`` is not this credential's spelling -- it can hold other variables."""
    previous = _valid(env={"ANTHROPIC_AUTH_TOKEN": "t", "ANTHROPIC_BASE_URL": "x"})
    merged = provider_install.merge_entry(previous, _valid(api_key="sk-typed"))
    assert merged["env"] == {"ANTHROPIC_AUTH_TOKEN": "t", "ANTHROPIC_BASE_URL": "x"}


def test_the_page_round_trip_leaves_one_copy_of_the_secret(home):
    """The form's save over an unmigrated entry is where the two copies met."""
    _store_raw("legacy", _valid(**{"api-key": "sk-legacy-secret"}))
    posted = json.loads(json.dumps(provider_install.listing()["providers"][0]["entry"]))
    posted["api_key"] = "sk-typed"
    assert provider_install.validate("legacy", posted) == []
    provider_install.save("legacy", posted)
    entry = store.load()["providers"]["legacy"]
    assert "api-key" not in entry
    assert entry["api_key"] == "sk-typed"


def test_an_entry_with_no_credential_reports_none_stored(home):
    provider_install.save("demo", _valid())
    assert provider_install.listing()["providers"][0]["api_key_set"] is False


def test_the_listing_does_not_ship_the_harness_environment(home):
    """``harness_options.claude.env`` can hold a token; the page draws no control for it.

    It is withheld from the payload and put back by the merge, so withholding it
    costs the round trip nothing -- the same arrangement as ``api_key``.
    """
    provider_install.save(
        "demo",
        _valid(
            harness_options={
                "claude": {
                    "model_tag": "tag",
                    "env": {"ANTHROPIC_AUTH_TOKEN": "sk-env-secret"},
                }
            }
        ),
    )
    body = provider_install.listing()
    assert "sk-env-secret" not in json.dumps(body)
    posted = json.loads(json.dumps(body["providers"][0]["entry"]))
    assert "env" not in (posted.get("harness_options") or {}).get("claude", {})
    provider_install.save("demo", posted)
    options = store.load()["providers"]["demo"]["harness_options"]
    assert options["claude"]["env"] == {"ANTHROPIC_AUTH_TOKEN": "sk-env-secret"}
    assert options["claude"]["model_tag"] == "tag"


def test_an_entry_the_listing_emitted_can_be_saved_back(home):
    """A row's ``entry`` is what the page posts back, so it must be storable.

    ``app.js`` fills the form from ``row.entry`` and sends that entry to
    ``POST /api/providers``. Whatever the listing adds to it for the page's own
    use therefore becomes a field the server is asked to store: when
    ``api_key_set`` was carried inside the entry, every save over an installed
    provider was refused with ``unknown field(s): api_key_set``. This is the
    round trip over the payload the listing actually emits.
    """
    provider_install.save(
        "demo",
        _valid(
            api_key="sk-stored",
            routing={"order": ["CoreWeave"]},
            harness_options={"claude": {"model_tag": "tag", "env": {"A": "1"}}},
        ),
    )
    row = provider_install.listing()["providers"][0]
    posted = json.loads(json.dumps(row["entry"]))  # what the page sends
    assert provider_install.validate("demo", posted) == []
    provider_install.save("demo", posted)
    entry = store.load()["providers"]["demo"]
    assert entry["api_key"] == "sk-stored"
    assert entry["routing"] == {"order": ["CoreWeave"]}
    assert entry["harness_options"]["claude"]["env"] == {"A": "1"}


def test_the_page_and_the_server_agree_on_which_keys_the_form_owns(home):
    """``PROVIDER_FORM_FIELDS`` (app.js) and ``FORM_FIELDS`` (this module) are one list twice.

    A key the page draws but the server does not count as drawn is kept stale
    over the value the person just edited; a key the server counts as drawn but
    the page never draws is deleted by a save. Neither shows up in a test of
    either side alone -- the same mirror defect ``routing``/``dynamic`` were.
    """
    import re

    root = Path(__file__).resolve().parents[1]
    source = (root / "src" / "claude_launcher" / "web" / "static" / "app.js").read_text(
        encoding="utf-8"
    )
    block = source.split("const PROVIDER_FORM_FIELDS = [", 1)[1].split("];", 1)[0]
    drawn = re.findall(r'\{ key: "([^"]+)"', block)
    assert drawn, "PROVIDER_FORM_FIELDS moved or changed shape"
    assert {key.split(".")[0] for key in drawn} == set(provider_install.FORM_FIELDS)


def test_the_listing_names_the_keys_it_is_not_drawing(home):
    provider_install.save("demo", _valid(routing={"order": ["A"]}, dynamic=True))
    body = provider_install.listing()
    assert body["providers"][0]["kept"] == ["dynamic", "routing"]
    assert "routing" not in body["fields"]["form_fields"]


# --------------------------------------------------------------------------- #
# every shape this machine runs
# --------------------------------------------------------------------------- #
SHAPES = [
    # anthropic-only (a company gateway, a vendor's official endpoint)
    {"endpoints": {"anthropic": "https://api.deepseek.com/anthropic"},
     "models": {"default": "deepseek-flash", "small": "deepseek-flash"}},
    # openai-only
    {"endpoints": {"openai": "https://api.example.com/v1"},
     "models": {"default": "owner/model"}},
    # both protocols, a million-token window and the tag that goes with it
    {"endpoints": {"anthropic": "https://apis.opengateway.ai",
                   "openai": "https://apis.opengateway.ai/v1"},
     "models": {"default": "deepseek/deepseek-v4.1-flash-ultrafast",
                "small": "deepseek/deepseek-v4.1-flash-ultrafast",
                "large": "deepseek/deepseek-v4.1-flash-ultrafast",
                "xlarge": "deepseek/deepseek-v4.1-flash-ultrafast",
                "subagent": "deepseek/deepseek-v4.1-flash-ultrafast"},
     "context_window": 1000000,
     "auto_compact_at": 900000,
     "harness_options": {"claude": {"model_tag": ""}}},
    # a key in the file, the sticky-session header, a reasoning format
    {"api_key": "sk-test",
     "endpoints": {"openai": "https://api.fireworks.ai/inference/v1"},
     "models": {"default": "accounts/fireworks/models/x"},
     "session_affinity": True,
     "openai_reasoning_format": "openai",
     "reasoning_effort": "high"},
    # a session header plus the credential moved to x-api-key
    {"endpoints": {"anthropic": "https://opencode.example.com"},
     "models": {"default": "claude-sonnet-5-5"},
     "session_header": "x-opencode-session",
     "anthropic_auth_header": "x-api-key"},
    # a policy-only provider: no endpoint, an allow-list
    {"allowed_harnesses": ["codex"], "service": "custom"},
]


def test_every_installed_shape_round_trips(home):
    for shape in SHAPES:
        # The last shape has no endpoint on purpose: it is a policy-only entry
        # (``allowed_harnesses``), the shape this machine runs for claude,
        # codex and devin. Every other shape is a backend.
        assert provider_install.validate("shape", shape) == [], shape
    for index, shape in enumerate(SHAPES):
        provider_install.save(f"shape{index}", shape)
    doc = store.load()
    assert doc["providers"]["shape2"]["context_window"] == 1000000
    assert doc["providers"]["shape3"]["session_affinity"] is True
    assert doc["providers"]["shape4"]["session_header"] == "x-opencode-session"
    assert doc["providers"]["shape5"]["allowed_harnesses"] == ["codex"]


# --------------------------------------------------------------------------- #
# connection check
# --------------------------------------------------------------------------- #
def test_openai_providers_are_asked_for_their_model_list(home):
    method, url, headers, body = provider_install.probe_request(
        {"endpoints": {"openai": "https://apis.opengateway.ai/v1"},
         "models": {"default": "m"}},
        "sk-1",
    )
    assert (method, url) == ("GET", "https://apis.opengateway.ai/v1/models")
    assert headers["Authorization"] == "Bearer sk-1"
    assert body is None


def test_anthropic_providers_are_asked_for_one_message(home):
    method, url, headers, body = provider_install.probe_request(
        {"endpoints": {"anthropic": "https://api.deepseek.com/anthropic"},
         "models": {"default": "deepseek-flash"}},
        "sk-2",
    )
    assert (method, url) == ("POST", "https://api.deepseek.com/anthropic/v1/messages")
    assert headers["Authorization"] == "Bearer sk-2"
    assert body["max_tokens"] == 1 and body["model"] == "deepseek-flash"


def test_the_messages_credential_follows_the_entrys_header_choice(home):
    _, _, headers, _ = provider_install.probe_request(
        {"endpoints": {"anthropic": "https://opencode.example.com"},
         "models": {"default": "m"},
         "anthropic_auth_header": "x-api-key"},
        "sk-3",
    )
    assert headers["x-api-key"] == "sk-3"
    assert "Authorization" not in headers


def test_a_base_that_already_ends_in_v1_is_not_doubled(home):
    _, url, _, _ = provider_install.probe_request(
        {"endpoints": {"anthropic": "https://x.example.com/v1"},
         "models": {"default": "m"}},
    )
    assert url == "https://x.example.com/v1/messages"


def test_the_probe_offers_both_protocols_when_the_entry_has_both(home):
    method, url, _, _ = provider_install.probe_request(
        {"endpoints": {"anthropic": "https://x.example.com",
                       "openai": "https://x.example.com/v1"},
         "models": {"default": "m"}},
    )
    assert method == "GET" and url.endswith("/models")


def test_the_probe_sends_the_providers_session_header(home):
    """claunch-lkyhl: a ``session_header`` provider was checked without the
    header the real call sends, so the check reported on a request nobody
    makes. The rules come from :mod:`routing`, which the daemon's own callers
    (rag, observer, briefing) use too."""
    _, _, headers, _ = provider_install.probe_request(
        {"endpoints": {"openai": "https://apis.opengateway.ai/v1"},
         "models": {"default": "m"},
         "session_header": "x-opencode-session"},
        "sk-4",
    )
    assert headers["x-opencode-session"] == provider_install.PROBE_SESSION_ID
    # The check's id is its own: it is not a session, not a briefing, not rag.
    assert provider_install.PROBE_SESSION_ID not in (
        routing.SESSION_HEADER_FALLBACK, "claunch-briefing", "claunch-rag")
    assert headers["Authorization"] == "Bearer sk-4"


def test_the_probe_sends_the_providers_messages_auth_header(home):
    """An ``anthropic_auth_header`` provider read its credential from
    ``x-api-key`` while the check put it in ``Authorization`` -- the form
    reported 401 for an entry whose real call would have worked."""
    _, _, headers, _ = provider_install.probe_request(
        {"endpoints": {"anthropic": "https://opencode.example.com"},
         "models": {"default": "m"},
         "anthropic_auth_header": "x-api-key"},
        "sk-5",
    )
    assert headers["x-api-key"] == "sk-5"
    assert "Authorization" not in headers


def test_the_probe_applies_no_rules_a_plain_entry_does_not_ask_for(home):
    _, _, headers, _ = provider_install.probe_request(
        {"endpoints": {"openai": "https://x.example.com/v1"},
         "models": {"default": "m"}},
        "sk-6",
    )
    assert sorted(headers) == ["Accept", "Authorization"]


def test_the_probe_reports_a_malformed_rule_as_a_refusal(home):
    with pytest.raises(provider_install.InstallError):
        provider_install.probe_request(
            {"endpoints": {"openai": "https://x.example.com/v1"},
             "models": {"default": "m"},
             "session_header": "not a header name"},
            "sk-7",
        )


# --------------------------------------------------------------------------- #
# the daemon routes
# --------------------------------------------------------------------------- #
class _Request:
    def __init__(self, payload=None):
        self._payload = payload

    async def json(self):
        if self._payload is None:
            raise ValueError("no body")
        return self._payload


def _call(handler, payload=None):
    resp = asyncio.run(handler(_Request(payload)))
    return resp.status, json.loads(resp.text)


def test_get_lists_providers_presets_and_profiles(home):
    _write_preset(provider_presets.directory(), "gateway", GOOD_PRESET)
    store.update(lambda doc: doc.setdefault("providers", {}).update({"demo": _valid()}))
    status, body = _call(api.h_providers)
    assert status == 200
    assert [row["name"] for row in body["providers"]] == ["demo"]
    assert [row["name"] for row in body["presets"]] == ["gateway"]
    assert "roles" in body["fields"] and "anthropic_auth_header" in body["fields"]["fields"]


def test_post_saves_and_answers_with_the_fresh_listing(home):
    status, body = _call(api.h_providers_save, {"name": "demo", "entry": _valid()})
    assert status == 200
    assert [row["name"] for row in body["providers"]] == ["demo"]
    assert store.load()["providers"]["demo"]["models"]["default"] == "some/model"


def test_post_refuses_a_typo_with_400_and_writes_nothing(home):
    status, body = _call(api.h_providers_save, {"name": "demo", "entry": _valid()})
    assert status == 200
    before = _sha(_config_bytes())
    status, body = _call(
        api.h_providers_save,
        {"name": "bad", "entry": {"endpionts": {"openai": "https://x.example.com"}}},
    )
    assert status == 400
    assert "endpionts" in body["error"]
    assert _sha(_config_bytes()) == before


def test_post_rejects_a_non_object_entry(home):
    status, body = _call(api.h_providers_save, {"name": "demo", "entry": "nope"})
    assert status == 400
    assert "entry" in body["error"]


def test_check_reports_without_saving(home, monkeypatch):
    seen = {}

    async def fake_probe(entry, api_key=None):
        seen["entry"] = entry
        seen["api_key"] = api_key
        return {"ok": False, "status": 401, "url": "https://x.example.com/v1/models",
                "detail": "HTTP 401: bad key", "elapsed_ms": 3}

    monkeypatch.setattr(provider_install, "probe", fake_probe)
    status, body = _call(
        api.h_providers_check,
        {"entry": _valid(api_key="sk-form"), "profile": None},
    )
    assert status == 200
    assert body["ok"] is False and body["status"] == 401
    assert seen["api_key"] == "sk-form"
    assert body["authenticated"] is True
    assert "demo" not in (store.load().get("providers") or {}), "a check must not write"


def test_check_uses_a_profile_token_when_the_entry_has_no_key(home, monkeypatch):
    from claude_launcher import credentials

    profile = create_profile("work")
    credentials.save_token(profile, "sk-from-profile")
    seen = {}

    async def fake_probe(entry, api_key=None):
        seen["api_key"] = api_key
        return {"ok": True, "status": 200, "url": "", "detail": "HTTP 200",
                "elapsed_ms": 1}

    monkeypatch.setattr(provider_install, "probe", fake_probe)
    status, body = _call(api.h_providers_check, {"entry": _valid(), "profile": "work"})
    assert status == 200
    assert seen["api_key"] == "sk-from-profile"
    assert body["token_source"] == "profile work token"


def test_check_can_name_a_stored_provider(home, monkeypatch):
    provider_install.save("demo", _valid())
    seen = {}

    async def fake_probe(entry, api_key=None):
        seen["entry"] = entry
        return {"ok": True, "status": 200, "url": "", "detail": "HTTP 200",
                "elapsed_ms": 1}

    monkeypatch.setattr(provider_install, "probe", fake_probe)
    status, body = _call(api.h_providers_check, {"name": "demo"})
    assert status == 200
    assert seen["entry"]["models"]["default"] == "some/model"
    status, body = _call(api.h_providers_check, {"name": "nope"})
    assert status == 404
