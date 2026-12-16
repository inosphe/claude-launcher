"""Leave the preview merge of a landing candidate where ``merge_ready`` finds it.

``tools/merge_ready.py`` documents the recipe a preview is made by: merge the
candidate onto the target in a scratch worktree, run the changed tests on
*that* tree, and keep the merge commit as ``refs/claunch/preview/<branch>``.
The leader repeated those five commands by hand, from a copy of a script kept
in its scratch directory, once per candidate. This is that recipe as one
command, so the leader can start it while it would otherwise wait (the restart
of the live daemon, the batch before the next) and reuse the ref afterwards.

    uv run --no-sync python tools/preview_land.py --branch <branch> [--base master]

``--base`` is the commit the candidate is merged onto. Default: the current
tip of ``master``. Giving the target as it stands *before* another candidate
lands is what makes a second preview reusable afterwards: when the target has
moved by a change that touches other paths, ``merge_ready.py
--allow-target-advance`` accepts the older preview without a re-measurement.

The ref is written only when the measurement passed, so a ref that exists is
a green preview of exactly two parents, the candidate's tip and ``--base``.
The scratch worktree is removed on every path. Exit codes: ``0`` preview left,
``1`` the measurement failed (no ref), ``2`` could not run, ``3`` the merge
conflicts (no ref), ``4`` the base moved since the one the gate judged and the
merge now conflicts -- no worktree is built (claunch-az237.32).

The base the gate judged (claunch-az237.32)
-------------------------------------------
``--expect-base <sha>`` is the base a preceding ``merge_ready.py`` verdict was
judged against -- the ``judged-base:`` line that gate prints. The target moves
between that verdict and this command, and when it does the preview merges
onto a base nobody judged: in round 5 of 2026-11-28 the gate answered ``1`` at
``0a007935a1``, the preview ran 72s later onto a base that had moved, and its
merge conflicted (exit ``3``, no ref) -- a worktree and a merge attempt spent
to learn what one ``merge-tree`` answers in place. With the flag set, this
command asks the same question the gate asks (``merge_ready._conflicts``)
against the current base **before** it builds a worktree:

* the base moved and the merge now conflicts -> ``4``, naming both bases; the
  caller re-runs the gate, which answers ``3`` and sends the round to rebase.
* the base moved and the merge is clean -> the preview continues on the
  current base, and both bases are printed (the judged one and the new one).
* no move -> nothing changes.

Calls without the flag behave exactly as before. Note that ``4`` is this
command's own code and shares no meaning with ``merge_ready.py``'s ``4``
(dirty checkout).

Narrowing and bundling (claunch-hu29j)
--------------------------------------
Two options cut the window time a preview costs, neither by measuring less than
a gate can justify:

``--only m1,m2`` runs just those modules (``changed_tests.py --only``). For a
candidate whose only overlap with the target's advance is rewritten test
modules, ``merge_ready`` prints the exact list; ``--auto-narrow`` asks the same
rules itself (``merge_ready.narrow_modules``) and falls back to the candidate's
whole selection for any candidate it cannot narrow.

``--branch`` repeated merges all the candidates onto ``--base`` in one worktree,
measures that tree once -- one wait for the test window instead of one per
candidate -- and then leaves each candidate its own two-parent preview ref
(``git merge-tree`` plus ``commit-tree``, no worktree per candidate). If the
bundle is red the candidates are measured one by one, so the red one is named
and the others still get their refs. A candidate that does not merge cleanly is
named and left out of the bundle. The exit code is the worst of the candidates'.

Measuring the uncommitted work (claunch-ary2g.2)
------------------------------------------------
``--worktree`` measures the checkout's working tree -- uncommitted edits and
untracked files that ``.gitignore`` does not exclude -- merged onto
``--base``, instead of a committed candidate. It is the worker's targeted test
when its branch is behind the target: the round has not committed yet, so
there is no tip to merge, and measuring the branch alone and then the preview
after the commit ran the same selection twice (322 rounds, 190 of them did).
The working tree is snapshotted the way ``changed_tests.worktree_tree`` does
it (a scratch index from empty, ``add -A``, ``write-tree``), made a commit
whose parent is ``HEAD``, and that commit is what merges onto ``--base``.

No preview ref is written: the ref's contract is "two parents, the
candidate's tip and the base", and the tip does not exist yet. What carries
over is the receipt ``changed_tests.py`` files for the merged tree. After
the commit, ``merge-tree --write-tree <base> <tip>`` writes that same tree
when the commit holds exactly the snapshot, and ``merge_ready.py`` accepts a
passing targeted receipt for exactly the landing tree, measured on the
target's tip, as the measurement a preview ref stands for. The printed
``landing tree:`` line is that hash.

A train of candidates (claunch-ary2g.1.1)
-----------------------------------------
``--train`` measures the landing queue the way it will land: in order, each
candidate on top of the ones before it. Prefix ``n`` is ``M(n) = M(n-1) +
tip_n`` with ``M(0)`` the tip of ``--base``; ``--branch`` repeated gives the
order. Each prefix is built without a worktree (``merge-tree --write-tree``
plus ``commit-tree``, parents ``M(n-1)`` and the tip), checked out in one
scratch worktree, and measured against ``M(n-1)`` -- what the prefix adds,
since the prefixes below it were measured already. A green prefix leaves
``refs/claunch/train/<base hash>/<n>``; the tree of that commit is the tree a
leader writes by merging the candidates in that order onto the base. The base
is in the ref's name so a train on another base never overwrites it
(claunch-hzrz is that defect for preview refs), and a new train on the same
base first removes what an older one left there, so no ref outlives the queue
order it was measured in.

The train stops at the first prefix that conflicts (``3``) or fails (``1``):
everything behind it was built on a tree that will not land. Each prefix
prints one line, ``train: <n> <ref> -> <tree> exit <code>`` (``-`` for the
ref and tree of a conflict), and the exit code is the stopping prefix's, or
``0``. ``merge_ready.py`` accepts a train ref for a candidate when the ref's
second parent is the candidate's tip, its tree is the merge the gate computes
now, and its first parent has the target's tree -- the leader's merge commit
of the prefix below has that tree and a hash of its own.

``--train --advance-to <ref>`` measures nothing (claunch-ary2g.1.5). It asks
whether a train measured on ``--base`` still stands for the same tips merged
onto ``<ref>``: the prefixes are built on both bases (no worktree, no ref), and
``merge_ready.train_advance`` judges the advance ``--base..<ref>`` against the
last prefix with the rules a moved preview gets. The last lines are
``advance: <skip|narrow|overlap|unsure>`` and the exit code: ``0`` the advance
reaches nothing the train reads, ``1`` it does (narrow or overlap), ``2``
cannot tell, ``3`` the tips do not merge onto ``<ref>``. The merge train clock
asks it before it cancels a train whose base moved.

``--train --prepare`` measures nothing either (claunch-zi78r): it builds the
train's worktree at ``<scratch>/train-wt`` on ``--base`` and runs the
preparation there -- the dependency step the measurement runs first, or
``--prepare-cmd`` for a checkout that supplies ``--measure-cmd``. A measured
``--train`` on the same base and the same command reuses that worktree and
skips the step. The merge train calls the prepare run before it takes the
window grant, so installing packages holds no test slot.

The measurement is ``uv sync`` plus ``tools/changed_tests.py`` run on the
scratch worktree, both halves with ``--repo``/``--directory`` for the reason
``merge_ready.py`` gives (claunch-873ys). ``--measure-cmd`` replaces it with one
shell command run in the worktree.
``--test-mode`` passes ``--mode`` to ``changed_tests.py``; without it the gate
picks its own (``CLAUNCH_TEST_MODE``, else ``full`` under ``CI``, else
``sampling`` -- claunch-ce872).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import List, Optional

# worktree.create / worktree_remove from this checkout's own src, the way
# changed_tests.py and browser_job.py read it: tools and src are always one
# commit, so an old checkout's tools run with that checkout's src.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

PREVIEW_NS = "refs/claunch/preview"
TRAIN_NS = "refs/claunch/train"

OK, MEASURE_FAILED, CANNOT_RUN, CONFLICT = 0, 1, 2, 3
#: The base moved since ``--expect-base`` judged it and the merge now conflicts.
#: Its own code (not ``CONFLICT``) because the remedy is a gate re-run, not a
#: retry of this preview, and because it fires before a worktree exists
#: (claunch-az237.32). This command's 4 means nothing for ``merge_ready.py``'s.
BASE_MOVED_CONFLICT = 4
#: The candidate's tip or the base moved while a measurement ran, so the preview
#: ref the measurement would have left names a merge nobody asks for any more
#: (claunch-az237.8.4). No ref is written; the caller measures again.
TIPS_MOVED = 5
#: The gate's time budget cut the measurement off before it saw a failure
#: (claunch-hnv43): not green and not red, so a reader must be able to tell it
#: from both. It has its own code because the train's receipt keeps the number
#: it prints, and folding it into ``MEASURE_FAILED`` made every budget cut-off
#: read as a red the train never saw (claunch-715fj).
BUDGET_CANNOT_TELL = 6
#: ``test_window.DEFER_EXIT``: a person deferred the measurement and its runner
#: goes on without the process that started it.
DEFER_EXIT = 75
#: A scratch worktree whose lease is older than this belongs to a measurement
#: that died without cleaning up (its root before the runner started, or a
#: kill); the next preview removes it.
STALE_SECONDS = 6 * 3600


def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)


def _rev(repo: str, ref: str) -> Optional[str]:
    done = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return done.stdout.strip() if done.returncode == 0 else None


#: The train's own worktree, at a path a later run can find again: the merge
#: train prepares the dependencies here WITHOUT a window grant and then measures
#: in the same tree with one (claunch-zi78r). A per-run ``mkdtemp`` could not be
#: found again, so the install would land back inside the grant.
TRAIN_WT = "train-wt"
#: What a preparation left behind: the base it was made on and the command it
#: ran. A measured run reuses the worktree only when both still match, because a
#: dependency tree built for another base or another install command is not the
#: thing the measurement assumes.
PREPARE_MARK = "train-prepared.json"
#: The preparation ``_measure`` runs before the gate when no ``--measure-cmd``
#: replaces the measurement: the same step, run ahead of the window grant.
DEFAULT_PREPARE = "uv sync --extra test --directory ."


def _measure(wt: str, base_tip: str, custom: Optional[str],
             test_mode: Optional[str] = None, only: Optional[List[str]] = None,
             prepared: bool = False, then: Optional[List[str]] = None) -> int:
    """Run the measurement in ``wt``.

    ``then`` is the argv the gate runs once its measurement ended, in the process
    that measured it (``changed_tests.py --then-json``): a deferred run's runner
    outlives the root that exited 75, so only it can leave the preview ref and
    remove ``wt`` (claunch-az237.8.4). With it the gate may be deferred by a
    person. Without it (a bundle, a train) the measured tree is deleted by the
    caller after the run, so a runner would have nothing to measure and the gate
    is asked not to defer (``--no-defer``).

    Returns 0 for a measurement that passed and :data:`BUDGET_CANNOT_TELL` when
    the gate's time budget cut it off before any failure. That is the one place
    the budget question is asked without ``then``; the callers that leave a
    preview ref treat the code as a pass, and the train prints it on its own
    line so a reader can tell it from a failure (claunch-715fj).
    """
    if custom:
        return subprocess.run(custom, shell=True, cwd=wt).returncode
    gate = ["uv", "run", "--directory", wt, "--no-sync", "python", "tools/changed_tests.py",
            "--repo", wt, "--base", base_tip]
    if then is None:
        gate.append("--no-defer")
    else:
        gate += ["--then-json", json.dumps(then)]
    if test_mode:
        gate += ["--mode", test_mode]
    for module in only or ():
        gate += ["--only", module]
    steps: List[List[str]] = [
        ["uv", "sync", "--extra", "test", "--directory", wt],
        gate,
    ]
    if prepared:
        # The dependency step already ran, outside the window (claunch-zi78r).
        steps = steps[1:]
    # The steps above prepare ``wt`` themselves: the gate's own setup
    # (daemon.window_setup, claunch-fdb2r) would only repeat ``uv sync``.
    env = dict(os.environ, CLAUNCH_WINDOW_SETUP="0")  # tree_setup.ENV
    for step in steps:
        code = subprocess.run(step, env=env).returncode
        # With ``then`` the step has judged the budget itself (``_conclude``).
        if code == GATE_CANNOT_TELL and step is gate and then is None \
                and _budget_undecided(wt):
            return BUDGET_CANNOT_TELL
        if code != 0:
            return code
    return 0


def _say_window(n: int, wt: str, custom: Optional[str]) -> None:
    """``train-window: <n> <where> [excluded <k>]``: where prefix ``n`` ran.

    Each prefix is its own window request (claunch-i5bqz.19.1), so it may have
    run on a pool worker; the merge-train receipt records the line (``grants``).
    ``local`` is the answer when the receipt names no remote. The receipt is the
    newest one filed under the prefix's tree, so a measurement that ended
    without a receipt (cannot tell) shows an earlier receipt of the same tree;
    the line is display and no verdict reads it. A custom
    measurement has no receipt, and an unreadable one is ``unknown``."""
    if custom:
        return
    where, excluded = "unknown", 0
    try:
        ct = _load_merge_ready()._load_changed_tests()
        best = ct.newest_receipt(Path(wt), ct.worktree_tree(Path(wt)))
        if best is not None:
            remote = best.get("remote")
            if isinstance(remote, dict):
                name = str(remote.get("worker") or remote.get("machine") or "?")
                # one token: the runner reads the line by whitespace
                where = "worker:" + (re.sub(r"\s+", "_", name.strip()) or "?")
            else:
                where = "local"
            known = best.get("known_failures")
            if isinstance(known, dict):
                excluded = len(known.get("excluded") or [])
    except Exception:  # noqa: BLE001 - the line is display; a gate verdict never hangs on it
        pass
    print(f"train-window: {n} {where} excluded {excluded}")


#: ``changed_tests.py``'s exit for "cannot tell".
GATE_CANNOT_TELL = 2


def _budget_undecided(wt: str) -> bool:
    """Did the gate's time budget cut the measurement off before any failure?

    Then the measurement stands as a person's ``skip`` does (claunch-hnv43,
    the precedent is :func:`_say_verdict`): the ref is left and this line,
    with the receipt filed under the measured tree, keeps it from reading as
    a green. The post-landing sweep judges the run. Every other exit 2 of the
    gate -- no window, a refused environment -- stays a failed measurement.
    """
    try:
        ct = _load_merge_ready()._load_changed_tests()
        best = ct.newest_receipt(Path(wt), ct.worktree_tree(Path(wt)))
        if best is None or ct.budget_verdict(best) != ct.BUDGET_CANNOT_TELL:
            return False
        print(f"  {ct.budget_note(best)}")
        return True
    except Exception:  # noqa: BLE001 - an unreadable receipt is no budget cut-off
        return False


def _prepare_command(custom: Optional[str], prepare_cmd: Optional[str]) -> Optional[str]:
    """The shell command that installs what the measurement needs.

    A checkout that replaces the measurement with ``--measure-cmd`` also owns
    its own preparation and says so with ``--prepare-cmd``; guessing ``uv sync``
    for a repository without a ``pyproject.toml`` would fail the train. The
    default measurement is preceded by exactly the step :func:`_measure` runs
    first, so preparing it here removes that step from the window.
    """
    if prepare_cmd:
        return prepare_cmd
    if custom:
        return None
    return DEFAULT_PREPARE


def _train_worktree(scratch: str) -> Path:
    return Path(scratch) / TRAIN_WT


def _prepared(scratch: str, base_tip: str, command: Optional[str]) -> bool:
    """Whether a preparation for this base and this command left a tree here."""
    tree = _train_worktree(scratch)
    mark = Path(scratch) / PREPARE_MARK
    if not tree.is_dir() or not mark.is_file():
        return False
    try:
        body = json.loads(mark.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return body.get("base") == base_tip and body.get("command") == (command or "")


def _prepare(repo: str, scratch: str, base_tip: str, base_name: str,
             custom: Optional[str], prepare_cmd: Optional[str]) -> int:
    """Build the train's worktree on the base and install what measuring needs.

    Runs before the window grant is taken (claunch-zi78r): a package install
    holds no test slot, and holding one for it starves every other targeted
    run of the machine. The measurement later reuses this tree.
    """
    command = _prepare_command(custom, prepare_cmd)
    tree = _train_worktree(scratch)
    Path(scratch).mkdir(parents=True, exist_ok=True)
    if not tree.is_dir():
        added = _add_worktree(repo, str(tree), base_tip)
        if added:
            print(f"cannot run: git worktree add: {added}", file=sys.stderr)
            return CANNOT_RUN
    moved = _git(str(tree), "checkout", "--detach", "--force", base_tip)
    if moved.returncode != 0:
        print(f"cannot run: checkout of {base_name} ({base_tip[:12]}): "
              f"{moved.stderr.strip()}", file=sys.stderr)
        return CANNOT_RUN
    if command:
        code = subprocess.run(command, shell=True, cwd=str(tree)).returncode
        if code != 0:
            print(f"prepare: failed: exit {code} ({command})")
            return code
    (Path(scratch) / PREPARE_MARK).write_text(
        json.dumps({"base": base_tip, "command": command or ""}), encoding="utf-8")
    print(f"prepare: ok on {base_name} ({base_tip[:12]})"
          + (f": {command}" if command else ": nothing to install"))
    return OK


def _say_verdict(wt: str, tree: str) -> None:
    """Name a person's window verdict on the measurement (claunch-az237.8).

    A ``skip`` exits 0, so the ref is left as for a green run; this line, and
    the receipt under the landing tree it reads, are what keep the two apart.
    """
    try:
        note = _load_merge_ready().tree_verdict_note(Path(wt), tree)
    except Exception:  # noqa: BLE001 - a note, never a reason to fail
        note = None
    if note:
        print(f"  {note}")


def _load_merge_ready():
    """``tools/merge_ready.py`` by path, for its advance-check rules."""
    spec = importlib.util.spec_from_file_location(
        "merge_ready", Path(__file__).resolve().parent / "merge_ready.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _expect_base(repo: str, cands: List[tuple], base_tip: str, expect_tip: str,
                 base_name: str) -> Optional[int]:
    """Judge the current base before a worktree exists (claunch-az237.32).

    ``None`` -- nothing to decide: the base did not move, or it moved and every
    candidate still merges cleanly (both bases are printed). ``BASE_MOVED_CONFLICT``
    -- the base moved and at least one candidate now conflicts on it, so the
    caller stops without building a worktree. The question is
    ``merge_ready._conflicts``'s, the one the gate itself asks, so the two
    cannot disagree. ``CANNOT_RUN`` when that question cannot be asked.
    """
    if expect_tip == base_tip:
        return None
    print(f"base moved: judged on {expect_tip[:12]}, {base_name} is now {base_tip[:12]}")
    try:
        ask = _load_merge_ready()._conflicts
    except Exception as exc:  # noqa: BLE001 - no gate, no answer
        print(f"cannot run: the base-move check could not be loaded ({exc})", file=sys.stderr)
        return CANNOT_RUN
    conflicted: List[str] = []
    for name, tip in cands:
        answer, how = ask(Path(repo), tip, base_tip)
        if answer is None:
            print(f"cannot run: the base-move check could not run ({how})", file=sys.stderr)
            return CANNOT_RUN
        if answer:
            conflicted.append(name)
    if conflicted:
        print(f"base moved into a conflict: {', '.join(conflicted)} does not merge onto "
              f"{base_name} {base_tip[:12]}; no worktree was built "
              f"(judged base {expect_tip[:12]}, now {base_tip[:12]})")
        return BASE_MOVED_CONFLICT
    print(f"base moved: the merge is still clean on {base_name} {base_tip[:12]} -- continuing")
    return None


def _narrow(repo: str, branch: str, tip: str, base_tip: str, ref: str) -> Optional[List[str]]:
    """The modules the advance check says ``tip`` needs on ``base_tip``, or None."""
    try:
        return _load_merge_ready().narrow_modules(Path(repo), ref, tip, base_tip)
    except Exception as exc:  # a bonus answer: any failure measures the whole selection
        print(f"narrow: {branch}: cannot ask the advance check ({exc}); measuring the whole selection")
        return None


def _pair_commit(repo: str, name: str, base_tip: str, tip: str) -> Optional[str]:
    """The merge of ``tip`` onto ``base_tip`` as a commit, without a worktree."""
    done = _git(repo, "merge-tree", "--write-tree", base_tip, tip)
    if done.returncode != 0:
        return None
    tree = done.stdout.split()[0]
    made = _git(repo, "-c", "user.name=preview-land", "-c", "user.email=preview@claunch.invalid",
                "commit-tree", tree, "-p", base_tip, "-p", tip, "-m", f"preview of {name}")
    return made.stdout.strip() if made.returncode == 0 else None


def _snapshot(repo: str) -> Optional[str]:
    """The checkout's working tree as a commit on top of ``HEAD``, or None.

    The same content ``changed_tests.worktree_tree`` keys a receipt by: a
    scratch index that starts empty, ``add -A`` (tracked plus untracked files
    ``.gitignore`` does not exclude), ``write-tree``. The real index is not
    touched. The commit is unreferenced; gc collects it.
    """
    head = _rev(repo, "HEAD")
    if not head:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "index"))
        added = subprocess.run(["git", "-C", repo, "add", "-A"], env=env,
                               capture_output=True, text=True)
        if added.returncode != 0:
            return None
        tree = subprocess.run(["git", "-C", repo, "write-tree"], env=env,
                              capture_output=True, text=True)
        if tree.returncode != 0:
            return None
    made = _git(repo, "-c", "user.name=preview-land", "-c", "user.email=preview@claunch.invalid",
                "commit-tree", tree.stdout.strip(), "-p", head, "-m", "worktree snapshot")
    return made.stdout.strip() if made.returncode == 0 else None


def _add_worktree(repo: str, wt: str, base_tip: str) -> str:
    """A detached checkout of ``base_tip`` at ``wt`` through ``worktree.create``
    (claunch-t9ska.14): ``git worktree add`` only (``plain``), no create hook.

    Not a ``temp`` checkout: a deferred measurement (exit 75) goes on in the
    gate's runner after this process has ended, so a record naming this
    process would let the temp reaper take a tree still being measured. It
    is made with no creation record (``record=False``): its removal is judged
    by its git registration alone until it moves under ``worktrees_dir``
    (claunch-t9ska.15). Who removes it is unchanged: this command's
    ``finally``, the runner's ``--then-json``, and :func:`_sweep_stale` by its
    lease -- whichever session that runs in. Answers ``""`` or why it could
    not be made."""
    from claude_launcher import worktree as worktree_mod

    try:
        os.rmdir(wt)  # mkdtemp made it empty; create makes it again
    except OSError:
        pass
    root = worktree_mod.repo_root(repo) or Path(repo)
    try:
        worktree_mod.create(Path(root), Path(wt).name, path=Path(wt), start=base_tip,
                            detach=True, plain=True, purpose=worktree_mod.PURPOSE_SESSION,
                            owner="", record=False)
    except worktree_mod.WorktreeError as exc:
        return str(exc)
    return ""


def _remove_worktree(repo: str, wt: str) -> None:
    """Remove a scratch worktree through the one removal (claunch-t9ska.4):
    a link inside goes as itself, never followed. A directory git no longer
    lists goes through ``delete_directory`` under the same rules. No
    ``git worktree prune``: the removal unregisters this tree's own entry,
    and a global prune would take every out-of-sight worktree (claunch-u87as)."""
    from claude_launcher import worktree_remove

    answer = worktree_remove.remove(repo, wt, explicit=True, force=True)
    if answer.get("state") != worktree_remove.REMOVED and os.path.lexists(wt):
        rest = worktree_remove.delete_directory(wt)
        if not rest["removed"]:
            print(f"WARNING: scratch worktree {wt} not fully removed "
                  f"({answer.get('reason') or rest.get('reason')})", file=sys.stderr)


def _lease(wt: str) -> Path:
    """The file that says a scratch worktree is a live measurement's."""
    return Path(wt + ".lease")


def _marker(wt: str) -> Path:
    """The file ``_finish`` leaves with the exit it concluded with."""
    return Path(wt + ".finished")


def _sweep_stale(repo: str, scratch: str, now: Optional[float] = None) -> List[str]:
    """Remove the scratch worktrees whose measurement died (claunch-az237.8.4).

    A deferred measurement's runner cleans up after itself, and a root that did
    not defer does too. A root that died before the runner started, or a kill of
    the runner, leaves a worktree nobody removes. Each measurement leaves a lease
    next to its worktree; one older than ``STALE_SECONDS`` is such a leftover.
    Returns the worktrees removed.
    """
    import time

    removed: List[str] = []
    cutoff = (time.time() if now is None else now) - STALE_SECONDS
    try:
        leases = sorted(Path(scratch).glob("preview-*.lease"))
    except OSError:
        return removed
    for lease in leases:
        try:
            if lease.stat().st_mtime > cutoff:
                continue
        except OSError:
            continue
        wt = str(lease)[:-len(".lease")]
        _remove_worktree(repo, wt)
        for extra in (lease, Path(wt + ".finished")):
            try:
                extra.unlink()
            except OSError:
                pass
        removed.append(wt)
    return removed


def _conclude(repo: str, wt: str, name: str, tip: str, base_tip: str, base_name: str,
              ref: Optional[str], head: str, only: Optional[List[str]], code: int) -> int:
    """What a measurement that ended with ``code`` leaves: the preview ref or none.

    The ref is written only for a green measurement and only while the
    candidate's tip and the base are still the ones the measurement started from
    (claunch-az237.8.4): a person may defer the measurement, and the ref is then
    written long after it began. A ref over a tip nobody asks for any more is a
    preview ``merge_ready`` would refuse. Returns the exit of the command.
    """
    narrowed = f" [narrowed to {len(only)} module(s)]" if only else ""
    if code == BUDGET_CANNOT_TELL:
        # ``_measure`` judged the budget, so the question is not asked twice.
        code = 0
    elif code == GATE_CANNOT_TELL and _budget_undecided(wt):
        # A deferred runner's own exit 2: nothing judged it, and a budget
        # cut-off stands as a person's ``skip`` does -- the ref is left and
        # ``_say_verdict`` names the receipt's verdict (claunch-hnv43).
        code = 0
    if code != 0:
        print(f"measure failed: exit {code} on the merge of {name} onto "
              f"{base_name} ({base_tip[:12]}); no preview ref left")
        return MEASURE_FAILED
    if ref is None:
        tree = _git(wt, "rev-parse", "HEAD^{tree}").stdout.strip()
        print(f"landing tree: {tree} (working tree of {name} + {base_name} "
              f"{base_tip[:12]}; no preview ref -- there is no tip yet)" + narrowed)
        return OK
    moved = [what for what, now, was in (
        (name, _rev(repo, name), tip), (base_name, _rev(repo, base_name), base_tip))
        if now != was]
    if moved:
        print(f"preview not written: {' and '.join(moved)} moved since the measurement "
              f"started ({name} {tip[:12]}, {base_name} {base_tip[:12]}); no preview ref left")
        return TIPS_MOVED
    updated = _git(repo, "update-ref", ref, head)
    if updated.returncode != 0:
        print(f"cannot run: update-ref {ref}: {updated.stderr.strip()}", file=sys.stderr)
        return CANNOT_RUN
    print(f"preview: {ref} -> {head[:12]} (tip {tip[:12]} + {base_name} {base_tip[:12]})"
          + narrowed)
    _say_verdict(wt, _git(wt, "rev-parse", "HEAD^{tree}").stdout.strip())
    return OK


LANDING_TREE_SUFFIX = ".tree"


def _note_landing_tree(wt: str) -> None:
    """In a deferred run's runner, leave the measured landing tree beside its done file.

    The runner's done file (``window-defer/<grant>.done``) has no launch log
    beside it, and a measurement that wrote no ref (``--worktree``, a red run)
    names its tree nowhere else once the worktree is gone. ``pending_verdict``
    reads ``<done>.tree`` to find the receipt filed under that tree. Written
    before the worktree is removed, whatever the measurement concluded.
    """
    try:
        done = os.environ.get("CLAUNCH_THEN_DONE")  # changed_tests.THEN_DONE_ENV
        tree = _git(wt, "rev-parse", "HEAD^{tree}").stdout.strip()
        if done and tree:
            Path(done + LANDING_TREE_SUFFIX).write_text(tree + "\n", encoding="ascii")
    except Exception:  # noqa: BLE001 - a note for the verdict, never a reason to fail
        pass


def _finish(spec: dict, code: int) -> int:
    """``--finish-preview``: the step ``changed_tests.py --then-json`` runs.

    It runs in the process that measured: the root when the run was not
    deferred, the runner when it was. It leaves the ref (or none), removes the
    worktree on every path, and records its exit where the root reads it.
    """
    wt = spec["wt"]
    _note_landing_tree(wt)
    try:
        final = _conclude(spec["repo"], wt, spec["name"], spec["tip"], spec["base_tip"],
                          spec["base_name"], spec.get("ref") or None, spec["head"],
                          spec.get("only") or None, code)
    except Exception as exc:  # noqa: BLE001 - the worktree is removed whatever happens
        print(f"cannot run: {exc}", file=sys.stderr)
        final = CANNOT_RUN
    finally:
        # The gate runs this step with its working directory in ``wt``; the
        # removal keeps a checkout its own process stands in (worktree_remove
        # GUARDED), so step out first -- this process ends right after.
        try:
            os.chdir(spec["repo"])
        except OSError:
            pass
        _remove_worktree(spec["repo"], wt)
    try:
        _marker(wt).write_text(f"{final}\n", encoding="ascii")
        _lease(wt).unlink()
    except OSError:
        pass
    return final


def _finished(wt: str) -> Optional[int]:
    """The exit ``_finish`` concluded with, or None when it did not run."""
    try:
        return int(_marker(wt).read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


def _preview_one(repo: str, scratch: str, name: str, tip: str, base_tip: str, base_name: str,
                 ref: Optional[str], custom: Optional[str], test_mode: Optional[str],
                 only: Optional[List[str]], defer: bool = True) -> int:
    """Merge ``tip`` onto ``base_tip`` in a scratch worktree, measure, leave the ref.

    A measurement by the changed-tests gate may be deferred by a person
    (claunch-az237.8.4): the gate then exits 75 at once, this root leaves the
    worktree alone, and the gate's runner finishes the run -- its ref, its
    clean-up, its exit in the done file -- through ``--then-json``.
    """
    Path(scratch).mkdir(parents=True, exist_ok=True)
    _sweep_stale(repo, scratch)
    wt = tempfile.mkdtemp(prefix="preview-", dir=scratch)
    deferred = False
    try:
        added = _add_worktree(repo, wt, base_tip)
        if added:
            print(f"cannot run: git worktree add: {added}", file=sys.stderr)
            return CANNOT_RUN
        merged = _git(wt, "-c", "user.name=preview-land", "-c", "user.email=preview@claunch.invalid",
                      "merge", "--no-ff", "-m", f"preview of {name}", tip)
        if merged.returncode != 0:
            _git(wt, "merge", "--abort")
            print(f"conflict: {name} does not merge onto {base_name} ({base_tip[:12]})")
            return CONFLICT
        head = _git(wt, "rev-parse", "HEAD").stdout.strip()
        if defer and not custom:
            spec = {"repo": repo, "wt": wt, "name": name, "tip": tip, "base_tip": base_tip,
                    "base_name": base_name, "ref": ref or "", "head": head, "only": only or []}
            try:
                _lease(wt).write_text(f"{os.getpid()}\n", encoding="ascii")
            except OSError:
                pass
            then = [sys.executable, str(Path(__file__).resolve()),
                    "--finish-preview", json.dumps(spec)]
            code = _measure(wt, base_tip, None, test_mode, only, then=then)
            if code == DEFER_EXIT:
                deferred = True
                print(f"preview deferred: the measurement of {name} goes on without this "
                      f"command; its runner leaves the preview ref (or none) and removes {wt}")
                return DEFER_EXIT
            done = _finished(wt)
            if done is not None:
                return done
            # The gate never reached --then (the dependency step failed): conclude here.
            return _conclude(repo, wt, name, tip, base_tip, base_name, ref, head, only, code)
        code = _measure(wt, base_tip, custom, test_mode, only)
        return _conclude(repo, wt, name, tip, base_tip, base_name, ref, head, only, code)
    finally:
        if not deferred:
            _remove_worktree(repo, wt)
            for extra in (_lease(wt), _marker(wt)):
                try:
                    extra.unlink()
                except OSError:
                    pass


def _bundle(repo: str, scratch: str, cands: List[tuple], base_tip: str, base_name: str,
            custom: Optional[str], test_mode: Optional[str],
            only_by: dict) -> int:
    """One measurement for several candidates; a ref for each that merged."""
    Path(scratch).mkdir(parents=True, exist_ok=True)
    wt = tempfile.mkdtemp(prefix="preview-", dir=scratch)
    code = OK
    merged: List[tuple] = []
    try:
        added = _add_worktree(repo, wt, base_tip)
        if added:
            print(f"cannot run: git worktree add: {added}", file=sys.stderr)
            return CANNOT_RUN
        for name, tip, ref in cands:
            done = _git(wt, "-c", "user.name=preview-land", "-c", "user.email=preview@claunch.invalid",
                        "merge", "--no-ff", "-m", f"preview of {name}", tip)
            if done.returncode != 0:
                _git(wt, "merge", "--abort")
                print(f"conflict: {name} does not merge onto {base_name} ({base_tip[:12]}) "
                      f"together with {', '.join(n for n, _, _ in merged) or 'the base'}; left out of the bundle")
                code = CONFLICT
                continue
            merged.append((name, tip, ref))
        if not merged:
            return code
        narrowed = [only_by.get(n) for n, _, _ in merged]
        only = None
        if all(o is not None for o in narrowed):
            only = sorted({m for o in narrowed for m in o})
        measured = _measure(wt, base_tip, custom, test_mode, only)
        if measured in (0, BUDGET_CANNOT_TELL):
            for name, tip, ref in merged:
                pair = _pair_commit(repo, name, base_tip, tip)
                if pair is None or _git(repo, "update-ref", ref, pair).returncode != 0:
                    print(f"cannot run: no preview commit for {name}", file=sys.stderr)
                    code = max(code, CANNOT_RUN)
                    continue
                print(f"preview: {ref} -> {pair[:12]} (tip {tip[:12]} + {base_name} {base_tip[:12]}) "
                      f"[bundle of {len(merged)}"
                      + (f", narrowed to {len(only)} module(s)" if only else "") + "]")
            return code
        print(f"bundle measure failed: exit {measured} on {len(merged)} candidate(s) together; "
              f"measuring them one by one")
    finally:
        _remove_worktree(repo, wt)
    for name, tip, ref in merged:
        # One by one inside a bundle that already ran: a deferred candidate would
        # leave the rest of the bundle unmeasured behind an exit 75.
        one = _preview_one(repo, scratch, name, tip, base_tip, base_name, ref, custom,
                           test_mode, only_by.get(name), defer=False)
        code = max(code, one) if one != OK else code
    return code


def _train(repo: str, scratch: str, cands: List[tuple], base_tip: str, base_name: str,
           custom: Optional[str], test_mode: Optional[str],
           prepare_cmd: Optional[str] = None) -> int:
    """Measure the cumulative prefixes of ``cands``; a ref for each green one.

    A tree :func:`_prepare` built for this base and this command is reused and
    its dependency step is not run again -- that step already happened, outside
    the window grant (claunch-zi78r). Any other train makes its own worktree.
    """
    ns = f"{TRAIN_NS}/{base_tip}"
    old = _git(repo, "for-each-ref", "--format=%(refname)", f"{ns}/")
    for name in old.stdout.split():
        _git(repo, "update-ref", "-d", name)
    Path(scratch).mkdir(parents=True, exist_ok=True)
    prepared = _prepared(scratch, base_tip, _prepare_command(custom, prepare_cmd))
    wt = str(_train_worktree(scratch)) if prepared else tempfile.mkdtemp(prefix="train-", dir=scratch)
    try:
        if not prepared:
            added = _add_worktree(repo, wt, base_tip)
            if added:
                print(f"cannot run: git worktree add: {added}", file=sys.stderr)
                return CANNOT_RUN
        else:
            print(f"train: reusing the prepared worktree ({TRAIN_WT})")
        below = base_tip
        for n, (name, tip) in enumerate(cands, start=1):
            ref = f"{ns}/{n}"
            merged = _git(repo, "merge-tree", "--write-tree", below, tip)
            if merged.returncode == 1:
                print(f"train: {n} - -> - exit {CONFLICT}")
                print(f"conflict: {name} does not merge onto prefix {n - 1} of the train "
                      f"on {base_name} ({base_tip[:12]})")
                return CONFLICT
            if merged.returncode != 0:
                print(f"cannot run: merge-tree for {name}: {merged.stderr.strip()}",
                      file=sys.stderr)
                return CANNOT_RUN
            tree = merged.stdout.split()[0]
            made = _git(repo, "-c", "user.name=preview-land",
                        "-c", "user.email=preview@claunch.invalid",
                        "commit-tree", tree, "-p", below, "-p", tip,
                        "-m", f"train {n} on {base_tip[:12]}: {name}")
            head = made.stdout.strip()
            if made.returncode != 0 or not head:
                print(f"cannot run: commit-tree for {name}: {made.stderr.strip()}",
                      file=sys.stderr)
                return CANNOT_RUN
            moved = _git(wt, "checkout", "--detach", "--force", head)
            if moved.returncode != 0:
                print(f"cannot run: checkout of prefix {n}: {moved.stderr.strip()}",
                      file=sys.stderr)
                return CANNOT_RUN
            code = _measure(wt, below, custom, test_mode, prepared=prepared)
            _say_window(n, wt, custom)
            if code == BUDGET_CANNOT_TELL:
                # claunch-715fj: the gate's budget cut this prefix off before it
                # saw a failure. It is not green and not red, so the line keeps
                # its own code -- the merge train's receipt reads the number
                # here and a red one would blame a prefix nobody failed. No ref
                # is left, as for a failure, and the train stops.
                print(f"train: {n} - -> {tree} exit {BUDGET_CANNOT_TELL}")
                print(f"budget: cannot tell on prefix {n} ({name}); not green, "
                      f"not red; the train stops here")
                return BUDGET_CANNOT_TELL
            if code != 0:
                print(f"train: {n} - -> {tree} exit {MEASURE_FAILED}")
                print(f"measure failed: exit {code} on prefix {n} ({name}); "
                      f"the train stops here")
                return MEASURE_FAILED
            updated = _git(repo, "update-ref", ref, head)
            if updated.returncode != 0:
                print(f"cannot run: update-ref {ref}: {updated.stderr.strip()}",
                      file=sys.stderr)
                return CANNOT_RUN
            print(f"train: {n} {ref} -> {tree} exit {OK}")
            below = head
        return OK
    finally:
        _remove_worktree(repo, wt)
        if prepared:
            (Path(scratch) / PREPARE_MARK).unlink(missing_ok=True)


def _stack(repo: str, base_tip: str, tips: List[str], label: str) -> tuple:
    """The prefixes of ``tips`` merged onto ``base_tip`` in order, as commits.

    Returns ``(head, None)`` or ``(None, (code, why))``: ``CONFLICT`` when a tip
    does not merge, ``CANNOT_RUN`` when git fails."""
    below = base_tip
    for n, tip in enumerate(tips, start=1):
        merged = _git(repo, "merge-tree", "--write-tree", below, tip)
        if merged.returncode == 1:
            return None, (CONFLICT, f"prefix {n} ({tip[:12]}) does not merge onto {label}")
        if merged.returncode != 0:
            return None, (CANNOT_RUN, f"merge-tree for {tip[:12]}: {merged.stderr.strip()}")
        made = _git(repo, "-c", "user.name=preview-land",
                    "-c", "user.email=preview@claunch.invalid",
                    "commit-tree", merged.stdout.split()[0], "-p", below, "-p", tip,
                    "-m", f"train {n} on {label}")
        if made.returncode != 0 or not made.stdout.strip():
            return None, (CANNOT_RUN, f"commit-tree for {tip[:12]}: {made.stderr.strip()}")
        below = made.stdout.strip()
    return below, None


def _train_advance(repo: str, tips: List[str], base_tip: str, target_tip: str) -> int:
    """Does the advance ``base_tip..target_tip`` leave the train's measurement standing?"""
    measured, err = _stack(repo, base_tip, tips, base_tip[:12])
    if err is None:
        landing, err = _stack(repo, target_tip, tips, target_tip[:12])
    if err is not None:
        code, why = err
        print(f"advance: {'conflict' if code == CONFLICT else 'unsure'} -- {why}")
        return code
    tree = lambda rev: _git(repo, "rev-parse", f"{rev}^{{tree}}").stdout.strip() or None  # noqa: E731
    try:
        verdict, lines, _ = _load_merge_ready().train_advance(
            Path(repo), base_tip, tree(measured), tree(landing), target_tip,
            f"train of {len(tips)} on {base_tip[:12]}")
    except Exception as exc:  # noqa: BLE001 - an answer the caller reads as cannot-tell
        print(f"advance: unsure -- the advance check could not run ({exc})")
        return CANNOT_RUN
    for text in lines:
        print(f"  {text}")
    print(f"advance: {verdict}")
    return {"skip": OK, "narrow": MEASURE_FAILED, "overlap": MEASURE_FAILED}.get(verdict,
                                                                                CANNOT_RUN)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", default=".", help="a checkout of the repository (default: cwd)")
    ap.add_argument("--worktree", action="store_true",
                    help="measure the checkout's working tree (uncommitted and untracked "
                         "files included) merged onto --base; writes no preview ref "
                         "(claunch-ary2g.2)")
    ap.add_argument("--branch", action="append", default=None,
                    help="the candidate, as merge_ready is given it; repeat it to measure "
                         "several candidates in one bundle (one window wait)")
    ap.add_argument("--base", default="master", help="what to merge onto (default: master)")
    ap.add_argument("--expect-base", default=None, metavar="SHA",
                    help="the base a preceding merge_ready verdict was judged on (its "
                         "`judged-base:` line): check the merge onto the current --base "
                         "before building a worktree; exit 4 when the base moved and the "
                         "merge now conflicts (claunch-az237.32)")
    ap.add_argument("--preview-ref", default=None,
                    help=f"where to leave the merge (default: {PREVIEW_NS}/<branch>); "
                         f"one --branch only")
    ap.add_argument("--scratch", default=None,
                    help="directory for the worktree (default: $CLAUNCH_SCRATCH)")
    ap.add_argument("--measure-cmd", default=None,
                    help="shell command run in the worktree instead of the changed-tests measurement")
    ap.add_argument("--test-mode", choices=("sampling", "partial", "full"), default=None,
                    help="changed_tests.py --mode for the measurement (default: its own: "
                         "CLAUNCH_TEST_MODE, else full under CI, else sampling -- claunch-ce872)")
    ap.add_argument("--only", default=None, metavar="M1,M2",
                    help="measure just these test modules (changed_tests.py --only); "
                         "merge_ready prints the list when the advance allows it")
    ap.add_argument("--auto-narrow", action="store_true",
                    help="ask merge_ready's advance check which modules each candidate needs; "
                         "a candidate it cannot narrow keeps its whole selection")
    ap.add_argument("--train", action="store_true",
                    help="measure the --branch candidates as a merge train: prefix n is the "
                         "merge of the first n onto --base in order; each green prefix leaves "
                         f"{TRAIN_NS}/<base hash>/<n> and the first red or conflicting one "
                         "stops it (claunch-ary2g.1.1)")
    ap.add_argument("--advance-to", default=None, metavar="REF",
                    help="with --train: measure nothing; answer whether a train measured on "
                         "--base still stands on REF (exit 0 yes, 1 the advance reaches it, "
                         "2 cannot tell, 3 the tips conflict on REF -- claunch-ary2g.1.5)")
    ap.add_argument("--prepare", action="store_true",
                    help="with --train: do not measure; build the train worktree on --base and "
                         "run its preparation (the measurement's own dependency step, or "
                         "--prepare-cmd) so a measured run that follows can skip it "
                         "(claunch-zi78r)")
    ap.add_argument("--prepare-cmd", default=None,
                    help="the shell command --prepare runs in the train worktree instead of "
                         "the default measurement's dependency step; a checkout that replaces "
                         "the measurement with --measure-cmd needs this")
    ap.add_argument("--finish-preview", default=None, metavar="JSON", help=argparse.SUPPRESS)
    ap.add_argument("--exit", dest="measured_exit", type=int, default=0, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.finish_preview:
        # What changed_tests.py --then-json runs after a measurement (``_finish``).
        try:
            spec = json.loads(args.finish_preview)
            spec["wt"], spec["repo"]  # noqa: B018 - the keys _finish reads
        except (ValueError, KeyError, TypeError):
            print("cannot run: --finish-preview wants the JSON preview_land hands it",
                  file=sys.stderr)
            return CANNOT_RUN
        return _finish(spec, args.measured_exit)
    if (args.prepare or args.prepare_cmd) and not args.train:
        print("cannot run: --prepare and --prepare-cmd build the train's worktree; give "
              "--train", file=sys.stderr)
        return CANNOT_RUN
    if args.prepare and args.advance_to:
        print("cannot run: --advance-to measures nothing; --prepare builds a worktree",
              file=sys.stderr)
        return CANNOT_RUN
    if args.advance_to and not args.train:
        print("cannot run: --advance-to asks about a train; give --train", file=sys.stderr)
        return CANNOT_RUN
    if args.train and (args.worktree or args.preview_ref or args.only or args.auto_narrow):
        print("cannot run: --train measures whole prefixes and leaves its own refs; it takes "
              "no --worktree, --preview-ref, --only or --auto-narrow", file=sys.stderr)
        return CANNOT_RUN
    if args.worktree and (args.branch or args.preview_ref or args.auto_narrow):
        print("cannot run: --worktree measures the checkout itself; it takes no "
              "--branch, --preview-ref or --auto-narrow", file=sys.stderr)
        return CANNOT_RUN
    if not args.worktree and not args.branch:
        print("cannot run: give --branch (or --worktree)", file=sys.stderr)
        return CANNOT_RUN
    if args.branch and len(args.branch) > 1 and args.preview_ref:
        print("cannot run: --preview-ref names one ref and several --branch were given",
              file=sys.stderr)
        return CANNOT_RUN
    if args.only and args.auto_narrow:
        print("cannot run: --only and --auto-narrow both choose the modules", file=sys.stderr)
        return CANNOT_RUN
    if args.expect_base and args.train and args.advance_to:
        print("cannot run: --expect-base checks a merge onto --base; --advance-to "
              "measures nothing", file=sys.stderr)
        return CANNOT_RUN

    top = _git(args.repo, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        print(f"cannot run: {args.repo} is not a git checkout", file=sys.stderr)
        return CANNOT_RUN
    repo = top.stdout.strip()
    scratch = args.scratch or os.environ.get("CLAUNCH_SCRATCH")
    if not scratch:
        print("cannot run: no --scratch and CLAUNCH_SCRATCH is not set", file=sys.stderr)
        return CANNOT_RUN
    base_tip = _rev(repo, args.base)
    if not base_tip:
        print(f"cannot run: cannot resolve {args.base}", file=sys.stderr)
        return CANNOT_RUN
    expect_tip = None
    if args.expect_base:
        expect_tip = _rev(repo, args.expect_base)
        if not expect_tip:
            print(f"cannot run: cannot resolve --expect-base {args.expect_base}",
                  file=sys.stderr)
            return CANNOT_RUN
    if args.worktree:
        snap = _snapshot(repo)
        if not snap:
            print("cannot run: cannot snapshot the working tree", file=sys.stderr)
            return CANNOT_RUN
        if expect_tip:
            stopped = _expect_base(repo, [("worktree", snap)], base_tip, expect_tip,
                                   args.base)
            if stopped is not None:
                return stopped
        only = [m for m in args.only.split(",") if m] if args.only else None
        return _preview_one(repo, scratch, "worktree", snap, base_tip, args.base, None,
                            args.measure_cmd, args.test_mode, only)
    cands: List[tuple] = []
    for branch in args.branch:
        tip = _rev(repo, branch)
        if not tip:
            print(f"cannot run: cannot resolve {branch}", file=sys.stderr)
            return CANNOT_RUN
        cands.append((branch, tip, args.preview_ref or f"{PREVIEW_NS}/{branch}"))
    if args.train and args.advance_to:
        target_tip = _rev(repo, args.advance_to)
        if not target_tip:
            print(f"cannot run: cannot resolve {args.advance_to}", file=sys.stderr)
            return CANNOT_RUN
        return _train_advance(repo, [tip for _, tip, _ in cands], base_tip, target_tip)
    if expect_tip:
        stopped = _expect_base(repo, [(name, tip) for name, tip, _ in cands], base_tip,
                               expect_tip, args.base)
        if stopped is not None:
            return stopped
    if args.train and args.prepare:
        return _prepare(repo, scratch, base_tip, args.base, args.measure_cmd,
                        args.prepare_cmd)
    if args.train:
        return _train(repo, scratch, [(name, tip) for name, tip, _ in cands], base_tip,
                      args.base, args.measure_cmd, args.test_mode, args.prepare_cmd)

    only_by: dict = {}
    for name, tip, ref in cands:
        if args.only:
            only_by[name] = [m for m in args.only.split(",") if m]
        elif args.auto_narrow:
            narrow = _narrow(repo, name, tip, base_tip, ref)
            if narrow is not None:
                only_by[name] = narrow
                print(f"narrow: {name}: {len(narrow)} module(s): {' '.join(narrow)}")
    if len(cands) == 1:
        name, tip, ref = cands[0]
        return _preview_one(repo, scratch, name, tip, base_tip, args.base, ref,
                            args.measure_cmd, args.test_mode, only_by.get(name))
    return _bundle(repo, scratch, cands, base_tip, args.base, args.measure_cmd,
                   args.test_mode, only_by)


if __name__ == "__main__":
    sys.exit(main())
