"""``claunch gate review-marker`` (claunch-mhydc).

``improv-worker-v2``'s ``self-merge-prepare`` opens with a guard written as
prose: read the issue's comments, and refuse to merge when the last
``REVIEWED: pass @ <tip>`` is missing or has been undone by a later
``REVIEW SKIPPED`` / ``CHANGES REQUESTED @``. In the round that filed the
issue the marker was already on the board, so the blocking branch never ran,
and no test could tell a guard that works from one that answers nothing.

The gate makes the same question a machine check, and the step runs it as its
``verify``. ``tests/test_worker_v2_self_merge.py`` measures the step (a
blocked report leaves the round unmerged); this module measures the judgement
itself, where a board can be handed over with no daemon and no repository:

* no marker at all -> 1 (blocked);
* a pass followed by a ``CHANGES REQUESTED @`` -> 1;
* a pass alone -> 0;
* and the shapes that must not be read as a pass: a skip, a marker quoted
  inside a change request, a pass whose tip does not cover ``--tip``.
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import review_marker as gate  # noqa: E402  (the tools/ entry, as a gate runs it)

PASS = "REVIEWED: pass @ b0c1d2e (s7091-rev, peer-review ask2-d474d665)"


# --------------------------------------------------------------------------- #
# the three measured cases
# --------------------------------------------------------------------------- #
def test_no_marker_is_blocked():
    code, why = gate.judge(["SELF-QUEUED: from x-1", "TRIED: did a thing"])
    assert code == gate.BLOCKED == 1
    assert "REVIEWED: pass" in why and "2 comment" in why, why


def test_a_change_request_after_the_pass_is_blocked():
    code, why = gate.judge([PASS, "CHANGES REQUESTED @ b0: 이름을 고쳐라"])
    assert code == gate.BLOCKED
    assert "CHANGES REQUESTED" in why, why


def test_a_pass_alone_is_ok():
    code, why = gate.judge([PASS])
    assert code == gate.PASS == 0
    assert "pass at b0c1d2e" in why, why


# --------------------------------------------------------------------------- #
# the shapes that must not read as a pass
# --------------------------------------------------------------------------- #
def test_a_skip_after_the_pass_is_blocked():
    code, why = gate.judge([PASS, "REVIEW SKIPPED: 리뷰어가 없다"])
    assert code == gate.BLOCKED
    assert "REVIEW SKIPPED" in why, why


def test_a_later_pass_clears_an_earlier_change_request():
    """The re-review path the workflow documents: only the last marker counts."""
    code, _ = gate.judge(["CHANGES REQUESTED @ b0: 고쳐라", "REVIEWED: pass @ b1a2c3d"])
    assert code == gate.PASS == 0


def test_a_change_request_that_quotes_a_later_pass_is_still_a_change_request():
    """A reviewer citing another marker must not be read as that marker."""
    text = "CHANGES REQUESTED @ b0: 이전 REVIEWED: pass @ b1a2c3d 는 무효다"
    assert gate.kind(text) == "changes"


# --------------------------------------------------------------------------- #
# the order inside one comment (claunch-mhydc.1)
# --------------------------------------------------------------------------- #
def test_a_pass_above_a_change_request_in_one_comment_is_blocked():
    """Two lines in one comment carry the same ruling as two comments.

    The gate read the *first* marker of each comment, so a reviewer stating a
    pass and withdrawing it in the same comment answered 0 while the same two
    lines as two comments answered 1 -- the board's answer turned on a
    formatting choice. Comment order plus line order is the order the reviewer
    wrote the rulings in.
    """
    one = (f"{PASS}\n"
           "CHANGES REQUESTED @ b0: 위 pass 는 무효로 한다 -- 이름을 고쳐라")
    assert gate.judge([one])[0] == gate.BLOCKED
    assert gate.judge(one.split("\n"))[0] == gate.BLOCKED


def test_a_change_request_above_a_pass_in_one_comment_is_ok():
    """The other direction: the reviewer amends their own change request."""
    one = ("CHANGES REQUESTED @ b0: 이름을 고쳐라\n"
           "REVIEWED: pass @ b0c1d2e")
    assert gate.judge([one])[0] == gate.PASS
    assert gate.judge(one.split("\n"))[0] == gate.PASS


def test_the_two_shapes_of_one_ruling_agree():
    """Whatever a board does with line breaks, the answer is the same."""
    lines = [PASS, "REVIEW SKIPPED: 리뷰어가 없다"]
    assert gate.judge(["\n".join(lines)])[0] == gate.judge(lines)[0] == gate.BLOCKED
    assert gate.judge(["\n\n".join(lines)])[0] == gate.BLOCKED


def test_the_tip_is_read_from_the_marker_that_decided():
    """A comment that names a tip above and again below must report the one
    the deciding marker carries, not the first ``@ <hex>`` in the text."""
    one = ("REVIEWED: pass @ aaaa111\n"
           "REVIEWED: pass @ bbbb222\n")
    code, why = gate.judge([one])
    assert code == gate.PASS
    at = gate.last_marker(one)[0]
    assert gate._tip_of(one, at) == "bbbb222"
    assert "bbbb222" in why, why


def test_markers_are_enumerated_in_text_order():
    """``markers()`` is the primitive the ordering rule rests on: it must
    report every marker with the offset of its line, in the order written."""
    text = ("CHANGES REQUESTED @ b0: 고쳐라\n"
            "REVIEWED: pass @ b0c1d2e\n"
            "- REVIEW SKIPPED: 리뷰어가 없다\n")
    got = gate.markers(text)
    assert [k for _, k in got] == ["changes", "pass", "skip"], got
    offsets = [off for off, _ in got]
    assert offsets == sorted(offsets), offsets
    assert text[offsets[1]:].startswith("REVIEWED: pass @ b0c1d2e")


def test_a_pass_marker_inside_a_change_request_line_does_not_pass():
    code, why = gate.judge(["CHANGES REQUESTED @ b0: REVIEWED: pass @ b1a2c3d 는 못 본다"])
    assert code == gate.BLOCKED, why


def test_a_marker_named_inside_a_sentence_is_not_a_marker():
    """A progress note that *mentions* the marker is not a review. Measured on
    claunch-mhydc itself: an unanchored pattern read "`REVIEWED: pass` 를
    파싱하는 코드가 0건" as a pass and answered 0 with no review on the board."""
    note = ("TRIED: grep 결과 `REVIEWED: pass` 를 파싱하는 코드가 src/ 에 0건이었다 "
            "(가드가 yaml 산문에만 있다)")
    assert gate.kind(note) is None
    assert gate.judge([note])[0] == gate.BLOCKED


def test_a_marker_may_be_indented_or_a_bullet():
    """The shapes a reviewer actually writes on a board."""
    assert gate.judge(["  REVIEWED: pass @ b0c1d2e"])[0] == gate.PASS
    assert gate.judge(["- REVIEWED: pass @ b0c1d2e"])[0] == gate.PASS
    assert gate.judge(["- CHANGES REQUESTED @ b0c1d2e: 고쳐라"])[0] == gate.BLOCKED


def test_a_marker_on_a_later_line_of_a_multi_line_comment_counts():
    """A reviewer's ruling is a line inside a longer comment; the boards here
    read ``REVIEWED: pass @ <tip>`` followed by the review body."""
    body = ("앞선 논의는 생략.\n\nREVIEWED: pass @ b0c1d2e\n\n동료 검수. 심사 범위는 이슈 하나.\n")
    code, why = gate.judge([body])
    assert code == gate.PASS, why
    assert gate._tip_of(body) == "b0c1d2e"


def test_a_tip_that_does_not_cover_the_named_commit_is_blocked():
    code, why = gate.judge([PASS], tip="b2", ancestor=lambda a, b: False)
    assert code == gate.BLOCKED
    assert "not an ancestor of b2" in why, why


def test_a_tip_that_covers_the_named_commit_passes():
    code, _ = gate.judge([PASS], tip="b2", ancestor=lambda a, b: a == "b0c1d2e" and b == "b2")
    assert code == gate.PASS


def test_an_unreadable_history_is_cannot_tell_not_blocked():
    """A history git could not walk is not evidence that the review is stale."""
    def boom(a, b):
        raise LookupError("git failed")
    code, why = gate.judge([PASS], tip="b2", ancestor=boom)
    assert code == gate.CANNOT_TELL == 2
    assert "could not tell" in why, why


# --------------------------------------------------------------------------- #
# comments arrive in two shapes
# --------------------------------------------------------------------------- #
def test_comment_rows_are_read_from_text_or_from_plain_strings():
    assert gate.judge([{"text": PASS}])[0] == gate.PASS
    assert gate.judge([PASS])[0] == gate.PASS


def test_comments_from_stdin_or_a_json_list(monkeypatch, capsys):
    assert gate.main(["--comments", json.dumps([PASS])]) == gate.PASS
    assert "reviewed" in capsys.readouterr().out

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(["only a note"])))
    assert gate.main(["--comments", "-"]) == gate.BLOCKED


def test_a_comment_list_that_is_not_json_is_cannot_tell(capsys):
    assert gate.main(["--comments", "not json"]) == gate.CANNOT_TELL
    assert "cannot tell" in capsys.readouterr().err


def test_no_issue_and_no_comments_is_cannot_tell(monkeypatch, capsys):
    """Nothing to read is not the same as an empty board: the gate must not
    answer ``blocked`` on a question it never asked."""
    monkeypatch.delenv(gate.CLAIM_ENV, raising=False)
    assert gate.main([]) == gate.CANNOT_TELL
    assert "no issue named" in capsys.readouterr().err


def test_the_issue_defaults_to_the_probe_environment(monkeypatch):
    monkeypatch.setenv(gate.CLAIM_ENV, json.dumps({"issue": "x-42", "how": "claimed"}))
    assert gate.claim_issue_from_env() == "x-42"
    monkeypatch.setenv(gate.CLAIM_ENV, "null")
    assert gate.claim_issue_from_env() == ""
    monkeypatch.setenv(gate.CLAIM_ENV, "broken")
    assert gate.claim_issue_from_env() == ""


# --------------------------------------------------------------------------- #
# the wiring the workflow depends on
# --------------------------------------------------------------------------- #
def test_the_gate_is_reachable_as_a_claunch_gate():
    from claude_launcher import cli_gate
    assert cli_gate.GATES["review-marker"] == "review_marker"


def test_the_step_runs_this_gate_as_its_verify():
    """The guard is only a guard if the step refuses an ok report without it."""
    from claude_launcher.cflow2 import layers
    chart = layers.load_file(layers.live_package_dir() / "improv-worker-v2.yaml")
    preps = [n for n in chart.walk()
             if n.label == "self-merge-prepare" and n.get("verify")]
    assert preps, "self-merge-prepare lost its review-marker verify"
    for n in preps:
        assert n.get("verify")["run"] == "claunch gate review-marker", n.get("verify")
