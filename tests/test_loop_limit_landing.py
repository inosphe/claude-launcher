"""The loop-limit card names the landing request it waits on (claunch-az237.16.1).

On the queued landing path the landing-watch loop's loop-limit card is the one
human signal (claunch-az237.16 DECISION A). It carries the owner of the landing
request and the request's position in that owner's queue, and an unknown
position stays unknown -- it is never folded to 0.
"""
from __future__ import annotations

from claude_launcher.daemon import flow_nudge, landing_wait


def test_text_names_owner_and_position():
    hint = {"owner": "s29", "position": 2, "total": 4}
    assert landing_wait.landing_text(hint) == \
        "landing owner s29 · queue position 2/4 (1 ahead)"


def test_text_first_in_line_is_zero_ahead():
    assert landing_wait.landing_text({"owner": "s29", "position": 1, "total": 1}) == \
        "landing owner s29 · queue position 1/1 (0 ahead)"


def test_unknown_position_is_not_zero():
    text = landing_wait.landing_text({"owner": "s29", "position": None, "total": None})
    assert text == "landing owner s29 · queue position unknown"
    assert " 0" not in text


def test_no_hint_no_text():
    assert landing_wait.landing_text(None) == ""


def test_no_route_no_hint():
    assert landing_wait.loop_limit_landing(None) is None


def test_failed_route_keeps_owner_and_unknown_position():
    hint = landing_wait.loop_limit_landing({"failure": "no queue", "owner": "s29"})
    assert hint["owner"] == "s29"
    assert hint["position"] is None and hint["total"] is None
    assert hint["state"] == "failed"


def test_unreadable_owner_run_keeps_owner(tmp_path):
    route = {"supported": True, "owner": "s29", "owner_cwd": str(tmp_path / "gone"),
             "owner_scope": "s29@main"}
    hint = landing_wait.loop_limit_landing(route)
    assert hint["owner"] == "s29"
    assert hint["position"] is None
    assert hint["state"] == "unavailable"


def test_position_from_owner_queue(monkeypatch, tmp_path):
    monkeypatch.setattr(landing_wait.RunStore, "load_state",
                        lambda self: {"run_id": "r", "status": "running"})
    monkeypatch.setattr(landing_wait.landing_receipts, "project",
                        lambda owner, route, now: {
                            "state": "queued", "owner": route["owner"],
                            "position": {"index": 3, "total": 5}})
    route = {"supported": True, "owner": "s29", "owner_cwd": str(tmp_path),
             "owner_scope": "s29@main"}
    hint = landing_wait.loop_limit_landing(route)
    assert hint == {"owner": "s29", "position": 3, "total": 5, "state": "queued"}


def _entry(answer):
    return {"gated": True, "cwd": "/x", "scope": "w@main", "run": "r",
            "answers": [answer]}


def test_gate_prompt_carries_landing_line():
    gates = flow_nudge.v2_gates(_entry({
        "kind": "loop_limit", "instance": "loop@1", "label": "landing-watch-loop",
        "count": 3, "max": 3, "landing": {"owner": "s29", "position": None, "total": None}}))
    assert gates[0]["prompt"] == \
        "loop reached its max (3/3) — landing owner s29 · queue position unknown"
    assert gates[0]["landing"]["owner"] == "s29"


def test_gate_prompt_without_landing_is_unchanged():
    gates = flow_nudge.v2_gates(_entry({
        "kind": "loop_limit", "instance": "loop@1", "count": 2, "max": 3}))
    assert gates[0]["prompt"] == "loop reached its max (2/3)"
    assert "landing" not in gates[0]
