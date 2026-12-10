"""The session reminder leaves standby tasks out the way the re-nudge does
(claunch-trh9f.5.1), and the standing event waits of the milestone
workflows are declared standby."""

from pathlib import Path

import pytest

from claude_launcher.cflow2 import frontend
from claude_launcher.daemon import cflow2_clock, cflow_clock

V2 = Path(__file__).resolve().parents[1] / "src" / "claude_launcher" / "workflows" / "v2"


def _payload(*tasks, choices=()):
    return {"tasks": list(tasks), "choices": list(choices), "delegations": []}


def test_reminder_skips_a_run_whose_only_wait_is_standby():
    payload = _payload({"instance": "coordinate@3", "standby": True})
    assert cflow_clock._waits_on_driver(payload) is False
    # the predicate the re-nudge uses agrees
    assert cflow2_clock._waits_on_driver(payload, standby=False) is False


def test_reminder_still_counts_an_ordinary_task_next_to_a_standby_one():
    payload = _payload({"instance": "coordinate@3", "standby": True},
                       {"instance": "report@4"})
    assert cflow_clock._waits_on_driver(payload) is True


def test_reminder_still_counts_an_agent_choice():
    payload = _payload({"instance": "coordinate@3", "standby": True},
                       choices=[{"instance": "pick@5", "chooser": "agent"}])
    assert cflow_clock._waits_on_driver(payload) is True


@pytest.mark.parametrize("workflow,task", [
    ("milestone-host-v2", "woke"),
    ("milestone-scheduler-v2", "woke"),
    ("milestone-scheduler-v2", "land-woke"),
    ("milestone-request-v2", "answered"),
    ("milestone-verify-v2", "await-check"),
    ("improv-coordinator-v2", "coordinate"),
])
def test_standing_event_waits_are_standby(workflow, task):
    import yaml

    raw = yaml.safe_load((V2 / f"{workflow}.yaml").read_text(encoding="utf-8"))
    assert raw["nodes"][task].get("standby") is True
    frontend.compile_file(V2 / f"{workflow}.yaml")
