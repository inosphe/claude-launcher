"""``settle_ready`` as a gate command -- run from the checkout, not from PATH.

The check lives in :mod:`claude_launcher.gates.settle_ready`, where every
repository reaches it through ``claunch gate settle-ready``. This file is how
this repository's own gates (and ``claunch gate`` itself when it runs inside a
claude-launcher checkout) reach the copy in the tree being checked rather than
the installed one -- the rule ``tests/test_gates_run_this_checkout.py`` holds
every gate under ``tools/`` to. Same flags and exit codes: 0 settled, 1 waiting on
another live session, 2 could not tell, 3 nobody or a person's gate, 4 this
session has something to do.
"""

from __future__ import annotations

import sys
from pathlib import Path

# A gate runs the tree it is checking. This checkout's ``src`` goes in front of
# every installed copy, so the import below resolves HERE.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claude_launcher.gates import settle_ready as _impl  # noqa: E402

# The module's names, private ones included, so a caller that loads this file
# (tests/test_gate_settle_ready.py) reads the same functions and constants.
globals().update(
    {k: v for k, v in vars(_impl).items() if not (k.startswith("__") and k.endswith("__"))}
)
__doc__ = _impl.__doc__

if __name__ == "__main__":
    raise SystemExit(_impl.main())
