#!/usr/bin/env python3
"""Read one lost ``pending_tests`` row and say whether a person skipped it.

A person can skip a deferred run while it is on the queue. The run then ends
with a skip verdict in its receipt, and the row can still be ``lost`` -- the
process is gone and the 60 s watch saw no done file. ``pending-collect-run``
must not relaunch that run and ``pending-hold`` must not ask the person about
it again: the decision is already theirs (claunch-az237.35).

**The row's receipt is the evidence.** ``pending_verdict.judge`` reads the
done file and the receipt; a person's skip is the verdict ``skip`` whose
``why`` is exactly ``a person skipped the run``. The ``skip`` verdict also
covers ``ran: false`` without a human skip -- a run that did not measure is
not a decision -- so the ``why`` must match too. When the row has a readable
receipt, its verdict decides even if the reason quotes the sentence.

The reason token is the **second signal**, read only when there is no
receipt to read (an old row the collector agent moved by hand):

    skip — 테스트 스킵하고 진행하자 (user web; pending_verdict: a person skipped the run)

Only the value of ``pending_verdict:`` is compared, and the comparison is
exact; several tokens: the last one is the row's current verdict.

    python tools/pending_lost.py --reason "<row reason>" \
        --done <done file> --receipt <receipt path> --tip <tip> \
        --measure <preview|targeted> --target-tip <target tip>

Prints one JSON line and always exits 0 (feed it to ``do: run`` with
``allow_exit: [0]``): ``false`` is an answer -- the caller leaves the row for
the agent -- and a crash here would stop the round boundary.

    person_skip   true only when the receipt (or, without one, the exact
                  reason token) says a person skipped the run
    verdict       the value it read: the receipt's ``why`` or the token value
                  (null when there is neither)

The field is ``person_skip``, not a ``decision`` word: no step reads a
``*.decision`` by hand-written guard -- an ask's answer is routed by its
``cases`` (claunch-yq80p.11) -- and this predicate is not an ask's answer.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, Optional, Tuple

import pending_verdict as pv

#: The exact ``why`` a person's skip gets. One sentence, two readers: the
#: collector copies it into a row's reason and this tool compares it -- the
#: copy here is the single constant (tests/test_pending_lost.py pins the pair).
PERSON_SKIP = pv.PERSON_SKIP_WHY

#: The token the collector appends to a row's reason before the verdict.
TOKEN = "pending_verdict:"


def verdict_of(reason: Optional[str], *, done: str = "", receipt: str = "",
               tip: str = "", measure: str = "", target_tip: str = "",
               cwd: str = "") -> Tuple[bool, Optional[str]]:
    """Return ``(person_skip, verdict)`` for one lost row.

    The receipt decides when one can be read; otherwise the row's reason is
    the fallback. ``person_skip`` is true only for a person's skip, so every
    other reading leaves the row for the caller (relaunch or ask a person).
    """
    reading = _receipt_reading(done=done, receipt=receipt, tip=tip,
                               measure=measure, target_tip=target_tip, cwd=cwd)
    if reading is not None:
        verdict, why = reading
        return verdict == "skip" and why == PERSON_SKIP, why
    return _token_of(reason)


def _receipt_reading(*, done: str, receipt: str, tip: str, measure: str,
                     target_tip: str, cwd: str) -> Optional[Tuple[Any, Any]]:
    """``(verdict, why)`` from the row's receipt, or None when it cannot read one."""
    if not done and not receipt:
        return None
    try:
        result = pv.judge(branch="", done=done or "", receipt=receipt or "",
                          tip=tip or "", cwd=cwd or os.getcwd(),
                          measure=measure or "", target_tip=target_tip or "")
    except Exception:
        # A classifier crash must not stop the round boundary; the token
        # fallback answers, and an undecided row keeps its safe direction.
        return None
    path = result.get("receipt") or ""
    if not path or not _readable(path):
        return None
    return result.get("verdict"), result.get("why")


def _readable(path: str) -> bool:
    """A receipt path is only evidence when the file parses as JSON."""
    try:
        with open(path, encoding="utf-8") as handle:
            json.load(handle)
    except (OSError, ValueError):
        return False
    return True


def _token_of(reason: Optional[str]) -> Tuple[bool, Optional[str]]:
    """The fallback: the exact ``pending_verdict:`` value in the row's reason."""
    text = reason if isinstance(reason, str) else ""
    at = text.rfind(TOKEN)
    if at < 0:
        return False, None
    value = text[at + len(TOKEN):].strip()
    # The verdict is the rest of the parenthetical group, or up to the next
    # `;` when another field follows. Strip the group's closing paren.
    value = value.split(";", 1)[0].strip()
    if value.endswith(")"):
        value = value[:-1].rstrip()
    if not value:
        return False, None
    return value == PERSON_SKIP, value


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--reason", default="", help="the pending_tests row's reason")
    parser.add_argument("--done", default="", help="the row's done file")
    parser.add_argument("--receipt", default="", help="the row's receipt path")
    parser.add_argument("--tip", default="", help="the row's tip (commit SHA)")
    parser.add_argument("--measure", default="",
                        help="preview | targeted (the row's measure; empty = old row)")
    parser.add_argument("--target-tip", default="",
                        help="the target tip a preview merged onto")
    parser.add_argument("--cwd", default="", help="repository to read the tip from")
    args = parser.parse_args(argv)
    person_skip, verdict = verdict_of(
        args.reason, done=args.done, receipt=args.receipt, tip=args.tip,
        measure=args.measure, target_tip=args.target_tip, cwd=args.cwd)
    print(json.dumps({"person_skip": person_skip, "verdict": verdict},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
