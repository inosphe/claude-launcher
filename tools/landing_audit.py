"""``landing_audit`` from the checkout -- a thin entry point, not a gate.

The check lives in :mod:`claude_launcher.landing_audit`. This file runs the copy
in the tree it stands in, not an installed one: it puts this checkout's ``src``
in front of every installed copy before importing, the same way every ``tools/``
script does (``tests/test_gates_run_this_checkout.py`` holds the gates to it,
and this file follows the same shape so a checkout's report is about that
checkout).

Report only: the exit code is always 0. What the audit could not measure is in
the report's ``cannot_tell``, never in the exit code.
"""

from __future__ import annotations

import sys
from pathlib import Path

# This checkout's ``src`` goes in front of every installed copy, so the import
# below resolves HERE.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claude_launcher import landing_audit as _impl  # noqa: E402

# The module's names, private ones included, so a caller that loads this file
# (tests/test_landing_audit.py) reads the same functions and constants.
globals().update(
    {k: v for k, v in vars(_impl).items() if not (k.startswith("__") and k.endswith("__"))}
)
__doc__ = _impl.__doc__

if __name__ == "__main__":
    raise SystemExit(_impl.main())
