"""tools/pending_lost.py -- is a lost pending_tests row a person's skip?

A person's skip can leave the row ``lost`` (the process is gone, the receipt
says skip). The round boundary must then move the row to ``skipped`` instead
of relaunching it or asking the person again (claunch-az237.35). The decision
is read from the row's ``reason`` at the ``pending_verdict:`` token, and the
comparison is exact: a reason that merely quotes the sentence is not a
decision (parent s7435, th-39550b m-2aa89ac3).

Both directions are fixed here: the s7484-a reason is a person skip; every
other value, an empty reason and a missing token leave the row undecided.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))

import pending_lost as pl  # noqa: E402

#: The reason recorded on s7484-a's queue row (run 20261202-033023-684ec4).
S7484A = ("skip — 테스트 스킵하고 진행하자 "
          "(user web; pending_verdict: a person skipped the run)")


def test_the_s7484a_reason_is_a_person_skip():
    person_skip, verdict = pl.verdict_of(S7484A)
    assert person_skip is True
    assert verdict == "a person skipped the run"


def test_another_pending_verdict_is_undecided():
    """A machine lost -- the receipt did not measure -- is not a decision."""
    reason = ("lost (targeted-done; pending_verdict: the receipt says the run did "
              "not measure)")
    person_skip, verdict = pl.verdict_of(reason)
    assert person_skip is False
    assert verdict == "the receipt says the run did not measure"


def test_a_reason_inside_the_verdict_is_not_confused():
    """The real ``no receipt`` verdict contains parentheses; it is not a skip."""
    reason = ("lost (user web; pending_verdict: no receipt on the entry (and none "
              "found for the run))")
    person_skip, verdict = pl.verdict_of(reason)
    assert person_skip is False
    assert verdict == "no receipt on the entry (and none found for the run)"


def test_a_near_match_is_undecided():
    """The comparison is exact -- a longer sentence is not the decision."""
    reason = "lost (pending_verdict: a person skipped the run later)"
    assert pl.verdict_of(reason)[0] is False


def test_the_last_token_is_the_current_verdict():
    """Later writers append; a quoted earlier verdict must not win."""
    reason = ("note: pending_verdict: a person skipped the run was recorded early; "
              "pending_verdict: the receipt says the run did not measure")
    person_skip, verdict = pl.verdict_of(reason)
    assert person_skip is False
    assert verdict == "the receipt says the run did not measure"


def test_an_empty_reason_is_undecided():
    assert pl.verdict_of("") == (False, None)
    assert pl.verdict_of(None) == (False, None)


def test_a_reason_without_the_token_is_undecided():
    assert pl.verdict_of("lost x3") == (False, None)


def test_the_cli_prints_one_json_line(capsys):
    assert pl.main(["--reason", S7484A]) == 0
    out = capsys.readouterr().out.strip()
    assert json.loads(out) == {"person_skip": True,
                               "verdict": "a person skipped the run"}


def _receipt(tmp_path, **data):
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_a_skip_receipt_settles_the_row_without_a_reason_token(tmp_path):
    """(a) The receipt is the evidence: ``human_verdict: skip`` with no done
    file and no pid is a person's decision, and the reason carries no token."""
    receipt = _receipt(tmp_path, ran=False,
                       human_verdict={"verdict": "skip", "by": "user"})
    person_skip, verdict = pl.verdict_of(
        "lost (the process is gone)", done=str(tmp_path / "missing.exit"),
        receipt=receipt, tip="abc123")
    assert person_skip is True
    assert verdict == "a person skipped the run"


def test_a_receipt_that_did_not_measure_is_not_a_decision(tmp_path):
    """(b) ``ran: false`` alone is a machine lost, not a person's decision --
    and the receipt wins over a reason that quotes the skip sentence."""
    receipt = _receipt(tmp_path, ran=False)
    person_skip, verdict = pl.verdict_of(S7484A, receipt=receipt)
    assert person_skip is False
    assert verdict == "the receipt says the run did not measure"


def test_no_receipt_and_no_token_is_undecided(tmp_path):
    """(c) Nothing to read: the row is left for the agent."""
    assert pl.verdict_of("lost (the process is gone)") == (False, None)
    assert pl.verdict_of("lost (the process is gone)",
                         done=str(tmp_path / "missing.exit")) == (False, None)


def test_an_unreadable_receipt_falls_back_to_the_token(tmp_path):
    """The reason token is the second signal, read only without a receipt."""
    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")
    assert pl.verdict_of(S7484A, receipt=str(path))[0] is True


def test_the_sentence_is_the_one_pending_verdict_writes():
    """The mirror: the collector copies ``pending_verdict``'s ``why`` into the
    row's reason, and this tool compares that text. A rewording on either side
    must fail here -- the failure direction is safe (the row stays undecided
    and reaches the hold card), but it would be silent."""
    import pending_verdict as pv

    assert pl.PERSON_SKIP == pv.PERSON_SKIP_WHY


def test_the_cli_with_no_reason_is_undecided(capsys):
    assert pl.main([]) == 0
    out = capsys.readouterr().out.strip()
    assert json.loads(out) == {"person_skip": False, "verdict": None}
