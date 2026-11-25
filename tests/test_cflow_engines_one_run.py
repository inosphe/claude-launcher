"""One live main run per session across cflow v1 and v2 (claunch-9hq34).

s1059-a was created with a v1 ``improv-worker`` run, asked the v2
``flow_status`` first, was told "start one with flow_start", and ended up
with a v2 run beside the v1 one. Each engine's agent door now reads the other
engine's store: an idle status names the other run, and a start is refused
while the other engine holds a live main run of the same session.
"""

from __future__ import annotations

import json
import textwrap

import pytest

from claude_launcher import cflow_engines, mcp_server
from claude_launcher.cflow import engine as v1_engine
from claude_launcher.cflow2 import layers
from claude_launcher.cflow2 import store as store2

V1_DEF = textwrap.dedent("""
    name: linear
    steps:
      one:
        instructions: do one
        next: two
      two:
        instructions: do two
""")

V2_DEF = textwrap.dedent("""
    cflow: 2
    name: linear-v2
    description: demo
    nodes:
      first: {prompt: first}
    body: first
""")


@pytest.fixture
def project(tmp_path, monkeypatch):
    d = tmp_path / "proj"
    (d / ".claunch" / "workflows" / "v2").mkdir(parents=True)
    (d / ".claunch" / "workflows" / "linear.yaml").write_text(V1_DEF, encoding="utf-8")
    (d / ".claunch" / "workflows" / "v2" / "linear-v2.yaml").write_text(
        V2_DEF, encoding="utf-8")
    monkeypatch.chdir(d)
    monkeypatch.setenv("CLAUNCH_SESSION", "w1")
    return d


def _call(name, args=None):
    resp = mcp_server.SERVER.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": args or {}},
    })
    result = resp["result"]
    text = result["content"][0]["text"]
    if result["isError"]:
        return None, text
    return json.loads(text), None


def _v2_slot(project, session="w1"):
    return store2.RunStore(str(project), session)


# --------------------------------------------------------------------------- #
# a session holding a v1 run
# --------------------------------------------------------------------------- #
def test_flow_status_names_the_live_v1_run_instead_of_advising_flow_start(project):
    st, err = _call("start", {"workflow": "linear"})
    assert err is None, err
    st, err = _call("flow_status")
    assert err is None, err
    assert st["status"] == "idle"
    other = st["other_engine"]
    assert other["engine"] == "cflow v1"
    assert other["workflow"] == "linear" and other["step"] == "one"
    assert "status, report, next, select" in other["tools"]
    assert "flow_start" not in st["note"]
    assert "'linear'" in st["note"]


@pytest.mark.parametrize("force", [False, True])
def test_flow_start_is_refused_while_a_v1_run_is_live(project, force):
    _, err = _call("start", {"workflow": "linear"})
    assert err is None, err
    st, err = _call("flow_start", {"workflow": "linear-v2", "force": force})
    assert st is None
    assert "cflow v1 run of 'linear'" in err
    assert "claunch cflow abort" in err
    slot = _v2_slot(project)
    assert not slot.exists()
    # a refusal, not a failed start: the slot is not runless, the v1 run holds it
    assert not (slot.dir / "start-failure.json").exists()


def test_flow_start_is_refused_with_the_v1_name_too(project):
    """The very call s1059-a made: the v1 run's own name to flow_start."""
    _call("start", {"workflow": "linear"})
    _, err = _call("flow_start", {"workflow": "linear"})
    assert "cflow v1 run of 'linear'" in err


def test_an_ended_v1_run_does_not_block_a_v2_start(project):
    _call("start", {"workflow": "linear"})
    v1_engine.abort(by="user", cwd=str(project), scope="w1")
    st, err = _call("flow_status")
    assert err is None and "other_engine" not in st
    st, err = _call("flow_start", {"workflow": "linear-v2"})
    assert err is None, err


def test_another_sessions_v1_run_does_not_count(project):
    v1_engine.start("linear", cwd=str(project), scope="w2")
    st, err = _call("flow_status")
    assert err is None and "other_engine" not in st
    _, err = _call("flow_start", {"workflow": "linear-v2"})
    assert err is None, err


# --------------------------------------------------------------------------- #
# a session holding a v2 run
# --------------------------------------------------------------------------- #
def test_v1_status_names_the_live_v2_run(project):
    _, err = _call("flow_start", {"workflow": "linear-v2"})
    assert err is None, err
    st, err = _call("status")
    assert err is None, err
    assert st["status"] == "idle"
    other = st["other_engine"]
    assert other["engine"] == "cflow v2" and other["workflow"] == "linear-v2"
    assert "flow_status" in other["tools"]
    assert "linear-v2" in st["note"]


@pytest.mark.parametrize("force", [False, True])
def test_v1_start_is_refused_while_a_v2_run_is_live(project, force):
    _, err = _call("flow_start", {"workflow": "linear-v2"})
    assert err is None, err
    st, err = _call("start", {"workflow": "linear", "force": force})
    assert st is None
    assert "cflow v2 run of 'linear-v2'" in err
    assert "claunch cflow2 abort" in err
    assert v1_engine.current_run_id(cwd=str(project), scope="w1") is None


# --------------------------------------------------------------------------- #
# a session holding neither
# --------------------------------------------------------------------------- #
def test_with_no_run_both_statuses_keep_their_own_answer(project):
    st, err = _call("status")
    assert err is None and st["status"] == "idle" and "other_engine" not in st
    st, err = _call("flow_status")
    assert err is None and st["status"] == "idle" and "other_engine" not in st
    assert "start one with flow_start" in st["note"]


def test_with_no_run_either_engine_starts(project):
    _, err = _call("start", {"workflow": "linear"})
    assert err is None, err


def test_no_session_means_no_cross_check(project, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION")
    assert cflow_engines.v1_live(str(project), None) is None
    assert cflow_engines.v2_live(str(project), None) is None


def test_session_of_leaves_side_and_nested_scopes_out():
    assert cflow_engines.session_of("w1@main") == "w1"
    assert cflow_engines.session_of("w1") == "w1"
    assert cflow_engines.session_of("w1+side@main") is None
    assert cflow_engines.session_of("w1@main~c1") is None
    assert cflow_engines.session_of("") is None


# --------------------------------------------------------------------------- #
# the "no v2 definition" refusal of a v1 name
# --------------------------------------------------------------------------- #
def test_no_v2_definition_hints_at_the_v1_workflow_and_its_counterpart(project):
    from claude_launcher.cflow2 import frontend

    with pytest.raises(frontend.FrontendError) as exc:
        layers.load("linear", str(project))
    msg = str(exc.value)
    assert msg.startswith("no v2 definition named 'linear'")
    assert "'linear' is a cflow v1 workflow" in msg
    assert "its v2 counterpart is 'linear-v2'" in msg
    assert "cflow v1 'status' tool" in msg


def test_no_v2_definition_of_an_unknown_name_has_no_hint(project):
    from claude_launcher.cflow2 import frontend

    with pytest.raises(frontend.FrontendError) as exc:
        layers.load("nothing-here", str(project))
    assert "cflow v1 workflow" not in str(exc.value)
