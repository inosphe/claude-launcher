"""repo_sync dry_run (claunch-y3psg): the push path without the push.

The CLI has long had ``claunch reposync master --dry-run``
(:mod:`cli_reposync`); the MCP tool now gets the same preview. With
``dry_run=true`` a ``sync`` or ``branch_push`` call fetches and plans, then
answers ``status "dry_run"`` with the plan card. The approval gate, the
rebase, and the push do not run, so nothing changes locally or on the
remote -- the way to exercise the push path safely before asking a person
to approve it.
"""

from __future__ import annotations

import pytest

from claude_launcher import reposync, reposync_mcp


def _plan() -> reposync.Plan:
    # ahead=1 with action PUSH: a plan whose sync would really push, so the
    # gate is on the table -- dry_run must skip it, the plain path must not
    return reposync.Plan(repo="C:/repo", remote="origin", branch="master",
                         local="a" * 40, upstream="b" * 40,
                         action=reposync.PUSH, ahead=1, behind=0,
                         checkout="C:/tree")


@pytest.fixture
def planned(monkeypatch):
    """Everything up to and including the plan is stubbed; what must not
    run (the gate, the execute/publish, the history record) is recorded."""
    calls = {"authorize": [], "execute": [], "publish": [], "recorded": []}

    monkeypatch.setattr(reposync_mcp.flow, "client", lambda: object())
    monkeypatch.setattr(reposync_mcp.flow, "resolve_repo",
                        lambda workspace: ("C:/repo", "ws"))
    monkeypatch.setattr(reposync_mcp.reposync, "choose_remote",
                        lambda repo, remote, keys=None: "origin")
    monkeypatch.setattr(reposync_mcp.reposync, "plan", lambda *a, **k: _plan())
    monkeypatch.setattr(reposync_mcp.reposync, "remotes",
                        lambda repo: {"origin": "https://h/o/r"})
    monkeypatch.setattr(reposync_mcp.reposync, "url_key", lambda url: "h/o/r")
    monkeypatch.setattr(reposync_mcp.flow, "plan_card",
                        lambda p, **kw: {"plan": "card"})

    def authorize(*a, **k):
        calls["authorize"].append(1)
        return {"go": False, "status": "waiting_approval"}

    monkeypatch.setattr(reposync_mcp.flow, "authorize", authorize)
    monkeypatch.setattr(reposync_mcp.reposync, "execute",
                        lambda *a, **k: calls["execute"].append(1))
    monkeypatch.setattr(reposync_mcp.reposync, "publish_branch",
                        lambda *a, **k: calls["publish"].append(1))
    monkeypatch.setattr(reposync_mcp.flow, "recorded",
                        lambda entry, fn, done: calls["recorded"].append(1) or fn())
    return calls


def test_sync_dry_run_plans_without_gate_or_execute(planned):
    result = reposync_mcp.call_tool("repo_sync",
                                    {"action": "sync", "remote": "origin",
                                     "dry_run": True})
    assert result["status"] == "dry_run"
    assert result["plan"]["action"] == reposync.PUSH
    assert result["card"] == {"plan": "card"}
    assert planned["authorize"] == []
    assert planned["execute"] == []
    assert planned["recorded"] == []


def test_branch_push_dry_run_plans_without_gate_or_publish(monkeypatch, planned):
    monkeypatch.setattr(reposync_mcp.flow, "relay_identity", lambda c: ("me", None))
    monkeypatch.setattr(reposync_mcp.reposync, "git", lambda *a, **k: "a" * 40)
    monkeypatch.setattr(reposync_mcp.reposync, "shared_ref",
                        lambda me, branch: f"{me}/{branch}")
    result = reposync_mcp.call_tool("repo_sync",
                                    {"action": "branch_push", "branch": "feat",
                                     "remote": "origin", "dry_run": True})
    assert result["status"] == "dry_run"
    assert result["plan"]["action"] == "publish"
    assert result["plan"]["branch"] == "me/feat"
    assert planned["authorize"] == []
    assert planned["publish"] == []
    assert planned["recorded"] == []


def test_sync_without_dry_run_still_gates(planned):
    """Guard: skipping the gate is the dry_run path only."""
    result = reposync_mcp.call_tool("repo_sync",
                                    {"action": "sync", "remote": "origin"})
    assert result["status"] == "waiting_approval"
    assert planned["authorize"] == [1]
    assert planned["execute"] == []


def test_branch_push_without_dry_run_still_gates(monkeypatch, planned):
    monkeypatch.setattr(reposync_mcp.flow, "relay_identity", lambda c: ("me", None))
    monkeypatch.setattr(reposync_mcp.reposync, "git", lambda *a, **k: "a" * 40)
    monkeypatch.setattr(reposync_mcp.reposync, "shared_ref",
                        lambda me, branch: f"{me}/{branch}")
    result = reposync_mcp.call_tool("repo_sync",
                                    {"action": "branch_push", "branch": "feat",
                                     "remote": "origin"})
    assert result["status"] == "waiting_approval"
    assert planned["authorize"] == [1]
    assert planned["publish"] == []
