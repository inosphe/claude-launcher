"""Agent-initiated spawning: the policy, the session tree, and who commands whom.

Split from the mesh tests on purpose — the tree is a property of *sessions*
and holds whether or not a mesh exists. What the tree does to messaging lives
in ``test_member_graph.py``.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from pathlib import Path

import pytest

from claude_launcher import lineage, profile, spawn, store, workspaces, worktree
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import ManagerError, SessionManager

pytestmark = pytest.mark.usefixtures("home")


PARENT = {
    "name": "lead",
    "harness": "py",
    "profile": "work",
    "cwd": "/tmp/project",
    "args": ["--flag"],
    "env": {"A": "1"},
    "effort": None,
}


@pytest.fixture(autouse=True)
def _profile_owned_harnesses():
    """Every parent snapshot starts from a real profile-owned harness."""
    store.update(
        lambda doc: doc.setdefault("harnesses", {}).update(
            {"py": {"command": "python"}}
        )
    )
    work = profile.create("work")
    lineage.set_harness(work, "py")
    profile.create("talk")  # the historical/default Claude harness


def _policy(**overrides) -> spawn.SpawnPolicy:
    if overrides:
        store.update(lambda doc: doc.update({"spawn": overrides}))
    return spawn.SpawnPolicy.load()


# --------------------------------------------------------------------------- #
# what a child inherits
# --------------------------------------------------------------------------- #
def test_child_inherits_everything_that_decides_what_runs():
    child = spawn.check(_policy(), {}, parent=PARENT, depth=0, children=0)
    assert child == {
        "harness": "py",
        "profile": "work",
        "cwd": "/tmp/project",
        "args": ["--flag"],
        "model": None,
        "effort": None,
        "env": {"A": "1"},
        "borrow": None,
        "null_token": False,
    }


@pytest.mark.parametrize(
    "field, value, gate",
    [
        ("profile", "other", "profile"),
        ("cwd", "/tmp/elsewhere", "cwd"),
        ("args", ["--yolo"], "args"),
        ("effort", "high", "args"),
        ("env", {"TOKEN": "x"}, "env"),
    ],
)
def test_gated_fields_are_refused_by_default(field, value, gate):
    with pytest.raises(spawn.SpawnDenied) as exc:
        spawn.check(_policy(), {field: value}, parent=PARENT, depth=0, children=0)
    # The message has to name the key that would allow it: an agent that is
    # told only "denied" will retry the same call.
    assert f"spawn.allow_{gate}" in str(exc.value)


def test_an_unlocked_field_is_taken_from_the_request():
    policy = _policy(allow_cwd=True)
    child = spawn.check(
        policy, {"cwd": "/tmp/elsewhere"}, parent=PARENT, depth=0, children=0
    )
    assert child["cwd"] == "/tmp/elsewhere"
    assert child["profile"] == "work"  # still inherited


def test_model_inherits_and_uses_the_args_policy_for_override_and_clear():
    parent = {**PARENT, "model": "luna"}
    inherited = spawn.check(
        _policy(), {}, parent=parent, depth=0, children=0
    )
    assert inherited["model"] == "luna"

    with pytest.raises(spawn.SpawnDenied, match="spawn.allow_args"):
        spawn.check(
            _policy(), {"model": "terra"}, parent=parent, depth=0, children=0
        )

    policy = _policy(allow_args=True)
    changed = spawn.check(
        policy, {"model": "terra"}, parent=parent, depth=0, children=0
    )
    cleared = spawn.check(
        policy, {"model": ""}, parent=parent, depth=0, children=0
    )
    assert changed["model"] == "terra"
    assert cleared["model"] is None
    assert "model" in spawn.capabilities(policy, depth=0, children=0)["may_choose"]


def test_effort_inherits_and_uses_the_args_policy_for_override_and_clear():
    parent = {**PARENT, "effort": "medium"}
    inherited = spawn.check(
        _policy(), {}, parent=parent, depth=0, children=0
    )
    assert inherited["effort"] == "medium"

    with pytest.raises(spawn.SpawnDenied, match="spawn.allow_args"):
        spawn.check(
            _policy(), {"effort": "high"}, parent=parent, depth=0, children=0
        )

    policy = _policy(allow_args=True)
    changed = spawn.check(
        policy, {"effort": "high"}, parent=parent, depth=0, children=0
    )
    cleared = spawn.check(
        policy, {"effort": ""}, parent=parent, depth=0, children=0
    )
    assert changed["effort"] == "high"
    assert cleared["effort"] is None
    assert "effort" in spawn.capabilities(policy, depth=0, children=0)["may_choose"]


def test_env_is_merged_over_the_parents_not_replaced():
    policy = _policy(allow_env=True)
    child = spawn.check(
        policy, {"env": {"B": "2"}}, parent=PARENT, depth=0, children=0
    )
    assert child["env"] == {"A": "1", "B": "2"}


# --------------------------------------------------------------------------- #
# person_fields: a person's launch (fleet, Spec page) picks profile/model
# --------------------------------------------------------------------------- #
def test_person_fields_lift_only_the_profile_model_and_effort_gates():
    """The daemon's own keyword (api.spawn_child_as_person): profile, model
    and effort pass a closed policy; args and the rest still do not, and a
    request field of the same name is not the keyword."""
    policy = _policy()
    with pytest.raises(spawn.SpawnDenied, match="allow_profile"):
        spawn.check(policy, {"profile": "talk"}, parent=PARENT, depth=0, children=0)
    child = spawn.check(policy, {"profile": "talk", "model": "opus"}, parent=PARENT,
                        depth=0, children=0, person_fields=True)
    assert (child["profile"], child["model"]) == ("talk", "opus")
    with pytest.raises(spawn.SpawnDenied):
        spawn.check(policy, {"args": ["--x"]}, parent=PARENT, depth=0, children=0,
                    person_fields=True)
    with pytest.raises(spawn.SpawnDenied):
        spawn.check(policy, {"profile": "talk", "person_fields": True}, parent=PARENT,
                    depth=0, children=0)


# --------------------------------------------------------------------------- #
# auth: borrow shares profile's gate, null has none
# --------------------------------------------------------------------------- #
def test_borrow_is_gated_behind_allow_profile():
    """Same gate as profile because it is the same question — whose login
    does the child hold. The denial names the key that grants it."""
    with pytest.raises(spawn.SpawnDenied) as exc:
        spawn.check(
            _policy(), {"borrow": "lender"}, parent=PARENT, depth=0, children=0
        )
    assert "spawn.allow_profile" in str(exc.value)


def test_an_unlocked_borrow_travels_and_replaces_inherited_tokenlessness():
    policy = _policy(allow_profile=True)
    parent = {**PARENT, "null_token": True}
    child = spawn.check(
        policy, {"borrow": "lender"}, parent=parent, depth=0, children=0
    )
    assert child["borrow"] == "lender"
    assert child["null_token"] is False


def test_null_is_never_gated_and_replaces_an_inherited_borrow():
    """--null takes a credential away rather than granting one, so the
    shipped (all-locked) policy still allows it."""
    parent = {**PARENT, "borrow": "lender"}
    child = spawn.check(
        _policy(), {"null_token": True}, parent=parent, depth=0, children=0
    )
    assert child["null_token"] is True
    assert child["borrow"] is None


def test_a_child_authenticates_the_way_its_parent_does():
    parent = {**PARENT, "borrow": "lender"}
    child = spawn.check(_policy(), {}, parent=parent, depth=0, children=0)
    assert child["borrow"] == "lender"


def test_a_harness_swap_drops_the_inherited_runtime_and_auth_settings():
    """An OAuth harness cannot inherit a shared-token arrangement over a
    field nobody in the request named."""
    codex = profile.create("codex-profile")
    lineage.set_harness(codex, "codex")
    policy = _policy(allow_profile=True)
    parent = {
        **PARENT, "borrow": "lender", "null_token": False,
        "model": "opus", "effort": "high",
    }
    child = spawn.check(
        policy, {"profile": "codex-profile"}, parent=parent, depth=0, children=0
    )
    assert child["borrow"] is None
    assert child["null_token"] is False
    assert child["model"] is None
    assert child["effort"] is None


def test_an_explicit_api_key_profile_and_base_borrow_travel_together():
    policy = _policy(allow_profile=True)
    child = spawn.check(
        policy,
        {"profile": "talk:pi", "borrow": "work"},
        parent=PARENT,
        depth=0,
        children=0,
    )
    assert child["profile"] == "talk:pi"
    assert child["harness"] == "pi"
    assert child["borrow"] == "work"
    assert child["null_token"] is False


# --------------------------------------------------------------------------- #
# workspace: the directory as a pick, not a spelling
# --------------------------------------------------------------------------- #
def test_a_workspace_resolves_to_the_directory_it_names(tmp_path):
    """And with the stock policy: this is the one unlock that starts open,
    because it offers a list the user vouched for rather than a value the
    agent invents."""
    ws = tmp_path / "hq"
    ws.mkdir()
    workspaces.add(str(ws), name="hq")
    child = spawn.check(
        _policy(), {"workspace": "hq"}, parent=PARENT, depth=0, children=0
    )
    assert child["cwd"] == str(ws.resolve())
    assert child["profile"] == "work"  # only the directory moved


def test_an_empty_registry_leaves_nothing_to_choose(tmp_path):
    """What makes the open default safe: with no workspace registered there
    is no directory an agent can name, so the child stays where its parent
    is whatever it asks for."""
    child = spawn.check(_policy(), {}, parent=PARENT, depth=0, children=0)
    assert child["cwd"] == PARENT["cwd"]
    with pytest.raises(spawn.SpawnDenied) as exc:
        spawn.check(
            _policy(), {"workspace": "hq"}, parent=PARENT, depth=0, children=0
        )
    assert "(none)" in str(exc.value)


def test_the_open_default_can_still_be_shut(tmp_path):
    """A fleet that registered its workspaces for the browser, not for its
    agents, turns the one open unlock off."""
    ws = tmp_path / "hq"
    ws.mkdir()
    workspaces.add(str(ws), name="hq")
    with pytest.raises(spawn.SpawnDenied) as exc:
        spawn.check(
            _policy(allow_workspace=False),
            {"workspace": "hq"},
            parent=PARENT,
            depth=0,
            children=0,
        )
    assert "spawn.allow_workspace" in str(exc.value)


def test_a_workspace_may_also_be_named_by_its_path(tmp_path):
    """Both spellings are what a caller has in hand — the name the listing
    printed, or the path its shell completed."""
    ws = tmp_path / "hq"
    ws.mkdir()
    workspaces.add(str(ws), name="hq")
    child = spawn.check(
        _policy(),
        {"workspace": str(ws)},
        parent=PARENT,
        depth=0,
        children=0,
    )
    assert child["cwd"] == str(ws.resolve())


def test_an_unregistered_workspace_is_refused_with_the_registered_ones(tmp_path):
    """The refusal an agent can act on: it cannot see the registry, so being
    told only 'no' leaves it guessing at names."""
    ws = tmp_path / "hq"
    ws.mkdir()
    workspaces.add(str(ws), name="hq")
    with pytest.raises(spawn.SpawnDenied) as exc:
        spawn.check(
            _policy(),
            {"workspace": "somewhere-else"},
            parent=PARENT,
            depth=0,
            children=0,
        )
    assert "hq" in str(exc.value)


def test_a_registered_directory_that_is_gone_is_refused_here(tmp_path):
    """A workspace on a removable drive is legitimately absent half the time.
    Catching it in the policy is what the registry is *for*: the alternative
    surfaces later as a harness that could not start."""
    ws = tmp_path / "hq"
    ws.mkdir()
    workspaces.add(str(ws), name="hq")
    ws.rmdir()
    with pytest.raises(spawn.SpawnDenied) as exc:
        spawn.check(
            _policy(), {"workspace": "hq"}, parent=PARENT, depth=0, children=0
        )
    assert "not there" in str(exc.value)


def test_workspace_and_cwd_together_are_refused_rather_than_ranked(tmp_path):
    ws = tmp_path / "hq"
    ws.mkdir()
    workspaces.add(str(ws), name="hq")
    with pytest.raises(spawn.SpawnDenied) as exc:
        spawn.check(
            _policy(allow_cwd=True),
            {"workspace": "hq", "cwd": "/tmp/elsewhere"},
            parent=PARENT,
            depth=0,
            children=0,
        )
    assert "not both" in str(exc.value)


def test_the_two_directory_unlocks_are_independent(tmp_path):
    """The picker being open must not open the text box: they are different
    risks, so a raw path stays refused under the stock policy."""
    ws = tmp_path / "hq"
    ws.mkdir()
    workspaces.add(str(ws), name="hq")
    with pytest.raises(spawn.SpawnDenied) as exc:
        spawn.check(
            _policy(), {"cwd": str(ws)}, parent=PARENT, depth=0, children=0
        )
    # even though that exact directory is registered: the *spelling* is what
    # allow_cwd governs, and 'workspace' is the way to name it
    assert "spawn.allow_cwd" in str(exc.value)


def test_capabilities_lists_the_workspaces_not_just_the_field(tmp_path):
    """Every other name in ``may_choose`` is one the agent can already spell;
    a workspace name exists only in a registry it cannot read."""
    ws = tmp_path / "hq"
    ws.mkdir()
    workspaces.add(str(ws), name="hq")
    report = spawn.capabilities(_policy(), depth=0, children=0)
    assert "workspace" in report["may_choose"]
    assert [w["name"] for w in report["workspaces"]] == ["hq"]
    assert report["workspaces"][0]["path"] == str(ws.resolve())


def test_capabilities_stays_quiet_about_workspaces_when_locked(tmp_path):
    ws = tmp_path / "hq"
    ws.mkdir()
    workspaces.add(str(ws), name="hq")
    report = spawn.capabilities(
        _policy(allow_workspace=False), depth=0, children=0
    )
    assert "workspace" not in report["may_choose"]
    assert "workspaces" not in report


def test_capabilities_lists_the_profiles_only_when_the_field_is_unlocked():
    """Same courtesy as workspaces: profile names live in a registry the
    agent cannot read, so an unlocked field names its options."""
    profile.create("other")
    report = spawn.capabilities(_policy(), depth=0, children=0)
    assert "profile" not in report["may_choose"]
    assert "borrow" not in report["may_choose"]
    assert "profiles" not in report
    assert "profile_selectors" not in report

    report = spawn.capabilities(_policy(allow_profile=True), depth=0, children=0)
    assert "profile" in report["may_choose"]
    assert "borrow" in report["may_choose"]  # the same unlock covers both
    assert report["profiles"] == ["other", "talk", "work"]
    assert "other:claude" in report["profile_selectors"]
    assert "other:pi" in report["profile_selectors"]
    assert report["profile_options"][0]["label"] == "other/claude"
    assert report["profile_options"][0]["value"] == "other:claude"
    assert report["profile_options"][0]["default"] is True


def test_capabilities_only_lists_policy_allowed_profile_selectors():
    profile.create("other")
    store.set_profile_field("other", "allowed_harnesses", ["pi"])
    store.update(
        lambda doc: doc.setdefault("providers", {}).update(
            {"claude-only": {"env": {}, "allowed_harnesses": ["claude"]}}
        )
    )
    store.set_profile_field("talk", "provider", "claude-only")

    report = spawn.capabilities(
        _policy(allow_profile=True), depth=0, children=0
    )

    assert "other:pi" in report["profile_selectors"]
    assert "other:claude" not in report["profile_selectors"]
    assert "talk:claude" in report["profile_selectors"]
    assert "talk:pi" not in report["profile_selectors"]


def test_capabilities_always_offers_null_token():
    report = spawn.capabilities(_policy(), depth=0, children=0)
    assert "null_token" in report["may_choose"]


# --------------------------------------------------------------------------- #
# fork: a copy of the parent's own conversation
# --------------------------------------------------------------------------- #
#: A parent that could actually be forked: claude, with a conversation pinned.
TALKER = {
    **PARENT,
    "harness": "claude",
    "profile": "talk",
    "conversation_id": "c-1",
}


def _wrote_a_transcript(parent: dict) -> dict:
    """Put behind ``parent``'s pinned id the jsonl claude writes on its first
    turn, and hand the parent back.

    A pinned id alone is not a conversation, and ``spawn`` now says so: the
    file has to be on disk before a fork is offered or accepted. Every fork
    test needs a parent that has actually spoken, so the setup is written
    once here instead of four times below.
    """
    from claude_launcher import transcripts

    where = transcripts.project_dir(
        profile.require(str(parent["profile"])).config_dir, str(parent["cwd"])
    )
    where.mkdir(parents=True, exist_ok=True)
    (where / f"{parent['conversation_id']}.jsonl").write_text(
        "{}", encoding="utf-8"
    )
    return parent


@pytest.fixture(autouse=True)
def _talker_has_spoken(_profile_owned_harnesses):
    """TALKER's own transcript, for the tests that reach for it by name.

    Depends on the profile fixture by name rather than trusting declaration
    order: the transcript is filed under ``talk``'s config dir, so the
    profile has to exist before this runs.
    """
    _wrote_a_transcript(TALKER)


@pytest.fixture
def short_cwd():
    """A real directory whose absolute path is short, for the fork tests.

    Not ``tmp_path``, and the reason is a Windows path ceiling rather than a
    preference. ``transcripts.project_dir`` mirrors claude's own scheme: it
    flattens the WHOLE cwd into a single directory name under the profile's
    config dir. That config dir already lives under ``tmp_path``
    (conftest's ``home``), so a cwd of ``tmp_path`` spends the same long path
    twice inside one filename. The pair crosses MAX_PATH (260) and every
    write under it fails with ``FileNotFoundError`` -- as a function of how
    long the basetemp happens to be, which is why these tests were red or
    green by machine and by how many pytest runs had already numbered
    themselves that day (claunch-2k9).

    So the directory comes from the shortest writable root there is instead,
    with the pid in its name because test processes share that root. It has
    to exist: ``harness.normalize`` refuses a cwd that is not a directory.
    """
    root = Path(tempfile.gettempdir()) / f"clspawn{os.getpid()}"
    root.mkdir(parents=True, exist_ok=True)
    try:
        yield str(root)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_fork_hands_the_child_a_copy_of_the_parents_conversation():
    """Spelled as the two fields the harness already launches with, so the
    child's copy is restorable like any other conversation."""
    child = spawn.check(
        _policy(), {"fork": True}, parent=TALKER, depth=0, children=0
    )
    assert child["resume"] == "c-1"
    assert child["fork_session"] is True


def test_fork_is_never_gated():
    """It copies what the parent already holds — no directory, profile or
    token becomes reachable — so the shipped, all-locked policy allows it,
    exactly like --null."""
    policy = _policy(
        allow_profile=False, allow_cwd=False, allow_workspace=False,
        allow_worktree=False, allow_args=False, allow_env=False,
    )
    child = spawn.check(policy, {"fork": True}, parent=TALKER, depth=0, children=0)
    assert child["fork_session"] is True


def test_a_child_that_was_not_asked_to_fork_starts_fresh():
    child = spawn.check(_policy(), {}, parent=TALKER, depth=0, children=0)
    assert "resume" not in child
    assert "fork_session" not in child


def test_forking_a_parent_with_no_conversation_is_refused():
    """A parent that steers its own conversation from args, or that opened
    claude's picker, has nothing pinned to copy."""
    with pytest.raises(spawn.SpawnDenied) as exc:
        spawn.check(
            _policy(), {"fork": True},
            parent={**TALKER, "conversation_id": None}, depth=0, children=0,
        )
    assert "no conversation to fork" in str(exc.value)


def test_forking_a_conversation_with_no_transcript_is_refused():
    """A pinned id is not yet a conversation. Claude writes the jsonl on the
    session's first turn (a measured 7-28 s after the daemon records the
    session), and `--resume` of a file it never wrote kills the child on
    startup — so a parent that has not spoken is refused here rather than
    handed to a child that exits.

    TALKER's cwd, not ``tmp_path``: nothing here launches, so the directory
    is only a string to be flattened, and a long one costs the MAX_PATH
    failure ``short_cwd`` describes."""
    quiet = {**TALKER, "conversation_id": "c-unspoken"}
    with pytest.raises(spawn.SpawnDenied) as exc:
        spawn.check(_policy(), {"fork": True}, parent=quiet, depth=0, children=0)
    assert "no transcript on disk" in str(exc.value)
    # And the offer agrees with the refusal, which is the whole reason
    # can_fork exists: the row greys instead of inviting a spawn that dies.
    assert "fork" not in spawn.capabilities(
        _policy(), depth=0, children=0, parent=quiet
    )["may_choose"]
    # It becomes forkable the moment the parent has spoken — nothing else
    # about the parent changed.
    _wrote_a_transcript(quiet)
    assert "fork" in spawn.capabilities(
        _policy(), depth=0, children=0, parent=quiet
    )["may_choose"]


def test_a_transcript_with_nothing_in_it_is_not_a_conversation_to_fork():
    """The same window as the test above, caught one step later: claude has
    created the jsonl and its first turn is not in it yet. ``--resume`` of a
    zero-byte file fails exactly as ``--resume`` of a missing one does, so
    the offer and the refusal both have to read it as nothing.

    The check stops at the byte count and does not go on to ask whether the
    file can be read — a transcript held or corrupted by something else is
    still answered yes, because a wrong no takes the fork off the form with
    a reason that is not true (claunch-vxca, ruled 2026-09-21).
    """
    from claude_launcher import transcripts

    hollow = {**TALKER, "conversation_id": "c-hollow"}
    where = transcripts.project_dir(
        profile.require("talk").config_dir, str(hollow["cwd"])
    )
    where.mkdir(parents=True, exist_ok=True)
    empty = where / "c-hollow.jsonl"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(spawn.SpawnDenied) as exc:
        spawn.check(
            _policy(), {"fork": True}, parent=hollow, depth=0, children=0
        )
    assert "no transcript on disk" in str(exc.value)
    assert "fork" not in spawn.capabilities(
        _policy(), depth=0, children=0, parent=hollow
    )["may_choose"]
    # One byte is a conversation, and nothing else about the parent changed.
    empty.write_text("{}", encoding="utf-8")
    assert "fork" in spawn.capabilities(
        _policy(), depth=0, children=0, parent=hollow
    )["may_choose"]


def test_a_fork_offer_survives_a_profile_this_process_cannot_resolve():
    """Generous in one direction on purpose: an unresolvable profile leaves
    the transcript unprovable, and a wrong yes costs one child that fails
    loudly with claude's own message, while a wrong no takes the fork off the
    form for a reason that is not true."""
    unknown = {**TALKER, "profile": "no-such-profile"}
    assert spawn.can_fork(unknown)


def test_forking_onto_another_harness_is_refused():
    """The thing being copied is a claude transcript; there is nothing to
    hand another program."""
    codex = profile.create("codex-profile")
    lineage.set_harness(codex, "codex")
    policy = _policy(allow_profile=True)
    with pytest.raises(spawn.SpawnDenied) as exc:
        spawn.check(
            policy, {"fork": True, "profile": "codex-profile"},
            parent=TALKER, depth=0, children=0,
        )
    assert "claude" in str(exc.value)
    # ...and on a parent that was never claude either, without a swap.
    with pytest.raises(spawn.SpawnDenied):
        spawn.check(_policy(), {"fork": True}, parent=PARENT, depth=0, children=0)


@pytest.mark.parametrize("source_args", [[], ["resume", "old"], ["fork", "older"]])
def test_codex_fork_uses_native_command_and_requires_rollout(tmp_path, source_args):
    from claude_launcher import harnesses

    prof = profile.create("cx")
    lineage.set_harness(prof, "codex")
    parent = {**TALKER, "harness": "codex", "profile": "cx:codex",
              "cwd": str(tmp_path), "args": ["--no-alt-screen", *source_args]}
    assert not spawn.can_fork(parent)
    with pytest.raises(spawn.SpawnDenied, match="no transcript"):
        spawn.check(_policy(), {"fork": True}, parent=parent, depth=0, children=0)
    path = harnesses.get("codex").profile_home(prof.config_dir) / "sessions" / "rollout.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"type": "session_meta", "payload": {
        "id": parent["conversation_id"], "cwd": str(tmp_path),
    }}) + "\n", encoding="utf-8")
    assert spawn.can_fork(parent)
    child = spawn.check(_policy(), {"fork": True}, parent=parent, depth=0, children=0)
    assert child["args"] == ["--no-alt-screen", "fork", parent["conversation_id"]]
    assert not child.get("conversation_id")
    assert not child.get("resume") and not child.get("fork_session")
    # Another codex profile is accepted (claunch-yl0to): the rollout is not
    # there yet, and carry_forked_conversation puts a copy there at launch.
    other = profile.create("other-cx")
    lineage.set_harness(other, "codex")
    moved = spawn.check(_policy(allow_profile=True), {"fork": True, "profile": "other-cx"},
                        parent=parent, depth=0, children=0)
    assert moved["args"] == ["--no-alt-screen", "fork", parent["conversation_id"]]
    spawn.carry_forked_conversation(moved, {"fork": True}, parent=parent)
    copied = harnesses.get("codex").profile_home(other.config_dir) / "sessions" / "rollout.jsonl"
    assert copied.read_text(encoding="utf-8") == path.read_text(encoding="utf-8")
    assert path.exists()  # a copy, never a move


@pytest.mark.parametrize(
    "moving",
    [
        {"workspace": "hq"},
        {"worktree": "review"},
        {"cwd": "/tmp/elsewhere"},
    ],
)
def test_a_fork_cannot_also_move_the_child(tmp_path, moving):
    """The combination that would launch and still be broken: claude keeps
    transcripts per working directory, so a child sent elsewhere opens a
    conversation that is not there and boots empty. Refused rather than
    spawned, because an empty child that was asked to inherit everything is
    the failure nobody would think to look for."""
    ws = tmp_path / "hq"
    ws.mkdir()
    workspaces.add(str(ws), name="hq")
    policy = _policy(allow_cwd=True)
    with pytest.raises(spawn.SpawnDenied) as exc:
        spawn.check(
            policy, {"fork": True, **moving}, parent=TALKER, depth=0, children=0
        )
    assert "transcripts per working directory" in str(exc.value)
    # Each half is still fine on its own — it is the pair that cannot be.
    assert spawn.check(policy, moving, parent=TALKER, depth=0, children=0)


def test_capabilities_offers_fork_only_where_there_is_one_to_offer():
    """Ungated like null_token, but conditional on the parent rather than on
    the policy — so an agent reads whether it can fork instead of trying."""
    assert "fork" in spawn.capabilities(
        _policy(), depth=0, children=0, parent=TALKER
    )["may_choose"]
    assert "fork" not in spawn.capabilities(
        _policy(), depth=0, children=0, parent=PARENT
    )["may_choose"]
    assert "fork" not in spawn.capabilities(
        _policy(), depth=0, children=0,
        parent={**TALKER, "conversation_id": ""},
    )["may_choose"]
    # An unknown parent (no definition to read) claims nothing.
    assert "fork" not in spawn.capabilities(
        _policy(), depth=0, children=0
    )["may_choose"]


def test_a_forked_child_launches_on_the_parents_conversation(short_cwd):
    """The whole point, end to end: what `check` records has to survive into
    the command line the child actually starts with — the parent's
    conversation, copied, on a fresh id of the child's own so the copy is
    restorable and the parent's is untouched.

    This one builds a real command line, so ``harness.normalize`` insists the
    cwd is a directory that exists — and ``short_cwd`` is what keeps that
    directory from crossing MAX_PATH on the way into a transcript path
    (claunch-2k9).
    """
    from claude_launcher import profile as profile_mod
    from claude_launcher.daemon import harness as harness_mod

    conversation = "11111111-2222-3333-4444-555555555555"
    parent = _wrote_a_transcript({
        **TALKER, "cwd": short_cwd, "args": [],
        "conversation_id": conversation,
    })
    child = spawn.check(_policy(), {"fork": True}, parent=parent, depth=0, children=0)
    sdef = harness_mod.normalize(
        SessionDef.from_dict({**child, "name": "helper", "parent": "lead"})
    )
    argv, _, _ = harness_mod.build_command(sdef)
    assert argv[argv.index("--resume") + 1] == conversation
    assert "--fork-session" in argv
    assert sdef.fork_affinity == parent["name"]
    assert SessionDef.from_dict(sdef.to_dict()).fork_affinity == parent["name"]
    # Nested copies keep the original family; a normal child starts fresh.
    nested = spawn.check(_policy(), {"fork": True},
                         parent={**parent, "fork_affinity": "root"}, depth=0, children=0)
    assert nested["fork_affinity"] == "root"
    plain = spawn.check(_policy(), {"fork_affinity": "forged"},
                        parent={**parent, "fork_affinity": "root"}, depth=0, children=0)
    assert "fork_affinity" not in plain
    # A fresh id for the copy: the child is restorable, and restoring it
    # reopens its own conversation rather than forking the parent again.
    assert sdef.conversation_id and sdef.conversation_id != conversation
    # The fork's own conversation, as claude would have written it: a restore
    # only resumes a transcript that is there.
    from claude_launcher import transcripts

    forked = transcripts.project_dir(
        profile_mod.require("talk").config_dir, sdef.cwd
    )
    forked.mkdir(parents=True, exist_ok=True)
    (forked / f"{sdef.conversation_id}.jsonl").write_text("{}", encoding="utf-8")
    again, _, _ = harness_mod.build_command(sdef, restoring=True)
    assert again[again.index("--resume") + 1] == sdef.conversation_id
    assert "--fork-session" not in again


# --------------------------------------------------------------------------- #
# harness
# --------------------------------------------------------------------------- #
def test_harness_is_never_a_spawn_request_field():
    with pytest.raises(spawn.SpawnDenied) as exc:
        spawn.check(
            _policy(), {"harness": "codex"}, parent=PARENT, depth=0, children=0
        )
    assert "read-only" in str(exc.value)
    assert "profile" in str(exc.value)


def test_changing_profile_changes_harness_and_drops_inherited_args():
    """Those flags were written for another program; carrying them over is a
    spawn failure at best and a misread flag at worst."""
    codex = profile.create("codex-profile")
    lineage.set_harness(codex, "codex")
    policy = _policy(allow_profile=True)
    child = spawn.check(
        policy, {"profile": "codex-profile"}, parent=PARENT, depth=0, children=0
    )
    assert child["harness"] == "codex"
    assert child["args"] == []


def test_qualified_profile_changes_harness_without_a_second_profile():
    policy = _policy(allow_profile=True)
    child = spawn.check(
        policy, {"profile": "work:codex"}, parent=PARENT, depth=0, children=0
    )
    assert child["profile"] == "work:codex"
    assert child["harness"] == "codex"
    assert child["args"] == []


def test_a_bare_harness_selector_keeps_the_parents_profile():
    """``:HARNESS`` (claunch-gqgcz): a workflow names the reviewer's program
    without knowing which profile its driver runs on."""
    policy = _policy(allow_profile=True)
    child = spawn.check(
        policy, {"profile": ":codex"}, parent=PARENT, depth=0, children=0
    )
    assert child["profile"] == "work:codex"
    assert child["harness"] == "codex"
    assert child["args"] == []


def test_a_bare_harness_selector_drops_the_parents_own_harness_qualifier():
    policy = _policy(allow_profile=True)
    parent = {**PARENT, "profile": "work:codex", "harness": "codex"}
    child = spawn.check(
        policy, {"profile": ":py"}, parent=parent, depth=0, children=0
    )
    assert child["profile"] == "work:py"
    assert child["harness"] == "py"


def test_a_bare_harness_selector_rides_the_profile_gate():
    with pytest.raises(spawn.SpawnDenied, match="allow_profile"):
        spawn.check(
            _policy(), {"profile": ":codex"}, parent=PARENT, depth=0, children=0
        )


def test_a_bare_harness_selector_needs_a_parent_profile():
    parent = {**PARENT, "profile": None}
    with pytest.raises(spawn.SpawnDenied, match="PROFILE:HARNESS"):
        spawn.check(
            _policy(allow_profile=True), {"profile": ":codex"},
            parent=parent, depth=0, children=0,
        )


def test_even_naming_the_inherited_harness_is_refused():
    with pytest.raises(spawn.SpawnDenied, match="read-only"):
        spawn.check(
            _policy(), {"harness": "py"}, parent=PARENT, depth=0, children=0
        )


# --------------------------------------------------------------------------- #
# limits
# --------------------------------------------------------------------------- #
def test_depth_limit_stops_runaway_nesting():
    policy = _policy(max_depth=2)
    with pytest.raises(spawn.SpawnDenied) as exc:
        spawn.check(policy, {}, parent=PARENT, depth=2, children=0)
    assert "max_depth" in str(exc.value)


def test_the_child_cap_warns_rather_than_refusing():
    """A request that says nothing about the cap crosses it.

    The soft cap exists to interrupt a fan-out loop, not to forbid a fifth
    child anyone actually wanted, and refusing costs a turn every time it is
    wrong. So the default is to spawn and SAY so.
    """
    policy = _policy(max_children=2)
    warnings: list = []
    child = spawn.check(
        policy, {}, parent=PARENT, depth=0, children=2, warnings=warnings
    )
    assert child["harness"] == "py"  # the spawn went through, inherited
    assert len(warnings) == 1
    assert "spawn.max_children" in warnings[0]


def test_the_crossing_warning_names_the_axis_its_number_is_on():
    """'2' next to a roster that lists exited sessions reads as a miscount.

    The count is the RUNNING children — an ended one does not hold a slot —
    and the warning has to say which, because the number is read beside
    rosters that do show the exited and a reader who folds the two together
    goes looking for a bug in a filter that is correct.
    """
    warnings: list = []
    spawn.check(
        _policy(max_children=2), {},
        parent=PARENT, depth=0, children=2, warnings=warnings,
    )
    assert "RUNNING" in warnings[0]
    assert "do not hold a slot" in warnings[0]


def test_a_crossing_needs_nowhere_to_put_its_warning():
    """``warnings`` is optional, and omitting it never changes the verdict."""
    child = spawn.check(_policy(max_children=2), {}, parent=PARENT, depth=0, children=2)
    assert child["harness"] == "py"


def test_the_child_cap_still_refuses_a_request_that_asks_to_be_held_to_it():
    """The strict reading survives, but it has to be asked for outright.

    ``over_limit: false`` is what a fleet that wants a fan-out loop stopped
    dead sends — and it is a real answer, not the absence of one, which is
    why it cannot be read with a plain falsy ``get``.
    """
    policy = _policy(max_children=2)
    with pytest.raises(spawn.SpawnDenied) as exc:
        spawn.check(
            policy, {"over_limit": False}, parent=PARENT, depth=0, children=2
        )
    assert "max_children" in str(exc.value)
    assert "over_limit: false" in str(exc.value)


def test_a_null_answer_reads_as_not_having_said():
    """What a client sends for a field nobody filled in.

    Refusing on it would turn an empty form into a no — and the no is the
    one answer here that changes what the daemon does.
    """
    warnings: list = []
    child = spawn.check(
        _policy(max_children=2), {"over_limit": None},
        parent=PARENT, depth=0, children=2, warnings=warnings,
    )
    assert child["harness"] == "py"
    assert len(warnings) == 1


def test_saying_yes_to_the_cap_is_the_same_as_saying_nothing():
    policy = _policy(max_children=2)
    warnings: list = []
    child = spawn.check(
        policy, {"over_limit": True},
        parent=PARENT, depth=0, children=2, warnings=warnings,
    )
    assert child["harness"] == "py"
    assert len(warnings) == 1


def test_no_warning_while_there_are_slots_left():
    warnings: list = []
    spawn.check(
        _policy(max_children=2), {},
        parent=PARENT, depth=0, children=1, warnings=warnings,
    )
    assert warnings == []


def test_the_soft_cap_does_not_waive_the_depth_limit():
    """Depth is the axis recursion runs away on, so it stays hard — and it
    refuses whether or not the child cap was in play."""
    policy = _policy(max_depth=2)
    for request in ({}, {"over_limit": True}):
        with pytest.raises(spawn.SpawnDenied) as exc:
            spawn.check(policy, request, parent=PARENT, depth=2, children=0)
        assert "max_depth" in str(exc.value)


def test_capabilities_keeps_the_child_cap_out_of_the_blocks():
    """It does not block, so it is not a block.

    A client that reads only ``blocked_by`` must not put up a dead end over a
    spawn the daemon would have allowed — but the cap still has to be SAID,
    so it stays in ``soft_blocked_by`` for the forms that show it.
    """
    report = spawn.capabilities(_policy(max_children=2), depth=0, children=2)
    assert report["can_spawn"] is True
    assert report["blocked_by"] == []
    assert report["soft_blocked_by"] == [
        "child limit reached (2 running/2) — spawning anyway is allowed "
        "and the daemon counts it against you"
    ]
    assert report["children_remaining"] == 0


def test_capabilities_still_blocks_on_the_hard_limits():
    """Depth and the off switch are what ``blocked_by`` is for now."""
    deep = spawn.capabilities(_policy(max_depth=2), depth=2, children=0)
    assert deep["can_spawn"] is False
    assert deep["blocked_by"] == ["depth limit reached (2/2)"]
    assert deep["soft_blocked_by"] == []

    off = spawn.capabilities(_policy(enabled=False), depth=0, children=0)
    assert off["can_spawn"] is False
    assert off["blocked_by"] == ["spawning is disabled (spawn.enabled)"]

    # Both at once: the hard one is the only one that reaches blocked_by,
    # and the soft one is still reported beside it rather than swallowed.
    hard = spawn.capabilities(
        _policy(max_children=2, max_depth=1), depth=1, children=2
    )
    assert hard["blocked_by"] == ["depth limit reached (1/1)"]
    assert any("child limit reached" in n for n in hard["soft_blocked_by"])
    assert hard["can_spawn"] is False

    open_report = spawn.capabilities(_policy(), depth=0, children=0)
    assert open_report["soft_blocked_by"] == []
    assert open_report["can_spawn"] is True


def test_spawning_can_be_switched_off_entirely():
    policy = _policy(enabled=False)
    with pytest.raises(spawn.SpawnDenied):
        spawn.check(policy, {}, parent=PARENT, depth=0, children=0)


def test_a_malformed_spawn_block_reads_as_the_defaults():
    """A YAML typo on a path an agent triggers must not surface as a broken
    feature — the limits fall back, they do not vanish and do not explode."""
    store.update(lambda doc: doc.update({"spawn": "yes please"}))
    policy = spawn.SpawnPolicy.load()
    assert policy.max_children == spawn.DEFAULTS["max_children"]
    assert policy.allow_args is False


def test_capabilities_answers_before_a_refusal_is_provoked():
    policy = _policy(max_children=2, allow_cwd=True)
    report = spawn.capabilities(policy, depth=0, children=2)
    # Standing AT the cap and still able to spawn: that is the answer the
    # agent needs before it asks, and the reason it no longer has to.
    assert report["can_spawn"] is True
    assert report["children_remaining"] == 0
    assert any("child limit" in n for n in report["soft_blocked_by"])
    assert "cwd" in report["may_choose"]


# --------------------------------------------------------------------------- #
# the session tree
# --------------------------------------------------------------------------- #
def _tree() -> SessionManager:
    """lead -> (w1 -> w1a, w2), plus an unrelated root."""
    mgr = SessionManager(idle_threshold=1.0, scrollback=10, restore_default=False)
    for i, (name, parent) in enumerate((
        ("lead", None), ("w1", "lead"), ("w2", "lead"), ("w1a", "w1"), ("solo", None),
    )):
        mgr._sessions[name] = _FakeSession(name, parent, i)
    return mgr


class _FakeSession:
    """Just enough of a session for the tree walks: the def, and the creation
    stamp they are ordered by (a real session always carries one)."""

    exited = False

    def __init__(self, name: str, parent, made: int = 0):
        self.sdef = SessionDef(name=name, harness="py", parent=parent)
        self.created_at = "2020-01-01T00:00:%02d+00:00" % made


def test_children_and_descendants():
    mgr = _tree()
    assert mgr.children("lead") == ["w1", "w2"]
    assert mgr.descendants("lead") == ["w1", "w2", "w1a"]
    assert mgr.children("w2") == []


def test_depth_counts_resolvable_ancestors():
    mgr = _tree()
    assert mgr.depth("lead") == 0
    assert mgr.depth("w1") == 1
    assert mgr.depth("w1a") == 2


def test_a_dangling_parent_makes_a_root():
    """The parent may be killed and cleared while its children run on — a
    child that pointed at a name nobody has must not become unreachable."""
    mgr = _tree()
    del mgr._sessions["lead"]
    assert mgr.depth("w1") == 0
    assert mgr.ancestors("w1") == []


def test_a_parent_cycle_terminates():
    """Not reachable through spawn (the parent must pre-exist), but a
    hand-edited sessions.json can produce one and must not hang the daemon."""
    mgr = _tree()
    mgr._sessions["lead"] = _FakeSession("lead", "w1a")
    assert mgr.depth("w1a") <= 3
    assert "w1a" not in mgr.ancestors("w1a")


def test_authority_runs_down_the_tree_only():
    mgr = _tree()
    assert mgr.commands("lead", "w1") is True
    assert mgr.commands("lead", "w1a") is True   # grandchild
    assert mgr.commands("w1", "lead") is False   # never upward
    assert mgr.commands("w1", "w2") is False     # never sideways
    assert mgr.commands("lead", "solo") is False


def test_require_commands_names_the_rule():
    mgr = _tree()
    with pytest.raises(ManagerError) as exc:
        mgr.require_commands("w1", "w2")
    assert "spawned" in str(exc.value)


# --------------------------------------------------------------------------- #
# role: one membership property
# --------------------------------------------------------------------------- #
def test_a_child_definition_does_not_copy_its_membership_role(tmp_path):
    """The original request still reaches onboarding; SessionDef keeps no
    packaged/harness-specific second interpretation of the same word."""
    async def scenario():
        mgr = SessionManager(
            idle_threshold=0.1, scrollback=100, restore_default=True
        )
        mgr.stage(SessionDef(name="lead", profile="work", cwd=str(tmp_path)))
        return mgr.stage_child("lead", {"name": "kid", "role": "reviewer"})

    child = asyncio.run(scenario())

    assert child.sdef.role is None


# --------------------------------------------------------------------------- #
# the two doors
#
# ``new-session`` and ``spawn`` build the same thing by different rights, and
# the difference only shows up later: a session created through the human door
# from inside an agent's session has no parent, no inherited mesh, and no way
# to report back. The daemon cannot tell the callers apart — an HTTP request
# carries no caller environment — so the CLI is where the split is kept.
# --------------------------------------------------------------------------- #
def test_new_session_refuses_from_inside_a_session_and_writes_the_spawn_line(
    monkeypatch, capsys, tmp_path
):
    from claude_launcher import cli

    workspaces.add(str(tmp_path), name="hq")
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    capsys.readouterr()

    code = cli.main([
        "new-session", "-s", "coder", "--profile", "nc",
        "-c", str(tmp_path), "--role", "coder", "--workflow", "ecs-change",
    ])

    assert code == 2
    err = capsys.readouterr().err
    assert "'s7'" in err
    # the whole command, not just its name: translating the flags is the step
    # that sent the caller to the wrong door in the first place
    assert "claunch spawn -s coder --workspace hq" in err
    assert "--role coder" in err and "--workflow ecs-change" in err
    # ...and the field that now needs the policy's say-so travels with the
    # note naming the key that grants it
    assert "--profile nc" in err
    assert "spawn.allow_profile" in err
    assert "no --mesh needed" in err


def test_an_unregistered_directory_is_named_as_the_missing_step(
    monkeypatch, capsys, tmp_path
):
    """The refusal has to be actionable by the agent reading it, and 'use
    spawn' is not actionable when the directory it needs cannot be reached
    from spawn at all. Registering one is the user's call, so say so."""
    from claude_launcher import cli

    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    capsys.readouterr()

    assert cli.main(["new-session", "-c", str(tmp_path), "--profile", "nc"]) == 2
    err = capsys.readouterr().err
    assert "not a registered workspace" in err
    assert f"claunch workspace add {tmp_path}" in err


def test_detached_is_the_way_out(monkeypatch, tmp_path):
    """A session genuinely unrelated to the one it was typed in still has to
    be creatable — the refusal is a default, not a wall."""
    from claude_launcher import cli, daemon_client

    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    reached = {}

    class _Client:
        base_url = "http://x"

        def get(self, path):
            return {}  # the relay status line every session command prints

        def post(self, path, body=None):
            reached["body"] = body
            return {"name": "solo", "harness": "claude", "profile": "nc"}

    monkeypatch.setattr(daemon_client, "ensure_running", lambda: _Client())

    assert cli.main([
        "new-session", "-s", "solo", "--profile", "nc",
        "-c", str(tmp_path), "--detached",
    ]) == 0
    assert reached["body"]["name"] == "solo"
    # nobody's child: --detached does not smuggle a parent through
    assert "parent" not in reached["body"]


def test_new_session_role_requires_and_travels_with_a_mesh(
    monkeypatch, capsys, tmp_path
):
    from claude_launcher import cli, daemon_client

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    reached = {}

    class _Client:
        base_url = "http://x"

        def get(self, path):
            return {}

        def post(self, path, body=None):
            reached["body"] = body
            return {
                "name": "worker", "harness": "py", "profile": "work:py",
                "mesh": {"ok": True, "role": "worker"},
            }

    monkeypatch.setattr(daemon_client, "ensure_running", lambda: _Client())
    assert cli.main([
        "new-session", "--profile", "work", "-c", str(tmp_path),
        "--role", "worker",
    ]) == 1
    assert "--role requires --mesh" in capsys.readouterr().err
    assert reached == {}

    assert cli.main([
        "new-session", "--profile", "work", "-c", str(tmp_path),
        "--mesh", "team", "--role", "worker",
    ]) == 0
    assert reached["body"]["mesh"] == "team"
    assert reached["body"]["role"] == "worker"


def test_cli_spawn_sends_the_gated_fields_it_grew(monkeypatch, tmp_path):
    """--profile/--null/--env and the arg remainder all travel in the request;
    whether they are allowed stays the daemon's call, not this command's."""
    from claude_launcher import cli, daemon_client

    reached = {}

    class _Client:
        base_url = "http://x"

        def get(self, path):
            return {}

        def post(self, path, body=None):
            reached["path"], reached["body"] = path, body
            return {"session": {"name": "kid", "cwd": str(tmp_path)}}

    monkeypatch.setattr(daemon_client, "ensure_running", lambda: _Client())

    assert cli.main([
        "spawn", "--parent", "lead", "-s", "kid", "--profile", "other",
        "--null", "--env", "K=V", "--", "--model", "opus",
    ]) == 0
    assert reached["path"] == "/api/sessions/lead/children"
    body = reached["body"]
    assert body["profile"] == "other"
    assert body["null_token"] is True
    assert body["env"] == {"K": "V"}
    assert body["args"] == ["--model", "opus"]

    assert cli.main(["spawn", "--parent", "lead", "--borrow", "lender"]) == 0
    assert reached["body"]["borrow"] == "lender"
    # unset flags must not travel as empty keys the daemon then gates on
    for absent in ("null_token", "args", "env", "profile"):
        assert absent not in reached["body"], absent


def test_cli_spawn_sends_the_worktree_answer_as_typed(monkeypatch, tmp_path, capsys):
    """claunch-ouvjx: `--worktree` travels as typed -- an empty one too,
    which the payload filter used to drop (the child then landed in the
    parent's directory without a word); the daemon's reading refuses it.
    `auto` lands in a launcher worktree whose name the daemon chose, and
    the post-spawn check does not call that a mismatch."""
    from claude_launcher import cli, daemon_client

    reached = {}
    landed = {"cwd": str(tmp_path)}

    class _Client:
        base_url = "http://x"

        def get(self, path):
            return {}

        def post(self, path, body=None):
            reached["body"] = body
            return {"session": {"name": "lead-1", **landed}}

    monkeypatch.setattr(daemon_client, "ensure_running", lambda: _Client())

    for typed in ("", "auto", "none", "kid-wt", "true"):
        assert cli.main(["spawn", "--parent", "lead", "--worktree", typed]) == 0
        assert reached["body"]["worktree"] == typed
    assert cli.main(["spawn", "--parent", "lead"]) == 0
    assert "worktree" not in reached["body"]

    capsys.readouterr()
    landed["cwd"] = str(tmp_path / ".claude" / "worktrees"
                        / worktree.child_name("lead", "lead-1"))
    assert cli.main(["spawn", "--parent", "lead", "--worktree", "auto"]) == 0
    assert "warning: asked for worktree" not in capsys.readouterr().err
    landed["cwd"] = str(tmp_path)
    assert cli.main(["spawn", "--parent", "lead", "--worktree", "auto"]) == 0
    assert "warning: asked for worktree 'auto'" in capsys.readouterr().err
    assert cli.main(["spawn", "--parent", "lead", "--worktree", "none"]) == 0
    assert "warning" not in capsys.readouterr().err


def test_worktree_reserved_words_cannot_name_a_worktree():
    """auto, none, true and false -- in any case -- are refused as names by
    the shared validation, so no entry point can cut `.claude/worktrees/true`
    again; `spawn_choice` names the right values."""
    for word in ("auto", "none", "true", "false", "AUTO", "None", "True", "FALSE"):
        with pytest.raises(worktree.WorktreeError, match="reserved"):
            worktree.validate_name(word)
    assert worktree.validate_name("true-kid") == "true-kid"
    assert worktree.validate_name("s29-auto") == "s29-auto"
    assert worktree.spawn_choice(" AUTO ") == "auto"
    assert worktree.spawn_choice("None") == "none"
    assert worktree.spawn_choice("kid-1") == "kid-1"
    for bad in ("", "true", "False", True, False, 1, None):
        with pytest.raises(worktree.WorktreeError, match="'auto'.*'none'"):
            worktree.spawn_choice(bad)


def test_a_top_level_reserved_name_is_refused_without_the_spawn_hint(tmp_path):
    """The top-level paths (`claunch new --worktree auto`, POST /api/sessions,
    the wizard) reach `validate_name` through `resolve`: there the refusal
    says the word is reserved and does not tell the person to type the
    word they just typed (claunch-ouvjx review @ 44385e58)."""
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for word in ("auto", "None", "true"):
        with pytest.raises(worktree.WorktreeError) as caught:
            worktree.resolve(str(tmp_path), word)
        text = str(caught.value)
        assert "reserved word" in text
        assert "use 'auto'" not in text
        assert worktree.SPAWN_HINT not in text
    assert not (tmp_path / ".claude" / "worktrees").exists()


def test_no_internal_caller_sends_a_boolean_worktree():
    """claunch-ouvjx completion criterion: the internal callers that used to
    send `worktree: True` send the reserved word `auto`."""
    from claude_launcher import quickjob
    from claude_launcher.daemon import reposync_agent

    assert quickjob.DEFAULTS["worktree"] == "auto"
    card = {"local": "abc123", "repo": "/r", "workspace": "w", "remote": "origin",
            "branch": "master"}
    for mode in ("agent", "on_failure"):
        assert reposync_agent.assignment(card, mode=mode)["worktree"] == "auto"
    # and the dashboard's two senders: the spawn form and the quick-job
    # panel's save (its default mirrors quickjob.DEFAULTS)
    app = (Path(spawn.__file__).parent / "web" / "static" / "app.js").read_text(
        encoding="utf-8")
    assert 'body.worktree = typed || (parent ? "auto" : "");' in app
    assert '? (qjWorktreeName(defaults.worktree) || "auto") : "none",' in app
    assert 'role: "worker", workflow: "", worktree: "auto",' in app


def test_cli_spawn_refuses_null_with_borrow_at_the_parser(capsys):
    from claude_launcher import cli

    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["spawn", "--null", "--borrow", "x"])
    assert "not allowed with" in capsys.readouterr().err


def test_new_session_carries_its_auth_choice_to_the_daemon(monkeypatch, tmp_path):
    from claude_launcher import cli, daemon_client

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    reached = {}

    class _Client:
        base_url = "http://x"

        def get(self, path):
            return {}

        def post(self, path, body=None):
            reached["body"] = body
            return {"name": "s", "harness": "claude", "profile": "nc"}

    monkeypatch.setattr(daemon_client, "ensure_running", lambda: _Client())

    assert cli.main([
        "new-session", "--profile", "nc", "-c", str(tmp_path), "--borrow",
        "lender",
    ]) == 0
    assert reached["body"]["borrow"] == "lender"
    assert "null_token" not in reached["body"]

    assert cli.main([
        "new-session", "--profile", "nc:pi", "-c", str(tmp_path),
        "--borrow", "lender",
    ]) == 0
    assert reached["body"]["profile"] == "nc:pi"
    assert reached["body"]["borrow"] == "lender"

    assert cli.main([
        "new-session", "--profile", "nc", "-c", str(tmp_path), "--null",
    ]) == 0
    assert reached["body"]["null_token"] is True
    assert "borrow" not in reached["body"]


def test_outside_a_session_new_session_is_untouched(monkeypatch, tmp_path):
    from claude_launcher import cli, daemon_client

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    reached = {}

    class _Client:
        base_url = "http://x"

        def get(self, path):
            return {}

        def post(self, path, body=None):
            reached["body"] = body
            return {"name": "s0", "harness": "claude", "profile": "nc"}

    monkeypatch.setattr(daemon_client, "ensure_running", lambda: _Client())

    assert cli.main(["new-session", "--profile", "nc", "-c", str(tmp_path)]) == 0
    assert reached["body"]["profile"] == "nc"


def test_new_session_sends_the_qualified_profile_as_the_harness_source(
    monkeypatch, tmp_path
):
    from claude_launcher import cli, daemon_client

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    reached = {}

    class _Client:
        base_url = "http://x"

        def get(self, path):
            return {}

        def post(self, path, body=None):
            reached["body"] = body
            return {"name": "s0", "harness": "pi", "profile": "nc:pi"}

    monkeypatch.setattr(daemon_client, "ensure_running", lambda: _Client())

    assert cli.main(
        ["new-session", "--profile", "nc:pi", "-c", str(tmp_path)]
    ) == 0
    assert reached["body"]["profile"] == "nc:pi"


def test_new_session_carries_its_tools_choice_to_the_daemon(
    monkeypatch, tmp_path, capsys
):
    """``--tools`` is read the way the daemon reads it: absent for the
    profile default, ``[]`` for the literal ``none``, else the names. Unknown
    names and a harness without tools are refused here, before a daemon is
    started, the way an unknown model is."""
    from claude_launcher import cli, daemon_client

    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    reached = {}

    class _Client:
        base_url = "http://x"

        def get(self, path):
            return {}

        def post(self, path, body=None):
            reached["body"] = body
            return {
                "name": "s0", "harness": "pi", "profile": "nc:pi",
                "tools": body.get("tools"),
            }

    monkeypatch.setattr(daemon_client, "ensure_running", lambda: _Client())
    pi = ["new-session", "--profile", "nc:pi", "-c", str(tmp_path)]

    assert cli.main(pi) == 0
    assert "tools" not in reached["body"]
    assert cli.main(pi + ["--tools", "full_read"]) == 0
    assert reached["body"]["tools"] == ["full_read"]
    assert cli.main(pi + ["--tools", "none"]) == 0
    assert reached["body"]["tools"] == []
    assert "ignored the tools choice" not in capsys.readouterr().err

    reached.clear()
    assert cli.main(pi + ["--tools", "nope"]) == 1
    assert "unknown tool 'nope'" in capsys.readouterr().err
    assert cli.main([
        "new-session", "--profile", "nc", "-c", str(tmp_path),
        "--tools", "full_read",
    ]) == 1
    assert "declares no builtin tools" in capsys.readouterr().err
    assert reached == {}


def test_the_refusal_translates_tools_with_its_gate(monkeypatch, capsys, tmp_path):
    from claude_launcher import cli

    workspaces.add(str(tmp_path), name="hq")
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    capsys.readouterr()
    assert cli.main([
        "new-session", "--profile", "nc:pi", "-c", str(tmp_path),
        "--model", "m", "--tools", "none",
    ]) == 2
    err = capsys.readouterr().err
    assert "--model m --tools none" in err
    assert "--model and --tools need spawn.allow_args" in err


# --------------------------------------------------------------------------- #
# naming a child's worktree
# --------------------------------------------------------------------------- #
def test_worktree_auto_is_recorded_as_the_auto_sentinel():
    """"One of its own, you name it" is a question `check` cannot answer.

    The name is `<parent>-<child>-<stamp>` and the child has no name until the
    manager stages it, so the request has to survive the policy as a marker
    and be resolved where both session names are known. `auto` is that
    request's spelling (claunch-ouvjx), in any case.
    """
    for spelled in ("auto", "AUTO", " Auto "):
        child = spawn.check(
            _policy(), {"worktree": spelled}, parent=PARENT, depth=0, children=0
        )
        assert child["worktree"] == spawn.AUTO_WORKTREE


def test_worktree_none_asks_for_no_worktree_at_all():
    """`none` keeps the child in its parent's directory -- and asks the
    policy for nothing, so it passes where allow_worktree is off."""
    for policy in (_policy(), _policy(allow_worktree=False)):
        child = spawn.check(
            policy, {"worktree": "None"}, parent=PARENT, depth=0, children=0
        )
        assert "worktree" not in child
    absent = spawn.check(_policy(), {}, parent=PARENT, depth=0, children=0)
    assert "worktree" not in absent
    null = spawn.check(_policy(), {"worktree": None}, parent=PARENT, depth=0, children=0)
    assert "worktree" not in null


def test_a_worktree_name_is_recorded_as_the_name():
    child = spawn.check(
        _policy(), {"worktree": "s45-detail"}, parent=PARENT, depth=0, children=0
    )
    assert child["worktree"] == "s45-detail"


@pytest.mark.parametrize("value", ["", "  ", "true", "True", "TRUE", "false",
                                   "False", True, False])
def test_worktree_booleans_and_the_empty_string_are_refused(value):
    """claunch-ouvjx: `worktree: "true"` used to be read as a NAME and cut one
    checkout called `true` that every later child re-entered. Every spelling
    of a boolean, and the empty string, is refused -- with the right values
    named -- and nothing is recorded. A refusal is a WorktreeError (400), not
    SpawnDenied (403): the request is impossible, not forbidden."""
    with pytest.raises(worktree.WorktreeError) as exc:
        spawn.check(_policy(), {"worktree": value}, parent=PARENT, depth=0, children=0)
    assert "'auto'" in str(exc.value) and "'none'" in str(exc.value)
    # Refused before the gate: a closed policy gives the same sentence.
    with pytest.raises(worktree.WorktreeError):
        spawn.check(_policy(allow_worktree=False), {"worktree": value},
                    parent=PARENT, depth=0, children=0)


def test_the_auto_sentinel_still_needs_the_policy():
    """Asking the daemon to pick the name is not a way around allow_worktree."""
    with pytest.raises(spawn.SpawnDenied) as exc:
        spawn.check(
            _policy(allow_worktree=False),
            {"worktree": "auto"},
            parent=PARENT, depth=0, children=0,
        )
    assert "allow_worktree" in str(exc.value)


def test_the_auto_name_carries_both_session_names():
    """What the whole change is for: a fleet of quick jobs used to leave a
    repository full of `s45-<stamp>` checkouts, every one named after the
    PARENT that dispatched them and none of them saying whose it was."""
    name = worktree.child_name("s45", "s110")
    assert name.startswith("s45-s110-")
    # The stamp stays: `clear-sessions --logs` frees the session numbers again
    # while the checkouts they cut stay on disk, and a recycled `s45-s110`
    # would resolve to the previous child's branch instead of cutting a fresh
    # one.
    assert name != "s45-s110"
    assert worktree.validate_name(name) == name


def test_the_auto_name_survives_a_session_name_git_would_refuse():
    """Session names and worktree names are not the same alphabet."""
    assert worktree.validate_name(worktree.child_name("lead/x", "w 1"))


def test_the_written_issue_travels_from_both_creation_commands(monkeypatch, tmp_path):
    """--issue-text is the third board answer and rides on its own key, on
    new-session and on spawn alike: the daemon mints from it instead of from
    --task, so a flag that reached only one of the two doors would leave the
    other one filing the wrong words."""
    from claude_launcher import cli, daemon_client

    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    reached = {}

    class _Client:
        base_url = "http://x"

        def get(self, path):
            return {}

        def post(self, path, body=None):
            reached["path"], reached["body"] = path, body
            return {"name": "solo", "harness": "claude", "profile": "nc",
                    "session": {"name": "kid", "cwd": str(tmp_path)}}

    monkeypatch.setattr(daemon_client, "ensure_running", lambda: _Client())

    assert cli.main([
        "new-session", "-s", "solo", "--profile", "nc", "-c", str(tmp_path),
        "--task", "start when ready", "--issue-text", "Rail must answer",
        "--detached",
    ]) == 0
    assert reached["body"]["issue_text"] == "Rail must answer"
    assert reached["body"]["task"] == "start when ready"
    # the other two answers are absent, which is how the daemon reads "mint"
    assert "issue" not in reached["body"] and "beads" not in reached["body"]

    assert cli.main([
        "spawn", "--as", "kid", "--task", "go", "--issue-text", "Wire it",
    ]) == 0
    assert reached["path"] == "/api/sessions/s7/children"
    assert reached["body"]["issue_text"] == "Wire it"

    # left off, it is not sent at all
    assert cli.main(["spawn", "--as", "kid2", "--task", "go"]) == 0
    assert "issue_text" not in reached["body"]


# --------------------------------------------------------------------------- #
# the daemon's own exemption from the count limits
# --------------------------------------------------------------------------- #
def test_exempt_depth_lifts_both_count_limits_for_one_request():
    """The PR wizard's monitor child: a watcher at the bottom of a full
    tree is not the runaway nesting the limits exist for, so the daemon may
    say so -- for that one request, and only as a keyword of its own."""
    policy = _policy(max_depth=2, max_children=1)
    warnings: list = []
    child = spawn.check(
        policy, {}, parent=PARENT, depth=2, children=1,
        warnings=warnings, exempt_depth=True,
    )
    assert child["harness"] == "py"      # inherited as any child would be
    assert warnings == []                # and not even the soft cap speaks


def test_exempt_depth_is_never_read_from_the_request():
    """A request body carrying ``exempt_depth`` is a client trying to talk
    its way past the tree limits; the key is ignored like any unknown one."""
    policy = _policy(max_depth=2)
    with pytest.raises(spawn.SpawnDenied) as exc:
        spawn.check(policy, {"exempt_depth": True}, parent=PARENT, depth=2, children=0)
    assert "max_depth" in str(exc.value)


def test_exempt_depth_does_not_switch_spawning_back_on():
    policy = _policy(enabled=False)
    with pytest.raises(spawn.SpawnDenied, match="switched off"):
        spawn.check(policy, {}, parent=PARENT, depth=0, children=0, exempt_depth=True)


# --------------------------------------------------------------------------- #
# model presets and cross-profile forks (claunch-yl0to)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "preset, expected",
    [("default", None), ("small", "haiku"), ("large", "opus"), ("xlarge", "fable")],
)
def test_a_claude_model_preset_becomes_the_alias_its_profile_resolves(preset, expected):
    """The aliases read the profile's own environment, so a profile that
    declares no models still gets Claude's tiers."""
    child = spawn.check(
        _policy(allow_args=True), {"model": preset}, parent=TALKER, depth=0, children=0
    )
    assert child["model"] == expected


def test_a_model_name_that_is_no_preset_passes_through():
    child = spawn.check(
        _policy(allow_args=True), {"model": "claude-x-1"}, parent=TALKER, depth=0, children=0
    )
    assert child["model"] == "claude-x-1"


def test_the_subagent_preset_falls_back_to_small_without_a_declared_id():
    child = spawn.check(
        _policy(allow_args=True), {"model": "subagent"}, parent=TALKER, depth=0, children=0
    )
    assert child["model"] == "haiku"


def test_a_codex_preset_needs_the_id_its_profile_declares(monkeypatch):
    """Codex never reads spec.models, so the word itself would launch
    ``-c model=small``: an undeclared slot is refused, naming the profile."""
    prof = profile.create("cx")
    lineage.set_harness(prof, "codex")
    parent = {**PARENT, "harness": "codex", "profile": "cx:codex"}
    with pytest.raises(spawn.SpawnDenied, match="models.small"):
        spawn.check(_policy(allow_args=True), {"model": "small"},
                    parent=parent, depth=0, children=0)

    class _Spec:
        def model(self, role):
            return {"small": "gpt-mini"}.get(role)

    monkeypatch.setattr(
        spawn.providers, "launch_spec", lambda prof, *a, **k: _Spec()
    )
    child = spawn.check(_policy(allow_args=True), {"model": "small"},
                        parent=parent, depth=0, children=0)
    assert child["model"] == "gpt-mini"


def test_a_codex_default_preset_launches_with_no_model_argument():
    """``default`` is not a slot codex has an id for; it is the harness's own
    default, so the child carries no model rather than ``-c model=default``."""
    prof = profile.create("cx")
    lineage.set_harness(prof, "codex")
    parent = {**PARENT, "harness": "codex", "profile": "cx:codex"}
    child = spawn.check(
        _policy(allow_args=True), {"model": "default"},
        parent=parent, depth=0, children=0,
    )
    assert child["model"] is None


def test_a_borrowing_child_reads_its_preset_from_the_lender(home):
    """A preset names a slot of the table the launch will run on.

    A borrowing child runs on the lender's backend, so ``small`` is the
    lender's id — the same answer :func:`providers.launch_spec` gives the env
    and the harness arguments. The seat and the lender declare different ids
    on purpose: with one id on both sides a preset read from the wrong table
    would still look correct.
    """
    store.update(
        lambda doc: doc.setdefault("providers", {}).update(
            {"shared": {"models": {"small": "provider-small"}}}
        )
    )
    seat = profile.create("cx")
    lineage.set_harness(seat, "codex")
    store.set_profile_field("cx", "provider", "shared")
    store.set_profile_field("cx", "models", {"small": "seat-small"})
    lender = profile.create("lender")
    store.set_profile_field("lender", "provider", "shared")
    store.set_profile_field("lender", "models", {"small": "lender-small"})

    parent = {**PARENT, "harness": "codex", "profile": "cx:codex"}
    policy = _policy(allow_args=True, allow_profile=True)

    own = spawn.check(policy, {"model": "small"}, parent=parent, depth=0, children=0)
    borrowed = spawn.check(
        policy, {"model": "small", "borrow": "lender"},
        parent=parent, depth=0, children=0,
    )

    assert own["model"] == "seat-small"
    assert borrowed["borrow"] == "lender"
    assert borrowed["model"] == "lender-small"


def test_a_claude_fork_onto_another_profile_carries_the_transcript(short_cwd):
    from claude_launcher import transcripts

    cheap = profile.create("cheap")
    parent = _wrote_a_transcript({**TALKER, "cwd": short_cwd})
    child = spawn.check(
        _policy(allow_profile=True, allow_args=True),
        {"fork": True, "profile": "cheap", "model": "small"},
        parent=parent, depth=0, children=0,
    )
    assert child["resume"] == "c-1" and child["model"] == "haiku"
    spawn.carry_forked_conversation(child, {"fork": True}, parent=parent)
    copied = transcripts.project_dir(cheap.config_dir, short_cwd) / "c-1.jsonl"
    assert copied.read_text(encoding="utf-8") == "{}"
    source = transcripts.find(profile.require("talk").config_dir, "c-1")
    assert source is not None and source.exists()


def test_a_same_profile_fork_copies_nothing(short_cwd, monkeypatch):
    parent = _wrote_a_transcript({**TALKER, "cwd": short_cwd})
    child = spawn.check(_policy(), {"fork": True}, parent=parent, depth=0, children=0)
    monkeypatch.setattr("shutil.copy2", lambda *a, **k: pytest.fail("copied"))
    spawn.carry_forked_conversation(child, {"fork": True}, parent=parent)
    spawn.carry_forked_conversation(child, {}, parent=parent)


def test_the_mesh_spawn_tool_passes_model_and_effort():
    from claude_launcher import mesh_mcp

    assert {"model", "effort"} <= set(mesh_mcp._SPAWN_KEYS)


def test_capabilities_state_the_model_rule_by_policy():
    # claunch-ie4cv: the report an agent reads before spawning says that a
    # spawn without small/medium/large is the one that gets cancelled
    # unanswered.
    shut = spawn.capabilities(_policy(), depth=0, children=0)["model_rule"]
    assert "spawn.allow_args is false" in shut and "cancelled" in shut
    open_ = spawn.capabilities(_policy(allow_args=True), depth=0, children=0)["model_rule"]
    assert "'large'" in open_ and "'medium'" in open_ and "'small'" in open_
    assert "cancelled" in open_


def test_every_model_prose_names_the_tier_the_gate_accepts(monkeypatch):
    """claunch-az237.17.1: the prose and the gate must name the same tiers.

    ``_spawn_model_permission`` lets ``small``, ``medium`` and ``large``
    through unanswered (``spawn_gate.expire`` creates the request), but the
    prose an agent reads named only large and small -- so an agent that had
    a somewhat hard task saw no approved tier between them and left the model
    out, which is the request that gets cancelled.
    """
    from claude_launcher import mesh_install, mesh_mcp, prompt_packs
    from claude_launcher.daemon import api, spawn_gate

    assert api._spawn_model_permission(None, "parent", {"model": "medium"}) == ""
    monkeypatch.setattr(spawn_gate, "_models_open", lambda: True)
    gate = {
        "children": spawn.capabilities(_policy(allow_args=True), depth=0,
                                      children=0)["model_rule"],
        "retry (child)": spawn_gate.model_retry_hint(spawn_gate.CHILD),
        "retry (root)": spawn_gate.model_retry_hint(spawn_gate.ROOT),
        "spawn tool": next(t["description"] for t in mesh_mcp.TOOLS
                           if t["name"] == "spawn"),
        "spawn tool model field": next(
            t for t in mesh_mcp.TOOLS if t["name"] == "spawn"
        )["inputSchema"]["properties"]["model"]["description"],
        "installed mesh skill": mesh_install.SKILL_MD,
        "child-agents pack": prompt_packs.shipped("child-agents").body,
    }
    for where, text in gate.items():
        # quoted one way or another ('medium' / `medium`), named either way
        assert "medium" in text, where
