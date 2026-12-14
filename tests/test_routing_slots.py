"""Routing slots (claunch-cvife.1): declaration, settings, the usability
filter, the three strategies, inherit, tier renames, the delegate-setting
migration, the API and the CLI."""

from __future__ import annotations

import asyncio
import json
import random
import time

import pytest

from claude_launcher import cli, profile_usage, store
from claude_launcher.cflow2 import frontend
from claude_launcher.daemon import api, delayed_sweep, model_tiers, routing_slots as rs
from claude_launcher.profile import create as create_profile

DELEGATE = "improv-worker-v2/delegate"
REVIEWER = "improv-worker-v2/reviewer"
WATCH = "improv-leader-v2/sweep-watch"


def _profiles(*names: str) -> None:
    def _mutate(doc: dict) -> None:
        doc.setdefault("providers", {})["ds"] = {
            "api_key": "k",
            "endpoints": {"anthropic": "https://ds.example.com"},
            "models": {"default": "ds4", "small": "ds4", "large": "ds4-pro"},
        }

    store.update(_mutate)
    for name in names:
        prof = create_profile(name)
        store.set_profile_field(prof.name, "provider", "ds")


def _tiers(*tiers, active=None) -> None:
    model_tiers.save({"version": 1, "tiers": list(tiers), "active": active or {}})


def _spent(name="5h"):
    return {"windows": [{"name": name, "utilization": 100.0}]}


def _peek(spent: set):
    """A cache stub: the profiles in ``spent`` read as a spent window."""
    def peek(selector: str):
        return _spent() if selector.split(":", 1)[0] in spent else None
    return peek


DECL_SESSION = {"default": "session"}
DECL_DS4 = {"default": {"profile": "ds4", "model": "small"}}


# --- declaration (the yaml schema) --------------------------------------------

def _flow(slots: str, inputs: str = "  route: {type: string, default: ''}\n") -> str:
    return ("cflow: 2\nname: slotty\ninputs:\n" + inputs
            + "nodes:\n  work: {prompt: work}\nbody: [work]\n"
            + "routing_slots:\n" + slots)


def test_a_declared_slot_is_normalized_into_the_chart_meta():
    chart = frontend.compile_text(_flow(
        "  child:\n    label: Child\n    input: route\n"
        "    default: {profile: ds4, model: small}\n"))
    assert chart.meta["routing_slots"] == {"child": {
        "label": "Child", "help": "", "input": "route", "model": True,
        "default": {"profile": "ds4", "model": "small"}}}


def test_a_slot_without_a_default_is_the_spawning_session():
    chart = frontend.compile_text(_flow("  child: {label: Child, model: false}\n"))
    assert chart.meta["routing_slots"]["child"]["default"] == "session"
    assert chart.meta["routing_slots"]["child"]["model"] is False


@pytest.mark.parametrize("slots, needle", [
    ("  Bad_Name: {label: x}\n", "bad slot name"),
    ("  child: {help: x}\n", "label is required"),
    ("  child: {label: x, input: nope}\n", "is not a declared input"),
    ("  child: {label: x, model: maybe}\n", "model must be true or false"),
    ("  child: {label: x, default: {}}\n", "name a profile, a model, or 'session'"),
    # a harness without a profile says nothing about which profile it is on,
    # even when a model is fixed
    ("  child: {label: x, default: {harness: codex}}\n",
     "name a profile, a model, or 'session'"),
    ("  child: {label: x, default: {model: large, harness: codex}}\n",
     "a profile is required to name a harness"),
    ("  child: {label: x, default: {profile: '', model: ''}}\n",
     "name a profile, a model, or 'session'"),
    ("  child: {label: x, default: elsewhere}\n", "default must be 'session'"),
    ("  child: {label: x, colour: red}\n", "colour"),
])
def test_a_bad_declaration_is_refused(slots, needle):
    with pytest.raises(frontend.FrontendError) as exc:
        frontend.compile_text(_flow(slots))
    assert needle in str(exc.value)


def test_a_default_may_fix_only_the_model():
    # claunch-diyqv: {model: large} is "this session's own profile, large
    # tier". The profile is left out on purpose -- the reviewer slot keeps
    # whatever profile the spawning session runs.
    chart = frontend.compile_text(_flow("  child: {label: Child, default: {model: large}}\n"))
    assert chart.meta["routing_slots"]["child"]["default"] == {"model": "large"}


def test_a_slot_input_must_be_a_string_input():
    with pytest.raises(frontend.FrontendError) as exc:
        frontend.compile_text(_flow("  child: {label: x, input: route}\n",
                                    inputs="  route: {type: bool, default: false}\n"))
    assert "must be a string input" in str(exc.value)


def test_the_three_first_slots_are_declared_by_the_packaged_workflows(home):
    declared = rs.declared()
    assert {DELEGATE, REVIEWER, WATCH} <= set(declared)
    assert declared[DELEGATE]["default"] == {"profile": "ds4", "model": "small"}
    assert declared[DELEGATE]["input"] == "delegate_route"
    # claunch-diyqv: the reviewer keeps the spawning session's profile and
    # fixes the model tier, so a review runs on a large-tier model by default.
    assert declared[REVIEWER]["default"] == {"model": "large"}
    assert declared[REVIEWER]["model"] is True
    assert declared[REVIEWER]["input"] == "reviewer_route"
    assert declared[WATCH]["default"] == "session"


# --- the run input -------------------------------------------------------------

@pytest.mark.parametrize("value, want", [
    ("", None),
    ("  ", None),
    ("tier:economy", {"tier": "economy"}),
    ("ds4", {"profile": "ds4", "harness": "", "model": ""}),
    ("work:codex", {"profile": "work", "harness": "codex", "model": ""}),
    ("ds4@small", {"profile": "ds4", "harness": "", "model": "small"}),
    ("work:codex@large", {"profile": "work", "harness": "codex", "model": "large"}),
])
def test_a_selection_parses(value, want):
    assert rs.parse_selection(value) == want


@pytest.mark.parametrize("value", ["tier:", "tier:Bad Id", ":codex", "@small"])
def test_a_shapeless_selection_is_refused(value):
    with pytest.raises(rs.SlotError):
        rs.parse_selection(value)


def test_selection_error_checks_the_tier_and_the_profile(home):
    _profiles("a")
    _tiers({"id": "economy", "entries": [{"profile": "a"}]})
    assert rs.selection_error("tier:economy") is None
    assert "does not exist" in rs.selection_error("tier:heavy")
    assert rs.selection_error("a@small") is None
    assert "does not exist" in rs.selection_error("ghost")
    assert rs.choices()[:1] == ["tier:economy"] and "a" in rs.choices()


# --- the usability filter -------------------------------------------------------

def test_a_spent_window_is_found_and_a_passed_reset_is_not_spent():
    now = time.time()
    assert rs.spent_window(_spent("weekly"), now) == "weekly"
    assert rs.spent_window({"windows": [{"name": "5h", "utilization": 40.0}]}, now) == ""
    assert rs.spent_window(None, now) == ""
    passed = {"windows": [{"name": "5h", "utilization": 100.0, "resets_at": now - 60}]}
    assert rs.spent_window(passed, now) == ""
    future = {"windows": [{"name": "5h", "utilization": 100.0,
                           "resets_at": "2999-01-01T00:00:00Z"}]}
    assert rs.spent_window(future, now) == "5h"


def test_an_entry_is_unusable_when_it_is_invalid_or_its_cached_quota_is_spent(home):
    _profiles("a", "b")
    doc = store.load()
    assert rs.unusable({"profile": "a"}, doc, peek=_peek(set())) == ""
    assert "quota spent" in rs.unusable({"profile": "a"}, doc, peek=_peek({"a"}))
    assert "does not exist" in rs.unusable({"profile": "ghost"}, doc, peek=_peek(set()))


def test_an_unreadable_quota_counts_as_usable(home):
    _profiles("a")

    def broken(_selector):
        raise RuntimeError("cache unreadable")

    assert rs.unusable({"profile": "a"}, store.load(), peek=broken) == ""


def test_peek_reads_only_the_cache(home, monkeypatch):
    calls = []
    monkeypatch.setattr(profile_usage.usage, "fetch",
                        lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(AssertionError))
    _profiles("a")
    # No reading was ever taken: nothing to answer, and no provider call.
    assert profile_usage.peek("a") is None
    assert calls == []


# --- the strategies -------------------------------------------------------------

def _own(strategy, *profiles, active=0):
    return {"mode": "tier", "strategy": strategy, "active": active,
            "entries": [{"profile": p} for p in profiles]}


def test_manual_takes_the_active_entry_and_fails_when_it_is_unusable(home):
    _profiles("a", "b")
    rs.save({DELEGATE: _own("manual", "a", "b", active=1)})
    got = rs.resolve(DELEGATE, decl=DECL_DS4, peek=_peek(set()))
    assert got["ok"] and got["profile"] == "b" and got["source"] == "setting"
    got = rs.resolve(DELEGATE, decl=DECL_DS4, peek=_peek({"b"}))
    assert not got["ok"]
    assert "manual: the active entry 2 is unusable" in got["error"]
    assert [s["profile"] for s in got["skipped"]] == ["b"]


def test_rotation_walks_the_cursor_past_unusable_entries_and_stores_it(home):
    _profiles("a", "b", "c")
    rs.save({DELEGATE: _own("rotation", "a", "b", "c")})
    picks = [rs.resolve(DELEGATE, decl=DECL_DS4, peek=_peek({"b"}))["profile"]
             for _ in range(4)]
    assert picks == ["a", "c", "a", "c"]
    assert rs.load()["cursors"][DELEGATE] == 0


def test_a_preview_does_not_move_the_rotation_cursor(home):
    _profiles("a", "b")
    rs.save({DELEGATE: _own("rotation", "a", "b")})
    for _ in range(3):
        assert rs.resolve(DELEGATE, decl=DECL_DS4, commit=False,
                          peek=_peek(set()))["profile"] == "a"
    assert DELEGATE not in rs.load()["cursors"]


def test_random_picks_only_usable_entries(home):
    _profiles("a", "b", "c")
    rs.save({DELEGATE: _own("random", "a", "b", "c")})
    rng = random.Random(7)
    picks = {rs.resolve(DELEGATE, decl=DECL_DS4, peek=_peek({"a", "c"}), rng=rng)["profile"]
             for _ in range(20)}
    assert picks == {"b"}


@pytest.mark.parametrize("strategy", ["rotation", "random"])
def test_no_usable_entry_fails_with_every_reason(home, strategy):
    _profiles("a", "b")
    rs.save({DELEGATE: _own(strategy, "a", "b")})
    got = rs.resolve(DELEGATE, decl=DECL_DS4, peek=_peek({"a", "b"}))
    assert not got["ok"]
    assert got["error"].startswith("no usable entry: ")
    assert "entry 1 a: quota spent" in got["error"]
    assert "entry 2 b: quota spent" in got["error"]
    assert len(got["skipped"]) == 2


# --- precedence: start input -> setting -> default ------------------------------

def test_with_nothing_set_the_declared_default_answers(home):
    _profiles("ds4")
    got = rs.resolve(DELEGATE, decl=DECL_DS4, peek=_peek(set()))
    assert got["ok"] and got["source"] == "default"
    assert (got["selector"], got["model"]) == ("ds4", "small")


def test_a_default_profile_that_does_not_exist_is_an_error(home):
    got = rs.resolve(DELEGATE, decl=DECL_DS4)
    assert not got["ok"] and "ds4" in got["error"]


def test_a_session_default_answers_no_profile(home):
    got = rs.resolve(REVIEWER, decl=DECL_SESSION)
    assert got["ok"] and got["source"] == "default" and got["profile"] == ""
    assert got["mode"] == rs.DEFAULT_SESSION and got["model"] == ""


def test_a_model_only_default_answers_that_model_and_no_profile(home):
    # claunch-diyqv: {model: large} keeps the spawning session's profile and
    # fixes the tier. No profile is passed, so ``selector`` stays empty -- a
    # spawn that reads selector alone must still see the model.
    got = rs.resolve(REVIEWER, decl={"default": {"model": "large"}})
    assert got["ok"] and got["source"] == "default"
    assert got["mode"] == rs.DEFAULT_SESSION
    assert (got["profile"], got["harness"], got["selector"]) == ("", "", "")
    assert got["model"] == "large"


def test_a_model_only_default_does_not_need_the_profile_to_exist(home):
    # Nothing is resolved against a profile: the tier word is a preset the
    # child's own harness reads. A stale profile name cannot make this fail.
    got = rs.resolve(REVIEWER, decl={"default": {"model": "large"}})
    assert got["ok"] and not got["error"]


def test_the_packaged_reviewer_slot_resolves_to_the_large_tier(home):
    # The declaration the shipped workflow carries, through the real resolve:
    # the value a reviewer spawn gets with no run input and no setting.
    decl = rs.declared()[REVIEWER]
    got = rs.resolve(REVIEWER, decl=decl)
    assert got["ok"] and got["source"] == "default"
    assert (got["selector"], got["model"]) == ("", "large")


def test_the_setting_beats_the_default_and_the_input_beats_both(home):
    _profiles("ds4", "a", "b")
    rs.save({DELEGATE: {"mode": "profile", "profile": "a", "model": "large"}})
    got = rs.resolve(DELEGATE, decl=DECL_DS4)
    assert (got["source"], got["profile"], got["model"]) == ("setting", "a", "large")
    got = rs.resolve(DELEGATE, "b@small", decl=DECL_DS4)
    assert (got["source"], got["profile"], got["model"]) == ("input", "b", "small")


def test_a_bad_input_is_an_error_and_does_not_fall_back(home):
    _profiles("ds4")
    got = rs.resolve(DELEGATE, "tier:", decl=DECL_DS4)
    assert not got["ok"] and got["source"] == "input"


# --- inherit --------------------------------------------------------------------

def test_inherit_follows_the_global_tier_and_its_active_pointer(home):
    _profiles("a", "b")
    _tiers({"id": "economy", "entries": [{"profile": "a"}, {"profile": "b"}]},
           active={"economy": 1})
    rs.save({DELEGATE: {"mode": "inherit", "tier": "economy", "strategy": "manual"}})
    got = rs.resolve(DELEGATE, decl=DECL_DS4, peek=_peek(set()))
    assert (got["mode"], got["tier"], got["profile"]) == ("inherit", "economy", "b")
    # An edit of the global tier is seen without touching the slot.
    _tiers({"id": "economy", "entries": [{"profile": "b"}, {"profile": "a"}]},
           active={"economy": 1})
    assert rs.resolve(DELEGATE, decl=DECL_DS4, peek=_peek(set()))["profile"] == "a"


def test_inherit_rotation_keeps_its_own_cursor_per_tier(home):
    _profiles("a", "b")
    _tiers({"id": "economy", "entries": [{"profile": "a"}, {"profile": "b"}]})
    rs.save({DELEGATE: {"mode": "inherit", "tier": "economy", "strategy": "rotation"}})
    assert rs.resolve(DELEGATE, decl=DECL_DS4, peek=_peek(set()))["profile"] == "a"
    assert rs.load()["cursors"] == {f"{DELEGATE}|tier:economy": 1}


def test_a_tier_start_input_uses_the_slots_strategy(home):
    _profiles("a", "b")
    _tiers({"id": "economy", "entries": [{"profile": "a"}, {"profile": "b"}]})
    rs.save({DELEGATE: _own("rotation", "a")})
    got = rs.resolve(DELEGATE, "tier:economy", decl=DECL_DS4, peek=_peek({"a"}))
    assert (got["source"], got["strategy"], got["profile"]) == ("input", "rotation", "b")


def test_an_inherited_tier_must_exist_when_saved(home):
    with pytest.raises(rs.SlotError, match="does not exist"):
        rs.save({DELEGATE: {"mode": "inherit", "tier": "ghost"}})


def test_renaming_a_tier_moves_the_inherit_and_its_cursor(home):
    _profiles("a")
    _tiers({"id": "economy", "entries": [{"profile": "a"}]})
    rs.save({DELEGATE: {"mode": "inherit", "tier": "economy", "strategy": "rotation"}})
    rs.resolve(DELEGATE, decl=DECL_DS4, peek=_peek(set()))
    model_tiers.save({"version": 1, "tiers": [{"id": "cheap", "entries": [{"profile": "a"}]}],
                      "active": {}}, renames={"economy": "cheap"})
    block = rs.load()
    assert block["slots"][DELEGATE]["tier"] == "cheap"
    assert list(block["cursors"]) == [f"{DELEGATE}|tier:cheap"]


def test_a_rename_without_the_new_id_in_the_block_moves_nothing(home):
    _profiles("a")
    _tiers({"id": "economy", "entries": [{"profile": "a"}]},
           {"id": "heavy", "entries": [{"profile": "a"}]})
    rs.save({DELEGATE: {"mode": "inherit", "tier": "economy"}})
    model_tiers.save({"version": 1, "tiers": [{"id": "economy", "entries": [{"profile": "a"}]}],
                      "active": {}}, renames={"economy": "missing"})
    assert rs.load()["slots"][DELEGATE]["tier"] == "economy"


def test_references_lists_slot_rows_for_inherited_tiers(home):
    _profiles("a")
    _tiers({"id": "economy", "entries": [{"profile": "a"}]})
    rs.save({DELEGATE: {"mode": "inherit", "tier": "economy", "strategy": "random"},
             REVIEWER: _own("manual", "a")})
    rows = model_tiers.references()["economy"]
    assert {"kind": "slot", "name": DELEGATE, "where": "random", "label": DELEGATE} in rows


# --- the session mode (claunch-zys4q): this session's profile, a model role ---

def test_a_session_setting_round_trips(home):
    rs.save({REVIEWER: {"mode": "session", "model": "large"}})
    assert rs.load()["slots"][REVIEWER] == {"mode": "session", "model": "large"}


def test_a_session_setting_answers_no_profile_and_that_model(home):
    _profiles("ds4")
    rs.save({REVIEWER: {"mode": "session", "model": "medium"}})
    got = rs.resolve(REVIEWER, decl={"default": "session"})
    assert got["ok"] and got["source"] == "setting"
    assert got["mode"] == rs.MODE_SESSION
    assert (got["profile"], got["harness"], got["selector"]) == ("", "", "")
    assert got["model"] == "medium"


def test_a_session_setting_beats_the_declared_default_and_the_input_beats_both(home):
    _profiles("a")
    rs.save({REVIEWER: {"mode": "session", "model": "small"}})
    assert rs.resolve(REVIEWER, decl={"default": {"model": "large"}})["model"] == "small"
    got = rs.resolve(REVIEWER, "a@large", decl={"default": "session"})
    assert (got["source"], got["profile"], got["model"]) == ("input", "a", "large")


def test_a_session_setting_with_no_profile_or_harness_is_accepted(home):
    # A mapping that carries profile or harness is refused, but the empty
    # strings a form may send are not a profile: only a non-empty one is.
    rs.save({REVIEWER: {"mode": "session", "model": "large",
                        "profile": "", "harness": ""}})
    assert rs.load()["slots"][REVIEWER] == {"mode": "session", "model": "large"}


@pytest.mark.parametrize("setting, needle", [
    ({"mode": "session"}, "needs a model role"),
    ({"mode": "session", "model": ""}, "needs a model role"),
    ({"mode": "session", "model": "opus"}, "is not a model role"),
    ({"mode": "session", "model": "large", "profile": "a"},
     "session mode takes no 'profile'"),
    ({"mode": "session", "model": "large", "harness": "claude"},
     "session mode takes no 'harness'"),
])
def test_a_bad_session_setting_is_refused(home, setting, needle):
    _profiles("a")
    with pytest.raises(rs.SlotError, match=needle):
        rs.save({REVIEWER: setting})


def test_a_stored_session_word_that_is_no_role_fails_with_its_reason(home):
    # A hand-edited file must not fall through to the declared default: the
    # slot answers with the broken value named, so the card's preview can say
    # what is wrong (the same rule a stale entry follows, claunch-jih5f.1).
    _profiles("ds4")
    rs.save({REVIEWER: {"mode": "session", "model": "large"}})
    store.update(lambda doc: doc["routing_slots"]["slots"][REVIEWER].update(model="gone"))
    got = rs.resolve(REVIEWER, decl={"default": {"model": "small"}})
    assert not got["ok"] and got["source"] == "setting"
    assert "'gone' is not a model role" in got["error"]


def test_the_api_previews_a_session_setting(home):
    _profiles("ds4")
    status, body = _call(api.h_routing_slots_put,
                         {"slots": {REVIEWER: {"mode": "session", "model": "xlarge"}}})
    assert status == 200
    rows = {r["id"]: r for r in body["slots"]}
    preview = rows[REVIEWER]["preview"]
    assert preview["ok"] and preview["source"] == "setting"
    assert (preview["selector"], preview["model"]) == ("", "xlarge")
    assert body["modes"] == list(rs.MODES)


@pytest.mark.parametrize("stored", [{"mode": "session", "model": ""},
                                    {"mode": "session", "model": "   "},
                                    {"mode": "session"}])
def test_a_stored_session_word_that_is_empty_fails_with_its_reason(home, stored):
    # The setting must survive the read even with no model: dropping it in
    # _clean_slot would let resolve answer the declared default, which the
    # issue forbids for an empty value exactly as for a stale one
    # (claunch-zys4q review). ``validate`` refuses to store this, so only a
    # hand-edited file reaches it.
    _profiles("ds4")
    rs.save({REVIEWER: {"mode": "session", "model": "large"}})
    store.update(lambda doc: doc["routing_slots"]["slots"].__setitem__(REVIEWER, dict(stored)))
    assert rs.load()["slots"][REVIEWER] == {"mode": "session", "model": ""}
    got = rs.resolve(REVIEWER, decl={"default": {"model": "small"}})
    assert not got["ok"] and got["source"] == "setting"
    assert "is not a model role" in got["error"]


# --- settings validation ---------------------------------------------------------

@pytest.mark.parametrize("setting, needle", [
    ({"mode": "nope"}, "mode must be one of"),
    ({"mode": "profile"}, "needs a profile"),
    ({"mode": "tier", "entries": []}, "at least one entry"),
    ({"mode": "tier", "strategy": "usage-min", "entries": [{"profile": "a"}]},
     "strategy must be one of"),
    ({"mode": "tier", "entries": [{"profile": "a"}, {"profile": "a"}]}, "duplicate entry"),
    ({"mode": "profile", "profile": "ghost"}, "does not exist"),
])
def test_a_bad_setting_is_refused(home, setting, needle):
    _profiles("a")
    with pytest.raises(rs.SlotError, match=needle):
        rs.save({DELEGATE: setting})


def test_a_bad_slot_id_is_refused(home):
    with pytest.raises(rs.SlotError, match="<workflow>/<slot>"):
        rs.save({"no-slash": {"mode": "profile", "profile": "a"}})


def test_clearing_a_slot_drops_its_cursor(home):
    _profiles("a", "b")
    rs.save({DELEGATE: _own("rotation", "a", "b")})
    rs.resolve(DELEGATE, decl=DECL_DS4, peek=_peek(set()))
    rs.save({DELEGATE: None})
    assert rs.load() == {"version": 1, "slots": {}, "cursors": {}}


# --- migration of the former daemon.delegate_* keys -----------------------------

def test_the_old_delegate_keys_move_once_into_the_slot(home):
    store.update(lambda d: d.setdefault("daemon", {}).update(
        delegate_profile="work", delegate_model="large"))
    assert rs.migrate_once() is True
    doc = store.load()
    assert "delegate_profile" not in doc["daemon"] and "delegate_model" not in doc["daemon"]
    assert rs.load(doc)["slots"][DELEGATE] == {"mode": "profile", "profile": "work",
                                              "model": "large"}
    assert rs.migrate_once() is False


def test_a_model_only_old_setting_keeps_the_builtin_profile(home):
    doc = {"daemon": {"delegate_model": "subagent"}}
    assert rs.migrate_delegate_setting(doc) is True
    assert doc["routing_slots"]["slots"][DELEGATE] == {"mode": "profile", "profile": "ds4",
                                                      "model": "subagent"}


def test_an_existing_slot_setting_wins_over_the_old_keys(home):
    doc = {"daemon": {"delegate_profile": "old"},
           "routing_slots": {"slots": {DELEGATE: {"mode": "profile", "profile": "new"}}}}
    assert rs.migrate_delegate_setting(doc) is True
    assert "delegate_profile" not in doc["daemon"]
    assert doc["routing_slots"]["slots"][DELEGATE]["profile"] == "new"


def test_a_read_without_old_keys_does_not_write(home, monkeypatch):
    writes = []
    monkeypatch.setattr(store, "update", lambda fn: writes.append(fn))
    assert rs.migrate_once() is False and writes == []


def test_the_old_keys_are_not_daemon_defaults_any_more():
    assert "delegate_profile" not in store.DAEMON_DEFAULTS
    assert "delegate_model" not in store.DAEMON_DEFAULTS


# --- the API --------------------------------------------------------------------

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


def test_the_api_lists_declared_slots_with_a_preview(home):
    _profiles("ds4")
    status, body = _call(api.h_routing_slots_get)
    assert status == 200
    rows = {r["id"]: r for r in body["slots"]}
    assert rows[DELEGATE]["setting"] is None
    assert rows[DELEGATE]["preview"]["ok"] and rows[DELEGATE]["preview"]["selector"] == "ds4"
    assert rows[REVIEWER]["preview"]["source"] == "default"
    # claunch-diyqv: the card's preview must carry the model it fixed, or the
    # page cannot show that the default tier is large.
    assert (rows[REVIEWER]["preview"]["selector"], rows[REVIEWER]["preview"]["model"]) == ("", "large")
    assert body["modes"] == list(rs.MODES) and body["strategies"] == list(rs.STRATEGIES)
    assert "ds4" in body["profiles"]


def test_the_api_saves_and_refuses_with_the_reason(home):
    _profiles("ds4", "a")
    status, body = _call(api.h_routing_slots_put,
                         {"slots": {DELEGATE: {"mode": "profile", "profile": "a"}}})
    assert status == 200
    rows = {r["id"]: r for r in body["slots"]}
    assert rows[DELEGATE]["setting"] == {"mode": "profile", "profile": "a"}
    status, body = _call(api.h_routing_slots_put,
                         {"slots": {DELEGATE: {"mode": "inherit", "tier": "ghost"}}})
    assert status == 400 and "does not exist" in body["error"]
    status, _ = _call(api.h_routing_slots_put, {"nope": 1})
    assert status == 400


def test_an_undeclared_setting_is_still_listed_so_it_can_be_cleared(home):
    _profiles("a")
    rs.save({"gone-flow/child": {"mode": "profile", "profile": "a"}})
    _status, body = _call(api.h_routing_slots_get)
    [row] = [r for r in body["slots"] if r["id"] == "gone-flow/child"]
    assert row["undeclared"] is True


def test_the_old_delegate_setting_route_is_gone():
    assert not hasattr(api, "h_delegate_setting_get")
    assert not hasattr(api, "h_delegate_setting_set")


# --- the CLI --------------------------------------------------------------------

def test_cli_resolve_exit_codes(home, capsys):
    _profiles("ds4", "a")
    assert cli.main(["route-slot", "resolve", DELEGATE, "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["selector"] == "ds4" and out["model"] == "small"
    assert cli.main(["route-slot", "resolve", DELEGATE, "--input", "ghost"]) == 1
    assert "no route" in capsys.readouterr().err
    assert cli.main(["route-slot", "resolve", "nope/slot"]) == 2
    assert "declares routing slot" in capsys.readouterr().err


def test_cli_resolve_dry_run_keeps_the_cursor(home, capsys):
    _profiles("a", "b")
    rs.save({DELEGATE: _own("rotation", "a", "b")})
    assert cli.main(["route-slot", "resolve", DELEGATE, "--dry-run", "--json"]) == 0
    assert DELEGATE not in rs.load()["cursors"]
    assert cli.main(["route-slot", "resolve", DELEGATE, "--json"]) == 0
    assert rs.load()["cursors"][DELEGATE] == 1


def test_cli_list_shows_every_declared_slot(home, capsys):
    assert cli.main(["route-slot", "list", "--json"]) == 0
    ids = {row["id"] for row in json.loads(capsys.readouterr().out)}
    assert {DELEGATE, REVIEWER, WATCH} <= ids


# --- the sweep watcher -----------------------------------------------------------

def test_the_sweep_watcher_takes_its_slot_setting(home):
    assert delayed_sweep.watch_route() == {}
    _profiles("a")
    rs.save({WATCH: {"mode": "profile", "profile": "a", "model": "small"}})
    assert delayed_sweep.watch_route() == {"profile": "a", "model": "small"}


def test_an_unresolvable_watcher_slot_falls_back_to_the_leaders_profile(home, monkeypatch):
    _profiles("a")
    rs.save({WATCH: _own("manual", "a")})
    monkeypatch.setattr(rs, "_default_peek", lambda _s: _spent())
    assert delayed_sweep.watch_route() == {}
