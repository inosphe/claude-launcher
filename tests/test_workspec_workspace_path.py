"""``workspace_path`` has two branches, and they are deliberately different
(claunch-e6iew §1).

* **registered name + a different path** → validation fails. The registry is
  the record; one of the two is a mistake.
* **unregistered name + any path** → validation *passes*, and the import goes
  on to §4's approval card. Nothing to compare against, so a spec must not
  fail merely for naming a directory this machine has not been told about —
  that reading would refuse every first import from another machine.

These two tests exist to pin the *second* branch, because "unregistered means
invalid" is the plausible misreading.
"""

from __future__ import annotations

import os

import yaml

from claude_launcher import workspaces, workspec


def _base() -> dict:
    return {
        "spec": 1, "name": "ws-path-demo",
        "mesh": {"mode": "new"},
        "leader": {"mode": "shared", "shared": {"candidates": ["s29"]}},
        "agents": [{"id": "w1", "kind": "worker"}],
        "issues": [{"key": "W1", "type": "task", "title": "t",
                    "assignee": "w1"}],
    }


def _register(tmp_path, name="ws-a"):
    d = tmp_path / name
    d.mkdir()
    return workspaces.add(str(d), name=name).path


def test_a_registered_name_and_a_different_path_fails_validation(home,
                                                                 tmp_path):
    registered = _register(tmp_path, "ws-a")
    other = tmp_path / "elsewhere"
    other.mkdir()
    doc = _base()
    doc["workspace"] = "ws-a"
    doc["workspace_path"] = str(other)

    errs = workspec.validate(doc)
    assert any("workspace_path" in e for e in errs), errs
    assert any(registered in e for e in errs), errs
    # The error is about the mismatch, not about the directory existing:
    # the file does exist at ``other``; the claim is what is wrong.
    assert other.is_dir()

    # The same path the registry holds passes.
    doc["workspace_path"] = registered
    assert workspec.validate(doc) == []


def test_an_unregistered_name_with_any_path_passes_validation(home, tmp_path):
    """The branch that must *not* be read as "invalid". There is nothing to
    compare, so validation passes and §4's approval card decides."""
    doc = _base()
    doc["workspace"] = "never-registered"
    doc["workspace_path"] = str(tmp_path / "somewhere-not-there")
    assert workspec.validate(doc) == []

    # A path with no name at all is not this axis's error either: the import
    # refuses on its own (board_dir), with the way to say it.
    doc2 = _base()
    doc2["workspace_path"] = "/anywhere"
    assert workspec.validate(doc2) == []


def test_a_spec_without_workspace_path_never_fails_on_this_axis(home,
                                                                tmp_path):
    _register(tmp_path, "ws-b")
    doc = _base()
    doc["workspace"] = "ws-b"
    assert workspec.validate(doc) == []
