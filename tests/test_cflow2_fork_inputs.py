"""Harness-gated fork inputs on the session creation boundary."""

import pytest

from claude_launcher import harnesses
from claude_launcher.cflow2.frontend import compile_text, FrontendError
from claude_launcher.daemon import cflow2_web, onboard


@pytest.fixture
def chart():
    return compile_text("""cflow: 2
name: fork-input
inputs:
  bookkeeping_fork: {type: bool, default: false, precheck: fork}
nodes: {work: {prompt: work}}
body: work
""")


@pytest.mark.parametrize("harness,supported", [
    ("claude", True), ("codex", True), ("pi", False), ("custom", False), ("", False),
])
def test_creation_checks_final_harness_even_when_body_claims_another(
        chart, tmp_path, monkeypatch, harness, supported):
    monkeypatch.setattr(cflow2_web, "choose", lambda *a, **kw: ("fork-input", chart))
    body = {"workflow": "fork-input", "workflow_version": 2,
            "harness": "claude", "cflow_inputs": {"bookkeeping_fork": True}}
    kw = {"mesh_mgr": None, "session_name": "kid", "cwd": str(tmp_path),
          "harness": harness, "parent": "parent", "parent_cwd": str(tmp_path)}
    if supported:
        assert onboard.preflight(body, **kw).cflow_inputs["bookkeeping_fork"] is True
    else:
        with pytest.raises(onboard.OnboardError, match="does not support conversation fork"):
            onboard.preflight(body, **kw)
    # The same preflight serves root creation, and omission keeps inline mode.
    kw["parent"] = ""
    body.pop("cflow_inputs")
    assert onboard.preflight(body, **kw).cflow_inputs["bookkeeping_fork"] is False


@pytest.mark.parametrize("harness", ["claude", "codex", "pi", "custom"])
def test_live_validation_and_start_agree(chart, harness):
    good = cflow2_web.inputs_check(chart, {}, harness=harness)
    assert good["ok"] and good["values"]["bookkeeping_fork"] is False
    enabled = cflow2_web.inputs_check(chart, {"bookkeeping_fork": True}, harness=harness)
    assert enabled["ok"] is harnesses.supports_conversation_fork(harness)
    if not enabled["ok"]:
        assert set(enabled["errors"]) == {"bookkeeping_fork"}


def test_harness_report_exposes_transport_without_requiring_a_conversation():
    for name, expected in [("claude", True), ("codex", True), ("pi", False)]:
        assert harnesses.get(name).to_dict()["conversation_fork"] is expected


def test_fork_precheck_requires_a_checkbox():
    with pytest.raises(FrontendError, match="precheck fork requires type bool"):
        compile_text("cflow: 2\nname: bad\ninputs: {x: {type: string, precheck: fork}}\n"
                     "nodes: {w: {prompt: w}}\nbody: w\n")
