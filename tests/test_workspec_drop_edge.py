"""A cycle with the board's edges names its edges, and a person's
``--drop-edge`` leaves a spec edge out of one import (claunch-8ue0a).

The scene is the sz-m1 rerun: the board already holds ``F2 blocked by F1``
from the first import, and the re-exported spec turns it round (``F1
blocked_by F2``). The import refuses; the refusal now says which spec line
and which board edge close the cycle, and ``--drop-edge F1:F2`` is the way a
person resolves it -- the import never leaves an edge out on its own.
"""

from __future__ import annotations

import argparse
import json

import pytest
import yaml

from claude_launcher import cli_spec, workspec, workspec_import as wi

from test_workspec_import import EXAMPLE, ReadOnlyBackend, _board, _plan_args
from test_workspec_milestone import Board, by_ref, milestone_spec


def turned_round() -> dict:
    doc = milestone_spec()
    doc["issues"][2]["blocked_by"] = []        # F2 no longer lists F1 ...
    doc["issues"][1]["blocked_by"] = ["F2"]    # ... and F1 now waits on F2
    return doc


def imported() -> Board:
    fb = Board()
    wi.execute(milestone_spec(), fb)
    return fb


# -- the refusal names its edges ------------------------------------------- #

def test_the_cycle_refusal_names_the_spec_line_and_the_board_edge():
    fb = imported()
    before = list(fb.calls)
    f1, f2 = (by_ref(fb)[f"spec:shelter-m1:{k}"]["id"] for k in ("F1", "F2"))
    with pytest.raises(wi.SpecRefused) as exc:
        wi.execute(turned_round(), fb)
    msg = str(exc.value)
    assert "cycle with the board's edges F1 -> F2 -> F1" in msg
    assert ("spec: issues.F1.blocked_by: F2 — new on the board; "
            "leave it out with --drop-edge F1:F2") in msg
    assert f"board: {f2} (F2) blocked by {f1} (F1)" in msg
    assert [(e["from"], e["to"], e["source"]) for e in exc.value.cycle] == [
        ("F1", "F2", "spec"), ("F2", "F1", "board")]
    assert fb.calls == before


def test_an_edge_on_the_board_and_in_the_spec_is_named_as_the_boards():
    imp = wi.Importer(milestone_spec(), Board())
    rows = {k: {"id": f"b-{k}"} for k in ("F1", "F2", "check")}
    cycle = imp._cycle_edges(
        ["F1", "check", "F2", "F1"],
        spec_edges={("F1", "check"), ("check", "F2")},
        board_edges={"check": {"F2"}, "F2": {"F1"}}, rows=rows)
    assert [(e["from"], e["to"], e["source"], e["in_spec"]) for e in cycle] \
        == [("F1", "check", "spec", True), ("check", "F2", "board", True),
            ("F2", "F1", "board", False)]
    lines = [e["line"] for e in cycle]
    assert lines[1] == ("board: b-check (check) blocked by b-F2 (F2) — also "
                        "in the spec's issues.check.blocked_by")
    # Only the edge the board lacks is offered to --drop-edge.
    assert sum("--drop-edge" in line for line in lines) == 1


# -- --drop-edge ------------------------------------------------------------ #

def test_drop_edge_imports_without_the_edge_and_records_it():
    fb = imported()
    f1 = by_ref(fb)["spec:shelter-m1:F1"]
    epic = by_ref(fb)["spec:shelter-m1:milestone"]
    log = wi.execute(turned_round(), fb, drop_edges=["F1:F2"])
    assert f1["deps"] == []                    # the edge was not written
    rows = [r for r in log if r["result"] == wi.DROPPED]
    assert [(r["do"], r["what"]) for r in rows] == [("drop", "F1")]
    assert "blocked_by F2 left out by --drop-edge F1:F2" in rows[0]["detail"]
    mark = wi.dropped_comment(turned_round(), ("F1", "F2"))
    assert mark.startswith("DROPPED EDGE: F1 blocked_by F2")
    assert epic["comments"] == [mark]
    # A rerun with the same drop writes nothing new: the comment is there.
    before = len(fb.calls)
    wi.execute(turned_round(), fb, drop_edges=["F1:F2"])
    assert all(c[0] != "comment" for c in fb.calls[before:])
    assert epic["comments"] == [mark]


def test_the_import_does_not_drop_an_edge_by_itself():
    fb = imported()
    with pytest.raises(wi.SpecRefused):
        wi.execute(turned_round(), fb)
    with pytest.raises(wi.SpecRefused):
        wi.execute(turned_round(), fb, drop_edges=[])


def test_drop_edge_refuses_an_edge_the_spec_does_not_have_and_writes_nothing():
    fb = imported()
    before = list(fb.calls)
    with pytest.raises(workspec.SpecError) as exc:
        wi.execute(turned_round(), fb, drop_edges=["F2:F1"])
    assert "--drop-edge F2:F1: the spec has no such edge" in str(exc.value)
    assert fb.calls == before


def test_a_dropped_edge_already_on_the_board_is_kept_there():
    fb = imported()
    f1, f2 = (by_ref(fb)[f"spec:shelter-m1:{k}"]["id"] for k in ("F1", "F2"))
    log = wi.execute(milestone_spec(), fb, drop_edges=["F2:F1"])
    row = next(r for r in log if r["result"] == wi.DROPPED)
    assert f"{f2} is already blocked by {f1} on the board" in row["detail"]
    assert by_ref(fb)["spec:shelter-m1:F2"]["deps"] == [f1]


def test_a_spec_without_an_epic_records_the_drop_in_the_log_only():
    doc = milestone_spec()
    del doc["planner"]
    del doc["issues"][0]
    for it in doc["issues"]:
        it.pop("parent", None)
    fb = Board()
    log = wi.execute(doc, fb, drop_edges=["F2:F1"])
    row = next(r for r in log if r["result"] == wi.DROPPED)
    assert "no epic issue: recorded here only" in row["detail"]
    assert all(c[0] != "comment" for c in fb.calls)


# -- parsing ---------------------------------------------------------------- #

def colon_spec() -> dict:
    """Keys that hold ``:`` (``_KEY`` allows it)."""
    return {"spec": 1, "name": "c", "title": "c", "leader": {"mode": "none"},
            "issues": [
                {"key": "a", "title": "a"},
                {"key": "a:b", "title": "ab"},
                {"key": "b", "title": "b"},
                {"key": "x", "title": "x", "blocked_by": ["a:b"]},
                {"key": "x:a", "title": "xa", "blocked_by": ["b"]},
                {"key": "y:z", "title": "yz", "blocked_by": ["a"]},
            ]}


def test_a_key_with_a_colon_is_split_where_the_spec_has_the_edge():
    doc = colon_spec()
    assert workspec.validate(doc) == []
    assert workspec.parse_drop_edge(doc, "y:z:a") == ("y:z", "a")
    with pytest.raises(workspec.SpecError) as exc:
        workspec.parse_drop_edge(doc, "x:a:b")  # x->a:b and x:a->b both exist
    assert "more than one edge" in str(exc.value)


def test_the_same_edge_given_twice_is_dropped_once():
    doc, dropped = workspec.drop_edges(milestone_spec(),
                                       ["F2:F1", "F2:F1", "check:F2"])
    assert dropped == [("F2", "F1"), ("check", "F2")]
    issues = {i["key"]: i for i in doc["issues"]}
    assert issues["F2"]["blocked_by"] == []
    assert issues["check"]["blocked_by"] == ["F1"]
    # The caller's spec is not changed.
    assert milestone_spec()["issues"][2]["blocked_by"] == ["F1"]


# -- the CLI ---------------------------------------------------------------- #

def write_spec(tmp_path, doc) -> str:
    path = tmp_path / "spec.yaml"
    path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False),
                    encoding="utf-8")
    return str(path)


def test_cli_check_drops_a_spec_cycle_and_names_the_line(tmp_path, capsys):
    doc = milestone_spec()
    doc["issues"][1]["blocked_by"] = ["F2"]    # a cycle inside the spec
    path = write_spec(tmp_path, doc)
    ns = argparse.Namespace(file=path, drop_edge=[])
    assert cli_spec._cmd_check(ns) == 1
    assert "blocked_by cycle" in capsys.readouterr().out
    ns.drop_edge = ["F1:F2"]
    assert cli_spec._cmd_check(ns) == 0
    out = capsys.readouterr().out.splitlines()
    line = next(i for i, t in enumerate(path and open(path, encoding="utf-8")
                                        .read().splitlines(), 1)
                if t.strip() == "- F2")
    assert out == [f"{path}:{line}: dropped: issues.F1.blocked_by: F2", "ok"]


def test_cli_check_refuses_an_edge_the_spec_does_not_have(tmp_path, capsys):
    path = write_spec(tmp_path, milestone_spec())
    ns = argparse.Namespace(file=path, drop_edge=["F1:F2"])
    assert cli_spec._cmd_check(ns) == 1
    assert "--drop-edge F1:F2: the spec has no such edge" in \
        capsys.readouterr().out


@pytest.fixture
def board(monkeypatch):
    fb = ReadOnlyBackend()
    monkeypatch.setattr(cli_spec, "_board_backend", lambda doc: fb)
    return fb


def test_cli_plan_diff_lists_a_dropped_edge_apart_from_the_new_ones(
        board, capsys):
    _board(board, ["frame", "W1", "W2"], deps=[("W2", "W1")])
    assert cli_spec._cmd_plan(
        _plan_args(diff=True, drop_edge=["human:W1"])) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == ("new: 3 issue(s), 0 dependency edge(s); "
                       "exists: 3 issue(s), 1 dependency edge(s); "
                       "dropped: 1 dependency edge(s)")
    new = [line for line in out[:-1] if line.endswith("board=new")]
    gone = [line for line in out[:-1] if line.endswith("board=dropped")]
    assert not any(line.startswith("dep") for line in new)
    assert gone == ["dep          issue=human blocked_by=W1 board=dropped"]
    assert cli_spec._cmd_plan(
        _plan_args(diff=True, json=True, drop_edge=["human:W1"])) == 0
    body = json.loads(capsys.readouterr().out)
    assert all(a["board"] == "new" for a in body["actions"])
    assert not any(a["do"] == "dep" for a in body["actions"])
    assert body["dropped"] == [{"do": "dep", "issue": "human",
                                "blocked_by": "W1", "board": "dropped"}]
    assert board.calls == []


def test_cli_plan_refuses_an_unknown_drop_edge(board, capsys):
    assert cli_spec._cmd_plan(_plan_args(drop_edge=["W1:W2"])) == 2
    assert "--drop-edge W1:W2: the spec has no such edge" in \
        capsys.readouterr().err


def test_the_spec_commands_take_drop_edge_more_than_once():
    p = argparse.ArgumentParser()
    cli_spec.register(p.add_subparsers())
    for cmd in ("check", "plan", "import"):
        ns = p.parse_args(["spec", cmd, str(EXAMPLE), "--drop-edge", "a:b",
                           "--drop-edge", "c:d"])
        assert ns.drop_edge == ["a:b", "c:d"]


def test_cli_import_still_asks_the_permission_first(monkeypatch, capsys,
                                                    tmp_path):
    from claude_launcher import permissions
    monkeypatch.setattr(permissions, "allows",
                        lambda action, actor: (False, f"{action}: humans only"))
    ns = argparse.Namespace(file=write_spec(tmp_path, milestone_spec()),
                            leader="", profile="", json=False,
                            drop_edge=["F2:F1"])
    assert cli_spec._cmd_import(ns) == 3
    assert "spec.import: humans only" in capsys.readouterr().err


def test_cli_import_prints_the_cycle_at_the_spec_line(monkeypatch, capsys,
                                                      tmp_path):
    from claude_launcher import daemon_client, permissions
    fb = imported()
    monkeypatch.setattr(permissions, "allows", lambda action, actor: (True, ""))
    monkeypatch.setattr(daemon_client, "ensure_running", lambda: None)
    monkeypatch.setattr(wi, "DaemonBackend", lambda client, base: fb)
    monkeypatch.setattr(wi, "board_dir", lambda doc, default="": str(tmp_path))
    monkeypatch.setattr(cli_spec, "_import_proposal", lambda *a: None)
    path = write_spec(tmp_path, turned_round())
    ns = argparse.Namespace(file=path, leader="", profile="", json=False,
                            drop_edge=[])
    assert cli_spec._cmd_import(ns) == 1
    err = capsys.readouterr().err
    line = next(i for i, t in enumerate(
        open(path, encoding="utf-8").read().splitlines(), 1)
        if t.strip() == "- F2")
    assert (f"{path}:{line}: issues.F1.blocked_by: F2 "
            "(spec edge; --drop-edge F1:F2)") in err
    ns.drop_edge = ["F1:F2"]
    assert cli_spec._cmd_import(ns) == 0
    out = capsys.readouterr().out
    assert "dropped" in out and "--drop-edge F1:F2" in out
