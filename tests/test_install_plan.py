"""The install dry run (``fsplan`` + ``install_plan``) and its daemon routes.

What is pinned here:

- a dry run writes nothing, for every target, and reports what the real run
  then writes — byte for byte, because the preview runs the same code;
- a second pass over a file in one plan sees the first (the deny and allow
  merges into one ``settings.json``);
- ``cflow update`` without ``--force`` keeps an edited copy, with it backs the
  copy up and replaces it — in the preview as in the run;
- Defender is only read in a dry run, never asked to change;
- the three ``/api/install`` routes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from claude_launcher import config, defender, fsplan, install, install_plan, profile, workspaces
from claude_launcher.cflow import install as cflow_install
from claude_launcher.cflow import state as cflow_state
from claude_launcher.daemon import api


def snapshot(*roots: Path) -> dict:
    """Every file under ``roots`` with its bytes — the disk, for comparing."""
    out = {}
    for root in roots:
        if root.exists():
            for p in root.rglob("*"):
                if p.is_file():
                    out[str(p)] = p.read_bytes()
    return out


@pytest.fixture
def no_powershell(monkeypatch):
    """Defender off the table: no PowerShell ever runs from these tests."""
    calls = []

    def fake(script):
        calls.append(script)
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(defender, "_powershell", fake)
    return calls


@pytest.fixture
def roots(home, tmp_path, no_powershell):
    return (home, tmp_path / ".claude-config", tmp_path / "proj")


def test_a_dry_run_of_every_target_writes_nothing(roots, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    workspaces.add(str(project), name="proj")
    profile.create("work")
    before = snapshot(*roots)
    ids = [t.id for t in install_plan.targets()]
    assert "install:project:proj" in ids and "install:profile:work" in ids
    for target_id in ids:
        report = install_plan.plan(target_id)
        assert report["dry_run"] is True
    assert snapshot(*roots) == before


def test_the_preview_is_what_the_run_then_writes(roots):
    report = install_plan.plan("install:global")
    kinds = {c["kind"] for c in report["changes"]}
    assert kinds == {fsplan.CREATE}
    cats = {c["category"] for c in report["changes"]}
    assert {"mcp", "skill", "guard", "workflow", "seed-record"} <= cats
    assert set(report["effects"]) == cats

    install_plan.apply("install:global")
    for change in report["changes"]:
        assert Path(change["path"]).read_bytes().decode("utf-8") == change["after"]

    again = install_plan.plan("install:global")
    assert again["summary"][fsplan.CREATE] == 0
    assert again["summary"][fsplan.UPDATE] == 0


def test_two_merges_into_one_settings_file_preview_as_one_change(roots):
    report = install_plan.plan("install:global")
    rows = [c for c in report["changes"] if c["category"] == "guard"]
    assert len(rows) == 1
    doc = json.loads(rows[0]["after"])
    assert set(install.GATE_DENY_RULES) <= set(doc["permissions"]["deny"])
    assert set(install.GATE_ALLOW_RULES) <= set(doc["permissions"]["allow"])


def test_a_project_install_previews_only_inside_the_project(roots, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    workspaces.add(str(project), name="proj")
    report = install_plan.plan("install:project:proj")
    assert report["changes"]
    for c in report["changes"]:
        Path(c["path"]).resolve().relative_to(project.resolve())


def _seed_then_edit(name_suffix=".yaml"):
    install.install_into_user()
    layer = cflow_state.global_workflows_dir()
    target = sorted(layer.glob(f"*{name_suffix}"))[0]
    target.write_text(target.read_text(encoding="utf-8") + "\n# mine\n", encoding="utf-8")
    return target


def test_cflow_update_keeps_an_edited_copy_without_force(roots):
    edited = _seed_then_edit()
    before = snapshot(*roots)
    report = install_plan.plan("cflow-update")
    paths = {c["path"] for c in report["changes"] if c["kind"] != fsplan.UNCHANGED}
    assert str(edited) not in paths
    assert any(edited.stem in line and "kept" in line for line in report["lines"])
    assert snapshot(*roots) == before


def test_cflow_update_force_backs_up_then_replaces(roots):
    edited = _seed_then_edit()
    before = snapshot(*roots)
    report = install_plan.plan("cflow-update:force")
    by_path = {c["path"]: c for c in report["changes"]}
    assert by_path[str(edited)]["kind"] == fsplan.UPDATE
    bak = str(edited.with_name(edited.name + ".bak"))
    assert by_path[bak]["kind"] == fsplan.CREATE
    assert by_path[bak]["category"] == "backup"
    assert "# mine" in by_path[bak]["after"]
    assert snapshot(*roots) == before

    install_plan.apply("cflow-update:force")
    assert "# mine" not in edited.read_text(encoding="utf-8")
    assert "# mine" in Path(bak).read_text(encoding="utf-8")


def test_a_dry_run_reads_defender_and_never_asks_it_to_change(
    roots, no_powershell, monkeypatch
):
    monkeypatch.setattr(sys, "platform", "win32")
    report = install_plan.plan("install:global")
    assert no_powershell, "the exclusion list should have been read"
    assert not any("Add-MpPreference" in s for s in no_powershell)
    assert any("would register" in line for line in report["lines"])


def test_the_overview_skips_defender(roots, no_powershell, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    body = install_plan.overview()
    assert not no_powershell
    ids = [row["id"] for row in body["targets"]]
    assert "install:global" in ids and "cflow-update:force" in ids


# --------------------------------------------------------------------------- #
# the daemon routes
# --------------------------------------------------------------------------- #
class _Request:
    def __init__(self, payload=None, query=None):
        self._payload = payload
        self.query = query or {}

    async def json(self):
        if self._payload is None:
            raise ValueError("no body")
        return self._payload


def call(handler, **kw):
    resp = asyncio.run(handler(_Request(**kw)))
    return resp.status, json.loads(resp.text)


def test_the_overview_route_lists_targets(roots):
    status, body = call(api.h_install_overview)
    assert status == 200
    assert any(row["id"] == "install:global" for row in body["targets"])


def test_the_plan_route_needs_a_known_target(roots):
    assert call(api.h_install_plan)[0] == 400
    assert call(api.h_install_plan, query={"target": "nope"})[0] == 404
    status, body = call(api.h_install_plan, query={"target": "install:global"})
    assert status == 200 and body["dry_run"] is True


def test_the_apply_route_runs_the_install(roots):
    assert call(api.h_install_apply, payload={})[0] == 400
    assert call(api.h_install_apply, payload={"target": "nope"})[0] == 404
    status, body = call(api.h_install_apply, payload={"target": "install:global"})
    assert status == 200 and body["dry_run"] is False
    assert any(line.startswith("mcp server") for line in body["lines"])
    for change in body["changes"]:
        assert Path(change["path"]).is_file()


def test_cflow_update_previews_a_retired_copy_as_a_delete(roots):
    """A workflow the package dropped is removed by update; the dry run must
    show that removal and leave the file where it is."""
    install.install_into_user()
    layer = cflow_state.global_workflows_dir()
    retired = layer / "retired-flow.yaml"
    retired.write_text("name: retired-flow\nsteps:\n  a: {instructions: x}\n", encoding="utf-8")
    record = cflow_install.seed_record(layer)
    record[retired.name] = hashlib.sha256(retired.read_bytes()).hexdigest()
    cflow_install.write_seed_record(layer, record)

    before = snapshot(*roots)
    report = install_plan.plan("cflow-update")
    by_path = {c["path"]: c for c in report["changes"]}
    assert by_path[str(retired)]["kind"] == fsplan.DELETE
    assert by_path[str(retired)]["bytes_after"] is None
    assert report["summary"][fsplan.DELETE] == 1
    assert any("retired-flow" in line and "updated" in line for line in report["lines"])
    assert snapshot(*roots) == before

    install_plan.apply("cflow-update")
    assert not retired.exists()
    assert retired.name not in cflow_install.seed_record(layer)


# --------------------------------------------------------------------------- #
# the install check names a missing skill (claunch-r0z6w.1)
#
# The round-report skill did not open in a session, and nothing said why: the
# install code writes it (`report_spec.write_skill` is in `_skill_lines`), but
# that profile's skills directory never received it. "The code writes it" and
# "it is on disk" are two facts, and only the second one decides whether a
# skill loads. These tests pin the check that reads the second.
# --------------------------------------------------------------------------- #


def test_skill_names_is_every_path_skill_lines_writes(roots, tmp_path):
    """The name list cannot drift from the writes: plant every name, then
    require that one install leaves no gap."""
    gaps_before = install.skill_gaps(tmp_path / "empty")
    assert gaps_before == install.skill_names()
    assert "round-report" in gaps_before

    install_plan.apply("install:global")
    user_skills = tmp_path / ".claude-config" / "skills"
    assert install.skill_gaps(user_skills) == []


def test_check_names_the_missing_skill_and_exits_nonzero(roots, tmp_path):
    from claude_launcher import cli

    install_plan.apply("install:global")
    user_skills = tmp_path / ".claude-config" / "skills"
    assert install.skill_gaps(user_skills) == []
    assert cli.run_install(None, None, global_=False, check=True) == 0

    # The failure this exists for: a skill directory that the install never
    # wrote. Removing one is how the earlier profile looked.
    import shutil

    shutil.rmtree(user_skills / "round-report")
    lines, gaps = install.check_skills("")
    assert gaps == ["round-report"]
    joined = "\n".join(lines)
    assert "round-report" in joined
    assert "install --global" in joined
    assert cli.run_install(None, None, global_=False, check=True) == 1


def test_check_does_not_write(roots, tmp_path):
    """A check that repaired what it found would hide the next miss."""
    install_plan.apply("install:global")
    import shutil

    user_skills = tmp_path / ".claude-config" / "skills"
    shutil.rmtree(user_skills / "work-spec")
    before = snapshot(*roots)
    install.check_skills("")
    assert snapshot(*roots) == before
    assert not (user_skills / "work-spec").exists()


def test_check_reads_a_named_profile(roots, tmp_path):
    profile.create("work")
    install_plan.apply("install:profile:work")
    lines, gaps = install.check_skills("work")
    assert gaps == []
    assert "profile work" in lines[0]
    assert lines[1].startswith("ok: all")

    import shutil

    skills_dir = profile.require_selector("work").config_dir / "skills"
    shutil.rmtree(skills_dir / "round-report")
    _, gaps = install.check_skills("work")
    assert gaps == ["round-report"]


def test_check_reads_where_the_install_wrote_for_every_harness(roots, tmp_path):
    """A finished install must never read as "nothing is installed".

    `agent` and `devin` put their skills in a machine-wide home of their own,
    not in the profile. The check used to compute the profile home anyway, so
    a profile that had *just* been installed reported 10 of 10 skills missing
    and exited 1 — advice to reinstall what was already there (claunch-r0z6w.1,
    found by the round-2 reviewer). Both sides now ask
    `install.skills_home_for`, and this fails if they ever drift apart again.
    """
    for harness_name in ("claude", "codex", "kimi", "agent", "devin"):
        name = f"h-{harness_name}"
        profile.create(name)
        selector = f"{name}:{harness_name}"
        install.install_into_profile(profile.require_selector(selector))
        lines, gaps = install.check_skills(selector)
        assert gaps == [], f"{harness_name}: {lines[0]} says {gaps}"
        assert lines[1].startswith("ok: all"), lines[1]


def reported_skills_dir(line: str) -> Path:
    """The directory `check_skills` says it read, parsed off its first line."""
    return Path(line.split("skills -> ", 1)[1].split(" (profile ", 1)[0])


def test_check_names_the_machine_wide_home_for_agent_and_devin(roots, tmp_path):
    """The reported path is the one the install wrote, not the profile child.

    The first test above would still pass if `skills_home_for` ignored the
    harness: install and check would agree on the *wrong* directory and both
    report no gaps. This one names the directory, so that cannot pass.
    """
    from claude_launcher import profile as profile_mod

    profile.create("cur")
    selector = "cur:agent"
    install.install_into_profile(profile_mod.require_selector(selector))
    lines, gaps = install.check_skills(selector)
    assert gaps == []
    assert reported_skills_dir(lines[0]) == install.cursor_home() / "skills"

    profile.create("dev")
    selector = "dev:devin"
    install.install_into_profile(profile_mod.require_selector(selector))
    lines, gaps = install.check_skills(selector)
    assert gaps == []
    assert reported_skills_dir(lines[0]) == install.devin_home() / "skills"


def test_check_all_profile_reads_every_profile(roots, tmp_path):
    """`--check --all-profile` reports each profile's directory, not the global one.

    Before claunch-r0z6w.1.1 the `--check` branch never looked at `all_`, so the
    flag fell through to the user-scope check: on a machine with two installed
    profiles it printed the *global* skills directory and "missing 10 of 10",
    which reads as a broken install when both profiles were complete. The
    per-profile blocks are what this asserts -- a check that printed one block
    would still exit 0 here and so could not be caught by the exit code alone.
    """
    from claude_launcher import cli

    profile.create("alpha")
    profile.create("beta")
    install.install_into_profile(profile.require_selector("alpha"))
    install.install_into_profile(profile.require_selector("beta"))

    lines, gaps = install.check_all_profiles()
    assert gaps.missing_skills == []
    assert gaps.unchecked_profiles == []
    dirs = [reported_skills_dir(line) for line in lines
            if line.startswith("skills -> ")]
    assert dirs == [
        profile.require_selector("alpha").config_dir / "skills",
        profile.require_selector("beta").config_dir / "skills",
    ], dirs
    assert cli.run_install(None, None, all_=True, check=True) == 0


def test_check_all_profile_fails_when_any_profile_is_missing_a_skill(roots, tmp_path):
    """One profile short a skill makes the whole fan-out exit 1, and names it."""
    from claude_launcher import cli

    profile.create("alpha")
    profile.create("beta")
    install.install_into_profile(profile.require_selector("alpha"))
    install.install_into_profile(profile.require_selector("beta"))

    import shutil

    shutil.rmtree(profile.require_selector("beta").config_dir / "skills" / "round-report")

    lines, gaps = install.check_all_profiles()
    assert gaps.missing_skills == ["round-report"]
    assert gaps.unchecked_profiles == []
    joined = "\n".join(lines)
    assert "(profile alpha)" in joined
    assert "(profile beta)" in joined
    assert "missing 1 of 10 skill(s): round-report" in joined
    assert cli.run_install(None, None, all_=True, check=True) == 1


def test_check_all_profile_writes_nothing(roots, tmp_path):
    """A check that repaired what it found would hide the next miss."""
    profile.create("alpha")
    install.install_into_profile(profile.require_selector("alpha"))
    import shutil

    shutil.rmtree(profile.require_selector("alpha").config_dir / "skills" / "work-spec")
    before = snapshot(*roots)
    install.check_all_profiles()
    assert snapshot(*roots) == before


def test_check_all_profile_with_no_profiles_says_so(roots, tmp_path):
    """No profiles is not a failure, and it is not the global directory either."""
    from claude_launcher import cli

    lines, gaps = install.check_all_profiles()
    assert gaps.missing_skills == []
    assert gaps.unchecked_profiles == []
    assert "no profiles exist" in lines[0]
    assert cli.run_install(None, None, all_=True, check=True) == 0


def test_check_all_profile_reports_an_invalid_name_and_checks_the_rest(roots, tmp_path):
    """A directory no selector accepts must not end the fan-out with a traceback.

    ``profile.list_all`` returns every directory under ``profiles/``, and a
    hand-made ``mkdir "bad name"`` is one of them; ``check_skills`` validates
    the name, so before claunch-r0z6w.1.1.1 the whole check died on the first
    bad directory and the later profiles were never read. What this pins: the
    bad name is named in a line, the good profile still gets its own block, and
    the exit code is 1 -- a directory the check could not read is not one that
    passed.
    """
    from claude_launcher import cli

    profile.create("alpha")
    install.install_into_profile(profile.require_selector("alpha"))
    bad = config.profiles_dir() / "bad name"
    bad.mkdir()

    lines, gaps = install.check_all_profiles()
    joined = "\n".join(lines)
    assert "'bad name'" in joined, joined
    assert "(profile alpha)" in joined, joined
    assert "ok: all 10 skills are installed" in joined
    assert gaps.unchecked_profiles == ["bad name"], gaps
    assert gaps.missing_skills == [], gaps
    assert cli.run_install(None, None, all_=True, check=True) == 1


def test_check_all_profile_still_passes_with_only_valid_names(roots, tmp_path):
    """The exception branch must not make a complete machine exit nonzero."""
    from claude_launcher import cli

    profile.create("alpha")
    profile.create("beta")
    install.install_into_profile(profile.require_selector("alpha"))
    install.install_into_profile(profile.require_selector("beta"))

    _, gaps = install.check_all_profiles()
    assert gaps.missing_skills == []
    assert gaps.unchecked_profiles == []
    assert cli.run_install(None, None, all_=True, check=True) == 0


def test_check_all_profile_keeps_skill_names_and_unreadable_profiles_apart(roots, tmp_path):
    """The two fields must each hold their own kind, even when both are present.

    claunch-r0z6w.1.1.1.1: one list holding "a skill is missing" and "a
    profile could not be read" makes a second consumer guess which it has.
    This machine has both at once, so neither field can be inferred from the
    other; the exit code still has to be 1, and asking a field by name must
    return only that field's kind.
    """
    from claude_launcher import cli

    import shutil

    profile.create("alpha")
    profile.create("beta")
    install.install_into_profile(profile.require_selector("alpha"))
    install.install_into_profile(profile.require_selector("beta"))
    shutil.rmtree(profile.require_selector("beta").config_dir / "skills" / "round-report")
    (config.profiles_dir() / "bad name").mkdir()

    _, gaps = install.check_all_profiles()
    assert gaps.missing_skills == ["round-report"], gaps
    assert gaps.unchecked_profiles == ["bad name"], gaps
    assert bool(gaps) is True
    assert cli.run_install(None, None, all_=True, check=True) == 1


def test_gaps_is_falsy_only_when_both_fields_are_empty(roots, tmp_path):
    """The CLI's ``1 if gaps else 0`` reads this type's truthiness, not a field.

    A split that left truthiness to the first field alone would report a
    machine with an unreadable profile as clean. Each field on its own has to
    make the value truthy, and an empty value has to compare equal to a fresh
    one so ``ProfileGaps()`` reads the same everywhere.
    """
    assert bool(install.ProfileGaps()) is False
    assert install.ProfileGaps() == install.ProfileGaps(missing_skills=[], unchecked_profiles=[])
    assert bool(install.ProfileGaps(missing_skills=["cflow"])) is True
    assert bool(install.ProfileGaps(unchecked_profiles=["bad name"])) is True
    assert bool(install.ProfileGaps(missing_skills=["cflow"], unchecked_profiles=["bad name"])) is True


def test_check_all_profile_reports_a_profile_whose_harness_pin_does_not_resolve(roots, tmp_path):
    """A valid directory name is not enough: the pin has to resolve too.

    claunch-r0z6w.1.1.1.2 reproduced this: ``harnesses: {agent: null}`` is the
    documented tombstone that drops a packaged harness, and a profile that
    pinned ``agent`` before the tombstone was written still names it.
    ``lineage.effective_harness`` then raises ``LineageError`` -- not a
    ``ProfileError`` -- and before this the whole fan-out ended with that
    traceback and no profile after it was checked. What this pins: the name and
    the reason are printed, the fix names the pin (not the directory), the good
    profile still gets its block, the name lands in ``unchecked_profiles``, and
    the exit code is 1.
    """
    from claude_launcher import cli, store

    profile.create("alpha")
    install.install_into_profile(profile.require_selector("alpha"))
    store.update(lambda doc: doc.setdefault("harnesses", {}).__setitem__("agent", None))
    dead = config.profiles_dir() / "pinned"
    dead.mkdir()
    store.ensure_profile("pinned")
    store.set_profile_field("pinned", "harness", "agent")

    lines, gaps = install.check_all_profiles()
    joined = "\n".join(lines)
    assert "'pinned'" in joined, joined
    assert "unknown harness 'agent'" in joined, joined
    assert "set-harness" in joined, joined
    assert "(profile alpha)" in joined, joined
    assert gaps.missing_skills == [], gaps
    assert gaps.unchecked_profiles == ["pinned"], gaps
    assert cli.run_install(None, None, all_=True, check=True) == 1


def test_check_with_a_profile_and_all_profile_still_misses_a_named_profile(roots, tmp_path):
    """The single-profile contract is unchanged -- this is what invariant 2 pins.

    `--check --profile beta` must keep reading beta alone, even after
    `check_all_profiles` exists; a fix that rewired `check_skills` into the
    fan-out would make this report alpha too.
    """
    profile.create("alpha")
    profile.create("beta")
    install.install_into_profile(profile.require_selector("alpha"))
    install.install_into_profile(profile.require_selector("beta"))

    import shutil

    shutil.rmtree(profile.require_selector("alpha").config_dir / "skills" / "round-report")

    lines, gaps = install.check_skills("beta")
    assert gaps == []
    assert "(profile beta)" in lines[0]
    assert "alpha" not in "\n".join(lines)
