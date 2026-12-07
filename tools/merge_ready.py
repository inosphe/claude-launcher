"""``merge_ready`` as a gate command -- run from the checkout, not from PATH.

The measurement lives in :mod:`claude_launcher.gates.merge_ready`
(claunch-ll42g). This file is how a claude-launcher checkout reaches the copy
in the tree being checked rather than an installed one -- the rule
``tests/test_gates_run_this_checkout.py`` holds every gate under ``tools/`` to,
and the reason ``claunch gate merge-ready`` runs this script inside a checkout
(``cli_gate.TREE_GATES``, claunch-kst3n): a branch that changes the gate is
measured by its own change. Same flags and exit codes as the module documents:
0 ready, 1 re-measure, 2 cannot tell, 3 rebase, 4 dirty checkout, 5 landed.

The verdict reads this repository's test tiers, gate files and receipts and
loads ``tools/sweep.py`` and ``tools/changed_tests.py`` by path, so it has no
meaning outside a checkout; ``claunch gate merge-ready`` answers 2 there.
"""

from __future__ import annotations

import sys
from pathlib import Path

# A gate runs the tree it is checking. This checkout's ``src`` goes in front of
# every installed copy, so the import below resolves HERE.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claude_launcher.gates import merge_ready as _impl  # noqa: E402

# The module's names, private ones included, so a caller that loads this file
# (tools/preview_land.py, tests) reads the same functions and constants.
globals().update(
    {k: v for k, v in vars(_impl).items() if not (k.startswith("__") and k.endswith("__"))}
)

if __name__ == "__main__":
    raise SystemExit(_impl.main())
