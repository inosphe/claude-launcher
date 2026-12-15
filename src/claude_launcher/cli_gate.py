"""``claunch gate <name>``: a workflow's gate check, reachable from any repository.

A packaged workflow is the same file in every repository, so the command a
probe or a verify names has to exist in every repository. ``python
tools/<x>.py`` exists only in a claude-launcher checkout: elsewhere python
exits 2 on the missing file, and 2 is also the gate's own "could not tell", so
the run waits out three undecided probes and then asks a person
(claunch-eyajw, claunch-bxxji).

Which copy runs (claunch-kst3n):

* A gate whose verdict runs the *tree's own code, tests or receipts*
  (:data:`TREE_GATES`) runs inside a claude-launcher checkout -- a git
  toplevel holding ``src/claude_launcher`` and ``tools/<module>.py`` -- as
  that checkout's script, under this interpreter. A branch that changes the
  check is measured by its own change, not by whichever copy was installed.
* Every other gate, and every gate outside a checkout, runs the installed
  package's module (:mod:`claude_launcher.gates`). Those gates read git refs,
  the daemon, the board or a process's done-file -- state that an installed
  copy reads from the working directory exactly as the tree's copy would. Their
  arguments come from the workflow *definition*, which is read from the package
  (the copy the daemon started with); a branch cut before a new probe flag
  landed would otherwise run its old ``tools/`` script against the new
  definition and exit 2 on ``unrecognized arguments``, which the probe reads as
  "cannot tell" (claunch-kst3n: ``targeted-done --current``).

Arguments after the name pass through unchanged, and so does the exit code.
"""

from __future__ import annotations

import argparse
import importlib
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

#: ``claunch gate`` name -> module under :mod:`claude_launcher.gates`, which is
#: also the file name under a checkout's ``tools/``.
#:
#: Where each one runs (:data:`TREE_GATES` or the installed package), and why --
#: the question is whether the verdict executes the tree's own code, tests or
#: receipts, or only reads state that is the same from any copy:
#:
#: * landed-check     installed: git refs and commits of the cwd repository.
#: * landing-target   installed: daemon session slots and the tree record.
#: * plan-waiting     installed: the daemon's plan state for a session.
#: * review-marker    installed: board comments of an issue.
#: * regression-targets installed: the delayed-sweep queue's failed jobs.
#: * session-idle     installed: a session's process state.
#: * targeted-done    installed: a done-file and the pid beside it.
#: * abandoned-pr     installed: git refs against the closed PRs of the remote.
#: * merge-ready      tree: runs this repository's test tiers, gate files and
#:                    receipts (CHECKOUT_ONLY: the module is packaged, but it
#:                    loads tools/sweep.py and tools/changed_tests.py by path,
#:                    so it runs only through a checkout's tools/ entry point).
GATES = {
    "landed-check": "landed_check",
    # Is there a session that would take this worker's landing request?
    # Asked before the request is filed, so a round with nobody to route to
    # goes to a person instead of spending its wait (claunch-od1mx.1).
    "landing-target": "landing_target",
    # Does this session's plan still wait on the user? Polled by
    # improv-worker-v2's one start wait (plan-wait, after coding-plan or
    # plan-seed and before the coding-approval gate and work), so the run
    # stops for the plan panel's decisions before it reaches the gate
    # (claunch-rzepk, claunch-r3j1o.2), and by its settle closure waits.
    # 0 clear, 1 still waiting, 2 cannot tell, 3 this round's plan has not
    # been opened yet (the run's own session opens it, claunch-cmiw7).
    "plan-waiting": "plan_waiting",
    # Has this branch been through a review that still stands? Asked by
    # improv-worker-v2's self-merge-prepare as its own verify, so a round
    # whose issue carries no `REVIEWED: pass @ <tip>` -- or whose last marker
    # is a `CHANGES REQUESTED` / `REVIEW SKIPPED` -- cannot report the step
    # ok and merge itself (claunch-mhydc). 0 the last marker is a pass,
    # 1 it is not, 2 could not tell.
    "review-marker": "review_marker",
    # Which failed delayed-sweep jobs are improv-leader-v2's
    # handle-regression targets? Read by its standby choice and by the step's
    # target list, so a job that failed more than 7 days ago (by its created
    # time) stops being a target (claunch-cqaij), and a red receipt whose
    # failing shards all ran on a borrowed pool worker is `borrowed`, while an
    # incomplete receipt without a human verdict is `inconclusive`
    # (claunch-r0z6w.1.1.2). 0 some, 3 inconclusive only, 1 none, 2 cannot tell.
    "regression-targets": "regression_targets",
    # Has the run's session been idle for --for seconds (or exited)? Polled
    # by gds-job-v2's one wait, the only thing that ends that task-less run
    # besides its deadline (claunch-fvbz0). 0 idle long enough, 1 not yet,
    # 2 cannot tell.
    "session-idle": "session_idle",
    # Is this session's settle done, waiting, or does it need someone?
    # Polled every 60 s by improv-worker-v2's settle wait (settle-probe), so
    # a wait on which nothing changed spends no session turn (claunch-qau1c).
    # 0 settled, 1 waiting on another live session, 2 cannot tell, 3 nobody
    # or a person's gate (end question), 4 this session has something to do.
    "settle-ready": "settle_ready",
    # Where does a targeted run a round left running stand? The watch probe
    # of improv-worker-v2's pending_tests queue (a header-bar
    # defer, claunch-uucld, claunch-az237.8.3). 0 finished (done-file written), 1 not yet / no change,
    # 2 cannot tell, 3 lost (no done-file, no live process).
    "targeted-done": "targeted_done",
    # Does this branch carry commits of a pull request that was closed
    # unmerged? Polled by improv-worker-v2 right before land, so a round on
    # thrown-away work does not reach the landing queue (claunch-az237.13).
    # 0 a verdict (first stdout line `verdict: land|skip|confirm`), 2 cannot
    # tell. `--record-head` prints the HEAD a work starts from.
    "abandoned-pr": "abandoned_pr",
    # Is this branch aligned with its integration target? improv-worker-v2's
    # merge-measure probe (claunch-1uvx5.5). 0 ready, 1 re-measure, 2 cannot
    # tell, 3 rebase, 5 landed (--landed-exit), 6 retired. Checkout-only: see
    # CHECKOUT_ONLY.
    "merge-ready": "merge_ready",
}

#: Gates that run only through a claude-launcher checkout's ``tools/`` script.
#: The module is packaged (``gates/merge_ready.py`` holds the verdict,
#: claunch-ll42g), and ``tools/merge_ready.py`` is the entry point that runs
#: it from the checkout's own ``src``. It measures this repository's own
#: landing preconditions (its test tiers, its gate files, its receipts, and
#: ``tools/sweep.py`` / ``tools/changed_tests.py`` loaded by path) and has no
#: meaning elsewhere. Outside a checkout the
#: dispatcher answers 2, "cannot tell", with the reason -- never a verdict:
#: a workflow's probe on it then falls back to its agent step, which measures
#: the repository by its own means (claunch-1uvx5.5).
CHECKOUT_ONLY = frozenset({"merge_ready"})

#: Gates that run the checkout's ``tools/`` script when ``cwd`` is in a
#: claude-launcher checkout: the ones whose verdict is made *by the tree's own
#: code* (see the table above GATES). Everything else in :data:`GATES` runs the
#: installed package, in a checkout and outside one alike. A gate joins this set
#: only with that reason; being a git-reading gate is not one.
TREE_GATES = CHECKOUT_ONLY


def script_in_tree(module: str, root: Path) -> Optional[Path]:
    """``tools/<module>.py`` of ``root`` when ``root`` has the shape of a
    claude-launcher tree (``src/claude_launcher`` and that script), else None.

    The half of :func:`checkout_script` that does not ask git. A test that
    holds a workflow *definition* to "the gate reaches this tree" asks this
    one: the definition is the same whether the tree it sits in was checked
    out or exported (``git archive``, a review's materialised tree), and the
    git half would answer for the directory instead of for the definition
    (claunch-wzqwe)."""
    script = root / "tools" / f"{module}.py"
    if (root / "src" / "claude_launcher" / "__init__.py").is_file() and script.is_file():
        return script
    return None


def checkout_script(module: str, cwd: Optional[str] = None) -> Optional[Path]:
    """``tools/<module>.py`` of the claude-launcher checkout ``cwd`` is in, or
    None when ``cwd`` is not in one (or git cannot say)."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )
    except OSError:
        return None
    top = proc.stdout.strip()
    if proc.returncode != 0 or not top:
        return None
    return script_in_tree(module, Path(top))


def run_gate(name: str, args: List[str], cwd: Optional[str] = None) -> int:
    module = GATES[name]
    script = checkout_script(module, cwd) if module in TREE_GATES else None
    if script is not None:
        return subprocess.run([sys.executable, str(script), *args], cwd=cwd).returncode
    if module in CHECKOUT_ONLY:
        print(f"cannot tell: `claunch gate {name}` runs tools/{module}.py of a "
              "claude-launcher checkout, and this directory is not in one; "
              "measure this repository by its own means", file=sys.stderr)
        print("exit: 2")
        return 2
    impl = importlib.import_module(f"claude_launcher.gates.{module}")
    return int(impl.main(args) or 0)


def _cmd_gate(args: argparse.Namespace) -> int:
    rest = list(args.gate_args or [])
    if rest[:1] == ["--"]:
        rest = rest[1:]
    return run_gate(args.gate_name, rest)


def register(sub) -> None:
    p = sub.add_parser(
        "gate",
        help="run a workflow gate check (exit code is the verdict) in any repository",
        description=(
            "Run a packaged gate check with the arguments that follow its name. "
            "The installed package's copy runs, except merge-ready, whose verdict "
            "is made by the tree's own tests and receipts: inside a "
            "claude-launcher checkout the checkout's tools/merge_ready.py runs. "
            "Gates: "
            + ", ".join(sorted(GATES))
        ),
    )
    p.add_argument("gate_name", choices=sorted(GATES), metavar="gate")
    p.add_argument("gate_args", nargs=argparse.REMAINDER,
                   help="passed to the gate unchanged")
    p.set_defaults(func=_cmd_gate)
