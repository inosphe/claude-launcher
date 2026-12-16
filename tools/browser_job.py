"""Judge the browser harnesses of a branch by green rate over repeats.

No landing run executes the browser harnesses (``tests/web/*_browser.cjs``,
pytest marker ``browser``) any more (claunch-ry8in). On this machine one run
of them flips between green and red without any change -- the 15 s
``waitForFunction`` budget, cause unknown -- so a single run deciding a
landing gate let a flake block a merge, or let a red be waved through as
"flaky". ``changed_tests`` therefore leaves them out of every run and writes
``browser: {run: false, reason: "separate job", required: ...}`` into its
receipt; ``required`` is true when the change reaches the harnesses
(``test_tiers.promotes_tail``). This tool is that separate job.

What it does
------------
1. Takes a base and a tip commit (default: ``merge-base(master, HEAD)`` and
   ``HEAD``) and checks each out as a detached worktree under
   ``$CLAUNCH_SCRATCH``. Committed content only: uncommitted changes in this
   checkout are not measured, and the job says so.
2. Finds a ``NODE_PATH`` under which ``require.resolve('playwright')``
   succeeds -- the gate ``test_browser_harness`` opens with. Without one every
   harness skips, and the job answers "cannot tell" instead of a green.
3. Runs ``tests/test_web_topology.py::test_browser_harness`` (every harness
   in ``BROWSER_CHECKS``, nothing else) ``--repeats`` times on each side, with
   ``CLAUNCH_HARNESS_TIMEOUT_MS`` raised to ``--timeout-ms`` (default 120000;
   the harnesses read it through ``tests/web/harness_timeout.cjs``).
4. Counts, per harness, how many runs passed on each side and judges it with
   the fixed rule below. The rule takes no thresholds as arguments: receipts
   judged by different thresholds could not be compared (user decision D3).
5. Writes a receipt under ``<receipts>/browser/`` and prints a table. The
   receipt is keyed by the tip's TREE (``tree-<tree>.json``); the tip and base
   commits are recorded inside (claunch-ry8in.3). Receipts from before that
   change, keyed ``<base12>-<tip12>.json``, are still read, never written.

The rule (per harness, N = repeats)
-----------------------------------
* ``regression`` -- base passed at least ``F = ceil(2N/3)`` times and the tip
  passed at least ``F`` fewer times than the base. At N = 3 (F = 2): 3->1,
  3->0 and 2->0 are regressions, 3->2 is not (user decision B,
  claunch-ry8in.2). Exit 1: this blocks the landing request.
* ``pass`` -- both sides passed all N times.
* ``regression`` also -- a harness the base does not have yet (``base:
  null``) that passed 0 times at the tip: no base noise to blame (D6).
* ``unstable`` -- everything else, including a new harness that passed 1 or 2
  of N times. Recorded, not a failure: a flaky harness or a partial
  failure is the harness owner's to chase, and the user chose that it does
  not block a landing. The T2 sweep no longer runs the harnesses
  (claunch-x221m), so this job is the one run that judges them.
* ``cannot_tell`` -- a run on either side skipped the harness or did not
  report it. Exit 2 when any harness is here: the job did not measure.

Two qualifiers, both recorded in the receipt
--------------------------------------------
* **Budgets.** A base without ``tests/web/harness_timeout.cjs`` spells 15000
  as a literal, so ``--timeout-ms`` reaches only the tip and the two sides
  wait under different budgets (``budgets_ms``, ``comparable: false``). That
  is every base older than claunch-ry8in. A ``regression`` there is still a
  base green at the shorter budget; ``unstable``/``pass`` say little. Cite
  ``tip_all_green`` ("tip at 120000 ms: N/M green") and name the mismatch.
* **``--tip-only``** runs the tip alone (no base, half the cost) and reports
  ``tip_only`` per harness with its green count. No regression verdict.
* **``--only <harness>``** (repeatable) judges a subset: a development check.
  The receipt is filed apart (``-subset``); the landing check runs them all.

Quarantine (claunch-s2vtp)
--------------------------
``tests/web/browser_quarantine.json`` lists harnesses taken out of the landing
judgement, each with its investigation issue and evidence. The job reads the
list from BOTH commits and leaves out only a harness that both list
(``quarantine_excluded``). A harness the tip adds to the list is still judged
and recorded as ``quarantine_added``: a branch that breaks a harness cannot
quarantine it in the same change and land past the regression. One the tip
takes off the list is judged as usual (``quarantine_removed``). Leaving
harnesses out runs the rest as explicit node ids; the receipt's ``only`` stays
empty, so it is still the landing receipt.

``--quarantine`` runs the tip's quarantined harnesses alone, tip-only, and
files ``tree-<tree>-quarantine.json``. That receipt is never the landing one.

Exit codes: ``0`` no regression (pass / unstable only), ``1`` at least one
regression, ``2`` the job could not tell (no playwright, a side failed to run,
a harness skipped).

Who runs it
-----------
Nobody before landing (claunch-rq1x6; user decisions in th-19b1e5: the job
must not hold up a workflow, no base run, no repeat, no retry, no unbounded
wait). ``tools/merge_ready.py`` reads no browser receipt and its exit 6 is
retired. The delayed sweep queue (``claude_launcher.delayed_sweep.run_one``)
runs ``--post-landing`` on each landed master tip after the sweep's verdict:

* the tip alone, every harness once, ``CLAUNCH_HARNESS_RETRIES=0``, the
  harnesses' short wait budget (``--timeout-ms`` defaults to 15000 here), the
  whole run under ``--budget-s`` (default 3600). A run stopped at the budget
  keeps the harnesses that finished (``pytest -v`` lines); the rest are
  ``missing``.
* the tip's own quarantine list is left out.
* a harness that failed by a wait timeout only is skipped by the gate
  (junit ``browser_outcome`` ``timeout_skipped``, operator decision
  2026-11-30: on this machine a timeout says nothing about the code, cause
  unknown). It is ``skipped`` in the receipt and listed in
  ``timeout_skipped``: not a measurement, never a candidate, never counted
  toward ``persistent``. An assertion or any other failure is a failure.
* compared per harness with its last measurement (passed/failed) in the
  post-landing receipts on ancestors of the tip: a harness that passed there
  and fails now is a candidate. Each candidate is
  rerun alone, ``--confirm-repeats`` (3) times on the tip it last passed on
  and as many on this tip, each in its own detached worktree, all reruns
  under ``--confirm-budget-s`` (600, never past what ``--budget-s`` left).
  All passing there and all failing here is ``regressed`` (exit 1); anything
  else -- a rerun passed, the budget ran out, that tip could not be checked
  out -- is ``unstable``: in the receipt only, exit 0 (claunch-1u6u6.2). No earlier
  measurement at all: ``baseline``. Nothing measured:
  ``cannot_tell`` (exit 2).
  A harness that failed without a confirmed regression in at least 3 of
  its last 5 measured post-landing runs (this one included) is
  ``persistent`` (exit 0, claunch-1u6u6.4). It is reported once, until the
  count drops below 3 and rises again; ``regressed`` takes precedence.
* receipt ``<receipts>/browser/post-<tip>.json``; the queue notifies the
  leader of ``regressed`` and ``persistent``. No fix issue is opened for it while a harness's
  verdict changes from run to run (claunch-kyyyf; re-enabling: claunch-ayxtq).

The base/tip repeat mode above stays as a development check a person runs by
hand; no gate reads its receipt any more.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claude_launcher import test_tiers, test_window  # noqa: E402


def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).resolve().parent / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


changed_tests = _load("changed_tests")
sweep = changed_tests.sweep

#: The pytest node every harness is a parameter of. A node id, not ``-k``:
#: ``-k browser_harness`` also picks the two static checks whose names contain
#: the same letters, which are not harnesses and do not flake.
HARNESS_NODE = "tests/test_web_topology.py::test_browser_harness"
DEFAULT_REPEATS = 3
#: Measured by s7073-b on this machine: at 120 s both base and tip of the
#: case that started this issue went green; at 15 s most answers were noise.
#: The base/tip repeat mode a person runs by hand keeps it.
DEFAULT_TIMEOUT_MS = 120000
#: ``--post-landing``'s budget: the harnesses' own default. A harness that
#: times out there is skipped, not re-measured at a longer budget (operator
#: decision 2026-11-30: the same tree passed in 4 s and timed out at 30 s,
#: in Chromium and Firefox alike, cause unknown).
POST_DEFAULT_TIMEOUT_MS = 15000
TIMEOUT_ENV = "CLAUNCH_HARNESS_TIMEOUT_MS"
#: The gate's in-run re-run count (tests/test_web_topology.py retry_limit).
#: This job repeats every harness and judges the green rate, so a re-run
#: inside one repetition would count a timed-out attempt as green; it is off.
RETRIES_ENV = "CLAUNCH_HARNESS_RETRIES"
DEFAULT_TARGET = "master"

REGRESSION = "regression"
PASS = "pass"
UNSTABLE = "unstable"
CANNOT_TELL = "cannot_tell"
#: ``--tip-only``: the tip's green count with no base to judge against.
TIP_ONLY = "tip_only"

#: The module the harnesses read their budget through. A base without it
#: spells 15000 as a literal, so ``--timeout-ms`` does not reach that side and
#: base and tip ran under different budgets (the round that introduced it).
BUDGET_MODULE = "tests/web/harness_timeout.cjs"
LITERAL_BUDGET_MS = 15000

#: The quarantine list (claunch-s2vtp), read from each side's commit.
QUARANTINE_FILE = "tests/web/browser_quarantine.json"

EXIT_OK = 0
EXIT_REGRESSION = 1
EXIT_CANNOT_TELL = 2

#: The job's test window: class ``targeted``, width 2 (claunch-ry8in.3).
#: Each harness drives a Chromium, so the width is the number of browsers at
#: once on the machine. The first full run at the targeted default (4) timed
#: out enough harnesses that the window budget was halved, 12 -> 6
#: (claunch-ry8in.1). Under the worker lanes (claunch-xavjh: lane A 4
#: targeted-only, lane B 4 sweep-only, lane C either) a width of 2 leaves
#: half of lane A to other sessions' targeted runs for the job's duration and
#: never touches the sweep's lane.
WINDOW_CLASS = test_window.TARGETED
WINDOW_WORKERS = 2

#: The command a worker runs, as ``merge_ready`` and the receipt print it.
COMMAND = test_tiers.BROWSER_JOB_COMMAND

#: ``--post-landing`` (claunch-rq1x6): the run the delayed sweep queue makes on
#: a landed master tip. One run per harness, no base, no repeat, no retry, and
#: the whole run under ``--budget-s`` of wall clock (user decisions in
#: th-19b1e5: the job must not hold up a workflow, and no wait is unbounded).
POST_KIND = "browser_post_landing"
DEFAULT_BUDGET_S = 3600
#: Post-landing verdicts. ``regressed``: a harness that passed when last
#: measured post-landing on an ancestor of this tip fails now (a timeout is
#: skipped by the gate and is not a failure). ``baseline``: no earlier measurement to compare against. ``ok``: measured,
#: nothing regressed. ``cannot_tell``: nothing was measured.
POST_OK = "ok"
POST_BASELINE = "baseline"
POST_REGRESSED = "regressed"
#: A pass-to-fail candidate the recheck did not confirm (claunch-1u6u6.2):
#: recorded in the receipt, exit 0, notified to nobody.
POST_UNSTABLE = "unstable"
#: The recheck of each candidate: runs on each side, and the budget of all
#: reruns together (th-24942c).
DEFAULT_CONFIRM_REPEATS = 3
DEFAULT_CONFIRM_BUDGET_S = 600
#: A harness that keeps failing without a confirmed regression
#: (claunch-1u6u6.4): in the last PERSISTENT_WINDOW post-landing receipts that
#: measured it (this one included), at least PERSISTENT_MIN failed runs that
#: were not reported ``regressed``. An ``unstable`` run is recorded as
#: ``failed``, so the next run compares against a failure and the harness is
#: never a pass-to-fail candidate again; without this count a real regression
#: whose recheck ran out of budget would never be reported.
PERSISTENT_WINDOW = 5
PERSISTENT_MIN = 3
#: Verdict when a harness newly crosses that count and nothing regressed:
#: exit 0, notified once (claunch-1u6u6.4).
POST_PERSISTENT = "persistent"
#: The wait before the post-landing run asks for its grant (claunch-1u6u6.3):
#: it starts once no sweep holds the window and nothing queues for it.
#: Targeted holders are allowed -- in a day of window history (928 grants,
#: th-24942c m-2c86d428) a window with no holder at all for 30 s or more never
#: occurred, while "no sweep, empty queue" covered 70% of the day in 90
#: segments, a median 446 s apart and 13 gaps over 1800 s.
DEFAULT_IDLE_WAIT_S = 1800
IDLE_POLL_S = 30.0


# -- the rule -----------------------------------------------------------------


def regression_floor(repeats: int) -> int:
    """``ceil(2N/3)``: both the base passes a regression needs and the drop.

    A harness regresses when the base passed at least this many times and the
    tip passed at least this many times fewer (user decision B).
    """
    return math.ceil(2 * repeats / 3)


def judge(base: Optional[List[str]], tip: List[str], repeats: int) -> str:
    """The verdict for one harness from its per-run outcomes on each side.

    ``base`` is None when the base commit does not have the harness. Outcomes
    are ``passed`` / ``failed`` / ``skipped`` / ``missing`` (the run did not
    report this harness at all).
    """
    sides = [tip] if base is None else [base, tip]
    for runs in sides:
        if len(runs) != repeats or any(o in ("skipped", "missing") for o in runs):
            return CANNOT_TELL
    tip_green = tip.count("passed")
    if base is None:
        # A harness new at the tip has no base noise to blame: never passing
        # is the change's own failure (user decision D6).
        return REGRESSION if tip_green == 0 else UNSTABLE
    base_green = base.count("passed")
    # Decision B: base >= F and a drop of >= F. The first follows from the
    # second (the base can drop no further than its own count), so the drop
    # alone is the test.
    if base_green - tip_green >= regression_floor(repeats):
        return REGRESSION
    if base_green == repeats and tip_green == repeats:
        return PASS
    return UNSTABLE


def overall_exit(verdicts: Dict[str, str]) -> int:
    """Regression outranks cannot-tell: a measured regression is a fact.

    ``tip_only`` counts as measured and not a regression: exit 0, as unstable.
    """
    values = set(verdicts.values())
    if REGRESSION in values:
        return EXIT_REGRESSION
    if CANNOT_TELL in values or not verdicts:
        return EXIT_CANNOT_TELL
    return EXIT_OK


# -- one run ------------------------------------------------------------------


def outcomes_from_junit(path: Path) -> Dict[str, str]:
    """``{harness file: outcome}`` from one run's junit report.

    The harness is the parameter id: ``test_browser_harness[x_browser.cjs]``.
    An unreadable report gives ``{}`` -- every harness then reads ``missing``.
    """
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return {}
    out: Dict[str, str] = {}
    for case in root.iter("testcase"):
        name = case.get("name", "")
        if not name.startswith("test_browser_harness[") or not name.endswith("]"):
            continue
        harness = name[len("test_browser_harness["):-1]
        if case.find("skipped") is not None:
            out[harness] = "skipped"
        elif case.find("failure") is not None or case.find("error") is not None:
            out[harness] = "failed"
        else:
            out[harness] = "passed"
    return out


_OUTPUT_OUTCOMES = {"PASSED": "passed", "FAILED": "failed", "ERROR": "failed",
                    "SKIPPED": "skipped"}


def outcomes_from_output(text: str) -> Dict[str, str]:
    """``{harness: outcome}`` from pytest ``-v`` lines, with or without xdist.

    ``[gw0] PASSED tests/test_web_topology.py::test_browser_harness[x_browser.cjs]``
    and ``tests/...::test_browser_harness[x_browser.cjs] PASSED [ 3%]`` both count.
    """
    import re
    out: Dict[str, str] = {}
    pattern = re.compile(
        r"(?:(PASSED|FAILED|ERROR|SKIPPED)\s+)?\S*::test_browser_harness\[([^\]]+)\]"
        r"(?:\s+(PASSED|FAILED|ERROR|SKIPPED))?")
    for line in text.splitlines():
        m = pattern.search(line)
        if not m:
            continue
        word = m.group(1) or m.group(3)
        if word:
            out[m.group(2)] = _OUTPUT_OUTCOMES[word]
    return out


def harness_nodes(only: Sequence[str] = ()) -> List[str]:
    """The pytest node ids to run: every harness, or the named ones."""
    if not only:
        return [HARNESS_NODE]
    return [f"{HARNESS_NODE}[{name}]" for name in only]


#: How a failure reads, for the receipt: a wait budget that ran out is what
#: flips on this machine; an assertion or a crash is a different question.
TIMEOUT_MARKERS = ("Timeout", "TimeoutError", "TimeoutExpired", "timed out")


def failure_kind(message: str) -> str:
    return "timeout" if any(m in message for m in TIMEOUT_MARKERS) else "other"


#: A Playwright call log names what the call was waiting on: ``waiting for
#: locator('#x .y')``. That line, not the ``Timeout ... exceeded`` one, tells
#: which of a harness's many calls stopped (claunch-67h3a).
LOCATOR_MARKERS = ("waiting for locator(", "waiting for selector", "locator(")

#: The length cap of a failure's one line, and of its excerpt. A cut text ends
#: with TRUNCATED_MARK so a reader knows there was more.
FAILURE_LINE_CHARS = 400
FAILURE_EXCERPT_CHARS = 1500
FAILURE_EXCERPT_LINES = 20
TRUNCATED_MARK = " ...[truncated]"


def _capped(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:max(0, limit - len(TRUNCATED_MARK))] + TRUNCATED_MARK


def failure_line(lines: Sequence[str]) -> str:
    """The one line kept for a failure: the timeout (or error) line, and the
    locator line it was waiting on when that is a different line.

    The timeout line stays first so :func:`failure_kind` still reads a
    timeout; the locator is appended after `` | ``.
    """
    pick = next((ln for ln in lines if any(m in ln for m in TIMEOUT_MARKERS)),
                next((ln for ln in lines if "Error" in ln), lines[0] if lines else ""))
    where = next((ln for m in LOCATOR_MARKERS for ln in lines if m in ln), "")
    if where and where != pick:
        pick = f"{pick} | {where}"
    return _capped(pick, FAILURE_LINE_CHARS)


def _harness_failures(path: Path) -> Dict[str, List[str]]:
    """``{harness: the non-blank lines of its failure}`` from one run's report."""
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return {}
    out: Dict[str, List[str]] = {}
    for case in root.iter("testcase"):
        name = case.get("name", "")
        if not name.startswith("test_browser_harness["):
            continue
        node = case.find("failure")
        if node is None:
            node = case.find("error")
        if node is None:
            continue
        text = (node.get("message") or "") + "\n" + (node.text or "")
        out[name[len("test_browser_harness["):-1]] = [
            ln.strip() for ln in text.splitlines() if ln.strip()]
    return out


def failures_from_junit(path: Path) -> Dict[str, str]:
    """``{harness: its failure's line}`` (:func:`failure_line`) from one run's report."""
    return {h: failure_line(lines) for h, lines in _harness_failures(path).items()}


def failure_details_from_junit(path: Path) -> Dict[str, str]:
    """``{harness: an excerpt of its failure}`` from one run's report.

    The report is deleted after each run, so this excerpt is what is left to
    ask afterwards where a harness stopped: the lines that name a timeout, an
    error or a locator first, then the others, up to FAILURE_EXCERPT_LINES
    lines and FAILURE_EXCERPT_CHARS characters (claunch-67h3a).
    """
    out: Dict[str, str] = {}
    markers = TIMEOUT_MARKERS + LOCATOR_MARKERS + ("Error",)
    for harness, lines in _harness_failures(path).items():
        keyed = [ln for ln in lines if any(m in ln for m in markers)]
        rest = [ln for ln in lines if not any(m in ln for m in markers)]
        kept = (keyed + rest)[:FAILURE_EXCERPT_LINES]
        text = "\n".join(kept)
        if len(kept) < len(lines):
            text += f"\n...[{len(lines) - len(kept)} more line(s)]"
        out[harness] = _capped(text, FAILURE_EXCERPT_CHARS)
    return out


#: The junit property the gate writes per harness (tests/test_web_topology.py):
#: launches that could not connect to the shared browser and started their own.
CONNECT_FALLBACK_PROPERTY = "browser_connect_fallback"
#: The gate's per-harness outcome property, and its value for a harness skipped
#: because it failed by a wait timeout only (tests/test_web_topology.py
#: ``TIMEOUT_SKIPPED``).
OUTCOME_PROPERTY = "browser_outcome"
TIMEOUT_SKIPPED = "timeout_skipped"


def timeout_skips_from_junit(path: Path) -> List[str]:
    """The harnesses the gate skipped as timeout-only in one run's report,
    sorted. ``[]`` when the report is unreadable or comes from a gate that
    did not write the value (a checkout from before it)."""
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return []
    out = []
    for case in root.iter("testcase"):
        name = case.get("name", "")
        if not name.startswith("test_browser_harness[") or case.find("skipped") is None:
            continue
        if any(p.get("name") == OUTCOME_PROPERTY and p.get("value") == TIMEOUT_SKIPPED
               for p in case.iter("property")):
            out.append(name[len("test_browser_harness["):-1])
    return sorted(out)


def connect_fallbacks_from_junit(path: Path) -> Optional[int]:
    """The sum of every harness's ``browser_connect_fallback`` in one run's
    report (claunch-0azlx.3); ``None`` when the report is unreadable or no
    harness carries the property (a checkout from before it was written)."""
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    total: Optional[int] = None
    for case in root.iter("testcase"):
        if not case.get("name", "").startswith("test_browser_harness["):
            continue
        for prop in case.iter("property"):
            if prop.get("name") != CONNECT_FALLBACK_PROPERTY:
                continue
            try:
                total = (total or 0) + int(prop.get("value", ""))
            except ValueError:
                pass
    return total


def connect_failures(side: dict) -> Optional[int]:
    """A side's fallbacks over its runs; ``None`` when no run could tell."""
    known = [n for n in side.get("connect_failures") or [] if n is not None]
    return sum(known) if known else None


def connect_warning(count: Optional[int]) -> Optional[str]:
    """One line for the receipt and the output when a launch fell back."""
    if not count:
        return None
    return (f"WARNING: {count} harness launch(es) could not connect to the shared "
            f"browser and launched their own; their outcomes came from those browsers "
            f"(each paid its own first-frame wait)")


def run_command(repo: Path, basetemp: str, junit: Path, workers: int,
                only: Sequence[str] = (), verbose: bool = False) -> List[str]:
    """pytest over the harnesses, from a base worktree with ``repo``'s venv.

    ``verbose`` prints one line per harness as it finishes, so that a run
    stopped at its budget still says which harnesses had finished
    (:func:`outcomes_from_output`); the junit report is written only at the end.
    """
    cmd = [
        "uv", "run", "--no-sync", "pytest", *harness_nodes(only), "-v" if verbose else "-q",
        "-p", "no:cacheprovider", f"--junit-xml={junit}",
        f"--basetemp={basetemp}",
    ]
    if workers > 1:
        cmd += ["-n", str(workers)]
    return changed_tests._at_base(cmd, repo)


def run_environment(base_env: Dict[str, str], where: Path, node_path: str,
                    timeout_ms: int) -> Dict[str, str]:
    env = changed_tests._base_environment(base_env, where)
    env["NODE_PATH"] = node_path
    env[TIMEOUT_ENV] = str(timeout_ms)
    env[RETRIES_ENV] = "0"
    return env


# -- playwright ---------------------------------------------------------------


def npm_global_root() -> str:
    npm = shutil.which("npm")
    if not npm:
        return ""
    try:
        return subprocess.run([npm, "root", "-g"], capture_output=True,
                              text=True, timeout=20).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def node_path_candidates(environ: Dict[str, str], home: Path,
                         npm_root: Callable[[], str] = npm_global_root) -> List[str]:
    """Where playwright may be: the given NODE_PATH, npm's global root, npx caches.

    The npx cache is listed because on this machine that is where playwright
    is (``~/.npm/_npx/<hash>/node_modules``) and ``npm root -g`` has none.
    Newest cache first.
    """
    out: List[str] = []
    if environ.get("NODE_PATH"):
        out.append(environ["NODE_PATH"])
    root = npm_root()
    if root:
        out.append(root)
    npx = home / ".npm" / "_npx"
    if npx.is_dir():
        found = sorted(
            (p.parent for p in npx.glob("*/node_modules/playwright")),
            key=lambda p: p.stat().st_mtime, reverse=True,
        )
        out.extend(str(p) for p in found)
    seen = set()
    return [p for p in out if not (p in seen or seen.add(p))]


def resolves_playwright(node_path: str) -> bool:
    node = shutil.which("node")
    if node is None:
        return False
    env = dict(os.environ, NODE_PATH=node_path)
    try:
        done = subprocess.run([node, "-e", "require.resolve('playwright')"],
                              env=env, capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def find_node_path(explicit: Optional[str], environ: Dict[str, str], home: Path,
                   check: Callable[[str], bool] = resolves_playwright,
                   npm_root: Callable[[], str] = npm_global_root) -> Optional[str]:
    candidates = [explicit] if explicit else node_path_candidates(environ, home, npm_root)
    for candidate in candidates:
        if check(candidate):
            return candidate
    return None


# -- git ----------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, errors="replace")
    if done.returncode != 0:
        raise LookupError((done.stderr or done.stdout).strip() or f"git {args[0]} failed")
    return done.stdout.strip()


def _kill_tree(proc: subprocess.Popen) -> None:
    """Stop ``proc`` and every process it started (pytest workers, Chromium)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, timeout=30)
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def run_capped(cmd: Sequence[str], cwd: Path, env: Dict[str, str],
               timeout: Optional[float]) -> Tuple[int, str, bool]:
    """``(returncode, output, timed_out)``; ``timeout`` None waits for the end.

    The command runs in its own process group so that a run past its budget
    is stopped with everything under it, not only the first process.
    """
    flags = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" \
        else {"start_new_session": True}
    proc = subprocess.Popen(list(cmd), cwd=str(cwd), env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, errors="replace", **flags)
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out or "", False
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            out, _ = proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            out = ""
        return proc.returncode if proc.returncode is not None else -9, out or "", True


def run_side(repo: Path, commit: str, label: str, *, repeats: int, timeout_ms: int,
             node_path: str, workers: int, base_env: Dict[str, str],
             only: Sequence[str] = (),
             on_run: Optional[Callable[[str, dict], None]] = None,
             budget_s: Optional[float] = None) -> dict:
    """``repeats`` runs of every harness at ``commit``, in a detached worktree.

    Returns ``{"commit", "runs": [{harness: outcome}], "exit_codes", "seconds"}``.
    ``budget_s`` caps the wall clock of all runs together; a run stopped by it
    keeps the outcomes its junit report holds (none: pytest writes the report
    at the end) and the side records ``timed_out: true``.
    """
    session = os.environ.get("CLAUNCH_SESSION", "worker")
    scratch = os.environ.get("CLAUNCH_SCRATCH") or None
    if scratch:
        Path(scratch).mkdir(parents=True, exist_ok=True)
    # the checkout under <worktrees_dir>/t (claunch-t9ska.14); the junit
    # reports stay in this session's scratch, beside no checkout
    made, failed = changed_tests._add_temp_worktree(repo, commit, "br")
    if made is None:
        raise LookupError(f"no worktree at {commit[:12]}: {failed}")
    where = made
    reports = Path(tempfile.mkdtemp(prefix=f"{session}-browser-{label}-", dir=scratch))
    runs: List[Dict[str, str]] = []
    failures: List[Dict[str, str]] = []
    details: List[Dict[str, str]] = []
    fallbacks: List[Optional[int]] = []
    timeout_skips: List[List[str]] = []
    codes: List[int] = []
    timed_out = False
    started = time.monotonic()
    try:
        changed_tests.pytest_basetemp.ensure(changed_tests.basetemp_root())
        env = run_environment(base_env, where, node_path, timeout_ms)
        selected = [h for h in only if h in harnesses_at(where)]
        # A subset none of which exists here runs nothing: an empty selection
        # handed to ``run_command`` would mean "every harness".
        for i in range(repeats if (selected or not only) else 0):
            basetemp = f"{changed_tests.session_basetemp(session)}{label[0]}{i}"
            junit = reports / f"run{i}.xml"
            cmd = run_command(repo, basetemp, junit, workers, selected,
                              verbose=budget_s is not None)
            print(f"$ ({label} {commit[:12]}, run {i + 1}/{repeats}) {' '.join(cmd)}",
                  flush=True)
            left = None if budget_s is None else budget_s - (time.monotonic() - started)
            if left is not None and left <= 0:
                timed_out = True
                break
            code, output, stopped = run_capped(cmd, where, env, left)
            done = subprocess.CompletedProcess(cmd, code, stdout=output)
            if stopped:
                timed_out = True
                print(f"  stopped at the budget of {budget_s:.0f} s", flush=True)
            codes.append(done.returncode)
            outcomes = outcomes_from_junit(junit)
            if not outcomes and budget_s is not None:
                # Stopped at the budget: no junit report, but -v said which
                # harnesses had finished before the stop.
                outcomes = outcomes_from_output(done.stdout or "")
            runs.append(outcomes)
            failures.append(failures_from_junit(junit))
            details.append(failure_details_from_junit(junit))
            fallbacks.append(connect_fallbacks_from_junit(junit))
            timeout_skips.append(timeout_skips_from_junit(junit))
            if on_run is not None:
                # Each run lands on disk before the next starts: a stopped job
                # used to lose every finished run with it (the first tip-only
                # run was stopped after run 1 and kept only "70/128").
                on_run(label, {"commit": commit, "runs": list(runs),
                               "failures": list(failures),
                               "failure_details": list(details),
                               "exit_codes": list(codes),
                               "connect_failures": list(fallbacks),
                               "timeout_skips": list(timeout_skips)})
            green = sum(1 for o in outcomes.values() if o == "passed")
            print(f"  exit {done.returncode}: {green}/{len(outcomes)} harnesses passed",
                  flush=True)
            if not outcomes:
                tail = (done.stdout or "").strip().splitlines()[-10:]
                print("  no junit outcomes; last output:\n    " + "\n    ".join(tail),
                      file=sys.stderr)
            try:
                junit.unlink()
            except OSError:
                pass
            if timed_out:
                break
    finally:
        changed_tests._drop_base_worktree(repo, where)
        try:
            reports.rmdir()  # empty: each report is unlinked after it is read
        except OSError:
            pass
    return {"commit": commit, "runs": runs, "failures": failures,
            "failure_details": details, "exit_codes": codes,
            "connect_failures": fallbacks, "timeout_skips": timeout_skips,
            "seconds": round(time.monotonic() - started, 1), "timed_out": timed_out}


# -- assembling ---------------------------------------------------------------


def per_harness(base: dict, tip: dict, repeats: int, base_has: Sequence[str],
                tip_has: Sequence[str]) -> Dict[str, dict]:
    """``{harness: {base, tip, base_green, tip_green, verdict}}``.

    The harness set is the tip's ``BROWSER_CHECKS`` (``tip_has``): those are
    what will land. ``base`` is None for a harness the base does not declare.
    """
    out: Dict[str, dict] = {}
    for harness in sorted(tip_has):
        tip_runs = [run.get(harness, "missing") for run in tip["runs"]]
        base_runs = (
            [run.get(harness, "missing") for run in base["runs"]]
            if harness in base_has else None
        )
        tip_failures = [run.get(harness) for run in tip.get("failures", [])]
        # The base side in the tip's shape (claunch-67h3a): a regression rests
        # on the base's green count, so where the base failed must be askable
        # too. None when the base does not declare the harness, as ``base`` is.
        base_failures = (
            [run.get(harness) for run in base.get("failures", [])]
            if harness in base_has else None
        )
        out[harness] = {
            "base": base_runs,
            "tip": tip_runs,
            # One entry per tip run: the failure's line, or None.
            "tip_failures": tip_failures,
            "tip_failure_kinds": sorted({failure_kind(m) for m in tip_failures if m}),
            "tip_failure_details": [run.get(harness)
                                    for run in tip.get("failure_details", [])],
            "base_failures": base_failures,
            "base_failure_kinds": (
                None if base_failures is None
                else sorted({failure_kind(m) for m in base_failures if m})),
            "base_failure_details": (
                None if base_failures is None
                else [run.get(harness) for run in base.get("failure_details", [])]),
            "base_green": None if base_runs is None else base_runs.count("passed"),
            "tip_green": tip_runs.count("passed"),
            "verdict": judge(base_runs, tip_runs, repeats),
        }
        if out[harness]["verdict"] == CANNOT_TELL:
            out[harness]["cannot_tell"] = cannot_tell_reason(base_runs, tip_runs, repeats)
    return out


def harnesses_at(where: Path) -> List[str]:
    return sorted(p.name for p in (where / "tests" / "web").glob("*_browser.cjs"))


def declared_harnesses(repo: Path, commit: str) -> List[str]:
    """``*_browser.cjs`` files under ``tests/web`` at ``commit``.

    ``test_web_topology`` pins that ``BROWSER_CHECKS`` names exactly these
    files, so the listing is the declaration without importing the module.
    """
    try:
        listing = _git(repo, "ls-tree", "--name-only", f"{commit}:tests/web")
    except LookupError:
        return []
    return sorted(n for n in listing.splitlines() if n.endswith("_browser.cjs"))


def side_budget(repo: Path, commit: str, timeout_ms: int) -> int:
    """The wait budget ``commit``'s harnesses will use under ``--timeout-ms``."""
    try:
        _git(repo, "cat-file", "-e", f"{commit}:{BUDGET_MODULE}")
    except LookupError:
        return LITERAL_BUDGET_MS
    return timeout_ms


def quarantined_at(repo: Path, commit: str) -> Dict[str, dict]:
    """``{harness: entry}`` from ``commit``'s quarantine list.

    A commit without the file quarantines nothing. A file that does not parse
    also quarantines nothing, with a warning: the safe reading of a broken
    list is that every harness is judged.
    """
    try:
        text = _git(repo, "show", f"{commit}:{QUARANTINE_FILE}")
    except LookupError:
        return {}
    try:
        entries = json.loads(text).get("harnesses") or {}
    except (ValueError, AttributeError):
        entries = None
    if not isinstance(entries, dict):
        print(f"WARNING: {QUARANTINE_FILE} at {commit[:12]} does not parse; "
              f"judging every harness", file=sys.stderr)
        return {}
    return {str(k): v for k, v in entries.items()}


def quarantine_split(base_q: Sequence[str], tip_q: Sequence[str],
                     tip_has: Sequence[str]) -> Tuple[List[str], List[str], List[str]]:
    """``(excluded, added, removed)`` among the tip's harnesses.

    Only a harness BOTH sides quarantine is excluded. One the tip adds is
    judged: quarantining a harness in the change that breaks it would
    otherwise hide the regression (s7429 m-4f66db09).
    """
    have = set(tip_has)
    base_set, tip_set = set(base_q) & have, set(tip_q) & have
    return (sorted(base_set & tip_set), sorted(tip_set - base_set),
            sorted(base_set - tip_set))


def receipts_root(repo: Path, override: Optional[Path] = None) -> Path:
    return sweep.receipts_dir(repo, override) / "browser"


def receipt_path(repo: Path, tree: str, override: Optional[Path] = None,
                 subset: bool = False, tip_only: bool = False,
                 quarantine: bool = False) -> Path:
    """Where the receipt for the tip TREE ``tree`` is filed (claunch-ry8in.3).

    The key is the tip's tree, not its commit: what the harnesses measured is
    the tree, and a rebase that leaves the tree alone, a reworded message or
    a cherry-pick onto the same content is the same measurement. The tip and
    base commits are recorded inside. A subset and a tip-only run are filed
    apart: neither is the landing check, and :func:`find_receipt` -- what
    ``merge_ready`` reads -- never returns them. A ``--quarantine`` run is
    filed apart the same way (``-quarantine``).
    """
    if quarantine:
        return receipts_root(repo, override) / f"tree-{tree}-quarantine.json"
    suffix = ("-subset" if subset else "") + ("-tiponly" if tip_only else "")
    return receipts_root(repo, override) / f"tree-{tree}{suffix}.json"


def legacy_receipt_paths(repo: Path, tip: str,
                         override: Optional[Path] = None) -> List[Path]:
    """Receipts filed before claunch-ry8in.3, keyed ``<base12>-<tip12>.json``.

    Read-only: nothing writes this shape any more.
    """
    root = receipts_root(repo, override)
    return sorted(p for p in root.glob(f"*-{tip[:12]}.json")
                  if not p.name.startswith("tree-"))


def _landing_receipt(path: Path) -> Optional[dict]:
    """The receipt at ``path`` when it is a full landing check, else None."""
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (body.get("kind") != "browser_job" or body.get("only") or body.get("tip_only")
            or body.get("quarantine_run")):
        return None
    return body


def find_receipt(repo: Path, tip: str, override: Optional[Path] = None
                 ) -> Optional[Tuple[Path, dict, str]]:
    """The landing receipt for commit ``tip``: ``(path, body, how)`` or None.

    ``how`` is ``"tree"`` for a receipt keyed by ``tip``'s tree, ``"commit"``
    for an old commit-keyed one whose recorded tip is ``tip``. Subset and
    tip-only receipts are never the answer.
    """
    try:
        tree = _git(repo, "rev-parse", f"{tip}^{{tree}}")
        commit = _git(repo, "rev-parse", f"{tip}^{{commit}}")
    except LookupError:
        return None
    path = receipt_path(repo, tree, override)
    body = _landing_receipt(path) if path.is_file() else None
    if body is not None and body.get("tree") == tree:
        return path, body, "tree"
    for old in legacy_receipt_paths(repo, commit, override):
        body = _landing_receipt(old)
        if body is not None and body.get("tip") == commit:
            return old, body, "commit"
    return None


# -- post-landing (claunch-rq1x6) ---------------------------------------------


def post_receipt_path(repo: Path, tip: str, override: Optional[Path] = None) -> Path:
    """Where the post-landing receipt for master commit ``tip`` is filed.

    Keyed by the commit: the comparison it feeds walks master's history
    (:func:`previous_post_outcomes`), and a tree has no history.
    """
    return receipts_root(repo, override) / f"post-{tip}.json"


def previous_post_outcomes(repo: Path, tip: str, override: Optional[Path] = None
                           ) -> Dict[str, dict]:
    """Each harness's last *measured* outcome before ``tip``.

    Reads every post-landing receipt on an ancestor of ``tip`` (oldest
    ``finished_at`` first) and keeps, per harness, the latest ``passed`` /
    ``failed`` with the tip and receipt it came from. ``skipped`` and
    ``missing`` are not measurements and never replace an earlier one, so a
    run that measured nothing -- no window, the budget hit before a harness
    finished -- does not become the baseline (the review of claunch-rq1x6:
    pass, then a run that measured nothing, then a fail was read as ``ok``).
    A receipt for a commit that is not an ancestor of ``tip`` (a discarded
    merge, another line of history) is not part of master's history.
    """
    last: Dict[str, dict] = {}
    for path, body in post_history(repo, tip, override):
        for harness, outcome in (body.get("harnesses") or {}).items():
            if outcome in ("passed", "failed"):
                last[harness] = {"outcome": outcome, "tip": body["tip"], "receipt": str(path)}
    return last


def post_history(repo: Path, tip: str, override: Optional[Path] = None
                 ) -> List[Tuple[Path, dict]]:
    """The post-landing receipts on ancestors of ``tip`` that measured at
    least one harness, oldest ``finished_at`` first, as ``(path, body)``.

    The rules of :func:`previous_post_outcomes`: a receipt with no
    ``passed``/``failed`` harness measured nothing (no window, the idle wait
    or the budget ran out) and is left out, and so is a receipt for a
    commit that is not an ancestor of ``tip``.
    """
    found: List[Tuple[str, Path, dict]] = []
    for path in receipts_root(repo, override).glob("post-*.json"):
        if path.name.endswith(".partial.json"):
            continue
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        other = body.get("tip")
        if body.get("kind") != POST_KIND or not other or other == tip:
            continue
        if not any(o in ("passed", "failed") for o in (body.get("harnesses") or {}).values()):
            continue                      # measured nothing: nothing to compare with
        ancestor = subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", other, tip],
            capture_output=True)
        if ancestor.returncode != 0:
            continue
        found.append((body.get("finished_at", ""), path, body))
    return [(path, body) for _, path, body in sorted(found, key=lambda item: item[0])]


def _unconfirmed_reason(body: dict, harness: str) -> str:
    """Why a failed run in ``body`` was not reported ``regressed``.

    The recheck's reason (``budget``, ``checkout``, ``passed_on_recheck``)
    when the harness was a candidate, ``not_a_candidate`` when it was not
    (its last measurement before was a failure too, or there was none).
    """
    entry = ((body.get("confirm") or {}).get("harnesses") or {}).get(harness)
    if isinstance(entry, dict) and entry.get("reason"):
        return entry["reason"]
    if harness in (body.get("candidates") or []):
        return "not_rechecked"           # --confirm-repeats 0 on that run
    return "not_a_candidate"


def persistent_failures(history: Sequence[Tuple[Path, dict]], current: dict,
                        excluded: Sequence[str] = ()) -> Dict[str, dict]:
    """Harnesses that failed, unconfirmed, in at least PERSISTENT_MIN of
    their last PERSISTENT_WINDOW measured post-landing runs (claunch-1u6u6.4).

    ``history`` is :func:`post_history` (oldest first); ``current`` is this
    run's receipt so far (``tip``, ``harnesses``, ``regressed``,
    ``candidates``, ``confirm``). Only a harness that failed in this run and
    is not ``regressed`` in it can be persistent. A receipt counts for a
    harness only when it measured that harness (``passed``/``failed``): a run
    that did not reach it (budget, idle wait, quarantine) is not a sample.
    A harness in ``excluded`` (quarantined at this tip) is never persistent.
    ``notify`` is true unless the last receipt that measured the harness
    already listed it as persistent -- one notice until the count drops below
    PERSISTENT_MIN and rises again.
    """
    out: Dict[str, dict] = {}
    regressed_now = set(current.get("regressed") or [])
    for harness, outcome in (current.get("harnesses") or {}).items():
        if outcome != "failed" or harness in regressed_now or harness in excluded:
            continue
        seen = [body for _, body in history
                if (body.get("harnesses") or {}).get(harness) in ("passed", "failed")]
        window = seen[-(PERSISTENT_WINDOW - 1):] + [current]
        failed = [body for body in window
                  if (body.get("harnesses") or {}).get(harness) == "failed"
                  and harness not in (body.get("regressed") or [])]
        if len(failed) < PERSISTENT_MIN:
            continue
        before = seen[-1] if seen else {}
        out[harness] = {
            "failed": len(failed),
            "window": len(window),
            "runs": [{"tip": body.get("tip"), "reason": _unconfirmed_reason(body, harness)}
                     for body in failed],
            "notify": harness not in (before.get("persistent") or {}),
        }
    return out


def judge_post(previous: Optional[Dict[str, str]], now: Dict[str, str]) -> List[str]:
    """Harnesses that passed in ``previous`` and failed in ``now``, sorted.

    ``now`` maps a harness to ``passed`` / ``failed`` / ``skipped`` /
    ``missing``. ``skipped`` (including a harness the gate skipped because it
    timed out only) and ``missing`` (not run, or stopped at the budget before
    it finished) are not failures: nothing was measured.
    """
    if not previous:
        return []
    return sorted(h for h, o in now.items() if o == "failed" and previous.get(h) == "passed")


def confirmed(previous_runs: Sequence[str], tip_runs: Sequence[str], repeats: int) -> bool:
    """A pass-to-fail candidate is a regression only when the recheck agrees.

    The previous tip passed all ``repeats`` runs and this tip failed all of
    them (claunch-1u6u6.2). Fewer runs than ``repeats`` on either side (the
    budget ran out) is not a confirmation.
    """
    return (len(previous_runs) == repeats and len(tip_runs) == repeats
            and all(o == "passed" for o in previous_runs)
            and all(o == "failed" for o in tip_runs))


def recheck_candidates(repo: Path, tip: str, candidates: Sequence[str],
                       previous: Dict[str, dict], side_runner: Callable[..., dict], *,
                       repeats: int, budget_s: float, timeout_ms: int, node_path: str,
                       base_env: Dict[str, str]) -> dict:
    """Rerun each pass-to-fail candidate alone, ``repeats`` times on the tip it
    last passed on and ``repeats`` times on this tip (claunch-1u6u6.2).

    Each side runs in ``side_runner``'s own detached worktree (``run_side``:
    under ``$CLAUNCH_SCRATCH``, removed afterwards); the landed checkout is
    not touched. ``budget_s`` caps all reruns together. Returns the
    receipt's ``confirm`` block: ``{repeats, budget_s, bound_s, seconds,
    harnesses: {h: {previous_tip, previous, tip, runs, confirmed, reason}}}``.
    ``reason`` is ``None`` (confirmed), ``passed_on_recheck``, ``budget`` or
    ``checkout``.
    """
    started = time.monotonic()
    out: Dict[str, dict] = {}
    for harness in candidates:
        prev_tip = previous[harness]["tip"]
        entry = {"previous_tip": prev_tip, "previous": [], "tip": [],
                 "runs": {"previous": 0, "tip": 0}, "confirmed": False, "reason": None}
        out[harness] = entry
        for key, label, commit in (("previous", "previous", prev_tip),
                                   ("tip", "recheck", tip)):
            left = budget_s - (time.monotonic() - started)
            if left <= 0:
                entry["reason"] = "budget"
                break
            try:
                side = side_runner(repo, commit, label, repeats=repeats,
                                   timeout_ms=timeout_ms, node_path=node_path, workers=1,
                                   base_env=base_env, only=(harness,), budget_s=left)
            except LookupError:
                entry["reason"] = "checkout"
                break
            entry[key] = [run.get(harness, "missing") for run in side.get("runs", [])]
            entry["runs"][key] = len(entry[key])
            if not entry[key] and not side.get("timed_out"):
                entry["reason"] = "checkout"     # the harness is not at that commit
                break
            if side.get("timed_out") or len(entry[key]) < repeats:
                entry["reason"] = "budget"
                break
            if key == "previous" and not all(o == "passed" for o in entry[key]):
                # The tip it last passed on does not pass now: no need to rerun
                # this tip, the failure is not this tip's alone.
                entry["reason"] = "passed_on_recheck"
                break
        if entry["reason"] is None:
            entry["confirmed"] = confirmed(entry["previous"], entry["tip"], repeats)
            if not entry["confirmed"]:
                entry["reason"] = "passed_on_recheck"
    return {
        "repeats": repeats,
        "budget_s": budget_s,
        # The worst case without the budget: every candidate, both sides,
        # every run at the harness process cap (th-24942c).
        "bound_s": len(candidates) * 2 * repeats * harness_process_cap_s(timeout_ms),
        "seconds": round(time.monotonic() - started, 1),
        "harnesses": out,
    }


def harness_process_cap_s(timeout_ms: int) -> float:
    """The process cap of one harness run at ``timeout_ms``: the same rule as
    ``tests/test_web_topology.harness_process_timeout`` (60 s at the 15 s
    budget, scaled with it: 120 s -> 480 s)."""
    return 60 * max(1.0, timeout_ms / 15000)


def window_status() -> Optional[dict]:
    """The daemon's ``GET /api/window``, or ``None`` when it cannot be read."""
    try:
        client = test_window.daemon_client.connect()
        if client is None:
            return None
        doc = client.get("/api/window", timeout=3.0)
    except Exception:  # noqa: BLE001 -- an unreadable window never blocks the run
        return None
    return doc if isinstance(doc, dict) else None


def window_load(doc: dict) -> dict:
    """``{holders, sweep, queue}`` counts of a window status."""
    holders = doc.get("holders") or []
    if isinstance(holders, dict):
        holders = list(holders.values())
    queue = doc.get("queue") or []
    if isinstance(queue, dict):
        queue = list(queue.values())
    return {"holders": len(holders),
            "sweep": sum(1 for h in holders if (h or {}).get("cls") == test_window.SWEEP),
            "queue": len(queue)}


def wait_for_idle_window(max_wait_s: float, poll_s: float = IDLE_POLL_S, *,
                         status: Optional[Callable[[], Optional[dict]]] = None,
                         sleep: Callable[[float], None] = time.sleep,
                         clock: Callable[[], float] = time.monotonic) -> dict:
    """Wait until no sweep holds the test window and its queue is empty.

    Returns ``{idle, waited_s, polls, max_wait_s, last}``. ``last`` is the
    load of the last status read (:func:`window_load`), or ``None`` when the
    status could not be read -- then the wait ends at once with ``idle``
    true: the acquire that follows asks the window itself. ``idle`` false
    means ``max_wait_s`` ran out with the window still busy.
    """
    status = status or window_status
    start = clock()
    polls = 0
    while True:
        doc = status()
        polls += 1
        waited = round(clock() - start, 1)
        if doc is None:
            return {"idle": True, "waited_s": waited, "polls": polls,
                    "max_wait_s": max_wait_s, "last": None}
        load = window_load(doc)
        if load["sweep"] == 0 and load["queue"] == 0:
            return {"idle": True, "waited_s": waited, "polls": polls,
                    "max_wait_s": max_wait_s, "last": load}
        left = max_wait_s - (clock() - start)
        if left <= 0:
            return {"idle": False, "waited_s": waited, "polls": polls,
                    "max_wait_s": max_wait_s, "last": load}
        sleep(min(poll_s, left))


def run_post_landing(args, repo: Path, tip: str,
                     side_runner: Callable[..., dict]) -> int:
    """``--post-landing``: one capped run of the tip's harnesses, compared with
    each harness's last measurement on an ancestor (claunch-rq1x6).

    A harness that passed there and fails now is a candidate; it is reported
    ``regressed`` only when :func:`recheck_candidates` confirms it, and
    otherwise kept in the receipt as ``unstable`` (claunch-1u6u6.2).

    Exit ``0`` ok, baseline, unstable or persistent, ``1`` regressed, ``2`` could
    not tell.
    """
    tip_tree = _git(repo, "rev-parse", f"{tip}^{{tree}}")
    node_path = find_node_path(args.node_path, dict(os.environ), Path.home())
    if node_path is None:
        print("cannot tell: no NODE_PATH resolves playwright -- every harness would "
              "skip. Pass --node-path <node_modules holding playwright>.",
              file=sys.stderr)
        return EXIT_CANNOT_TELL
    tip_has = declared_harnesses(repo, tip)
    if not tip_has:
        print(f"cannot tell: no tests/web/*_browser.cjs at tip {tip[:12]}", file=sys.stderr)
        return EXIT_CANNOT_TELL
    # The landed tip's own list decides: there is no base to agree with, and a
    # quarantine that landed went through review.
    excluded = sorted(set(quarantined_at(repo, tip)) & set(tip_has))
    run_has = [h for h in tip_has if h not in excluded]
    if not run_has:
        print(f"cannot tell: every harness at tip {tip[:12]} is quarantined",
              file=sys.stderr)
        return EXIT_CANNOT_TELL
    previous = previous_post_outcomes(repo, tip, args.receipts)
    history = post_history(repo, tip, args.receipts)
    print(f"browser job (post-landing): tip {tip[:12]}, {len(run_has)} harness(es), "
          f"1 run, budget {args.budget_s} s, {TIMEOUT_ENV}={args.timeout_ms}, "
          f"previous measurements for {len(previous)} harness(es)", flush=True)
    # claunch-1u6u6.3: start only when no sweep holds the window and nothing
    # queues for it, so the job does not take width from work that is waiting.
    idle_wait = wait_for_idle_window(float(args.idle_wait_s))
    if not idle_wait["idle"]:
        last = idle_wait["last"] or {}
        print(f"cannot tell: window busy for {idle_wait['waited_s']:.0f} s "
              f"(--idle-wait-s {args.idle_wait_s}): {last.get('sweep')} sweep holder(s), "
              f"{last.get('queue')} queued, {last.get('holders')} holder(s); "
              "no harness ran", file=sys.stderr)
        return EXIT_CANNOT_TELL
    try:
        grant = test_window.acquire(
            WINDOW_CLASS, label=f"browser_job.py --post-landing ({len(run_has)} harnesses x 1)",
            workers=WINDOW_WORKERS, priority=args.priority,
        )
    except test_window.WindowUnavailable as exc:
        print(f"cannot tell: no test window: {exc}", file=sys.stderr)
        return EXIT_CANNOT_TELL
    started = datetime.now(timezone.utc)
    started_clock = time.monotonic()
    try:
        try:
            side = side_runner(
                repo, tip, "tip", repeats=1, timeout_ms=args.timeout_ms,
                node_path=node_path, workers=grant.advisory_n,
                base_env=grant.child_env(),
                only=tuple(run_has) if excluded else (),
                budget_s=float(args.budget_s),
            )
        except LookupError as exc:
            print(f"cannot tell: no worktree at tip {tip[:12]}: {exc}", file=sys.stderr)
            return EXIT_CANNOT_TELL
        run = side["runs"][0] if side.get("runs") else {}
        outcomes = {h: run.get(h, "missing") for h in run_has}
        prev_outcomes = {h: v["outcome"] for h, v in previous.items()}
        candidates = judge_post(prev_outcomes, outcomes)
        confirm = None
        if candidates and args.confirm_repeats > 0:
            # Inside the same grant; the reruns get their own budget, never
            # more than what the run's budget has left (th-24942c).
            spent = time.monotonic() - started_clock
            budget = max(0.0, min(float(args.confirm_budget_s), args.budget_s - spent))
            print(f"recheck: {len(candidates)} pass-to-fail candidate(s), "
                  f"{args.confirm_repeats} run(s) each on the previous and this tip, "
                  f"budget {budget:.0f} s", flush=True)
            confirm = recheck_candidates(
                repo, tip, candidates, previous, side_runner,
                repeats=args.confirm_repeats, budget_s=budget,
                timeout_ms=args.timeout_ms, node_path=node_path,
                base_env=grant.child_env())
        window = grant.receipt()
    finally:
        grant.release()
    finished = datetime.now(timezone.utc)

    failures = side["failures"][0] if side.get("failures") else {}
    details = side["failure_details"][0] if side.get("failure_details") else {}
    skips = side["timeout_skips"][0] if side.get("timeout_skips") else []
    timeout_skipped = sorted(h for h in skips if outcomes.get(h) == "skipped")
    measured = {h: o for h, o in outcomes.items() if o in ("passed", "failed")}
    if confirm is None:
        # --confirm-repeats 0: every candidate is reported, as before.
        regressed, unstable = list(candidates), []
    else:
        regressed = [h for h in candidates if confirm["harnesses"][h]["confirmed"]]
        unstable = [h for h in candidates if not confirm["harnesses"][h]["confirmed"]]
    persistent = persistent_failures(
        history, {"tip": tip, "harnesses": outcomes, "regressed": regressed,
                  "candidates": candidates, "confirm": confirm}, excluded)
    persistent_new = sorted(h for h, v in persistent.items() if v["notify"])
    if not measured:
        verdict, code = CANNOT_TELL, EXIT_CANNOT_TELL
    elif regressed:
        verdict, code = POST_REGRESSED, EXIT_REGRESSION
    elif persistent_new:
        verdict, code = POST_PERSISTENT, EXIT_OK
    elif unstable:
        verdict, code = POST_UNSTABLE, EXIT_OK
    elif not previous:
        verdict, code = POST_BASELINE, EXIT_OK
    else:
        verdict, code = POST_OK, EXIT_OK
    tally = {k: sum(1 for o in outcomes.values() if o == k)
             for k in ("passed", "failed", "skipped", "missing")}
    fell_back = connect_failures(side)
    receipt = {
        "kind": POST_KIND,
        "verdict": verdict,
        "exit_code": code,
        "tip": tip,
        "tree": tip_tree,
        "timeout_ms": args.timeout_ms,
        "budget_s": args.budget_s,
        "timed_out": bool(side.get("timed_out")),
        # {harness: {outcome, tip, receipt}} -- each harness's last measured
        # outcome on an ancestor, the value it was compared with.
        "previous": previous or None,
        "quarantine_excluded": excluded,
        # {harness: outcome}; the next run compares against this.
        "harnesses": outcomes,
        "failures": {h: failures.get(h) for h in outcomes if outcomes[h] == "failed"},
        "failure_kinds": {h: failure_kind(failures.get(h) or "")
                          for h in outcomes if outcomes[h] == "failed"},
        # claunch-67h3a: the junit report is deleted; this excerpt is what is
        # left to ask where each failed harness stopped.
        "failure_details": {h: details.get(h) for h in outcomes if outcomes[h] == "failed"},
        # Operator decision 2026-11-30: harnesses the gate skipped because
        # they failed by a wait timeout only. Each is ``skipped`` in
        # ``harnesses``: not a measurement, never a candidate. Receipts from
        # before this field have none.
        "timeout_skipped": timeout_skipped,
        # claunch-1u6u6.2: ``regressed`` holds only the candidates the recheck
        # confirmed; ``unstable`` the rest, kept here and notified to nobody.
        "regressed": regressed,
        "candidates": candidates,
        "unstable": unstable,
        "confirm": confirm,
        # claunch-1u6u6.4: {harness: {failed, window, runs: [{tip, reason}],
        # notify}} -- unconfirmed failures in the harness's last measured
        # runs; ``persistent_new`` the ones this run reports.
        "persistent": persistent,
        "persistent_new": persistent_new,
        "persistent_rule": {"min": PERSISTENT_MIN, "window": PERSISTENT_WINDOW},
        "tally": tally,
        "exit_codes": side.get("exit_codes", []),
        "seconds": side.get("seconds"),
        # claunch-0azlx.3: None = the run's junit did not say.
        "connect_failures": fell_back,
        "connect_warning": connect_warning(fell_back),
        "node_path": node_path,
        "window": window,
        # claunch-1u6u6.3: the wait before the grant, and the window's load
        # (holders, sweep holders, queued) when it ended.
        "idle_wait": idle_wait,
        "session": os.environ.get("CLAUNCH_SESSION", "worker"),
        "started_at": started.isoformat(),
        "finished_at": finished.isoformat(),
    }
    dest = post_receipt_path(repo, tip, args.receipts)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for h in regressed:
        print(f"  regressed   {h}: passed at {previous[h]['tip'][:12]}, failed now -- "
              f"{(failures.get(h) or '')[:200]}")
    for h in unstable:
        entry = confirm["harnesses"][h]
        print(f"  unstable    {h}: recheck {entry['reason']} -- previous "
              f"{entry['previous'].count('passed')}/{entry['runs']['previous']} passed, "
              f"this tip {entry['tip'].count('passed')}/{entry['runs']['tip']} passed")
    for h in persistent_new:
        entry = persistent[h]
        print(f"  persistent  {h}: {entry['failed']} of its last {entry['window']} measured "
              "run(s) failed without a confirmed regression -- "
              + ", ".join(f"{r['tip'][:12]} ({r['reason']})" for r in entry["runs"]))
    if timeout_skipped:
        print(f"timed out, skipped (cannot tell): {', '.join(timeout_skipped)}")
    if side.get("timed_out"):
        print(f"stopped at the budget: {tally['missing']} harness(es) not measured")
    if receipt["connect_warning"]:
        print(receipt["connect_warning"])
    print(f"verdict: {verdict} -- " + ", ".join(f"{k} {n}" for k, n in tally.items()))
    print(f"receipt: {dest}")
    print(f"exit: {code}")
    return code


def cannot_tell_reason(base: Optional[List[str]], tip: List[str], repeats: int) -> str:
    """Why :func:`judge` could not tell, in one line (``""`` when it could)."""
    parts = []
    for label, runs in (("base", base), ("tip", tip)):
        if runs is None:
            continue
        if len(runs) != repeats:
            parts.append(f"{label} ran {len(runs)} of {repeats}")
        for outcome in ("skipped", "missing"):
            n = runs.count(outcome)
            if n:
                parts.append(f"{label} {outcome} {n}/{len(runs)}")
    return ", ".join(parts)


def _exit_on_sigterm() -> None:
    """Turn SIGTERM into SystemExit so the worktrees and the grant are released.

    Without it a stopped job (a session's task stop, ``kill``) left its
    detached worktree registered and its scratch directory behind -- measured
    on the first real run of this tool.
    """
    import signal

    def handler(signum, frame):
        raise SystemExit(128 + signum)

    try:
        signal.signal(signal.SIGTERM, handler)
    except (ValueError, OSError):
        pass                              # not the main thread; nothing to install


def main(argv: Optional[List[str]] = None, *,
         side_runner: Callable[..., dict] = run_side) -> int:
    parser = argparse.ArgumentParser(
        description="Judge the browser harnesses of base vs tip by green rate over repeats."
    )
    parser.add_argument("--repo", default=".", help="the checkout (default: cwd)")
    parser.add_argument("--base", default=None,
                        help=f"base commit (default: merge-base({DEFAULT_TARGET}, --tip))")
    parser.add_argument("--target", default=DEFAULT_TARGET,
                        help="branch the default base is taken against")
    parser.add_argument("--tip", default="HEAD", help="tip commit (default: HEAD)")
    parser.add_argument("--repeats", type=int, default=DEFAULT_REPEATS,
                        help=f"runs per side, at least 3 (default {DEFAULT_REPEATS})")
    parser.add_argument("--timeout-ms", type=int, default=None,
                        help=f"{TIMEOUT_ENV} for the harnesses (default {DEFAULT_TIMEOUT_MS}; "
                             f"{POST_DEFAULT_TIMEOUT_MS} with --post-landing)")
    parser.add_argument("--node-path", default=None,
                        help="NODE_PATH holding playwright (default: searched)")
    parser.add_argument("--only", action="append", default=[], metavar="HARNESS",
                        help="judge only this harness file (repeatable); a subset "
                             "is a development check, the landing check runs all")
    parser.add_argument("--tip-only", action="store_true",
                        help="run the tip alone and report its green count per harness; "
                             "no base, so no regression verdict")
    parser.add_argument("--quarantine", action="store_true",
                        help=f"run only the tip's quarantined harnesses ({QUARANTINE_FILE}), "
                             "tip-only; never a landing receipt")
    parser.add_argument("--receipts", type=Path, default=None,
                        help="receipt root override (default: the sweep receipts dir)")
    parser.add_argument("--post-landing", action="store_true",
                        help="the delayed sweep's run on a landed tip: every harness once, "
                             "no base, no repeat, capped by --budget-s, compared with each "
                             "harness's last post-landing measurement (claunch-rq1x6)")
    parser.add_argument("--budget-s", type=int, default=DEFAULT_BUDGET_S,
                        help=f"--post-landing wall-clock cap in seconds "
                             f"(default {DEFAULT_BUDGET_S})")
    parser.add_argument("--confirm-repeats", type=int, default=DEFAULT_CONFIRM_REPEATS,
                        help="--post-landing: runs of each pass-to-fail candidate on the "
                             "tip it last passed on and on this tip; regressed only when "
                             "the first all pass and the second all fail; 0 reports every "
                             f"candidate unchecked (default {DEFAULT_CONFIRM_REPEATS}, "
                             "claunch-1u6u6.2)")
    parser.add_argument("--confirm-budget-s", type=int, default=DEFAULT_CONFIRM_BUDGET_S,
                        help="--post-landing: wall-clock cap of all reruns together, never "
                             "more than what --budget-s has left; a candidate it cuts off "
                             f"stays unstable (default {DEFAULT_CONFIRM_BUDGET_S})")
    parser.add_argument("--idle-wait-s", type=int, default=DEFAULT_IDLE_WAIT_S,
                        help="--post-landing: the longest wait, before asking for the "
                             "grant, for a window no sweep holds and nothing queues for; "
                             "past it the run is cannot_tell with no harness run; an "
                             "unreadable window status is not waited on "
                             f"(default {DEFAULT_IDLE_WAIT_S}, claunch-1u6u6.3)")
    parser.add_argument("--priority", type=int, default=0,
                        help="test window priority (negative: background)")
    args = parser.parse_args(argv)
    if args.timeout_ms is None:
        args.timeout_ms = POST_DEFAULT_TIMEOUT_MS if args.post_landing else DEFAULT_TIMEOUT_MS

    if args.post_landing:
        if args.base or args.only or args.tip_only or args.quarantine:
            print("cannot tell: --post-landing runs the tip's harnesses once; drop "
                  "--base / --only / --tip-only / --quarantine", file=sys.stderr)
            return EXIT_CANNOT_TELL
        if args.budget_s <= 0 or args.timeout_ms <= 0:
            print("cannot tell: --budget-s and --timeout-ms must be positive",
                  file=sys.stderr)
            return EXIT_CANNOT_TELL
        if args.confirm_repeats < 0 or args.confirm_budget_s < 0 or args.idle_wait_s < 0:
            print("cannot tell: --confirm-repeats, --confirm-budget-s and --idle-wait-s "
                  "must not be negative", file=sys.stderr)
            return EXIT_CANNOT_TELL
        try:
            repo = Path(_git(Path(args.repo), "rev-parse", "--show-toplevel"))
            tip = _git(repo, "rev-parse", "--verify", f"{args.tip}^{{commit}}")
        except LookupError as exc:
            print(f"cannot tell: {exc}", file=sys.stderr)
            return EXIT_CANNOT_TELL
        return run_post_landing(args, repo, tip, side_runner)

    if args.repeats < 3:
        print(f"cannot tell: --repeats {args.repeats} is below 3; one or two runs "
              f"are what this job replaces", file=sys.stderr)
        return EXIT_CANNOT_TELL
    if args.timeout_ms <= 0:
        print(f"cannot tell: --timeout-ms {args.timeout_ms} is not positive", file=sys.stderr)
        return EXIT_CANNOT_TELL
    if args.quarantine and (args.only or args.tip_only):
        print("cannot tell: --quarantine picks its own harnesses and runs the tip "
              "alone; drop --only / --tip-only", file=sys.stderr)
        return EXIT_CANNOT_TELL
    tip_only = args.tip_only or args.quarantine

    try:
        repo = Path(_git(Path(args.repo), "rev-parse", "--show-toplevel"))
        tip = _git(repo, "rev-parse", "--verify", f"{args.tip}^{{commit}}")
        base = (
            _git(repo, "rev-parse", "--verify", f"{args.base}^{{commit}}") if args.base
            else _git(repo, "merge-base", args.target, tip)
        )
        tip_tree = _git(repo, "rev-parse", f"{tip}^{{tree}}")
        base_tree = _git(repo, "rev-parse", f"{base}^{{tree}}")
    except LookupError as exc:
        print(f"cannot tell: {exc}", file=sys.stderr)
        return EXIT_CANNOT_TELL
    if base == tip:
        print(f"cannot tell: base and tip are the same commit ({tip[:12]}); "
              f"there is no change to judge", file=sys.stderr)
        return EXIT_CANNOT_TELL
    try:
        if _git(repo, "status", "--porcelain", "--untracked-files=no"):
            print("NOTE: this checkout has uncommitted changes; the job measures "
                  f"the committed tip {tip[:12]} only.", file=sys.stderr)
    except LookupError:
        pass

    node_path = find_node_path(args.node_path, dict(os.environ), Path.home())
    if node_path is None:
        print("cannot tell: no NODE_PATH resolves playwright -- every harness would "
              "skip. Pass --node-path <node_modules holding playwright>.",
              file=sys.stderr)
        return EXIT_CANNOT_TELL

    base_has = declared_harnesses(repo, base)
    tip_has = declared_harnesses(repo, tip)
    if not tip_has:
        print(f"cannot tell: no tests/web/*_browser.cjs at tip {tip[:12]}", file=sys.stderr)
        return EXIT_CANNOT_TELL
    if args.only:
        unknown = sorted(set(args.only) - set(tip_has))
        if unknown:
            print(f"cannot tell: --only names no harness at tip {tip[:12]}: "
                  f"{', '.join(unknown)}", file=sys.stderr)
            return EXIT_CANNOT_TELL
        tip_has = sorted(set(args.only))
        base_has = [h for h in base_has if h in tip_has]
    # The harnesses handed to pytest by name; empty means "every harness".
    # Kept apart from args.only so that leaving quarantined harnesses out does
    # not turn the landing receipt into a subset one.
    run_only: List[str] = list(args.only)
    excluded: List[str] = []
    added: List[str] = []
    removed: List[str] = []
    if args.quarantine:
        tip_has = sorted(set(quarantined_at(repo, tip)) & set(tip_has))
        if not tip_has:
            print(f"browser job: no harness is quarantined at tip {tip[:12]} "
                  f"({QUARANTINE_FILE}); nothing to run")
            return EXIT_OK
        base_has = []
        run_only = list(tip_has)
    elif not args.only:
        excluded, added, removed = quarantine_split(
            quarantined_at(repo, base), quarantined_at(repo, tip), tip_has)
        if excluded:
            tip_has = [h for h in tip_has if h not in excluded]
            base_has = [h for h in base_has if h not in excluded]
            run_only = list(tip_has)
            print(f"quarantined at base and tip, not judged: {', '.join(excluded)}",
                  flush=True)
        if added:
            print(f"quarantined by the tip only, judged: {', '.join(added)}", flush=True)
        if not tip_has:
            print(f"cannot tell: every harness at tip {tip[:12]} is quarantined",
                  file=sys.stderr)
            return EXIT_CANNOT_TELL
    budgets = {"tip": args.timeout_ms,
               "base": side_budget(repo, base, args.timeout_ms)}
    comparable = tip_only or budgets["base"] == budgets["tip"]
    if not comparable:
        print(f"NOTE: base {base[:12]} has no {BUDGET_MODULE}; its harnesses wait "
              f"{LITERAL_BUDGET_MS} ms while the tip's wait {args.timeout_ms} ms. The "
              f"base/tip comparison is across different budgets: cite the tip's green "
              f"count, and name the mismatch beside any verdict.", file=sys.stderr)
    if tip_only:
        base_has = []
    print(f"browser job: base {base[:12]} vs tip {tip[:12]}, {len(tip_has)} harness(es), "
          f"{args.repeats} run(s) per side, {TIMEOUT_ENV}={args.timeout_ms}, "
          f"NODE_PATH={node_path}", flush=True)

    try:
        grant = test_window.acquire(
            WINDOW_CLASS,
            label=(f"browser_job.py ({len(tip_has)} harnesses x {args.repeats} x "
                   f"{1 if tip_only else 2})"),
            workers=WINDOW_WORKERS,
        )
    except test_window.WindowUnavailable as exc:
        print(f"cannot tell: no test window: {exc}", file=sys.stderr)
        return EXIT_CANNOT_TELL
    started = datetime.now(timezone.utc)
    dest = receipt_path(repo, tip_tree, args.receipts, subset=bool(args.only),
                        tip_only=args.tip_only, quarantine=args.quarantine)
    partial = dest.with_name(dest.stem + ".partial.json")

    def record_run(label: str, side: dict) -> None:
        try:
            partial.parent.mkdir(parents=True, exist_ok=True)
            done = json.loads(partial.read_text(encoding="utf-8")) if partial.exists() else {}
        except (OSError, ValueError):
            done = {}
        done.update({"kind": "browser_job_partial", "base": base, "tip": tip,
                     "tree": tip_tree,
                     "timeout_ms": args.timeout_ms, "only": sorted(args.only),
                     "updated_at": datetime.now(timezone.utc).isoformat()})
        done.setdefault("sides", {})[label] = side
        try:
            partial.write_text(json.dumps(done, indent=2, sort_keys=True) + "\n",
                               encoding="utf-8")
        except OSError as exc:
            print(f"WARNING: could not write {partial}: {exc}", file=sys.stderr)

    try:
        sides = {"base": {"commit": base, "runs": [], "exit_codes": [], "seconds": 0.0}}
        order = (("tip", tip),) if tip_only else (("base", base), ("tip", tip))
        for label, commit in order:
            try:
                sides[label] = side_runner(
                    repo, commit, label, repeats=args.repeats, timeout_ms=args.timeout_ms,
                    node_path=node_path, workers=grant.advisory_n,
                    base_env=grant.child_env(), only=tuple(run_only),
                    on_run=record_run,
                )
            except LookupError as exc:
                print(f"cannot tell: no worktree at {label} {commit[:12]}: {exc}",
                      file=sys.stderr)
                return EXIT_CANNOT_TELL
        window = grant.receipt()
    finally:
        grant.release()
    finished = datetime.now(timezone.utc)

    harnesses = per_harness(sides["base"], sides["tip"], args.repeats, base_has, tip_has)
    if tip_only:
        for row in harnesses.values():
            if row["verdict"] != CANNOT_TELL:
                row["verdict"] = TIP_ONLY
    verdicts = {h: r["verdict"] for h, r in harnesses.items()}
    code = overall_exit(verdicts)
    tally = {v: sum(1 for x in verdicts.values() if x == v)
             for v in (REGRESSION, PASS, UNSTABLE, CANNOT_TELL)}
    if tip_only:
        tally[TIP_ONLY] = sum(1 for x in verdicts.values() if x == TIP_ONLY)
    tip_all_green = sum(1 for r in harnesses.values() if r["tip_green"] == args.repeats)
    verdict = {EXIT_OK: "ok", EXIT_REGRESSION: REGRESSION,
               EXIT_CANNOT_TELL: CANNOT_TELL}[code]

    fell_back = {k: connect_failures(v) for k, v in sides.items()}
    warning = connect_warning(sum(n for n in fell_back.values() if n))
    receipt = {
        "kind": "browser_job",
        "verdict": verdict,
        "exit_code": code,
        # The key is the tip's tree; the commits are recorded here.
        "key": "tree",
        "tree": tip_tree,
        "base_tree": base_tree,
        "base": base,
        "tip": tip,
        "repeats": args.repeats,
        "timeout_ms": args.timeout_ms,
        # A subset is a development check; only an empty list is the landing one.
        "only": sorted(args.only),
        "tip_only": tip_only,
        # claunch-s2vtp: a --quarantine run is never the landing receipt.
        "quarantine_run": args.quarantine,
        # Left out because base AND tip quarantine them; added by the tip
        # (judged anyway); taken off by the tip (judged as usual).
        "quarantine_excluded": excluded,
        "quarantine_added": added,
        "quarantine_removed": removed,
        # Different budgets make the comparison weak: a regression is still a
        # base green at the SHORTER budget, but unstable/pass say little.
        "budgets_ms": budgets,
        "comparable": comparable,
        "tip_all_green": tip_all_green,
        "node_path": node_path,
        "rule": {"regression": f"base >= {regression_floor(args.repeats)}/{args.repeats} "
                               f"and tip 0/{args.repeats}",
                 "pass": f"base and tip {args.repeats}/{args.repeats}",
                 "unstable": "otherwise (not a failure)"},
        "tally": tally,
        "cannot_tell": {h: r["cannot_tell"] for h, r in harnesses.items()
                        if r.get("cannot_tell")},
        "harnesses": harnesses,
        "sides": {k: {"exit_codes": v["exit_codes"], "seconds": v["seconds"]}
                  for k, v in sides.items()},
        # claunch-0azlx.3: {side: count}; None = that side's junit did not say.
        "connect_failures": fell_back,
        "connect_warning": warning,
        "window": window,
        "session": os.environ.get("CLAUNCH_SESSION", "worker"),
        "started_at": started.isoformat(),
        "finished_at": finished.isoformat(),
    }
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    try:
        partial.unlink()                  # the full receipt supersedes it
    except OSError:
        pass

    for harness, row in harnesses.items():
        if row["verdict"] == PASS:
            continue
        base_txt = "-" if row["base_green"] is None else f"{row['base_green']}/{args.repeats}"
        print(f"  {row['verdict']:<11} {harness}: base {base_txt}, "
              f"tip {row['tip_green']}/{args.repeats}")
    print(f"tip at {args.timeout_ms} ms: {tip_all_green}/{len(harnesses)} harness(es) "
          f"green in all {args.repeats} runs")
    kinds = {"timeout": 0, "other": 0}
    for row in harnesses.values():
        for kind in row.get("tip_failure_kinds", []):
            kinds[kind] += 1
    print(f"tip failures by kind (harnesses): timeout {kinds['timeout']}, "
          f"other {kinds['other']}")
    if not comparable:
        print(f"budgets differ: base {budgets['base']} ms, tip {budgets['tip']} ms")
    if warning:
        print(warning)
    print(f"verdict: {verdict} -- " + ", ".join(f"{v} {n}" for v, n in tally.items()))
    print(f"receipt: {dest}")
    print(f"exit: {code}")
    return code


if __name__ == "__main__":
    _exit_on_sigterm()
    raise SystemExit(main())
