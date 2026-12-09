"""A repository's Fleet project defaults, ``.claunch/fleet.yaml``, and the
scheduler's appended ``shared_globs`` (claunch-id8j9).

The import test drives :func:`workspec_import.execute` on the fake backend of
``test_workspec_milestone``; the planner edits drive :func:`milestone.set_planner`
on the fake board of ``test_milestone``.
"""
from __future__ import annotations

import json

import pytest

from claude_launcher import fleet_defaults, milestone, workspec_import as wi
from test_milestone import NAME, milestone_board
from test_workspec_milestone import Board, by_ref, milestone_spec

SHARED = ["Source/EcsSample/AllComponents.h", "Tests/CMakeLists.txt"]


def write_defaults(root, text):
    (root / ".claunch").mkdir(exist_ok=True)
    (root / ".claunch" / "fleet.yaml").write_text(text, encoding="utf-8")


def epic_planner(fb):
    return wi.recorded_planner(by_ref(fb)["spec:shelter-m1:milestone"]["description"])


# --------------------------------------------------------------------------- #
# the file
# --------------------------------------------------------------------------- #

def test_no_file_is_no_defaults(tmp_path):
    assert fleet_defaults.read(str(tmp_path)) == {}
    assert fleet_defaults.read("") == {}


def test_the_file_gives_the_two_glob_keys(tmp_path):
    write_defaults(tmp_path, "planner:\n  shared_globs: [a.h, b.txt]\n"
                             "  excluded_globs: 'Content/**'\n")
    assert fleet_defaults.read(str(tmp_path)) == {"shared_globs": ["a.h", "b.txt"],
                                                  "excluded_globs": "Content/**"}


@pytest.mark.parametrize("text, why", [
    ("planner: [\n", "not readable"),
    ("- a\n", "mapping"),
    ("planner: x\n", "is a mapping"),
    ("planner:\n  server: http://x\n", "not server"),
    ("planner:\n  shared_globs: 3\n", "list of globs"),
    ("planner:\n  shared_globs: ['', a]\n", "list of globs"),
])
def test_a_file_that_is_not_defaults_is_refused(tmp_path, text, why):
    write_defaults(tmp_path, text)
    with pytest.raises(fleet_defaults.DefaultsError, match=why):
        fleet_defaults.read(str(tmp_path))


def test_the_spec_value_wins_and_only_the_two_keys_are_inherited():
    got = fleet_defaults.inherit({"shared_globs": "x.h", "server": "s"},
                                 {"shared_globs": ["d.h"], "excluded_globs": "e/**",
                                  "server": "other"})
    assert got == {"shared_globs": "x.h", "server": "s", "excluded_globs": "e/**"}


# --------------------------------------------------------------------------- #
# the import
# --------------------------------------------------------------------------- #

def test_a_new_milestone_epic_inherits_the_repositorys_defaults(tmp_path):
    write_defaults(tmp_path, "planner:\n  shared_globs:\n"
                   + "".join(f"    - {g}\n" for g in SHARED))
    fb = Board()
    wi.execute(milestone_spec(), fb, base_dir=str(tmp_path))
    assert epic_planner(fb)["shared_globs"] == SHARED
    assert "excluded_globs" not in epic_planner(fb)


def test_a_spec_that_sets_the_key_keeps_its_own_value(tmp_path):
    write_defaults(tmp_path, "planner:\n  shared_globs: [d.h]\n")
    doc = milestone_spec()
    doc["planner"]["shared_globs"] = ["spec.h"]
    fb = Board()
    wi.execute(doc, fb, base_dir=str(tmp_path))
    assert epic_planner(fb)["shared_globs"] == ["spec.h"]


def test_a_rerun_after_the_defaults_change_writes_nothing_and_keeps_the_epic(tmp_path):
    write_defaults(tmp_path, "planner:\n  shared_globs: [a.h]\n")
    fb = Board()
    wi.execute(milestone_spec(), fb, base_dir=str(tmp_path))
    before = len(fb.writes())
    write_defaults(tmp_path, "planner:\n  shared_globs: [a.h, b.h]\n")
    log = wi.execute(milestone_spec(), fb, base_dir=str(tmp_path))
    assert len(fb.writes()) == before
    assert {r["result"] for r in log if r["do"] == "issue"} == {wi.EXISTS}
    assert epic_planner(fb)["shared_globs"] == ["a.h"]


def test_a_rerun_after_the_board_edited_an_unset_glob_key_is_not_refused(tmp_path):
    fb = Board()
    wi.execute(milestone_spec(), fb, base_dir=str(tmp_path))
    epic = by_ref(fb)["spec:shelter-m1:milestone"]
    planner = {**epic_planner(fb), "shared_globs": "x.h", "excluded_globs": "none"}
    epic["description"] = milestone._replace_section(
        epic["description"], wi.PLANNER_HEADING, wi.planner_block(planner))
    wi.execute(milestone_spec(), fb, base_dir=str(tmp_path))   # no SpecRefused


def test_a_rerun_still_refuses_a_glob_key_the_spec_sets_differently(tmp_path):
    doc = milestone_spec()
    doc["planner"]["shared_globs"] = ["spec.h"]
    fb = Board()
    wi.execute(doc, fb, base_dir=str(tmp_path))
    doc["planner"]["shared_globs"] = ["other.h"]
    with pytest.raises(wi.SpecRefused, match="planner:"):
        wi.execute(doc, fb, base_dir=str(tmp_path))


def test_a_broken_defaults_file_refuses_the_import_before_any_write(tmp_path):
    write_defaults(tmp_path, "planner:\n  server: http://x\n")
    fb = Board()
    with pytest.raises(wi.SpecRefused, match="planner defaults"):
        wi.execute(milestone_spec(), fb, base_dir=str(tmp_path))
    assert fb.writes() == []


# --------------------------------------------------------------------------- #
# --add and the scheduler's discretion
# --------------------------------------------------------------------------- #

def test_add_appends_to_the_list_without_retyping_it():
    b = milestone_board()
    milestone.set_planner(b, NAME, {"shared_globs": "a.h, b.h"}, by="u")
    out = milestone.set_planner(b, NAME, {}, add={"shared_globs": "b.h, c.h"}, by="sched",
                                why="2ok 의 AllComponents.h 수정은 등록 줄 추가뿐",
                                discretion=True)
    assert out["changed"] == [{"key": "shared_globs", "old": "a.h, b.h",
                               "new": "a.h, b.h, c.h"}]
    assert milestone.shared_globs(b, NAME) == ["a.h", "b.h", "c.h"]
    note = b.rows["E"]["comments"][-1]
    assert note.startswith("PLANNER CHANGED by sched (discretion): shared_globs:")
    assert "근거: 2ok 의 AllComponents.h 수정은 등록 줄 추가뿐." in note
    assert "다시 import 해도 거절되지 않는다" in note


def test_add_to_an_unset_or_none_key_starts_the_list_and_a_known_glob_is_no_change():
    b = milestone_board()
    milestone.set_planner(b, NAME, {}, add={"shared_globs": "a.h"}, by="u")
    assert milestone.shared_globs(b, NAME) == ["a.h"]
    milestone.set_planner(b, NAME, {"excluded_globs": "none"}, by="u")
    milestone.set_planner(b, NAME, {}, add={"excluded_globs": "Content/**"}, by="u")
    assert milestone.planner_of(b, "E")["excluded_globs"] == "Content/**"
    before = len(b.rows["E"]["comments"])
    assert milestone.set_planner(b, NAME, {}, add={"shared_globs": "a.h"}, by="u")[
        "changed"] == []
    assert len(b.rows["E"]["comments"]) == before


@pytest.mark.parametrize("kw, why", [
    ({"add": {"server": "x"}}, "--add takes"),
    ({"add": {"shared_globs": "a"}, "changes": {"shared_globs": "b"}}, "both set and added"),
    ({"add": {"shared_globs": "a"}, "discretion": True}, "grounds"),
])
def test_add_refuses_what_it_cannot_do(kw, why):
    b = milestone_board()
    changes = kw.pop("changes", {})
    with pytest.raises(milestone.MilestoneError, match=why):
        milestone.set_planner(b, NAME, changes, by="u", **kw)


def test_the_cli_adds_with_grounds(monkeypatch, capsys):
    import argparse
    from claude_launcher import cli_milestone
    b = milestone_board()
    monkeypatch.setattr(cli_milestone, "_board", lambda args: b)
    p = argparse.ArgumentParser()
    cli_milestone.register(p.add_subparsers())
    args = p.parse_args(["milestone", "planner", "--spec", NAME, "--add",
                         "shared_globs=Tests/CMakeLists.txt", "--discretion", "--why",
                         "등록 줄 추가뿐", "--by", "sched", "--json"])
    assert args.func(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["changed"][0]["new"] == "Tests/CMakeLists.txt"
    assert "(discretion)" in b.rows["E"]["comments"][-1]
