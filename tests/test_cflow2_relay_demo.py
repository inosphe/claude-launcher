"""The relay demo: a daemon-API-only demo, exposed on its own relay tunnel,
iterated with the user over threads (claunch-bqwf9, from claunch-al7b9).

The procedure lives once, in the package-layer procedure ``relay-demo-body``;
two thin wrappers call it (claunch-bqwf9.1): the workflow ``relay-demo-v2``
(started on its own) and the pack procedure ``demo:relay-demo`` (called from
another run's active task once the pack is installed). The structural checks
run over all three charts, so a wrapper that drops or duplicates a step fails.

What these pin:

* the three definitions compile with no check findings, and each wrapper is a
  single call of the body;
* ``demo_dir`` is required and the scaffold verify refuses an empty one (it used
  to pass on any ``demos/*/README.md``);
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
import os
import shutil
import subprocess
import sys
import textwrap

import pytest

from claude_launcher.cflow2 import check, frontend, layers, procpacks, runtime

RULES = {"no-act-as-user", "no-daemon-restart", "scratch-paths", "token-stays-in-server"}
BODY = "relay-demo-body"
PACK_PROC = "demo:relay-demo"
CHARTS = ("workflow", "body", "pack")


def _load(which: str, cwd: str = "."):
    if which == "workflow":
        return layers.load("relay-demo-v2")
    if which == "body":
        return layers.load(BODY)
    return procpacks.load(PACK_PROC, cwd, installed_only=False)


@pytest.fixture(params=CHARTS)
def chart(request, tmp_path):
    return _load(request.param, str(tmp_path))


def _chart():
    return layers.load("relay-demo-v2")


def _by_label(chart, label):
    return [n for n in chart.nodes.values() if n.label == label]


def _tail(node_id: str) -> str:
    """A node id without the call prefixes (``relay-demo/align-confirm.call``)."""
    return node_id.rsplit("/", 1)[-1]


def test_definitions_compile_with_no_findings(chart):
    assert [str(f) for f in check.check(chart)] == []


@pytest.mark.parametrize("which,arg", [("workflow", "$data.inputs.{}"),
                                       ("pack", "$params.{}")])
def test_each_wrapper_is_one_call_of_the_body(which, arg, tmp_path):
    chart = _load(which, str(tmp_path))
    scopes = [n for n in chart.nodes.values()
              if n.type == "scope" and n.props.get("proc") == BODY]
    assert len(scopes) == 1, which
    with_ = scopes[0].props["with_"]
    assert with_ == {name: {"expr": arg.format(name)} for name in ("issue", "demo_dir", "tunnel_name")}
    # no task of its own: every task comes from the body
    assert all(n.id.startswith(f"{scopes[0].id}/") for n in chart.nodes.values()
               if n.type == "task"), which


def test_issue_and_demo_dir_are_required_everywhere(tmp_path):
    body = _load("body")
    pack = _load("pack", str(tmp_path))
    for chart in (body, pack):
        assert chart.kind == "procedure"
        assert chart.params["issue"].get("required") is True
        assert chart.params["demo_dir"].get("required") is True
        assert chart.params["tunnel_name"].get("default") == ""
        assert set(chart.returns) == {"ok"}
        assert set(chart.returns["ok"]) == {"demo_dir", "tunnel_url", "commits", "deferred"}
    inputs = _chart().meta["inputs"]
    assert inputs["issue"].get("required") is True
    assert inputs["demo_dir"].get("required") is True


def test_the_pack_has_no_role_filter(tmp_path):
    pack = procpacks.get("demo", str(tmp_path))
    assert pack is not None and pack.layer == "package"
    assert pack.roles is None
    assert pack.to_dict()["procedures"] == [PACK_PROC]


def test_workflow_has_the_step_structure(chart):
    labels = {n.label for n in chart.nodes.values() if n.label}
    assert {"align-loop", "align", "align-confirm", "scaffold", "relay-list",
            "relay-missing", "relay-pick", "relay-connect", "iterations",
            "iterate", "end-confirm", "deferrals", "wrapup"} <= labels


def test_relay_branch_follows_the_relay_count(chart):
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


def test_decisions_that_end_or_skip_work_are_asked_of_a_person(chart):
    for label in ("align-confirm", "relay-missing", "relay-pick", "end-confirm"):
        scopes = [n for n in chart.nodes.values()
                  if n.type == "scope" and n.props.get("proc") == "ask-user"
                  and (n.label == label or _tail(n.id).startswith(f"{label}."))]
        assert scopes, label
        for n in scopes:
            # no `from`: nobody but a person answers it
            assert "from" not in n.props["with_"], label


def test_iteration_loop_exits_only_through_end_confirm(chart):
    [loop] = _by_label(chart, "iterations")
    assert loop.props["guard"] == "true" and loop.props["rounds"] is True
    breaks = [n for n in chart.nodes.values()
              if n.type == "control" and n.props.get("op") == "break"
              and n.props.get("target") == loop.id]
    assert breaks
    for n in breaks:
        assert any(chart.nodes[a].label == "end-confirm" for a in chart.ancestors(n.id)), n.id


def test_measurable_steps_carry_a_verify(chart):
    verify = {label: _by_label(chart, label)[0].props["verify"]["run"]
              for label in ("scaffold", "relay-connect", "iterate", "deferrals")}
    for label in ("scaffold", "relay-connect", "iterate"):
        assert 'git status --porcelain' in verify[label], label
    assert "$CFLOW_IN_ISSUE" in verify["deferrals"]
    assert "parent-child" in verify["deferrals"]


def test_iterate_reports_ended_without_a_commit(chart):
    [iterate] = _by_label(chart, "iterate")
    assert set(iterate.props["returns"]) == {"ok", "ended"}
    assert "commit" in iterate.props["returns"]["ok"]


def test_rules_reach_every_task(chart):
    tasks = [n for n in chart.nodes.values()
             if n.type == "task" and n.label in
             {"align", "scaffold", "relay-list", "relay-connect", "iterate", "deferrals", "wrapup"}]
    assert len(tasks) >= 7
    for n in tasks:
        assert RULES <= set(n.props["rules"]), n.label


def test_relay_list_command_prints_id_and_url_only(tmp_path, monkeypatch):
    """The relay-list prompt's command, run against an isolated config with two relays."""
    from claude_launcher import store

    [node] = _by_label(_load("body"), "relay-list")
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
    [node] = _by_label(_load("body"), "deferrals")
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


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def test_scaffold_verify_refuses_an_empty_demo_dir(tmp_path):
    """The old verify passed on any committed ``demos/*/README.md`` when demo_dir
    was empty (claunch-bqwf9 review note). Run it in a repo that has one."""
    [node] = _by_label(_load("body"), "scaffold")
    run = node.props["verify"]["run"]
    repo = tmp_path / "repo"
    (repo / "demos" / "other").mkdir(parents=True)
    (repo / "demos" / "other" / "README.md").write_text("x\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")

    # The host's own PATH: Git for Windows keeps git.exe outside /usr/bin, so a
    # pinned "/usr/bin:/bin" left git unfound there and the dirty-tree check
    # read the empty output of a failed `git status` as a clean tree.
    base = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "CFLOW_"))}

    def exit_for(demo_dir: str, extra: dict[str, str] | None = None) -> int:
        env = {**base, "CFLOW_IN_DEMO_DIR": demo_dir, **(extra or {})}
        return subprocess.run([shutil.which("sh") or "sh", "-c", run], cwd=repo,
                              env=env, capture_output=True).returncode

    assert exit_for("") != 0
    assert exit_for("demos/timeline") != 0  # no README in the named directory
    assert exit_for("demos/other") == 0
    (repo / "stray.txt").write_text("x", encoding="utf-8")
    assert exit_for("demos/other") != 0  # uncommitted work
    (repo / "stray.txt").unlink()
    assert exit_for("demos/other") == 0
    # git that fails is not a clean tree. GIT_DIR points at no repository
    # instead of PATH lacking git: Git for Windows' bin/sh.exe launcher prepends
    # its own /mingw64/bin and /usr/bin to PATH, so git stayed reachable there
    # and the verify read the clean empty output as success (claunch-0vtm9.2).
    assert exit_for("demos/other", {"GIT_DIR": str(tmp_path / "not-a-repo")}) != 0


CALLER = """
cflow: 2
name: host
nodes:
  host-work: {prompt: W}
body:
  - host-work
"""


def test_an_installed_demo_pack_runs_the_body_with_its_params(tmp_path, monkeypatch):
    """The pack wrapper reaches the body by name at call time: install the
    package's demo pack in a scratch project, call it from another run's
    active task, and read the callee's first task."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    cwd = tmp_path / "proj"
    (cwd / ".claunch" / "workflows" / "v2").mkdir(parents=True)
    procpacks.install(str(cwd), "demo")
    chart = frontend.compile_text(textwrap.dedent(CALLER))
    runtime.start(chart, cwd=str(cwd), scope="w1", caps={}, driver="w1", now=1_000_000.0)
    with pytest.raises(runtime.FlowError, match="demo_dir"):
        runtime.call(PACK_PROC, "host-work", {"issue": "claunch-x"}, cwd=str(cwd),
                     scope="w1", now=1_000_000.0)
    out = runtime.call(PACK_PROC, "host-work",
                       {"issue": "claunch-x", "demo_dir": "demos/t"},
                       cwd=str(cwd), scope="w1", now=1_000_000.0)
    scope = out["called"]["scope"]
    st = runtime.status(cwd=str(cwd), scope=scope, now=1_000_000.0, tick=False)
    [task] = st["tasks"]
    assert _tail(task["label"]) == "align"
    assert "「claunch-x」" in task["prompt"] and "「demos/t」" in task["prompt"]
