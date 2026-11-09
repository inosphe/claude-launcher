"""``relay-demo-v2``: a daemon-API-only demo, exposed on its own relay tunnel,
iterated with the user over threads (claunch-bqwf9, from claunch-al7b9).

What these pin:

* the workflow compiles with no check findings;
* the relay step branches on how many relays ``store.relays_config()`` lists:
  none asks the user, one is used as is, two or more go to a user question
  (2026-11-10 user request in th-4c735a);
* every decision that ends or skips work (design agreement, relay pick, end of
  the iteration loop) is a person's question: ``ask-user`` with no ``from``;
* the steps whose completion a command can measure carry a ``verify``: a clean
  tree after each iteration, child issues on the run's issue before wrap-up;
* the four rules (no acting as a user, no daemon restart, scratch paths, token
  stays in the server) reach every task.
"""

from __future__ import annotations

import json
import subprocess
import sys

from claude_launcher.cflow2 import check, layers

RULES = {"no-act-as-user", "no-daemon-restart", "scratch-paths", "token-stays-in-server"}


def _chart():
    return layers.load("relay-demo-v2")


def _by_label(chart, label):
    return [n for n in chart.nodes.values() if n.label == label]


def test_workflow_compiles_with_no_findings():
    assert [str(f) for f in check.check(_chart())] == []


def test_workflow_has_the_step_structure():
    labels = {n.label for n in _chart().nodes.values() if n.label}
    assert {"align-loop", "align", "align-confirm", "scaffold", "relay-list",
            "relay-missing", "relay-pick", "relay-connect", "iterations",
            "iterate", "end-confirm", "deferrals", "wrapup"} <= labels


def test_relay_branch_follows_the_relay_count():
    chart = _chart()
    guards = []
    for n in chart.nodes.values():
        if n.type != "cond":
            continue
        branches = n.props["branches"]
        if any("relay-list" in (b["guard"] or "") for b in branches):
            guards = [(b["guard"], chart.nodes[b["child"]]) for b in branches]
    assert [g for g, _ in guards] == [
        "$result['relay-list'].value.count == 0",
        "$result['relay-list'].value.count == 1",
        None,
    ]
    assert guards[0][1].label == "relay-missing"
    assert guards[1][1].label == "relay-connect"
    # two or more: the user picks, then the same connect step runs
    else_labels = {chart.nodes[c].label for c in guards[2][1].props["children"]}
    assert {"relay-pick", "relay-connect"} <= else_labels


def test_decisions_that_end_or_skip_work_are_asked_of_a_person():
    chart = _chart()
    for label in ("align-confirm", "relay-missing", "relay-pick", "end-confirm"):
        scopes = [n for n in chart.nodes.values()
                  if n.type == "scope" and n.props.get("proc") == "ask-user"
                  and (n.label == label or n.id.startswith(f"{label}."))]
        assert scopes, label
        for n in scopes:
            # no `from`: nobody but a person answers it
            assert "from" not in n.props["with_"], label


def test_iteration_loop_exits_only_through_end_confirm():
    chart = _chart()
    [loop] = _by_label(chart, "iterations")
    assert loop.props["guard"] == "true" and loop.props["rounds"] is True
    breaks = [n for n in chart.nodes.values()
              if n.type == "control" and n.props.get("op") == "break"
              and n.props.get("target") == loop.id]
    assert breaks
    for n in breaks:
        assert any(chart.nodes[a].label == "end-confirm" for a in chart.ancestors(n.id)), n.id


def test_measurable_steps_carry_a_verify():
    chart = _chart()
    verify = {label: _by_label(chart, label)[0].props["verify"]["run"]
              for label in ("scaffold", "relay-connect", "iterate", "deferrals")}
    for label in ("scaffold", "relay-connect", "iterate"):
        assert 'git status --porcelain' in verify[label], label
    assert "$CFLOW_IN_ISSUE" in verify["deferrals"]
    assert "parent-child" in verify["deferrals"]


def test_iterate_reports_ended_without_a_commit():
    [iterate] = _by_label(_chart(), "iterate")
    assert set(iterate.props["returns"]) == {"ok", "ended"}
    assert "commit" in iterate.props["returns"]["ok"]


def test_rules_reach_every_task():
    chart = _chart()
    tasks = [n for n in chart.nodes.values()
             if n.type == "task" and n.label in
             {"align", "scaffold", "relay-list", "relay-connect", "iterate", "deferrals", "wrapup"}]
    assert len(tasks) >= 7
    for n in tasks:
        assert RULES <= set(n.props["rules"]), n.label


def test_relay_list_command_prints_id_and_url_only(tmp_path, monkeypatch):
    """The relay-list prompt's command, run against an isolated config with two relays."""
    from claude_launcher import store

    [node] = _by_label(_chart(), "relay-list")
    prompt = node.props["prompt"]
    start = prompt.index("uv run --no-sync python -c ")
    code = prompt[start:].split('"', 2)[1]
    assert "token" not in code

    doc = {"daemon": {"relays": [
        {"id": "relay-a", "url": "wss://a.example/ws", "token": "SECRET-A"},
        {"id": "relay-b", "url": "wss://b.example/ws", "token": "SECRET-B"},
    ]}}
    monkeypatch.setattr(store, "load", lambda *a, **k: doc)
    out = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a))))
    exec(compile(code, "<relay-list>", "exec"), {})
    assert out == ["relay-a wss://a.example/ws", "relay-b wss://b.example/ws"]


def test_deferrals_verify_reads_parent_child_dependents(tmp_path):
    """The verify's python filter, fed the shapes `claunch beads show --json` returns."""
    [node] = _by_label(_chart(), "deferrals")
    run = node.props["verify"]["run"]
    code = run.split('python -c "', 1)[1].rsplit('"', 1)[0]

    def exit_for(payload: str) -> int:
        return subprocess.run([sys.executable, "-c", code], input=payload,
                              text=True, capture_output=True).returncode

    with_child = [{"id": "x", "dependents": [{"id": "x.1", "dependency_type": "parent-child"}]}]
    related_only = [{"id": "x", "dependents": [{"id": "y", "dependency_type": "related"}]}]
    assert exit_for(json.dumps(with_child)) == 0
    assert exit_for(json.dumps(related_only)) == 1
    assert exit_for(json.dumps([{"id": "x"}])) == 1
    assert exit_for("") != 0  # `beads show ""` prints nothing: no issue, no pass
