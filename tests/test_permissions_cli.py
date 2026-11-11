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
