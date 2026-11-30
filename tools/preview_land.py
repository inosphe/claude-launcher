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
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import List, Optional

PREVIEW_NS = "refs/claunch/preview"
TRAIN_NS = "refs/claunch/train"

OK, MEASURE_FAILED, CANNOT_RUN, CONFLICT = 0, 1, 2, 3
#: The base moved since ``--expect-base`` judged it and the merge now conflicts.
#: Its own code (not ``CONFLICT``) because the remedy is a gate re-run, not a
#: retry of this preview, and because it fires before a worktree exists
#: (claunch-az237.32). This command's 4 means nothing for ``merge_ready.py``'s.
BASE_MOVED_CONFLICT = 4


def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)


def _rev(repo: str, ref: str) -> Optional[str]:
    done = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return done.stdout.strip() if done.returncode == 0 else None


def _measure(wt: str, base_tip: str, custom: Optional[str],
             test_mode: Optional[str] = None, only: Optional[List[str]] = None) -> int:
    if custom:
        return subprocess.run(custom, shell=True, cwd=wt).returncode
    gate = ["uv", "run", "--directory", wt, "--no-sync", "python", "tools/changed_tests.py",
            "--repo", wt, "--base", base_tip]
    if test_mode:
        gate += ["--mode", test_mode]
    for module in only or ():
        gate += ["--only", module]
    steps: List[List[str]] = [
        ["uv", "sync", "--extra", "test", "--directory", wt],
        gate,
    ]
    for step in steps:
        code = subprocess.run(step).returncode
        if code != 0:
            return code
    return 0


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


def _preview_one(repo: str, scratch: str, name: str, tip: str, base_tip: str, base_name: str,
                 ref: Optional[str], custom: Optional[str], test_mode: Optional[str],
                 only: Optional[List[str]]) -> int:
    Path(scratch).mkdir(parents=True, exist_ok=True)
    wt = tempfile.mkdtemp(prefix="preview-", dir=scratch)
    try:
        added = _git(repo, "worktree", "add", "--detach", wt, base_tip)
        if added.returncode != 0:
            print(f"cannot run: git worktree add: {added.stderr.strip()}", file=sys.stderr)
            return CANNOT_RUN
        merged = _git(wt, "-c", "user.name=preview-land", "-c", "user.email=preview@claunch.invalid",
                      "merge", "--no-ff", "-m", f"preview of {name}", tip)
        if merged.returncode != 0:
            _git(wt, "merge", "--abort")
            print(f"conflict: {name} does not merge onto {base_name} ({base_tip[:12]})")
            return CONFLICT
        head = _git(wt, "rev-parse", "HEAD").stdout.strip()
        code = _measure(wt, base_tip, custom, test_mode, only)
        if code != 0:
            print(f"measure failed: exit {code} on the merge of {name} onto "
                  f"{base_name} ({base_tip[:12]}); no preview ref left")
            return MEASURE_FAILED
        if ref is None:
            tree = _git(wt, "rev-parse", "HEAD^{tree}").stdout.strip()
            print(f"landing tree: {tree} (working tree of {name} + {base_name} "
                  f"{base_tip[:12]}; no preview ref -- there is no tip yet)"
                  + (f" [narrowed to {len(only)} module(s)]" if only else ""))
            return OK
        updated = _git(repo, "update-ref", ref, head)
        if updated.returncode != 0:
            print(f"cannot run: update-ref {ref}: {updated.stderr.strip()}", file=sys.stderr)
            return CANNOT_RUN
        print(f"preview: {ref} -> {head[:12]} (tip {tip[:12]} + {base_name} {base_tip[:12]})"
              + (f" [narrowed to {len(only)} module(s)]" if only else ""))
        _say_verdict(wt, _git(wt, "rev-parse", "HEAD^{tree}").stdout.strip())
        return OK
    finally:
        _git(repo, "worktree", "remove", "--force", wt)
        shutil.rmtree(wt, ignore_errors=True)
        _git(repo, "worktree", "prune")


def _bundle(repo: str, scratch: str, cands: List[tuple], base_tip: str, base_name: str,
            custom: Optional[str], test_mode: Optional[str],
            only_by: dict) -> int:
    """One measurement for several candidates; a ref for each that merged."""
    Path(scratch).mkdir(parents=True, exist_ok=True)
    wt = tempfile.mkdtemp(prefix="preview-", dir=scratch)
    code = OK
    merged: List[tuple] = []
    try:
        added = _git(repo, "worktree", "add", "--detach", wt, base_tip)
        if added.returncode != 0:
            print(f"cannot run: git worktree add: {added.stderr.strip()}", file=sys.stderr)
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
        if measured == 0:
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
        _git(repo, "worktree", "remove", "--force", wt)
        shutil.rmtree(wt, ignore_errors=True)
        _git(repo, "worktree", "prune")
    for name, tip, ref in merged:
        one = _preview_one(repo, scratch, name, tip, base_tip, base_name, ref, custom,
                           test_mode, only_by.get(name))
        code = max(code, one) if one != OK else code
    return code


def _train(repo: str, scratch: str, cands: List[tuple], base_tip: str, base_name: str,
           custom: Optional[str], test_mode: Optional[str]) -> int:
    """Measure the cumulative prefixes of ``cands``; a ref for each green one."""
    ns = f"{TRAIN_NS}/{base_tip}"
    old = _git(repo, "for-each-ref", "--format=%(refname)", f"{ns}/")
    for name in old.stdout.split():
        _git(repo, "update-ref", "-d", name)
    Path(scratch).mkdir(parents=True, exist_ok=True)
    wt = tempfile.mkdtemp(prefix="train-", dir=scratch)
    try:
        added = _git(repo, "worktree", "add", "--detach", wt, base_tip)
        if added.returncode != 0:
            print(f"cannot run: git worktree add: {added.stderr.strip()}", file=sys.stderr)
            return CANNOT_RUN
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
            code = _measure(wt, below, custom, test_mode)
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
        _git(repo, "worktree", "remove", "--force", wt)
        shutil.rmtree(wt, ignore_errors=True)
        _git(repo, "worktree", "prune")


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
    args = ap.parse_args(argv)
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
    if args.train:
        return _train(repo, scratch, [(name, tip) for name, tip, _ in cands], base_tip,
                      args.base, args.measure_cmd, args.test_mode)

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
