"""The retrospection workflow improv-retrospection-v2 (claunch-1uvx5.8): the
engine collects the period's journals and Retrospection records by probe,
the agent analyses the table, a leader (else a person) approves, and only the
approved findings become self-improve issues."""
from __future__ import annotations

from pathlib import Path

import yaml

import claude_launcher
from claude_launcher.cflow2 import layers


RETRO_WF = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-retrospection-v2.yaml"


def test_the_retrospection_workflow_compiles_and_collects_by_probe_before_any_agent_turn(tmp_path):
    chart = layers.load("improv-retrospection-v2", str(tmp_path))
    assert chart is not None
    doc = yaml.safe_load(RETRO_WF.read_text(encoding="utf-8"))
    assert set(doc["inputs"]) == {"since", "until", "workflow", "workspace", "max_round_minutes"}
    seq = doc["body"]["seq"][0]["try"]["seq"]
    collect = seq[0]
    assert collect["id"] == "collect" and collect["bind"] == "collected"
    probe = collect["wait"]["probe"]
    assert probe.startswith("claunch retrospection collect") and "--out auto" in probe
    for name in doc["inputs"]:
        assert f"$CFLOW_IN_{name.upper()}" in probe
    loop = seq[1]["loop"]["do"]["seq"]
    assert loop[0] == "analyze"
    gate = loop[1]
    assert gate["call"] == "ask-user" and gate["bind"] == "approval"
    assert [g["role"] for g in gate["with"]["from"]] == ["leader", "leader", "leader"]
    assert set(gate["cases"]) == {"register", "revise", "drop"}
    # issues are filed only on the gate's register answer
    assert gate["cases"]["register"]["seq"][0] == "file-issues"
    assert seq[2] == "report" and doc["nodes"]["report"]["verify"].startswith("claunch report check")
    analyze = doc["nodes"]["analyze"]
    assert "${data.collected.output}" in analyze["prompt"]
    assert "findings" in analyze["returns"]["ok"]
    shape = doc["fragments"]["finding-shape"]
    for key in ("`id`", "`node`", "`finding`", "`evidence`", "`change`", "`effect`", "`risk`", "`priority`"):
        assert key in shape
    assert "--labels self-improve" in doc["nodes"]["file-issues"]["prompt"]


def _drive(tmp_path, monkeypatch, code):
    import json
    from claude_launcher.cflow2 import runtime
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    chart = layers.load("improv-retrospection-v2", str(tmp_path))
    kw = {"cwd": str(tmp_path), "scope": "r"}
    seen = []

    def runner(probe, cwd, *a, **k):
        seen.append(str(probe))
        return code, "wrote /x/retrospection-R.md (+ .json): runs 3"
    runtime.start(chart, caps={}, now=1.0, **kw)
    st = runtime.wait_tick(1.0, probe_runner=runner, **kw)
    tasks = [t["label"].rsplit("/", 1)[-1] for t in st.get("tasks") or []]
    return tasks, seen, json.dumps(st.get("tasks") or [], ensure_ascii=False)


def test_the_collection_reaches_the_analysis_as_its_summary_line(tmp_path, monkeypatch):
    tasks, seen, text = _drive(tmp_path, monkeypatch, 0)
    assert tasks == ["analyze"] and "retrospection collect" in seen[0]
    assert "wrote /x/retrospection-R.md" in text


def test_a_collection_that_cannot_tell_ends_in_the_failure_report(tmp_path, monkeypatch):
    tasks, _, _ = _drive(tmp_path, monkeypatch, 2)
    assert tasks == ["collect-failed"]
