#!/usr/bin/env python3
"""Judge one finished ``pending_tests`` entry from its done file and receipt.

The round boundary's ``pending-collect`` node used to be a single agent task:
every round with a deferred targeted run stopped at the boundary until a
person (the agent) read the receipt and moved the queue row by hand. In the
observed round (s6451-cx, 2026-12-01) the row was ``finished`` at 08:58:55 and
the next node started at 09:24:02 -- 25 minutes in which the engine blocked
nothing and the session was busy with mesh messages (claunch-vrlus).

The green path needs no judgement: read the receipt ``tools/changed_tests.py``
wrote, compare its tree with the row's tip, and say whether the run had new
failures. That is what this command prints, as one JSON line, so a ``do: run``
step can bind it into ``data`` and a ``do: set`` can move the row. Everything
else -- red, a skip, a stale tree, a receipt that cannot be read -- is left to
the agent task, which keeps doing what it always did.

    python tools/pending_verdict.py --branch b --done D --receipt R --tip SHA

Prints one line of JSON and always exits 0 (feed it to ``do: run`` with
``allow_exit: [0]``): a judgement of ``unknown`` is a verdict -- the caller's
fallback branch handles it -- and a crash here would kill the round before the
agent's branch could stand.

Fields of the line:

    branch           the queue key the judgement belongs to (echoed; a round
                     can hold more than one finished row)
    verdict          green | red | skip | stale | unknown
    code             the done file's exit code, when readable
    tree             the receipt's tree
    tip_tree         the tree of the row's tip (``git rev-parse <tip>^{tree}``)
    tip_match        true/false, or null when either side is unknown
    receipt          the receipt path as given
    done             the done path as given
    new_failed       number of new failures, when the receipt says
    passed, failed   counts, when the receipt says
    ran              the receipt's ``ran``, when present
    human_verdict    the receipt's ``human_verdict.verdict``, when present
    why              one short sentence -- why this verdict, not another

Verdict rules, in order (first match wins):

    no done, no receipt            unknown   the run left nothing to read
    receipt unreadable/not JSON    unknown   the fallback reads it by hand
    ran is false, or human skip    skip      a person skipped; not a measurement
    tip tree differs               stale     measured another tree (relaunch)
    tip tree unknown               unknown   cannot compare -- the agent decides
    new failures                   red
    no new failures                green

**measure** (claunch-dkoie) names which measurement the row is:

    targeted   the receipt is ``tools/changed_tests.py``'s for the row's tip;
               the tip-tree rule above answers "is this the same tree".
    preview    the receipt is what ``tools/preview_land.py`` filed for the
               *landing tree* after merging the row's tip onto the target.
               Its tree is a merge result, so the tip-tree rule would call
               every preview stale. Freshness is answered instead by
               ``receipt.base == --target-tip`` (the tip the entry calculation
               measured): a moved target makes the preview stale.

With no ``--receipt`` the receipt is found from the run's own evidence: a
preview's log carries ``landing tree: <tree>`` and the changed_tests receipt
is filed under that tree; a targeted run's tree is the row's tip tree. The
lookup reads ``tools/changed_tests.py``'s receipt directory, so it stays
outside the repository like the receipts themselves.

The failure count is read in the order the receipts actually write it:
``new_failures`` when the receipt has it, else this run's ``failures``
list minus ``preexisting`` (what a sampling receipt writes), else
``counts.failed``.

The command does not touch the run, the queue or the repository: it reads two
files and one git object.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional

#: The `why` a person's skip gets, and the exact `pending_verdict:` value
#: tools/pending_lost.py compares a lost row's reason against. One sentence,
#: two readers: reword it here and queued rows stop being recognised as a
#: person's skip (they stay undecided and reach the hold card). The copy in
#: pending_lost.py is pinned to this constant by tests/test_pending_lost.py.
PERSON_SKIP_WHY = "a person skipped the run"

_EMPTY = ("", "none", "null", "-")


def _text(value: Optional[str]) -> str:
    """A value the engine printed for an absent item field is not a path."""
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() in _EMPTY else text


def _read_done(path: str) -> Optional[int]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return int(handle.read().strip() or "")
    except (OSError, ValueError):
        return None


def _read_receipt(path: str) -> tuple[Optional[dict], str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            data = json.load(handle)
    except OSError:
        return None, "receipt not readable"
    except ValueError:
        return None, "receipt is not JSON"
    if not isinstance(data, dict):
        return None, "receipt is not an object"
    return data, ""


def _tip_tree(tip: str, cwd: str) -> Optional[str]:
    if not tip:
        return None
    try:
        out = subprocess.run(
            ["git", "-C", cwd, "rev-parse", f"{tip}^{{tree}}"],
            capture_output=True, text=True, timeout=20, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def _preview_ref_tree(branch: str, cwd: str) -> str:
    """The landing tree the branch's preview ref stands for, or ``""``.

    A deferred preview's done file is the runner's (``window-defer/<grant>.done``),
    which has no launch log beside it, and a green preview that wrote its ref
    prints no ``landing tree:`` line. The ref ``preview_land.py`` leaves names
    the tree it measured; the verdict still compares the receipt's base with the
    target the row recorded, so a ref left by an older measurement reads stale.
    """
    if not branch:
        return ""
    return _tip_tree(f"refs/claunch/preview/{branch}", cwd) or ""


def _count(value: Any) -> Optional[int]:
    return value if isinstance(value, int) else None


_LANDING_TREE = re.compile(r"landing tree:\s*([0-9a-f]{7,40})")


def _log_for(done: str) -> str:
    """The launch log that sits beside the done file (``x.exit`` -> ``x.log``)."""
    if not done:
        return ""
    if done.endswith(".exit"):
        return done[: -len(".exit")] + ".log"
    return done + ".log"


def _landing_tree(log: str) -> str:
    """The last ``landing tree: <hash>`` a preview run printed, or ``""``.

    A rerun in the same log leaves more than one line; the last one is the
    tree the run finished on.
    """
    try:
        text = Path(log).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    found = _LANDING_TREE.findall(text)
    return found[-1] if found else ""


def _find_receipt(repo: str, tree: str) -> str:
    """The newest changed_tests receipt filed for ``tree``, or ``""``.

    ``tools/changed_tests.py`` keeps receipts outside the repository, so this
    reads its directory rather than the worktree. Importing it is lazy: the
    common path (a receipt path already on the row) never pays for it.
    """
    if not tree:
        return ""
    try:
        tools_dir = str(Path(__file__).resolve().parent)
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        import changed_tests  # noqa: PLC0415 - lazy by design

        directory = changed_tests.receipts_dir(Path(repo))
    except Exception:  # noqa: BLE001 - a missing tool is "cannot tell", not a crash
        return ""
    best, best_at = "", ""
    try:
        candidates = list(directory.glob(f"{tree}-*.json"))
    except OSError:
        return ""
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("tree") != tree:
            continue
        at = str(data.get("finished_at") or "")
        if not best or at > best_at:
            best, best_at = str(path), at
    return best


def judge(*, branch: str, done: str, receipt: str, tip: str, cwd: str,
          measure: str = "", target_tip: str = "") -> Dict[str, Any]:
    measure = _text(measure)
    result: Dict[str, Any] = {
        "branch": branch, "verdict": "unknown", "code": None, "tree": None,
        "tip_tree": None, "tip_match": None, "receipt": receipt, "done": done,
        "new_failed": None, "passed": None, "failed": None, "ran": None,
        "human_verdict": None, "measure": measure or None, "why": "",
    }
    done_path, receipt_path = _text(done), _text(receipt)
    if done_path:
        result["code"] = _read_done(done_path)

    # No receipt on the row: find the run's own. A preview's log names the
    # landing tree it measured; a targeted run measured the tip tree.
    if not receipt_path and done_path:
        if measure == "preview":
            tree = (_landing_tree(_log_for(done_path))
                    or _preview_ref_tree(branch, cwd))
            receipt_path = _find_receipt(cwd, tree)
        elif measure in ("", "targeted"):
            receipt_path = _find_receipt(cwd, _tip_tree(_text(tip), cwd) or "")
        if receipt_path:
            result["receipt"] = receipt_path
    data: Optional[dict] = None
    if not receipt_path:
        result["why"] = "no receipt on the entry (and none found for the run)"
        return result
    data, problem = _read_receipt(receipt_path)
    if data is None:
        result["why"] = problem
        return result

    tree = data.get("tree")
    result["tree"] = tree if isinstance(tree, str) and tree else None
    counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
    result["passed"] = _count(counts.get("passed"))
    result["failed"] = _count(counts.get("failed"))
    result["ran"] = data.get("ran")
    human = data.get("human_verdict")
    if isinstance(human, dict):
        result["human_verdict"] = human.get("verdict")

    if data.get("ran") is False or result["human_verdict"] == "skip":
        result["verdict"] = "skip"
        result["why"] = (PERSON_SKIP_WHY if result["human_verdict"] == "skip"
                         else "the receipt says the run did not measure")
        return result

    if measure == "preview":
        # A preview's tree is a merge result, so comparing it with the tip
        # tree would call every preview stale. The target it merged onto is
        # the freshness axis: if the target moved since the entry calculation,
        # the measurement no longer describes what will land.
        base = data.get("base") if isinstance(data.get("base"), str) else ""
        wanted = _text(target_tip)
        if not result["tree"]:
            result["why"] = "the receipt records no tree"
            return result
        if not base:
            result["why"] = "the preview receipt records no base"
            return result
        if not wanted:
            result["why"] = "the row carries no target_tip"
            return result
        if base != wanted:
            result["verdict"] = "stale"
            result["why"] = ("the target moved since the preview "
                             f"(receipt base {base[:12]}, row target {wanted[:12]})")
            return result
    else:
        result["tip_tree"] = _tip_tree(_text(tip), cwd)
        if result["tree"] and result["tip_tree"]:
            result["tip_match"] = result["tree"] == result["tip_tree"]
        if result["tip_match"] is False:
            result["verdict"] = "stale"
            result["why"] = "the receipt measured a different tree than the row's tip"
            return result
        if result["tip_match"] is None:
            result["why"] = ("the receipt records no tree" if not result["tree"]
                             else "the row's tip tree cannot be read")
            return result

    failures = data.get("new_failures")
    if isinstance(failures, list):
        result["new_failed"] = len(failures)
    elif isinstance(data.get("failures"), list):
        # A sampling receipt carries no ``new_failures`` and no
        # ``counts.failed`` at all: the run's failures are the ``failures``
        # list, and ``preexisting`` names the ones the base run failed too
        # (claunch-vrlus found this on a real receipt -- every receipt read
        # unknown, so the green path would never have stood).
        pre = data.get("preexisting")
        pre = set(pre) if isinstance(pre, list) else set()
        result["new_failed"] = len([f for f in data["failures"] if f not in pre])
    elif result["ran"] is True or "new_failures" in data:
        result["new_failed"] = 0 if result["ran"] is True else None
    if result["new_failed"] is None:
        total = result["failed"]
        if total is None:
            result["why"] = "the receipt counts no failures and no new failures"
            return result
        result["new_failed"] = total
    if result["new_failed"]:
        result["verdict"] = "red"
        result["why"] = f"{result['new_failed']} new failure(s)"
        return result
    result["verdict"] = "green"
    result["why"] = "no new failures"
    return result


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--branch", default="", help="the pending_tests queue key")
    parser.add_argument("--done", default="", help="the done file the launch wrote")
    parser.add_argument("--receipt", default="", help="the changed_tests receipt path")
    parser.add_argument("--tip", default="", help="the row's tip (commit SHA)")
    parser.add_argument("--cwd", default="", help="repository to read the tip from")
    parser.add_argument("--measure", default="",
                        help="preview | targeted (the row's measure; empty = old row)")
    parser.add_argument("--target-tip", default="",
                        help="the target tip a preview merged onto (preview freshness)")
    args = parser.parse_args(argv)
    try:
        verdict = judge(branch=args.branch, done=args.done, receipt=args.receipt,
                        tip=args.tip, cwd=args.cwd or os.getcwd(),
                        measure=args.measure, target_tip=args.target_tip)
    except Exception as exc:  # never kill the round: unknown is a verdict
        verdict = {"branch": args.branch, "verdict": "unknown", "why":
                   f"judge failed: {type(exc).__name__}: {str(exc)[:120]}"}
    print(json.dumps(verdict, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
