"""The ``medium`` model role and the routing slot of a ``session`` delegation
(claunch-h6qjq).

``medium`` is the Sonnet tier. It and ``default`` stand in for each other: a
profile that declares only one of them gets that id for both. A cflow v2 task
with ``routing_slot: <slot>`` has its ``session`` child spawned with the
profile/model that slot resolves to, instead of inheriting the driver's model.
"""

from __future__ import annotations

import pytest

from claude_launcher import provider_spec, spawn, translators
from claude_launcher.cflow2 import frontend, runtime
from claude_launcher.cflow2.store import RunStore
from claude_launcher.daemon import cflow2_exec, routing_slots

from test_cflow2_clock import FakeManager, FakeSession, _clock, _start
from test_cflow2_clock import _no_dispatcher  # noqa: F401 - its autouse fixture


# -- the role vocabulary --------------------------------------------------------


def test_medium_is_a_role_between_small_and_large():
    roles = provider_spec.MODEL_ROLES
    assert roles.index("small") < roles.index("medium") < roles.index("large")


def test_default_and_medium_stand_in_for_each_other():
    only_default = provider_spec.ProviderSpec(models={"default": "D"})
    assert only_default.model("medium") == "D"
    only_medium = provider_spec.ProviderSpec(models={"medium": "M"})
    assert only_medium.model("default") == "M"
    both = provider_spec.ProviderSpec(models={"default": "D", "medium": "M"})
    assert (both.model("default"), both.model("medium")) == ("D", "M")


def test_the_fallback_cycle_ends_when_neither_is_declared():
    assert provider_spec.ProviderSpec().model("medium") is None
    assert provider_spec.ProviderSpec().model("default") is None
    assert provider_spec.role_chain("medium") == ("medium", "default")
    assert provider_spec.role_chain("xlarge") == ("xlarge", "large")


def test_claude_reads_sonnet_through_the_medium_role():
    assert provider_spec.CLAUDE_MODEL_VARS["medium"] == ("ANTHROPIC_DEFAULT_SONNET_MODEL",)
    assert provider_spec.CLAUDE_MODEL_VARS["default"] == ("ANTHROPIC_MODEL",)
    assert spawn._CLAUDE_ROLE_ALIASES["medium"] == "sonnet"
    assert "default" not in spawn._CLAUDE_ROLE_ALIASES


def test_a_profile_with_only_default_still_fills_sonnets_variable():
    """The environment a ``default``-only provider produces is the one it
    produced while Sonnet's variable belonged to ``default``."""
    spec = provider_spec.ProviderSpec(models={"default": "D"})
    env = translators.claude(spec).env
    assert env["ANTHROPIC_MODEL"] == "D"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "D"


def test_a_layer_moving_default_moves_sonnets_variable_when_medium_is_unset():
    layer = provider_spec.ProviderSpec(models={"default": "E"})
    ctx = provider_spec.ProviderSpec(models={"default": "E"})
    env = translators.claude_layer(ctx, layer)
    assert env["ANTHROPIC_MODEL"] == "E"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "E"


def test_a_layer_moving_default_leaves_a_declared_medium_alone():
    layer = provider_spec.ProviderSpec(models={"default": "E"})
    ctx = provider_spec.ProviderSpec(models={"default": "E", "medium": "M"})
    env = translators.claude_layer(ctx, layer)
    assert env["ANTHROPIC_MODEL"] == "E"
    assert "ANTHROPIC_DEFAULT_SONNET_MODEL" not in env


def test_legacy_env_with_one_id_for_both_keeps_default():
    spec = provider_spec.from_legacy_env({
        "ANTHROPIC_MODEL": "D", "ANTHROPIC_DEFAULT_SONNET_MODEL": "D"})
    assert spec.models == {"default": "D"}
    assert spec.model("medium") == "D"


def test_legacy_env_with_two_ids_keeps_both():
    spec = provider_spec.from_legacy_env({
        "ANTHROPIC_MODEL": "D", "ANTHROPIC_DEFAULT_SONNET_MODEL": "S"})
    assert spec.models == {"default": "D", "medium": "S"}


def test_claude_spawn_turns_the_medium_preset_into_sonnet():
    child = {"harness": "claude", "model": "medium", "profile": None}
    spawn._resolve_model_preset(child)
    assert child["model"] == "sonnet"


# -- routing_slot on a task -----------------------------------------------------


SLOT_WF = """
    routing_slots:
      report:
        label: report writer
        default: {model: medium}
    nodes:
      t: {prompt: "write", returns: {ok: {path: str}}, executor: [session, subagent], routing_slot: report}
      after: {prompt: after}
    body: [t, after]
"""
CAPS = {"session.spawn": True, "subagent.spawn": True, "mcp.claunch": True}


def _compile(src):
    import textwrap
    return frontend.compile_text("cflow: 2\nname: t\n" + textwrap.dedent(src))


def test_a_task_names_its_routing_slot():
    chart = _compile(SLOT_WF)
    node = next(n for n in chart.nodes.values() if n.label == "t")
    assert node.props["routing_slot"] == "report"


def test_an_undeclared_routing_slot_is_refused():
    with pytest.raises(frontend.FrontendError, match="routing_slot 'nope' is not declared in"):
        _compile(SLOT_WF.replace("routing_slot: report", "routing_slot: nope"))


def test_a_routing_slot_needs_a_session_executor():
    with pytest.raises(frontend.FrontendError, match="executor has no session"):
        _compile(SLOT_WF.replace("executor: [session, subagent]", "executor: [subagent]"))


def test_the_session_child_gets_the_slots_model(home, tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    mgr = FakeManager(FakeSession("own", str(run_dir)))
    calls = []

    def spawn_child(parent_name, body):
        calls.append(body)
        mgr.sessions["kid"] = FakeSession("kid", str(tmp_path / "kid"))
        return "kid"

    clock = _clock(mgr, spawn=spawn_child)
    clock.scan()
    _start(run_dir, SLOT_WF, caps=CAPS)
    clock.scan()
    assert calls, "the session delegation was not spawned"
    assert calls[0]["model"] == "medium"
    assert "profile" not in calls[0]


def test_a_task_without_a_slot_still_inherits(home, tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    mgr = FakeManager(FakeSession("own", str(run_dir)))
    calls = []

    def spawn_child(parent_name, body):
        calls.append(body)
        mgr.sessions["kid"] = FakeSession("kid", str(tmp_path / "kid"))
        return "kid"

    clock = _clock(mgr, spawn=spawn_child)
    clock.scan()
    _start(run_dir, SLOT_WF.replace(", routing_slot: report", ""), caps=CAPS)
    clock.scan()
    assert calls and "model" not in calls[0]


def test_a_slot_that_does_not_resolve_reroutes(home, tmp_path, monkeypatch):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    mgr = FakeManager(FakeSession("own", str(run_dir)))
    calls = []
    monkeypatch.setattr(routing_slots, "resolve",
                        lambda *a, **k: {"ok": False, "error": "tier 'x' does not exist"})

    def spawn_child(parent_name, body):
        calls.append(body)
        return "kid"

    clock = _clock(mgr, spawn=spawn_child)
    clock.scan()
    st = _start(run_dir, SLOT_WF, caps=CAPS)
    did = st["delegations"][0]["id"]
    clock.scan()
    assert calls == []
    rec = RunStore(str(run_dir), "own").load_state()["delegations"][did]
    assert rec["executor"] == "subagent"
    fallbacks = [e for e in runtime.journal(cwd=str(run_dir), scope="own")
                 if e["event"] == "fallback" and e.get("delegation") == did]
    assert fallbacks and "tier 'x' does not exist" in fallbacks[-1]["cause"]


def test_slot_route_reads_the_workflow_default(home):
    chart = _compile(SLOT_WF)
    node = next(n for n in chart.nodes.values() if n.label == "t")

    class _Run:
        pass

    r = _Run()
    r.chart = chart
    r.state = {"data": {"inputs": {}}}
    assert cflow2_exec.slot_route(r, node) == ({"model": "medium"}, None)


def test_an_included_task_keeps_its_workflows_slot(home, tmp_path):
    """A definition that includes a library's task gets that task's slot as
    ``<library>/<slot>``: the including file declares no ``routing_slots`` of
    its own, and the person's setting for the library's slot applies there
    too. (improv-worker-v2's round-report was the real case until
    claunch-1uvx5.6 moved the report to a quick-fork invoke and removed its
    ``report`` slot; the rule is kept on a library of the same shape.)"""
    lib = tmp_path / "lib.yaml"
    lib.write_text("cflow: 2\nname: lib\nrouting_slots:\n  report:\n"
                   "    label: report writer\n    model: true\n"
                   "    default: {model: medium}\nnodes:\n"
                   "  t: {prompt: x, returns: {ok: {path: str}}, executor: [session],"
                   " routing_slot: report}\n"
                   "procedures:\n  p:\n    body: [t]\nbody: [t]\n",
                   encoding="utf-8")
    chart = frontend.compile_text("cflow: 2\nname: pm-like\ninclude: [lib]\n"
                                  "body:\n  - call: p\n", source="pm-like.yaml",
                                  resolve_include=lambda n: lib if n == "lib" else None)
    node = next(n for n in chart.nodes.values() if n.label == "t")
    assert node.props["routing_slot_id"] == "lib/report"

    class _Run:
        pass

    r = _Run()
    r.chart = chart
    r.state = {"data": {"inputs": {}}}
    assert cflow2_exec.slot_route(r, node) == ({"model": "medium"}, None)


def test_an_included_task_naming_an_undeclared_slot_is_refused(tmp_path):
    lib = tmp_path / "lib.yaml"
    lib.write_text("cflow: 2\nname: lib\nnodes:\n"
                   "  t: {prompt: x, executor: [session], routing_slot: nope}\n"
                   "procedures:\n  p:\n    body: [t]\nbody: [t]\n",
                   encoding="utf-8")
    with pytest.raises(frontend.FrontendError, match="lib.yaml's routing_slots"):
        frontend.compile_text("cflow: 2\nname: m\ninclude: [lib]\nbody:\n  - call: p\n",
                              source="m.yaml",
                              resolve_include=lambda n: lib if n == "lib" else None)
