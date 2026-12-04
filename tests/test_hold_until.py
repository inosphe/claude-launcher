"""``HOLD-UNTIL`` (claunch-wq4z6): the marker, its release and the settle gate.

A landing-order hold written as ``HOLD:`` prose was never lifted by anything
but a parent session's memory. ``HOLD-UNTIL`` names the prerequisite and the
held tip; a ``CLEARED: hold @ <tip>`` from the marker's author or from the
daemon's author identity releases it. These tests pin the parse, the release
rule (including who may write it) and the settle gate's two branches.
"""

from __future__ import annotations

import pytest

from claude_launcher import hold_until as hu
from claude_launcher.gates import settle_ready as sr

ME = "w1"
TIP = "c7ebf7ac"
MARK = f"HOLD-UNTIL: gds6-630f.1 merged @ {TIP} — 선행 착지 뒤 착지 요청"


def c(text, author=ME, at="2026-12-04T06:00:00Z"):
    return {"author": author, "text": text, "created_at": at}


def issue(status="in_progress", assignee=ME):
    return {"id": "a", "status": status, "created_by": ME, "assignee": assignee,
            "labels": [], "issue_type": "task"}


def gate(comments, me=ME):
    facts = {"session": me, "issues": [issue()], "comments": {"a": comments}, "prs": [],
             "pending_tests": [], "children": [], "kill_requests": [], "adopt_requests": [],
             "sessions": {"lead": {"status": "idle"}}, "reviewers": set(), "child_runs": {},
             "stack_live": False, "parent": "lead"}
    code, items, _ = sr.classify(facts)
    return code, items


# --- parse ------------------------------------------------------------------


def test_parses_prerequisite_tip_and_reason():
    assert hu.parse_hold_until(MARK) == {
        "prereq": "gds6-630f.1", "tip": TIP, "reason": "선행 착지 뒤 착지 요청"}


@pytest.mark.parametrize("sep", ["—", "–", "--", "-"])
def test_reason_separators(sep):
    got = hu.parse_hold_until(f"HOLD-UNTIL: x-1 merged @ abc123 {sep} why")
    assert got == {"prereq": "x-1", "tip": "abc123", "reason": "why"}


def test_reason_is_optional():
    assert hu.parse_hold_until("HOLD-UNTIL: x-1 merged @ abc123")["reason"] == ""


@pytest.mark.parametrize("text", [
    "HOLD: x-1 merged @ abc123",              # a plain hold
    "see HOLD-UNTIL: x-1 merged @ abc123",    # not at the head of the comment
    "HOLD-UNTIL: x-1 @ abc123",               # no 'merged'
    "HOLD-UNTIL: x-1 merged",                 # no tip
])
def test_not_a_marker(text):
    assert hu.parse_hold_until(text) is None


def test_hold_until_is_not_a_plain_hold_prefix():
    # the colon sits after UNTIL, so startswith("HOLD:") code is untouched
    assert not MARK.startswith("HOLD:")
    assert [h.kind for h in hu.holds([c(MARK), c("HOLD: judgment")])] == [hu.UNTIL, hu.PLAIN]


def test_merged_hash_reads_only_a_merged_close_reason():
    assert hu.merged_hash("merged c0f328ec3") == "c0f328ec3"
    assert hu.merged_hash("duplicate of x-2") == ""
    assert hu.merged_hash("c0f328ec3 master, tests") == ""
    assert hu.merged_hash(None) == ""


# --- release ------------------------------------------------------------------


def test_same_author_release_on_the_same_tip():
    comments = [c(MARK), c(f"CLEARED: hold @ {TIP} — done")]
    assert hu.unresolved(comments) == []


def test_other_tip_does_not_release():
    comments = [c(MARK), c("CLEARED: hold @ deadbeef — done")]
    assert [h.tip for h in hu.unresolved(comments)] == [TIP]


def test_release_before_the_marker_does_not_release():
    comments = [c(f"CLEARED: hold @ {TIP} — old"), c(MARK)]
    assert len(hu.unresolved(comments)) == 1


def test_another_session_cannot_release():
    comments = [c(MARK), c(f"CLEARED: hold @ {TIP} — x", author="intruder")]
    assert len(hu.unresolved(comments)) == 1


def test_daemon_author_releases_hold_until():
    comments = [c(MARK), c(hu.daemon_release_text(hu.holds([c(MARK)])[0], "abc1234"),
                           author=hu.DAEMON_AUTHOR)]
    assert hu.unresolved(comments) == []


def test_daemon_look_alike_body_from_a_session_does_not_release():
    forged = c(f"CLEARED: hold @ {TIP} — gds6-630f.1 merged abc1234 (daemon)", author="intruder")
    assert len(hu.unresolved([c(MARK), forged])) == 1


def test_daemon_author_does_not_release_a_plain_hold():
    comments = [c("HOLD: judgment call", author="lead"),
                c("CLEARED: hold @ abc — x", author=hu.DAEMON_AUTHOR)]
    assert len(hu.unresolved(comments)) == 1


def test_plain_hold_with_a_tip_needs_the_same_tip():
    comments = [c("HOLD @ abc123: wait", author="lead"),
                c("CLEARED: hold @ zzz — x", author="lead")]
    assert len(hu.unresolved(comments)) == 1
    comments.append(c("CLEARED: hold @ abc123 — x", author="lead"))
    assert hu.unresolved(comments) == []


# --- the settle gate ------------------------------------------------------------


def test_own_hold_until_wakes_until_confirm_requested():
    code, _ = gate([c(MARK)])
    assert code == sr.ACT
    code, _ = gate([c(MARK), c("HOLD CONFIRM REQUESTED: lead")])
    assert code == sr.WAITING


def test_another_sessions_hold_until_settles_the_issue():
    code, _ = gate([c(MARK, author="lead")])
    assert code == sr.SETTLED


def test_released_hold_until_no_longer_brakes():
    code, _ = gate([c(MARK, author="lead"),
                    c(f"CLEARED: hold @ {TIP} — x", author=hu.DAEMON_AUTHOR)])
    assert code == sr.ACT                    # the session has the issue to land again
    code, _ = gate([c(MARK), c(f"CLEARED: hold @ {TIP} — x", author=hu.DAEMON_AUTHOR)])
    assert code == sr.ACT


def test_plain_hold_behaviour_is_unchanged():
    assert gate([c("HOLD: judgment", author="lead")])[0] == sr.SETTLED
    assert gate([c("HOLD: frozen")])[0] == sr.ACT


def test_plain_hold_is_lifted_by_the_words_the_gate_reads():
    """The web list and the settle gate read one list of lifting words
    (``hu.LIFTED``): a ``HOLD RELEASED`` after a plain hold lifts it in both."""
    from claude_launcher.gates import settle_ready

    assert settle_ready._HOLD_LIFTED is hu.LIFTED
    for word in hu.LIFTED:
        comments = [{"author": "lead", "text": "HOLD: wait"},
                    {"author": "other", "text": f"{word}: ok"}]
        assert hu.unresolved(comments) == []
    still = [{"author": "lead", "text": "HOLD: wait"}, {"author": "x", "text": "note"}]
    assert len(hu.unresolved(still)) == 1
    # a lifting word before the hold does not lift it
    early = [{"author": "x", "text": "UNHOLD"}, {"author": "lead", "text": "HOLD: wait"}]
    assert len(hu.unresolved(early)) == 1
    # HOLD-UNTIL keeps its own rule: those words do not release it
    until = [{"author": "w", "text": "HOLD-UNTIL: p-1 merged @ abc"},
             {"author": "x", "text": "HOLD RELEASED: ok"}]
    assert len(hu.unresolved(until)) == 1


def test_gate_and_list_read_a_release_by_another_session_the_same_way():
    """``leader_hold`` ignores who wrote the lifting line and so does the list."""
    from claude_launcher.gates import settle_ready

    for word in hu.LIFTED:
        comments = [{"author": "lead", "text": "HOLD: wait"},
                    {"author": "someone-else", "text": f"{word}: done"}]
        assert settle_ready.leader_hold(comments, "worker") is False
        assert hu.unresolved(comments) == []
    open_ = [{"author": "lead", "text": "HOLD: wait"}]
    assert settle_ready.leader_hold(open_, "worker") is True
    assert len(hu.unresolved(open_)) == 1


def test_lifting_words_do_not_release_hold_until_in_the_gate_either():
    from claude_launcher.gates import settle_ready

    comments = [{"author": "lead", "text": "HOLD-UNTIL: p-1 merged @ abc"},
                {"author": "lead", "text": "HOLD RELEASED: ok"}]
    assert settle_ready.leader_hold(comments, "worker") is True
    comments.append({"author": "lead", "text": "CLEARED: hold @ abc — done"})
    assert settle_ready.leader_hold(comments, "worker") is False
