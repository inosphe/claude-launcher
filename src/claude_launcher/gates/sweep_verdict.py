"""One reading of a sweep receipt's verdict (claunch-r0z6w.1.1.2).

``tools/sweep.py`` (``is_green``) and ``gates/regression_targets.py`` both
read sweep receipts. The rules live here once so the two cannot drift. This
module uses only the standard library: ``tools/sweep.py`` loads it by path
from its checkout so a sweep run in a snapshot judges with that tree's copy.

The verdict is a function of the receipt's shape, not of the host that ran
it. Being borrowed does not decide the verdict by itself -- a borrowed run
that is green is green.

* ``green`` -- the receipt's own fold says the tree is clean: not dirty,
  ``exit_code == 0`` and every failure is a platform known failure counted in
  ``known_failures.excluded``.
* ``skipped`` -- a person's ``human_verdict`` of ``skip`` made the receipt
  green (unless the tree was dirty). The field stays so a reader can tell a
  measured green from a skipped one.
* ``borrowed`` -- the receipt is red, no person judged it, and every shard
  that failed (``exit_code != 0``) ran on a borrowed pool worker
  (``shards[].window.source == "borrowed"``). The top-level ``window`` is the
  last shard's and is not used to decide this. A borrowed failure is not a
  target the leader files a fix issue over.
* ``inconclusive`` -- the receipt is red for another reason and is
  ``incomplete``: some shards never ran and no person gave a verdict, so the
  tree was not fully measured. It is not a target either; the leader
  re-measures instead.
* ``target`` -- the receipt is red and none of the above: a real failure.
  A person's ``reject`` lands here whatever the shards say.

The executive order is borrowed -> inconclusive -> target. A receipt that is
``incomplete`` and whose failing shard ran borrowed is ``borrowed``, not
``inconclusive``: the failure it has is the borrowed kind.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

#: The receipt field a person's window verdict is written under. Kept in step
#: with ``tools/sweep.py`` (``HUMAN_VERDICT``) and ``test_window.ENDING_VERDICTS``
#: by the tests in ``tests/test_gate_regression_targets.py``.
HUMAN_VERDICT = "human_verdict"
ENDING_VERDICTS = ("skip", "reject")

BORROWED = "borrowed"
INCONCLUSIVE = "inconclusive"
TARGET = "target"
GREEN = "green"
SKIPPED = "skipped"


def human_verdict(receipt: Dict[str, Any]) -> Optional[str]:
    """``"skip"``, ``"reject"`` or None: what a person said about this run."""
    record = receipt.get(HUMAN_VERDICT) if isinstance(receipt, dict) else None
    if isinstance(record, dict) and record.get("verdict") in ENDING_VERDICTS:
        return record["verdict"]
    return None


def _known_excluded(receipt: Dict[str, Any]) -> int:
    known = receipt.get("known_failures") if isinstance(receipt, dict) else None
    if not isinstance(known, dict):
        return 0
    try:
        return max(0, int(known.get("excluded") or 0))
    except (TypeError, ValueError):
        return 0


def _green(receipt: Dict[str, Any]) -> Any:
    """The receipt's green fold, identical to ``tools/sweep.py``'s ``is_green``."""
    verdict = human_verdict(receipt)
    if verdict is not None:
        return verdict == "skip" and not receipt.get("dirty")
    counts = receipt.get("counts") or {}
    try:
        bad = int(counts.get("failed") or 0) + int(counts.get("error") or 0)
    except (TypeError, ValueError):
        return False
    return (
        not receipt.get("dirty")
        and receipt.get("exit_code") == 0
        and bad == _known_excluded(receipt)
    )


def _failed_shards(receipt: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Each shard that failed and the window source it ran under.

    A receipt without a ``shards`` list is a single run: its own ``window`` is
    the one its failure ran under.
    """
    shards = receipt.get("shards")
    if isinstance(shards, list) and shards:
        failed = []
        for position, shard in enumerate(shards):
            if not isinstance(shard, dict) or shard.get("exit_code") == 0:
                continue
            window = shard.get("window") if isinstance(shard.get("window"), dict) else {}
            failed.append({
                "index": shard.get("index", position),
                "exit_code": shard.get("exit_code"),
                "window_source": window.get("source"),
            })
        return failed
    if receipt.get("exit_code") != 0:
        window = receipt.get("window") if isinstance(receipt.get("window"), dict) else {}
        return [{"index": None, "exit_code": receipt.get("exit_code"),
                 "window_source": window.get("source")}]
    return []


def judge(receipt: Dict[str, Any]) -> Dict[str, Any]:
    """The receipt's verdict: ``{"green", "kind", "basis"}``.

    ``green`` is the fold ``tools/sweep.py`` uses (a bool, or None when the
    receipt is not a JSON object); ``kind`` is one of :data:`GREEN`,
    :data:`SKIPPED`, :data:`BORROWED`, :data:`INCONCLUSIVE`, :data:`TARGET`;
    ``basis`` carries what the verdict was read from.
    """
    if not isinstance(receipt, dict):
        return {"green": None, "kind": TARGET,
                "basis": {"reason": "receipt is not a JSON object"}}
    verdict = human_verdict(receipt)
    dirty = bool(receipt.get("dirty"))
    counts = receipt.get("counts") or {}
    try:
        bad = int(counts.get("failed") or 0) + int(counts.get("error") or 0)
    except (TypeError, ValueError):
        bad = None
    incomplete = receipt.get("incomplete")
    incomplete = incomplete if isinstance(incomplete, list) and incomplete else None
    failed_shards = _failed_shards(receipt)
    basis: Dict[str, Any] = {
        "human_verdict": verdict,
        "dirty": dirty,
        "exit_code": receipt.get("exit_code"),
        "failed": bad,
        "known_excluded": _known_excluded(receipt),
        "incomplete": incomplete,
        "failed_shards": failed_shards,
    }
    green = bool(_green(receipt))
    if green:
        return {"green": True, "kind": SKIPPED if verdict == "skip" else GREEN,
                "basis": basis}
    if verdict is not None:
        return {"green": False, "kind": TARGET, "basis": basis}
    if failed_shards and all(s["window_source"] == "borrowed" for s in failed_shards):
        return {"green": False, "kind": BORROWED, "basis": basis}
    if incomplete:
        return {"green": False, "kind": INCONCLUSIVE, "basis": basis}
    return {"green": False, "kind": TARGET, "basis": basis}
