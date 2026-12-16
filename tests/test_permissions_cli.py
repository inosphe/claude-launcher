"""The CLI reaches the same ``permissions`` table as the HTTP routes.

The reason this file exists: before claunch-e6iew the web route refused an
import whose workspace was unknown while ``claunch spec import`` fell through
to the current directory and imported anyway — the web was closed and the CLI
was the way in. The CLI now reads who is asking (``CLAUNCH_SESSION`` in a
managed session's shell) and consults the same table, so closing a door in
the dashboard closes it in the shell too.
"""

from __future__ import annotations

import os

import pytest

from claude_launcher import cli_spec, cli_workspace, permissions, workspaces


def _managed(monkeypatch, session="s-test"):
    """A managed session's shell: the one thing that makes this CLI an agent."""
    monkeypatch.setenv("CLAUNCH_SESSION", session)


def _person(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)


def test_the_cli_reads_the_managed_session_as_its_actor(monkeypatch):
    _managed(monkeypatch, "s-abc")
    actor = cli_spec._actor()
    assert actor["kind"] == "agent" and actor["name"] == "s-abc"
    _person(monkeypatch)
    actor = cli_spec._actor()
    assert actor["kind"] == "user"


def test_spec_import_from_a_managed_shell_is_refused_by_default(home,
                                                                monkeypatch,
                                                                tmp_path):
    """Deny for an agent: the CLI exits 3 with the config key named, before it
    talks to the daemon or reads the spec."""
    _managed(monkeypatch)
    spec = tmp_path / "spec.yaml"
    spec.write_text("spec: 1\nname: x\n", encoding="utf-8")
    import argparse
    args = argparse.Namespace(file=str(spec), leader="own", profile="",
                              json=False)
    assert cli_spec._cmd_import(args) == 3


def test_spec_import_passes_the_permission_gate_for_a_person(home, monkeypatch,
                                                             tmp_path, capsys):
    """A person's shell is not stopped by the table. This test asserts only
    that the *permission* refusal is absent: the import then fails on the
    spec itself (no leader choice, no workspace), which is a different exit."""
    _person(monkeypatch)
    spec = tmp_path / "spec.yaml"
    spec.write_text("spec: 1\nname: x\n", encoding="utf-8")
    import argparse
    args = argparse.Namespace(file=str(spec), leader="", profile="",
                              json=False)
    code = cli_spec._cmd_import(args)
    assert code == 2, "expected to get past permissions and fail on the spec"
    err = capsys.readouterr().err
    assert "permissions" not in err


def test_workspace_add_from_a_managed_shell_is_refused_by_default(
        home, monkeypatch, tmp_path, capsys):
    """Registering a directory is vouching for it: the same table decides."""
    _managed(monkeypatch)
    d = tmp_path / "dir"
    d.mkdir()
    import argparse
    args = argparse.Namespace(path=str(d), name="new-ws")
    assert cli_workspace._cmd_add(args) == 1
    assert "workspace.register" in capsys.readouterr().err
    # And nothing was registered.
    assert workspaces.get("new-ws") is None


def test_workspace_add_from_a_person_registers(home, monkeypatch, tmp_path):
    _person(monkeypatch)
    d = tmp_path / "dir"
    d.mkdir()
    import argparse
    args = argparse.Namespace(path=str(d), name="new-ws")
    assert cli_workspace._cmd_add(args) == 0
    assert workspaces.get("new-ws") is not None


def test_the_config_can_open_the_cli_gate_too(home, monkeypatch, tmp_path):
    """The point of a table: allow flips it for the CLI as well, not only the
    route."""
    from claude_launcher import store
    store.update(lambda doc: doc.__setitem__(
        "permissions", {"workspace.register": {"agent": "allow"}}))
    _managed(monkeypatch)
    d = tmp_path / "dir"
    d.mkdir()
    import argparse
    args = argparse.Namespace(path=str(d), name="new-ws")
    assert cli_workspace._cmd_add(args) == 0
    assert workspaces.get("new-ws") is not None


# ----------------------------------------------------- gds6 milestone export


def _export_args(**over):
    import argparse
    base = dict(op="export", spec="sz-m1", frame="", branch="", root="", remote="",
                sha="", stage="", run="", timeout=0, poll=0, milestone="M1", out="",
                server="", frames="", drop_unincluded=False, sub="", decision="",
                option=[], revision=None, ref="", question="", rule=[], session="",
                apply=False, feedback="", keep=False, round=None)
    base.update(over)
    return argparse.Namespace(**base)


def test_milestone_export_from_a_managed_shell_is_refused_before_any_request(
        home, monkeypatch, capsys):
    """gds6 records the export, so an agent's export is refused by the table
    (milestone.export defaults to deny): exit 9, and nothing past the gate
    runs -- no board lookup and no gds6 request."""
    from claude_launcher import cli_milestone, milestone_gds6
    _managed(monkeypatch)

    def reached(*a, **k):
        pytest.fail("the export went past the permission gate")

    monkeypatch.setattr(cli_milestone, "_board", reached)
    monkeypatch.setattr(milestone_gds6, "run", reached)
    assert cli_milestone._cmd_gds6(_export_args()) == 9
    assert "milestone.export" in capsys.readouterr().err


def test_milestone_export_passes_the_gate_for_a_person(home, monkeypatch):
    from claude_launcher import cli_milestone, milestone, milestone_gds6
    _person(monkeypatch)
    monkeypatch.setattr(cli_milestone, "_board", lambda args: {})
    monkeypatch.setattr(milestone, "find_epic", lambda board, spec: {"id": "E"})
    monkeypatch.setattr(milestone, "planner_of",
                        lambda board, epic: {"server": "http://gds6.invalid",
                                             "workspace": "ws", "milestone": "M1"})
    ran = []
    monkeypatch.setattr(milestone_gds6, "run",
                        lambda op, planner, opts, out, err, **k: ran.append(op) or 0)
    assert cli_milestone._cmd_gds6(_export_args()) == 0
    assert ran == ["export"]


# ------------------------------------------------- gds6 decision verbs (claunch-by2wu.1)


def _decision_args(sub, **over):
    import argparse
    base = dict(op="decision", sub=sub, spec="sz-m1", frame="", branch="", root="", remote="",
                sha="", stage="", run="", timeout=0, poll=0, milestone="M1", out="",
                server="", frames="", drop_unincluded=False, decision="d-1", option=["2"],
                revision=5, ref="thr-1", question="", rule=[], pred="", mode="",
                action="", reason="", request_id="", apply=False, session="",
                feedback="", keep=False, round=None)
    base.update(over)
    return argparse.Namespace(**base)


@pytest.mark.parametrize("sub", ["answer", "new"])
def test_decision_verbs_from_a_managed_shell_are_refused_before_any_request(
        sub, home, monkeypatch, capsys):
    """A card answer or a new card writes to the real gds6 plane, so an agent is
    refused by the table (milestone.decision.<sub> defaults to deny): exit 9,
    and nothing past the gate runs -- no board lookup and no gds6 request."""
    from claude_launcher import cli_milestone, milestone_gds6
    _managed(monkeypatch)

    def reached(*a, **k):
        pytest.fail(f"decision {sub} went past the permission gate")

    monkeypatch.setattr(cli_milestone, "_board", reached)
    monkeypatch.setattr(milestone_gds6, "run", reached)
    opts = _decision_args(sub, option=["2"] if sub == "answer" else ["A=a", "B=b"],
                          question="q?", rule=["L-1"])
    assert cli_milestone._cmd_gds6(opts) == 9
    assert f"milestone.decision.{sub}" in capsys.readouterr().err


@pytest.mark.parametrize("sub", ["answer", "new"])
def test_decision_verbs_pass_the_gate_for_a_person(sub, home, monkeypatch):
    from claude_launcher import cli_milestone, milestone, milestone_gds6
    _person(monkeypatch)
    monkeypatch.setattr(cli_milestone, "_board", lambda args: {})
    monkeypatch.setattr(milestone, "find_epic", lambda board, spec: {"id": "E"})
    monkeypatch.setattr(milestone, "planner_of",
                        lambda board, epic: {"server": "http://gds6.invalid",
                                             "workspace": "ws", "milestone": "M1"})
    ran = []
    monkeypatch.setattr(milestone_gds6, "run",
                        lambda op, planner, opts, out, err, **k: ran.append((op, opts["sub"])) or 0)
    opts = _decision_args(sub, option=["2"] if sub == "answer" else ["A=a", "B=b"],
                          question="q?", rule=["L-1"])
    assert cli_milestone._cmd_gds6(opts) == 0
    assert ran == [("decision", sub)]


def test_reject_apply_from_a_managed_shell_is_refused_but_the_preview_is_not(
        home, monkeypatch, capsys):
    """``reject --apply`` writes to the real gds6 plane (milestone.reject, default deny:
    exit 9, no request); the preview only reads, so the gate lets it through."""
    from claude_launcher import cli_milestone, milestone, milestone_gds6
    _managed(monkeypatch)
    monkeypatch.setattr(cli_milestone, "_board", lambda args: {})
    monkeypatch.setattr(milestone, "find_epic", lambda board, spec: {"id": "E"})
    monkeypatch.setattr(milestone, "planner_of", lambda board, epic: {"server": "http://x.invalid"})
    ran = []
    monkeypatch.setattr(milestone_gds6, "run",
                        lambda op, planner, opts, out, err, **k: ran.append(opts["apply"]) or 0)
    apply = _decision_args("", op="reject", feedback="x", round=2, apply=True)
    assert cli_milestone._cmd_gds6(apply) == 9
    assert "milestone.reject" in capsys.readouterr().err and ran == []
    preview = _decision_args("", op="reject", feedback="x")
    assert cli_milestone._cmd_gds6(preview) == 0 and ran == [False]
