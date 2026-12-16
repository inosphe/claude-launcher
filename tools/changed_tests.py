"""Run the tests this branch's change can actually affect -- and only those.

``improv-worker``'s review step says, and has always said, that the worker
runs a *simplified* suite and that "the full sweep is not run here -- it is
long enough to block the round, and the rule of this formation is that the
leader runs it once per batch at integration time."

The project layer armed that step with
``pytest tests -q -m "not worktree" -n 8`` -- 1450 of the suite's 1558 tests.
The prose said "not the full sweep" and the command ran 93% of it. Six
sessions ran it concurrently on leaving a step, which the same workflow file
warns about in as many words: "the least visible sweep is the least recorded
sweep."

It also produced a specific, repeated confusion. A worker on a clean branch
counts fewer tests than a leader sweeping a shared checkout that holds other
sessions' uncommitted files, and reads its own smaller number as *I broke
something*. That happened; the contaminated 1562 and the clean 1559 were both
circulating as "the reference number" before the axes were named.

So the worker's gate stops being a suite and becomes what the fast-tests
guidance says to run while iterating: only what the change can affect.

Selection, in two rules, both checkable by eye:

1. **A changed test module is selected.** If you touched ``tests/test_x.py``,
   it runs.
2. **A changed module pulls in its same-named test module.** If you touched
   ``src/.../mesh.py`` and ``tests/test_mesh.py`` exists, it runs; likewise
   ``tools/deploy_check.py`` and ``tests/test_deploy_check.py``. This is a
   convention, not a guarantee -- 47 of 107 source modules have a same-named
   test -- so it only ever *widens* the selection and never narrows it.

   The convention standing alone was the second hole this file grew, and it
   was measured four times before it was closed. ``daemon/cflow_clock.py`` has
   no ``tests/test_cflow_clock.py``, so a round that rewrote it selected
   **nothing** and exited 0; ten test modules import it. Three more rounds
   found the same shape on ``daemon/mesh.py`` (1 selected, 31 import it -- and
   ``test_mesh_wire.py``, which was not selected, held three real failures),
   ``daemon/screen.py`` (1 against 6) and ``cli_sessions.py`` (1 against 7).
   So rule 2 has two more halves, and both derive rather than remember:

   a. **2b -- whoever imports it.** :func:`importers` parses the test modules
      and selects the ones whose imports name the changed module. Direct
      imports only; :func:`importers` carries the measurement for why the
      transitive closure is not an option.
   b. **2c -- whoever names it.** :func:`mentioning`, rule 3a's text search,
      applied to python too. It is what catches a guard that pins a file by
      string rather than importing it -- ``test_delivery_contract`` keys a
      table on ``("cli_sessions.py", "_cmd_send_keys")`` and imports nothing.
      Dunder files are excluded, see :func:`_is_dunder`. 2c and 3a are one
      function, :func:`named_by`, which ``tools/related_surfaces.py`` asks
      as well.
3. **A changed file that is not python pulls in whatever guards it.** Rules 2
   and 2b need a python module to follow, so without this a round that edits
   only workflow yaml selects nothing -- even though several test modules
   exist for exactly those files. Two halves:

   a. any test module whose source *refers to the file* (a test that pins a
      yaml names it in order to load it) -- by stem when the stem looks like
      a filename, by full basename otherwise, see :func:`needle`, and
   b. the few that find it by globbing its directory, or drive it across a
      language boundary, and so never name it: :data:`EXPLICIT_GUARDS`.

   Rule 3 arrived in two goes, and the second one is the lesson. It was
   first written as a hand-kept list of the guarding tests -- and that list
   was wrong on its first outing, missing ``test_cflow_window``, whose
   assertion about the leader's sweep gate the very same round had broken.
   The gate passed; a full sweep found the regression. A relationship that
   is written down in the files should be read out of the files, so 3a reads
   it, and 3b is kept as small as the cases 3a genuinely cannot see.

**A selection that is not empty can still be missing the module that
matters**, and that is the one failure none of the devices below sees: they
all ask whether the selection came back *empty*. ``cli_sessions.py`` selects
nine test modules and not ``test_daemon_wedge``, which is the one that guards
it, because ``test_daemon_wedge`` imports ``claude_launcher.cli`` and ``cli``
is what imports ``cli_sessions`` -- one hop past rule 2b. A red batch landed
through exactly that (``claunch-uf7m``). :func:`reached_indirectly` names those
modules without running them, in both directions a hop can take: through
``src``, and from a changed *test* module to another test that imports it by
name (``claunch-d8scd.1``). Widening the rule to select them was measured
and costs a median 26 of 119 modules against the current 3.

**A path no rule can map is reported, never passed over** --
:func:`unmapped`, derived from :func:`map_one` so that it cannot answer
differently from the selection. An empty selection must be able to mean "I
could not tell" instead of "there is nothing", and for python it could not:
``unmapped`` skipped every ``.py`` on the grounds that rules 1 and 2 owned
them, while rule 2 only speaks when a same-named test happens to exist. A
source module without one was selected by nothing and reported by nothing. A
batch landed three red modules through that gap and two more batches shipped
on top before a bisect found them; :func:`map_one` carries the case.

Changes are read against the merge base with ``--base`` (default ``master``),
plus anything uncommitted, so the gate covers work that is staged, committed,
or still in the working tree. ``--base auto`` reads the branch's upstream
instead of a fixed ref, which is what a worker stacked on an integration
branch needs: measured against master such a branch counts the entire batch
as its own change, and three sessions in one day measured that at 78-93% of
the suite -- the sweep this gate exists not to be. An upstream that is only
this branch's own remote copy is not such a branch and is skipped, because
measuring against it counts everything unpushed as this round's change. See
:func:`resolve_base`.
The runner's own scratch lock is not counted as a change; see
:data:`RUNNER_LOCK_RE`.

**Selecting nothing is a pass, not a failure.** A round can legitimately
change only prose, workflow yaml, or docs -- a real one landed on the day
this was written, editing three yaml files and no tests at all. Making that
red would push workers to fake a test edit to get through the gate. What
stands behind an empty selection is the step's ``done_when``, which asks the
worker for numbers and scenarios in its report; this file's job is to make
sure that whatever *was* touched is green, not to be the whole review.

**The same tree is judged once.** Before running anything the gate hashes the
content pytest is about to read (:func:`worktree_tree` -- the working tree,
not ``HEAD``, because uncommitted work is the point of this tool) and looks
for a green receipt filed under that hash *and* this selection. If one is
there it prints what it stood on and runs nothing; when it does run, it
leaves the receipt behind.

Between that lookup and the run sits the test window, and the wait can last
up to its cap (``window_max_wait``, 5400 s by default). So the hash the receipt is filed under is taken
again *after* the window is granted: a commit made during the wait would
otherwise leave a green receipt for a tree the run never read, which is the
false green ``--check`` carries to the next session (claunch-1cn7l). The
reuse decision is not remade there -- standing on a receipt starts no run --
and a tree that cannot be measured after the wait leaves no receipt at all.

The selection is read the same way and for the same reason. It is derived
from the change before the wait, so a test module committed in the wait was
missing from the run *and* from the receipt filed under the new tree: the
tree was right and the module list was the old one, which is the harder
half to notice (claunch-s8o59). When the tree moved, the change and the
selection are derived again from it and the run uses that list; when it did
not move the derivation is skipped, because the selection is a function of
the change and the checkout and an unmoved tree cannot have moved it. A
re-derivation that comes back empty ends the gate without running pytest --
an empty path list is not "run nothing" to pytest, it is "run everything".

The file name carries those two. Two more elements of the key live in the
receipt body (:data:`REUSE_FIELD`): the merge base the selection was derived
from, and the interpreter and installed packages pytest runs under
(:func:`environment_identity`). A receipt is reused only when all four are
equal; a missing or unmeasurable element counts as different, and the refusal
names the element (:func:`reuse_mismatch`). Receipts filed before these
fields existed are not reused to skip a run, and ``--check`` still reads them
with a note that they carry no base or environment.

That is the largest measured waste in a worker's round, and it is not an
estimate. s150 ran sixteen modules by hand in 578s and the same round's gate
ran the same selection over the same tree again for 656s. s147 ran one
fourteen-module selection five times in a single round. s144 saw the same
doubling. The mechanism to stop it was already in ``tools/sweep.py``
(``find_receipt_by_tree``, keyed by tree so a different sha with identical
content is the same verdict) and this file simply did not call it -- ``grep
receipt tools/changed_tests.py`` returned nothing.

Three things make the reuse safe, and each is load-bearing:

* **The key is the tree, and the tree includes uncommitted files.** A sweep
  can key by commit because it refuses to run on a dirty checkout; this gate
  exists to judge dirty checkouts, so the dirt has to be *inside* the key
  instead of excluded from it. Any edit changes the hash and the receipt no
  longer answers.
* **The key includes the selection.** Same tree, fewer modules, is a
  different verdict and must not stand in for a larger one (``claunch-p5n``).
* **Only green carries over**, by ``sweep.is_green``, so the two gates cannot
  drift on what green means. A red receipt is not a verdict to launder and
  not a reason to refuse to re-run either: the fix loop needs the re-run, and
  the moment the fix is typed the tree is different anyway.

And the premise underneath both gates -- that no test can tell two same-tree
commits apart -- stopped being a hand-grepped sentence:
``tests/_repo_history_guard.py`` refuses a read of this repository's HEAD or
refs at the ``subprocess`` call that makes it.

``--check`` reads the receipt and never runs. That is the door for a
**peer reviewer**, who is a different session, past its own intake scan, and
whose confirming run would therefore be concurrent load that no scan counted
-- which is where two sessions have already met xdist node-down and OSError
22 and come away with no verdict at all. A reviewer reads the receipt, or
abstains; either is cheaper than a run nobody budgeted.

What the reviewer has to stand on for that to work is the *same content*, and
the key says so rather than trusting it: a clean checkout of the author's
commit hashes to what the author's gate hashed, and anything uncommitted on
either side hashes to something else and abstains. That is the right answer,
not a limitation -- a reviewer looking at a different tree than the one that
was judged has no verdict, and should say so.

**Both caveats are stated either way.** "Nothing went unmapped" and "nothing
sits one hop out" are printed as lines rather than left as absent blocks,
because an absent block also means "this build has no such check" -- and the
two readings are the difference between a swept axis and one nobody ran. The
gate exists to keep exactly that pair apart, so it should not reproduce it in
its own output.

**stdout carries the verdict and its caveats; stderr carries only this
tool's own trouble.** See :data:`STREAMS`, which ``--help`` prints. The two
caveats -- paths no rule could map, and modules one hop past rule 2b -- are
the part a landing request has to quote, so they go where the answer goes.

That holds for every exit code, and the rule was written wrong the first time:
both of ``CANNOT_TELL``'s paths were on stderr, so an abstaining ``--check``
put its *selection* on stdout and its reason for abstaining on the other
stream -- and its own green twin, ``green receipt for tree ...``, was already
on stdout. One verdict split across two streams by outcome. A procedure
reading stdout alone saw a healthy-looking selection line and exit 2 with
nothing to say why (merger-r5, 2026-08-27, measured on ``54f537b``).

Exit codes match ``tools/deploy_check.py``: 0 = the selected tests passed (or
there were none), 1 = they failed, 2 = could not tell -- which is what
``--check`` returns when no receipt answers, because "nobody has run this"
and "this is fine" are the two things a gate must never spell the same way.

A red run is not yet a verdict about this change (``claunch-wuaup``). Before
the gate says 1 it runs the same selection once more at the merge base, in a
throwaway worktree, and splits the failing node ids in two: the ones that fail
there too are *preexisting* and the rest are *new*. Only new failures make the
exit status 1; the preexisting ones are printed and written into the receipt
(``preexisting``, ``new_failures``, ``base_commit``) so the round reports them
instead of looping on them. The measured case: 21 Windows-only failures on
master ``2ba6082a`` (``claunch-mli4r``) entered a selection, the fix loop could
not end, and a person had to decide by hand to drop three modules and re-run
-- by a pytest command that left no receipt. ``--no-compare-base`` turns the
second run off. ``--deselect``/``--known-failures`` leave tests out on
purpose, and say so in the receipt, which is where a hand-run pytest left
nothing. ``--include`` is the same fact in the other direction: a module the
caller needs run that the diff cannot reach is named on the command line, and
the receipt's ``selection`` -- and so its key -- is the widened list. The
round that asked for it ran the tree axis (``tests/test_tree_isolation.py``)
beside the gate by hand, because no change touches it, and that run left no
receipt (``claunch-23r7d.1``). A path that is not a file in this checkout is
refused before anything runs: a selection quietly smaller than what was asked
for is the false green this file is about.

What ``--include`` adds is told apart from what the diff found. A module the
command line names *and* the diff already reached was derived from the change;
recording it as ``--include`` would tell the next reader there is no change
behind it (``claunch-23r7d.1.1``). So the receipt's ``included`` is the part
of the command line the diff did not reach, and the printed line counts that
part -- the selection itself is the union either way, so the key does not move.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

# A gate runs the tree it is checking. This checkout's ``src`` goes in front of
# every installed copy, so the ``claude_launcher`` imports below resolve HERE --
# whatever the worktree's .venv holds (``uv run --no-sync`` promises never to
# populate it) and whatever else on the path answers to the same name.
# Pinned by tests/test_gates_run_this_checkout.py.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claude_launcher import config, pytest_basetemp, test_tiers, test_tree, test_window
from claude_launcher.gates import integration_target


def _load_sweep():
    """``tools/sweep.py``, by path -- ``tools`` is not on ``pythonpath``.

    Imported rather than copied because a receipt is a *format*, and
    ``sweep.py`` says in as many words why its two halves live in one file:
    "a format split across two files drifts". This is a third half, so it
    borrows the same ``repo_key``/``receipts_dir``/``is_green``/``parse_counts``
    instead of growing its own opinion about any of them.
    """
    spec = importlib.util.spec_from_file_location(
        "sweep", Path(__file__).resolve().parent / "sweep.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sweep = _load_sweep()

CANNOT_TELL = 2

#: Which stream carries what, printed by ``--help`` because a reader who
#: keeps only one of them reads the other's contents as "none".
#:
#: A landing procedure that split the streams to avoid a pipe was reading
#: ``out.txt`` alone and treating ``err.txt`` as discardable -- reasonably, on
#: the evidence, since the only thing that had ever been in it was uv's
#: ``VIRTUAL_ENV`` line. Both of this gate's caveats were on the discarded
#: side, and the caveat the leader now requires a landing request to quote is
#: one of them. Unread and absent spell the same, which is this file's whole
#: subject (worker-select / merger-r5, 2026-08-27, ``claunch-a9t``).
STREAMS = """\
streams: stdout carries the verdict and every caveat on it -- for all three
exit codes. That is the selection, the pytest command, the paths no rule could
map, the modules one hop out that were not selected, and both halves of what
--check answers (a green receipt, or why it is abstaining). stderr carries only
this tool's own trouble, which never decides the exit code: a receipt it could
not read or write, a working tree it could not hash, an old basetemp it pruned.
Read stdout to learn what the gate did and did not cover; a procedure that
keeps only stdout loses nothing it needs.
"""

#: What ``--base`` falls back to when nothing better is known. The value is the
#: shared rule's (``gates/integration_target.py``), which ``tools/merge_ready.py``
#: and ``claunch gate abandoned-pr`` fall back to as well (claunch-05d2q.1).
DEFAULT_BASE = integration_target.DEFAULT_TARGET

#: ``--base auto``: ask git for the branch this one integrates into instead of
#: pinning one -- which is not the same as asking for the upstream, since a
#: branch's own remote copy is an upstream and is no such branch. See
#: :func:`resolve_base`.
BASE_AUTO = "auto"

#: Parallelism is bounded by how little there is to do. Each xdist worker
#: costs a process spawn, and spawning eight of them to run one module is
#: slower than not spawning them: this suite's cost is processes, not CPU.
#: One module runs serially; more scale to a ceiling of four, well under the
#: measured n=8 optimum for the *whole* suite, because several of these run
#: concurrently across sessions.
MAX_WORKERS = 4
#: A targeted selection this large waits up to WIDE_WAIT seconds for its full
#: width before it takes what is free (claunch-xavjh.9): a 268-module run
#: granted one worker at a busy moment kept that one worker for 40+ minutes,
#: since a grant's width does not grow after it is made.
WIDE_SELECTION = 20
WIDE_WAIT = 120.0

#: Rule 3b: guards that rule 3a provably cannot find, because the reference
#: it would grep for is not there to grep. Two shapes so far:
#:
#: * The test discovers the file by globbing its directory and so never
#:   writes its name (``test_sync_project_layer`` and the workflow layers).
#: * The file is not python at all and its guard drives it from the other
#:   side of a language boundary. ``test_web_topology`` boots ``app.js``
#:   against a stub browser and runs ~40 ``tests/web/*_check.js`` files; no
#:   python imports the asset, so nothing links them but this line.
#:
#: Keep this table small, and add to it only when 3a demonstrably cannot see
#: the pair. The first version of rule 3 was a hand-written list of *all* the
#: guarding tests and was wrong both ways on its first outing -- it named two
#: tests that do not touch the workflows and missed five that do, one of them
#: the test whose assertion that same round had broken. That regression went
#: through the gate; a full sweep found it. So the default is to derive, and
#: this is the documented exception list.
EXPLICIT_GUARDS = (
    (
        ("src/claude_launcher/workflows/", ".claunch/workflows/"),
        (
            "tests/test_sync_project_layer.py",
            # Same shape as its neighbour and missed for eleven rounds:
            # test_project_layer_override globs `.claunch/workflows/*.yaml`
            # (line 382) rather than naming a workflow, so rule 3a has no
            # reference to grep and rule 2 has no same-named module. It is the
            # test that decides what an override's `verify:` may be -- that it
            # calls a file in this checkout rather than a binary off PATH, and
            # that it does not run a test suite -- so a round that adds or
            # rewrites an override was landing with that rule unchecked.
            # Measured on the round that added merge.yaml under both workflow
            # directories: two changed paths, one module selected, and this
            # one not among them (claunch-0fqk).
            "tests/test_project_layer_override.py",
        ),
    ),
    (
        ("src/claude_launcher/web/static/", "tests/web/"),
        ("tests/test_web_topology.py",),
    ),
    (
        # The gate tools import this module, and test_gates_run_this_checkout
        # loads them in a subprocess (`python -S`), so no python import or
        # name links the two. PR #308 added a yaml-pulling import here, the
        # preview selection omitted that test, and three gates failed to load
        # in the deferred sweep (claunch-8x0xw).
        ("src/claude_launcher/pytest_basetemp.py",),
        ("tests/test_gates_run_this_checkout.py",),
    ),
    (
        # No same-named module and no test names the file: cflow2/relocate.py
        # is exercised through SessionManager.migrate, whose tests live here
        # (the slot-move tests landed with it, claunch-51gyl).
        ("src/claude_launcher/cflow2/relocate.py",),
        ("tests/test_migrate_session.py",),
    ),
)

#: ``uv run`` is how every gate in this repository is invoked, and while it
#: holds the project lock it writes a zero-byte ``uv-<hash>.lock`` into the
#: project root. It is untracked, so ``ls-files --others`` counts it as a
#: changed path and the gate then warns that a file *its own launcher* made
#: one second ago is guarded by no test.
#:
#: Measured by worker-64hs (2026-08-27, ``claunch-uv-lock-counted-as-changed-
#: path-62yg``): the same tree at the same base read **4** changed paths under
#: ``uv run`` and **3** under ``.venv/Scripts/python.exe``, the warning present
#: in the first and absent in the second. It reproduces on a checkout that
#: ``git status --porcelain`` calls clean, and deleting the file does not help
#: -- the next ``uv run`` writes another one.
#:
#: The cost of leaving it in is not a wrong selection (no test maps to it
#: either way) but a warning that is always there. The warning's next line
#: tells the reader to check the path by hand and consider asking for a full
#: sweep, and a warning that fires every single run stops being read -- which
#: is the state a genuinely unguarded path would arrive into.
#:
#: Only this one shape is dropped, and only at the root. Untracked files stay
#: in the changed set otherwise: a test module written this round and not yet
#: added is exactly an untracked file, and is the case :func:`changed_paths`
#: was widened to catch.
RUNNER_LOCK_RE = re.compile(r"^uv-[0-9a-f]+\.lock$")

#: Shortest stem :func:`needle` will search for on its own. Below this a stem
#: is not a reference, it is a substring -- ``app`` appears in most files in
#: this repository -- so the full basename is used instead.
MIN_STEM = 4


def _git(repo: Path, *args: str, env: Optional[dict] = None, raw: bool = False) -> str:
    # git writes UTF-8; the locale codec (cp949 here) would kill the reader
    # thread on a Korean path or subject and return partial output
    # (claunch-gds6-subprocess-decode-cp949-ja5ih). The two direct git calls
    # below read the same way.
    #
    # ``raw`` keeps the output unstripped: a ``-z`` listing is NUL-separated,
    # and ``strip`` would take a trailing path's last character apart with it
    # (or, for a path ending in whitespace, the whitespace itself).
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace", env=env,
    )
    if proc.returncode != 0:
        raise LookupError(
            f"git {' '.join(args)} failed in {repo}: "
            f"{proc.stderr.strip() or 'no output'}"
        )
    return proc.stdout if raw else proc.stdout.strip()


def _resolve_repo(explicit) -> tuple:
    """Which checkout to measure, and how we came to think so.

    The third gate to ask this, and the last to ask it properly.
    ``landed_check.py`` and ``merge_ready.py`` already route the question
    through :func:`claude_launcher.cflow.checkout.own_checkout`, and each of
    them says in its own docstring that the precedence lives there "so all
    three answers are decided in one place" -- while this file, the one that
    actually runs the tests, kept ``--repo`` defaulting to ``Path(".")``.
    Three was the count of gates, not of files doing it.

    What that default is, spelled out: the engine runs a ``verify`` with
    ``cwd`` set to the RUN's directory (``cflow/engine.py`` ``_run_verify``),
    and the run's directory is not this session's own tree whenever the run
    was keyed somewhere the session does not stand. ``cflow/checkout.py``
    detects exactly that shape and the engine attaches its warning to the
    payload -- without acting on it, which is what ``claunch-7sj`` recorded:
    "경고가 판정에 안 걸린다". Until this call, the diff, the selection and
    the suite were all about a tree the session is not editing, and the gate
    reported green about it.

    ``--repo`` wins outright, so tests and hand-runs are never at the mercy
    of a daemon. Every failure of the lookup falls back to the working
    directory, which is what this always did, so nothing that worked stops.
    """
    try:
        from claude_launcher.cflow import checkout

        where, how = checkout.own_checkout(explicit)
        return Path(where), how
    except Exception:
        # No package, no daemon, no managed session: the answer this gave
        # before the lookup existed.
        return Path(explicit or ".").resolve(), "named" if explicit else "run cwd"


def _toplevel(where: Path) -> Optional[str]:
    """The work tree ``where`` sits in, normalised for comparison; None outside one."""
    try:
        top = _git(where, "rev-parse", "--show-toplevel")
    except (LookupError, OSError):
        return None
    return os.path.normcase(str(Path(top).resolve())) if top else None


def foreign_cwd(repo: Path, how: str, cwd: Optional[Path] = None) -> Optional[Path]:
    """The work tree the caller stands in, when the session lookup chose another.

    The shape this names is the re-measure on a preview merge
    (``claunch-873ys``, earlier ``claunch-preview-remeasure-wrong-tree-lf5dn``):
    the worker builds ``<tmp>`` from the target, merges its branch into it,
    ``cd``s there and runs this gate with no ``--repo``. :func:`_resolve_repo`
    then answers with the session's own checkout, so the gate either reuses
    that tree's green receipt or re-runs that tree -- and both read as a
    green re-measure of the preview. Exit 0, no warning, measured twice
    (s704 2026-09-22, s875 2026-10-08).

    Only a WARNING, never a refusal, because the same shape is also the one
    the session lookup exists for: the engine runs a ``verify`` with ``cwd``
    set to the run's directory, which is a different work tree from the
    session's whenever the run was keyed somewhere the session does not stand
    (``claunch-7sj``). There the session's tree is the right answer and a
    non-zero exit would break the gate. A warning costs that path one
    paragraph of output, read only when the verify fails.

    Fires only for :data:`checkout.SESSION`: ``named`` is what the caller
    asked for, and ``run cwd`` measured the working directory already. A
    working directory outside any git work tree (a scratch directory) is not
    a competing tree and stays silent.
    """
    if how != "session":
        return None
    here = Path(cwd) if cwd is not None else Path.cwd()
    mine = _toplevel(here)
    if mine is None:
        return None
    if mine == _toplevel(repo):
        return None
    return Path(mine)


def resolve_base(repo: Path, base: str) -> tuple:
    """The ref to measure against, and how we came to think so.

    ``--base master`` is right for a branch cut from master and wrong for a
    branch cut from an integration branch, which is the shape this formation
    puts every worker in. Against master such a branch reads the whole batch
    as its own change: three sessions measured the same gate on the same day
    at 93/119 modules, 95/119 and 1945 tests in 221s, for rounds that had
    touched four to six files (``claunch-eghh``). The gate's own step forbids
    running the suite; with a fixed base the gate was how the suite got run.

    The branch a worker integrates into is not something the workflow file can
    write down -- it differs per worker and per round -- but it is something
    git records, under the name the alignment gate already reads:
    ``<branch>@{upstream}``, resolved by the shared rule
    :func:`claude_launcher.gates.integration_target.integration_target` that
    ``tools/merge_ready.py`` and ``claunch gate abandoned-pr`` call too
    (claunch-05d2q.1). Reading the same ref through the same function means the
    selection and the alignment check describe the same target instead of two.

    Not every upstream is an integration branch, though. ``master@{upstream}``
    resolves to ``origin/master``, which is not a branch master integrates
    into -- it is where master is pushed. Reading it as the axis makes the
    selection "everything the repository changed since the last push", and on
    this repository that measured **102 changed paths -> 114 modules** against
    an ``origin/master`` 110 commits behind the local branch, for a session
    that had committed nothing (``claunch-d4yo``, s262/s256/s259). Both
    remotes held the same commit, so no fetch reaches it.

    Git already records the difference, and it needs no threshold and no
    ancestry test. ``branch.<X>.merge`` is the ref on the far side that ``<X>``
    is paired with: ``refs/heads/<X>`` means the pairing is this branch's own
    remote copy, anything else names a different branch. Both alternatives
    were measured over all 285 local branches and both misread this repository:

    * ancestry ("upstream is an ancestor of HEAD") also catches three real
      stacked branches -- ``s127-7w7g-gate-dirty``, ``s127-qj03-doc-body`` and
      ``s217-wf-followup`` -- because a parent being an ancestor of its child
      is what a stack *is*.
    * a threshold on how far behind the upstream is separates them today
      (111 against 1-5) but makes the number the reason, and the number moves.

    ``branch.<X>.merge`` catches ``master`` alone and leaves all eleven
    stacked branches on their upstream.

    An upstream git named in bytes that are not utf-8 is none of these: it
    raises :class:`integration_target.UnreadableUpstream` and :func:`main`
    answers cannot tell (claunch-kmseh).

    Four answers, and two of them have to be loud:

    ``given``
        an explicit ``--base X``. Unchanged, and still the default.
    ``upstream``
        ``--base auto`` and the branch has one that names a different branch.
    ``self-tracking``
        ``--base auto`` and the upstream is this branch's own remote copy. That
        is a push destination, not something to measure against, so it falls
        back to master and says so -- otherwise the output reads ``vs master``
        with no way to tell that ``auto`` was even asked. Exit code unchanged.
    ``no-upstream``
        ``--base auto`` and it does not. Falling back to master is right for a
        branch cut from master and is the original defect for a stacked one,
        and nothing here can tell those apart -- so it falls back and says so,
        naming the one command that settles it. Exit code is unchanged: a
        missing upstream is a thing to fix, not a reason to refuse a verdict.
    """
    if base != BASE_AUTO:
        return base, "given"
    try:
        branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    except LookupError:
        return DEFAULT_BASE, "no-upstream"
    # The shared rule answers "no upstream" as an ordinary value, not a failure.
    target, how = integration_target.integration_target(repo, branch)
    if how == integration_target.UPSTREAM:
        # Same reason: a branch with no ``merge`` configured is an ordinary
        # answer, and reading it must not turn into a failure.
        # Strict utf-8 (claunch-kmseh): a pairing git wrote in bytes nobody
        # can read is not "no pairing" -- it raises like the upstream read
        # above, and main() reports cannot tell.
        argv = ["git", "-C", str(repo), "config", f"branch.{branch}.merge"]
        try:
            paired = subprocess.run(
                argv, capture_output=True, text=True, encoding="utf-8")
        except UnicodeDecodeError as exc:  # POSIX decodes in communicate()
            raise integration_target.UnreadableUpstream(
                f"git's branch.{branch}.merge is not utf-8: {exc}") from exc
        if paired.stdout is None:  # Windows: the reader thread died
            tail = (paired.stderr or "").strip().splitlines()[-1:] or [""]
            raise integration_target.UnreadableUpstream(
                f"git's branch.{branch}.merge is not utf-8 "
                f"(exit {paired.returncode}): {tail[0]}")
        if paired.stdout.strip() == f"refs/heads/{branch}":
            return DEFAULT_BASE, "self-tracking"
        return target, "upstream"
    return DEFAULT_BASE, "no-upstream"


def _status_changed_paths(repo: Path) -> List[str]:
    """Tracked changes and untracked files, from one ``git status``.

    The two questions ``diff HEAD`` and ``ls-files --others`` used to answer
    separately are one listing: a porcelain entry's ``X`` is index-vs-HEAD and
    its ``Y`` is worktree-vs-index, so any entry at all means the path differs
    from HEAD, and ``??`` is an untracked file. One process instead of two,
    which is the point (claunch-vkm3y): ``changed_paths`` runs on every gate
    and twice inside one (there is a late re-read, :func:`main`).

    ``--untracked-files=all`` because ``ls-files --others`` lists every file
    in an untracked directory while status's default folds the directory into
    one entry -- a new ``tests/pkg/test_x.py`` would otherwise arrive as
    ``tests/pkg/`` and name no test module.

    ``--no-renames`` because a rename reported as ``R`` is two NUL-separated
    paths and a rename reported as ``D``+``A`` is two entries; this parser
    reads entries only, so it is told to always get the second shape. It also
    keeps the *source* of a rename in the answer. ``diff --name-only HEAD``
    printed only the destination when git's rename detection fired, and both
    paths when a content edit stopped it from firing -- an answer that
    depended on similarity scoring. Both names are true (the old path is
    gone), and the wider reading is the one this function is allowed to err
    towards.

    ``-z`` so no path is quoted or escaped: a Korean filename arrives as
    itself, and a path with a newline or a trailing space survives. The
    move from ``diff --name-only`` also ends its C-quoting: with
    ``core.quotepath`` on (the default) that output quoted a non-ASCII path,
    and the quoted string named no file, so such a change was silently
    dropped from every selection.

    ``--no-optional-locks`` because plain ``status`` refreshes and writes the
    index. This gate only reads: it must not take a lock a person's git
    command is about to want, and it must not leave a rewritten index behind
    in a checkout it was asked to measure.
    """
    raw = _git(
        repo, "--no-optional-locks", "status", "--porcelain=v1", "-z",
        "--untracked-files=all", "--no-renames", raw=True,
    )
    return [entry[3:] for entry in raw.split("\0") if entry]


#: How far back re-arming git's racy-clean rule reaches. Thirty minutes
#: covers a round: the edits a gate is asked about are minutes old, and the
#: only files this makes git re-read are those modified inside the window.
#: Measured on the claunch checkout (2,132 files in the index): 14 ms for the
#: status call as it was, 45 ms with every entry inside the window racy (the
#: re-read is the cost, and it is per modified file). Re-arming for every
#: entry in the index (mtime 0) cost 0.5-1.3 s and bought nothing more
#: (claunch-i3af).
RACY_WINDOW_SECONDS = 30 * 60


def _git_index_path(repo: Path) -> Optional[Path]:
    """The index file of ``repo``, read rather than asked.

    ``git rev-parse --git-path index`` would be a process, and this function
    is called from the one place whose process count is the point
    (claunch-vkm3y). ``.git`` is a directory in an ordinary checkout and a
    one-line ``gitdir: ...`` file in a linked worktree -- the two shapes this
    repository's sessions run in -- so both are read here. Anything else
    answers ``None`` and the caller behaves as it did before this existed.
    """
    git = _git_dir(repo)
    return None if git is None else git / "index"


def rearm_racy_check(repo: Path) -> bool:
    """Make git re-read the files modified in the last :data:`RACY_WINDOW_SECONDS`.

    git answers "unchanged" from the index's cached ``(mtime, size)`` when
    both still match, and its only guard -- the racy-clean rule -- fires
    while an entry's cached mtime is *not older* than the index file's own
    mtime (``read-cache.c``, ``is_racy_timestamp``). So a checkout whose index
    was written in a later second than the entry trusts a rewritten file of
    the same size for good: ``git status`` never reports it, the edit is
    missing from :func:`changed_paths`, its modules are not selected, and the
    gate goes green over code it did not run (claunch-i3af; the same
    mechanism cost a wrong receipt key in claunch-vuta).

    Moving the index's mtime back re-arms the rule: every entry cached inside
    the window now looks racy, so the next git command re-hashes that file
    and the edit is seen. It costs no process -- ``os.utime``, not a git
    call -- and only files touched inside the window are re-read.

    **What it changes in the checkout** is one mtime on one file that git
    owns: ``.git/index``. Nothing is staged, no content and no blob changes,
    and the next ordinary git command that rewrites the index (a plain
    ``git status`` refreshes it) stamps it ``now`` again, which leaves the
    checkout exactly as git would have left it. Until then other readers of
    this checkout get the same benefit: ``sweep.py`` and ``merge_ready.py``
    reach the change scan through this module, so they read the armed state
    instead of the disarmed one.

    Bookkeeping, so it never fails the gate: a repository whose ``.git`` is
    not one of the two shapes above, or an index this cannot stat or write,
    is left alone and the caller gets the answer it got before this existed.
    """
    index = _git_index_path(repo)
    if index is None:
        return False
    cutoff = time.time() - RACY_WINDOW_SECONDS
    try:
        if not index.is_file() or index.stat().st_mtime <= cutoff:
            return False
        os.utime(index, (cutoff, cutoff))
    except OSError:
        return False
    return True


def changed_paths(repo: Path, base: str) -> List[str]:
    """Every path this branch touches: committed since the merge base, or not yet.

    Two sources, unioned. ``base...HEAD`` is the branch's own commits (three
    dots, so a base that moved ahead does not drag its commits in; git
    computes the merge base itself, which is why the separate ``merge-base``
    call is gone). :func:`_status_changed_paths` is everything else -- tracked
    but uncommitted, staged or not, plus new files that are not staged yet.
    A new test module is exactly that, and leaving it out would let the gate
    miss the tests the round just wrote.

    That is two git processes per call. It was four (``merge-base``, two
    diffs, one listing) until claunch-vkm3y; this function is called by every
    gate run and twice by one run, and the module that tests the gate spends
    most of its git processes here.

    ``core.quotepath=false`` on the diff for the same reason status reads
    ``-z``: a quoted path names no file.

    Then ``sweep.NON_CODE_ENTRIES`` comes off, which is why "touches" here
    means "touches code". The board (``.beads``) is the case that forced it:
    it is a tracked file every session on the checkout writes, so on the root
    checkout it is uncommitted essentially always, and it mapped to four
    modules -- ``test_beads_protocol``, ``test_cli_beads``, ``test_deploy_check``,
    ``test_sweep`` -- for a session that had committed nothing. Worse than the
    four is that they are not stable: the count for one tree moved 113 -> 114
    mid-measurement because another session wrote an issue while it was being
    read (``claunch-d4yo``). A gate whose selection depends on what a *different*
    session did to the board is not measuring this branch.

    ``sweep.py`` and ``tools/deploy_check.py`` already subtract the same set for
    the same reason, so this is the third tool applying one rule rather than a
    new one. Subtraction, not selection: an unrecognised path stays code, which
    errs towards running a module nobody needed rather than towards skipping the
    one that guarded the change.

    Silent, like ``RUNNER_LOCK_RE`` directly above and for the same reason: on
    the checkout where it fires it fires on every single run, and a warning
    that is always there stops being read.

    :func:`rearm_racy_check` runs first, before either git call: git's stat
    cache is asked about the same files this scan is, and an entry it trusts
    past its own second hides a change from every one of these sources
    (claunch-i3af).
    """
    rearm_racy_check(repo)
    out = set(
        _git(
            repo, "-c", "core.quotepath=false",
            # No ``--no-optional-locks`` here, and that is measured rather
            # than assumed: a three-dot diff is commit-to-commit, so it reads
            # neither the worktree nor the index -- armed at now - 1800, the
            # index's mtime and size came back untouched in 3 of 3 runs
            # (claunch-i3af review). The arming has to survive until the
            # status call, and that one is lock-free. If this ever becomes a
            # worktree diff, it needs the flag: a refresh there writes the
            # index at ``now`` and disarms the rule.
            "diff", "--name-only", f"{base}...HEAD",
        ).splitlines()
    )
    out.update(
        p for p in _status_changed_paths(repo)
        if not RUNNER_LOCK_RE.match(p)   # the runner's own scratch, see above
    )
    # git reports forward slashes on every platform, so the first path
    # component is all that has to be looked at.
    return sorted(
        p for p in out if p and p.split("/", 1)[0] not in sweep.NON_CODE_ENTRIES
    )


def _is_test_module(p: Path) -> bool:
    """``tests/test_x.py`` -- rule 1's shape, asked from two places."""
    return (
        p.parts[:1] == ("tests",)
        and p.name.startswith("test_")
        and p.name.endswith(".py")
    )


def _is_source(p: Path) -> bool:
    """``src/**.py`` / ``tools/*.py`` -- the paths rules 2, 2b and 2c speak for."""
    return p.suffix == ".py" and p.parts[:1] in (("src",), ("tools",))


def map_one(repo: Path, rel: str) -> List[str]:
    """The test modules **one** changed path maps to, by the rules above.

    :func:`select` is the union of this over the change and :func:`unmapped`
    is the paths for which it comes back empty. They read one mapping rather
    than keeping two, because for four rounds they kept two and the two did
    not agree.

    ``unmapped`` answered for python by assuming: ``if p.suffix == ".py":
    continue  # rules 1 and 2 own python``. Ownership needs rule 2 to always
    produce something, and rule 2 is a naming convention -- 54 of this
    repository's 102 source modules have no same-named test. Where the
    convention was absent the selection was empty *and* the report was silent,
    so the path appeared in neither half of the output. Nothing said the gate
    had not looked at it.

    That combination landed a red batch. ``bd87fdc`` changed
    ``cli_sessions.py``, which has no ``tests/test_cli_sessions.py``; the gate
    selected nothing for it and printed nothing about it; the batch carried
    three red modules and two further batches shipped on top before a bisect
    found them (``claunch-uf7m``). Rules 2b and 2c have since closed the
    *selection* half for that particular file -- seven test modules import it
    -- but they close it by convention too, and eight of this repository's
    source modules still map to nothing at all. This is what makes those eight
    audible.

    Deriving both halves from one mapping makes the silent case unreachable:
    a path either names test modules here, or it is reported. The mapping
    itself is :func:`map_one_rules`, which also says which rule spoke; this is
    its keys, so the receipt's ``selection_rules`` and the selection cannot
    disagree either (claunch-va4j5).
    """
    return sorted(map_one_rules(repo, rel))


#: Rule labels a receipt's ``selection_rules`` uses, in the docstring's
#: numbering. ``include`` is a module named by ``--include`` that no rule
#: reached.
RULE_SELF, RULE_TWIN, RULE_IMPORT, RULE_NAMED, RULE_GUARD, RULE_INCLUDE = (
    "1", "2", "2b", "2c/3a", "3b", "include",
)


def map_one_rules(repo: Path, rel: str) -> Dict[str, Set[str]]:
    """``{test module: {rule label}}`` for one changed path.

    The one mapping :func:`map_one` and :func:`select` read; a module that two
    rules reach carries both labels.
    """
    p = Path(rel)
    if _is_test_module(p):                                # 1
        return {rel: {RULE_SELF}} if (repo / rel).is_file() else {}
    picked: Dict[str, Set[str]] = {}

    def add(mods, rule: str) -> None:
        for m in mods:
            picked.setdefault(m, set()).add(rule)

    add(named_by(repo, rel), RULE_NAMED)                  # 2c / 3a
    if _is_source(p):
        twin = Path("tests") / f"test_{p.stem}.py"
        if (repo / twin).is_file():                       # 2
            add([twin.as_posix()], RULE_TWIN)
        mod = module_name(rel)                            # 2b
        if mod:
            add(importers(repo, mod), RULE_IMPORT)
    posix = p.as_posix()
    for prefixes, guards in EXPLICIT_GUARDS:              # 3b
        if posix.startswith(prefixes):
            add((g for g in guards if (repo / g).is_file()), RULE_GUARD)
    return picked


def select(repo: Path, paths: List[str]) -> List[str]:
    """The test modules those paths map to, by the rules in the docstring."""
    picked = set()
    for rel in paths:
        picked.update(map_one(repo, rel))
    return sorted(picked)


def selection_rules(
    repo: Path, paths: List[str], included: List[str] = ()
) -> Dict[str, List[str]]:
    """``{test module: sorted rule labels}`` for the receipt (claunch-va4j5).

    Its keys are :func:`select` of ``paths`` plus ``included``; a module
    ``--include`` named that the change also reached keeps only the change's
    labels, the way the receipt's ``included`` field counts it.
    """
    out: Dict[str, Set[str]] = {}
    for rel in paths:
        for mod, rules in map_one_rules(repo, rel).items():
            out.setdefault(mod, set()).update(rules)
    return with_includes({mod: sorted(rules) for mod, rules in out.items()}, included)


def with_includes(rules: Dict[str, List[str]], included=()) -> Dict[str, List[str]]:
    """``rules`` plus ``include`` for each included module no rule reached,
    sorted by module. ``main`` maps the change once and reads both the
    selection (the keys) and the receipt's field from that one answer."""
    out = dict(rules)
    for mod in included:
        out.setdefault(mod, [RULE_INCLUDE])
    return dict(sorted(out.items()))


def resolve_includes(repo: Path, include: List[str]) -> Tuple[List[str], Optional[str]]:
    """Modules named by ``--include``, checked before anything runs.

    The diff is one way to reach a module, and used to be the only one. Some
    modules belong to every round and touch the change nowhere: the tree axis
    (``tests/test_tree_isolation.py``) is run because the workflow asks for
    it, not because anything changed it, so it was run by hand beside the
    gate and the numbers never reached a receipt (``claunch-23r7d.1``,
    ``claunch-23r7d``).

    Returns ``(modules, problem)``. A path that is absolute, escapes the
    checkout or is not a file there is a ``problem``, never a skip: a
    selection quietly smaller than the one asked for is the false green this
    file is about, and the caller reads its run as covering what it named.
    """
    out: List[str] = []
    root = repo.resolve()
    for raw in include:
        rel = raw.strip().replace("\\", "/")
        if not rel:
            return out, "an empty path names no module"
        if Path(rel).is_absolute():
            return out, f"{raw!r} is absolute; --include takes a path relative to the repository"
        try:
            (root / rel).resolve().relative_to(root)
        except ValueError:
            return out, f"{raw!r} is outside the repository"
        if not (repo / rel).is_file():
            return out, f"{raw!r} is not a file in this checkout"
        if rel not in out:
            out.append(rel)
    return out, None


def unmapped(repo: Path, paths: List[str]) -> List[str]:
    """Changed paths no rule could map to a test -- reported, never silent.

    The distinction this exists to keep is the one this whole mesh kept
    relearning today: **an empty result must be able to say "I could not
    tell" rather than "there is nothing".** A gate that answers both with a
    green exit teaches people that green means checked.

    The case that forced it: ``app.js``. Rule 2 skips it (not python), and
    rule 3a will not grep for a three-letter stem that appears in most files
    in the repository, so the selection came back empty and the gate passed
    having run nothing. A whole round of web work would have gone through it
    that way. ``EXPLICIT_GUARDS`` now covers that directory, but the next
    unmapped asset is not covered by anything, and this is what makes it
    visible instead of letting it look like a clean bill of health.

    **Python is in scope, and used not to be** -- see :func:`map_one` for the
    round that cost and the eight modules it still applies to. The one python
    path still passed over is a *deleted* test module: rule 1 answered for it,
    there is nothing left to run, and "grep for what guards it" is not advice
    about a file the round removed on purpose.
    """
    loose = []
    for rel in paths:
        p = Path(rel)
        if _is_test_module(p) and not (repo / rel).is_file():
            continue                      # rule 1 answered; the file is gone
        if map_one(repo, rel):
            continue                      # some rule spoke for it
        loose.append(rel)
    return loose


def needle(name: str) -> str:
    """What to grep the tests for, given a changed file's name.

    A bare stem is only a usable search term when it looks like a filename
    rather than a word. ``improv-worker`` does -- a separator or a digit is
    the tell, and a test that pins that yaml writes exactly that string in
    order to load it. ``whatever`` does not: matching it selected fourteen
    modules that merely used the word in a docstring, which is the full suite
    creeping back in by another route.

    So compound names are searched by stem, and everything else by its full
    basename (``style.css``), which only appears where the file is genuinely
    referenced.
    """
    stem = Path(name).stem
    compound = "-" in stem or "_" in stem or any(c.isdigit() for c in stem)
    return stem if (compound and len(stem) >= MIN_STEM) else name


def mentioning(repo: Path, name: str) -> List[str]:
    """Rule 3a: test modules whose source refers to the changed file.

    Derived rather than remembered. A test that pins a yaml file names it in
    order to load it, so the reference is in the file and can be read out of
    it -- there is no table to forget to update when a fourth test starts
    pinning the same workflow.

    Widening only, like rule 2: a test that mentions the name in passing gets
    selected and costs a few seconds. The failure worth avoiding is the other
    direction -- but see :func:`needle` for why "widening only" still has to
    have a limit.
    """
    term = needle(name)
    return [rel for rel, text in test_texts(repo).items() if term in text]


def naming_module(repo: Path, stem: str) -> List[str]:
    """Test modules that name the test module ``stem`` as a whole word.

    :func:`needle` searches a compound stem as a substring, and every test
    module's stem is compound, so ``test_mesh`` also matched the modules that
    name ``test_mesh_v2``, ``test_mesh_ops`` and nine more. On the change
    ``8b57829c`` made to ``tests/test_mesh.py`` 12 of the 15 modules
    ``tools/related_surfaces.py`` listed had no ``test_mesh`` of their own
    (``claunch-6w2az``). ``\\b`` treats ``_`` and digits as part of the word,
    so ``test_mesh.py``, ``from test_mesh import`` and ``test_mesh::`` match
    and ``test_mesh_v2`` does not.

    The boundary is ASCII (``re.ASCII``). A str pattern's ``\\w`` is Unicode,
    where Hangul is a word character too, so ``test_mesh를`` -- a module name
    with a particle attached, as prose in this repository writes it -- had no
    boundary after the name and was not found, though the substring search it
    replaced found it (``claunch-nupin``).
    """
    word = re.compile(rf"\b{re.escape(stem)}\b", re.ASCII)
    return [rel for rel, text in test_texts(repo).items() if word.search(text)]


def named_by(repo: Path, rel: str) -> List[str]:
    """Rules 2c and 3a for one changed path: the test modules that name it.

    Empty for a dunder source file (2c, :func:`_is_dunder` -- its stem names
    nothing). :func:`map_one` selects these for every path except a test
    module, where rule 1 runs the module itself and stops; for a test module
    the answer is read only by ``tools/related_surfaces.py``, and the search
    is :func:`naming_module`, on the module name as a whole word.

    One function because two tools ask it. ``tools/related_surfaces.py``
    lists the tests that name a changed file and says of them "the gate runs
    them"; while it called :func:`mentioning` directly it also searched for
    changed test modules and dunder files, which the gate does not. On
    2026-09-30 it marked four modules as run by the gate that this file's
    selection did not contain (``claunch-wt12o.1.2``).
    """
    p = Path(rel)
    if _is_source(p) and _is_dunder(p):
        return []
    if _is_test_module(p):
        return naming_module(repo, p.stem)
    return mentioning(repo, p.name)


def module_name(rel: str) -> Optional[str]:
    """``src/claude_launcher/daemon/screen.py`` -> ``claude_launcher.daemon.screen``.

    ``None`` for anything outside ``src`` -- ``tools/*.py`` is not importable
    under a package name (its tests load it by path with
    ``spec_from_file_location``), so rule 2c's text search is what speaks for
    those, and this returns nothing rather than inventing a name.

    A package's ``__init__.py`` is named by its *package*
    (``claude_launcher.daemon``), which is what a test actually writes when it
    imports from it.
    """
    p = Path(rel)
    if p.suffix != ".py" or p.parts[:1] != ("src",):
        return None
    parts = list(p.with_suffix("").parts[1:])
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts) or None


def test_module_name(rel: str) -> Optional[str]:
    """``tests/test_mesh.py`` -> ``test_mesh``, the name one test imports.

    Tests are not a package: ``tests/test_reposync_workflows.py`` reaches its
    neighbour with ``from test_cflow2_improv_worker import _medium_flow``, and
    that bare spelling is what :func:`test_imports` records. So a hop out of a
    changed *test* module is looked up by this name, the way a hop out of a
    changed source module is looked up by :func:`module_name`.

    ``None`` for anything :func:`test_imports` does not parse -- a
    subdirectory (``tests/web/``), a module that is not ``test_*.py``, a path
    outside ``tests/``. That set is what the rest of this file means by "a
    test module": reading one subset here and a wider one there would name
    modules the selection can never contain, and a name nobody can select is
    not a caveat a reader can act on.
    """
    p = Path(rel)
    if p.suffix != ".py" or len(p.parts) != 2 or p.parts[0] != "tests":
        return None
    return p.stem if p.stem.startswith("test_") else None


def _is_dunder(p: Path) -> bool:
    """``__init__.py`` / ``__main__.py`` -- excluded from rule 2c, measured.

    ``needle("__init__.py")`` is the compound stem ``__init__``, which is not a
    reference to anything: it appears in 35 of this suite's 118 test modules,
    none of which are about the package's three-line ``__init__``. Rule 2b
    already selects that file's real dependents by import, correctly and
    without the noise.
    """
    return p.stem.startswith("__") and p.stem.endswith("__")


def _imported_names(path: Path, pkg: str = "") -> set:
    """Every module name ``path`` imports, as written -- and their parents.

    ``import a.b.c`` and ``from a.b import c`` are both recorded as
    ``a.b.c`` (plus ``a.b``), because a test reaches a module either way and
    the selection must not care which it chose. Relative imports are resolved
    against ``pkg`` -- ``src`` uses them exclusively (this repository has zero
    absolute ``claude_launcher`` imports inside ``src``), so a resolver that
    skipped them would read the package as importing nothing.

    A file that will not parse contributes nothing rather than raising: this
    gate runs on working trees, and a half-typed module is a normal state for
    one. The tree it cannot parse is the tree pytest is about to reject
    anyway.

    A thin shell over :func:`_imported_names_from_text`. Callers that already
    hold the bytes -- :func:`test_imports`, whose cache key is a digest of
    them -- must hand the same bytes to the parser: two reads can see two
    versions of the file, and the entry would then record one version's
    digest beside the other's names (claunch-cc1j6.2.1).
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    return _imported_names_from_text(text, pkg)


def _imported_names_from_text(text: str, pkg: str = "") -> set:
    """The parse half of :func:`_imported_names`, over text already read."""
    out = set()
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return out
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                out.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = pkg.split(".") if pkg else []
                if node.level > 1:
                    base = base[: len(base) - (node.level - 1)]
                mod = ".".join([b for b in base if b] + ([node.module] if node.module else []))
            else:
                mod = node.module or ""
            if not mod:
                continue
            out.add(mod)
            for alias in node.names:
                out.add(f"{mod}.{alias.name}")
    return out


#: ``repo`` -> {test module -> its source text}. :func:`mentioning` is asked
#: once per changed path by :func:`map_one`, and :func:`map_one` is now asked
#: by both :func:`select` and :func:`unmapped` -- so a thirty-path round would
#: read the same ~4MB of test sources sixty times over. Read once instead. Same
#: shape and same lifetime as :data:`_TEST_IMPORTS` below, keyed by repository
#: because the test suite drives several within one process.
_TEST_TEXTS: dict = {}


def test_texts(repo: Path) -> dict:
    """Each test module's source, read once per repository."""
    key = str(repo.resolve())
    cached = _TEST_TEXTS.get(key)
    if cached is None:
        cached = {}
        for path in sorted((repo / "tests").glob("test_*.py")):
            try:
                cached[f"tests/{path.name}"] = path.read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError:
                continue
        _TEST_TEXTS[key] = cached
    return cached


#: ``repo`` -> {test module -> the module names it imports}. :func:`select`
#: asks once per changed path, and a gate run is a new process, so this map
#: alone would re-parse the whole test tree every time -- 788 modules and
#: 6.98 s of CPU on this repository (claunch-cc1j6.2).
_TEST_IMPORTS: dict = {}

#: Kept beside the index, one entry per test module, so the parse is paid by
#: the first run in a checkout rather than by every run. An entry is trusted
#: only after the file's **contents** hash to what it was parsed from: the
#: names decide which tests the gate runs, so a stale entry is a test that
#: does not run. ``(mtime_ns, size)`` alone would be faster and is what git
#: itself trusts, but ``cp -p``, ``rsync -a``, ``touch -r`` and ``os.utime``
#: all produce a file with another file's stat; reading 788 test modules
#: costs 0.05 s, so the hash is affordable (claunch-cc1j6.2). ``parser`` is
#: :func:`_imported_names`'s own source hash, so changing what the parser
#: extracts retires every entry too. Best effort throughout: a missing,
#: unreadable, foreign or unwritable cache is a cold parse, never an error.
IMPORT_CACHE_VERSION = 2


def _git_dir(repo: Path) -> Optional[Path]:
    """``repo``'s git directory, read rather than asked.

    The same two shapes :func:`_git_index_path` describes: a directory in an
    ordinary checkout, a ``gitdir: ...`` file in a linked worktree. Anything
    else answers ``None`` and the caller keeps its old behaviour.
    """
    dot = repo / ".git"
    try:
        if dot.is_dir():
            return dot
        text = dot.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    target = Path(text[len("gitdir:"):].strip())
    if not target.is_absolute():
        target = repo / target
    return target


def _parser_fingerprint() -> str:
    """A hash of the parse itself, to retire entries a rule change invalidates."""
    import inspect

    try:
        source = inspect.getsource(_imported_names_from_text)
    except (OSError, TypeError):
        return "unknown"
    return hashlib.sha1(source.encode("utf-8")).hexdigest()[:16]


def _content_fingerprint(path: Path) -> Optional[Tuple[str, str]]:
    """The digest an entry is trusted by, and the text it is parsed from.

    One read, and both come out of it: a file rewritten between two reads
    would pair one version's digest with the other version's names, and the
    entry would then be trusted for a file it never described
    (claunch-cc1j6.2.1). ``errors="replace"`` decodes the way the parser used
    to read, so a half-typed module digests and parses consistently.
    """
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return (
        hashlib.blake2b(data, digest_size=16).hexdigest(),
        data.decode("utf-8", errors="replace"),
    )


def _entry_names(entry) -> Optional[List[str]]:
    """The names stored in a cache entry, or ``None`` if its shape is not ours.

    A foreign or truncated entry is dropped on its own -- the entry is the
    unit -- so one bad record costs one parse rather than the whole map.
    """
    if not isinstance(entry, list) or len(entry) != 4:
        return None
    names = entry[3]
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        return None
    return names


def _import_cache_path(repo: Path, name: str = "test-imports-v2.json") -> Optional[Path]:
    git = _git_dir(repo)
    return None if git is None else git / "claunch" / name


#: The ``src`` import map's file in the same directory (claunch-tp3ih.1). Its
#: own file so a rewrite of one map never costs the other its entries.
SRC_IMPORT_CACHE_NAME = "src-imports-v1.json"


def _read_import_cache(repo: Path, name: str = "test-imports-v2.json") -> Optional[dict]:
    path = _import_cache_path(repo, name)
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != IMPORT_CACHE_VERSION:
        return None
    if data.get("parser") != _parser_fingerprint():
        return None
    files = data.get("files")
    return files if isinstance(files, dict) else None


def _write_import_cache(
    repo: Path, entries: Dict[str, list], name: str = "test-imports-v2.json"
) -> None:
    path = _import_cache_path(repo, name)
    if path is None:
        return
    payload = {
        "version": IMPORT_CACHE_VERSION,
        "parser": _parser_fingerprint(),
        "files": entries,
    }
    tmp: Optional[str] = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".imports-")
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True)
        os.replace(tmp, path)
        tmp = None
    except OSError:
        pass
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def test_imports(repo: Path) -> dict:
    """What each test module imports, parsed once per repository and checkout.

    The parse is reused across processes through the repository's git
    directory (:data:`IMPORT_CACHE_VERSION`): an entry is trusted only when
    its file still hashes to what it was parsed from -- a stat that matches
    is a hint, not the answer -- and a change to :func:`_imported_names`
    drops all of them. A file that does not match is parsed again and only
    that entry is rewritten, so a round that edits one test module pays for
    one module, and one malformed entry costs one file rather than the map.
    """
    key = str(repo.resolve())
    cached = _TEST_IMPORTS.get(key)
    if cached is not None:
        return cached
    stored = _read_import_cache(repo) or {}
    entries: dict = {}
    current: dict = {}
    for path in sorted((repo / "tests").glob("test_*.py")):
        rel = f"tests/{path.name}"
        try:
            stat = path.stat()
        except OSError:
            stat = None
        entry = stored.get(rel)
        fingerprint = _content_fingerprint(path) if stat is not None else None
        hit = False
        if stat is not None and fingerprint is not None:
            digest, text = fingerprint
            names = _entry_names(entry)
            if (
                names is not None
                and entry[0] == stat.st_mtime_ns
                and entry[1] == stat.st_size
                and entry[2] == digest
            ):
                hit = True
                entries[rel] = set(names)
                current[rel] = entry
        if hit:
            continue
        if fingerprint is not None:
            digest, text = fingerprint
            entries[rel] = _imported_names_from_text(text)
            current[rel] = [
                stat.st_mtime_ns,
                stat.st_size,
                digest,
                sorted(entries[rel]),
            ]
        else:
            entries[rel] = _imported_names(path)
    _TEST_IMPORTS[key] = entries
    if current != stored:
        _write_import_cache(repo, current)
    return entries


#: ``repo`` -> {module name -> the ``src`` modules that import it directly}.
#: The other direction from :data:`_TEST_IMPORTS`, and the input to
#: :func:`reached_indirectly`.
_SRC_IMPORTERS: dict = {}


def src_importers(repo: Path) -> dict:
    """Which ``src`` modules import which, parsed once per repository.

    A module's own package is what its relative imports resolve against, and
    for ``__init__.py`` that package is the module itself -- ``from . import
    x`` inside ``daemon/__init__.py`` means ``daemon.x``, not
    ``claude_launcher.x``. Getting that wrong silently loses a package's whole
    re-export list, which is the exact edge this map exists to see.
    """
    key = str(repo.resolve())
    cached = _SRC_IMPORTERS.get(key)
    if cached is None:
        # Parsing 900+ files is ~6 s and a runner (defer on by default,
        # claunch-tp3ih.1) does it a second time, so the per-file names are
        # reused across processes under the same rule as test_imports: an
        # entry is trusted only when the file's content still hashes to what
        # it was parsed from (mtime and size alone are a hint, never the
        # answer), and a change to the parser drops them all. The names a
        # file yields depend on its content and its path (its package), and
        # the path is the entry's key and slot 0 records the package it was
        # resolved against, so a change to that rule misses too.
        stored = _read_import_cache(repo, SRC_IMPORT_CACHE_NAME) or {}
        current: dict = {}
        cached = {}
        for path in sorted((repo / "src").rglob("*.py")):
            rel = path.relative_to(repo).as_posix()
            mod = module_name(rel)
            if not mod:
                continue
            if path.stem == "__init__":
                pkg = mod
            else:
                pkg = mod.rsplit(".", 1)[0] if "." in mod else ""
            fingerprint = _content_fingerprint(path)
            names = None
            if fingerprint is not None:
                digest, text = fingerprint
                entry = stored.get(rel)
                known = _entry_names(entry)
                if known is not None and entry[0] == pkg and entry[2] == digest:
                    names = set(known)
                    current[rel] = entry
                else:
                    names = _imported_names_from_text(text, pkg)
                    current[rel] = [pkg, 0, digest, sorted(names)]
            else:
                names = _imported_names(path, pkg)
            for target in names:
                cached.setdefault(target, set()).add(mod)
        _SRC_IMPORTERS[key] = cached
        if current != stored:
            _write_import_cache(repo, current, SRC_IMPORT_CACHE_NAME)
    return cached


def reached_indirectly(repo: Path, paths: List[str], picked) -> List[tuple]:
    """Test modules one hop further out than rule 2b reaches -- named, not run.

    Rule 2b selects the tests that import the changed module. A test that
    imports something *else* which imports it is not selected, deliberately:
    the transitive closure was measured on this suite at a median 42% of the
    tests per source module, which is the full sweep under another name.

    That limit has a cost, and unlike the others it does not look like one.
    ``bd87fdc`` changed ``cli_sessions.py``; the selection came back with
    **nine** modules, which reads as a gate that worked. The module that
    actually guards the changed behaviour --
    ``tests/test_daemon_wedge.py`` -- was not among them, because it writes
    ``from claude_launcher import cli`` and ``cli.py`` is what imports
    ``cli_sessions``. One hop. The batch landed three red modules and two more
    batches shipped on top before a bisect found them (``claunch-uf7m``).

    Every device this file has for that failure asks whether the selection is
    *empty*: :func:`unmapped` reports a path no rule could map, and the
    landing-request rule asks the worker to name what the selection left out.
    Neither fires here. Nine is not empty and no path went unmapped, so the
    round reads as covered and the missing module is named nowhere.

    So this names them. Two things it deliberately is not:

    * **Not selected.** Running them would take the median selection from 3 of
      119 modules to 26, ``store.py`` from 59 to 93, and this round already
      has 78-96% measurements on record for what a gate that wide costs
      (``claunch-eghh``). The direct-import limit is measured and stays.
    * **Not truncated.** A capped list reads as a complete one. If the number
      is large that is the finding, and the count is printed with it.

    One hop only, in the two directions a change can sit one hop from a test.
    From a changed *source* module it is the distance a re-export or an
    aggregator adds, which is the shape ``cli.py`` has and the shape this
    package uses throughout. From a changed *test* module it is another test
    that imports it by name (``from test_cflow2_improv_worker import
    _medium_flow``), which :func:`test_module_name` names. The second
    direction was missing until ``claunch-d8scd.1``: :func:`module_name`
    answers ``None`` outside ``src``, the path was skipped whole, and the note
    said nothing sat outside a selection that had left
    ``tests/test_reposync_workflows.py`` out.

    Returns ``(test module, changed path, via)``, so the reader can check the
    claim rather than take it.
    """
    picked = set(picked)
    found: dict = {}
    graph = src_importers(repo)
    for rel in paths:
        mod = module_name(rel)
        if mod:
            vias = sorted(graph.get(mod, ()))
        else:
            test_mod = test_module_name(rel)
            if not test_mod:
                continue
            vias = [test_mod]
        for via in vias:
            for name in importers(repo, via):
                if name in picked or name in found:
                    continue
                found[name] = (rel, via)
    return [(name, *found[name]) for name in sorted(found)]


def importers(repo: Path, mod: str) -> List[str]:
    """Rule 2b: test modules that import the changed module.

    Rule 2 maps a source file to its same-named test and stops there, which
    is a naming convention standing in for a dependency. Where the two agree
    it is right by luck; where they do not it selects nothing at all, and 60
    of this repository's 107 source modules have no same-named test.

    Four rounds measured the gap before this was written, each one the same
    shape -- selection strictly smaller than the set of modules that actually
    read the file:

    ======================  =========  ============  ==================
    changed                 rule 2     imports it    what it cost
    ======================  =========  ============  ==================
    ``daemon/cflow_clock``  0 modules  10 modules    nothing ran; exit 0
    ``daemon/mesh``         1 module   31 modules    3 real failures in
                                                     ``test_mesh_wire``
    ``daemon/screen``       1 module   6 modules     no regression
    ``cli_sessions``        1 module   7 modules     no regression
    ======================  =========  ============  ==================

    Only the ``mesh`` row was a caught regression; the others say the
    selection was narrow without proving anything was broken. That is the
    honest reading, and it is still the reason to widen -- a gate whose
    coverage is decided by whether someone happened to name a file
    ``test_<x>.py`` is not measuring what it claims to.

    This is the same principle rule 3a already applies to non-python files:
    **a relationship written down in the files is read out of the files.**
    An import is that relationship, written in a place that cannot go stale
    the way a hand-kept table does -- and ``EXPLICIT_GUARDS``'s own history
    is what a hand-kept table costs.

    Widening only, like rules 2 and 3a. The limit is deliberate: this reads
    what a test *imports*, not what its imports transitively reach. The
    transitive closure was measured on this suite and selects a median of
    1054 of 2489 tests -- 42% of the suite, for the median source module,
    and 25% or more for 92 of 107 of them. That is the full sweep under
    another name, and the whole premise of this gate is that the worker's
    run is cheap. Direct imports are a median of 88 tests.
    """
    return sorted(name for name, imps in test_imports(repo).items() if mod in imps)


#: How many of this session's own past basetemps :func:`prune_basetemps`
#: leaves standing. The timeline only has to outlive the round that reads it,
#: and eight is well above the two or three a round ever quotes. A live
#: sibling is kept by :func:`basetemp_is_live` rather than by this number:
#: keep counted names, and a live run's name is not always among the newest
#: (claunch-sav1d).
KEEP_BASETEMPS = 8

#: A basetemp (or one of its ``popen-gw*``) written to within this window is
#: a run that is still going, and is never pruned -- however old its *name*
#: is (claunch-sav1d). The old reasoning ("the live one is always among the
#: newest eight names") held only while one namespace carried one session's
#: runs; trains shared the ``worker`` namespace and the live one was often
#: not the newest. An hour is generous on purpose: the cost of keeping a
#: dead tree an hour longer is one directory, and the cost of dropping a
#: live one is a run's fixtures (pytest writes into it, the directory's own
#: mtime moves only when entries are created) and every test after it that
#: touches them.
BASETEMP_LIVE_SECONDS = 3600.0

#: The prefix :func:`session_name` gives a train's basetemp identity.
TRAIN_PREFIX = "train-"

#: One train's basetemp: ``train-<tid>c<MMDDHHMMSS>``.
_TRAIN_BASETEMP = re.compile(r"train-.+c\d{10}$")


def basetemp_root() -> Path:
    """Where the per-run scratch trees live: ``C:/t`` on Windows, short on
    purpose (see below), and a directory of the launcher home elsewhere,
    where ``C:/t`` would resolve inside the checkout under test
    (``claude_launcher.pytest_basetemp``)."""
    return pytest_basetemp.root()


#: Names this run's basetemp generation when the run is not a session.
#:
#: A merge train runs this tool with ``CLAUNCH_SESSION`` removed
#: (``merge_train.tool_env``) because a train is not a session, so every
#: train fell back to the ``worker`` default below and they all shared one
#: basetemp namespace -- including each train's base-comparison run. The
#: prune then deleted the oldest names out of that shared namespace while a
#: train was still running in one of them (claunch-sav1d: 12 red tests in
#: ``tests/test_merge_ready.py`` that were green in any plain worktree).
#: ``merge_train.run_train`` sets the train's own ``train-<tid>`` here.
BASETEMP_SESSION_ENV = "CLAUNCH_BASETEMP_SESSION"


def session_name() -> str:
    """Who this run's basetemp belongs to.

    The train identity when one was given (:data:`BASETEMP_SESSION_ENV`),
    else the session, else ``worker`` -- the last for a hand run outside any
    claunch session."""
    named = (os.environ.get(BASETEMP_SESSION_ENV) or "").strip()
    if named:
        return named
    return os.environ.get("CLAUNCH_SESSION", "worker")


def session_basetemp(session: str, *, now: Optional[float] = None) -> str:
    """``<root>/<session>c<MMDDHHMMSS>`` -- identity in the prefix, generation
    in the suffix. ``<root>`` is :func:`basetemp_root`, ``C:/t`` on Windows.

    The string does three jobs at once and the split is what makes them fit:

    * **scratch** -- pytest's ``tmp_path`` root. pytest *empties* an explicit
      basetemp when the run starts (``_pytest/tmpdir.py`` ``getbasetemp`` ->
      ``rm_rf``), so any two runs that share the path delete each other's
      fixtures. Measured: a run holding a fixture lost it 7.6s in, exactly
      when a second run began; under ``-n`` the wipe lands earlier still,
      at node startup, because xdist's controller calls ``getbasetemp``
      before any test does (``xdist/workermanage.py``).
    * **identity** -- a process scan sees the command line and nothing else,
      so this is how you tell whose pytest that is. That needs the session
      to be *recognisable*, which a stable prefix gives; it never needed the
      whole string to be stable, and treating those as the same thing is
      what cost the third job.
    * **timeline** -- a gate leaves no stdout, so the directory's
      CreationTime, recursive LastWriteTime and ``popen-gw*`` count are the
      only surviving record of when a dead run started, how long it took and
      how wide it ran. A repeated name means the *next* round erases the
      previous round's, at its startup, before anyone reads it.

    A per-session-fixed name solved the first job against concurrent runs and
    silently broke the third against consecutive ones. A generation suffix
    settles both, and costs the second nothing.

    Length (Windows): measured ceiling is 48 characters (xdist nests
    ``popen-gwN/`` and the transcript tests fold an absolute cwd back into a
    filename, so the path is ``2*basetemp+162`` against MAX_PATH). ``C:/t/``
    + session + ``c`` + ten digits is 21 for a five-character session,
    against the old fixed name's 11 -- the generation spends ten of the 37
    characters that were spare, and pinned tests hold both numbers. POSIX
    has no such ceiling, which is what lets its root be a long absolute path.
    """
    stamp = time.strftime("%m%d%H%M%S", time.localtime(now))
    return f"{basetemp_root().as_posix()}/{session}c{stamp}"


def basetemp_is_live(path: Path, *, now: Optional[float] = None,
                     window: float = BASETEMP_LIVE_SECONDS) -> bool:
    """Has anything written into ``path`` within ``window`` seconds?

    The two witnesses are the directory's own mtime (pytest creates its
    ``tmp_path`` entries as tests run) and the mtime of the xdist gateway
    directories ``popen-gw*``. Their names say when a run *started*, never
    whether it is still going -- and the prune decides entirely on names
    (:func:`prune_basetemps`). A directory that cannot be stat'ed is not
    called live: it is unreadable to this function and unremovable to the
    prune for the same reason, so the erase fails on its own and is swallowed.
    """
    moment = time.time() if now is None else now
    try:
        newest = path.stat().st_mtime
    except OSError:
        return False
    for gateway in path.glob("popen-gw*"):
        try:
            newest = max(newest, gateway.stat().st_mtime)
        except OSError:
            continue
    return (moment - newest) < window


def basetemp_family(session: str) -> List[Path]:
    """The directories this run's prune may reclaim, oldest name first.

    A session's timeline is its own: only ``<session>c*``.

    A train's is the *train* timeline, not one train id's. Train identities
    are minted per train (``train-<tid>``) and a given id never runs twice,
    so a namespace of its own would leave every train's tree for nobody to
    reclaim -- unlike a session, whose next run prunes its predecessor's.
    The families are separate on purpose either way: a train never prunes a
    session's trees, nor the reverse.
    """
    root = basetemp_root()
    if session.startswith(TRAIN_PREFIX):
        return sorted(p for p in root.glob(f"{TRAIN_PREFIX}*")
                      if p.is_dir() and _TRAIN_BASETEMP.match(p.name))
    return sorted(p for p in root.glob(f"{session}c*") if p.is_dir())


def prune_basetemps(session: str, *, keep: int = KEEP_BASETEMPS) -> List[Path]:
    """Drop this session's oldest scratch trees, keeping the newest ``keep``.

    Giving every run its own name means nothing ever reuses -- and therefore
    nothing ever reclaims -- a directory: with an explicit basetemp pytest
    skips its own end-of-session cleanup too (``_pytest/tmpdir.py``
    ``pytest_sessionfinish`` requires ``_given_basetemp is None``). Measured
    on this machine: 431 top-level directories under ``C:/t``, the oldest six
    days old, none of which anything was ever going to remove.

    Only this identity's own timeline is considered (:func:`basetemp_family`
    -- ``<session>c*``, or the ``train-*`` family for a train). Another
    session's timeline is that session's evidence and is never this
    function's to delete. Failures are
    swallowed: a directory that goes away under the erase, or one whose
    removal fails, is a gate that must not go red over housekeeping.

    Names order the candidates but do not decide liveness. A candidate that
    :func:`basetemp_is_live` calls live is skipped and kept, whatever its
    name (claunch-sav1d). The old note here -- "a locked directory is a live
    run or an open handle, so the erase fails and we move on" -- is a Windows
    assumption: on Linux an open directory removes fine, so the erase did
    not fail and the live run's fixtures went with it.

    Ordering is by name, which is chronological because the suffix leads with
    the month -- except across a new year, where January sorts below the
    December it follows. The cost of that is bounded and self-clearing: at
    worst the first few runs of a year keep stale trees and drop fresh ones,
    and the window walks itself straight again within ``keep`` runs. Sorting
    by mtime would be correct there and wrong here, where several of these
    are created inside one second.
    """
    try:
        mine = basetemp_family(session)
    except OSError:
        return []
    dropped = []
    for path in mine[: max(0, len(mine) - keep)]:
        if basetemp_is_live(path):
            continue
        try:
            shutil.rmtree(path)
        except OSError:
            continue
        dropped.append(path)
    return dropped


#: What a run leaves in its own basetemp for the daemon's reaper to read
#: before it deletes the tree (``daemon/basetemp_reaper.py``).
RUN_SUMMARY = "claunch-run.json"

#: The junit report a run writes there for the receipt's ``skips``
#: (``sweep.junit_env``/``sweep.parse_skips``).
JUNIT_REPORT = "claunch-junit.xml"


def command_basetemp(cmd: List[str]) -> Optional[str]:
    """The ``--basetemp=`` a pytest command line names, if any."""
    for arg in cmd:
        if arg.startswith("--basetemp="):
            return arg.split("=", 1)[1].strip('"')
    return None


def command_workers(cmd: List[str]) -> int:
    """The xdist width a pytest command line asks for; 1 when serial."""
    for i, arg in enumerate(cmd[:-1]):
        if arg == "-n":
            try:
                return int(cmd[i + 1])
            except ValueError:
                return 1
    return 1


def write_run_summary(basetemp: Optional[str], summary: dict) -> None:
    """Leave ``summary`` in the run's basetemp; bookkeeping, so never fatal."""
    if not basetemp:
        return
    try:
        Path(basetemp, RUN_SUMMARY).write_text(json.dumps(summary, indent=2), encoding="utf-8")
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# receipts: so the same tree is not judged twice
# --------------------------------------------------------------------------- #
def worktree_tree(repo: Path) -> str:
    """The tree hash of the content pytest is about to read.

    Not ``HEAD^{tree}``. This gate's whole job is to judge work that is
    *uncommitted* -- ``changed_paths`` unions three sources for exactly that
    reason -- so a key that ignored the working tree would hand one edit's
    verdict to the next one, which is worse than running twice.

    Built in a scratch index so the real one is untouched: ``add -A`` stages
    tracked and untracked-but-not-ignored content into it, and ``write-tree``
    names the result. That is the same content pytest collects, minus what
    ``.gitignore`` already excludes from both.

    The scratch index starts EMPTY -- this used to copy the repository's
    index for its stat cache (claunch-fej8), and that cache is exactly what
    must not be trusted here. Git calls a file clean without reading it when
    the cached mtime second and size both match, so a rewrite inside the
    cached stat's second, at the same size, is invisible and the tree
    carries the PRE-edit blob (claunch-vuta: a green verdict filed under the
    tree of the edit *before* the one being judged; the two writes landed
    0.46s apart, ``x = 1`` and ``x = 2`` both seven bytes with CRLF, and the
    gate's own ``git status`` had refreshed the real index past the second
    boundary, lifting the racy guard that would otherwise have caught it).
    Nudging the copied index's mtime to force every entry racy did not hold
    up under test -- git's behaviour there did not match the model -- so the
    stat cache is not distrusted, it is absent: with no entries at all,
    ``add`` hashes every file from disk. Measured on this repository:
    0.21s against 0.12s with the copy -- the files are warm, because pytest
    is about to read exactly these.

    Why not keep the copy and preserve its mtime (claunch-vuta vs
    claunch-gate-receipt-key-mismatch-t6zp): that half-measure is real and
    it is not enough. Keeping the stat cache is keeping git's licence to
    answer "unchanged" from ``lstat`` alone -- and that comparison is
    weaker than it looks: here it is size plus mtime at one-second
    granularity (``st_ino`` is 0 and ``st_ctime`` is the *creation* time,
    so neither discriminates). Git's one guard is the racy-clean rule: an
    entry whose cached mtime is not older than the index file's own mtime
    may not be trusted on stat and has its content re-read
    (``read-cache.c``, ``is_racy_timestamp``). The guard is dated relative
    to *the index*, so a copy stamped with ``now`` drops every entry into
    the copy's past and switches the guard off wholesale -- measured, git
    2.48.1.windows.1, 24 runs across four timings: ``copyfile`` alone wrong
    23/24 and wrong by returning exactly ``HEAD^{tree}``, mtime-preserving
    copy right 24/24 against a from-empty-index tree.

    But the guard it re-arms only fires while the entry is racy, and an
    entry can be stale without being racy. Git protects the common path
    itself -- writing the index smudges a racily-clean entry's cached size
    to 0, so it is re-read forever after -- and that protection is bypassed
    by any restore that preserves mtime (``cp -p``, ``tar -x``, ``rsync
    -t``, ``unzip``). Measured on this repository with the mtime-preserving
    copy in place: after ``add``/``commit``, a one-second wait, and a plain
    ``git status`` (which rehashes the entry and rewrites the index a
    second later, so nothing is racy any more), restoring different content
    of the same size under the old mtime leaves ``git status --porcelain``
    empty and this function returning ``HEAD^{tree}`` -- the value the
    first paragraph forbids. From an empty index, the same scenario returns
    the working tree's real hash. The stat cache is therefore not
    distrusted here, it is absent.

    That is not a test artefact. A same-size edit landing in the wrong
    second is handed the previous tree's key, and the previous tree's green
    receipt is then reused for content nobody ran -- the false green the
    whole filing scheme exists to make impossible, and a strictly worse
    failure than the mismatched lookup that led here: a wrong key costs one
    extra run, this costs the run itself.

    Side effect worth knowing: ``add -A`` writes blobs for uncommitted files
    into the object database, the way ``git stash create`` does. They are
    loose objects nothing references, and gc collects them.

    The scratch index is seeded from ``HEAD`` before ``add -A`` (claunch-9k0nf
    follow-up). An index with no entries at all has no modes to carry, so
    ``add`` supplies ``100644`` for every path -- including the ones a commit
    records as ``100755``. On a checkout with ``core.fileMode=false`` (set
    repo-wide here) git never consults the disk's executable bit, so the two
    trees differ in the mode column and nothing else. Measured on this
    repository: :func:`worktree_tree` returned ``43de1a48`` where
    ``git merge-tree --write-tree`` -- the tree
    :mod:`claude_launcher.gates.merge_ready` requires a receipt to name --
    returned ``20699571``, and ``git ls-tree -r`` on the pair differed in
    exactly three entries, all mode-only: ``misc/profile_daemon.sh``,
    ``tools/capture_daemon_stall.sh`` and ``tools/install_freethreaded.sh``,
    ``100755`` in the commits against ``100644`` from ``add -A``, identical
    blobs. ``git -c core.fileMode=true add -A`` writes the same ``100644``,
    so the setting is not a usable workaround; ``git update-index
    --chmod=+x`` is the only thing that sets the bit here. That is why the
    axis moved to where the commit already keeps it rather than being
    normalised on the other side.

    Seeding is ``read-tree HEAD``, not a copy of the real index: it carries
    the recorded modes (and nothing about the stat cache, which is what the
    paragraphs above refuse), so the racy-timestamp failure they document
    stays out. Verified on the same fixture: a same-size rewrite with its
    mtime put back is still hashed from disk, and ``add -A`` still drops a
    deleted path and adds an untracked one. A path that is new here and not
    in ``HEAD`` gets ``100644`` in both trees, which is the value the commit
    will record.
    """
    with tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "index"      # absent on purpose: see above
        env = dict(os.environ, GIT_INDEX_FILE=str(index))
        # A repository with no commit yet has nothing to read; the empty
        # start is then the whole of what there is, and that is what the
        # commit will record too.
        try:
            _git(repo, "read-tree", "HEAD", env=env)
        except LookupError:
            pass
        _git(repo, "add", "-A", env=env)
        return _git(repo, "write-tree", env=env)


def selection_key(files: List[str], deselect: tuple = (), variant: str = "") -> str:
    """Which modules a receipt speaks for -- part of the key, not a detail.

    Two runs over the same tree that selected different modules are two
    different verdicts, and the smaller one must never answer for the larger
    (``claunch-p5n`` names this explicitly). Folding the selection into the
    key makes that impossible rather than merely discouraged. A deselected
    node id narrows the run the same way, so it is folded in too; with none
    the key is what it always was.

    ``variant`` is the run mode when it is not ``partial`` (``sampling:<rate>``,
    ``full``): a sampled green ran a share of these modules and must never
    answer for a run of all of them (claunch-ce872). Empty for ``partial``, so
    the keys every receipt already on disk was filed under do not move.
    """
    parts = sorted(files) + [f"!{d}" for d in sorted(set(deselect))]
    if variant:
        parts.append(f"@{variant}")
    return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()[:12]


def receipts_dir(repo: Path, override: Optional[Path] = None) -> Path:
    """Where a *targeted* receipt lives -- deliberately not where sweeps live.

    ``sweep.find_receipt_by_tree`` globs ``receipts_dir/*.json`` and accepts
    any green receipt whose ``tree`` matches. Filing sixteen modules' verdict
    in that directory would therefore let ``sweep.py check`` read it as a
    verdict about the whole suite: a false green of exactly the shape this
    repository keeps having to relearn. A subdirectory is invisible to a
    non-recursive glob, so the two kinds cannot be confused by accident.
    """
    return sweep.receipts_dir(repo, override) / "changed"


def receipt_path(
    repo: Path,
    tree: str,
    files: List[str],
    override: Optional[Path] = None,
    deselect: tuple = (),
    variant: str = "",
) -> Path:
    return receipts_dir(repo, override) / (
        f"{tree}-{selection_key(files, deselect, variant)}.json"
    )


def receipt_passes(receipt: dict) -> bool:
    """Green, or red only with failures the merge base has too.

    The second half is ``claunch-wuaup``: a receipt whose every failure also
    fails at the base, measured by :func:`base_failures` and named in
    ``preexisting``, says nothing against this change. An empty
    ``new_failures`` alone is not enough -- a run that died before printing
    any ``FAILED`` line has none either, and that is no verdict at all.
    """
    if sweep.is_green({**receipt, "dirty": False}):
        return True
    return (
        receipt.get("exit_code") == 1
        and receipt.get("new_failures") == []
        and bool(receipt.get("preexisting"))
    )


def find_archived_receipt(
    path: Path,
    tree: str,
    files: List[str],
    deselect: tuple = (),
) -> Optional[dict]:
    """The newest kept receipt beside ``path`` that answers for the same key.

    ``keep_earlier_receipt`` writes ``<stem>@<that run's started_at>.json``
    beside the key. A run that kept one and then died before the swap -- the
    move the first version did, or a swap that never happened -- could leave
    the key path empty with those files still on disk. Every check over that
    tree then answered ``CANNOT_TELL`` for a verdict that was sitting right
    there, one directory listing away (``claunch-23r7d.1.1.1.1.2``).

    Kept receipts are not trusted by their name. Each candidate has to carry
    this tree, this selection and these deselections in its own body, because
    the name is a stamp and the body is the record -- the same rule the exact
    path is held to. The newest of those that pass is the answer; nothing
    passes and this is ``None``, exactly as before.

    Says which file answered, on stdout: a check that passed on an older
    run's verdict has to be readable as such, or it is indistinguishable from
    a check of this one.
    """
    candidates = []
    unreadable = []
    for kept in path.parent.glob(f"{path.stem}@*.json"):
        try:
            receipt = json.loads(kept.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            unreadable.append((kept, exc))
            continue
        if (
            receipt.get("tree") != tree
            or sorted(receipt.get("selection") or []) != sorted(files)
            or sorted(set(receipt.get("deselected") or [])) != sorted(set(deselect))
        ):
            continue                      # kept from a different key, or hand-edited
        if not receipt_passes(receipt):
            continue
        candidates.append((str(receipt.get("started_at") or ""), kept, receipt))
    if not candidates:
        for kept, exc in unreadable:
            print(
                f"WARNING: {kept} cannot be read as a receipt ({exc}); a kept "
                f"receipt for this tree and selection is unusable.",
                file=sys.stderr,
            )
        return None
    started_at, kept, receipt = max(candidates, key=lambda item: item[0])
    print(
        f"no receipt at the key path; answering with the kept receipt "
        f"{kept.name} (run at {started_at})"
    )
    return receipt


def find_receipt(
    repo: Path,
    tree: str,
    files: List[str],
    override: Optional[Path] = None,
    deselect: tuple = (),
    variant: str = "",
) -> Optional[dict]:
    """The green receipt that already answers for this tree and selection.

    An exact key, so there is no "is this close enough" judgement and no
    newest-wins scan: a receipt either was recorded for this content and this
    selection or it was not. A receipt whose selection is a strict *superset*
    would also answer, and is deliberately not looked for -- the win this
    exists to collect is the same round running the same thing twice, where
    the selections are equal by construction.

    Red receipts are not reused. ``sweep.is_green`` is the judge, so the two
    gates cannot drift on what "green" means -- except on one axis, on
    purpose: ``is_green`` also refuses a receipt marked ``dirty``, and a
    targeted receipt is *always* dirty in the sweep's sense. That refusal
    exists because a sweep is keyed by commit, so uncommitted files are
    outside its key; here they are inside it, hashed into ``tree``. So the
    field is recorded for the reader and left out of the verdict.

    A receipt at the exact path that cannot be *read* is warned to stderr and
    treated as absent -- the changed_tests echo of ``sweep``'s rule on the
    same shape, see ``sweep._newest_green``. A silent skip here is a round
    re-measuring what it had already measured.

    The exact path comes first and, on its own, wins. Only when there is no
    receipt there at all does :func:`find_archived_receipt` get a look: a run
    that died between keeping the earlier receipt and swapping the new one in
    could leave the key empty (``claunch-23r7d.1.1.1.1.2``), and the verdict it
    stranded is still sitting beside it.
    """
    path = receipt_path(repo, tree, files, override, deselect, variant)
    if not path.is_file():
        found = find_archived_receipt(path, tree, files, deselect)
        if found is not None and (found.get("variant") or "") != variant:
            return None
        return found
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        # The exact receipt that would answer for this tree and selection
        # exists but cannot be read. That used to be a silent None -- the same
        # defect ``sweep._newest_green`` had, in the same shape: a verdict
        # quietly thrown away, forcing a round to re-measure what it had
        # already measured, with no way to see why.
        print(
            f"WARNING: {path} cannot be read as a receipt ({exc}); the exact "
            f"receipt that would answer for this tree and selection is "
            f"unusable. Treating this tree as unswept.",
            file=sys.stderr,
        )
        return None
    if (
        receipt.get("tree") != tree
        or sorted(receipt.get("selection") or []) != sorted(files)
        or sorted(set(receipt.get("deselected") or [])) != sorted(set(deselect))
        or (receipt.get("variant") or "") != variant
    ):
        return None                       # a hash collision, or a hand-edited file
    return receipt if receipt_passes(receipt) else None


#: The receipt field that holds the parts of the reuse key the file name does
#: not carry. The name is ``<tree>-<selection_key>.json`` and stays that way:
#: ``merge_ready`` and the tests read receipts by body, and a rename would
#: strand every receipt already filed.
REUSE_FIELD = "reuse"

#: Printed by ``python -c`` under the interpreter pytest will use. Plain data,
#: no repository imports, so it answers the same from any working directory.
_ENVIRONMENT_PROBE = (
    "import hashlib, json, sys, importlib.metadata as m\n"
    "pk = sorted({'%s==%s' % (d.metadata['Name'].lower(), d.version)"
    " for d in m.distributions() if d.metadata['Name']})\n"
    "print(json.dumps({'python': sys.version.split()[0],"
    " 'implementation': sys.implementation.name, 'platform': sys.platform,"
    " 'packages': hashlib.sha1('\\n'.join(pk).encode()).hexdigest()[:12],"
    " 'package_count': len(pk)}))\n"
)


def environment_identity(repo: Path) -> Optional[dict]:
    """Which interpreter and installed packages the selection will run under.

    The tree names what pytest reads from the repository. It does not name
    what pytest runs *on*: ``pyproject.toml`` and ``uv.lock`` are in the tree,
    but a ``.venv`` that was synced earlier, with another extra, or by hand,
    is not. A green verdict under one interpreter or package set says nothing
    about another (the same reasoning as ``interpreter_tag`` for base
    verdicts, claunch-wuaup.1), so the identity is part of the reuse key.

    Asked of the interpreter ``build_command`` will use (``uv run --no-sync``
    in ``repo``), not of the one running this tool: ``python tools/...`` from
    another venv would otherwise key the run by an environment pytest never
    sees. None when it cannot be read -- the caller then neither reuses nor
    claims a key, which costs one run and never the gate.

    ``encoding="utf-8"`` with no ``errors=`` is load-bearing (claunch-sw8kg).
    With ``text=True`` and no ``encoding`` the child's output is decoded with
    the process locale -- cp949 on this machine -- so a child printing UTF-8
    killed the reader thread and left ``stdout`` None, and the ``.strip()``
    below raised AttributeError past the ``except`` above it. ``errors="replace"``
    would have kept the call alive but turned the bytes into U+FFFD: the probe
    answer is small and machine-made, so a corrupted one still parses and the
    reuse key then records a different environment as this one. The two
    failures are not symmetric -- None costs one more run, a corrupted identity
    makes another environment's green read as this environment's.
    """
    try:
        done = subprocess.run(
            ["uv", "run", "--no-sync", "python", "-I", "-c", _ENVIRONMENT_PROBE],
            cwd=str(repo), capture_output=True, text=True, encoding="utf-8",
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    if done.stdout is None:
        # The reader thread died decoding the child's output, so its exception
        # is gone with it; the exit code and the child's own stderr are the
        # only traces left.
        return None
    try:
        identity = json.loads(done.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None
    return identity if isinstance(identity, dict) else None


def reuse_key(
    tree: str,
    base_commit: Optional[str],
    files: List[str],
    deselect: tuple,
    environment: Optional[dict],
    variant: str = "",
) -> dict:
    """Everything a verdict stood on, as the receipt records it.

    ``key`` is one digest over the four parts so a reader can compare two
    receipts at a glance; :func:`reuse_mismatch` compares the parts one by
    one so a refusal can say which one moved.
    """
    parts = {
        "tree": tree,
        "base_commit": base_commit,
        "selection": selection_key(files, deselect, variant),
        "environment": environment,
    }
    return _with_digest(parts)


def _with_digest(parts: dict) -> dict:
    digest = hashlib.sha1(
        json.dumps(parts, sort_keys=True).encode("utf-8")
    ).hexdigest()[:12]
    return {**parts, "key": digest}


def rekey(
    key: Optional[dict], files: List[str], deselect: tuple, variant: str
) -> Optional[dict]:
    """``key`` with its selection under ``variant``, the other parts kept.

    A receipt filed under one variant records the selection under that same
    variant (claunch-3j2lj.1: a promoted sampling run that runs the whole
    selection files under ``tail``, and its lookup also reads ``tail``
    receipts), so the key a receipt is written or compared with follows the
    file name's variant, not the run's.
    """
    if key is None:
        return None
    parts = {name: key.get(name) for name in ("tree", "base_commit", "environment")}
    parts["selection"] = selection_key(files, deselect, variant)
    return _with_digest(parts)


def reuse_mismatch(receipt: dict, wanted: dict) -> Optional[str]:
    """Why ``receipt`` may not answer for ``wanted``, or None when it may.

    An element the receipt does not record, or one that could not be
    measured now, is a mismatch and not a pass: "unknown" is not "equal", and
    the cost of the wrong answer is a verdict handed to code nobody ran.
    Receipts filed before this field existed carry none and are reported as
    such so the caller can decide what a read-only check does with them.
    """
    recorded = receipt.get(REUSE_FIELD)
    if not isinstance(recorded, dict):
        return LEGACY_RECEIPT
    for name in ("tree", "base_commit", "selection", "environment"):
        have, want = recorded.get(name), wanted.get(name)
        if have is None or want is None:
            return f"{name} is not known on one side (receipt: {have!r}, now: {want!r})"
        if have != want:
            return f"{name} differs (receipt: {_short(have)}, now: {_short(want)})"
    return None


#: What :func:`reuse_mismatch` answers for a receipt that has no reuse key.
LEGACY_RECEIPT = "recorded before the reuse key existed (no base or environment on file)"


def _short(value) -> str:
    if isinstance(value, dict):
        return ", ".join(f"{k}={v}" for k, v in sorted(value.items()))
    text = str(value)
    return text[:12] if len(text) > 40 else text


RECEIPT_STAMP = "%Y%m%dT%H%M%SZ"


def keep_earlier_receipt(dest: Path) -> Optional[Path]:
    """Copy the receipt already at ``dest`` aside, named for the run it is.

    The key is the tree and the selection, and neither of them says *which
    run* made the verdict. Two runs over the same tree and the same selection
    therefore write the same path, and until this the second one erased the
    first -- ``started_at``, ``seconds``, ``window`` and ``basetemp``, which
    are the only account of how that verdict was obtained. The run that gets
    overwritten is not hypothetical: a round in this repository reported a
    window it had not used, because a run on the fallback slot lock at
    10:34:57Z was overwritten at 10:36:11Z by the windowed one and the commit
    report quoted the first (``claunch-23r7d.1.1.1``, s3205, 2026-10-27).

    It copies, and does not move. A move takes the earlier receipt off the
    key path, and the swap that puts the new one there happens after it --
    which left a window in which a process killed between the two steps
    (SIGKILL, power loss) stranded the key empty, and every check over that
    tree answered ``CANNOT_TELL`` until the next run wrote a receipt
    (``claunch-23r7d.1.1.1.1.2``). With a copy the key path holds a receipt at
    every instant, and ``os.replace`` swaps the new one in atomically.

    The name is ``<key>@<the earlier run's own started_at>.json``: the stamp
    comes from the receipt being kept, not from the clock now, so the
    archived file says which run it records. A ``-2``, ``-3`` ... suffix
    keeps a second archival of the same instant apart.

    The reading side does not move: ``find_receipt`` looks for the key path,
    so ``--check`` keeps answering with the newest run, and the archived
    files beside it are candidates only when the key is missing -- a state
    an older run of this tool could leave behind
    (:func:`find_archived_receipt`). Which is also why this stays inside
    ``changed/``: ``sweep.find_receipt_by_tree`` globs the parent directory
    and must not read a three-module receipt as a whole-suite one.

    An unreadable receipt is kept by its mtime rather than left to be
    overwritten: the bytes that could not be parsed are still the only record
    of a run.
    """
    if not dest.is_file():
        return None
    receipt = None
    try:
        receipt = json.loads(dest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        receipt = None                    # unreadable, and still worth keeping
    stamp = None
    started = receipt.get("started_at") if isinstance(receipt, dict) else None
    if isinstance(started, str):
        try:
            stamp = (
                datetime.fromisoformat(started)
                .astimezone(timezone.utc)
                .strftime(RECEIPT_STAMP)
            )
        except ValueError:
            stamp = None
    if stamp is None:
        try:
            stamp = datetime.fromtimestamp(
                dest.stat().st_mtime, timezone.utc
            ).strftime(RECEIPT_STAMP)
        except (OSError, OverflowError):
            stamp = "unknown"
    kept = dest.with_name(f"{dest.stem}@{stamp}.json")
    suffix = 2
    while kept.exists():
        kept = dest.with_name(f"{dest.stem}@{stamp}-{suffix}.json")
        suffix += 1
    try:
        # copy2, not replace: the key path keeps its receipt while this runs.
        shutil.copy2(dest, kept)
    except OSError as exc:
        # Never turn a finished run into a failure over its bookkeeping, but
        # say it: a silent failure here leaves the overwrite this exists to
        # prevent.
        print(
            f"WARNING: could not keep the earlier receipt {dest}: {exc}",
            file=sys.stderr,
        )
        return None
    return kept


def remote_note(receipt: dict) -> Optional[str]:
    """Where a borrowed run ran (claunch-i5bqz.9), or None for a local one."""
    remote = receipt.get("remote")
    if not isinstance(remote, dict):
        return None
    who = remote.get("worker") or remote.get("machine") or "?"
    job = f", job {remote['job_id']}" if remote.get("job_id") else ""
    return f"ran remotely on {who} ({remote.get('platform') or '?'}{job})"


def describe(receipt: dict) -> str:
    """What was stood on, named -- never inferred.

    ``sweep.py``'s ``check`` prints the sha of the receipt it accepted when
    that sha is not the one being gated, and this does the same for the same
    reason: a gate that passes without running has to say what it passed on,
    or it is indistinguishable from a gate that did nothing.
    """
    counts = receipt.get("counts") or {}
    summary = ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "no counts"
    text = (
        f"{summary} in {receipt.get('seconds')}s, run by "
        f"{receipt.get('session')} at {receipt.get('finished_at')} "
        f"on commit {(receipt.get('commit') or '?')[:12]}"
    )
    preexisting = receipt.get("preexisting") or []
    if preexisting:
        text += (
            f"; {len(preexisting)} failure(s) preexisting at base "
            f"{(receipt.get('base_commit') or '?')[:12]}, 0 new"
        )
    ran_on = remote_note(receipt)
    if ran_on:
        text += f"; {ran_on}"
    known = sweep.known_failures_note(receipt)
    if known:
        text += f"; {known}"
    spent = budget_note(receipt)
    if spent:
        text += f"; {spent}"
    human = receipt.get(sweep.HUMAN_VERDICT) or {}
    if sweep.human_verdict(receipt):
        text += (
            f"; HUMAN VERDICT {human['verdict']} by {human.get('by') or 'a person'}"
            + ("" if receipt.get("ran", True) else " (the tests did not run)")
        )
    elif human.get("verdict") == "defer":
        text += f"; deferred by {human.get('by') or 'a person'} (ran to the end)"
    deselected = receipt.get("deselected") or []
    if deselected:
        text += f"; {len(deselected)} node id(s) deselected"
    included = receipt.get("included") or []
    if included:
        text += f"; {len(included)} module(s) added by --include"
    return text


def build_command(
    files: List[str],
    *,
    basetemp: Optional[str] = None,
    workers: Optional[int] = None,
    deselect: tuple = (),
    with_tail: bool = False,
    args: Optional[List[str]] = None,
    units: Optional[int] = None,
) -> List[str]:
    """pytest over exactly ``files``, parallel only when it pays.

    The slow tail (``claude_launcher/test_tiers.py``) is left to the full
    sweep unless ``with_tail``. Either way the command carries an ``-m``:
    a lifted tail is :data:`test_tiers.LIFTED_EXPR`, which still leaves the
    browser harnesses out -- they are judged by ``tools/browser_job.py`` over
    repeats, never by one landing run (claunch-ry8in). ``args`` replaces ``files`` as pytest's
    positional arguments (a sampled pass hands it ``@<argsfile>``), and
    ``units`` how many parallel units the run has when that is not
    ``len(files)`` (``full`` runs one path, ``tests``, of the whole suite).
    """
    session = session_name()
    cmd = ["uv", "run", "--no-sync", "pytest", *(files if args is None else args), "-q"]
    cmd += ["-m", test_tiers.landing_expr(with_tail)]
    count = len(files) if units is None else units
    if count > 1:
        width = MAX_WORKERS if workers is None else max(1, workers)
        cmd += ["-n", str(min(width, count))]
    for nodeid in deselect:
        cmd += ["--deselect", nodeid]
    cmd += [f"--basetemp={basetemp or session_basetemp(session)}"]
    return cmd


def borrow_request(repo: Path, cmd: List[str], tree: Optional[str], mode: str) -> dict:
    """The ``acquire`` keywords that let another machine or a pool worker run
    this selection (claunch-i5bqz.9, user decision d-targeted-gate); ``{}``
    when the run must stay here.

    The request carries the selection as already decided: the module list,
    the ``-m`` expression and the deselections of ``cmd``, never a sample and
    never a time budget -- those are decided here, after the wait, from
    collection this process does, so a borrowed run runs the whole selection
    (the receipt is filed as the one-pass whole-selection run it is).
    ``--basetemp`` is this machine's path and is left to the borrower.

    Stays here: a ``full`` run (a sweep, which the pool already takes first)
    and a test_window that predates borrowing. A checkout with uncommitted
    changes is borrowed too (claunch-i5bqz.19): ``borrow_tree`` is the tree
    this gate measured, and the client reports a measuring ref (HEAD or a
    snapshot commit) only when its snapshot has that tree, so a borrower never
    runs something other than what was measured.
    """
    pytest_args_of = getattr(test_window, "pytest_args_of", None)
    if pytest_args_of is None or mode == test_tree.FULL or tree is None:
        return {}
    if not _takes_borrow_tree():
        # A test_window that predates the measuring ref borrows a clean
        # checkout whose tree is the commit's, as before.
        try:
            if _git(repo, "status", "--porcelain") or _git(repo, "rev-parse", "HEAD^{tree}") != tree:
                return {}
        except LookupError:
            return {}
    found = sweep.borrow_args(
        shlex.join([w for w in cmd if not w.startswith("--basetemp=")]), pytest_args_of)
    if found is None:
        return {}
    request = {"borrow_args": found, "borrow_cwd": str(repo)}
    # This gate files a receipt that names the exclusions, so the pool may
    # take the platform's known failures out of the verdict. Looked up: the
    # delayed runner may load this file into a daemon whose test_window
    # predates the keyword.
    if _takes_borrow_judge():
        request["borrow_judge"] = True
    if _takes_borrow_tree():
        request["borrow_tree"] = tree
    return request


def _takes_acquire_keyword(name: str) -> bool:
    import inspect

    try:
        return name in inspect.signature(test_window.acquire).parameters
    except (TypeError, ValueError):
        return False


def _takes_borrow_judge() -> bool:
    return _takes_acquire_keyword("borrow_judge")


def _takes_borrow_tree() -> bool:
    return _takes_acquire_keyword("borrow_tree")


#: Exits of a pytest that ended with a verdict about the tests: passed,
#: failed, and "no tests collected" (this tier's own handling of it).
REMOTE_VERDICT_EXITS = (0, 1, 5)


def remote_window(remote: dict) -> dict:
    """The receipt's ``window`` for a run another machine did, in the shape
    ``tools/sweep.py`` files for a borrowed sweep: who ran it, on what
    platform and, for a pool worker, as which job and with which baseline."""
    machine = remote.get("machine") or "?"
    return {
        "class": test_window.TARGETED,
        "holder": f"borrowed by {machine}",
        "source": "borrowed",
        "borrowed": {k: remote.get(k) for k in
                     ("machine", "platform", "python", "recipe", "tree", "output_truncated",
                      "worker", "worker_id", "pool")},
    }


def run_remote_and_record(repo: Path, files: List[str], cmd: List[str], tree: Optional[str],
                          base: str, override: Optional[Path], *, remote: dict, **kwargs) -> int:
    """File the receipt of a selection another machine ran, and answer it.

    Binding (claunch-i5bqz.9): the receipt is filed under ``tree`` only if the
    borrower ran that tree. A different tree, or an end without a verdict
    about the tests (a timeout, an error, a lost lease), is neither green nor
    red: nothing is filed and the answer is :data:`CANNOT_TELL`.
    """
    machine = remote.get("machine") or "another machine"
    ran = remote.get("tree")
    if tree is not None and ran != tree:
        print(
            f"cannot tell: {machine} ran tree {str(ran or '?')[:12]}, not the "
            f"{tree[:12]} this run measured; no receipt is filed for it."
        )
        return CANNOT_TELL
    code = test_window.RemoteResult(remote).exit_code
    if code not in REMOTE_VERDICT_EXITS:
        print(
            f"cannot tell: the run {machine} did ended with exit {code}, which "
            f"says nothing about the tests; no receipt is filed. Run it again."
        )
        return CANNOT_TELL
    scratch = tempfile.mkdtemp(prefix="changed-remote-",
                               dir=os.environ.get("CLAUNCH_SCRATCH") or None)
    try:
        junit = None
        if remote.get("junit"):
            junit = Path(scratch, JUNIT_REPORT)
            junit.write_text(remote["junit"], encoding="utf-8")
        return run_and_record(repo, files, cmd, tree, base, override,
                              remote=remote, remote_junit=junit, **kwargs)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def read_known_failures(path: Path) -> List[str]:
    """Node ids from a ``--known-failures`` file: one per line, ``#`` comments.

    A trailing comment is allowed so the file can say why each line is there
    (``tests/test_x.py::test_y  # claunch-mli4r, Windows only``); the reason
    stays in the file and the node id is what reaches pytest and the receipt.
    """
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        nodeid = line.split("#", 1)[0].strip()
        if nodeid and nodeid not in out:
            out.append(nodeid)
    return out


def failed_nodeids(output: str) -> List[str]:
    """The node ids of pytest's ``FAILED``/``ERROR`` summary lines, in order.

    ``FAILED tests/test_x.py::test_y - AssertionError: ...`` gives
    ``tests/test_x.py::test_y``; a collection error gives the module path.
    The message after `` - `` is dropped because it is the one part that
    differs between two runs of the same failure (addresses, timings), and
    the comparison below is by identity, not by wording.
    """
    out = []
    for line in sweep._failure_lines(output, limit=None):
        rest = line.split(" ", 1)[1] if " " in line else ""
        nodeid = rest.split(" - ", 1)[0].strip()
        # Captured logs also start with ERROR, followed by logger:source:line
        # and a message. The selected tests have Python module node ids;
        # accept both collection errors and test/parameter ids in that module.
        if not nodeid.split("::", 1)[0].endswith(".py"):
            continue
        if nodeid and nodeid not in out:
            out.append(nodeid)
    return out


def merge_base(repo: Path, base: str) -> Optional[str]:
    """The commit this branch was measured against, or None if git cannot say.

    The same ``merge-base`` that :func:`changed_paths` diffs from, so the
    comparison run stands on the commit the selection was derived from --
    for a branch cut from master and not yet rebased, the ``base_hash`` its
    branch-setup recorded.
    """
    try:
        return _git(repo, "merge-base", base, "HEAD").strip() or None
    except LookupError:
        return None


def _at_base(cmd: List[str], repo: Path) -> List[str]:
    """``cmd`` run from the base worktree with *this* tree's environment.

    The throwaway worktree has no ``.venv``, and ``uv run --no-sync`` there
    would make an empty one and find no pytest (or another checkout's, see
    :func:`foreign_pytest`). ``--project`` keeps the interpreter and plugins
    this gate already vetted while the working directory -- and so pytest's
    rootdir and its ``pythonpath = src`` -- is the base tree. Same pytest,
    other source: the one difference the comparison is about.

    ``--project`` names this checkout, and its editable install points at
    this checkout's ``src``. That reaches the pytest process (whose ini
    ``pythonpath`` wins over the ``.pth``) and nothing else, so the
    subprocesses a test spawns are corrected by
    :func:`_base_environment`, not here.
    """
    if cmd[:3] == ["uv", "run", "--no-sync"]:
        return cmd[:3] + ["--project", str(repo)] + cmd[3:]
    return list(cmd)


def _base_environment(environment: Optional[dict], where: Path) -> dict:
    """``environment`` with the base worktree's ``src`` first on ``PYTHONPATH``.

    Without this the comparison measured two trees at once. ``pyproject.toml``
    sets ``pythonpath = ["src"]``, which pytest applies to its own
    ``sys.path`` against the rootdir it was started in -- the base worktree.
    A test that spawns ``sys.executable`` gets none of that: the child reads
    the venv's editable install, which names THIS checkout. So the parent
    failed or passed on the base tree while its children imported the
    branch, and a branch-caused failure in any such test was filed as
    ``preexisting`` (claunch-3er6i.1).

    Prepended, not appended: the editable install is already on the child's
    path, and the comparison is only about the base if the base comes first.
    ``tests/test_tree_isolation.py`` states the same idiom for tests that
    spawn children of their own.
    """
    env = dict(os.environ if environment is None else environment)
    prior = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(where / "src") + (
        os.pathsep + prior if prior else ""
    )
    return env


def interpreter_tag() -> str:
    """Which Python a base verdict was measured under, e.g. ``cpython-3.14.8-win32``.

    The base does not move under a fix loop, but the interpreter can: a
    worktree re-synced to another Python, or a gate run from another venv.
    A failure list taken under one is no evidence about the other, so the
    tag is part of the cache key (claunch-wuaup.1).
    """
    v = sys.version_info
    return f"{sys.implementation.name}-{v.major}.{v.minor}.{v.micro}-{sys.platform}"


def base_receipt_path(
    repo: Path,
    commit: str,
    files: List[str],
    override: Optional[Path] = None,
    deselect: tuple = (),
    with_tail: bool = False,
    ids: Optional[List[str]] = None,
) -> Path:
    # The tail changes which tests ran, so it is part of the key: a
    # ``--with-tail`` round must not read a receipt a core-only run left
    # behind (claunch-yydhs.1.1).
    #
    # Spelled ``-tail`` here and ``@tail`` on the targeted key
    # (:func:`selection_key`). The two names are not interchangeable because
    # the schemes are not: this one appends a positional suffix before the
    # interpreter tag, while the targeted name carries the variant as one
    # field among several (``@full``, ``@sampling:0.3``). Same fact, spelled
    # where each name has room for it.
    tail = "-tail" if with_tail else ""
    # ``-srcpath`` marks a run made after the base environment started
    # carrying the base worktree's ``src`` (:func:`_base_environment`).
    # Receipts written before that measured two trees at once -- the parent
    # on the base, its children on this checkout -- so their verdict is not
    # evidence about this one. Kept in the name rather than overwritten:
    # the old files stay as what those runs actually measured
    # (claunch-3er6i.1).
    src = "-srcpath"
    # ``ids-<key>`` names a run of only the listed node ids (claunch-3j2lj.2):
    # it answers for those ids and nothing else, so it never shares a name
    # with a run of the whole selection, which answers for every id in it.
    scope = (
        f"ids-{selection_key(list(ids), deselect)}" if ids is not None
        else selection_key(files, deselect)
    )
    return receipts_dir(repo, override) / (
        f"base-{commit}-{scope}"
        f"{tail}{src}-{interpreter_tag()}.json"
    )


def _add_temp_worktree(repo, commit: str, kind: str) -> Tuple[Optional[Path], str]:
    """A detached checkout of ``commit`` through ``worktree.create``
    (claunch-t9ska.14) at ``<worktrees_dir>/t/<kind>-<6 hex>``
    (``worktree.temp_path``): ``git worktree add`` only, no create hook, a
    ``temp`` creation record naming this process -- so the temp reaper takes
    it if this process dies before :func:`_drop_base_worktree`. Answers
    ``(path, "")`` or ``(None, why it could not be made)``."""
    from claude_launcher import worktree as worktree_mod

    root = Path(worktree_mod.repo_root(str(repo)) or repo)
    try:
        where, _ = worktree_mod.temp_path(root, kind)
        worktree_mod.create(root, Path(where).name, path=Path(where), start=commit,
                            detach=True, plain=True, purpose=worktree_mod.PURPOSE_TEMP)
    except worktree_mod.WorktreeError as exc:
        return None, str(exc)
    return Path(where), ""


def _drop_base_worktree(repo, where: Path) -> List[str]:
    """Remove one throwaway checkout this run made, through the one removal
    (``worktree_remove.remove``, claunch-t9ska.4): a link inside goes as
    itself and is never followed, nothing outside the checkout is touched.
    A directory git no longer lists goes through ``delete_directory``, under
    the same rules. What could not be removed is named on stderr and
    returned, so it is found rather than guessed."""
    from claude_launcher import worktree_remove

    answer = worktree_remove.remove(repo, where, explicit=True, force=True)
    left: List[str] = []
    if answer.get("state") != worktree_remove.REMOVED and os.path.lexists(where):
        rest = worktree_remove.delete_directory(where)
        if not rest["removed"]:
            left = list(answer.get("left") or rest["left"] or [str(where)])
    if left:
        print(
            f"WARNING: the base worktree was not fully removed "
            f"({answer.get('reason') or answer.get('state')}); left: {', '.join(left[:5])}",
            file=sys.stderr,
        )
    return left


def _module_of(nodeid: str) -> str:
    """``tests/test_x.py`` for ``tests/test_x.py::test_y[p]`` (and for itself)."""
    return nodeid.split("::", 1)[0]


def _in_selection(nodeid: str, present: List[str]) -> bool:
    """Whether ``nodeid``'s module is one of ``present`` or lies under one.

    A selection names modules (``tests/test_x.py``) or, in ``full`` mode, a
    directory (``tests``); an id belongs to it either way. Comparing the
    module path for equality alone left every id of a ``full`` run outside
    its own selection, so none ran at the base and all counted as new.
    """
    module = _module_of(nodeid)
    for entry in present:
        root = entry.rstrip("/")
        if module == root or module.startswith(root + "/"):
            return True
    return False


def build_collect_command(
    modules: List[str], *, deselect: tuple = (), with_tail: bool = False,
) -> List[str]:
    """``pytest --collect-only -q`` over ``modules`` under the landing ``-m``.

    Collection never fails on a node id the tree lacks -- it lists what is
    there -- which is why the id-only base run asks it first instead of
    handing pytest ids that may not exist (an unknown id is exit 4 and the
    run measures nothing).
    """
    cmd = [
        "uv", "run", "--no-sync", "pytest", *modules, "--collect-only", "-q",
        "-m", test_tiers.landing_expr(with_tail), "-p", "no:cacheprovider",
    ]
    for nodeid in deselect:
        cmd += ["--deselect", nodeid]
    return cmd


def _collected_at(
    where: Path, repo: Path, modules: List[str], *,
    deselect: tuple, with_tail: bool, environment: Optional[dict],
) -> Optional[set]:
    """The node ids pytest collects from ``modules`` in the base worktree.

    None when collection itself failed (exit other than 0 and 5); the caller
    then falls back to running the whole selection.
    """
    cmd = _at_base(
        build_collect_command(modules, deselect=deselect, with_tail=with_tail),
        repo,
    )
    done = subprocess.run(
        cmd, cwd=str(where), capture_output=True, text=True, errors="replace",
        env=_base_environment(environment, where),
    )
    if done.returncode not in (0, _PYTEST_NO_TESTS):
        return None
    return {
        line.strip() for line in done.stdout.splitlines()
        if "::" in line and not line.startswith(" ")
    }


def _read_base_receipt(path: Path) -> Optional[dict]:
    if not path.is_file():
        return None
    try:
        out = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None                       # re-measure; the write replaces it
    out.setdefault("scope", BASE_SCOPE_SELECTION)
    return out


#: ``scope`` of a base receipt: the whole selection ran at the base.
BASE_SCOPE_SELECTION = "selection"
#: ``scope`` of a base receipt: only the head run's failing ids ran there.
BASE_SCOPE_IDS = "failed_ids"


def base_cache_path(
    repo: Path,
    commit: str,
    files: List[str],
    override: Optional[Path] = None,
    deselect: tuple = (),
    with_tail: bool = False,
    only: Optional[List[str]] = None,
) -> Optional[Path]:
    """The base receipt a comparison would read instead of running, or None.

    A run of the whole selection answers for every id in it, so it is read
    first whatever ``only`` asks; an id-only receipt answers only for the ids
    it was run for.
    """
    full = base_receipt_path(repo, commit, files, override, deselect, with_tail)
    if full.is_file():
        return full
    if only is not None:
        ids = base_receipt_path(
            repo, commit, files, override, deselect, with_tail,
            ids=sorted(set(only)),
        )
        if ids.is_file():
            return ids
    return None


def base_failures(
    repo: Path,
    commit: str,
    files: List[str],
    *,
    deselect: tuple = (),
    override: Optional[Path] = None,
    environment: Optional[dict] = None,
    avoid: Optional[str] = None,
    with_tail: bool = False,
    only: Optional[List[str]] = None,
    budget: Optional["Budget"] = None,
) -> Optional[dict]:
    """Run ``files`` (or only the ids ``only``) at ``commit``; what failed, or None.

    ``budget`` bounds the run at the base by what the head run left of it
    (claunch-hnv43): a run past it is stopped with its process group and
    the comparison is None, so every failure counts as new.

    ``with_tail`` must match the run this is compared against: leaving the
    tail out here while the head run included it makes every tail failure
    look new (claunch-yydhs.1.1).

    ``only`` is the head run's failing node ids (claunch-3j2lj.2). The
    comparison asks one question per failing id -- does it fail at the base
    too? -- so only those ids are run there, not the whole selection: the
    measured sample (29 receipts) gave the same new failures either way and
    the run fell from 634-1,293 s to 6-14 s. The ids are first collected at
    the base; an id the base does not collect is not run and so cannot be
    preexisting -- it is this branch's own, or a parametrize id this branch
    renamed, and either way it counts as new. A module-level id (a collection
    error) runs that whole module. When collection itself fails the run falls
    back to the whole selection, the comparison this gate made before.

    Cached by (commit, selection or ids, interpreter, tail): a fix loop
    re-runs the gate after every edit, the base does not move under it, and
    paying a second run each time would double the cost of exactly the rounds
    that are already red. A receipt of the whole selection is read for an
    id-only question too (:func:`base_cache_path`). Modules that do not exist
    at ``commit`` are left out -- they are this branch's own, so nothing in
    them can be preexisting.

    The run's environment is :func:`_base_environment`: this gate's own
    variables, with the base worktree's ``src`` first on ``PYTHONPATH`` so
    that subprocesses the tests spawn read the base tree too. Receipts from
    before that carry a different name (:func:`base_receipt_path`), so a
    verdict measured across two trees is not read back as this one's.

    None means the comparison could not be made (no worktree, a run that
    ended with something other than pass/fail). The caller then treats
    every failure as new: the conservative reading, and the one this gate
    gave before the comparison existed.
    """
    hit = base_cache_path(
        repo, commit, files, override, deselect, with_tail, only,
    )
    if hit is not None:
        found = _read_base_receipt(hit)
        if found is not None:
            return found

    present = []
    for rel in files:
        try:
            _git(repo, "cat-file", "-e", f"{commit}:{rel}")
            present.append(rel)
        except LookupError:
            continue
    requested = sorted(set(only)) if only is not None else None
    result = {
        "kind": "changed_tests_base",
        "commit": commit,
        "selection": sorted(files),
        "scope": BASE_SCOPE_SELECTION if requested is None else BASE_SCOPE_IDS,
        "ran": present,
        "deselected": sorted(set(deselect)),
        "interpreter": interpreter_tag(),
        "with_tail": with_tail,
        # The measurement environment, so a reader can tell which path the
        # base was measured at -- ``base_cached: false`` alone said only that
        # a run happened, not where (claunch-sav1d).
        "repo": str(repo),
        "session": session_name(),
        "cwd": os.getcwd(),
        "failed": [],
        "exit_code": 0,
    }
    targets: List[str] = present
    if requested is not None:
        targets = [n for n in requested if _in_selection(n, present)]
        result.update(
            requested=requested,
            ran=sorted({_module_of(n) for n in targets}),
            not_collected=[n for n in requested if n not in targets],
        )
    cached = base_receipt_path(
        repo, commit, files, override, deselect, with_tail, ids=requested,
    )
    if targets:
        session = session_name()
        where, failed = _add_temp_worktree(repo, commit, "cb")
        if where is None:
            print(f"WARNING: no worktree at base {commit[:12]}: {failed}", file=sys.stderr)
            return None
        result["worktree"] = str(where)
        try:
            if requested is not None:
                collected = _collected_at(
                    where, repo, sorted({_module_of(n) for n in targets}),
                    deselect=deselect, with_tail=with_tail,
                    environment=environment,
                )
                if collected is None:
                    print(
                        f"WARNING: could not collect at base {commit[:12]}; "
                        f"running the whole selection there instead.",
                        file=sys.stderr,
                    )
                    targets = present
                    requested = None
                    for key in ("requested", "not_collected"):
                        result.pop(key, None)
                    result.update(scope=BASE_SCOPE_SELECTION, ran=present)
                    cached = base_receipt_path(
                        repo, commit, files, override, deselect, with_tail,
                    )
                else:
                    keep = [
                        n for n in targets if "::" not in n or n in collected
                    ]
                    result["not_collected"] = sorted(
                        set(result["not_collected"]) | (set(targets) - set(keep))
                    )
                    targets = keep
                    result["ran"] = sorted({_module_of(n) for n in targets})
            proc = None
            if targets:
                # Its own generation, so the head run's timeline survives; a run
                # that finished inside the same second gets a suffix instead.
                basetemp = session_basetemp(session)
                if basetemp == avoid:
                    basetemp += "b"
                result["basetemp"] = basetemp
                pytest_basetemp.ensure(basetemp_root())
                cmd = _at_base(
                    build_command(
                        targets, basetemp=basetemp, deselect=deselect,
                        with_tail=with_tail,
                        units=len({_module_of(n) for n in targets}),
                    ),
                    repo,
                )
                print(f"$ (at base {commit[:12]}) {' '.join(cmd)}", flush=True)
                started = time.monotonic()
                running = subprocess.Popen(
                    cmd,
                    cwd=str(where),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    errors="replace",
                    env=_base_environment(environment, where),
                    start_new_session=budget is not None and os.name != "nt",
                )
                try:
                    out, _ = running.communicate(
                        timeout=None if budget is None else max(0.0, budget.remaining())
                    )
                except subprocess.TimeoutExpired:
                    stop_tree(running)
                    running.communicate()
                    budget.record["base"] = "cut off"
                    print(
                        f"base comparison: cut off at base {commit[:12]} by the "
                        f"budget; every failure is counted as new."
                    )
                    return None
                proc = subprocess.CompletedProcess(cmd, running.returncode, out)
                if budget is not None:
                    budget.record["base"] = "ran"
        finally:
            _drop_base_worktree(repo, where)
        if proc is not None:
            output = proc.stdout or ""
            result.update(
                exit_code=proc.returncode,
                counts=sweep.parse_counts(output),
                failed=failed_nodeids(output),
                command=cmd,
                seconds=round(time.monotonic() - started, 1),
            )
            if proc.returncode not in (0, 1):
                print(
                    f"WARNING: the run at base {commit[:12]} ended with exit "
                    f"{proc.returncode}, not pass/fail; every failure is counted "
                    f"as new.",
                    file=sys.stderr,
                )
                return None
    try:
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_text(json.dumps(result, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"WARNING: could not write the base receipt: {exc}", file=sys.stderr)
    return result


def apply_worker_advice(cmd: List[str], workers: int) -> List[str]:
    """Adjust an xdist command without changing commands that run serially."""
    adjusted = list(cmd)
    if "-n" in adjusted:
        pos = adjusted.index("-n") + 1
        adjusted[pos] = str(max(1, workers))
    return adjusted


#: How long the environment probe below may take. It starts an interpreter
#: (and, in a worktree with no ``.venv`` at all, lets uv create an empty one),
#: which is seconds -- and it sits in front of a test run, so a probe that
#: hangs must not become the thing that blocks the round.
ENV_PROBE_TIMEOUT = 60.0

#: Asked inside ``uv run``, so the answer is the resolution that command will
#: perform: the project environment's ``Scripts``/``bin`` first, then the
#: ambient PATH. One line, because it is passed with ``-c``.
_WHICH_PYTEST = "import shutil; print(shutil.which('pytest') or '')"


def foreign_pytest(repo: Path, cmd: List[str]) -> Optional[str]:
    r"""Why the pytest this command would run is another checkout's, or None.

    The second axis of ``claunch-7sj``, and the one with no loud failure of
    its own. ``build_command`` emits ``uv run --no-sync pytest ...``;
    ``--no-sync`` is a promise never to populate the tree's ``.venv``, and
    ``pytest`` is a console script -- so when the tree's environment holds
    none, uv resolves it off PATH and runs it. Nothing says so.

    Measured in this repository on 2026-09-22, in a worker worktree whose
    ``.venv/Scripts`` held no pytest::

        $ uv run --no-sync pytest --version
        pytest 9.1.1
        $ uv run --no-sync python -c "import shutil; print(shutil.which('pytest'))"
        F:\works\claude-launcher\.venv\Scripts\pytest.EXE

    The main checkout's pytest answered for the worktree, and the only line
    on stderr was uv's unrelated ``VIRTUAL_ENV ... will be ignored`` warning.

    What that costs is not the source under test: ``pythonpath = src`` is
    resolved against pytest's rootdir and prepended to ``sys.path``, so the
    suite still imports the tree it was collected from (``pyproject.toml``
    states that, and why). It is everything else -- the pytest version, the
    plugins, and every third-party import the tests make come from a
    directory this gate does not manage. A branch that changes a test
    dependency is then measured against the dependency it did not change.

    Two decisions in here, both deliberate:

    * **Only the uv path is asked about.** A ``cmd`` that is not ``uv run``
      has no console script for uv to resolve, so there is nothing to answer
      -- and a caller that substitutes its own command is not measured
      against a resolution it never asked for.
    * **Unmeasurable is not an accusation.** No uv, no interpreter, a probe
      that times out: all return None and the run proceeds. The command this
      gate is about to run is itself ``uv run``, so an environment that
      cannot answer fails loudly at the run instead -- and turning a probe's
      silence into a blocked round is the trade this file already refuses to
      make for its git calls ("a failure here costs the reuse, never the
      gate").
    """
    if cmd[:2] != ["uv", "run"]:
        return None
    try:
        proc = subprocess.run(
            ["uv", "run", "--no-sync", "python", "-c", _WHICH_PYTEST],
            cwd=str(repo),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=ENV_PROBE_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if proc.returncode != 0 or not lines:
        # No pytest anywhere is not this function's finding: the run itself
        # says so, in the words of whatever is missing.
        return None
    try:
        where = Path(lines[-1]).resolve()
        here = repo.resolve()
    except OSError:
        return None
    if where == here or here in where.parents:
        return None
    return (
        f"cannot run selected tests: uv would run {where}, which is not "
        f"inside {here}.\n"
        f"  This tree's environment has no pytest, so 'uv run --no-sync "
        f"pytest' resolved one off PATH -- another checkout's. Its version, "
        f"its plugins and every third-party import the tests make would be "
        f"that checkout's, so a green from it is a green about packages this "
        f"branch does not control (claunch-7sj).\n"
        f"  Build this tree's environment once, then re-run the gate:\n"
        f"    uv sync --extra test --directory {here}"
    )


#: pytest's exit code for "no tests were collected".
_PYTEST_NO_TESTS = 5


def collect_without_core_filter(cmd: List[str]) -> List[str]:
    """``cmd`` turned into a collection of the same selection, tail included.

    Drops the ``-m`` core expression and the xdist width (collection needs no
    workers) and keeps everything else -- paths and ``--deselect`` -- so what
    it collects is what the tier would have run had it not left the tail out.

    Only the exit status is read here, so the doubled ``-q`` a command from
    :func:`build_command` ends up with is harmless: two of them change the
    summary line, and nothing on this path parses it. :func:`count_tail_tests`
    does parse a summary, which is why it builds its own command with exactly
    one (claunch-swoah).

    **The doubled ``-q`` is still here and was not fixed in this round.** It
    is harmless for today's only caller (:func:`selection_is_all_tail` reads
    the exit status and nothing else), and leaving it keeps the round's
    change small. Whoever adds a caller that parses this output hits the same
    trap that made ``tail_counts`` report ``None`` on every real run -- fix it
    then, and do not assume this round already did.
    """
    out: List[str] = []
    skip = 0
    for i, arg in enumerate(cmd):
        if skip:
            skip -= 1
            continue
        if arg == "-m" and cmd[i + 1:i + 2] in ([e] for e in test_tiers.LANDING_EXPRS):
            skip = 1
        elif arg == "-n":
            skip = 1
        else:
            out.append(arg)
    return [*out, "--collect-only", "-q"]


#: The directory under the launcher home where tail counts are remembered.
TAIL_COUNT_CACHE = "tail-counts"

#: The record kind, so a file that is not one of these is never read as one.
TAIL_COUNT_KIND = "tail_count"


def tail_count_key(
    tree: str, files: List[str], expression: str, deselect: tuple = ()
) -> dict:
    """Everything a tail count stands on, as the cache record carries it.

    The four parts are the tree the collection read (``worktree_tree`` of the
    content, uncommitted work included), its selection, the ``-m`` expression
    it was collected under, and its deselections. Every one of them changes
    the answer, so every one of them has to be in the key: a count measured
    for one selection must never answer for another, and a key that dropped
    the expression would hand a ``not browser`` count to a tail-only one.

    The expression is constant today (:data:`test_tiers.TAIL_MARKER`), and it
    is in the key anyway: a cache whose key omits an input only stays correct
    while that input happens not to move (claunch-mtfcz).
    """
    return {
        "tree": tree,
        "selection": sorted(files),
        "expression": expression,
        "deselected": sorted(set(deselect)),
    }


def tail_count_cache_path(repo: Path, key: dict) -> Optional[Path]:
    """Where a count measured under ``key`` in ``repo`` is remembered.

    Per repository as well as per key: two checkouts with byte-identical
    content hash to the same tree, and a count measured in one is no
    statement about the other -- its ``conftest.py`` is the same file but its
    installed environment need not be. The path is a digest of the resolved
    repository, so the two never share an entry.

    Under the launcher home rather than ``$CLAUNCH_TEST_DIR``: the directory
    is shared by every session on this host, and the collection this avoids
    is the same one for all of them. ``$CLAUNCH_TEST_DIR`` is per session and
    reaped at exit, so a cache there would be cold for the next round.

    None when the repository cannot be resolved -- then there is no key, and
    the caller measures instead of guessing.
    """
    try:
        where = Path(repo).resolve()
    except OSError:
        return None
    ident = hashlib.sha1(str(where).encode("utf-8")).hexdigest()[:12]
    digest = hashlib.sha1(
        json.dumps(key, sort_keys=True).encode("utf-8")
    ).hexdigest()[:20]
    return config.launcher_home() / "cache" / TAIL_COUNT_CACHE / ident / f"{digest}.json"


def read_tail_count(path: Optional[Path], key: dict) -> Optional[int]:
    """The count ``path`` records for exactly ``key``; None otherwise.

    The body is checked part by part rather than trusted from the file name --
    the same rule receipts are held to. A record naming another tree, another
    selection, another expression or other deselections is not this
    measurement, and answering it would be the stale value this cache must
    never produce. A file that does not parse, or carries no whole number,
    is "no answer": the caller collects and measures.
    """
    if path is None:
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("kind") != TAIL_COUNT_KIND:
        return None
    if any(record.get(name) != value for name, value in key.items()):
        return None
    count = record.get("count")
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        return None
    return count


def write_tail_count(
    path: Optional[Path], key: dict, count: int, seconds: float
) -> None:
    """Remember ``count`` for ``key``, atomically; never fatal.

    Written beside the entry and swapped in with ``os.replace``: a session
    killed mid-write leaves the earlier entry (or nothing) at the path, never
    a truncated file that the next reader would have to tell apart from a
    count. Two sessions measuring the same key at once write the same answer
    to temp files of their own pids, so the last replace wins and the other's
    work is wasted arithmetic, not corruption.
    """
    if path is None:
        return
    record = {
        "kind": TAIL_COUNT_KIND,
        **key,
        "count": count,
        "seconds": round(seconds, 1),
        "measured_at": datetime.now(timezone.utc).isoformat(),
    }
    tmp: Optional[Path] = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        tmp = None
    except OSError:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass                      # nothing to clean up, or nothing we can do


def count_tail_tests(
    repo: Path,
    files: List[str],
    *,
    deselect: tuple = (),
    environment: Optional[dict[str, str]] = None,
    tree: Optional[str] = None,
) -> Optional[int]:
    """How many tests in ``files`` sit in the tail, by collection only.

    The receipt records this because the tier's central fact -- "these tests
    did not run" -- used to be visible only to whoever read the ``-m`` in the
    command. The receipt is the measurement; no count is parked here, because
    the tail grows with ``BROWSER_CHECKS`` and this round watched master add
    two harnesses (86 -> 89) while such a number sat in this docstring.

    Counted over ``files``, which is the receipt's own ``selection``, and
    **not** over the run's argv. The two differ for a sampled run, whose argv
    is an ``@argsfile`` of core node ids: counting that answers 0 for a
    selection holding only harnesses, and a reader pairing ``tail_excluded:
    true`` with ``tail_counts: 0`` would conclude nothing was skipped.

    None when the collection could not tell -- the receipt then says nothing
    about the tail rather than zero, and the two are not the same statement.

    The command is built here rather than taken from the run. ``build_command``
    is a seam the tests replace with a stand-in, and a counter that went
    through it spawned the stand-in a second time -- which showed up as a run
    count nobody wrote (claunch-swoah, 36 tests). This is a counting run, so it
    states its own command: the modules, one ``-q``, the tail selector, no
    basetemp, no xdist.

    It also **does not write to the tree it is measuring**. Collecting imports
    the modules, and pytest drops ``__pycache__`` beside them; on this
    repository ``.gitignore`` hides that from ``worktree_tree``, and on a
    repository without one the tree moves under the run's own feet (measured:
    a receipt filed under ``94b92b1d`` while the tree read ``fc46dde0`` by the
    time the test looked). The receipt is keyed by the tree as it was before
    the count, so a counter that changes it is measuring something else.

    **The count is remembered under its own key, not parked here** (claunch-
    mtfcz). Collection imports the whole selection, and on a full one it
    measured 80.5 s of a 114.9 s process at this repository -- paid once per
    gate run for a number that the tree, the selection, the expression and
    the deselections already determine. :func:`tail_count_key` is exactly
    those four; a record whose body does not match the key asked for is not
    read (:func:`read_tail_count`), and a key that differs in any part is
    collected again. So the docstring's rule above still holds: nothing is
    asserted from memory here, a measurement is reused only while every input
    that produced it is unchanged, and the number is still measured from a
    collection the first time any of them moves. Unknown answers (``None``)
    are not remembered: they say the collection could not tell, which the
    next run should ask again rather than inherit.

    ``tree`` is the receipt's own pre-run tree when the caller has it. When
    it is not given, it is measured here before the collection -- the same
    value ``worktree_tree`` gives, taken before this function can touch
    anything.
    """
    if not files:
        return None
    if tree is None:
        try:
            tree = worktree_tree(repo)
        except (LookupError, OSError):
            tree = None
    expression = test_tiers.TAIL_MARKER
    cache_path: Optional[Path] = None
    key: Optional[dict] = None
    if tree is not None:
        key = tail_count_key(tree, files, expression, deselect)
        try:
            cache_path = tail_count_cache_path(repo, key)
        except OSError:
            cache_path = None                # no cache; measure, as before
        remembered = read_tail_count(cache_path, key)
        if remembered is not None:
            print(
                f"tail count: {remembered} remembered for tree "
                f"{tree[:12]} and this {len(files)}-module selection "
                f"(no collection pass)"
            )
            return remembered
    collect = [
        "uv", "run", "--no-sync", "pytest", *files, "-q",
        "-m", expression, "--collect-only", "-p", "no:cacheprovider",
    ]
    for nodeid in deselect:
        collect += ["--deselect", nodeid]
    counting_env = dict(os.environ if environment is None else environment)
    counting_env["PYTHONDONTWRITEBYTECODE"] = "1"
    started = time.monotonic()
    try:
        done = subprocess.run(
            collect, cwd=str(repo), capture_output=True, text=True,
            errors="replace", env=counting_env,
        )
    except OSError:
        return None
    seconds = time.monotonic() - started
    if done.returncode not in (0, _PYTEST_NO_TESTS):
        return None
    # ``86/382 tests collected``: the count is the *first* number. The slash
    # group has to bind without a space, or the pattern skips ``86/`` and
    # answers 382 -- the whole selection, which would report the tail as
    # everything (measured: this read 382 for a real 86).
    found = re.search(r"(\d+)(?:/\d+)?\s+tests?\s+collected", done.stdout)
    if found is not None:
        count = int(found.group(1))
    elif "no tests ran" in done.stdout or done.returncode == _PYTEST_NO_TESTS:
        count = 0
    else:
        return None
    if key is not None:
        write_tail_count(cache_path, key, count, seconds)
    return count


def selection_is_all_tail(
    repo: Path, cmd: List[str], environment: Optional[dict[str, str]] = None
) -> bool:
    """True when ``cmd`` collected nothing only because the tail was left out.

    Exit 5 under ``-m "not slow_tail"`` has two causes: every selected test is
    in the tail (this tier's empty answer), or the selection holds no tests at
    all (a deleted module, a ``--deselect`` that removed everything), which was
    a failure before the tiers existed and stays one.
    """
    proc = subprocess.run(
        collect_without_core_filter(cmd),
        cwd=str(repo),
        capture_output=True,
        text=True,
        errors="replace",
        env=environment,
    )
    return proc.returncode == 0


def file_receipt(
    repo: Path,
    receipt: dict,
    tree: str,
    files: List[str],
    override: Optional[Path],
    deselect: tuple,
    variant: str,
) -> None:
    """Write ``receipt`` at its key path, keeping an earlier one beside it."""
    dest = receipt_path(repo, tree, files, override, deselect, variant)
    tmp = None
    kept = None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Into a temporary file first: the key path must not go empty while a
        # replacement is being written. Archiving the earlier receipt before
        # the write left a window in which the only receipt at the key was
        # gone and ``--check`` answered ``CANNOT_TELL`` -- for as long as it
        # took ``write_text`` to fail (``claunch-23r7d.1.1.1.1``). A run whose
        # bookkeeping failed now leaves the earlier verdict exactly where a
        # check looks for it.
        tmp = dest.with_name(f"{dest.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
        # A second run over this tree and selection leaves the first one's
        # account beside it instead of erasing it.
        kept = keep_earlier_receipt(dest)
        if kept is not None:
            print(f"kept the earlier receipt: {kept}")
        os.replace(tmp, dest)
        tmp = None
        print(f"receipt: {dest}")
    except OSError as exc:
        # Never turn a finished run into a failure over its bookkeeping.
        print(f"WARNING: could not write the receipt: {exc}", file=sys.stderr)
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass                      # nothing to clean up, or nothing we can do
        # No restore step: keeping the earlier receipt is a copy, so the key
        # path still holds it. Nothing was displaced to put back.


def not_run_receipt(
    repo: Path,
    files: List[str],
    tree: str,
    base: str,
    verdict: dict,
    *,
    deselect: tuple = (),
    included: tuple = (),
    variant: str = "",
    extra: Optional[dict] = None,
) -> dict:
    """The receipt of a run a person judged before it started.

    Keyed like the run it stands for, so ``--check`` and ``merge_ready`` find
    it; ``counts`` is empty and ``ran`` False, so no reader takes the skip
    for a measurement.
    """
    now = datetime.now(timezone.utc).isoformat()
    receipt = {
        "kind": "changed_tests",
        "tree": tree,
        "selection": sorted(files),
        "base": base,
        "repo": str(repo),
        "command": None,
        "exit_code": test_window.VERDICT_EXIT[verdict["verdict"]],
        "counts": {},
        "failures": [],
        "session": session_name(),
        "started_at": now,
        "finished_at": now,
        "seconds": 0.0,
        "deselected": sorted(set(deselect)),
        "included": sorted(set(included)),
        "variant": variant,
        "ran": False,
        sweep.HUMAN_VERDICT: verdict,
    }
    if extra:
        receipt.update(extra)
    try:
        receipt["commit"] = _git(repo, "rev-parse", "HEAD")
    except LookupError:
        receipt["commit"] = None
    return receipt


# --- Slow entries: tests this change added or edited that run long --------
#
# claunch-dy7ze, policy claunch-j27nu P5: a test this change added or edited
# whose junit time exceeds the per-test threshold is listed in the receipt
# (``slow_new_tests``) and in one block of the output, and the review asks the
# worker for the reason. Display only: nothing here changes the exit code.
#
# The axis is junit wall time per test (setup + call + teardown) -- the report
# ``run_and_record`` already writes, so the check runs nothing extra. CPU time
# per test is not in the report. Wall time moves with the machine's load (two
# sweeps of the same tests: max/min ratio p90 3.18 for tests >= 1 s), so an
# edited test that also exists at the base is listed only when it grew by more
# than the threshold over the base's sweep time; a test the base does not have
# is judged on its own time.

#: Default per-test threshold, seconds (claunch-dy7ze: p99 of the last three
#: sweeps was 1.14-1.54 s; 91-123 tests per sweep exceeded 2 s).
SLOW_TEST_SECONDS = 2.0

#: Environment override for the threshold; ``--slow-test-seconds`` wins over it.
SLOW_TEST_ENV = "CLAUNCH_SLOW_TEST_SECONDS"

#: How many first-parent ancestors of the merge base are searched for a sweep
#: junit report to read base times from.
SLOW_BASE_DEPTH = 50

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def slow_test_threshold(
    cli: Optional[float] = None, environment: Optional[dict] = None
) -> float:
    """The threshold: ``cli``, else ``$CLAUNCH_SLOW_TEST_SECONDS``, else the
    default. An unparsable environment value falls back to the default."""
    if cli is not None:
        return float(cli)
    raw = (os.environ if environment is None else environment).get(SLOW_TEST_ENV)
    if raw:
        try:
            return float(raw)
        except ValueError:
            print(f"WARNING: {SLOW_TEST_ENV}={raw!r} is not a number; "
                  f"using {SLOW_TEST_SECONDS:g}", file=sys.stderr)
    return SLOW_TEST_SECONDS


def _hunk_lines(start: int, count: Optional[str]) -> Set[int]:
    n = int(count) if count is not None else 1
    return set(range(start, start + n))


def changed_test_lines(
    repo: Path, merge_base: str
) -> Dict[str, Optional[Tuple[Set[int], Set[int]]]]:
    """``{test module: (changed lines in the working tree, changed lines at
    the base)}`` against ``merge_base``, committed or not. ``None`` means the
    file is untracked. Both sides are kept because a hunk that only removes
    lines has no line on the working-tree side, and one that replaces a test's
    last lines can fall just outside that test's working-tree range."""
    out: Dict[str, Optional[Tuple[Set[int], Set[int]]]] = {}
    diff = _git(repo, "diff", "-U0", "--no-color", "--no-ext-diff",
                "--no-renames", merge_base)
    current = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line[4:]
            current = path[2:] if path.startswith("b/") else None
            if current is not None and not _is_test_module(Path(current)):
                current = None
            if current is not None:
                out.setdefault(current, (set(), set()))
            continue
        match = _HUNK_RE.match(line)
        if match and current is not None:
            new, old = out[current]
            old.update(_hunk_lines(int(match.group(1)), match.group(2)))
            new.update(_hunk_lines(int(match.group(3)), match.group(4)))
    for rel in _git(repo, "ls-files", "--others", "--exclude-standard").splitlines():
        if rel and _is_test_module(Path(rel)):
            out[rel] = None
    return out


def function_ranges(source: str) -> Dict[str, Tuple[int, int]]:
    """``{"Class::test_x" or "test_x": (first line, last line)}`` for every
    test function in ``source``; decorators count as part of the function, so
    a changed ``parametrize`` is an edit of that test. Unparsable source gives
    ``{}``."""
    import warnings

    try:
        with warnings.catch_warnings():
            # A test module's own invalid escapes would print here, in the
            # gate's stderr, as if this tool had the trouble.
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return {}
    found: Dict[str, Tuple[int, int]] = {}

    def walk(body, prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                first = min([node.lineno] + [d.lineno for d in node.decorator_list])
                found[prefix + node.name] = (first, node.end_lineno or node.lineno)
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                walk(node.body, f"{prefix}{node.name}::")

    walk(tree.body, "")
    return found


def touched_tests(repo: Path, merge_base: str) -> Dict[str, Dict[str, str]]:
    """``{test module: {test qualname: "added" | "modified"}}`` for the tests
    this change added or edited. ``added``: the base file has no test of that
    name. ``modified``: it has one, and a changed line falls in its range on
    either side of the diff."""
    result: Dict[str, Dict[str, str]] = {}
    for rel, lines in changed_test_lines(repo, merge_base).items():
        try:
            now = (repo / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue                       # deleted in the working tree
        try:
            before = function_ranges(_git(repo, "show", f"{merge_base}:{rel}"))
        except LookupError:
            before = {}
        new_lines, old_lines = lines if lines is not None else (set(), set())
        picked = {}
        for name, (first, last) in function_ranges(now).items():
            if name not in before:
                picked[name] = "added"
                continue
            b_first, b_last = before[name]
            if any(first <= n <= last for n in new_lines) or any(
                b_first <= n <= b_last for n in old_lines
            ):
                picked[name] = "modified"
        if picked:
            result[rel] = picked
    return result


def junit_cases(root) -> Dict[str, float]:
    """``{node id: seconds}`` from a parsed junit (xunit1) report. A skipped
    case (``<skipped>``, which xfail also writes) is left out: it timed
    nothing, so it must not count as a changed test this run measured."""
    cases: Dict[str, float] = {}
    for case in root.iter("testcase"):
        if case.find("skipped") is not None:
            continue
        file = (case.get("file") or "").replace("\\", "/")
        if not file.endswith(".py"):
            continue
        classname = case.get("classname") or ""
        inner = classname[len(file[:-3].replace("/", ".")) + 1:]
        parts = [file] + [p for p in inner.split(".") if p] + [case.get("name") or ""]
        nodeid = "::".join(parts)
        cases[nodeid] = cases.get(nodeid, 0.0) + float(case.get("time") or 0.0)
    return cases


def _read_junit(path: Path) -> Optional[Dict[str, float]]:
    import gzip
    import xml.etree.ElementTree as ET

    try:
        data = path.read_bytes()
        if path.suffix == ".gz":
            data = gzip.decompress(data)
        return junit_cases(ET.fromstring(data))
    except (OSError, EOFError, ET.ParseError):
        return None


def base_test_seconds(
    repo: Path, merge_base: str, override: Optional[Path] = None,
    depth: int = SLOW_BASE_DEPTH,
) -> Tuple[Optional[str], Dict[str, float]]:
    """``(commit, {node id: seconds})`` from the sweep junit report of the
    nearest first-parent ancestor of ``merge_base`` (itself included) that has
    one -- a whole-commit report or its shards. ``(None, {})`` when none of
    ``depth`` commits has one."""
    try:
        commits = _git(repo, "rev-list", "--first-parent", f"-n{depth}",
                       merge_base).split()
    except LookupError:
        return None, {}
    shard_dir = sweep.shards_dir(repo, override)
    for commit in commits:
        reports = sorted(shard_dir.glob(f"{commit}.*of*.junit.xml.gz"))
        whole = sweep.junit_path(repo, commit, override)
        if not reports and whole.is_file():
            reports = [whole]
        times: Dict[str, float] = {}
        for report in reports:
            times.update(_read_junit(report) or {})
        if times:
            return commit, times
    return None, {}


def _function_key(nodeid: str) -> Tuple[str, str]:
    """``(module, qualname)`` of a node id, parametrize id dropped."""
    module, _, rest = nodeid.partition("::")
    return module, rest.split("[", 1)[0]


def slow_new_tests(
    repo: Path,
    junit: Optional[Path],
    base: str,
    threshold: float,
    override: Optional[Path] = None,
    collected: Optional[List[str]] = None,
) -> Optional[dict]:
    """The receipt's ``slow_new_tests``: which tests this change added or
    edited ran longer than ``threshold`` seconds in this run's junit report.

    ``None`` when there is no readable report or no merge base: unknown, not
    "none were slow". ``checked`` counts the changed tests' cases the report
    holds; ``functions`` counts the touched test functions and ``unseen``
    names those with no case in the report. ``collected`` is the node ids a
    sampled pass sampled from; with it, ``unseen_cases`` names each touched
    case among them the report has no time for (a parametrize case left out
    of the sample is one), and without it ``unseen_cases`` is None -- the run
    was not sampled, so no list of the cases it skipped exists here.
    ``base_commit`` is the sweep the base times came from, or None when
    no edited test needed one or none was found."""
    if junit is None:
        return None
    cases = _read_junit(junit)
    if cases is None:
        return None
    try:
        mb = _git(repo, "merge-base", base, "HEAD")
        changed = touched_tests(repo, mb)
    except LookupError:
        return None
    hits = []
    checked = 0
    seen: Set[Tuple[str, str]] = set()
    for nodeid, seconds in cases.items():
        module, qualname = _function_key(nodeid)
        change = changed.get(module, {}).get(qualname)
        if change is None:
            continue
        checked += 1
        seen.add((module, qualname))
        if seconds > threshold:
            hits.append({"nodeid": nodeid, "seconds": round(seconds, 3),
                         "change": change, "base_seconds": None})
    base_commit = None
    if any(h["change"] == "modified" for h in hits):
        base_commit, times = base_test_seconds(repo, mb, override)
        kept = []
        for h in hits:
            if h["change"] == "modified" and h["nodeid"] in times:
                h["base_seconds"] = round(times[h["nodeid"]], 3)
                if h["seconds"] - h["base_seconds"] <= threshold:
                    continue               # already this slow at the base
            kept.append(h)
        hits = kept
    hits.sort(key=lambda h: (-h["seconds"], h["nodeid"]))
    # A sampled pass, a deselect or a module outside the selection leaves a
    # touched test out of the report; ``unseen`` names those, so an empty
    # ``tests`` is read against what this run did not time.
    touched = {(m, q) for m, names in changed.items() for q in names}
    unseen = sorted(f"{m}::{q}" for m, q in touched - seen)
    unseen_cases = None
    if collected is not None:
        unseen_cases = sorted(
            n for n in set(collected)
            if n not in cases
            and _function_key(n)[1] in changed.get(_function_key(n)[0], {})
        )
    return {"threshold_seconds": threshold, "checked": checked,
            "functions": len(touched), "unseen": unseen,
            "unseen_cases": unseen_cases,
            "base_commit": base_commit, "tests": hits}


def describe_slow_new_tests(record: Optional[dict]) -> List[str]:
    """The output block for ``record``; empty when nothing is listed."""
    if not record or not record.get("tests"):
        return []
    tests = record["tests"]
    lines = [
        f"SLOW NEW TESTS: {len(tests)} test(s) this change added or edited took "
        f"more than {record['threshold_seconds']:g} s each (claunch-dy7ze). "
        "Not a failure. Write the reason on the issue (why a real process or "
        "wait is needed); the review checks it."
    ]
    for h in tests:
        base = ""
        if h.get("base_seconds") is not None:
            base = f"  (base {h['base_seconds']:.2f} s at {(record.get('base_commit') or '')[:9]})"
        elif h["change"] == "modified":
            base = "  (base time unknown)"
        lines.append(f"  {h['seconds']:8.2f} s  {h['change']:<8}  {h['nodeid']}{base}")
    return lines


# --------------------------------------------------------------------------- #
# the time budget (claunch-hnv43)
# --------------------------------------------------------------------------- #
#: A test no duration source knows: the mean timed case of the sweep junit of
#: d289da65b (9,837 cases, 0.222 s), rounded up.
DEFAULT_TEST_SECONDS = 0.25
#: A module whose tests are not known at all (a second-pass module outside
#: the collection that no source has timed): the p90 of the same sweep's
#: module totals (410 modules, 12.9 s).
DEFAULT_MODULE_SECONDS = 13.0
#: Wall seconds a pass spends outside its tests' junit time (interpreter,
#: plugins, xdist workers): 416 green targeted receipts gave median 6.6 s and
#: p90 24.5 s for ``seconds - sum(module_seconds) / workers``.
PASS_OVERHEAD_SECONDS = 15.0
#: Left free by a sampled first pass, for the second pass of a red run and
#: its base comparison (test-policy: an id-only base run took 6-14 s).
RED_RESERVE_SECONDS = 60.0
#: Left free by the last pass, for the base comparison of a red run.
BASE_RESERVE_SECONDS = 20.0
#: After the budget runs out the pass gets SIGINT, so pytest prints its
#: summary (the FAILED lines seen so far) and writes its junit; a pass still
#: running this long after that is killed with its process group.
STOP_GRACE_SECONDS = 20.0
#: How many of the newest targeted receipts are read for ``module_seconds``.
ESTIMATE_RECEIPTS = 300
#: The receipt key's budget axis (:func:`budget_variant`).
BUDGET_VARIANT = "budget"
#: Which modules the budget keeps first, by the rule that selected them: the
#: change's own test modules and ``--include`` before their twins, importers,
#: guards and name references (the rule labels of ``selection_rules``).
RULE_RANK = {RULE_INCLUDE: 0, RULE_SELF: 0, RULE_TWIN: 1, RULE_IMPORT: 2, RULE_GUARD: 3,
             RULE_NAMED: 4}
#: A second pass keeps its failing modules (always) before the others.
EXPANSION_RANK = {test_tree.EXPANDED_DECLARED: 0, test_tree.EXPANDED_SELECTION_NODE: 1}

#: ``budget.verdict`` values. Only ``cannot_tell`` is not a verdict of the
#: tests: the run was cut off before it saw a failure.
BUDGET_COMPLETE = "complete"
BUDGET_TRIMMED = "trimmed"
BUDGET_CANNOT_TELL = "cannot_tell"
BUDGET_RED = "red_at_cutoff"


def budget_variant(variant: str) -> str:
    """The receipt-key variant of a run the budget narrowed.

    A run that left modules out, or was cut off, ran less than the run of
    the same mode without a budget, so it never answers for that one: its
    green is filed under ``<variant>+budget`` and only a budgeted lookup
    reads it (the rule of :func:`receipt_variant` and :func:`rekey`).
    """
    return f"{variant}+{BUDGET_VARIANT}" if variant else BUDGET_VARIANT


def budget_verdict(receipt: dict) -> Optional[str]:
    """The receipt's ``budget.verdict``, None for a run without a budget."""
    record = receipt.get("budget") if isinstance(receipt, dict) else None
    return record.get("verdict") if isinstance(record, dict) else None


def receipt_settles(receipt: dict) -> bool:
    """:func:`receipt_passes`, or a run the budget cut off before any failure.

    The landing gates read this (claunch-hnv43): an undecidable run does not
    hold a landing back -- the post-landing sweep judges it -- and it is not
    green either, so ``--check`` and the reuse of a receipt still read
    :func:`receipt_passes`, which it does not pass.
    """
    return receipt_passes(receipt) or budget_verdict(receipt) == BUDGET_CANNOT_TELL


def budget_note(receipt: dict) -> Optional[str]:
    """One line on what the budget did to this run, or None when nothing."""
    record = receipt.get("budget") if isinstance(receipt, dict) else None
    if not isinstance(record, dict):
        return None
    dropped = record.get("dropped") or {}
    left = (
        f"{len(dropped)} module(s) left out by the {record.get('seconds')}s budget"
        if dropped else ""
    )
    if record.get("verdict") == BUDGET_CANNOT_TELL:
        text = (
            f"budget: cannot tell -- cut off at {record.get('seconds')}s before a "
            f"verdict; not green, the post-landing sweep judges it"
        )
        return text + (f" ({left})" if left else "")
    if dropped:
        return f"budget: {left}; the post-landing sweep judges them"
    return None


def newest_receipt(repo: Path, tree: str) -> Optional[dict]:
    """The targeted receipt for ``tree`` that finished last, or None."""
    best = None
    for path in receipts_dir(repo).glob(f"{tree}-*.json"):
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if receipt.get("tree") != tree:
            continue
        if best is None or (receipt.get("finished_at") or "") > (best.get("finished_at") or ""):
            best = receipt
    return best


class Estimates:
    """Where a test's predicted seconds come from, best first.

    1. its own time in the nearest sweep's junit (:func:`base_test_seconds`);
    2. the mean per test of its module in the newest targeted receipt that
       timed the module (``module_seconds``, claunch-va4j5);
    3. the mean per test of its module in that sweep's junit;
    4. :data:`DEFAULT_TEST_SECONDS`.
    """

    def __init__(
        self,
        tests: Optional[Dict[str, float]] = None,
        sweep_commit: Optional[str] = None,
        receipt_modules: Optional[Dict[str, Tuple[float, Optional[int]]]] = None,
        receipts_read: int = 0,
    ) -> None:
        # A plain class, not a dataclass: this file is loaded by path without
        # a sys.modules entry, which dataclasses need.
        self.tests = dict(tests or {})
        self.sweep_commit = sweep_commit
        #: module -> (seconds, tests run or None for "the whole module ran")
        self.receipt_modules = dict(receipt_modules or {})
        self.receipts_read = receipts_read
        self.sweep_modules: Dict[str, Tuple[int, float]] = {}
        for nodeid, seconds in self.tests.items():
            module = test_tree.module_of(nodeid)
            count, total = self.sweep_modules.get(module, (0, 0.0))
            self.sweep_modules[module] = (count + 1, total + seconds)

    def per_test(self, module: str, collected: int) -> Tuple[float, str]:
        """The mean seconds per test of ``module`` and the source it came from."""
        seen = self.receipt_modules.get(module)
        if seen is not None:
            seconds, ran = seen
            ran = ran or collected
            if ran:
                return seconds / ran, "receipt"
        count, total = self.sweep_modules.get(module, (0, 0.0))
        if count:
            return total / count, "sweep"
        return DEFAULT_TEST_SECONDS, "default"

    def of_ids(self, module: str, ids: List[str]) -> Tuple[float, str]:
        """Predicted seconds of ``ids`` (one module's), and how they were known."""
        known = [self.tests[n] for n in ids if n in self.tests]
        if len(known) == len(ids):
            return sum(known), "sweep"
        mean, source = self.per_test(module, len(ids))
        return sum(known) + mean * (len(ids) - len(known)), source

    def of_module(self, module: str) -> Tuple[int, float, str]:
        """A whole module nobody collected here: (tests, seconds, source)."""
        count, total = self.sweep_modules.get(module, (0, 0.0))
        if count:
            return count, total, "sweep"
        seen = self.receipt_modules.get(module)
        if seen is not None and seen[1] is None:
            return 0, seen[0], "receipt"
        return 0, DEFAULT_MODULE_SECONDS, "default"


def load_estimates(
    repo: Path, base_commit: Optional[str], override: Optional[Path] = None,
    *, limit: int = ESTIMATE_RECEIPTS,
) -> Estimates:
    """The duration sources :class:`Estimates` reads, from disk; never raises.

    Receipts are read newest first by mtime and the first one that timed a
    module answers for it. A sampled first pass ran ``sample.modules[m][1]``
    of the module's tests; any other receipt ran the whole module (core
    tests), so its count is taken from this run's collection.
    """
    commit, times = (None, {})
    if base_commit:
        try:
            commit, times = base_test_seconds(repo, base_commit, override)
        except Exception as exc:          # an estimate, never the gate
            print(f"WARNING: no sweep times for the budget: {exc!r}", file=sys.stderr)
    modules: Dict[str, Tuple[float, Optional[int]]] = {}
    read = 0
    try:
        directory = receipts_dir(repo, override)
        entries = [
            e for e in os.scandir(directory)
            if e.name.endswith(".json") and not e.name.startswith("base-")
        ] if directory.is_dir() else []
        entries.sort(key=lambda e: e.stat().st_mtime, reverse=True)
    except OSError:
        entries = []
    for entry in entries[:limit]:
        try:
            receipt = json.loads(Path(entry.path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        read += 1
        seconds = receipt.get("module_seconds")
        if not isinstance(seconds, dict):
            continue
        sample = receipt.get("sample") if receipt.get("pass") == 1 else None
        picked = (sample or {}).get("modules") or {}
        for module, value in seconds.items():
            if module in modules or not isinstance(value, (int, float)):
                continue
            ran = None
            if isinstance(sample, dict):
                row = picked.get(module)
                if not row or not row[1]:
                    continue
                ran = int(row[1])
            modules[module] = (float(value), ran)
    return Estimates(tests=times, sweep_commit=commit, receipt_modules=modules,
                     receipts_read=read)


class Budget:
    """One run's time budget: the clock, and the receipt's ``budget`` field.

    The clock starts when the window is granted, so the wait is not charged;
    collection, every pass and the base comparison are. ``clock`` is
    injectable for tests.
    """

    def __init__(
        self, seconds: float, how: str, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.seconds = seconds
        self.how = how
        self.clock = clock
        self.started: Optional[float] = None
        self.estimates: Optional[Estimates] = None
        self.record: dict = {}

    def start(self) -> None:
        self.started = self.clock()
        self.record.update({
            "seconds": self.seconds, "source": self.how,
            "estimate": {
                "default_test_seconds": DEFAULT_TEST_SECONDS,
                "default_module_seconds": DEFAULT_MODULE_SECONDS,
                "overhead_seconds": PASS_OVERHEAD_SECONDS,
            },
            "passes": [], "dropped": {}, "cut_off": None,
            "base": None, "verdict": BUDGET_COMPLETE,
        })

    def elapsed(self) -> float:
        return 0.0 if self.started is None else self.clock() - self.started

    def remaining(self) -> float:
        return self.seconds - self.elapsed()

    def use(self, estimates: Estimates) -> None:
        self.estimates = estimates
        self.record["estimate"].update(
            sweep_commit=estimates.sweep_commit, receipts_read=estimates.receipts_read,
        )

    @property
    def limited(self) -> bool:
        """Did the budget narrow this run (left modules out, or cut it off)?"""
        return bool(self.record.get("dropped")) or bool(self.record.get("cut_off"))

    def fit(
        self,
        label: str,
        costs: Dict[str, Tuple[int, float]],
        sources: Dict[str, str],
        *,
        reserve: float,
        width: int,
        seed: str,
        tree,
        rank: Optional[Dict[str, int]] = None,
        keep=(),
    ) -> List[str]:
        """Fit ``costs`` into what is left minus ``reserve``; the kept modules.

        Prints and records what it left out, the prediction and which
        modules only the default estimate priced.
        """
        target = self.remaining() - reserve
        fit = test_tree.fit_budget(
            costs, tree, target=target, width=width,
            overhead=PASS_OVERHEAD_SECONDS, seed=seed, rank=rank, keep=keep,
        )
        unknown = sorted(m for m in costs if sources.get(m) == "default")
        # Which declared critical nodes ``forced`` stood on (claunch-hnv43).
        self.record["critical"] = dict(tree.critical)
        self.record["passes"].append({
            "pass": label, "target_seconds": round(target, 1),
            "predicted_seconds": fit.predicted, "whole_seconds": fit.whole,
            "modules": len(fit.kept), "forced": fit.forced,
            "tests": sum(costs[m][0] for m in fit.kept),
            "dropped": sorted(fit.dropped), "default_estimate": unknown,
            "actual_seconds": None,
        })
        for module, (tests, seconds) in fit.dropped.items():
            self.record["dropped"].setdefault(module, {
                "tests": tests, "predicted_seconds": seconds, "pass": label,
                "reason": "does not fit the budget",
            })
        print(
            f"budget: {label} predicted {fit.predicted:g}s for {len(fit.kept)} of "
            f"{len(costs)} module(s) (all of them: {fit.whole:g}s; target "
            f"{target:.0f}s of {self.seconds:g}s, {self.remaining():.0f}s left)"
        )
        if fit.dropped:
            print(
                f"budget: left out {len(fit.dropped)} module(s); the post-landing "
                f"sweep judges them:"
            )
            for module, (tests, seconds) in fit.dropped.items():
                print(f"  {module}  ({tests} test(s), {seconds:g}s predicted)")
        if unknown:
            print(
                f"budget: {len(unknown)} module(s) priced at the default "
                f"({DEFAULT_TEST_SECONDS:g}s a test, {DEFAULT_MODULE_SECONDS:g}s a "
                f"module): {', '.join(unknown)}"
            )
        return fit.kept

    def finish_pass(self, label: str, seconds: float, cut: bool) -> None:
        for row in reversed(self.record["passes"]):
            if row["pass"] == label:
                row["actual_seconds"] = round(seconds, 1)
                break
        else:
            self.record["passes"].append({"pass": label, "actual_seconds": round(seconds, 1)})
        if cut and not self.record.get("cut_off"):
            self.record["cut_off"] = label

    def snapshot(self) -> dict:
        record = json.loads(json.dumps(self.record))
        record["elapsed_seconds"] = round(self.elapsed(), 1)
        if record.get("verdict") == BUDGET_COMPLETE and record.get("dropped"):
            record["verdict"] = BUDGET_TRIMMED
        return record


def costs_of(
    estimates: Estimates, ids_by_module: Dict[str, List[str]],
) -> Tuple[Dict[str, Tuple[int, float]], Dict[str, str]]:
    """``(costs, sources)`` of collected node ids, module by module."""
    costs, sources = {}, {}
    for module, ids in ids_by_module.items():
        seconds, source = estimates.of_ids(module, ids)
        costs[module], sources[module] = (len(ids), seconds), source
    return costs, sources


def by_module(nodeids: List[str]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for nodeid in nodeids:
        out.setdefault(test_tree.module_of(nodeid), []).append(nodeid)
    return out


def rule_rank(rules: Optional[Dict[str, List[str]]]) -> Dict[str, int]:
    """Each module's best :data:`RULE_RANK` from the receipt's ``selection_rules``."""
    worst = max(RULE_RANK.values()) + 1
    return {
        module: min((RULE_RANK.get(r, worst) for r in names), default=worst)
        for module, names in (rules or {}).items()
    }


def pass_width(advisory: int, modules: int) -> int:
    """The xdist width a pass of ``modules`` modules runs with here:
    ``build_command``'s rule, then the grant's advice."""
    return 1 if modules <= 1 else max(1, min(MAX_WORKERS, modules, advisory or 1))


def stop_tree(proc, grace: Optional[float] = None) -> bool:
    """End a pass the budget ran out on; True when it had to be killed.

    SIGINT to the process group first, the signal a terminal's Ctrl-C sends:
    pytest stops, prints its summary with the FAILED lines of the tests that
    finished, and writes a complete junit report. A pass still running after
    ``grace`` is killed with its process group (``test_exec.kill_tree``, the
    termination the window's borrower and pool workers use), and its junit,
    if any, is not trusted.
    """
    from claude_launcher import test_exec

    grace = STOP_GRACE_SECONDS if grace is None else grace
    try:
        if os.name == "nt":
            # No group of its own there to signal: ``taskkill /T`` at once.
            raise subprocess.TimeoutExpired("pytest", 0)
        try:
            os.killpg(proc.pid, signal.SIGINT)
        except OSError:
            pass
        proc.wait(timeout=grace)
        return False
    except subprocess.TimeoutExpired:
        test_exec.kill_tree(proc)
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            pass
        return True


class _Deadline:
    """Watch a running pass and stop it when the budget's time is up."""

    def __init__(self, proc, seconds: float, grace: Optional[float] = None):
        self.proc = proc
        self.fired = False
        self.killed = False
        self._done = threading.Event()
        self._grace = STOP_GRACE_SECONDS if grace is None else grace
        self._thread = threading.Thread(
            target=self._watch, args=(max(0.0, seconds),), daemon=True,
        )
        self._thread.start()

    def _watch(self, seconds: float) -> None:
        if self._done.wait(seconds) or self.proc.poll() is not None:
            return
        self.fired = True
        print(
            f"\nbudget: time is up; stopping the pass (SIGINT, then kill after "
            f"{self._grace:g}s)", flush=True,
        )
        self.killed = stop_tree(self.proc, self._grace)

    def close(self) -> None:
        self._done.set()
        self._thread.join(timeout=self._grace + 60)


def run_and_record(
    repo: Path,
    files: List[str],
    cmd: List[str],
    tree: Optional[str],
    base: str,
    override: Optional[Path] = None,
    *,
    environment: Optional[dict[str, str]] = None,
    window: Optional[dict] = None,
    deselect: tuple = (),
    included: tuple = (),
    known_failures: Optional[str] = None,
    compare_at: Optional[str] = None,
    reuse: Optional[dict] = None,
    with_tail: bool = False,
    variant: str = "",
    extra: Optional[dict] = None,
    output_lines: Optional[List[str]] = None,
    verdict_of: Optional[Callable[[], Optional[dict]]] = None,
    slow_seconds: Optional[float] = None,
    slow_collected: Optional[List[str]] = None,
    budget: Optional[Budget] = None,
    pass_label: str = "run",
    observed: tuple = (),
    start: bool = True,
    remote: Optional[dict] = None,
    remote_junit: Optional[Path] = None,
) -> int:
    """Run the selection, and leave a receipt whatever the outcome.

    ``remote`` (claunch-i5bqz.9) is the result of a run another machine did
    for this one (:class:`test_window.RemoteResult`'s ``remote``): nothing is
    started, its exit, output and junit (``remote_junit``) stand where the
    local pass's would, and the receipt gains a ``remote`` record. Use
    :func:`run_remote_and_record`, which checks it first.

    ``budget`` is the run's time budget (claunch-hnv43). The pass runs in its
    own process group and is stopped (:func:`stop_tree`) when the budget runs
    out. A stopped pass that saw a failure -- its own FAILED lines, or
    ``observed``, the failures an earlier pass of the same run saw -- is red;
    one that saw none is :data:`CANNOT_TELL`, and its receipt says
    ``budget.verdict: cannot_tell``. A red run compares with the base only
    while budget is left. ``pass_label`` names the pass in ``budget.passes``.
    ``start`` False is a pass the budget left nothing to run in: it is
    recorded as cut off before it started (an empty pytest command line is
    the whole suite, so it is never run).

    ``slow_seconds`` is the per-test threshold of ``slow_new_tests``
    (claunch-dy7ze); ``None`` reads :func:`slow_test_threshold`.
    ``slow_collected`` is a sampled pass's collected node ids
    (``slow_new_tests``' ``collected``).

    ``verdict_of`` is the grant's :meth:`WindowGrant.verdict`. A person who
    judged the run from the window (claunch-az237.8) ended pytest; the exit
    is then the verdict's (``skip`` 0, ``reject`` 1), the receipt carries it
    as ``human_verdict``, and no base comparison runs.

    The receipt is written for red runs too. ``claunch-p5n`` is the case: a
    session restarted, the background shell's record went with it, the pytest
    process had run to completion and the verdict was unrecoverable -- so the
    round re-measured, and the re-measurement collided with the generation
    before it. A verdict that only exists in a terminal is a verdict one
    process death away from costing another full run.

    Output is teed rather than captured. ``sweep.py`` can capture because
    nobody watches a sweep; a worker watches this one, and taking its
    progress away to gain a count would trade the thing it is for the thing
    it records.
    """
    started = datetime.now(timezone.utc)
    lines: List[str] = []
    basetemp, workers = command_basetemp(cmd), command_workers(cmd)
    # Beside the run's other leftovers, and read back into the receipt below:
    # the receipt outlives the basetemp, so it carries the names, not the path.
    junit = Path(basetemp, JUNIT_REPORT) if basetemp else None
    cut = killed = False
    begun = time.monotonic()
    # A worker that sent only the failed testcases (``junit_mode`` failed-only,
    # claunch-i5bqz.44): the report is no basis for the times or the skips, and
    # "not known" is not "none" (claunch-va4j5).
    partial_junit = bool(remote) and remote.get("junit_mode") == "failed-only"
    if remote is not None:
        junit = remote_junit
        code = test_window.RemoteResult(remote).exit_code
        text = remote.get("output") or ""
        lines = text.splitlines(keepends=True)
        sys.stdout.write(f"borrowed run on {remote.get('machine') or '?'} "
                         f"({remote.get('platform') or '?'}), exit {code}\n{text}")
        sys.stdout.flush()
        window = remote_window(remote)
        try:
            seconds = float(remote.get("duration") or 0.0)
        except (TypeError, ValueError):
            seconds = 0.0
        started = datetime.now(timezone.utc) - timedelta(seconds=seconds)
        # The borrower has no grant here: no base run, no budget.
        compare_at, budget, verdict_of = None, None, None
    elif budget is not None and (not start or budget.remaining() <= 0):
        print(
            f"budget: no module of this pass fits what is left of the "
            f"{budget.seconds:g}s budget; it does not start"
        )
        code, cut = CANNOT_TELL, True
    else:
        proc = subprocess.Popen(
            cmd,
            cwd=str(repo),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            bufsize=1,
            env=sweep.junit_env(os.environ if environment is None else environment, junit) if junit else environment,
            # Its own group, so the budget's stop reaches the xdist workers.
            start_new_session=budget is not None and os.name != "nt",
        )
        assert proc.stdout is not None
        deadline = _Deadline(proc, budget.remaining()) if budget is not None else None
        try:
            for line in proc.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()
                lines.append(line)
            code = proc.wait()
        except BaseException:
            # Its own group: Ctrl-C does not reach it, so stop it here.
            if deadline is not None:
                stop_tree(proc)
            raise
        finally:
            if deadline is not None:
                deadline.close()
        if deadline is not None:
            cut, killed = deadline.fired, deadline.killed
    if cut and killed and junit is not None:
        # A killed pass's junit is partial; discard it.
        try:
            junit.unlink()
        except OSError:
            pass
    if output_lines is not None:
        output_lines.extend(lines)
    cannot_tell = False
    if cut:
        seen = failed_nodeids("".join(lines)) or list(observed)
        if seen:
            code = 1
            budget.record["verdict"] = BUDGET_RED
            print(
                f"budget: cut off after {len(seen)} failure(s) were seen; the "
                f"run is red"
            )
            if not failed_nodeids("".join(lines)):
                lines.extend(f"FAILED {n}\n" for n in seen)
        else:
            code = CANNOT_TELL
            cannot_tell = True
            budget.record["verdict"] = BUDGET_CANNOT_TELL
            print(
                f"budget: cannot tell -- the {budget.seconds:g}s budget ran out "
                f"before this pass ended and no failure was seen; not green, not "
                f"red. The post-landing sweep judges it."
            )
    if budget is not None:
        budget.finish_pass(pass_label, time.monotonic() - begun, cut)
    human = verdict_of() if verdict_of is not None else None
    deferred = None
    if human and human.get("verdict") not in test_window.ENDING_VERDICTS:
        # A person deferred the run (claunch-az237.8.1): the root went on and
        # this runner ran the tests to the end, so the exit is the measured
        # one; the receipt carries the verdict beside the real counts.
        deferred, human = human, None
    if human:
        print(test_window.verdict_line(human))
        code = test_window.VERDICT_EXIT[human["verdict"]]
    tail_excluded = test_tiers.CORE_EXPR in cmd
    # A lifted tail still leaves ``browser`` out (``LIFTED_EXPR``), so a
    # selection holding only harnesses collects nothing under it either; that
    # is the same empty answer as an all-tail selection under the core filter.
    filtered = any(expr in cmd for expr in test_tiers.LANDING_EXPRS)
    if (
        not human
        and code == _PYTEST_NO_TESTS
        and filtered
        and selection_is_all_tail(repo, cmd, environment)
    ):
        # Every selected test is in the slow tail, which this tier leaves to
        # the full sweep: pytest reports "no tests collected" (5), and that is
        # this tier's empty answer, not a failure. A selection that holds no
        # tests even with the tail included stays exit 5.
        print("every selected test is in the slow tail; none ran in this tier")
        code = 0
    finished = datetime.now(timezone.utc)
    output = "".join(lines)
    slow = None
    if not human and not partial_junit:
        try:
            slow = slow_new_tests(
                repo, junit, base,
                slow_test_threshold(slow_seconds, environment), override,
                collected=slow_collected,
            )
        except Exception as exc:            # display only: never the verdict
            print(f"WARNING: slow_new_tests not computed: {exc!r}", file=sys.stderr)
        for line in describe_slow_new_tests(slow):
            print(line)
    write_run_summary(basetemp, {
        "tree": tree,
        "selection": sorted(files),
        "exit_code": code,
        "counts": sweep.parse_counts(output),
        "workers": workers,
        "window": (window or {}).get("class"),
        "started_at": started.isoformat(),
        "finished_at": finished.isoformat(),
    })

    failing = failed_nodeids(output) if code != 0 else []
    comparison = None
    if code == 1 and failing and compare_at and not human:
        if budget is not None and budget.remaining() <= 0:
            budget.record["base"] = "not run: budget spent"
            print(
                f"base comparison: not run, the budget is spent; all "
                f"{len(failing)} failure(s) count as new."
            )
        else:
            comparison = compare_with_base(
                repo, compare_at, files, failing,
                deselect=deselect, override=override, environment=environment,
                avoid=basetemp, with_tail=with_tail, budget=budget,
            )

    verdict = CANNOT_TELL if cannot_tell else (0 if code == 0 else 1)
    if tree is None:
        if comparison is not None and not comparison["new_failures"]:
            return 0
        return verdict

    receipt = {
        "kind": "changed_tests",
        "tree": tree,
        "selection": sorted(files),
        "base": base,
        "repo": str(repo),
        "command": cmd,
        "exit_code": code,
        "counts": sweep.parse_counts(output),
        "failures": sweep._failure_lines(output),
        "session": session_name(),
        "basetemp": basetemp,
        "workers": workers,
        # Where the tool was run from. ``repo`` says which checkout the tree
        # was read from; the cwd says which directory that command stood in,
        # which is what a train receipt could not answer when its 12 red
        # tests had to be re-measured by hand (claunch-sav1d).
        "cwd": os.getcwd(),
        "window": window,
        "started_at": started.isoformat(),
        "finished_at": finished.isoformat(),
        "seconds": round((finished - started).total_seconds(), 1),
        "deselected": sorted(set(deselect)),
        # Which modules the caller added on top of the diff's. `selection` is
        # the whole list either way -- this says why part of it is there, for
        # the reader who cannot find the change that selected it.
        "included": sorted(set(included)),
        "known_failures": known_failures,
        # Which tests did not run, and why; ``counts`` only says how many.
        "skips": None if partial_junit else (sweep.parse_skips(junit) if junit else None),
        # What the file name does not say; see ``reuse_mismatch``.
        REUSE_FIELD: reuse,
        # The run mode when it is not partial; part of the key (selection_key).
        "variant": variant,
        # Did this run leave the tail to the sweep, and how much did that
        # leave out. The command in this same file says so to anyone who reads
        # the ``-m``, but a reader came to the receipt to learn what the green
        # covers, and "nothing was left out" is the whole difference between a
        # harness edit answered and a harness edit skipped (claunch-swoah).
        "tail_excluded": tail_excluded,
        # Counted over the receipt's own tree and selection, and remembered
        # under them (count_tail_tests): passing the tree here means the
        # count's key is the receipt's key even if the run wrote something
        # into the working tree while it ran.
        "tail_counts": count_tail_tests(
            repo, files, deselect=deselect, environment=environment, tree=tree
        ),
        # The browser tier never runs in a landing run (claunch-ry8in); this
        # says so instead of letting the green read as covering it, and
        # ``required`` says whether this change owes ``tools/browser_job.py``.
        # Callers that know the change pass the filled record in ``extra``;
        # without it ``required`` is None (unknown), never False.
        "browser": test_tiers.browser_record(None),
        # Why each module was selected, and from which changed paths
        # (claunch-va4j5). Callers that know the change pass both in
        # ``extra``; without it they are None (unknown), never empty.
        "changed_paths": None,
        "selection_rules": None,
        # Each module's junit time in this run, ``{path: seconds}``. Measured
        # under whatever else the machine ran, and summed per test across
        # workers, so it is not wall time. None when there is no report.
        "module_seconds": (None if partial_junit
                           else sweep.parse_module_seconds(junit) if junit else None),
        # Tests this change added or edited that took longer than the
        # per-test threshold (claunch-dy7ze). Display only; None is unknown
        # (no report, no merge base, or a person ended the run).
        "slow_new_tests": slow,
    }
    if extra:
        receipt.update(extra)
    if remote is not None:
        # Who ran it. A pool worker's baseline exclusions are the receipt's
        # ``known_failures`` record, the dict ``sweep.is_green`` reads; the
        # ``--known-failures`` file stays its path, beside it.
        receipt["remote"] = {
            "machine": remote.get("machine"), "platform": remote.get("platform"),
            "worker": remote.get("worker"), "worker_id": remote.get("worker_id"),
            "job_id": (remote.get("pool") or {}).get("job_id"),
            "python": remote.get("python"), "tree": remote.get("tree"),
            "duration": remote.get("duration"),
            "output_truncated": remote.get("output_truncated"),
            "junit_mode": remote.get("junit_mode"),
        }
        known = sweep.known_failures_of(window)
        if known is not None:
            if known_failures is not None:
                known["path"] = known_failures
            receipt["known_failures"] = known
    if comparison is not None:
        receipt.update(comparison)
    if human or deferred:
        receipt[sweep.HUMAN_VERDICT] = human or deferred
    if budget is not None:
        # What the budget left out and cut off, with predicted and actual
        # seconds per pass (claunch-hnv43). A run it narrowed files under
        # the budget axis, so it never answers for the run without one.
        receipt["budget"] = budget.snapshot()
        if budget.limited:
            variant = budget_variant(variant)
            receipt["variant"] = variant
            receipt[REUSE_FIELD] = rekey(reuse, files, deselect, variant)
    try:
        receipt["commit"] = _git(repo, "rev-parse", "HEAD")
    except LookupError:
        receipt["commit"] = None          # an address for the reader, not the key
    file_receipt(repo, receipt, tree, files, override, deselect, variant)
    if comparison is not None and not comparison["new_failures"]:
        return 0
    return verdict


def compare_with_base(
    repo: Path,
    commit: str,
    files: List[str],
    failing: List[str],
    *,
    deselect: tuple = (),
    override: Optional[Path] = None,
    environment: Optional[dict] = None,
    avoid: Optional[str] = None,
    with_tail: bool = False,
    budget: Optional[Budget] = None,
) -> Optional[dict]:
    """Split ``failing`` into preexisting and new by a run at ``commit``.

    Returns the receipt fields, or None when the base could not be measured
    -- then the receipt carries no split and the gate stays red, as before.
    Printed in full either way: an exit 0 over failing tests is only honest
    if every one of those tests is named on the screen and in the receipt
    (``--check`` and the reviewer read the receipt as a pass).

    The base run reuses this run's window grant rather than queueing for a
    second one, so it adds no ``wait_seconds``; its own duration is
    ``base_seconds``, and ``base_cached`` says when it was read from an
    earlier run instead.
    """
    hit = base_cache_path(
        repo, commit, files, override, deselect, with_tail, failing,
    )
    cached = hit is not None
    base = base_failures(
        repo, commit, files,
        deselect=deselect, override=override, environment=environment,
        avoid=avoid, with_tail=with_tail, only=failing, budget=budget,
    )
    if base is None:
        print(
            f"base comparison: unavailable at {commit[:12]}; all "
            f"{len(failing)} failure(s) count as new."
        )
        return None
    at_base = set(base.get("failed") or [])
    preexisting = [n for n in failing if n in at_base]
    new = [n for n in failing if n not in at_base]
    scope = base.get("scope") or BASE_SCOPE_SELECTION
    if scope == BASE_SCOPE_IDS:
        ran = len(base.get("requested") or []) - len(base.get("not_collected") or [])
        where = (
            f"{ran} of {len(failing)} failing id(s) collected there, "
            f"only those ran"
        )
    else:
        where = (
            f"{len(base.get('ran') or [])} of {len(files)} module(s) exist "
            f"there, the whole selection ran"
        )
    print(
        f"base comparison at {commit[:12]} ({where}"
        f"{', slow tail included' if with_tail else ''}"
        f"{', cached' if cached else ''}): "
        f"{len(preexisting)} preexisting, {len(new)} new."
    )
    missing = [n for n in (base.get("not_collected") or []) if n in failing]
    if missing:
        print(
            f"not collected at base {commit[:12]}: {len(missing)} -- counted "
            f"as new (this branch's own, or a renamed parametrize id):"
        )
        for n in missing:
            print(f"  {n}")
    if preexisting:
        print(
            f"preexisting: {len(preexisting)} failure(s) also fail at base "
            f"{commit[:12]} -- report them, they are not this change's:"
        )
        for n in preexisting:
            print(f"  {n}")
    if new:
        print(f"new failures: {len(new)}")
        for n in new:
            print(f"  {n}")
    else:
        print("new failures: 0")
    return {
        "base_commit": commit,
        "preexisting": preexisting,
        "new_failures": new,
        "base_seconds": base.get("seconds"),
        "base_cached": cached,
        "base_with_tail": with_tail,
        # Which run answered: the whole selection at the base, or only this
        # run's failing ids (claunch-3j2lj.2). A cached full receipt answers
        # an id-only question too, so this can be ``selection`` on a gate
        # that now runs ids.
        "base_scope": scope,
        # Where the base was measured: the checkout, the directory the tool
        # stood in, the basetemp and the identity that named it. A receipt
        # written before claunch-sav1d has none of these, and ``None`` here
        # is "not recorded", never "the same as the head run".
        "base_repo": base.get("repo"),
        "base_cwd": base.get("cwd"),
        "base_worktree": base.get("worktree"),
        "base_basetemp": base.get("basetemp"),
        "base_session": base.get("session"),
        "base_receipt": str(hit if hit is not None else base_receipt_path(
            repo, commit, files, override, deselect, with_tail,
            ids=sorted(set(failing)) if scope == BASE_SCOPE_IDS else None,
        )),
    }


def collect_nodeids(
    repo: Path,
    files: List[str],
    *,
    deselect: tuple = (),
    environment: Optional[dict] = None,
    expr: str = test_tiers.CORE_EXPR,
) -> Optional[List[str]]:
    """The node ids of ``files`` that ``-m expr`` keeps, by ``pytest --collect-only -q``.

    ``expr`` is the core tier by default. A promoted sampling run also asks
    for :data:`test_tiers.PROMOTED_TAIL_EXPR` over the same ``files``, so
    the tail it adds to the sample is the selection's own tail and nothing
    from outside it.

    None when pytest could not collect (exit other than 0 and 5): the caller
    then runs the whole selection, which is what the gate did before sampling
    existed -- a sample of an unknown collection is no sample.
    """
    cmd = [
        "uv", "run", "--no-sync", "pytest", *files, "--collect-only", "-q",
        "-m", expr, "-p", "no:cacheprovider",
    ]
    for nodeid in deselect:
        cmd += ["--deselect", nodeid]
    done = subprocess.run(
        cmd, cwd=str(repo), capture_output=True, text=True, errors="replace",
        env=environment,
    )
    if done.returncode not in (0, _PYTEST_NO_TESTS):
        tail = (done.stdout + done.stderr).strip().splitlines()[-5:]
        print(
            f"WARNING: collection for the sample failed (exit {done.returncode}); "
            f"running the whole selection instead:\n  " + "\n  ".join(tail),
            file=sys.stderr,
        )
        return None
    return [
        line.strip() for line in done.stdout.splitlines()
        if "::" in line and not line.startswith(" ")
    ]


def tail_reason_for(mode: str, *, forced: bool, promotes: bool) -> Optional[str]:
    """Which door this run came in through, as the receipt spells it.

    ``None`` means the tail was left out, which is the default and the only
    answer that is not an exception. The three others name their door so a
    reader cannot mistake a hand-forced run for one this gate promoted
    (``claunch-swoah``).

    Ordered: ``full`` runs with the tail because the whole suite is every
    test, and it does so whether or not ``--with-tail`` was typed, so it is
    asked first. ``--with-tail`` is a person's instruction and outranks the
    gate's own judgement -- both lift the same tail, but the receipt must say
    which one asked.
    """
    if mode == test_tree.FULL:
        return test_tree.FULL
    if forced:
        return "--with-tail"
    if promotes:
        return "harness"
    return None


def receipt_variant(mode: str, mode_variant: str, with_tail: bool) -> str:
    """The receipt key's variant: the run mode and the tail, as two axes.

    They used to be one field, and the tail was not in it at all. A run that
    lifted the tail therefore filed its green under the same name as the
    core-only run it exists to be the exception to, and each silently answered
    for the other (``claunch-swoah``).

    ``full`` already implies the tail (``with_tail = args.with_tail or mode ==
    FULL``), so it keeps its own spelling -- appending ``+tail`` there would
    move every full run's key to say something the name already says.

    ``sampling`` composes when it is still a sample: a run the harness door
    promoted keeps sampling (claunch-3j2lj.1) and files under
    ``sampling:<rate>+tail``, so its green never answers for a promoted run of
    the whole selection (``tail``) nor the other way round. ``--with-tail``
    turns sampling off, which ``main`` spells as an empty ``mode_variant``,
    and that run is the whole selection plus the tail: ``tail``.
    """
    if not with_tail or mode == test_tree.FULL:
        return mode_variant
    if not mode_variant:
        return test_tiers.TAIL_VARIANT
    return f"{mode_variant}+{test_tiers.TAIL_VARIANT}"


def sampling_variant(rate: float, seed: Optional[str]) -> str:
    """The receipt-key variant of a sampled run (see :func:`selection_key`).

    The default seed is the tree, which the key already holds, so only an
    explicit ``--seed`` is spelled into the variant.
    """
    return f"{test_tree.SAMPLING}:{rate:g}" + (f":{seed}" if seed else "")


def describe_sample(smp, tree, rate: float, seed: str) -> None:
    modules = len(smp.modules)
    print(
        f"sampling: first pass runs {len(smp.picked)} of {smp.total} test(s) "
        f"in {modules} module(s) (rate {rate:g}, seed {seed[:12]})"
    )
    for module, (node, picked, total) in sorted(smp.modules.items()):
        importance = tree.nodes[node].importance
        if tree.critical.get(node) is False:
            importance += ", critical only when its when_changed paths change"
        print(f"  {module}  {picked}/{total}  [node {node}, {importance}]")


def write_argsfile(nodeids: List[str]) -> Path:
    """The first pass's node ids as a pytest ``@argsfile``, in the session scratch.

    Not on the command line: a module-wide sample is thousands of node ids
    and Windows caps a command line at 32k characters. Not in the basetemp
    either -- pytest empties that at startup.
    """
    scratch = os.environ.get("CLAUNCH_SCRATCH") or None
    fd, name = tempfile.mkstemp(prefix="sample-", suffix=".args", dir=scratch)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(nodeids) + "\n")
    return Path(name)


def run_sampled(
    repo: Path,
    files: List[str],
    *,
    grant,
    measured: Optional[str],
    base: str,
    receipts: Optional[Path],
    basetemp: Optional[str],
    deselect: tuple,
    included: tuple,
    known_failures: Optional[str],
    compare_at: Optional[str],
    reuse: Optional[dict],
    rate: float,
    seed: Optional[str],
    tail_reason: Optional[str] = None,
    browser: Optional[dict] = None,
    why: Optional[dict] = None,
    with_tail: bool = False,
    variant: Optional[str] = None,
    slow_seconds: Optional[float] = None,
    budget: Optional[Budget] = None,
    rules: Optional[Dict[str, List[str]]] = None,
) -> int:
    """The ``sampling`` mode: a sampled pass, then the failed nodes in full.

    ``budget`` (claunch-hnv43) caps the sample: :meth:`Budget.fit` keeps the
    sampled modules whose predicted time fits what is left minus
    :data:`RED_RESERVE_SECONDS` (``rules``, the selection's
    ``selection_rules``, orders them), and the second pass keeps its failing
    modules and fits the rest into what the first pass left.

    Pass 1 runs :func:`test_tree.sample` of the selection's core tests. Green
    is the verdict. Red names the failing node ids; pass 2 runs the failing
    modules, the selection's modules of their nodes, and every module of a
    declared node that failed, sits below one or depends on one
    (:func:`test_tree.narrow_expansion`, claunch-bq56v), and its exit is the
    verdict. Pass 2 files its receipt under the selection's
    sampling key, so ``--check`` and ``merge_ready`` read the final verdict;
    pass 1's red receipt is kept beside it (``keep_earlier_receipt``).

    ``with_tail`` is the harness door's promotion (claunch-3j2lj.1): the
    selection's tail tests (:data:`test_tiers.PROMOTED_TAIL_EXPR`, collected
    over ``files`` only) join pass 1 in full rather than by sample, and every
    pass, and the base comparison beside it, runs with the lifted ``-m``.
    ``variant`` is the key ``main`` derived (``sampling:<rate>+tail`` when
    promoted). A promoted run that ends up running the whole selection -- a
    collection failed, or the sample is all of it -- files under
    :data:`test_tiers.TAIL_VARIANT` instead, because that is what it ran.
    """
    variant = variant or sampling_variant(rate, seed)
    # What a pass over the whole selection is, when it comes to that: still
    # the sampled key unpromoted (as before), the promoted-whole key promoted.
    whole_variant = test_tiers.TAIL_VARIANT if with_tail else variant
    environment = grant.child_env()
    try:
        # No changed paths (no ``why``) keeps every critical node critical.
        tree = test_tree.load_tree(repo, (why or {}).get("changed_paths"))
    except (ValueError, OSError) as exc:
        print(f"cannot tell: {test_tree.TREE_FILE}: {exc}")
        return CANNOT_TELL
    nodeids = collect_nodeids(repo, files, deselect=deselect, environment=environment)
    tail_ids: List[str] = []
    if with_tail and nodeids:
        collected_tail = collect_nodeids(
            repo, files, deselect=deselect, environment=environment,
            expr=test_tiers.PROMOTED_TAIL_EXPR,
        )
        if collected_tail is None:
            # The tail this run owes cannot be named, so a sample of the core
            # would leave it out unseen: run the whole selection instead.
            nodeids = None
        else:
            tail_ids = collected_tail
    used_seed = seed or measured or "0"
    smp = test_tree.sample(nodeids, tree, rate=rate, seed=used_seed) if nodeids else None
    if smp is not None:
        describe_sample(smp, tree, rate, used_seed)
        if with_tail:
            print(
                f"sampling: promoted -- the selection's {len(tail_ids)} tail "
                f"test(s) ({test_tiers.PROMOTED_TAIL_EXPR}) run in full beside the sample"
            )
    if smp is None or smp.complete:
        if smp is not None:
            print("sampling: the sample is the whole selection; one pass.")
        run_files = list(files)
        if budget is not None:
            if nodeids:
                whole = by_module(nodeids + [n for n in tail_ids if n not in set(nodeids)])
                costs, sources = costs_of(budget.estimates or Estimates(), whole)
                kept = set(budget.fit(
                    "1", costs, sources,
                    reserve=BASE_RESERVE_SECONDS if compare_at else 0.0,
                    width=pass_width(grant.advisory_n, len(costs)), seed=used_seed,
                    tree=tree, rank=rule_rank(rules),
                ))
                run_files = [f for f in files if f in kept or f not in costs]
            else:
                print(
                    "budget: the selection could not be collected, so nothing is "
                    "left out; the run is cut off if it outlasts the budget"
                )
        cmd = apply_worker_advice(
            build_command(run_files, basetemp=basetemp, deselect=deselect, with_tail=with_tail),
            grant.advisory_n,
        )
        print(f"$ {' '.join(cmd)}", flush=True)
        return run_and_record(
            repo, files, cmd, measured, base, receipts,
            slow_seconds=slow_seconds,
            environment=environment, window=grant.receipt(), deselect=deselect,
            verdict_of=grant.verdict,
            included=included, known_failures=known_failures,
            compare_at=compare_at,
            reuse=reuse if whole_variant == variant else rekey(reuse, files, deselect, whole_variant),
            variant=whole_variant,
            with_tail=with_tail,
            extra={"mode": test_tree.SAMPLING, "sample": None, "tail_reason": tail_reason,
                   **({"browser": browser} if browser is not None else {}), **(why or {})},
            budget=budget, pass_label="1", start=bool(run_files),
        )

    sample_record = {
        "rate": rate, "seed": used_seed, "picked": len(smp.picked),
        "collected": smp.total,
        "modules": {m: list(v) for m, v in sorted(smp.modules.items())},
        # Which declared critical nodes were critical in this run (claunch-hnv43).
        "critical": dict(tree.critical),
    }
    if with_tail:
        sample_record["tail"] = len(tail_ids)
    first_ids = smp.picked + [n for n in tail_ids if n not in set(smp.picked)]
    first_modules = len(smp.modules)
    if budget is not None:
        costs, sources = costs_of(budget.estimates or Estimates(), by_module(first_ids))
        kept = set(budget.fit(
            "1", costs, sources, reserve=RED_RESERVE_SECONDS,
            width=pass_width(grant.advisory_n, len(costs)), seed=used_seed,
            tree=tree, rank=rule_rank(rules),
        ))
        first_ids = [n for n in first_ids if test_tree.module_of(n) in kept]
        first_modules = len(kept)
    argsfile = write_argsfile(first_ids)
    lines: List[str] = []
    try:
        cmd1 = apply_worker_advice(
            build_command(
                files, basetemp=basetemp, deselect=deselect,
                args=[f"@{argsfile}"], units=first_modules, with_tail=with_tail,
            ),
            grant.advisory_n,
        )
        print(f"$ {' '.join(cmd1)}", flush=True)
        code1 = run_and_record(
            repo, files, cmd1, measured, base, receipts,
            slow_seconds=slow_seconds, slow_collected=nodeids,
            environment=environment, window=grant.receipt(), deselect=deselect,
            verdict_of=grant.verdict,
            included=included, known_failures=known_failures,
            # Red pass 1 is answered by pass 2, not by a base run of the
            # whole selection; pass 2 makes the comparison.
            compare_at=None, reuse=reuse, variant=variant,
            extra={"mode": test_tree.SAMPLING, "pass": 1, "sample": sample_record,
                   "tail_reason": tail_reason,
                   **({"browser": browser} if browser is not None else {}), **(why or {})},
            output_lines=lines,
            budget=budget, pass_label="1", start=bool(first_ids),
        )
    finally:
        try:
            argsfile.unlink()
        except OSError:
            pass
    first = grant.verdict()
    if first and first.get("verdict") in test_window.ENDING_VERDICTS:
        # A person ended the first pass; their verdict is the answer, and
        # there is no second pass to run (claunch-az237.8). A deferred run
        # (claunch-az237.8.1) goes on as if unjudged.
        return code1
    if code1 == CANNOT_TELL:
        return code1
    if code1 == 0:
        print(
            f"sampling: first pass green ({len(first_ids)} of {smp.total} "
            f"test(s)); no node failed, nothing to expand."
        )
        return 0

    failed = failed_nodeids("".join(lines))
    if failed:
        nodes, modules, expansion_rules = test_tree.narrow_expansion(
            failed, tree, files, test_tree.repo_modules(repo)
        )
    else:
        # Red with no node id to follow (a crash, an interrupted run): the
        # whole selection is what the first pass stood for.
        nodes, modules, expansion_rules = [], list(files), None
    print(
        f"sampling: first pass red ({len(failed)} failing node id(s)); second "
        f"pass runs {len(modules)} module(s) of {len(nodes)} node(s) "
        f"(the failing modules, the selection's modules of their nodes, the "
        f"declared nodes they reach):"
    )
    for name in nodes:
        print(f"  node {name}")
    for module in modules:
        why_in = f"  [{expansion_rules[module]}]" if expansion_rules else ""
        print(f"  {module}{why_in}")
    if budget is not None and modules:
        estimates = budget.estimates or Estimates()
        known = by_module((nodeids or []) + tail_ids)
        costs, sources = {}, {}
        for module in modules:
            if module in known:
                seconds, sources[module] = estimates.of_ids(module, known[module])
                costs[module] = (len(known[module]), seconds)
            else:
                tests, seconds, sources[module] = estimates.of_module(module)
                costs[module] = (tests, seconds)
        rules2 = expansion_rules or {}
        kept = set(budget.fit(
            "2", costs, sources,
            reserve=BASE_RESERVE_SECONDS if compare_at else 0.0,
            width=pass_width(grant.advisory_n, len(costs)), seed=used_seed, tree=tree,
            rank={m: EXPANSION_RANK.get(r, 0) for m, r in rules2.items()},
            keep=[m for m, r in rules2.items() if r == test_tree.EXPANDED_FAILED],
        ))
        modules = [m for m in modules if m in kept]
        if not modules and not failed:
            print("budget: no second-pass module fits; the first pass's red stands")
            return code1
    cmd2 = apply_worker_advice(
        build_command(modules, basetemp=basetemp, deselect=deselect, with_tail=with_tail),
        grant.advisory_n,
    )
    print(f"$ {' '.join(cmd2)}", flush=True)
    return run_and_record(
        repo, files, cmd2, measured, base, receipts,
        slow_seconds=slow_seconds,
        environment=environment, window=grant.receipt(), deselect=deselect,
        verdict_of=grant.verdict,
        included=included, known_failures=known_failures,
        compare_at=compare_at, reuse=reuse, variant=variant, with_tail=with_tail,
        extra={
            "mode": test_tree.SAMPLING, "pass": 2, "sample": sample_record,
            "first_pass_failures": failed, "expanded_nodes": nodes,
            "expanded_modules": modules,
            # Why each module is in pass 2 (test_tree.EXPANDED_*); None when
            # no node id was read and pass 2 is the whole selection.
            "expansion_rules": expansion_rules, "tail_reason": tail_reason,
            **({"browser": browser} if browser is not None else {}), **(why or {}),
        },
        budget=budget, pass_label="2", observed=tuple(failed), start=bool(modules),
    )


def relations_tried(rel: str) -> str:
    """Which relationships were looked for on this path, and came back empty.

    "Nothing maps to it" is not a size until the reader knows what was
    searched for. A path that no *import* reaches is a different statement
    from a path that no test *names*, and from one no table drives -- and the
    fix differs in each case. Naming the relations turns a bare "none" into
    something a reviewer can disagree with.

    Required by the landing-request rule as of this round: the line that says
    what the selection did not cover also says which relation was swept for
    (reference, import, execution). Pointed out by s181; ``claunch-uf7m``
    carries the ruling.
    """
    p = Path(rel)
    if _is_source(p):
        tried = [f"same-named test (tests/test_{p.stem}.py)"]
        if module_name(rel):
            tried.append("direct import by a test")
        if not _is_dunder(p):
            tried.append(f"a test naming {needle(p.name)!r}")
        return ", ".join(tried)
    return f"a test naming {needle(p.name)!r}, EXPLICIT_GUARDS"


def _base_note(how: str) -> str:
    """How the base was arrived at, for the line that reports the selection.

    A number is only readable next to the axis it was measured on, and this
    tool's axis moved -- so the output says which one it stood on rather than
    leaving the reader to infer it from a command line they may not have.
    """
    return " (upstream)" if how == "upstream" else ""


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="changed_tests",
        description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=STREAMS,
    )
    ap.add_argument(
        "--repo",
        default=None,
        help=(
            "the checkout to measure (default: the one this session stands "
            "in, per cflow.checkout.own_checkout, falling back to the "
            "working directory)"
        ),
    )
    ap.add_argument(
        "--base",
        default=DEFAULT_BASE,
        help=(
            f"ref to diff against (default: {DEFAULT_BASE!r}). "
            f"{BASE_AUTO!r} reads the branch's upstream -- what a stacked "
            f"worker branch integrates into -- and falls back to "
            f"{DEFAULT_BASE!r}, loudly, when none is set or when the only "
            f"upstream is this branch's own remote copy"
        ),
    )
    ap.add_argument(
        "--list",
        action="store_true",
        dest="list_only",
        help="print the selection and the command, run nothing",
    )
    ap.add_argument(
        "--basetemp",
        default=None,
        help=(
            "pytest scratch root for this run (default: a fresh "
            "<root>/<session>c<MMDDHHMMSS>, <root> being C:/t on Windows and "
            "<launcher home>/basetemp elsewhere). Pass one to pin a run's timeline "
            "to a name you chose; it must not be a path another run is using, "
            "because pytest empties it at startup"
        ),
    )
    ap.add_argument(
        "--check",
        action="store_true",
        help="read the receipt only, never run: 0 green, 2 no receipt (abstain)",
    )
    ap.add_argument(
        "--no-reuse",
        action="store_true",
        help=(
            "run even if a green receipt already answers for this tree; the "
            "earlier receipt is kept beside the new one as "
            "<key>@<its started_at>.json and --check keeps answering with "
            "the newest"
        ),
    )
    ap.add_argument(
        "--receipts",
        type=Path,
        default=None,
        help="override the receipt root (tests)",
    )
    ap.add_argument(
        "--deselect",
        action="append",
        default=[],
        metavar="NODEID",
        help=(
            "leave this node id out of the run (pytest --deselect; repeatable). "
            "Recorded in the receipt and part of its key"
        ),
    )
    ap.add_argument(
        "--include",
        action="append",
        default=[],
        metavar="MODULE",
        help=(
            "also run this module, which the change does not reach (repeatable); "
            "recorded in the receipt's selection and part of its key. A path "
            "that is not a file here fails before anything runs"
        ),
    )
    ap.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="MODULE",
        help=(
            "run exactly these modules instead of the ones the change selects "
            "(repeatable; claunch-hu29j). For a re-measurement whose advance "
            "check (tools/merge_ready.py) proved the rest of the selection "
            "reads nothing that moved. Recorded in the receipt's selection and "
            "part of its key, so it never answers for the whole selection. "
            "Refused with --full: the suite is not a module list"
        ),
    )
    ap.add_argument(
        "--known-failures",
        type=Path,
        default=None,
        metavar="FILE",
        help=(
            "a file of node ids to deselect, one per line, '#' comments; "
            "recorded in the receipt like --deselect"
        ),
    )
    ap.add_argument(
        "--defer-aware",
        action="store_true",
        help=(
            "accepted for compatibility, and now the default (claunch-tp3ih.1): "
            "a daemon grant runs its tests in a runner process, and on a defer "
            "this process exits 75 at once while the runner runs them to the end "
            "and files the receipt with the real result and the verdict. Kept so "
            "callers and workflow prose that still pass it are not broken"
        ),
    )
    # The one way to turn the default off, and not a caller's choice: a run whose
    # tree is deleted right after it (a hand re-measure in a scratch directory
    # that nobody hands to ``--then``) cannot give a runner anything to measure,
    # and improv-worker-v2's mode=main rounds ask for it (their landing step is
    # skipped, so a deferred row has nothing to be landed by and stays
    # unsettled — claunch-tp3ih.1 d-mode-main). preview_land.py no longer
    # passes it: it hands its clean-up and its ref to ``--then`` instead
    # (claunch-az237.8.4). Suppressed from --help so it does not read as an
    # option a person picks.
    ap.add_argument(
        "--no-defer",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    ap.add_argument(
        "--no-setup",
        action="store_true",
        help="do not check or prepare the tree before the run (daemon.window_setup, "
        "claunch-fdb2r)",
    )
    # What runs once the measurement has ended, in the process that measured
    # (claunch-az237.8.4): the one that ran the tests, so a deferred run's
    # runner, which outlives the root that exited 75. preview_land.py gives it
    # the step that writes its preview ref and removes its scratch worktree.
    ap.add_argument(
        "--then-json",
        default=None,
        metavar="JSON",
        help=argparse.SUPPRESS,
    )
    ap.add_argument(
        "--with-tail",
        action="store_true",
        help=(
            "also run the slow tail (worktree, slow_shim, browser tests) in the "
            "selected modules; by default it is left to the full sweep"
        ),
    )
    ap.add_argument(
        "--no-compare-base",
        action="store_true",
        help=(
            "on a red run, do not re-run the selection at the merge base to "
            "split preexisting failures from new ones (claunch-wuaup)"
        ),
    )
    modes = ap.add_mutually_exclusive_group()
    modes.add_argument(
        "--mode",
        choices=test_tree.MODES,
        default=None,
        help=(
            "sampling: representatives plus a seeded sample of each selected "
            "module, then the failing nodes (and the nodes below and depending "
            "on them) in full; partial: every test of the selected modules; "
            "full: pytest tests, the slow tail included. Default: "
            f"${test_tree.MODE_ENV}, else full when ${test_tree.CI_ENV} is set, "
            "else sampling (claunch-ce872)"
        ),
    )
    modes.add_argument(
        "--sampling", dest="mode", action="store_const", const=test_tree.SAMPLING,
        help="same as --mode sampling",
    )
    modes.add_argument(
        "--no-sampling", dest="mode", action="store_const", const=test_tree.PARTIAL,
        help="same as --mode partial: run every test of the selected modules",
    )
    modes.add_argument(
        "--full", dest="mode", action="store_const", const=test_tree.FULL,
        help="same as --mode full: run the whole suite, slow tail included",
    )
    ap.add_argument(
        "--sample-rate",
        type=float,
        default=test_tree.DEFAULT_RATE,
        help=(
            "share of a normal-importance module's non-representative tests "
            f"the sampled pass runs (default {test_tree.DEFAULT_RATE:g})"
        ),
    )
    ap.add_argument(
        "--seed",
        default=None,
        help="sample seed (default: the tree hash, so each edit moves the sample)",
    )
    ap.add_argument(
        "--slow-test-seconds",
        type=float,
        default=None,
        help=(
            "per-test junit time above which a test this change added or "
            "edited is listed in the receipt's slow_new_tests (display only; "
            f"default ${SLOW_TEST_ENV} or {SLOW_TEST_SECONDS:g})"
        ),
    )
    ap.add_argument(
        "--budget",
        type=float,
        default=None,
        metavar="SECONDS",
        help=(
            "time budget of a sampling or partial run, from the window grant to "
            "the end of its base comparison (claunch-hnv43): modules whose "
            "predicted time does not fit are left out, and a run still going "
            "when it runs out is stopped and exits 2 (cannot tell) unless it "
            f"saw a failure. 0 turns it off. Default: ${test_tree.BUDGET_ENV}, "
            f"else {test_tree.DEFAULT_BUDGET:g}. --full and --with-tail have none"
        ),
    )
    args = ap.parse_args(argv)
    _THEN.clear()
    _HANDED_TO_RUNNER.clear()
    if args.then_json:
        try:
            then = json.loads(args.then_json)
        except ValueError:
            then = None
        if not _then_allowed(then):
            print("--then-json runs only preview_land.py --finish-preview "
                  "(a JSON list: interpreter, its path, --finish-preview, spec)",
                  file=sys.stderr)
            return CANNOT_TELL
        _THEN.append(then)
    slow_seconds = slow_test_threshold(args.slow_test_seconds)
    try:
        mode, how_mode = test_tree.resolve_mode(args.mode, os.environ)
        budget_seconds, how_budget = test_tree.resolve_budget(args.budget, os.environ)
    except ValueError as exc:
        print(f"cannot tell: {exc}")
        return CANNOT_TELL
    if not 0.0 <= args.sample_rate <= 1.0:
        print(f"cannot tell: --sample-rate {args.sample_rate} is outside 0..1")
        return CANNOT_TELL
    with_tail = args.with_tail or mode == test_tree.FULL
    # The mode's own identity, kept apart from the tail because they are two
    # axes of one receipt key (claunch-ce872): a sampled green must not answer
    # for a run of all the modules. Spelled as it always was, so no receipt
    # already on disk moves.
    mode_variant = ""
    if mode == test_tree.SAMPLING and not with_tail:
        mode_variant = sampling_variant(args.sample_rate, args.seed)
    elif mode == test_tree.FULL:
        mode_variant = test_tree.FULL

    repo, how_repo = _resolve_repo(args.repo)
    # Printed before anything is measured, because every number below is
    # about this directory and a reader who assumes it is the working
    # directory reads the whole report as being about a different tree.
    print(f"tree    : {repo}  ({how_repo})")
    print(f"mode    : {mode}  ({how_mode}; {test_tree.env_mode_note()})")
    # The budget is the targeted tier's (claunch-hnv43): a person's --with-tail
    # and the suite (--full) run to the end, as the sweep does.
    if mode == test_tree.FULL or args.with_tail:
        budget_seconds = None
        print(f"budget  : off ({'--full' if mode == test_tree.FULL else '--with-tail'})")
    elif budget_seconds is None:
        print(f"budget  : off ({how_budget})")
    else:
        print(
            f"budget  : {budget_seconds:g}s from the window grant ({how_budget}; "
            f"{test_tree.BUDGET_ENV}={os.environ.get(test_tree.BUDGET_ENV, '')!r})"
        )
    elsewhere = foreign_cwd(repo, how_repo)
    if elsewhere is not None:
        print(
            f"WARNING: the working directory is in another work tree, "
            f"{elsewhere}, and this measures the session's tree above, not "
            f"that one.\n"
            f"  Right for a step's verify (it runs in the run's directory). "
            f"Wrong for a re-measure on a preview merge: there the numbers "
            f"below, or a receipt reused for them, describe the session's "
            f"tree (claunch-873ys). To measure the preview, give it its own "
            f"environment and name it:\n"
            f"    uv sync --extra test --directory {elsewhere}\n"
            f"    uv run --directory {elsewhere} --no-sync python "
            f"tools/changed_tests.py --repo {elsewhere} --base <target>"
        )
    try:
        base, how = resolve_base(repo, args.base)
    except integration_target.UnreadableUpstream as exc:
        # git named an upstream (or its pairing) in bytes that are not utf-8.
        # Folding that into master would measure against a base git did not
        # name (claunch-kmseh), so no verdict.
        print(f"cannot tell: {exc}")
        return CANNOT_TELL
    if how == "self-tracking":
        print(
            f"WARNING: --base {BASE_AUTO} found this branch's own remote copy "
            f"as its upstream, which is a push destination and not a branch to "
            f"measure against; measuring against {DEFAULT_BASE!r} instead.\n"
            f"  Against that copy the selection is everything the repository "
            f"changed since the last push, not this round: 102 paths -> 114 "
            f"modules here, for a session that had committed nothing "
            f"(claunch-d4yo).\n"
            f"  If this branch does integrate into another one, name it:\n"
            f"    git branch --set-upstream-to=<integration branch>"
        )
    if how == "no-upstream":
        print(
            f"WARNING: --base {BASE_AUTO} found no upstream for this branch; "
            f"measuring against {DEFAULT_BASE!r}.\n"
            f"  That is right for a branch cut from {DEFAULT_BASE}, and is the "
            f"wrong axis for one stacked on an integration branch -- there it "
            f"counts the whole batch as this round's change (claunch-eghh: "
            f"93/119, 95/119 and 1945 tests in 221s, for rounds of four to six "
            f"files).\n"
            f"  Name the branch you integrate into, which the alignment gate "
            f"reads from the same place:\n"
            f"    git branch --set-upstream-to=<integration branch>"
        )
    try:
        paths = changed_paths(repo, base)
    except LookupError as exc:
        print(f"cannot tell: {exc}")
        return CANNOT_TELL

    # One mapping for both the selection and the receipt's ``selection_rules``
    # (claunch-va4j5): its keys are ``select(repo, paths)``.
    rules = selection_rules(repo, paths)
    files = list(rules)
    # Widened before anything reads the selection -- the hop list, the
    # command, the receipt's `selection`, its key, and `--check`'s lookup all
    # stand on this one list, so an included module is covered by the run or
    # by the receipt that says a run happened.
    named, problem = resolve_includes(repo, args.include)
    if problem is not None:
        print(f"cannot tell: --include {problem}")
        return CANNOT_TELL
    # Only what the diff did not already reach. A module named on the command
    # line that the diff selected too is still derived from the change, and
    # calling it "not derived" is a false statement to the reader who then
    # looks for a change behind it (claunch-23r7d.1.1). The selection below is
    # the union either way, so `selection_key` and `--check` do not move.
    derived = set(files)
    included = [f for f in named if f not in derived]
    if named:
        files = sorted(derived | set(named))
    if args.only:
        if mode == test_tree.FULL:
            print("cannot tell: --only names modules and --full runs the suite")
            return CANNOT_TELL
        only, problem = resolve_includes(repo, args.only)
        if problem is not None:
            print(f"cannot tell: --only {problem}")
            return CANNOT_TELL
        print(
            f"narrowed: --only runs {len(only)} module(s) instead of the "
            f"{len(files)} the change selects (claunch-hu29j)"
        )
        files, included = sorted(set(only)), []
    deselect = list(args.deselect)
    if args.known_failures is not None:
        try:
            for nodeid in read_known_failures(args.known_failures):
                if nodeid not in deselect:
                    deselect.append(nodeid)
        except OSError as exc:
            print(f"cannot tell: --known-failures {args.known_failures}: {exc}")
            return CANNOT_TELL
    deselect = tuple(deselect)
    loose = unmapped(repo, paths)
    if loose:
        # Printed whether or not anything was selected: a change can map
        # partly, and the mapped part passing is exactly what makes the
        # unmapped part easy to miss.
        print(
            f"WARNING: {len(loose)} changed path(s) map to no test module. "
            f"This gate says nothing about them -- not that they are fine:"
        )
        for rel in loose:
            print(f"  {rel}  (searched: {relations_tried(rel)})")
        print(
            "  Check by hand (grep -rl '<filename>' tests/) and, if something "
            "guards them, add it to EXPLICIT_GUARDS in this file. If the "
            "change is broad, ask the leader for a full sweep."
        )
    else:
        # Said out loud, because the alternative is saying it by staying
        # silent -- and silence here is indistinguishable from a build of
        # this tool that had no such check. A landing request has to carry
        # this line either way; it should be able to quote it rather than
        # infer it from an absent block (merger-r5, 2026-08-27).
        print(
            f"all {len(paths)} changed path(s) map to at least one test module."
        )

    hops = reached_indirectly(repo, paths, files)
    if hops:
        # After the unmapped warning and before the selection, because it is
        # about what the selection does NOT say. See reached_indirectly.
        print(
            f"NOTE: {len(hops)} test module(s) reach a changed file one import "
            f"hop further out than rule 2b follows, and were NOT selected. This "
            f"gate did not run them:"
        )
        for name, rel, via in hops:
            print(f"  {name}  <- {rel} via {via}")
        print(
            "  Direct imports only is measured, not an oversight: the "
            "transitive closure selects a median 42% of this suite per source "
            "module. This list is here so that a selection which looks healthy "
            "cannot hide the module that actually guards the change "
            "(claunch-a9t). Judge it, or run one of them by hand."
        )
    else:
        print("no test module sits one import hop outside this selection.")

    if mode == test_tree.FULL:
        # The selection above is printed for the reader; the run is the suite.
        print(
            f"full: running the whole suite (pytest tests, slow tail included) "
            f"instead of the {len(files)} selected module(s)."
        )
        files, included = ["tests"], []

    # A change that reached a browser harness lifts the tail for this run
    # (claunch-swoah). Without it the tier answers a harness edit with a green
    # about the 296 tests left after the 86 that matter were removed -- which
    # is exactly what happened on claunch-q72iy's round (T0 1123 green, the
    # edited harness red).
    #
    # This is a property of the change, not of the markers: ``browser`` still
    # means "slow", the tail is still what the sweep owns, and a round that
    # touched no harness pays nothing. ``-m`` is global, so lifting it lifts
    # every tail test in the selection -- one per harness when the selection is
    # the topology module alone, plus the handful of slow tests in other
    # modules that the global ``-m`` drags in when it is the 30 modules
    # ``app.js`` reaches. The receipt's ``tail_counts`` carries the number for
    # the run; none is parked here. Explicit ``--with-tail`` says the same
    # thing by hand.
    promoted = with_tail
    # Whether this run lifts the tail is one decision; *how* it came to be
    # lifted is a second. They are asked separately so the label cannot be
    # the thing that makes the promotion happen -- coupling them meant that
    # changing what the receipt says about the harness door also silently
    # stopped the harness door from promoting (measured: a mutation of the
    # label alone reddened four tests, three of them about the promotion).
    if mode != test_tree.FULL and not args.with_tail and test_tiers.promotes_tail(paths):
        promoted = True
        print(
            "promoted: this change reaches the browser harnesses "
            f"({', '.join(p for p in test_tiers.HARNESS_PATHS)}), so this run "
            "lifts the slow tail instead of leaving it to the sweep "
            "(claunch-swoah) -- except the browser harnesses themselves."
        )
    # The browser tier is never run here, promoted or not (claunch-ry8in):
    # one run on this machine flips, so it may not decide a landing gate. The
    # receipt says so, and says whether this change reaches the harnesses.
    browser = test_tiers.browser_record(paths)
    # Why the selection is what it is, for the receipt (claunch-va4j5): the
    # paths it was derived from and the rule that reached each module. Read
    # from the same mapping ``select`` used. Under ``--full``/``--only`` it
    # still describes what the change selected; ``selection`` is what ran.
    why = {
        "changed_paths": list(paths),
        "selection_rules": with_includes(rules, included),
    }
    if browser["required"]:
        print(
            "browser: required, not run here: separate job -- the delayed sweep "
            f"runs '{test_tiers.BROWSER_JOB} --post-landing' on the landed tip and "
            "reports a regression as a fix issue; nothing to run before landing "
            "(claunch-rq1x6)."
        )
    # How the tail came to be lifted, spelled for the receipt: a later reader
    # must not mistake a hand-forced run for one this gate decided to promote
    # (claunch-swoah). None when the tail was left out, which is the default.
    #
    # Decided by :func:`tail_reason_for` rather than inline so all four doors
    # are reachable from a unit test: a real ``full`` run needs a sweep-class
    # window this suite cannot grant, so an inline ``full`` branch had no test
    # at all (found by mutating it to ``None``: 213 still passed).
    tail_reason = tail_reason_for(
        mode, forced=args.with_tail, promotes=test_tiers.promotes_tail(paths)
    )
    # Everything below reads the tail from this one name: the command, the
    # base comparison that must measure the same set (claunch-yydhs.1.1), the
    # all-tail exit-5 answer, and the receipt key.
    with_tail = promoted

    if not files:
        print(
            f"no test modules map to this change ({len(paths)} path(s) touched "
            f"vs {base}{_base_note(how)}) -- nothing for this gate to run. The step's "
            f"done_when still asks your report for numbers and scenarios."
        )
        return 0                          # a pass, for --check too: see below

    # The key has two axes here and they used to be one field; see
    # :func:`receipt_variant` for the table and the reasons behind it.
    variant = receipt_variant(mode, mode_variant, promoted)
    # Whether this run samples. ``--with-tail`` turns sampling off, as it
    # always has; the harness door's promotion does not (claunch-3j2lj.1):
    # a promoted sampling run samples the core and adds the selection's tail
    # in full, so the promotion costs a sample rather than the selection.
    sampled = mode == test_tree.SAMPLING and not args.with_tail

    units = MAX_WORKERS if mode == test_tree.FULL else None
    cmd = build_command(
        files, basetemp=args.basetemp, deselect=deselect, with_tail=promoted,
        units=units,
    )
    print(
        f"{len(files)} test module(s) selected from {len(paths)} changed path(s) "
        f"vs {base}{_base_note(how)}:"
    )
    for f in files:
        print(f"  {f}")
    if included:
        # Said apart from the derivation, because a reader who assumes every
        # module came from the diff will look for the change that put it
        # there and not find one. A module the diff did reach is not in this
        # list even when --include named it: that change does exist.
        print(f"{len(included)} of them named by --include, not derived from the change:")
        for f in included:
            print(f"  {f}")
    if deselect:
        print(f"{len(deselect)} node id(s) deselected (recorded in the receipt):")
        for nodeid in deselect:
            print(f"  {nodeid}")

    # The key, before anything is run. A failure here costs the reuse, never
    # the gate: standing on no receipt is the behaviour this tool has always
    # had, and turning a runnable selection into "cannot tell" over a git
    # call would be a worse gate than the one being improved.
    tree: Optional[str] = None
    try:
        tree = worktree_tree(repo)
    except (LookupError, OSError) as exc:
        print(
            f"WARNING: no tree hash for this working tree ({exc}); running "
            f"without receipt reuse.",
            file=sys.stderr,
        )

    # A receipt filed before the tail was part of the key carries no record of
    # whether the tail ran, so a run that lifts it never stands on one: a green
    # without the tail must not answer for a run that asks for it. The key now
    # says which it was, so the lookup uses the same variant the run will file
    # under.
    found = (
        find_receipt(repo, tree, files, args.receipts, deselect, variant)
        if tree is not None
        else None
    )
    found_variant = variant
    if found is None and tree is not None and sampled and promoted:
        # A green of the whole selection with its tail (a --with-tail run, a
        # promoted partial run, or a promoted sampling run that fell back to
        # the whole selection) answers for a sample of it plus that tail.
        # Never the other way: a ``tail`` lookup does not read
        # ``sampling:<rate>+tail``.
        found = find_receipt(
            repo, tree, files, args.receipts, deselect, test_tiers.TAIL_VARIANT
        )
        if found is not None:
            found_variant = test_tiers.TAIL_VARIANT
    if found is None and tree is not None and budget_seconds is not None:
        found = find_receipt(
            repo, tree, files, args.receipts, deselect, budget_variant(variant)
        )
        if found is not None:
            found_variant = budget_variant(variant)

    # The rest of the key: what the file name does not carry. Measured only
    # when there is a tree to key (no tree, no receipt, nothing to compare).
    # --list reads nothing and runs nothing, so it pays for nothing.
    key_now: Optional[dict] = None
    if tree is not None and not args.list_only:
        key_now = reuse_key(
            tree, merge_base(repo, base), files, deselect,
            environment_identity(repo), variant,
        )
    refusal: Optional[str] = None
    if found is not None and key_now is not None:
        # Compared under the variant the receipt was filed under: its
        # ``selection`` carries that variant, and the run's own key (kept in
        # ``key_now`` for the receipt this run files) carries another.
        refusal = reuse_mismatch(
            found, rekey(key_now, files, deselect, found_variant)
        )

    if args.check:
        # The reviewer's door. A peer-review responder is a different session
        # past its own intake scan, so a confirming run of theirs is load no
        # scan counted -- which is where s155 and s148 met xdist node-down and
        # OSError 22, i.e. no verdict at all. Reading the receipt costs them
        # nothing and costs the machine nothing.
        if found is None:
            print(
                f"no green receipt for tree {(tree or '?')[:12]} and this "
                f"{len(files)}-module selection -- abstain, or ask the author "
                f"to run 'python tools/changed_tests.py --base {args.base}'. "
                f"Do not run the selection yourself: it is load nobody's scan "
                f"counted."
            )
            return CANNOT_TELL
        if refusal == LEGACY_RECEIPT:
            # Read-only door, and what it has always answered: a receipt for
            # this tree and selection. Said as such, not passed off as keyed.
            print(f"NOTE: this receipt was {refusal}; it speaks for the tree and selection only.")
        elif refusal is not None:
            print(
                f"a green receipt exists for tree {tree[:12]} but does not answer "
                f"for this run: {refusal} -- abstain, or ask the author to run "
                f"'python tools/changed_tests.py --base {args.base}'."
            )
            return CANNOT_TELL
        print(f"green receipt for tree {tree[:12]}: {describe(found)}")
        return 0

    if args.list_only:
        if sampled:
            # Collection only: what the first pass would run, so the mode's
            # cost can be read before anything is paid for it.
            try:
                ltree = test_tree.load_tree(repo, why["changed_paths"])
            except (ValueError, OSError) as exc:
                print(f"cannot tell: {test_tree.TREE_FILE}: {exc}")
                return CANNOT_TELL
            nodeids = collect_nodeids(repo, files, deselect=deselect)
            if nodeids:
                seed = args.seed or tree or "0"
                describe_sample(
                    test_tree.sample(nodeids, ltree, rate=args.sample_rate, seed=seed),
                    ltree, args.sample_rate, seed,
                )
                if with_tail:
                    # Not collected here: --list holds no window grant, so each
                    # collection queues for the test window on its own, and a
                    # second one would double the wait for a count. The run
                    # prints it, and the receipt's ``sample.tail`` keeps it.
                    print(
                        "sampling: promoted -- the selection's tail tests "
                        f"({test_tiers.PROMOTED_TAIL_EXPR}) run in full beside "
                        "the sample (counted when the run collects them)"
                    )
        # Shell-quoted: this line is pasted into ``claunch window run`` by hand
        # (the v9bpb round did), and an unquoted ``-m not browser`` hands
        # pytest ``browser`` as a path while the filter reads ``not``
        # (claunch-ry8in).
        print(f"$ {shlex.join(cmd)}", flush=True)
        return 0

    if found is not None and refusal is not None:
        # A green receipt at this tree and selection that may not answer for
        # this run. Running is the safe side; saying why keeps it from
        # looking like the reuse check was skipped.
        print(f"not reusing the green receipt for tree {tree[:12]}: {refusal}")
        found = None

    if found is not None and not args.no_reuse:
        # The measured waste this exists to remove: s150 ran these same
        # modules by hand for 578s and the gate immediately ran them again
        # for 656s over an identical tree; s147 ran one selection five times
        # in a round. Nothing is inferred here -- what was stood on is named.
        print(
            f"not running: tree {tree[:12]} with this selection is already "
            f"green.\n  {describe(found)}\n"
            f"  receipt: {receipt_path(repo, tree, files, args.receipts, deselect, found_variant)}\n"
            f"  (--no-reuse runs it anyway; any edit changes the tree and so "
            f"the key)"
        )
        return 0

    # A second run over a tree and a selection that already have a receipt is
    # deliberate: either the earlier one is red (a red verdict is not reused,
    # see ``find_receipt``) or ``--no-reuse`` asked for the run anyway. Said
    # out loud before the window is taken, because the cost of not knowing is
    # a report quoting the run that got overwritten -- which is the whole
    # subject of ``keep_earlier_receipt``.
    if tree is not None:
        earlier = receipt_path(repo, tree, files, args.receipts, deselect, variant)
        if earlier.is_file():
            print(
                f"NOTE: tree {tree[:12]} with this {len(files)}-module "
                f"selection has already been measured; this run adds a second "
                f"receipt and the first stays beside it:\n  {earlier}",
                file=sys.stderr,
            )

    # Reclaim before the run, not after: the directory this run is about to
    # create is the newest and so is never a candidate, and a run that dies
    # still leaves its own tree behind to be read. Below the reuse check, not
    # above it: a round that stands on a receipt starts no run, so it has no
    # claim on anybody's timeline -- least of all its own live sibling's.
    session = session_name()
    for gone in prune_basetemps(session):
        print(f"pruned old basetemp: {gone}", file=sys.stderr)
    # pytest creates the basetemp but not the root it sits in. A pinned
    # --basetemp names its own parent, so only the default root is made here.
    if args.basetemp is None:
        pytest_basetemp.ensure(basetemp_root())

    # The tree's environment first (claunch-fdb2r, daemon.window_setup): a
    # fresh worktree's empty .venv is filled here instead of being refused just
    # below. Through the installed claunch: this process may be running in
    # that empty .venv, without the yaml the setting and pool.yaml need.
    from claude_launcher import tree_setup

    try:
        tree_setup.ensure_external(repo, no_setup=args.no_setup)
    except tree_setup.SetupFailed as exc:
        print(f"the tree could not be prepared, so nothing ran (--no-setup runs the "
              f"tree as it is): {exc}", file=sys.stderr)
        return CANNOT_TELL

    # Before the window, not after: a refusal here starts no run, so it must
    # not hold a slot other sessions are queueing for.
    stranger = foreign_pytest(repo, cmd)
    if stranger:
        print(stranger, file=sys.stderr)
        return CANNOT_TELL

    # Ask for the width the run will use, so the machine's worker budget is
    # charged what this selection spends (claunch-8kald): one module runs
    # serially and costs one worker, not the class ceiling.
    count = units or len(files)
    wanted = min(MAX_WORKERS, count) if count > 1 else 1
    wide = mode != test_tree.FULL and count >= WIDE_SELECTION
    # A targeted run may be lent to a pool worker when the pool's dispatch
    # order puts a slot with room before local (claunch-i5bqz.9, .24).
    # Only a keyword this test_window takes is sent: the delayed runner may
    # load this file into a daemon whose test_window predates borrowing.
    borrow_cmd = [w for w in build_command(files, deselect=deselect, with_tail=promoted,
                                           units=units) if not w.startswith("--basetemp=")]
    borrow = borrow_request(repo, borrow_cmd, tree, mode)
    try:
        grant = test_window.acquire(
            # The whole suite is a sweep's load and queues as one.
            test_window.SWEEP if mode == test_tree.FULL else test_window.TARGETED,
            label=f"changed_tests.py {mode} ({len(files)} modules)",
            workers=wanted,
            min_workers=wanted if wide else 0,
            min_wait=WIDE_WAIT if wide else 0.0,
            # This root reads a person's verdict (run_and_record).
            verdict_aware=True,
            # Defer is on by default (claunch-tp3ih.1): the header bar's Defer
            # button shows for this run unless the caller said --no-defer.
            defer_aware=not args.no_defer,
            **borrow,
        )
    except test_window.RemoteResult as exc:
        # Another machine ran the selection while this one waited
        # (claunch-i5bqz.9). It ran the whole selection, so a sampling run is
        # filed as the one-pass whole-selection run run_sampled files when
        # its sample is everything.
        ran_variant = (test_tiers.TAIL_VARIANT if promoted else variant) if sampled else variant
        print(f"$ {' '.join(borrow_cmd)}   [borrowed]", flush=True)
        return run_remote_and_record(
            repo, files, borrow_cmd, tree, args.base, args.receipts,
            remote=exc.remote,
            window=None, deselect=deselect, included=tuple(included),
            known_failures=(
                str(args.known_failures) if args.known_failures is not None else None),
            compare_at=None,
            reuse=(key_now if ran_variant == variant
                   else rekey(key_now, files, deselect, ran_variant)),
            with_tail=promoted, variant=ran_variant,
            extra={"mode": mode, **({"sample": None} if sampled else {}),
                   "tail_reason": tail_reason, "browser": browser, **why},
            slow_seconds=slow_seconds,
        )
    except test_window.QueuedDefer as exc:
        # A person deferred this run while it waited (claunch-az237.8.3): the
        # same command, as this root's runner, takes the run's place in the
        # queue, runs the tests and files the receipt; this root exits 75.
        # ``--no-defer`` asked for no runner at all, and a runner must not start
        # another one for the same command (it runs the same argv).
        if args.no_defer or test_window.is_runner():
            print(f"cannot run selected tests: {exc}", file=sys.stderr)
            return CANNOT_TELL
        runner = [sys.executable, str(Path(__file__).resolve()),
                  *(sys.argv[1:] if argv is None else argv)]
        try:
            code = test_window.defer_waiting(exc, runner)
        except test_window.WindowUnavailable as why:
            print(f"cannot run selected tests: {why}", file=sys.stderr)
            return CANNOT_TELL
        _HANDED_TO_RUNNER.append(True)
        return code
    except test_window.HumanVerdict as exc:
        # A person judged this run while it waited (claunch-az237.8): nothing
        # ran, and the receipt says so -- no counts, the verdict, its exit.
        print(test_window.verdict_line(exc.verdict, ran=False))
        if tree is not None:
            file_receipt(
                repo,
                not_run_receipt(
                    repo, files, tree, args.base, exc.verdict,
                    deselect=deselect, included=tuple(included), variant=variant,
                    extra={"mode": mode, "tail_reason": tail_reason, "browser": browser, **why},
                ),
                tree, files, args.receipts, deselect, variant,
            )
        return exc.exit_code
    except test_window.WindowUnavailable as exc:
        print(f"cannot run selected tests: {exc}", file=sys.stderr)
        return CANNOT_TELL

    if not args.no_defer and grant.source == "daemon" \
            and not test_window.is_runner():
        # A deferrable run (claunch-az237.8.1), now the default (claunch-tp3ih.1):
        # the same command runs the tests as this root's runner and takes this
        # grant; this process only waits, and exits 75 if a person defers the run.
        # Only a daemon grant: CI and ``CLAUNCH_WINDOW=off`` runs keep them in
        # this process, and a runner never starts another runner.
        runner = [sys.executable, str(Path(__file__).resolve()),
                  *(sys.argv[1:] if argv is None else argv)]
        try:
            code = test_window.run_deferrable(grant, runner)
            _HANDED_TO_RUNNER.append(True)
            return code
        finally:
            grant.release()

    budget: Optional[Budget] = None
    if budget_seconds is not None:
        budget = Budget(budget_seconds, how_budget)
        budget.start()

    # What pytest is about to read, measured after the wait. The key above was
    # taken before the window for the reuse decision -- standing on a receipt
    # starts no run, so it must not hold a slot. But the wait can run to the
    # window's cap (``window_max_wait``, 5400 s by default), and a commit made inside it left this run's
    # receipt filed under the pre-wait tree: ``--check`` answered "green" for
    # content nobody read (claunch-1cn7l). So the key is re-measured here, and
    # the run is filed under what it reads. A failed measurement is no answer,
    # not the earlier one: the run then leaves no receipt at all.
    measured = tree
    try:
        measured = worktree_tree(repo)
    except (LookupError, OSError) as exc:
        print(
            f"WARNING: no tree hash after the window wait ({exc}); running "
            f"without a receipt.",
            file=sys.stderr,
        )
        measured = None
    if measured != tree:
        print(
            f"NOTE: the working tree moved while waiting for a window "
            f"({(tree or '?')[:12]} -> {(measured or '?')[:12]}); this run's "
            f"receipt is filed under the tree it reads.",
            file=sys.stderr,
        )
        # The tree the run reads is also the tree the selection was derived
        # from, and that derivation happened before the wait. A test module
        # committed in the wait was missing from the run, and the receipt
        # filed under the new tree spelled out the old module list -- a wrong
        # selection wearing a right tree is the harder half of claunch-1cn7l
        # to see (claunch-s8o59). Gated on the move, not done on every run:
        # the selection is a function of the change and the checkout, so an
        # unmoved tree cannot have moved it.
        try:
            late_paths = changed_paths(repo, base)
            late_rules = selection_rules(repo, late_paths)
            late_files = list(late_rules)
        except (LookupError, OSError) as exc:
            print(
                f"WARNING: cannot re-derive the selection after the window "
                f"wait ({exc}); running the one measured before it.",
                file=sys.stderr,
            )
        else:
            # The receipt explains the change this tree gives, the same one
            # the selection below is re-derived from.
            why = {
                "changed_paths": list(late_paths),
                "selection_rules": with_includes(
                    late_rules, [f for f in named if f not in late_rules]),
            }
            late_derived = set(late_files)
            late_files = sorted(late_derived | set(named))
            if mode == test_tree.FULL:
                late_files = files        # the suite does not move with the diff
            if late_files != files:
                added = sorted(set(late_files) - set(files))
                dropped = sorted(set(files) - set(late_files))
                print(
                    f"NOTE: the selection moved with it "
                    f"(+{len(added)} -{len(dropped)} module(s)); this run uses "
                    f"the one this tree gives:",
                    file=sys.stderr,
                )
                for rel in added:
                    print(f"  + {rel}", file=sys.stderr)
                for rel in dropped:
                    print(f"  - {rel}", file=sys.stderr)
                files = late_files
                included = [f for f in named if f not in late_derived]
                if not files:
                    # Selected nothing, so there is nothing to run -- and an
                    # empty ``files`` must never reach pytest, which reads it
                    # as "no path arguments" and runs the whole suite. The
                    # window was taken for a run this gate no longer has, so
                    # it is handed back here rather than held to the end.
                    grant.release()
                    print(
                        f"no test modules map to this change any more "
                        f"({len(late_paths)} path(s) touched vs "
                        f"{base}{_base_note(how)}) -- nothing for this gate "
                        f"to run."
                    )
                    return 0

    reuse = key_now
    if measured != tree:
        reuse = (
            None if measured is None
            else reuse_key(
                measured, merge_base(repo, base), files, deselect,
                environment_identity(repo), variant,
            )
        )

    compare_at = None if args.no_compare_base else merge_base(repo, base)
    if budget is not None:
        budget.use(load_estimates(repo, merge_base(repo, base), args.receipts))
    if sampled:
        try:
            return run_sampled(
                repo, files, grant=grant, measured=measured, base=args.base,
                receipts=args.receipts, basetemp=args.basetemp,
                deselect=deselect, included=tuple(included),
                known_failures=(
                    str(args.known_failures)
                    if args.known_failures is not None else None
                ),
                compare_at=compare_at, reuse=reuse,
                rate=args.sample_rate, seed=args.seed, tail_reason=tail_reason,
                browser=browser, why=why, with_tail=with_tail, variant=variant,
                slow_seconds=slow_seconds,
                budget=budget, rules=why.get("selection_rules"),
            )
        finally:
            grant.release()
    run_files = list(files)
    if budget is not None:
        nodeids = collect_nodeids(
            repo, files, deselect=deselect, environment=grant.child_env(),
            expr=test_tiers.landing_expr(with_tail),
        )
        try:
            ptree = test_tree.load_tree(repo, why["changed_paths"])
        except (ValueError, OSError) as exc:
            print(f"cannot tell: {test_tree.TREE_FILE}: {exc}")
            grant.release()
            return CANNOT_TELL
        if nodeids:
            costs, sources = costs_of(budget.estimates or Estimates(), by_module(nodeids))
            kept = set(budget.fit(
                "partial", costs, sources,
                reserve=BASE_RESERVE_SECONDS if compare_at else 0.0,
                width=pass_width(grant.advisory_n, len(costs)),
                seed=args.seed or measured or "0", tree=ptree,
                rank=rule_rank(why.get("selection_rules")),
            ))
            run_files = [f for f in files if f in kept or f not in costs]
        else:
            print(
                "budget: the selection could not be collected, so nothing is "
                "left out; the run is cut off if it outlasts the budget"
            )
    cmd = apply_worker_advice(
        build_command(
            run_files, basetemp=args.basetemp, deselect=deselect,
            with_tail=with_tail, units=units,
        ),
        grant.advisory_n,
    )
    print(f"$ {' '.join(cmd)}", flush=True)
    try:
        return run_and_record(
            repo,
            files,
            cmd,
            measured,
            args.base,
            args.receipts,
            environment=grant.child_env(),
            window=grant.receipt(),
            deselect=deselect,
            verdict_of=grant.verdict,
            included=tuple(included),
            known_failures=(
                str(args.known_failures) if args.known_failures is not None else None
            ),
            compare_at=compare_at,
            reuse=reuse,
            with_tail=with_tail,
            variant=variant,
            extra={"mode": mode, "tail_reason": tail_reason, "browser": browser, **why},
            slow_seconds=slow_seconds,
            budget=budget, pass_label="partial", start=bool(run_files),
        )
    finally:
        grant.release()


#: ``--then-json`` of this process, as the argv it names (empty: none).
_THEN: list = []
#: Set once this process handed its measurement to a runner (the run was
#: deferred, or the runner ran it while this root waited): the runner runs
#: ``--then``, never the root that only waited on it.
_HANDED_TO_RUNNER: list = []


THEN_DONE_ENV = "CLAUNCH_THEN_DONE"


def _then_allowed(then) -> bool:
    """``--then-json`` is not a way to run a command from this gate: it names one
    step, a checkout's ``tools/preview_land.py --finish-preview <spec>``, and
    nothing else is accepted (claunch-az237.8.4). The script is not required to
    sit beside this file: preview_land.py runs this gate from the scratch
    worktree it measures, and names its own file, from the checkout it was
    started in."""
    if not (isinstance(then, list) and len(then) == 4
            and all(isinstance(w, str) for w in then)):
        return False
    script = Path(then[1])
    return (script.is_absolute() and script.name == "preview_land.py"
            and script.parent.name == "tools" and script.is_file()
            and then[2] == "--finish-preview")


def run_then(code: int) -> int:
    """Run ``--then`` once the measurement ended, with the exit it ended with.

    The command gets ``--exit <code>`` and its own exit is the run's, so a step
    that cleans up after the measurement (preview_land.py: its worktree, its
    preview ref) decides what the done file of a deferred run says. A command
    that cannot start leaves the measured exit as it was. No-op in a root that
    only waited on its runner."""
    if not _THEN or _HANDED_TO_RUNNER:
        return code
    try:
        # A runner's done file: ``acquire`` took it out of the environment, so
        # the step is told where it is (preview_land.py leaves a note beside it).
        env = dict(os.environ)
        done = getattr(test_window, "_runner_state", {}).get("done")
        if done:
            env[THEN_DONE_ENV] = str(done)
        return subprocess.run([*_THEN[0], "--exit", str(int(code))], env=env).returncode
    except OSError as exc:
        print(f"--then could not start: {exc}", file=sys.stderr)
        return code


if __name__ == "__main__":
    # A deferrable root's runner leaves its exit in the done file.
    raise SystemExit(test_window.runner_exit(run_then(main())))
