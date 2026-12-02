#!/usr/bin/env python3
"""Read one lost ``pending_tests`` row's reason and say whether a person skipped it.

A person can skip a deferred run while it is on the queue. The run then ends
with a skip verdict in its receipt, and the row can still be ``lost`` -- the
process is gone and the 60 s watch saw no done file. ``pending-collect-run``
must not relaunch that run and ``pending-hold`` must not ask the person about
it again: the decision is already theirs (claunch-az237.35).

The decision is recorded in the row's ``reason`` as the receipt verdict:

    skip — 테스트 스킵하고 진행하자 (user web; pending_verdict: a person skipped the run)

Only the **value of `pending_verdict:`** is compared, and the comparison is
exact. A sentence that merely quotes "a person skipped the run" elsewhere in
the reason is not a decision, and a substring match would fold those rows
anyway. Several tokens: the last one is the row's current verdict (later
writers append).

    python tools/pending_lost.py --reason "<the row's reason>"

Prints one JSON line and always exits 0 (feed it to ``do: run`` with
``allow_exit: [0]``): ``false`` is an answer -- the caller leaves the row for
the agent -- and a crash here would stop the round boundary.

    person_skip   true only when the value is exactly a person's skip
    verdict       the `pending_verdict:` value it read (null when there is none)

The field is ``person_skip``, not a ``decision`` word: no step reads a
``*.decision`` by hand-written guard -- an ask's answer is routed by its
``cases`` (claunch-yq80p.11) -- and this predicate is not an ask's answer.
"""

from __future__ import annotations

import argparse
import json
from typing import Optional, Tuple

#: The exact `pending_verdict:` value tools/pending_verdict.py writes when the
#: receipt says a person skipped the run.
PERSON_SKIP = "a person skipped the run"

#: The token the collector appends to a row's reason before the verdict.
TOKEN = "pending_verdict:"


def verdict_of(reason: Optional[str]) -> Tuple[bool, Optional[str]]:
    """Return ``(person_skip, verdict)`` read from a queue row's ``reason``.

    ``person_skip`` is true only when the last ``pending_verdict:`` value
    equals :data:`PERSON_SKIP` exactly; everything else is false so the caller
    keeps the row (relaunch or ask a person).
    """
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
    args = parser.parse_args(argv)
    person_skip, verdict = verdict_of(args.reason)
    print(json.dumps({"person_skip": person_skip, "verdict": verdict},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
