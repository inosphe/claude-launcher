"""The worker's gate: the tests this branch's change can affect, and no more.

``improv-worker``'s review step has always said it runs a *simplified* suite
and that the full sweep belongs to the leader's batch. The command armed on
that step said otherwise: ``pytest tests -q -m "not worktree" -n 8`` selects
about 1450 of this suite's 1558 tests. The prose said "not the full sweep"
while the command ran 93% of it, six sessions ran it at once on leaving a
step, and a user eventually reported the obvious symptom -- workers keep
running the full suite.

``tools/changed_tests.py`` replaces it with a selection, by two rules that a
reader can check by eye: a changed test module runs, and a changed
``src``/``tools`` module pulls in its same-named test module if one exists.

The cases below are about the edges of that selection rather than its happy
path, because every one of them is a way the gate could quietly stop
covering something:

* uncommitted and untracked changes must count, or a round's brand-new test
  module -- which is untracked until it is added -- would not be run by the
  gate meant to check it;
* a deleted test module must not be selected, or the gate fails on a file
  that is gone on purpose;
* selecting nothing must pass, or prose-only rounds go red and the incentive
  becomes to fake a test edit.

The pytest invocation is built but not run: ``--list`` stops before that, and
what these tests are about is which files get chosen.
"""

from __future__ import annotations

import importlib.util
import json
import shlex
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

# The gate resolves which checkout to measure through this module, and
# three cases below replace that lookup -- the same idiom, and the same
# reason, as tests/test_landed_check.py.
from claude_launcher.cflow import checkout
from claude_launcher import test_tiers

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "changed_tests.py"


def _load():
    spec = importlib.util.spec_from_file_location("changed_tests", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


changed_tests = _load()

#: What the stand-in environment probe answers. The real probe spawns
#: ``uv run`` in the repository under test, which these fixtures do not have
#: a venv for; it is exercised on its own further down.
FAKE_ENVIRONMENT = {
    "python": "3.14.0", "implementation": "cpython", "platform": "linux",
    "packages": "aaaaaaaaaaaa", "package_count": 23,
}


_REAL_ENVIRONMENT_IDENTITY = changed_tests.environment_identity


@pytest.fixture(autouse=True)
def _partial_mode(monkeypatch):
    """These cases pin the ``partial`` gate; the sampling ones say ``--sampling``.

    Without this the mode would follow the shell running the suite --
    ``sampling`` in a local session, ``full`` under CI (claunch-ce872) --
    and a receipt key, a command line or a run count asserted below would
    change with where the suite happened to run.
    """
    monkeypatch.setenv("CLAUNCH_TEST_MODE", "partial")
    monkeypatch.delenv("CI", raising=False)


@pytest.fixture(autouse=True)
def _no_budget(monkeypatch):
    """These cases pin the run without a time budget; the budget cases say
    ``--budget`` (claunch-hnv43). With it on, a partial run collects its
    selection first, which the stand-in pytest of these cases does not
    answer for."""
    monkeypatch.setenv("CLAUNCH_TEST_BUDGET", "0")


@pytest.fixture(autouse=True)
def _fixed_environment(monkeypatch):
    monkeypatch.setattr(
        changed_tests, "environment_identity", lambda repo: dict(FAKE_ENVIRONMENT)
    )


_REAL_COUNT_TAIL_TESTS = changed_tests.count_tail_tests


@pytest.fixture(autouse=True)
def _no_tail_count(monkeypatch):
    """The receipt's tail count, unmeasured unless a case asks for it.

    ``run_and_record`` fills ``tail_counts`` by spawning a real ``uv run
    pytest --collect-only`` in the repository under test (one per run, about
    0.4 s each here; 82 spawns over 72 cases, claunch-l51xe). Inside the suite
    ``VIRTUAL_ENV`` is set, so ``uv run`` in a fixture repository (no uv
    project of its own) finds the outer venv's pytest and the collection
    really runs (probe: exit 0, ``no tests collected``); without it the spawn
    ends ``Failed to spawn: pytest``. No case outside the count's own asserts
    the value it gives. Those cases put the real one back:
    :func:`_stub_collection` and the real-pytest case below, which also checks
    that the counter leaves no ``__pycache__`` in the tree it measures -- the
    spawn this stub removes was the only other place that regression showed.
    """
    monkeypatch.setattr(changed_tests, "count_tail_tests", lambda *a, **k: None)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _write(repo: Path, rel: str, text: str = "x = 1\n") -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _build_repo(repo: Path) -> None:
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@t")
    _write(repo, "src/pkg/mesh.py")
    _write(repo, "src/pkg/lonely.py")
    _write(repo, "tools/deploy_check.py")
    _write(repo, "tests/test_mesh.py")
    _write(repo, "tests/test_deploy_check.py")
    _write(repo, "tests/test_unrelated.py")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "branch", "-M", "master")
    _git(repo, "checkout", "-q", "-b", "feature")


@pytest.fixture
def repo(tmp_path, repo_template) -> Path:
    """A repository shaped like this one: ``src/``, ``tools/``, ``tests/``.

    ``master`` carries a source module and its test, so a branch cut from it
    can change either and the mapping has something to find.

    One session builds the repository once (``repo_template``) and every test
    gets a ``shutil`` copy of it, so the per-test cost is a copy rather than
    the git processes of ``git init``/``config``/``commit``/``branch``
    (e00d3e2ea, claunch-wy2r). The copy keeps the template's index, whose
    cached ``dev``/``ino``/``ctime`` name the template directory, so git
    re-hashes the worktree instead of trusting the cache; the answer is the
    same as for a fresh ``git init`` -- that is what
    :func:`_tree_from_empty_index` compares against. Refreshing that index
    here cost one git process per test and bought nothing: over five
    alternating pairs of the repo-fixture subset, git processes fell
    127 -> 118 (exactly one per test) and the values did not move, and the
    module's own run fell 3817 -> 3613 with 247 passed both ways. The cases
    that forge a stale stat (:func:`_blind_setup`,
    ``test_a_same_second_same_size_rewrite_still_changes_the_tree``) settle
    the index themselves with their own ``add -A``, so none of them reads the
    copy's stat data; those four were green on three consecutive runs without
    the refresh.
    """
    return repo_template("changed-tests", _build_repo, tmp_path / "repo")


def _tree_from_empty_index(repo: Path) -> str:
    """``worktree_tree``'s answer with no stat cache to trust at all.

    Every file is re-hashed, so this cannot be wrong for the reason
    ``worktree_tree`` can be wrong -- which is what makes it usable as the
    ground truth the fast path is checked against.
    """
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "index"))
        subprocess.run(["git", "add", "-A"], cwd=str(repo), env=env, check=True)
        proc = subprocess.run(
            ["git", "write-tree"], cwd=str(repo), env=env,
            capture_output=True, text=True, check=True,
        )
        return proc.stdout.strip()


def _select(repo: Path) -> list:
    return changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))


def _seed_on_base(repo: Path, files: dict) -> None:
    """Put files in the *base* commit, not in the branch's change.

    Rules 1 and 3a would otherwise be impossible to tell apart: a test module
    written as part of the round is selected by rule 1 no matter what it
    contains, so a case meaning to prove "3a found this by its content" would
    pass on a file 3a never looked at.
    """
    _git(repo, "checkout", "-q", "master")
    for rel, text in files.items():
        _write(repo, rel, text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    _git(repo, "checkout", "-q", "feature")
    _git(repo, "rebase", "-q", "master")


def test_a_changed_test_module_is_selected(repo):
    _write(repo, "tests/test_mesh.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit the test")
    assert _select(repo) == ["tests/test_mesh.py"]


def test_a_changed_source_module_pulls_in_its_test(repo):
    """The rule that keeps the gate meaningful when only source moved.

    Without it a worker who edits ``mesh.py`` and extends its test in the
    same round is covered, but one who edits only source is not -- and that
    is the change most likely to break something.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit the source")
    assert _select(repo) == ["tests/test_mesh.py"]


def test_a_changed_tools_script_pulls_in_its_test(repo):
    """``tools/`` follows the same convention as ``src/`` and must be read
    the same way -- ``tools/deploy_check.py`` has ``tests/test_deploy_check.py``
    exactly as a source module would."""
    _write(repo, "tools/deploy_check.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit the tool")
    assert _select(repo) == ["tests/test_deploy_check.py"]


def test_a_changed_yaml_pulls_in_every_test_that_names_it(repo):
    """Rule 3a, and the regression that forced it to be derived.

    Rule 3 was first a hand-kept list of the tests guarding the workflows.
    It was wrong on its first outing: it missed ``test_cflow_window``, whose
    assertion about the leader's sweep gate that same round had just broken.
    The gate passed the round; a full sweep found the failure.

    A test that pins a yaml file *names* it, in order to load it. So the
    relationship is already written in the test's own source and can be read
    out of it -- there is no list to forget to update when a fourth test
    starts pinning the same workflow.
    """
    _seed_on_base(
        repo,
        {
            "tests/test_alpha.py": 'load("improv-worker.yaml")\n',
            "tests/test_beta.py": "# also pins improv-worker here\n",
            "tests/test_elsewhere.py": "nothing to do with it\n",
            "src/claude_launcher/workflows/improv-worker.yaml": "name: w\n",
        },
    )
    _write(repo, "src/claude_launcher/workflows/improv-worker.yaml", "name: w2\n")
    _git(repo, "commit", "-qam", "edit a workflow")

    picked = _select(repo)
    assert "tests/test_alpha.py" in picked
    assert "tests/test_beta.py" in picked
    assert "tests/test_elsewhere.py" not in picked


def test_a_test_that_globs_the_directory_is_still_reached(repo):
    """Rule 3b, for the case 3a provably cannot see.

    ``tests/test_sync_project_layer.py`` discovers the overrides through
    ``sync.overrides()``, which globs the directory -- it never writes
    "improv-worker" anywhere. Grepping for the name will never find it, so
    this one stays in a table, and the table stays that small.
    """
    _write(repo, "tests/test_sync_project_layer.py", "names = sync.overrides()\n")
    _write(repo, ".claunch/workflows/improv-leader.yaml", "name: l\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qam", "edit the override")

    assert "tests/test_sync_project_layer.py" in _select(repo)


def test_a_listed_glob_discoverer_that_is_absent_is_not_selected(repo):
    """The table names files, and a named file may be absent in a checkout
    that predates it -- selecting it would fail the gate on its own table."""
    _write(repo, "src/claude_launcher/workflows/improv-worker.yaml", "name: w\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qam", "edit a workflow, no guards present")

    assert _select(repo) == []


def test_a_non_python_asset_with_a_cross_language_guard_is_reached(repo):
    """Rule 3b's second shape, reported by a session before it bit them.

    ``app.js`` has no python importer -- ``test_web_topology`` boots it
    against a stub browser and drives ~40 ``tests/web/*_check.js`` files. So
    rule 2 skips it (not python) and rule 3a will not grep a three-letter
    stem, which left a whole round of web work selecting *nothing* and the
    gate passing green having run zero tests.
    """
    _seed_on_base(
        repo,
        {
            "tests/test_web_topology.py": "boots the frontend\n",
            "src/claude_launcher/web/static/app.js": "// v1\n",
        },
    )
    _write(repo, "src/claude_launcher/web/static/app.js", "// v2\n")
    _git(repo, "commit", "-qam", "edit the frontend")

    assert "tests/test_web_topology.py" in _select(repo)


def test_pytest_basetemp_selects_the_stdlib_only_gate_loader_test(repo):
    """claunch-8x0xw: the gate tools import ``pytest_basetemp``, and the test
    that loads them under ``python -S`` names neither it nor imports it, so
    rules 2 and 3a miss it; rule 3b names the pair."""
    _seed_on_base(
        repo,
        {
            "tests/test_gates_run_this_checkout.py": "loads the gates\n",
            "src/claude_launcher/pytest_basetemp.py": "# v1\n",
        },
    )
    _write(repo, "src/claude_launcher/pytest_basetemp.py", "# v2\n")
    _git(repo, "commit", "-qam", "edit pytest_basetemp")

    assert "tests/test_gates_run_this_checkout.py" in _select(repo)


def test_a_path_no_rule_can_map_is_reported_not_silently_skipped(repo, capsys):
    """The distinction the whole gate rests on: empty is not the same as fine.

    A gate that answers "nothing guards this" and "I could not work out what
    guards this" with the same green exit teaches people that green means
    checked. So unmappable paths are named, with what to do next.

    On **stdout**, with the selection: a landing procedure that split the
    streams was reading stdout alone, which put this list where nobody looked
    -- and unread spells the same as absent, which is the thing this case
    exists to prevent. See :data:`changed_tests.STREAMS`.
    """
    _write(repo, "assets/logo.bin", "\x00\x01\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qam", "add an asset nothing guards")

    assert changed_tests.main(["--repo", str(repo), "--list"]) == 0
    out = capsys.readouterr().out
    assert "assets/logo.bin" in out
    assert "not that they are fine" in out
    assert "EXPLICIT_GUARDS" in out  # says how to fix it, not just that


def test_the_search_term_is_a_filename_not_an_english_word():
    """Why ``needle`` exists, in the two cases that shaped it.

    A compound stem is a real reference: a test pinning ``improv-worker.yaml``
    writes ``improv-worker`` to load it. A plain word is not -- searching for
    ``whatever`` selected fourteen modules that merely used the word in a
    docstring, which is the full suite creeping back in by another route.
    """
    assert changed_tests.needle("improv-worker.yaml") == "improv-worker"
    assert changed_tests.needle("whatever.md") == "whatever.md"
    assert changed_tests.needle("app.js") == "app.js"       # too short to stand alone
    assert changed_tests.needle("style.css") == "style.css"  # a word, not a name


def test_a_very_short_stem_does_not_drag_in_the_whole_directory(repo):
    """Substring matching on a two-letter name would hit almost every file.

    Rule 3a widens on purpose, but widening to "everything" is just the full
    suite with extra steps -- which is the thing this script exists to stop.
    """
    _seed_on_base(
        repo,
        {
            "tests/test_alpha.py": "the letter a appears here\n",
            "docs/a.yaml": "x\n",
        },
    )
    _write(repo, "docs/a.yaml", "y\n")
    _git(repo, "commit", "-qam", "edit a short-named file")

    assert _select(repo) == []


def test_a_source_module_with_no_test_selects_nothing_rather_than_guessing(repo):
    """The convention holds for 47 of 107 modules here, so it has to be allowed
    to miss. Widening is the only thing it may do; inventing a filename that
    does not exist would make the gate fail on its own guess.

    Nothing imports ``lonely`` and nothing names it, so rules 2b and 2c are
    silent too -- which is the point: they widen where there is a written
    relationship to read, and stay quiet where there is none.
    """
    _write(repo, "src/pkg/lonely.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit a module with no twin")
    assert _select(repo) == []


# ---------------------------------------------------------------- rule 2b/2c
#
# Rule 2 alone maps a source file to its same-named test and stops there.
# Four rounds measured what that misses -- :func:`changed_tests.importers`
# carries the table -- and these pin the shape of each one.


def test_a_module_with_no_twin_is_still_reached_by_whoever_imports_it(repo):
    """The ``cflow_clock`` case: no ``tests/test_cflow_clock.py`` exists, so
    rule 2 selected nothing, the gate ran nothing, and it exited 0. Ten test
    modules import that file."""
    _seed_on_base(repo, {"tests/test_lonely_guard.py": "from pkg.lonely import thing\n"})
    _write(repo, "src/pkg/lonely.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit a module with no twin")
    assert _select(repo) == ["tests/test_lonely_guard.py"]


def test_a_module_with_a_twin_also_pulls_in_its_other_importers(repo):
    """The ``daemon/mesh`` case, and the only one of the four that cost
    something: the twin was selected and passed, while ``test_mesh_wire.py``
    -- which imports the same module and pins the strings it writes -- was
    not selected and held three real failures."""
    _seed_on_base(repo, {"tests/test_mesh_wire.py": "from pkg.mesh import send\n"})
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit the source")
    assert _select(repo) == ["tests/test_mesh.py", "tests/test_mesh_wire.py"]


def _tree_listing(repo: Path, tree: str) -> dict:
    """``{path: (mode, blob)}`` for a tree hash."""
    listing = {}
    for line in _git(repo, "ls-tree", "-r", tree).splitlines():
        meta, path = line.split("\t", 1)
        mode, _kind, blob = meta.split()
        listing[path] = (mode, blob)
    return listing


def test_the_receipt_tree_is_the_tree_the_merge_writes(repo):
    """The receipt's ``tree`` and the gate's landing tree are one axis.

    ``claude_launcher.gates.merge_ready`` requires a targeted receipt whose
    ``tree`` equals ``git merge-tree --write-tree <base> <tip>`` exactly, so
    a receipt computed any other way owes that value the same hash. They did
    not agree here (claunch-9k0nf follow-up): the receipt started from an
    EMPTY scratch index, and an index with no entries has no modes to carry,
    so ``add -A`` wrote ``100644`` for paths a commit records as ``100755``.
    On this checkout ``core.fileMode`` is ``false``, so git never consults
    the disk's executable bit at all and the two trees differ in the mode
    column and nothing else. Measured on the repository this case copies:
    ``worktree_tree`` ``43de1a48`` against the gate's ``20699571``, three
    entries apart, all mode-only with identical blobs.

    The comparison is made on a *clean* worktree, where the answer is
    knowable in advance: the merge of the base with this branch writes this
    branch's tree, and that is the value the receipt must name. It is a
    whole-tree comparison rather than a spot check of the mode column,
    because an axis is only the same axis if every entry agrees.
    """
    # The checkout this case models has ``core.fileMode=false``; ``git init``
    # picks ``true`` on POSIX, where the disk's missing bit is a real mode
    # change and the worktree is not clean (claunch-a4r8m).
    _git(repo, "config", "core.fileMode", "false")
    exec_path = "tools/install_freethreaded.sh"
    _write(repo, exec_path, "#!/bin/sh\necho hi\n")
    _git(repo, "add", "-A")
    # ``update-index --chmod`` is the only way to set the bit on a machine
    # whose checkout cannot report it; ``-c core.fileMode=true`` does not,
    # measured, and without this the case would model no mode at all.
    _git(repo, "update-index", "--chmod=+x", exec_path)
    _git(repo, "commit", "-q", "-m", "a script that is executable")

    receipt_tree = changed_tests.worktree_tree(repo)
    merged = subprocess.run(
        ["git", "-C", str(repo), "merge-tree", "--write-tree", "master", "HEAD"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    assert merged.returncode == 0, merged.stderr
    assert receipt_tree == merged.stdout.splitlines()[0].strip()
    assert _tree_listing(repo, receipt_tree)[exec_path][0] == "100755"


def test_a_path_deleted_from_the_worktree_leaves_the_seeded_index(repo):
    """Seeding from ``HEAD`` must not leave a ghost of a deleted path.

    The seed describes what ``HEAD`` contains; a file removed from the
    worktree is still in that description until ``add -A`` records the
    removal. If the removal did not reach the index, ``write-tree`` would
    name a tree carrying a file that is no longer there -- one the merge
    would not write, so the receipt would answer for the wrong axis again
    and for content nobody has.
    """
    _write(repo, "tools/vanishing.py", "gone = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "a file that will go")
    (repo / "tools/vanishing.py").unlink()

    receipt_tree = changed_tests.worktree_tree(repo)
    assert "tools/vanishing.py" not in _tree_listing(repo, receipt_tree)

    # The merge-tree side of the axis is deliberately not compared here: the
    # file is still in ``HEAD``, so a merge of commits still carries it, and
    # the two are only meant to agree once the deletion is committed. That
    # agreement is what ``test_the_receipt_tree_is_the_tree_the_merge_writes``
    # states on a clean worktree.
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "the file is gone")
    merged = subprocess.run(
        ["git", "-C", str(repo), "merge-tree", "--write-tree", "master", "HEAD"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    assert merged.returncode == 0, merged.stderr
    assert changed_tests.worktree_tree(repo) == merged.stdout.splitlines()[0].strip()


def test_a_path_new_in_the_worktree_is_100644_in_the_receipt_tree(repo):
    """Seeding the scratch index must not reach a path the seed cannot know.

    A ``read-tree HEAD`` start describes the tracked files; a path that is
    only in the worktree is not among them, so ``add -A`` supplies its mode.
    ``100644`` is the right answer: it is what a commit of this file records,
    and the gate's landing tree carries the same value. A test that only
    looked at the mode-carrying path would not notice this branch at all.
    """
    _write(repo, "tools/brand_new.py", "z = 3\n")

    receipt_tree = changed_tests.worktree_tree(repo)
    assert _tree_listing(repo, receipt_tree)["tools/brand_new.py"][0] == "100644"

    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "a new file")
    merged = subprocess.run(
        ["git", "-C", str(repo), "merge-tree", "--write-tree", "master", "HEAD"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    assert merged.returncode == 0, merged.stderr
    assert receipt_tree == merged.stdout.splitlines()[0].strip()


@pytest.mark.parametrize(
    "statement",
    [
        "from pkg.lonely import thing",
        "from pkg import lonely",
        "import pkg.lonely",
        "import pkg.lonely as short",
    ],
)
def test_every_spelling_of_the_import_reaches_the_module(repo, statement):
    """A test reaches a module by any of these and the dependency is the same.
    Recording only one spelling would make the selection depend on the
    author's habit, which is the naming convention's mistake again."""
    _seed_on_base(repo, {"tests/test_importer.py": statement + "\n"})
    _write(repo, "src/pkg/lonely.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit a module with no twin")
    assert "tests/test_importer.py" in _select(repo)


def test_importing_a_sibling_is_not_importing_this_one(repo):
    """The negative half of 2b. A rule that selected every test importing
    anything from the package would pass every test above and be worthless."""
    _seed_on_base(repo, {"tests/test_sibling.py": "from pkg.mesh import send\n"})
    _write(repo, "src/pkg/lonely.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit a module with no twin")
    assert "tests/test_sibling.py" not in _select(repo)


def test_the_import_graph_is_not_followed_past_the_test(repo):
    """2b reads what a test imports, not what those imports reach.

    The transitive closure was measured on this suite before the bound was
    chosen: it selects a median of 1054 of 2489 tests -- 42% of the suite for
    the median source module, and 25% or more for 92 of the 107 of them. That
    is the leader's full sweep wearing the worker's name, and it would end the
    only thing this gate is for. The cost of the bound is this test's subject:
    a test that reaches the changed module only through another module is
    genuinely missed, and that is a documented limit rather than an oversight.
    """
    _seed_on_base(
        repo,
        {
            "src/pkg/middle.py": "from pkg.lonely import thing\n",
            "tests/test_middle.py": "from pkg.middle import thing\n",
        },
    )
    _write(repo, "src/pkg/lonely.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit a module with no twin")
    assert _select(repo) == []


def test_a_guard_that_names_the_file_without_importing_it_is_reached(repo):
    """Rule 2c. ``test_delivery_contract`` keys a table on
    ``("cli_sessions.py", "_cmd_send_keys")`` and imports nothing from it --
    an import graph alone cannot see that, and it is a real guard."""
    _seed_on_base(
        repo,
        {"tests/test_contract.py": 'PINS = {("cli_sessions.py", "_cmd_send"): "x"}\n'},
    )
    _write(repo, "src/pkg/cli_sessions.py", "x = 2\n")
    assert "tests/test_contract.py" in _select(repo)


def test_a_tools_script_is_reached_by_name_since_it_has_no_module_path(repo):
    """``tools/`` is not importable under a package name -- its tests load it
    with ``spec_from_file_location`` -- so 2b returns nothing for it by
    construction and 2c is what speaks."""
    _seed_on_base(repo, {"tests/test_runs_the_script.py": 'SCRIPT = "tools/merge_ready.py"\n'})
    _write(repo, "tools/merge_ready.py", "x = 2\n")
    assert "tests/test_runs_the_script.py" in _select(repo)


def test_a_package_init_is_reached_by_whoever_imports_the_package(repo):
    """``src/pkg/__init__.py`` is named by its *package*, which is what a test
    writes when it imports from it."""
    _seed_on_base(
        repo,
        {"src/pkg/__init__.py": "", "tests/test_pkg_user.py": "from pkg import mesh\n"},
    )
    _write(repo, "src/pkg/__init__.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit the package init")
    assert "tests/test_pkg_user.py" in _select(repo)


def test_a_package_init_does_not_drag_in_every_test_that_defines_a_class(repo):
    """Why :func:`changed_tests._is_dunder` exists. 2c's search term for
    ``__init__.py`` is the stem ``__init__``, which is not a reference to
    anything -- in this repository it appears in 35 of 118 test modules, none
    of them about a three-line package init. 2b already holds that file's real
    dependents."""
    _seed_on_base(
        repo,
        {
            "src/pkg/__init__.py": "",
            "tests/test_says_init.py": "class C:\n    def __init__(self):\n        pass\n",
        },
    )
    _write(repo, "src/pkg/__init__.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit the package init")
    assert "tests/test_says_init.py" not in _select(repo)


def test_a_test_module_that_will_not_parse_does_not_break_the_gate(repo):
    """This gate runs on working trees, so a half-typed file is a normal state
    for one. A parser that raised here would turn "somebody is mid-edit" into
    a gate that cannot run at all."""
    _seed_on_base(repo, {"tests/test_half_typed.py": "def broken(:\n"})
    _write(repo, "src/pkg/lonely.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit a module with no twin")
    assert _select(repo) == []


def _forget_parsed_imports() -> None:
    """A new gate run, which is a new process with nothing parsed yet."""
    changed_tests._TEST_IMPORTS.clear()


def test_the_import_map_outlives_the_process_that_parsed_it(repo):
    """Every gate run is a new process and the whole test tree costs 6.98 s of
    CPU to parse here (claunch-cc1j6.2). The map is kept beside the index, so
    the next process stats the files instead: with the parser replaced by one
    that raises, the second read still answers -- from the cache."""
    _forget_parsed_imports()
    first = changed_tests.test_imports(repo)
    cache = changed_tests._import_cache_path(repo)
    assert cache is not None and cache.is_file(), "no cache written into the .git dir"
    fingerprint = changed_tests._parser_fingerprint()

    _forget_parsed_imports()

    def _boom(path, pkg=""):
        raise AssertionError("parsed a module the cache already had")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(changed_tests, "_imported_names_from_text", _boom)
        patch.setattr(changed_tests, "_parser_fingerprint", lambda: fingerprint)
        again = changed_tests.test_imports(repo)
    assert again == first


def test_only_the_edited_test_module_is_parsed_again(repo):
    """A round edits one test module; the other entries are still valid. The
    cache is per file, not per tree, so exactly one module is parsed again."""
    _forget_parsed_imports()
    changed_tests.test_imports(repo)
    _write(repo, "tests/test_unrelated.py", "import pkg.mesh\n")
    _forget_parsed_imports()

    real = changed_tests._imported_names_from_text
    fingerprint = changed_tests._parser_fingerprint()
    parsed: list = []

    def _counting(text, pkg=""):
        parsed.append(text)
        return real(text, pkg)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(changed_tests, "_imported_names_from_text", _counting)
        patch.setattr(changed_tests, "_parser_fingerprint", lambda: fingerprint)
        again = changed_tests.test_imports(repo)
    assert len(parsed) == 1, "parsed more than the one module that changed"
    assert "pkg.mesh" in again["tests/test_unrelated.py"]


def test_a_test_module_is_read_once_per_parse(repo):
    """The digest and the names have to come from the same bytes. Two reads
    leave a window in which a rewrite pairs one version's digest with the
    other's names, and the entry is then trusted for a file it never
    described (claunch-cc1j6.2.1). One read is the whole defence."""
    path = repo / "tests" / "test_unrelated.py"
    reads = {"bytes": 0, "text": 0}
    real_bytes, real_text = Path.read_bytes, Path.read_text

    def counting_bytes(self):
        if self == path:
            reads["bytes"] += 1
        return real_bytes(self)

    def counting_text(self, *args, **kwargs):
        if self == path:
            reads["text"] += 1
        return real_text(self, *args, **kwargs)

    _forget_parsed_imports()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Path, "read_bytes", counting_bytes)
        patch.setattr(Path, "read_text", counting_text)
        changed_tests.test_imports(repo)
    assert reads == {"bytes": 1, "text": 0}


def test_one_malformed_entry_costs_one_module_not_the_map(repo):
    """A cache file whose entry has the wrong shape is dropped entry by
    entry. Falling back to a cold parse for the whole map would be correct
    and would also throw away every other module's saving."""
    _forget_parsed_imports()
    warm = changed_tests.test_imports(repo)
    cache = changed_tests._import_cache_path(repo)
    payload = json.loads(cache.read_text(encoding="utf-8"))
    bad_key = "tests/test_unrelated.py"
    payload["files"][bad_key] = [*payload["files"][bad_key][:3], "abc"]
    cache.write_text(json.dumps(payload), encoding="utf-8")

    _forget_parsed_imports()
    real = changed_tests._imported_names_from_text
    fingerprint = changed_tests._parser_fingerprint()
    parsed: list = []

    def _counting(text, pkg=""):
        parsed.append(text)
        return real(text, pkg)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(changed_tests, "_imported_names_from_text", _counting)
        patch.setattr(changed_tests, "_parser_fingerprint", lambda: fingerprint)
        again = changed_tests.test_imports(repo)
    assert len(parsed) == 1, "one malformed entry reparsed more than its own module"
    assert again == warm


def test_a_change_that_keeps_the_stat_is_still_parsed_again(repo):
    """``cp -p``, ``rsync -a``, ``touch -r`` and ``os.utime`` all hand a file
    another file's stat, so ``(mtime_ns, size)`` agreeing is a hint rather
    than proof. The entry is trusted by the contents' digest, and this is the
    case that says so: same size, mtime put back, one import different."""
    path = repo / "tests" / "test_unrelated.py"
    _write(repo, "tests/test_unrelated.py", "import a\n")
    _forget_parsed_imports()
    first = changed_tests.test_imports(repo)
    assert "a" in first["tests/test_unrelated.py"]

    before = path.stat()
    _write(repo, "tests/test_unrelated.py", "import b\n")
    after = path.stat()
    assert after.st_size == before.st_size
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    restored = path.stat()
    assert (restored.st_mtime_ns, restored.st_size) == (
        before.st_mtime_ns,
        before.st_size,
    )

    _forget_parsed_imports()
    again = changed_tests.test_imports(repo)
    assert "b" in again["tests/test_unrelated.py"]
    assert "a" not in again["tests/test_unrelated.py"]


def test_a_change_to_the_parser_retires_every_entry(repo):
    """Names are only as good as the rule that extracted them. When
    :func:`_imported_names` itself changes, the recorded entries answer a
    question the new parser would not ask, so the whole cache is dropped and
    the parse runs again."""
    _forget_parsed_imports()
    changed_tests.test_imports(repo)
    _forget_parsed_imports()

    def _boom(path, pkg=""):
        raise AssertionError("trusted entries a different parser produced")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(changed_tests, "_imported_names_from_text", _boom)
        patch.setattr(changed_tests, "_parser_fingerprint", lambda: "another-parser")
        with pytest.raises(AssertionError):
            changed_tests.test_imports(repo)


def test_a_cache_this_gate_cannot_read_is_a_cold_parse(repo):
    """Truncated, foreign or half-written: the cache is bookkeeping, so it
    answers nothing and parsing proceeds."""
    cache = changed_tests._import_cache_path(repo)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text("{not json", encoding="utf-8")
    _forget_parsed_imports()
    got = changed_tests.test_imports(repo)
    assert set(got) == {"tests/test_deploy_check.py", "tests/test_mesh.py",
                        "tests/test_unrelated.py"}


def test_the_import_cache_never_shows_up_as_a_worktree_change(repo):
    """It lives in the git directory, where bookkeeping belongs; a gate that
    dirtied the tree it measures would trip the very preflight it runs after."""
    _forget_parsed_imports()
    changed_tests.test_imports(repo)
    assert _git(repo, "status", "--porcelain").strip() == ""


def test_this_repository_reaches_the_clock_tests_that_have_no_twin():
    """The case the rule was written for, pinned against the real tree.

    ``CflowReminderSource`` lives in ``daemon/cflow_clock.py`` and its
    canonical test is ``tests/test_reminder_clock.py`` -- a name the
    convention cannot reach, because the clocks in that file are tested one
    class per module.
    """
    repo = Path(__file__).resolve().parents[1]
    assert not (repo / "tests" / "test_cflow_clock.py").exists(), (
        "the twin now exists, so this case no longer proves what it was "
        "written to prove -- pick another module with no same-named test"
    )
    picked = changed_tests.select(repo, ["src/claude_launcher/daemon/cflow_clock.py"])
    assert "tests/test_reminder_clock.py" in picked

    picked = changed_tests.select(
        repo, ["src/claude_launcher/daemon/session_reminder.py"]
    )
    assert "tests/test_reminder_clock.py" in picked


def test_uncommitted_and_untracked_changes_count(repo):
    """The state the gate actually runs in.

    The review step comes *before* the commit step, so at the moment this
    runs the round's work is usually still in the working tree -- and a test
    module written this round is untracked until somebody adds it. A gate
    that read only committed history would skip precisely the tests the
    round just wrote.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")          # tracked, uncommitted
    _write(repo, "tests/test_brand_new.py")             # untracked
    assert _select(repo) == ["tests/test_brand_new.py", "tests/test_mesh.py"]


def test_a_deleted_test_module_is_not_selected(repo):
    """Removing a test is a legitimate change; running the removed file is not.

    git reports the deletion as a changed path, so the selection has to check
    that what it picked still exists or the gate fails on the absence it was
    told about.
    """
    (repo / "tests" / "test_mesh.py").unlink()
    _git(repo, "commit", "-qam", "drop the test")
    assert _select(repo) == []


def test_an_unrelated_test_is_never_dragged_in(repo):
    """The negative half of the claim. If the selection quietly widened back
    toward the whole directory nothing above would fail -- this is what
    notices."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit the source")
    assert "tests/test_unrelated.py" not in _select(repo)


def test_a_base_that_moved_ahead_does_not_drag_in_its_commits(repo):
    """Selection is about *this branch's* change, measured from the merge base.

    master moves constantly here -- twice in the hour this was written. A
    two-dot diff would hand the worker every test touched by everyone else's
    landings since it branched, which is the full suite again by another
    route.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _git(repo, "commit", "-qam", "my change")

    _git(repo, "checkout", "-q", "master")
    _write(repo, "tests/test_unrelated.py", "x = 99\n")
    _git(repo, "commit", "-qam", "somebody else's landing")
    _git(repo, "checkout", "-q", "feature")

    assert _select(repo) == ["tests/test_mesh.py"]


def test_selecting_nothing_passes(repo, capsys):
    """A prose-only round must not be red.

    One landed in this repository on the day this was written: three yaml
    files, no tests. Failing it would leave a worker two options, and the
    cheap one is to touch a test file so the gate lets go.
    """
    _write(repo, "README.md", "docs\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qam", "docs only")

    assert changed_tests.main(["--repo", str(repo), "--list"]) == 0
    assert "no test modules map to this change" in capsys.readouterr().out


def test_the_gate_reports_what_it_chose(repo, capsys):
    """The worker has to copy this into its report, and the step now asks for
    the module list by name -- so the selection has to be printed, not just
    acted on."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert changed_tests.main(["--repo", str(repo), "--list"]) == 0
    out = capsys.readouterr().out
    assert "tests/test_mesh.py" in out
    assert "1 test module(s) selected" in out


def test_outside_a_repository_it_cannot_tell_rather_than_passing(tmp_path):
    """Green is the dangerous answer to a broken query: it would report "no
    tests to run" for a checkout it could not read at all."""
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    assert changed_tests.main(["--repo", str(plain)]) == changed_tests.CANNOT_TELL


# --------------------------------------------------------------------------- #
# The command it builds.
# --------------------------------------------------------------------------- #


def test_one_module_runs_serially(repo):
    """xdist costs a process spawn per worker, and this suite's wall clock is
    process spawns rather than CPU. Parallelising a single module is slower
    than not."""
    cmd = changed_tests.build_command(["tests/test_mesh.py"])
    assert "-n" not in cmd


def test_several_modules_run_parallel_but_bounded(repo):
    """Bounded well under the sweep's measured optimum of 8, because several
    of these run at once across sessions -- the mesh's normal state is six."""
    cmd = changed_tests.build_command([f"tests/test_{i}.py" for i in range(10)])
    assert cmd[cmd.index("-n") + 1] == str(changed_tests.MAX_WORKERS)
    assert changed_tests.MAX_WORKERS <= 4


def test_a_window_grant_sets_the_parallel_width(repo):
    cmd = changed_tests.apply_worker_advice(
        changed_tests.build_command([f"tests/test_{i}.py" for i in range(10)]), 6
    )
    assert cmd[cmd.index("-n") + 1] == "6"


def test_the_command_never_names_the_whole_test_directory():
    """The regression this whole file guards.

    ``pytest tests`` is one small edit away from every selection above, and
    it would restore exactly the behaviour that was reported: the worker
    running the full suite.
    """
    cmd = changed_tests.build_command(["tests/test_mesh.py"])
    assert "tests" not in cmd, (
        "the worker gate must name individual modules, never the test "
        "directory -- that is the full suite again"
    )
    assert "--no-sync" in cmd  # a gate does not re-resolve a live daemon's venv


# --------------------------------------------------------------------------- #
# The basetemp: one string doing three jobs.
# --------------------------------------------------------------------------- #
#
# The path passed to ``--basetemp`` is pytest's scratch root, it is the only
# thing in a process listing that says whose pytest that is, and -- because a
# cflow gate keeps no stdout -- its CreationTime and ``popen-gw*`` count are
# the only surviving record of when a dead run started and how wide it ran.
#
# pytest empties an explicit basetemp when the run starts, so those three only
# coexist if the name is unique per run. It used to be ``C:/t/<session>c``,
# fixed for the session's whole life, which meant a round's second gate erased
# the first's record at startup -- measured, and the reason these exist.


def test_basetemp_is_unique_per_run(monkeypatch):
    """The regression this section guards: a reused name is a lost timeline.

    pytest ``rm_rf``s an explicit basetemp at startup, so two runs on one name
    do not merely collide -- the later one destroys the earlier one's record
    of itself, and a gate has no stdout to fall back on.
    """
    monkeypatch.setenv("CLAUNCH_SESSION", "s99")
    first = changed_tests.session_basetemp("s99", now=1_000_000)
    later = changed_tests.session_basetemp("s99", now=1_000_061)
    assert first != later


def test_basetemp_still_says_whose_run_it_is(monkeypatch):
    """Generation must not cost identity: a process scan matches the prefix.

    Uniqueness and recognisability are different properties of the same
    string, and conflating them is what pinned the old name -- the session
    only ever needed to be *findable*, not the whole path to be stable.
    """
    path = changed_tests.session_basetemp("s99", now=1_000_000)
    assert "/s99c" in path
    assert path.startswith(changed_tests.basetemp_root().as_posix())


def test_basetemp_stays_under_the_measured_path_ceiling(monkeypatch):
    """48 characters, measured, not guessed: xdist nests ``popen-gwN/`` under
    it and the transcript tests fold an absolute cwd back into a filename, so
    the path is ``2*basetemp+162`` against MAX_PATH -- 48 passes at 258, 49
    fails at 260. The generation suffix has to be spent out of that budget.
    MAX_PATH is Windows', so this is the Windows root, taken on any host."""
    monkeypatch.setattr(changed_tests.pytest_basetemp, "_windows", lambda: True)
    path = changed_tests.session_basetemp("s1234567890", now=1_000_000)
    assert path.startswith("C:/t/s1234567890c"), path
    assert len(path) <= 48, path


def test_the_posix_basetemp_is_absolute_and_outside_the_checkout(monkeypatch):
    """claunch-wt12o.5: on POSIX ``C:/t`` is a *relative* path, so pytest
    resolved it against the cwd -- the checkout under test -- and either made
    ``C:/t/...`` there or died in INTERNALERROR with no ``C:`` to put it in.
    Off Windows the root is the launcher home's ``basetemp`` directory."""
    from claude_launcher import config

    monkeypatch.setattr(changed_tests.pytest_basetemp, "_windows", lambda: False)
    path = Path(changed_tests.session_basetemp("s99", now=1_000_000))
    assert path.is_absolute(), path
    assert path.parent == config.launcher_home() / "basetemp"
    assert SCRIPT.parents[1] not in path.parents, path


def test_a_pinned_basetemp_reaches_the_command():
    """A hand run needs to be able to name its own tree -- that is how the
    two runs of one round stay separable when one of them is not the gate."""
    cmd = changed_tests.build_command(
        ["tests/test_mesh.py"], basetemp="C:/t/pinned"
    )
    assert "--basetemp=C:/t/pinned" in cmd


def test_the_command_says_where_and_how_wide_a_run_is():
    """The receipt and the run summary read both off the command line, so
    the reaper's row and the receipt agree on what ran (claunch-4zc51.2)."""
    wide = changed_tests.build_command(["a.py", "b.py"], basetemp="C:/t/x", workers=2)
    assert changed_tests.command_basetemp(wide) == "C:/t/x"
    assert changed_tests.command_workers(wide) == 2
    serial = changed_tests.build_command(["a.py"], basetemp="C:/t/y")
    assert changed_tests.command_workers(serial) == 1
    assert changed_tests.command_basetemp(["pytest"]) is None


def test_a_run_leaves_its_summary_in_its_basetemp(tmp_path):
    """What the daemon's reaper copies into its row before deleting the tree."""
    changed_tests.write_run_summary(str(tmp_path), {"tree": "t1", "exit_code": 0})
    summary = json.loads((tmp_path / changed_tests.RUN_SUMMARY).read_text(encoding="utf-8"))
    assert summary == {"tree": "t1", "exit_code": 0}
    # A basetemp pytest never made (a run that died first) is not an error.
    changed_tests.write_run_summary(str(tmp_path / "missing"), {"tree": "t1"})
    changed_tests.write_run_summary(None, {"tree": "t1"})


def _age(path, seconds_ago):
    """Make ``path`` look like a run that stopped ``seconds_ago`` seconds ago.

    The prune keeps a basetemp that anything wrote to recently
    (:func:`changed_tests.basetemp_is_live`), so a directory a test has just
    created is *live* -- correctly, it could belong to a run that is still
    going. Tests of the prune age theirs first."""
    stamp = time.time() - seconds_ago
    os.utime(path, (stamp, stamp))


def test_pruning_keeps_the_newest_and_leaves_other_sessions_alone(
    tmp_path, monkeypatch
):
    """Unique names mean nothing ever reclaims a directory -- with an explicit
    basetemp pytest skips its own end-of-session cleanup as well -- so this
    round added the reclaiming. Two properties matter more than the count:

    * the newest survive, because a *live* sibling run of the same session is
      always among them (a hand run overlapping a gate run is normal), and
    * another session's directories are that session's evidence. Deleting
      them would trade this bug for a worse one.
    """
    root = tmp_path / "t"  # conftest seeds tmp_path itself, so take a subdir
    root.mkdir()
    monkeypatch.setattr(changed_tests, "basetemp_root", lambda: root)
    for stamp in ("0101000001", "0101000002", "0101000003"):
        (root / f"s99c{stamp}").mkdir()
        _age(root / f"s99c{stamp}", 86400)
    (root / "s99c").mkdir()  # the pre-generation name, aged out by sorting
    _age(root / "s99c", 86400)
    theirs = root / "s98c0101000001"
    theirs.mkdir()
    _age(theirs, 86400)

    dropped = changed_tests.prune_basetemps("s99", keep=2)

    survivors = sorted(p.name for p in root.iterdir())
    assert survivors == ["s98c0101000001", "s99c0101000002", "s99c0101000003"]
    assert theirs.exists(), "another session's timeline is not ours to delete"
    assert sorted(p.name for p in dropped) == ["s99c", "s99c0101000001"]


def test_a_live_basetemp_is_not_deleted_however_old_its_name(
    tmp_path, monkeypatch
):
    """claunch-sav1d.

    The prune chose by name only, and the train runs shared one ``worker``
    namespace: a live train's basetemp was the oldest name and was deleted
    under it, taking its pytest fixtures with it (12 red tests that were
    green in any plain worktree). A directory something has written to
    recently is a run, not a leftover -- its name does not decide that.
    """
    root = tmp_path / "t"
    root.mkdir()
    monkeypatch.setattr(changed_tests, "basetemp_root", lambda: root)
    live = root / "s99c0101000001"
    live.mkdir()
    (live / "popen-gw0").mkdir()
    # Older names, all dead: every one of them is a prune candidate.
    for stamp in ("0101000002", "0101000003", "0101000004"):
        (root / f"s99c{stamp}").mkdir()
        _age(root / f"s99c{stamp}", 86400)

    dropped = [p.name for p in changed_tests.prune_basetemps("s99", keep=1)]

    assert live.exists(), "a live run's fixtures are not this prune's to erase"
    assert "s99c0101000001" not in dropped
    assert dropped and all("/" not in n for n in dropped)
    # The dead ones are still reclaimed -- the check skips live trees, it
    # does not stop the prune.
    assert sorted(dropped) == ["s99c0101000002", "s99c0101000003"]


def test_a_gateway_directory_mtime_counts_as_liveness(tmp_path):
    """xdist writes into ``popen-gw*`` while the directory itself sits still;
    a run with no new ``tmp_path`` entries for an hour is still a run."""
    path = tmp_path / "s99c0101000001"
    path.mkdir()
    gateway = path / "popen-gw3"
    gateway.mkdir()
    # Creating the gateway moved the directory's own mtime; age both, so only
    # the gateway's own mtime can answer the second assertion.
    _age(gateway, 7200)
    _age(path, 7200)
    now = time.time()
    assert not changed_tests.basetemp_is_live(path, now=now)
    _age(gateway, 10)
    assert changed_tests.basetemp_is_live(path, now=now)


def test_a_train_prunes_the_train_family_and_never_a_session(tmp_path, monkeypatch):
    """A train id is minted per train and never runs twice, so a namespace of
    its own would never be pruned again; the trains share one family
    (claunch-sav1d). A session's trees stay out of it, and a live train's do
    too -- the same rule the session prune follows."""
    root = tmp_path / "t"
    root.mkdir()
    monkeypatch.setattr(changed_tests, "basetemp_root", lambda: root)
    live_a = root / "train-aaaac0101000001"
    old_b = root / "train-bbbbc0101000002"
    old_c = root / "train-cccc0101000003"
    live_a.mkdir()  # written to just now: a run in progress, oldest name
    for p in (old_b, old_c):
        p.mkdir()
        _age(p, 86400)
    theirs = root / "s99c0101000004"
    theirs.mkdir()
    _age(theirs, 86400)

    dropped = [p.name for p in changed_tests.prune_basetemps("train-dddd", keep=1)]

    assert dropped == ["train-bbbbc0101000002"]
    assert live_a.exists() and old_c.exists()
    assert theirs.exists(), "a session's tree is not a train's to prune"
    # A session's prune still ignores the train family, the other way round.
    assert changed_tests.basetemp_family("s99") == [theirs]


def test_a_train_names_the_basetemp_in_the_command(monkeypatch):
    """The name reaches pytest: ``<root>/train-<tid>c<stamp>``, so a train's
    prune globs only its own trees (claunch-sav1d)."""
    monkeypatch.setenv(changed_tests.BASETEMP_SESSION_ENV, "train-abc123")
    cmd = changed_tests.build_command(["tests/test_mesh.py"])
    flags = [a for a in cmd if a.startswith("--basetemp=")]
    assert len(flags) == 1, cmd
    path = flags[0].split("=", 1)[1]
    # ``session_basetemp`` writes the root with forward slashes (``C:/t``);
    # ``str()`` of the root is ``C:\t`` on Windows.
    root = changed_tests.basetemp_root().as_posix()
    assert path.startswith(f"{root}/train-abc123c"), path
    # The same name the prune will glob: `<session>c*`.
    assert path.rsplit("/", 1)[1].startswith("train-abc123c")


def test_a_train_names_its_own_basetemp(monkeypatch):
    """The train identity wins over ``worker`` and over a session name.

    ``merge_train.tool_env`` drops ``CLAUNCH_SESSION``, so before claunch-sav1d
    every train fell through to the ``worker`` default and wrote into one
    shared namespace -- and the shared namespace is what the prune then
    erased from under a live run."""
    monkeypatch.delenv(changed_tests.BASETEMP_SESSION_ENV, raising=False)
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    assert changed_tests.session_name() == "worker"
    monkeypatch.setenv("CLAUNCH_SESSION", "dev1")
    assert changed_tests.session_name() == "dev1"
    monkeypatch.setenv(changed_tests.BASETEMP_SESSION_ENV, "train-abc123")
    assert changed_tests.session_name() == "train-abc123"
    # An empty value is "not given", not a nameless basetemp.
    monkeypatch.setenv(changed_tests.BASETEMP_SESSION_ENV, "  ")
    assert changed_tests.session_name() == "dev1"


def test_pruning_survives_a_locked_directory(tmp_path, monkeypatch):
    """Housekeeping never decides a gate. A directory that cannot be removed
    is a live run or an open handle; going red over it would turn a lost temp
    tree into a lost round."""
    root = tmp_path / "t"
    root.mkdir()
    monkeypatch.setattr(changed_tests, "basetemp_root", lambda: root)
    for stamp in ("0101000001", "0101000002"):
        (root / f"s99c{stamp}").mkdir()
        # Dead trees, so the erase is actually attempted: a live one is
        # skipped before the call this test is about (claunch-sav1d).
        _age(root / f"s99c{stamp}", 86400)

    def boom(path):
        raise OSError(32, "The process cannot access the file")

    monkeypatch.setattr(changed_tests.shutil, "rmtree", boom)
    assert changed_tests.prune_basetemps("s99", keep=1) == []


def test_the_gate_makes_the_default_root_before_it_runs(
    repo, gate, tmp_path, monkeypatch
):
    """pytest creates the basetemp but not the directory it sits in
    (``getbasetemp``'s ``mkdir`` has no ``parents``). On a host that never
    had the root, the first gate died in INTERNALERROR with
    ``FileNotFoundError`` and ran nothing -- measured on Linux, claunch-wt12o.5."""
    root = tmp_path / "never" / "made"
    monkeypatch.setattr(changed_tests, "basetemp_root", lambda: root)
    _write(repo, "src/pkg/mesh.py", "x = 2\n")

    assert gate() == 0
    assert root.is_dir()


def test_a_pinned_basetemp_leaves_the_default_root_alone(
    repo, gate, tmp_path, monkeypatch
):
    """A pinned ``--basetemp`` names its own parent; the default root is not
    this run's to make."""
    root = tmp_path / "never" / "made"
    monkeypatch.setattr(changed_tests, "basetemp_root", lambda: root)
    _write(repo, "src/pkg/mesh.py", "x = 2\n")

    assert gate("--basetemp", str(tmp_path / "pinned")) == 0
    assert not root.exists()


def test_the_script_runs_as_a_script_and_its_exit_status_reaches_the_shell():
    """The verify line runs it this way, and only this path proves the file
    is executable and its exit code survives the shell."""
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(SCRIPT.parent), "--list"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode in (0, 1, 2)


# --------------------------------------------------------------------------- #
# receipts: the same tree is not judged twice
# --------------------------------------------------------------------------- #
@pytest.fixture
def gate(repo, tmp_path, monkeypatch):
    """Drive ``main`` with a stand-in for pytest, and count what it ran.

    The gate's *selection* is tested above; what is under test here is
    whether it runs at all, so the run itself is replaced by a one-line
    process. That keeps these cases at one spawn each instead of a real
    pytest, and it makes "did it run?" a fact on disk rather than an
    inference from a duration.
    """
    tally = tmp_path / "runs.txt"
    state = {"exit": 0}
    body = f"open(r{str(tally)!r}, 'a').write('x'); print('1 passed')"

    def stub(files, *, basetemp=None, **_):
        return [sys.executable, "-c", f"{body}; raise SystemExit({state['exit']})"]

    monkeypatch.setattr(changed_tests, "build_command", stub)

    class Gate:
        receipts = tmp_path / "receipts"

        def __call__(self, *extra):
            return changed_tests.main(
                ["--repo", str(repo), "--base", "master",
                 "--receipts", str(self.receipts), *extra]
            )

        def runs(self):
            return len(tally.read_text()) if tally.exists() else 0

        def red(self):
            state["exit"] = 1

        def green(self):
            state["exit"] = 0

    return Gate()


def test_a_green_receipt_stops_the_second_run(repo, gate, capsys):
    """The measured waste, gone: same tree, same selection, no second run.

    s150 ran sixteen modules by hand in 578s and watched the round's gate run
    the same selection over the same tree again for 656s. This is that pair,
    in miniature.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")

    assert gate() == 0
    assert gate.runs() == 1

    assert gate() == 0
    assert gate.runs() == 1, "the second call ran the selection again"

    out = capsys.readouterr().out
    assert "not running" in out
    assert "1 passed" in out, "it must say what it stood on, not just that it did"


def test_an_edit_is_a_different_tree_and_gets_its_own_run(repo, gate):
    """Uncommitted work is inside the key, which is the whole point.

    A key that was ``HEAD^{tree}`` would answer for the commit and hand its
    verdict to every edit made on top of it -- silently, and green.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    _write(repo, "src/pkg/mesh.py", "x = 3\n")
    assert gate() == 0
    assert gate.runs() == 2


def test_a_red_receipt_is_not_reused(repo, gate):
    """A red verdict is recorded, and re-running is how it gets fixed.

    Recorded because a verdict that lives only in a terminal is one process
    death away from a re-measurement (``claunch-p5n``). Not reused because a
    fix loop needs the run -- and the moment the fix is typed the tree, and
    so the key, is different anyway.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    gate.red()
    assert gate() == 1
    assert gate() == 1
    assert gate.runs() == 2

    tree = changed_tests.worktree_tree(repo)
    files = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))
    path = changed_tests.receipt_path(repo, tree, files, gate.receipts)
    assert json.loads(path.read_text(encoding="utf-8"))["exit_code"] == 1


def test_a_corrupt_targeted_receipt_warns_instead_of_disappearing(repo, gate, capsys):
    """The changed_tests echo of the sweep defect.

    ``sweep``'s ``_newest_green`` used to swallow an unparseable receipt
    without a word, and this exact-path read did the same: a green verdict
    filed and then unreadable re-measured what had already been measured,
    with no way to see why. Now the read names the file, and the selection
    still runs (a receipt is evidence, not a promise).
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    assert gate.runs() == 1

    tree = changed_tests.worktree_tree(repo)
    files = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))
    changed_tests.receipt_path(repo, tree, files, gate.receipts).write_text(
        "{trunc", encoding="utf-8"
    )

    assert gate() == 0
    assert gate.runs() == 2, "the unreadable receipt must not be reused"
    err = capsys.readouterr().err
    assert "cannot be read" in err
    assert "tree" in err and "receipt" in err


def test_a_narrower_selection_does_not_answer_for_a_wider_one(repo, gate):
    """Same tree, fewer modules, is a different verdict (``claunch-p5n``).

    Forged by hand rather than produced, because producing it would mean
    finding two changes with the same tree and different selections -- which
    cannot happen, and that impossibility is exactly what makes a key without
    the selection in it look safe.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    tree = changed_tests.worktree_tree(repo)
    files = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))

    assert changed_tests.find_receipt(repo, tree, files, gate.receipts) is not None
    wider = sorted(files + ["tests/test_unrelated.py"])
    assert changed_tests.find_receipt(repo, tree, wider, gate.receipts) is None


# --------------------------------------------------------------------------- #
# the reuse key: tree, base, selection and environment, each on its own
# --------------------------------------------------------------------------- #
def _receipt_of(repo, gate):
    tree = changed_tests.worktree_tree(repo)
    files = _select(repo)
    path = changed_tests.receipt_path(repo, tree, files, gate.receipts)
    return json.loads(path.read_text(encoding="utf-8")), path


def test_a_receipt_records_what_the_file_name_does_not_say(repo, gate):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0

    receipt, _ = _receipt_of(repo, gate)
    reuse = receipt["reuse"]
    assert reuse["tree"] == changed_tests.worktree_tree(repo)
    assert reuse["base_commit"] == _git(repo, "merge-base", "master", "HEAD").strip()
    assert reuse["selection"] == changed_tests.selection_key(_select(repo))
    assert reuse["environment"] == FAKE_ENVIRONMENT
    assert len(reuse["key"]) == 12


def test_a_receipt_says_where_it_was_measured(repo, gate, monkeypatch):
    """(c), claunch-sav1d: the train receipt answered "which checkout"
    (``repo``) but not "which directory the tool stood in", "which basetemp"
    or "who named it" -- so a red measurement had to be re-run by hand to be
    understood, and the environment that produced it could not be compared
    with the base run's."""
    monkeypatch.setenv(changed_tests.BASETEMP_SESSION_ENV, "train-abc123")
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0

    receipt, _ = _receipt_of(repo, gate)
    assert receipt["cwd"] == os.getcwd()
    assert receipt["session"] == "train-abc123"
    # ``basetemp`` is read back off the command line (``command_basetemp``), and
    # this fixture's stub builds an argv without ``--basetemp``; the train's
    # name in the real command is pinned below, in
    # ``test_a_train_names_the_basetemp_in_the_command``.


def test_map_one_is_the_modules_map_one_rules_labels(repo):
    """The selection and the receipt's ``selection_rules`` read one mapping
    (claunch-va4j5), so a module the receipt explains is a module the gate
    ran, and each rule that reached it is named in the docstring's numbering.
    """
    _write(repo, "tests/test_reads_mesh.py", "from pkg import mesh\n")
    _write(repo, "tests/test_names_mesh.py", 'PIN = "mesh.py"\n')
    _write(repo, "src/claude_launcher/workflows/flow-x.yaml", "name: flow-x\n")
    guard = changed_tests.EXPLICIT_GUARDS[0][1][0]
    _write(repo, guard, "x = 1\n")
    for rel in ["src/pkg/mesh.py", "tests/test_mesh.py", "tests/test_gone.py",
                "src/claude_launcher/workflows/flow-x.yaml"]:
        rules = changed_tests.map_one_rules(repo, rel)
        assert changed_tests.map_one(repo, rel) == sorted(rules)
    assert changed_tests.map_one_rules(repo, "src/pkg/mesh.py") == {
        "tests/test_mesh.py": {"2"},
        "tests/test_reads_mesh.py": {"2b"},
        "tests/test_names_mesh.py": {"2c/3a"},
    }
    assert changed_tests.map_one_rules(repo, "tests/test_mesh.py") == {
        "tests/test_mesh.py": {"1"}}
    assert changed_tests.map_one_rules(repo, "tests/test_gone.py") == {}
    guards = changed_tests.map_one_rules(repo, "src/claude_launcher/workflows/flow-x.yaml")
    assert "3b" in guards[guard]


def test_selection_rules_is_the_union_over_paths_plus_includes(repo):
    _write(repo, "tests/test_names_mesh.py", 'PIN = "mesh.py"\n')
    rules = changed_tests.selection_rules(
        repo, ["src/pkg/mesh.py", "tests/test_names_mesh.py"],
        included=["tests/test_unrelated.py", "tests/test_mesh.py"],
    )
    assert rules == {
        "tests/test_mesh.py": ["2"],          # reached, so not "include"
        "tests/test_names_mesh.py": ["1", "2c/3a"],
        "tests/test_unrelated.py": ["include"],
    }
    assert sorted(rules) == sorted(set(changed_tests.select(
        repo, ["src/pkg/mesh.py", "tests/test_names_mesh.py"])) | {"tests/test_unrelated.py"})


def test_the_receipt_says_which_paths_and_rules_selected_each_module(repo, gate):
    """claunch-va4j5: without these a reader of the receipt cannot tell why a
    module ran. ``module_seconds`` is None here because the stand-in writes no
    junit report: unknown, not zero."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    receipt, _ = _receipt_of(repo, gate)
    assert receipt["changed_paths"] == ["src/pkg/mesh.py"]
    assert receipt["selection_rules"] == {"tests/test_mesh.py": ["2"]}
    assert sorted(receipt["selection_rules"]) == receipt["selection"]
    assert receipt["module_seconds"] is None


def test_the_new_fields_do_not_move_the_receipt_key_or_its_reuse(
    repo, gate, capsys, monkeypatch
):
    """The three fields describe a run; they are not part of what makes two
    runs the same. A receipt filed before them (fields absent) and one with
    them both answer ``--check`` and the next run, and merge_ready's lookup."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    receipt, path = _receipt_of(repo, gate)
    assert set(receipt["reuse"]) == {"tree", "base_commit", "selection", "environment", "key"}
    assert gate("--check") == 0
    assert gate() == 0 and gate.runs() == 1

    for field in ("changed_paths", "selection_rules", "module_seconds"):
        del receipt[field]
    path.write_text(json.dumps(receipt), encoding="utf-8")
    assert gate("--check") == 0
    assert gate() == 0 and gate.runs() == 1, "an older receipt is still reused"

    spec = importlib.util.spec_from_file_location(
        "merge_ready_for_va4j5",
        Path(__file__).resolve().parents[1] / "src" / "claude_launcher" / "gates" / "merge_ready.py")
    merge_ready = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(merge_ready)
    tree = changed_tests.worktree_tree(repo)
    # merge_ready looks in the default directory; this gate filed elsewhere.
    monkeypatch.setattr(changed_tests, "receipts_dir", lambda r, override=None: path.parent)
    for body in (receipt, {**receipt, "changed_paths": ["x"], "selection_rules": {},
                           "module_seconds": {"tests/test_mesh.py": 1.0}}):
        path.write_text(json.dumps(body), encoding="utf-8")
        found = merge_ready._candidate_receipt(
            changed_tests, repo, tree, set(receipt["selection"]))
        assert found == path


@pytest.mark.parametrize("element", ["base_commit", "environment"])
def test_a_green_receipt_is_not_reused_once_one_key_element_moves(
    repo, gate, monkeypatch, capsys, element
):
    """The element changes, the tree and the selection do not: the run happens.

    These two are the ones the file name cannot show. Reusing across them
    hands a verdict measured against another base, or under another
    interpreter and package set, to a run that never saw either.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    assert gate() == 0
    assert gate.runs() == 1, "control: with nothing moved the receipt answers"

    if element == "base_commit":
        monkeypatch.setattr(changed_tests, "merge_base", lambda repo, base: "f" * 40)
    else:
        monkeypatch.setattr(
            changed_tests, "environment_identity",
            lambda repo: {**FAKE_ENVIRONMENT, "packages": "bbbbbbbbbbbb"},
        )
    capsys.readouterr()
    assert gate() == 0
    assert gate.runs() == 2, f"a receipt measured under another {element} was reused"
    out = capsys.readouterr().out
    assert "not reusing" in out and f"{element} differs" in out

    receipt, _ = _receipt_of(repo, gate)
    assert receipt["reuse"][element] is not None, "the new run files its own key"


def test_an_unmeasurable_environment_is_never_equal(repo, gate, monkeypatch):
    """"Unknown" is not "the same": no probe answer means a run, every time."""
    monkeypatch.setattr(changed_tests, "environment_identity", lambda repo: None)
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    assert gate() == 0
    assert gate.runs() == 2


def test_the_tree_and_the_selection_still_key_a_run(repo, gate):
    """The two elements the file name carries, through the same door."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    assert gate("--deselect", "tests/test_mesh.py::test_one") == 0
    assert gate.runs() == 2, "a deselection is another verdict"
    _write(repo, "tests/test_extra.py", "def test_x():\n    pass\n")
    assert gate() == 0
    assert gate.runs() == 3, "an edit is another tree"


# --------------------------------------------------------------------------- #
# when the key is measured: the window can make the run wait (claunch-1cn7l)
# --------------------------------------------------------------------------- #
def _fake_grant(monkeypatch, during, verdict=None, source="disabled"):
    """Stand in for the window: run ``during`` where the wait would be.

    ``source`` is what the stand-in grant reports, and its default is the
    ``CLAUNCH_WINDOW=off`` grant (``"disabled"``) so the tests run in this
    process and a case can count them. Since claunch-tp3ih.1 defer is on by
    default, a ``"daemon"`` grant would start a runner instead; the cases that
    need that say so and stub ``run_deferrable`` themselves.
    """

    class Grant:
        # What test_window.WindowGrant reports: the gate asks for a deferrable
        # grant only from the daemon (changed_tests.py:5867).
        advisory_n = 1

        def child_env(self, base=None):
            return dict(os.environ)

        def receipt(self):
            return {"class": "targeted", "workers": 1, "advisory_n": 1}

        def release(self):
            pass

        def verdict(self):
            return verdict

    Grant.source = source

    calls = {"n": 0}

    def acquire(*args, **kwargs):
        calls["n"] += 1
        during()
        return Grant()

    monkeypatch.setattr(changed_tests.test_window, "acquire", acquire)
    return calls


def test_the_receipt_names_the_tree_the_run_read(repo, gate, monkeypatch, capsys):
    """A commit that lands while the run waits for a window.

    ``worktree_tree`` was measured before the window was taken, and the wait
    can run to the window's cap (1800s). A receipt filed under the pre-wait
    tree then reports green for content pytest never read: ``--check`` on
    that tree answers "green", and nobody ran it (claunch-1cn7l). The key is
    what the run is about to read, so it is re-measured after the wait.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    before = changed_tests.worktree_tree(repo)

    def commit_while_waiting():
        _write(repo, "src/pkg/mesh.py", "x = 3\n")
        _git(repo, "commit", "-qam", "a commit made while queueing for a window")

    calls = _fake_grant(monkeypatch, commit_while_waiting)
    assert gate() == 0
    assert calls["n"] == 1, "the wait has to happen for this case to exist"

    after = changed_tests.worktree_tree(repo)
    assert after != before, "control: the wait really did move the tree"
    files = _select(repo)
    filed = changed_tests.receipt_path(repo, after, files, gate.receipts)
    stale = changed_tests.receipt_path(repo, before, files, gate.receipts)
    assert filed.is_file(), "the receipt was filed under the tree the run never read"
    assert not stale.exists(), "a receipt claims the pre-wait tree is green"
    receipt = json.loads(filed.read_text(encoding="utf-8"))
    assert receipt["tree"] == after
    assert receipt["reuse"]["tree"] == after, "the key names the tree it measured"
    assert "moved" in capsys.readouterr().err

    # The receipt this run just wrote is one the next run can stand on: a key
    # that could not be reused would be a different way of claiming nothing.
    calls["n"] = 0
    assert gate() == 0
    assert gate.runs() == 1, "the receipt filed after the wait was not reused"


def test_a_tree_that_cannot_be_measured_after_the_wait_files_no_receipt(
    repo, gate, monkeypatch, capsys
):
    """No second answer is not the first answer: a run that cannot say what it
    read leaves no receipt, rather than filing the pre-wait tree it was
    already wrong about."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    healthy = changed_tests.worktree_tree
    _fake_grant(monkeypatch, lambda: None)
    calls = {"n": 0}

    def once_then_fail(repo_path):
        calls["n"] += 1
        if calls["n"] > 1:
            raise OSError("git went away")
        return healthy(repo_path)

    monkeypatch.setattr(changed_tests, "worktree_tree", once_then_fail)
    receipts = gate.receipts
    assert gate() == 0
    assert calls["n"] == 2, "it measured before the wait and again after"
    assert not (receipts.is_dir() and list(receipts.rglob("*.json"))), (
        "a receipt was filed for a tree this run could not name"
    )


def test_a_test_module_added_while_waiting_is_in_the_selection(
    repo, gate, monkeypatch, capsys
):
    """The tree the wait moved is re-read; so is the selection it was read from.

    Re-measuring the tree after the window (claunch-1cn7l) says *which* tree
    the run reads, and nothing about *what in it* runs: the module list was
    derived before the window, so a test module committed during the wait is
    absent from the run and from the receipt that stands for it. A reader of
    that receipt cannot tell this from a round that simply had nothing more
    to run (claunch-s8o59).
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")

    def add_a_module_while_waiting():
        _write(repo, "tests/test_late.py", "def test_late():\n    pass\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "a test module that lands while queueing")

    _fake_grant(monkeypatch, add_a_module_while_waiting)
    assert gate() == 0
    assert gate.runs() == 1, "control: the selection ran once"

    receipt, path = _receipt_of(repo, gate)
    assert path.is_file()
    assert "tests/test_late.py" in receipt["selection"], (
        "the module committed during the wait is not in the run's selection"
    )
    assert "tests/test_mesh.py" in receipt["selection"]
    # The receipt explains the change the run read, not the pre-wait one
    # (claunch-va4j5).
    assert "tests/test_late.py" in receipt["changed_paths"]
    assert receipt["selection_rules"]["tests/test_late.py"] == ["1"]
    assert sorted(receipt["selection_rules"]) == receipt["selection"]
    assert receipt["selection"] == _select(repo), (
        "the receipt's selection is not what this tree derives"
    )

    err = capsys.readouterr().err
    assert "selection moved" in err
    assert "tests/test_late.py" in err, "the note does not say which module moved"


def test_an_unmoved_tree_does_not_derive_the_selection_twice(
    repo, gate, monkeypatch
):
    """The re-derivation is gated on the tree having moved.

    The selection is a function of the change and the checkout, so an
    unchanged tree has an unchanged selection. Deriving it again would buy
    nothing and would spend git spawns on every run; the gate keeps the
    measurement count where a reader expects it.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    derived = {"n": 0}
    real = changed_tests.changed_paths

    def counted(repo_path, base):
        derived["n"] += 1
        return real(repo_path, base)

    monkeypatch.setattr(changed_tests, "changed_paths", counted)
    _fake_grant(monkeypatch, lambda: None)
    assert gate() == 0
    assert derived["n"] == 1, "the selection was derived a second time for an unmoved tree"


@pytest.mark.parametrize(
    "moved",
    ["tree", "base_commit", "selection", "environment"],
)
def test_reuse_mismatch_names_each_element_on_its_own(moved):
    """Four elements, one flipped at a time, and the refusal names that one."""
    base = changed_tests.reuse_key(
        "a" * 40, "b" * 40, ["tests/test_a.py"], (), FAKE_ENVIRONMENT
    )
    receipt = {"reuse": base}
    assert changed_tests.reuse_mismatch(receipt, dict(base)) is None

    now = dict(base)
    now[moved] = (
        {**FAKE_ENVIRONMENT, "python": "3.13.1"} if moved == "environment"
        else "c" * 40 if moved != "selection"
        else changed_tests.selection_key(["tests/test_a.py", "tests/test_b.py"])
    )
    why = changed_tests.reuse_mismatch(receipt, now)
    assert why is not None and why.startswith(f"{moved} differs")


def test_a_missing_element_on_either_side_is_a_mismatch():
    key = changed_tests.reuse_key("a" * 40, "b" * 40, ["t.py"], (), FAKE_ENVIRONMENT)
    gone = {**key, "base_commit": None}
    assert "not known" in changed_tests.reuse_mismatch({"reuse": key}, gone)
    assert "not known" in changed_tests.reuse_mismatch({"reuse": gone}, key)


def test_a_receipt_from_before_the_key_is_run_again_but_still_readable(
    repo, gate, capsys
):
    """Receipts already filed carry no key. Skipping a run on one would be the
    stale reuse this exists to stop; refusing to read one would break the
    reviewer's ``--check`` for every round in flight. So: the run happens, the
    read-only door still answers and says what it answered on.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    receipt, path = _receipt_of(repo, gate)
    del receipt["reuse"]
    path.write_text(json.dumps(receipt), encoding="utf-8")

    capsys.readouterr()
    assert gate("--check") == 0
    out = capsys.readouterr().out
    assert "green receipt" in out and "before the reuse key existed" in out
    assert gate.runs() == 1

    assert gate() == 0
    assert gate.runs() == 2, "a keyless receipt must not stop the run"
    assert "reuse" in _receipt_of(repo, gate)[0], "the new receipt carries the key"


def test_check_abstains_when_a_green_receipt_is_for_another_environment(
    repo, gate, monkeypatch, capsys
):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    monkeypatch.setattr(
        changed_tests, "environment_identity",
        lambda repo: {**FAKE_ENVIRONMENT, "python": "3.12.0"},
    )
    capsys.readouterr()
    assert gate("--check") == changed_tests.CANNOT_TELL
    out = capsys.readouterr().out
    assert "does not answer for this run" in out and "environment differs" in out
    assert gate.runs() == 1, "--check never runs"


def test_the_environment_probe_names_interpreter_and_packages():
    """The probe text itself, under this interpreter (no ``uv`` needed)."""
    done = subprocess.run(
        [sys.executable, "-I", "-c", changed_tests._ENVIRONMENT_PROBE],
        capture_output=True, text=True,
    )
    assert done.returncode == 0, done.stderr
    identity = json.loads(done.stdout.strip().splitlines()[-1])
    assert identity["python"] == sys.version.split()[0]
    assert identity["platform"] == sys.platform
    assert identity["package_count"] > 0 and len(identity["packages"]) == 12


def test_the_probe_asks_the_interpreter_pytest_will_use(repo, monkeypatch):
    """Not ``sys.executable``: ``python tools/...`` from another venv would key
    the run by an environment pytest never sees (build_command runs
    ``uv run --no-sync``)."""
    seen = {}

    def fake(argv, **kwargs):
        seen["argv"], seen["cwd"] = argv, kwargs.get("cwd")
        return subprocess.CompletedProcess(argv, 0, stdout='{"python": "3.14.0"}\n', stderr="")

    monkeypatch.setattr(changed_tests.subprocess, "run", fake)
    assert _REAL_ENVIRONMENT_IDENTITY(repo) == {"python": "3.14.0"}
    assert seen["argv"][:5] == ["uv", "run", "--no-sync", "python", "-I"]
    assert seen["cwd"] == str(repo)


@pytest.mark.parametrize("stdout", ["", "not json\n", "[1, 2]\n"])
def test_a_probe_that_fails_or_answers_badly_is_no_identity(repo, monkeypatch, stdout):
    """A non-zero exit, or output that is not a JSON object, must not be read
    as an environment: the run then happens instead of reusing."""
    def fake(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, stdout='{"python": "3.14.0"}\n', stderr="boom")

    monkeypatch.setattr(changed_tests.subprocess, "run", fake)
    assert _REAL_ENVIRONMENT_IDENTITY(repo) is None, "exit 1 with a valid-looking body"

    def fake_ok(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(changed_tests.subprocess, "run", fake_ok)
    assert _REAL_ENVIRONMENT_IDENTITY(repo) is None


def test_environment_identity_is_none_when_the_probe_cannot_run(repo, monkeypatch):
    def refuse(*a, **k):
        raise OSError("no uv")

    monkeypatch.setattr(changed_tests.subprocess, "run", refuse)
    assert _REAL_ENVIRONMENT_IDENTITY(repo) is None


def test_a_targeted_receipt_is_invisible_to_the_sweep_gate(repo, gate):
    """The false green this filing scheme exists to make impossible.

    ``sweep.find_receipt_by_tree`` globs the receipt directory and accepts any
    green receipt matching the tree. A three-module run filed there would be
    read by ``sweep.py check`` as a verdict about the *whole suite* -- green,
    for a suite nobody ran. A non-recursive glob cannot see a subdirectory,
    so the two kinds are separated by the filing rather than by care.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    tree = changed_tests.worktree_tree(repo)

    assert changed_tests.receipts_dir(repo, gate.receipts).is_dir()
    assert changed_tests.sweep.find_receipt_by_tree(repo, tree, gate.receipts) is None


def test_check_abstains_when_no_receipt_answers(repo, gate, capsys):
    """The reviewer's door, closed: no verdict is not a pass, and not a run.

    A peer-review responder is a different session, past its own intake scan,
    so its confirming run is load nobody counted -- which is where two
    sessions have already come away with no verdict at all. Abstaining is the
    cheap answer; running is the expensive one.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate("--check") == changed_tests.CANNOT_TELL
    assert gate.runs() == 0
    captured = capsys.readouterr()
    assert "abstain" in captured.out
    # On stdout, with the selection it is abstaining about, and with its own
    # green twin ("green receipt for tree ..."), which was always there. Split
    # by outcome, a procedure reading stdout alone saw a healthy-looking
    # selection line and exit 2 with no reason attached (merger-r5).
    assert "abstain" not in captured.err


@pytest.mark.parametrize(
    "rel",
    [
        "src/pkg/cli_sessions.py",                 # 2c
        "tools/merge_ready.py",                    # 2c, no module path
        "src/claude_launcher/workflows/flow-x.yaml",  # 3a
        "src/pkg/__main__.py",                     # 2c skips a dunder
        "tests/test_mesh.py",                      # 1: the module, not its readers
    ],
)
def test_map_one_selects_the_naming_tests_named_by_finds_except_for_a_test_module(repo, rel):
    """Rules 2c and 3a are :func:`changed_tests.named_by`, and
    ``tools/related_surfaces.py`` lists its answer as tests "the gate runs".
    While that tool searched with :func:`changed_tests.mentioning` on its own
    it also searched where the gate does not, and marked four modules the
    gate never selected (``claunch-wt12o.1.2``). This pins the one relation
    both depend on: every path but a test module selects all of
    :func:`named_by`, and a test module selects itself alone."""
    _seed_on_base(
        repo,
        {
            "src/pkg/__main__.py": "x = 1\n",
            "src/claude_launcher/workflows/flow-x.yaml": "name: flow-x\n",
            "tests/test_names_all.py": (
                'PINS = ["cli_sessions.py", "tools/merge_ready.py", "flow-x", "test_mesh"]\n'
                'if __name__ == "__main__":\n    pass\n'
            ),
        },
    )
    named = set(changed_tests.named_by(repo, rel))
    picked = set(changed_tests.map_one(repo, rel))
    if rel == "tests/test_mesh.py":
        assert named == {"tests/test_names_all.py"}
        assert picked == {rel}
    elif rel == "src/pkg/__main__.py":
        assert named == set()
        assert "tests/test_names_all.py" not in picked
    else:
        assert named == {"tests/test_names_all.py"}
        assert named <= picked


def test_a_test_module_is_named_as_a_whole_word_and_the_selection_does_not_move(repo):
    """``test_mesh`` is a substring of ``test_mesh_v2``, and on ``8b57829c``'s
    change to ``tests/test_mesh.py`` 12 of the 15 modules listed as naming it
    only named a longer module (``claunch-6w2az``). A test module's name is
    now searched as a whole word. The gate's selection does not read that
    answer -- rule 1 runs the module alone -- and a source path is still
    searched by :func:`changed_tests.needle`, so neither selection moves."""
    _seed_on_base(
        repo,
        {
            "src/claude_launcher/workflows/flow-x.yaml": "name: flow-x\n",
            "tests/test_imports_it.py": "from test_mesh import helper\n",
            "tests/test_node_id.py": 'NODE = "tests/test_mesh.py::test_it"\n',
            "tests/test_longer_name.py": 'NODE = "tests/test_mesh_v2.py::test_it"\n',
            "tests/test_other_flow.py": 'load("flow-x-remote.yaml")\n',
        },
    )
    rel = "tests/test_mesh.py"
    assert set(changed_tests.named_by(repo, rel)) == {
        "tests/test_imports_it.py",
        "tests/test_node_id.py",
    }
    assert changed_tests.map_one(repo, rel) == [rel]
    assert changed_tests.select(repo, [rel]) == [rel]
    flow = "src/claude_launcher/workflows/flow-x.yaml"
    assert "tests/test_other_flow.py" in changed_tests.named_by(repo, flow)
    assert "tests/test_other_flow.py" in changed_tests.map_one(repo, flow)


def test_a_test_module_name_with_a_hangul_particle_attached_is_still_named(repo):
    """The whole-word search is ASCII: ``test_mesh를`` names ``test_mesh``
    (Hangul is not an ASCII word character, so the name ends before it), and
    ``test_mesh_v2를`` still does not (``claunch-nupin``)."""
    _seed_on_base(
        repo,
        {
            "tests/test_says_it.py": '"""test_mesh를 고치면 이 테스트도 본다."""\n',
            "tests/test_says_longer.py": '"""test_mesh_v2를 고치면 이 테스트도 본다."""\n',
        },
    )
    named = set(changed_tests.named_by(repo, "tests/test_mesh.py"))
    assert "tests/test_says_it.py" in named
    assert "tests/test_says_longer.py" not in named


def test_the_selection_only_grows_as_changed_paths_are_added(repo):
    """Adding a changed path can never remove a test module from the selection.

    This is not decoration -- a session used it to decide what NOT to run.
    Asked whether a wide ``--base master`` selection would contain a module it
    had found in its own narrower one, worker-deploy answered from the
    structure instead of spending 220 seconds measuring: the changed-path set
    of the wider base is a superset, and the selection only ever unions, so
    the answer follows. That reasoning is now load-bearing, so the property it
    rests on is pinned here.

    The property lives in :func:`changed_tests.map_one` being *pure* -- one
    path in, a set out, no accumulator. Keep it that way: if it were ever
    given the running set to add into, :func:`changed_tests.select` would read
    exactly as it does today, four lines that look like a union, and this
    guarantee would be gone with nothing at the call site to show it. That is
    what this case is watching, and it is why the assertion is about subsets
    rather than about any particular module (observed by worker-deploy,
    2026-08-27).
    """
    _seed_on_base(
        repo,
        {
            "src/pkg/facade.py": "from . import deep\n",
            "src/pkg/deep.py": "x = 1\n",
            "tests/test_deep.py": "x = 1\n",
            "tests/test_facade_user.py": "from pkg import facade\n",
        },
    )
    # Two of these select tests/test_mesh.py -- the module by rule 2, the test
    # itself by rule 1. The overlap is the point: a union and a symmetric
    # difference are the same function until some module arrives twice, so a
    # case built only from disjoint paths cannot tell them apart. (Measured:
    # without this pair, a symmetric-difference mutant passed here.)
    every = [
        "src/pkg/mesh.py",
        "tests/test_mesh.py",
        "src/pkg/deep.py",
        "tools/deploy_check.py",
        "tests/test_unrelated.py",
        "assets/logo.bin",
    ]
    assert "tests/test_mesh.py" in changed_tests.map_one(repo, "src/pkg/mesh.py")
    assert "tests/test_mesh.py" in changed_tests.map_one(repo, "tests/test_mesh.py")
    whole = set(changed_tests.select(repo, every))
    for i in range(len(every)):
        fewer = every[:i] + every[i + 1:]
        assert set(changed_tests.select(repo, fewer)) <= whole, (
            f"dropping {every[i]} grew the selection"
        )
    for rel in every:
        assert set(changed_tests.select(repo, [rel])) <= whole


def test_a_base_it_cannot_resolve_says_so_on_stdout(repo, capsys):
    """The other exit-2 path, and the same rule.

    Here stdout would otherwise be *empty* -- the run stops before there is a
    selection to print -- so a reader keeping only stdout gets exit 2 and not
    one word about why.
    """
    assert changed_tests.main(
        ["--repo", str(repo), "--base", "no-such-ref-zzz", "--list"]
    ) == changed_tests.CANNOT_TELL
    captured = capsys.readouterr()
    assert "cannot tell" in captured.out
    assert "cannot tell" not in captured.err


def test_check_reads_a_green_receipt_without_running(repo, gate, capsys):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    assert gate("--check") == 0
    assert gate.runs() == 1
    assert "green receipt" in capsys.readouterr().out


def test_no_reuse_runs_anyway(repo, gate):
    """An escape hatch, because a receipt is evidence and not a promise."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    assert gate("--no-reuse") == 0
    assert gate.runs() == 2


def test_a_second_run_keeps_the_first_receipt_beside_it(repo, gate, capsys):
    """The key names the tree and the selection, and neither names the run.

    So two runs over one tree write one path, and the second one used to erase
    the first -- ``started_at``, ``seconds``, ``window`` and ``basetemp``,
    which are the only account of how that verdict was obtained. A round in
    this repository reported the window of the run that had been overwritten
    (``claunch-23r7d.1.1.1``, s3205, 2026-10-27). The red-to-green rerun is
    the field shape: a red receipt is not reused, so the next run of the same
    tree lands on the same key.

    Both halves of the requirement are asserted here: the earlier receipt is
    still on disk, and ``--check`` answers with the newer one rather than
    abstaining.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    gate.red()
    assert gate() == 1
    first = json.loads(
        changed_tests.receipt_path(
            repo,
            changed_tests.worktree_tree(repo),
            changed_tests.select(repo, changed_tests.changed_paths(repo, "master")),
            gate.receipts,
        ).read_text(encoding="utf-8")
    )

    gate.green()
    assert gate() == 0
    assert gate.runs() == 2

    tree = changed_tests.worktree_tree(repo)
    files = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))
    key = changed_tests.receipt_path(repo, tree, files, gate.receipts)
    newest = json.loads(key.read_text(encoding="utf-8"))
    assert newest["exit_code"] == 0, "the key must hold the run that just finished"

    archived = sorted(
        p for p in key.parent.iterdir() if p != key and p.name.startswith(key.stem + "@")
    )
    assert len(archived) == 1, f"the first receipt was not kept: {list(key.parent.iterdir())}"
    kept = json.loads(archived[0].read_text(encoding="utf-8"))
    assert kept["started_at"] == first["started_at"]
    assert kept["exit_code"] == 1, "the earlier run's own verdict must survive"
    assert kept["basetemp"] == first["basetemp"]

    assert changed_tests.find_receipt(repo, tree, files, gate.receipts)["started_at"] == (
        newest["started_at"]
    )
    assert gate("--check") == 0, "the newest receipt is the one --check answers with"
    assert "kept the earlier receipt" in capsys.readouterr().out


def test_the_kept_receipt_is_named_for_the_run_it_records(repo, gate):
    """The stamp comes from the receipt being moved, not from the clock now.

    A name taken from ``now`` would file the archive under the run that
    displaced it, which is the same confusion in a different place: the file
    has to say which run it is when it is read later, out of order, by
    somebody who was not there.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    gate.red()
    assert gate() == 1
    tree = changed_tests.worktree_tree(repo)
    files = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))
    key = changed_tests.receipt_path(repo, tree, files, gate.receipts)
    first = json.loads(key.read_text(encoding="utf-8"))

    gate.green()
    assert gate() == 0

    stamp = changed_tests.datetime.fromisoformat(first["started_at"]).astimezone(
        changed_tests.timezone.utc
    ).strftime(changed_tests.RECEIPT_STAMP)
    assert (key.parent / f"{key.stem}@{stamp}.json").is_file()


def test_keeping_the_earlier_receipt_copies_it_instead_of_moving_it(repo, gate):
    """The key path has to hold a receipt while the next one is on its way.

    Keeping by moving took the earlier receipt off the key path, and the swap
    that puts the new one there comes after -- so a process killed between
    the two (SIGKILL, power loss) left the key empty and every check over
    that tree answered ``CANNOT_TELL`` until the next run wrote a receipt
    (``claunch-23r7d.1.1.1.1.2``). A copy leaves the key alone until the
    atomic rename replaces what is there.

    Asserted on the function rather than through a run, because that is where
    the difference is: a run that completes swaps the new receipt in either
    way, and then the two are indistinguishable from outside.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    tree = changed_tests.worktree_tree(repo)
    files = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))
    dest = changed_tests.receipt_path(repo, tree, files, gate.receipts)
    before = json.loads(dest.read_text(encoding="utf-8"))

    kept = changed_tests.keep_earlier_receipt(dest)
    assert kept is not None and kept.is_file(), "the earlier receipt must be kept"
    assert dest.is_file(), "and must still be at the key path, where a check looks"
    assert json.loads(dest.read_text(encoding="utf-8"))["started_at"] == before["started_at"]
    assert json.loads(kept.read_text(encoding="utf-8"))["started_at"] == before["started_at"]


def test_no_reuse_keeps_the_green_receipt_it_displaces(repo, gate):
    """The escape hatch is exempt from reuse, not from keeping the record."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    tree = changed_tests.worktree_tree(repo)
    files = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))
    key = changed_tests.receipt_path(repo, tree, files, gate.receipts)
    first = json.loads(key.read_text(encoding="utf-8"))

    assert gate("--no-reuse") == 0
    assert gate.runs() == 2
    kept = sorted(p for p in key.parent.iterdir() if p.name.startswith(key.stem + "@"))
    assert len(kept) == 1
    assert json.loads(kept[0].read_text(encoding="utf-8"))["started_at"] == first["started_at"]


def test_a_failed_receipt_write_leaves_the_earlier_receipt_in_place(repo, gate, monkeypatch, capsys):
    """Archiving before the write emptied the key when the write then failed.

    ``--check`` reads the key path and nothing else, so a run whose
    bookkeeping died after the archive answered ``CANNOT_TELL`` for that tree
    and selection -- where before the archive existed it answered with the
    earlier run. The account of a run is not worth a gate that cannot speak,
    so the receipt is written beside and swapped in: a failed write must leave
    the earlier receipt exactly where the check looks, and must not leave a
    partial file behind either.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    tree = changed_tests.worktree_tree(repo)
    files = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))
    key = changed_tests.receipt_path(repo, tree, files, gate.receipts)
    first = json.loads(key.read_text(encoding="utf-8"))

    real = Path.write_text

    def full_disk(self, *args, **kwargs):
        if self.name.endswith(".tmp"):
            raise OSError(28, "No space left on device")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", full_disk)

    assert gate("--no-reuse") == 0, "bookkeeping failure is not a run failure"
    assert gate.runs() == 2

    assert key.is_file(), "the earlier receipt must not leave the key path"
    still = json.loads(key.read_text(encoding="utf-8"))
    assert still["started_at"] == first["started_at"], "the key must still hold the earlier run"
    assert still["exit_code"] == 0
    assert not sorted(p for p in key.parent.iterdir() if p.name.startswith(key.stem + "@")), (
        "a write that failed displaced nothing"
    )
    assert not list(key.parent.glob("*.tmp")), "the half-written file must not be left behind"

    assert "could not write the receipt" in capsys.readouterr().err
    assert changed_tests.find_receipt(repo, tree, files, gate.receipts)["started_at"] == (
        first["started_at"]
    )


def _archived(key: Path) -> list:
    """The receipts kept beside ``key``, named ``<stem>@<stamp>.json``."""
    return sorted(p for p in key.parent.iterdir() if p.name.startswith(key.stem + "@"))


def test_a_half_written_receipt_beside_the_key_is_removed(repo, gate, monkeypatch, capsys):
    """A write that dies mid-way leaves a file behind, and the recovery deletes it.

    The case above raises before ``write_text`` opens anything, so "no ``.tmp``
    is left" holds there whether the cleanup runs or not -- a reviewer removed
    that branch and the test stayed green (``claunch-23r7d.1.1.1.1.1``).
    ``write_text`` opens the file before it writes the bytes, so a disk that
    fills up leaves a truncated one, and the run's own leftovers directory is
    the last place to leave a file nobody can tell from a receipt at a glance.

    What this pins is the deletion, not the exit status: the run still passes,
    and the earlier receipt is still where ``--check`` looks for it.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    tree = changed_tests.worktree_tree(repo)
    files = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))
    key = changed_tests.receipt_path(repo, tree, files, gate.receipts)
    first = json.loads(key.read_text(encoding="utf-8"))

    real = Path.write_text

    def half_written(self, data, *args, **kwargs):
        if self.name.endswith(".tmp"):
            real(self, data[: len(data) // 2], *args, **kwargs)
            raise OSError(28, "No space left on device")
        return real(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", half_written)

    assert gate("--no-reuse") == 0, "bookkeeping failure is not a run failure"
    assert gate.runs() == 2

    leftovers = sorted(key.parent.glob("*.tmp"))
    assert not leftovers, f"the half-written file must not be left behind: {leftovers}"
    assert _archived(key) == [], "the write failed before anything was archived"
    still = json.loads(key.read_text(encoding="utf-8"))
    assert still["started_at"] == first["started_at"], "the key must still hold the earlier run"
    assert "could not write the receipt" in capsys.readouterr().err


def test_a_failed_swap_leaves_the_earlier_receipt_where_the_check_looks(repo, gate, monkeypatch, capsys):
    """The rename over the key fails, and the key never went empty.

    Keeping the earlier receipt copies it, so at the moment the swap fails
    the receipt this run did not replace is still at the key path -- and the
    copy beside it records the same run. A reviewer removed this branch and
    the suite stayed green (``claunch-23r7d.1.1.1.1.1``); the shape it guards
    is the one ``claunch-23r7d.1.1.1.1.2`` made reachable, where keeping by
    moving emptied the key for as long as the swap took to fail.

    Only the rename whose source is a ``.tmp`` fails: the copy that keeps the
    earlier receipt moves something else, and a test that broke that too
    would fail at the wrong line.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    tree = changed_tests.worktree_tree(repo)
    files = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))
    key = changed_tests.receipt_path(repo, tree, files, gate.receipts)
    first = json.loads(key.read_text(encoding="utf-8"))
    assert _archived(key) == []

    real = os.replace

    def failing_swap(src, dst, *args, **kwargs):
        if str(src).endswith(".tmp"):
            raise OSError(28, "No space left on device")
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", failing_swap)

    assert gate("--no-reuse") == 0, "bookkeeping failure is not a run failure"
    assert gate.runs() == 2

    assert key.is_file(), "the run did not replace the receipt, so the earlier one must stand"
    still = json.loads(key.read_text(encoding="utf-8"))
    assert still["started_at"] == first["started_at"], "the key must still hold the earlier run"
    kept = _archived(key)
    assert len(kept) == 1, f"the copy records the same run: {kept}"
    assert json.loads(kept[0].read_text(encoding="utf-8"))["started_at"] == first["started_at"]
    assert changed_tests.find_receipt(repo, tree, files, gate.receipts)["started_at"] == (
        first["started_at"]
    ), "a check over this tree and selection must still get an answer"
    out = capsys.readouterr()
    assert "could not write the receipt" in out.err
    assert "kept the earlier receipt" in out.out


def test_a_kept_receipt_answers_when_the_key_path_is_gone(repo, gate, capsys):
    """The state a crash left behind: kept receipts on disk, nothing at the key.

    Keeping the earlier receipt is a copy now, so this tool cannot empty the
    key path itself. Runs that came before the copy could -- and a key path
    that is gone is not a tree that was never measured. The verdict is beside
    it, and ``--check`` answering ``CANNOT_TELL`` there is the same silence
    the round that introduced the receipt set out to end.

    The name is a stamp, so the file is not trusted by it: the receipt's own
    ``tree`` and ``selection`` decide, which is what keeps a kept receipt from
    answering for a selection it did not measure.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    tree = changed_tests.worktree_tree(repo)
    files = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))
    key = changed_tests.receipt_path(repo, tree, files, gate.receipts)
    first = json.loads(key.read_text(encoding="utf-8"))

    assert gate("--no-reuse") == 0
    assert gate.runs() == 2
    assert len(_archived(key)) == 1

    key.unlink()
    assert not key.exists()

    found = changed_tests.find_receipt(repo, tree, files, gate.receipts)
    assert found is not None, "the kept receipt answers for the tree it measured"
    assert found["started_at"] == first["started_at"]
    assert "kept receipt" in capsys.readouterr().out

    assert gate("--check") == 0, "the reviewer's door answers instead of abstaining"
    assert gate.runs() == 2, "and it answers without running the selection again"


def _kept_beside(key: Path, name: str, body: dict) -> Path:
    """Write ``body`` beside ``key`` as a kept receipt, under ``name``."""
    kept = key.parent / f"{key.stem}@{name}.json"
    kept.write_text(json.dumps(body), encoding="utf-8")
    return kept


def test_a_kept_receipt_for_another_selection_does_not_answer(repo, gate, capsys):
    """The name is a stamp; the body decides, and a foreign body is no answer.

    ``find_archived_receipt`` trusts nothing about the file name, and the
    only thing tying a kept receipt to this check is what it says about
    itself. A reviewer deleted that body check and the suite stayed green at
    146 passed (``claunch-23r7d.1.1.1.1.2.1``): a green receipt for the same
    tree and a *different* selection would then answer -- the false green
    ``selection_key`` exists to make impossible, a three-module verdict
    standing in for sixteen.

    Two halves, because they fail differently. Beside a legitimately kept
    receipt the foreign one must not win, even though it is newer; alone on
    disk it must yield no answer at all, and say nothing on stdout. A
    rejection is silence here by design: the only receipt the check can
    speak through is one it accepted.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    tree = changed_tests.worktree_tree(repo)
    files = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))
    key = changed_tests.receipt_path(repo, tree, files, gate.receipts)
    body = json.loads(key.read_text(encoding="utf-8"))

    kept = changed_tests.keep_earlier_receipt(key)
    assert kept is not None
    foreign = _kept_beside(
        key,
        "20991231T235959Z",
        dict(
            body,
            selection=sorted(files) + ["tests/test_unrelated.py"],
            started_at="2099-12-31T23:59:59+00:00",
        ),
    )
    key.unlink()

    found = changed_tests.find_receipt(repo, tree, files, gate.receipts)
    assert found is not None, "the receipt kept for this selection still answers"
    assert found["started_at"] == body["started_at"], (
        "the newer kept receipt measures modules this check did not select"
    )
    out = capsys.readouterr().out
    assert kept.name in out, "it has to say which file answered"
    assert foreign.name not in out, "a receipt for another selection must not answer"

    kept.unlink()
    assert changed_tests.find_receipt(repo, tree, files, gate.receipts) is None, (
        "with only a receipt for another selection kept, this tree is unswept"
    )
    out = capsys.readouterr().out
    assert "kept receipt" not in out
    assert foreign.is_file(), "rejected, and left on disk as the record of its run"


def test_a_kept_receipt_that_failed_does_not_answer(repo, gate, capsys):
    """A kept receipt that failed is not a verdict this check can use.

    ``receipt_passes`` is the same judge the exact path is held to. Remove
    that one condition and a red archived run answers as though it had
    passed (``claunch-23r7d.1.1.1.1.2.1``) -- the false green in its
    plainest form, since the receipt itself records that the selection
    failed.

    Built the same two ways as the selection case: beside a green kept
    receipt a newer red one must lose, and alone on disk it is no answer.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    tree = changed_tests.worktree_tree(repo)
    files = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))
    key = changed_tests.receipt_path(repo, tree, files, gate.receipts)
    body = json.loads(key.read_text(encoding="utf-8"))

    kept = changed_tests.keep_earlier_receipt(key)
    assert kept is not None
    red = _kept_beside(
        key,
        "20991231T235959Z",
        dict(
            body,
            exit_code=1,
            counts={"passed": 0, "failed": 1},
            new_failures=["tests/test_mesh.py::test_mesh"],
            preexisting=[],
            started_at="2099-12-31T23:59:59+00:00",
        ),
    )
    key.unlink()

    found = changed_tests.find_receipt(repo, tree, files, gate.receipts)
    assert found is not None, "the green kept receipt still answers"
    assert found["started_at"] == body["started_at"], (
        "the newer kept receipt records a failure for this very selection"
    )
    out = capsys.readouterr().out
    assert kept.name in out
    assert red.name not in out, "a red receipt must not read as green"

    kept.unlink()
    assert changed_tests.find_receipt(repo, tree, files, gate.receipts) is None, (
        "with only a red receipt kept, this tree has no passing verdict"
    )
    assert "kept receipt" not in capsys.readouterr().out
    assert red.is_file(), "rejected, and left on disk as the record of its run"


def test_an_untracked_file_is_in_the_tree_key(repo):
    """``changed_paths`` counts untracked files, so the key must too.

    A new test module is untracked by definition, and it is the file most
    likely to be the reason this round is being gated at all.
    """
    before = changed_tests.worktree_tree(repo)
    _write(repo, "tests/test_brand_new.py")
    assert changed_tests.worktree_tree(repo) != before


def _edit_git_cannot_see_by_stat(repo: Path, rel: str, text: str) -> None:
    """Edit ``rel`` so that git's stat cache says nothing happened.

    Three things have to line up, and every one of them happens by itself in
    the field. What is forged is only the *timing*, so that the case is a
    fact rather than a one-second window a test may or may not land inside:

    * same size -- ``x = 2`` for ``x = 3`` is the ordinary shape of a fix,
      and it is what makes size useless as a discriminator;
    * same mtime -- restored after the write, standing in for an edit that
      landed in the second the index last recorded the file in;
    * an index whose own mtime is that same instant -- an editor save
      followed by any git command produces exactly this.

    Git then compares size and whole-second mtime (``st_ino`` is 0 here and
    ``st_ctime`` is the creation time, so neither discriminates), finds both
    equal, and is entitled to skip reading the file. Its one guard is the
    racy-clean rule -- ``ce_mtime >= index_mtime`` forces a content re-read
    -- and the third bullet is what arms it. Everything sits 60 seconds in
    the past so that a copy stamped with ``now`` is unambiguously outside
    that window; the wall clock does not get a vote.

    ``add -A`` is here, and no ``git status``: the point is to make git
    *cache* this stat for the pre-edit content. ``status`` would be actively
    wrong -- it rewrites the index, smudging the racily-clean entry, and the
    case evaporates.

    Where git compares ctime or nanoseconds the edit is simply visible and
    the cases below pass on the direct path. They do not go flaky there;
    they go quiet.
    """
    _blind_edit(repo, rel, text, _blind_setup(repo, rel))


def _blind_setup(repo: Path, rel: str) -> int:
    """Park ``rel`` and the index at one instant in the past, and cache it.

    Split out from the edit because a case that wants the *gate* to be fooled
    has to be set up before the run it will reuse, not after: the stale
    answer is the tree of whatever content this cached, so the run being
    reused has to be a run of that same content. Do it in between and the
    stale answer accidentally differs from the receipt's key, the gate runs
    again for the wrong reason, and the case passes against broken code.
    Measured: that ordering passed 1 time in 1 against the unfixed tree.
    """
    path = repo / rel
    past = path.stat().st_mtime_ns - 60 * 10**9
    os.utime(path, ns=(past, past))
    _git(repo, "add", "-A")
    index = Path(_git(repo, "rev-parse", "--absolute-git-dir").strip()) / "index"
    os.utime(index, ns=(past, past))
    return past


def _blind_edit(repo: Path, rel: str, text: str, past: int) -> None:
    """The edit itself: same size, and the parked mtime put straight back."""
    path = repo / rel
    size = path.stat().st_size
    path.write_text(text, encoding="utf-8")
    assert path.stat().st_size == size, "the case needs the size to stay put"
    os.utime(path, ns=(past, past))


def test_an_edit_the_stat_cache_cannot_see_is_still_in_the_key(repo):
    """The key names content, not what the index remembers about content.

    ``worktree_tree`` copies the real index to keep its stat cache, and a
    stat cache is a licence to answer from ``lstat`` alone. Copied without
    its mtime, that licence has no expiry: git reads the cached blob and
    ``write-tree`` returns the tree the edit was made *on top of* -- which
    is ``HEAD^{tree}``, the one value the docstring says this function must
    never be. Measured that way 23 times in 24
    (``claunch-gate-receipt-key-mismatch-t6zp``).

    Pinned against a tree built from an *empty* index rather than only
    against ``HEAD^{tree}``: "not the stale answer" would also be satisfied
    by a different wrong answer.
    """
    head = _git(repo, "rev-parse", "HEAD^{tree}").strip()
    _edit_git_cannot_see_by_stat(repo, "src/pkg/mesh.py", "x = 2\n")

    truth = _tree_from_empty_index(repo)
    assert truth != head, "the fixture no longer models an edit at all"
    assert changed_tests.worktree_tree(repo) == truth


def test_an_edit_the_stat_cache_cannot_see_does_not_reuse_the_green(repo, gate):
    """The consequence, stated where it bites: a green for a run nobody made.

    The tree key is the whole of the receipt's identity. If an edit can slip
    out of the key, the previous content's green receipt answers for content
    that was never run -- silently, and the gate reports 0. That is the
    false green the receipt scheme exists to make impossible, and it is
    worse than the failing lookup that led here: a mismatched key costs a
    second run, this costs the run itself.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    past = _blind_setup(repo, "src/pkg/mesh.py")

    assert gate() == 0
    assert gate.runs() == 1

    _blind_edit(repo, "src/pkg/mesh.py", "x = 3\n", past)

    assert gate() == 0
    assert gate.runs() == 2, "the previous content's receipt answered for this one"
def test_a_same_second_same_size_rewrite_still_changes_the_tree(repo):
    """The stat cache must never answer for content (claunch-vuta).

    A rewrite inside the cached stat's second, at the same size, leaves
    mtime-second and size matching the index exactly, and git calls the
    file clean without reading it -- the scratch tree then carries the
    PRE-edit blob, and a green verdict answers for the edit that
    replaced it. The mtimes are pinned with os.utime so the race does
    not have to happen for the hole to be tested.

    **The 1.1 s wait that used to sit here is gone, and the premise it was
    said to buy is not asserted (claunch-j27nu, 30 runs at 6ea9a687b).** The
    premise -- ``git status`` calling this tree clean -- held 28/30 with the
    wait and 29/30 without it, so the wait was not what bought it; aligning
    the setup to a second boundary made it worse (15/30), and aligning plus
    touching the file to set its ctime reached 21/30. What remains is
    unexplained (원인 미상): the guess is git re-reading everything when the
    index's mtime is set into the future (the line below), and that is a
    guess, not a measurement. Asserting the premise would fail 1 run in 30,
    so the docstring records it instead -- and the assertion below never
    leaned on it: ``worktree_tree`` hashes the worktree through an EMPTY
    scratch index, so the stat cache is not consulted at all.
    """
    target = repo / "src/pkg/mesh.py"
    _git(repo, "add", "-A")          # cache the committed content's stat
    cached = os.stat(target)
    target.write_text("x = 9\n")     # same size, different content
    os.utime(target, ns=(cached.st_atime_ns, cached.st_mtime_ns))
    index = repo / ".git" / "index"
    later = time.time() + 5          # and the index reads as newer than
    os.utime(index, (later, later))  # the entry, so nothing is racy

    tree = changed_tests.worktree_tree(repo)
    assert tree != _git(repo, "rev-parse", "HEAD^{tree}").strip()


def test_a_restore_that_preserves_mtime_still_changes_the_tree(repo):
    """The same hole, reached without touching a single timestamp by hand.

    git protects the ordinary same-second rewrite itself: writing the
    index smudges a racily-clean entry's cached size to 0, so it is
    re-read forever after. Preserving the scratch copy's mtime keeps that
    guard armed and is worth doing -- but the guard only fires while the
    entry is racy, and any restore that carries the old mtime (cp -p,
    tar -x, rsync -t, unzip -- here shutil.copystat) puts stale content
    behind a non-racy entry. Nothing below fabricates a state git would
    not write: add, commit, status, diff, and a file copy.

    **The 1.1 s wait is gone** (claunch-j27nu): with it the ``git status``
    below answered clean 10 times out of 10, and without it 10 of 10 as
    well, so the wait bought nothing here. The clean answer is not asserted:
    measured at 6ea9a687b, the same-second state is one git calls clean in
    29 runs out of 30 (the miss is unexplained -- 원인 미상), and what this
    test claims does not depend on it, because ``worktree_tree`` hashes the
    worktree through an empty scratch index rather than trusting any stat.
    """
    target = repo / "src/pkg/mesh.py"
    head_tree = _git(repo, "rev-parse", "HEAD^{tree}").strip()
    backup = repo.parent / "mesh.py.backup"
    shutil.copy2(target, backup)     # any mtime-preserving tool

    _git(repo, "status", "--porcelain")   # rehashes the entry and rewrites
    _git(repo, "diff", "--name-only", "HEAD")   # the index, so a stale stat
                                                # is what is left to trust
    target.write_text("x = 9\n")     # same size, different content,
    shutil.copystat(backup, target)  # restored under the old mtime

    tree = changed_tests.worktree_tree(repo)
    assert tree != head_tree, (
        "git status calls this tree clean; the gate must not"
    )


def test_the_scratch_index_leaves_the_real_one_alone(repo):
    """Keying the tree must not stage the worker's files under them."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    changed_tests.worktree_tree(repo)
    assert _git(repo, "diff", "--cached", "--name-only").strip() == ""


def test_a_repository_that_cannot_be_hashed_still_runs(repo, gate, monkeypatch):
    """Receipts are an optimisation; losing them must not lose the gate.

    The failure mode being refused is a gate that answers "cannot tell"
    because its bookkeeping broke -- which would be a worse gate than the one
    that had no bookkeeping at all.
    """
    def boom(_repo):
        raise LookupError("no git here")

    monkeypatch.setattr(changed_tests, "worktree_tree", boom)
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    assert gate.runs() == 1
    assert gate() == 0
    assert gate.runs() == 2


# ------------------------------------------------- reported, never silent (a9t)
#
# ``unmapped`` used to skip every ``.py`` on the grounds that rules 1 and 2
# owned python. Rule 2 is a naming convention that holds for 48 of this
# repository's 102 source modules, so where it was absent the path was
# selected by nothing *and* reported by nothing. These pin the half that was
# missing: a path either names test modules, or it is named.


def test_a_source_module_no_rule_can_map_is_reported_too(repo, capsys):
    """The gap ``claunch-uf7m`` landed a red batch through.

    ``src/pkg/lonely.py`` has no same-named test, nothing imports it and
    nothing names it -- so the selection is empty, which the gate is allowed
    to call a pass. What it is not allowed to do is stay quiet about which
    path it could not place.
    """
    _write(repo, "src/pkg/lonely.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit a module nothing guards")

    assert changed_tests.main(["--repo", str(repo), "--list"]) == 0
    out = capsys.readouterr().out
    assert "src/pkg/lonely.py" in out
    assert "not that they are fine" in out


def test_a_source_module_something_does_guard_is_not_reported(repo, capsys):
    """The other direction, or the report is noise and stops being read."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit a module with a twin")

    assert changed_tests.main(["--repo", str(repo), "--list"]) == 0
    out = capsys.readouterr().out
    assert "tests/test_mesh.py" in out
    assert "map to no test module" not in out


def test_a_tools_script_nothing_guards_is_reported(repo, capsys):
    """``tools/*.py`` has no importable module name, so rule 2b is silent for
    it by construction and 2c is all it has. That makes it the likeliest
    shape to go unplaced, not the least."""
    _write(repo, "tools/orphan_tool.py", "x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add a tools script nothing guards")

    assert changed_tests.main(["--repo", str(repo), "--list"]) == 0
    assert "tools/orphan_tool.py" in capsys.readouterr().out


def test_a_deleted_test_module_is_not_reported_as_unplaced(repo, capsys):
    """Rule 1 answered for it; the file is simply gone. "Grep for what guards
    it" is not advice about a file the round deleted on purpose."""
    (repo / "tests" / "test_mesh.py").unlink()
    _git(repo, "commit", "-qam", "drop the test")

    assert changed_tests.main(["--repo", str(repo), "--list"]) == 0
    assert "map to no test module" not in capsys.readouterr().out


def test_the_report_says_which_relations_it_searched_for(repo, capsys):
    """"Nothing maps to it" is not a size until you know what was swept for.

    A path no *import* reaches is a different statement from one no test
    *names*, and the fix differs. Required of the landing request as of this
    round (``claunch-uf7m``, raised by s181).
    """
    _write(repo, "src/pkg/lonely.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit a module nothing guards")

    assert changed_tests.main(["--repo", str(repo), "--list"]) == 0
    out = capsys.readouterr().out
    assert "searched:" in out
    assert "same-named test (tests/test_lonely.py)" in out
    assert "direct import by a test" in out


# ------------------------------------------- a healthy-looking selection (a9t)
#
# Every device above asks whether the selection came back EMPTY. The failure
# that actually landed a red batch is the other one: nine modules selected,
# and the module that guards the changed behaviour is not among them because
# it reaches the file one import hop away. ``reached_indirectly`` names those
# without running them.


def _named_as_missed(out: str) -> list:
    """The ``<test> <- <changed path> via <module>`` lines, and only those.

    The note is printed before the selection, so "everything after the header"
    also swallows the selected modules -- which would make a test of "this one
    is NOT in the note" pass on a note that never mentioned it and fail on one
    that did not either.
    """
    return [line for line in out.splitlines() if "<-" in line and " via " in line]


def _facade(repo: Path, extra: dict = None) -> None:
    """``deep`` <- ``facade`` <- a test. The shape of ``cli_sessions``.

    ``tests/test_deep.py`` exists so the selection is *not* empty when
    ``deep.py`` changes -- which is the whole point: this failure hides
    behind a selection that looks like it worked.
    """
    files = {
        "src/pkg/deep.py": "x = 1\n",
        "src/pkg/facade.py": "from . import deep\n",
        "tests/test_deep.py": "x = 1\n",
        "tests/test_facade_user.py": "from pkg import facade\n",
    }
    files.update(extra or {})
    _seed_on_base(repo, files)
    _write(repo, "src/pkg/deep.py", "x = 2\n")
    _git(repo, "commit", "-qam", "change the module behind the facade")


def _forget_src_importers() -> None:
    """A new gate run (or a runner), which has parsed nothing yet."""
    changed_tests._SRC_IMPORTERS.clear()


def _src_cache(repo):
    return changed_tests._import_cache_path(repo, changed_tests.SRC_IMPORT_CACHE_NAME)


def _parse_counter(monkeypatch):
    real = changed_tests._imported_names_from_text
    fingerprint = changed_tests._parser_fingerprint()   # of the real parser
    monkeypatch.setattr(changed_tests, "_parser_fingerprint", lambda: fingerprint)
    parsed: list = []

    def spy(text, pkg=""):
        parsed.append(text)
        return real(text, pkg)

    monkeypatch.setattr(changed_tests, "_imported_names_from_text", spy)
    return parsed


def test_the_src_import_map_outlives_the_process_that_parsed_it(repo, monkeypatch):
    """claunch-tp3ih.1: a deferred run's runner starts a second process that
    parsed all of ``src`` again (6.01 s of 7.5-8.3 s of preparation). The
    second read answers from the file under ``.git/claunch`` and parses
    nothing, and it gives the same map."""
    _facade(repo)
    _forget_src_importers()
    first = changed_tests.src_importers(repo)
    assert _src_cache(repo).is_file(), "no cache written beside the index"
    _forget_src_importers()
    parsed = _parse_counter(monkeypatch)
    assert changed_tests.src_importers(repo) == first
    assert parsed == [], "parsed a module the cache already had"


def test_an_edited_src_file_is_the_only_one_parsed_again_and_is_never_stale(repo, monkeypatch):
    """The stale case the cache must not have: a file rewritten to the same
    size, with the mtime put back (what checkout or rsync can do), still
    changes the map, because the entry is trusted by content."""
    _facade(repo)
    _forget_src_importers()
    before = changed_tests.src_importers(repo)
    assert "pkg.deep" in before and "pkg.facade" in before["pkg.deep"]

    target = repo / "src" / "pkg" / "facade.py"
    stat = target.stat()
    # Bytes, not text: ``write_text`` turns LF into CRLF on Windows,
    # which changes the size and the content the parser is handed.
    text = target.read_bytes().decode("utf-8")
    swapped = text.replace("deep", "mesh")            # same length, other import
    assert len(swapped) == len(text) and swapped != text
    target.write_bytes(swapped.encode("utf-8"))
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    _forget_src_importers()
    parsed = _parse_counter(monkeypatch)
    after = changed_tests.src_importers(repo)
    assert parsed == [swapped], "exactly the edited file is parsed again"
    assert "pkg.facade" not in after.get("pkg.deep", set()), "a stale importer survived"
    assert "pkg.facade" in after["pkg.mesh"]


def test_the_src_cache_is_dropped_when_the_parser_changes_or_an_entry_is_malformed(
        repo, monkeypatch):
    _facade(repo)
    _forget_src_importers()
    expected = changed_tests.src_importers(repo)
    cache = _src_cache(repo)

    # a parser change retires every entry
    _forget_src_importers()
    parsed = _parse_counter(monkeypatch)
    monkeypatch.setattr(changed_tests, "_parser_fingerprint", lambda: "another-parser")
    assert changed_tests.src_importers(repo) == expected
    assert len(parsed) == 4, "entries written by another parser were trusted"

    # an entry of the wrong shape, a truncated file and a wrong package all miss
    monkeypatch.undo()
    _forget_src_importers()
    data = json.loads(cache.read_text())
    assert data["parser"] == "another-parser"
    data["parser"] = changed_tests._parser_fingerprint()   # the real parser again
    data["files"]["src/pkg/facade.py"] = ["only", "three", "items"]
    data["files"]["src/pkg/deep.py"][0] = "some.other.package"
    cache.write_text(json.dumps(data))
    parsed = _parse_counter(monkeypatch)
    assert changed_tests.src_importers(repo) == expected
    assert len(parsed) == 2, "the two bad entries are parsed, the rest are trusted"
    _forget_src_importers()
    cache.write_text('{"version": 1, "files": ')      # truncated mid-write
    assert changed_tests.src_importers(repo) == expected


def test_a_guard_one_hop_out_is_named_when_the_selection_looks_healthy(repo, capsys):
    """``bd87fdc`` in miniature.

    ``test_daemon_wedge`` writes ``from claude_launcher import cli`` and
    ``cli.py`` is what imports ``cli_sessions``; the round that changed
    ``cli_sessions`` selected nine modules, none of them that one, and shipped
    three red modules two batches deep before a bisect found them.
    """
    _facade(repo)

    assert _select(repo) == ["tests/test_deep.py"]      # not empty: looks fine
    assert changed_tests.main(["--repo", str(repo), "--list"]) == 0
    out = capsys.readouterr().out
    assert "tests/test_facade_user.py" in out
    assert "were NOT selected" in out
    assert "via pkg.facade" in out                      # the relation, checkable


def test_a_module_the_selection_already_has_is_not_listed_as_a_miss(repo, capsys):
    """A test that imports the changed module directly is rule 2b's, and
    naming it again as "not selected" would be false."""
    _facade(repo, {"tests/test_direct.py": "from pkg import deep\n"})

    assert "tests/test_direct.py" in _select(repo)
    assert changed_tests.main(["--repo", str(repo), "--list"]) == 0
    named = _named_as_missed(capsys.readouterr().out)
    assert not any("test_direct.py" in line for line in named)
    assert any("test_facade_user.py" in line for line in named)


def test_the_indirect_list_is_whole_rather_than_capped(repo, capsys):
    """A truncated list reads as a complete one. If the number is large that
    is the finding -- so the count and the lines have to agree."""
    extra = {f"tests/test_reader{i}.py": "from pkg import facade\n" for i in range(12)}
    _facade(repo, extra)

    assert changed_tests.main(["--repo", str(repo), "--list"]) == 0
    out = capsys.readouterr().out
    named = _named_as_missed(out)
    assert len(named) == 13                            # 12 readers + the original
    assert f"NOTE: {len(named)} test module(s)" in out


def test_a_hop_from_a_changed_test_module_is_named(repo, capsys):
    """The blind spot ``claunch-d8scd.1``: a test another test imports.

    ``test_reposync_workflows`` writes ``from test_cflow2_improv_worker import
    _medium_flow`` and is not selected when that module changes -- correctly,
    rule 2b is direct imports of *source* modules only. What was wrong is what
    the tool said: ``module_name`` answers ``None`` outside ``src``, so the
    changed test module was skipped whole, and the note reported that nothing
    sat one hop outside a selection that was missing exactly this module.
    """
    _seed_on_base(repo, {
        "tests/test_helper.py": "def shared():\n    return 1\n",
        "tests/test_uses_helper.py": "from test_helper import shared\n",
    })
    _write(repo, "tests/test_helper.py", "def shared():\n    return 2\n")
    _git(repo, "commit", "-qam", "change a test module another one imports")

    picked = _select(repo)
    assert "tests/test_helper.py" in picked
    assert "tests/test_uses_helper.py" not in picked     # named, not selected

    assert changed_tests.main(["--repo", str(repo), "--list"]) == 0
    out = capsys.readouterr().out
    assert _named_as_missed(out) == [
        "  tests/test_uses_helper.py  <- tests/test_helper.py via test_helper"
    ]
    assert "no test module sits one import hop outside" not in out


def test_a_changed_test_module_nothing_imports_still_says_so(repo, capsys):
    """The other half of the same statement: no hop, and the line says so.

    Leaving the sentence out whenever the change is a test module would make
    an empty note indistinguishable from a note the tool never computed.
    """
    _write(repo, "tests/test_mesh.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit a test module nothing else imports")

    assert changed_tests.main(["--repo", str(repo), "--list"]) == 0
    out = capsys.readouterr().out
    assert _named_as_missed(out) == []
    assert "no test module sits one import hop outside this selection." in out


def test_both_caveats_are_stated_even_when_they_are_empty(repo, capsys):
    """A clean run says both caveats in words rather than by printing nothing.

    An absent block cannot be quoted, and it carries two readings a landing
    request has to keep apart: "swept, found nothing" and "this build of the
    tool has no such check". Removing that ambiguity is the whole reason the
    two caveats exist, so they must not reintroduce it in the common case.
    This session hit it from the reader's side -- asked for the two lines, it
    paraphrased the absent blocks to merger-r5 as if they were tool output
    (2026-08-27).

    The earlier rule here, that the note is absent rather than empty, is
    reversed on purpose. What it was protecting -- a block people learn to
    scroll past -- is answered by keeping the empty form to one line while the
    loud form stays a multi-line block with a filename in it.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit a module with a twin and no facade")

    assert changed_tests.main(["--repo", str(repo), "--list"]) == 0
    out = capsys.readouterr().out
    assert "map to at least one test module." in out
    assert "no test module sits one import hop outside this selection." in out
    assert "WARNING" not in out
    assert "were NOT selected" not in out


# ------------------------------------------------------------------ streams
#
# A landing procedure split the streams to avoid a pipe, read ``out.txt``
# alone, and treated ``err.txt`` as discardable -- reasonably, since the only
# thing that had ever been in it was uv's VIRTUAL_ENV line. Both of this
# gate's caveats were on the discarded side. Unread and absent spell the same.


def test_the_caveats_go_where_the_verdict_goes(repo, capsys):
    """Both blocks on stdout, because a reader who keeps only stdout must not
    read their contents as "none" (merger-r5, 2026-08-27)."""
    _facade(repo)
    _write(repo, "assets/logo.bin", "\x00\x01\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "and an asset nothing guards")

    assert changed_tests.main(["--repo", str(repo), "--list"]) == 0
    captured = capsys.readouterr()
    assert "map to no test module" in captured.out
    assert "were NOT selected" in captured.out
    assert "map to no test module" not in captured.err
    assert "were NOT selected" not in captured.err
    # One form per caveat per run. The positive line stands in for the
    # block, so printing both would put a claim next to the
    # counterexample that contradicts it.
    assert "map to at least one test module" not in captured.out
    assert "no test module sits one import hop outside" not in captured.out


# ------------------------------------------- the runner's own scratch (62yg)


def test_the_runners_own_lock_file_is_not_a_changed_path(repo):
    """``uv run`` is how every gate here is invoked and it writes a zero-byte
    ``uv-<hash>.lock`` into the project root. Counting it made the gate warn
    about a file its own launcher had just created, on a checkout ``git
    status`` calls clean. Measured by worker-64hs: 4 changed paths under ``uv
    run`` against 3 under the interpreter directly."""
    _write(repo, "uv-ae5a39a361c97824.lock", "")
    assert changed_tests.changed_paths(repo, "master") == []


def test_an_untracked_file_that_is_not_the_lock_still_counts(repo):
    """The exclusion is one shape at the root and nothing more. A test module
    written this round is untracked until it is added, and running it is the
    reason untracked files are in the change set at all."""
    _write(repo, "tests/test_brand_new.py", "x = 1\n")
    _write(repo, "uv-ae5a39a361c97824.lock", "")
    _write(repo, "src/pkg/uv-notahash.lock", "")
    _write(repo, "uv-metadata.txt", "")

    paths = changed_paths_sorted = changed_tests.changed_paths(repo, "master")
    assert "tests/test_brand_new.py" in paths
    assert "src/pkg/uv-notahash.lock" in paths          # not at the root
    assert "uv-metadata.txt" in paths                   # not a .lock
    assert "uv-ae5a39a361c97824.lock" not in changed_paths_sorted


# ---------------------------------- one listing instead of two commands (vkm3y)


def test_changed_paths_asks_git_twice(repo, monkeypatch):
    """The count the change is for: two processes, not four (claunch-vkm3y).

    It was ``merge-base``, ``diff base...HEAD``, ``diff HEAD`` and ``ls-files
    --others``. The three-dot diff computes the merge base itself, and one
    porcelain listing carries both uncommitted questions.
    """
    real = changed_tests._git
    calls = []

    def counted(repo_path, *args, **kwargs):
        calls.append(list(args))
        return real(repo_path, *args, **kwargs)

    monkeypatch.setattr(changed_tests, "_git", counted)
    _write(repo, "src/pkg/mesh.py", "x = 2\n")

    changed_tests.changed_paths(repo, "master")

    assert len(calls) == 2, calls
    assert "diff" in calls[0] and calls[0][0] == "-c", calls[0]
    assert "status" in calls[1], calls[1]


def test_one_status_listing_carries_every_uncommitted_source(repo):
    """Staged, unstaged, deleted and untracked -- and an ignored file stays out.

    These are the four states the union had to see before the listing replaced
    its two commands; the answer is asserted whole, so a source dropped in the
    move fails here rather than in a selection nobody looked at.
    """
    _seed_on_base(repo, {".gitignore": "*.log\n"})
    _write(repo, "src/pkg/staged.py")
    _git(repo, "add", "src/pkg/staged.py")
    _write(repo, "src/pkg/mesh.py", "x = 2\n")          # unstaged edit
    (repo / "tests/test_unrelated.py").unlink()          # unstaged deletion
    _write(repo, "tests/pkg/test_new.py")                # untracked, nested
    _write(repo, "debug.log")                            # ignored

    assert changed_tests.changed_paths(repo, "master") == [
        "src/pkg/mesh.py",
        "src/pkg/staged.py",
        "tests/pkg/test_new.py",
        "tests/test_unrelated.py",
    ]


def test_an_untracked_directory_names_its_files_not_the_directory(repo):
    """``--untracked-files=all``: status's default folds a new directory into
    ``tests/pkg/``, which names no test module and would select nothing."""
    _write(repo, "tests/pkg/test_new.py")
    assert changed_tests.changed_paths(repo, "master") == ["tests/pkg/test_new.py"]


def test_a_korean_filename_is_not_quoted_out_of_the_change_set(repo):
    """``core.quotepath`` used to answer ``"src/pkg/\\355\\225\\234..."``.

    A quoted string names no file, so such a change was dropped from every
    selection without a word. Both halves of the function now ask git for raw
    names (``-z`` for status, ``core.quotepath=false`` for the diff).
    """
    _write(repo, "src/pkg/한글모듈.py")
    _write(repo, "tests/test_한글모듈.py")

    paths = changed_tests.changed_paths(repo, "master")

    assert "src/pkg/한글모듈.py" in paths
    assert "tests/test_한글모듈.py" in paths
    assert not [p for p in paths if p.startswith('"')], paths


def test_a_rename_reports_both_of_its_names(repo):
    """The old path is gone and the new one is here; both are true.

    ``diff --name-only HEAD`` printed the destination alone when git's rename
    detection fired, and both names when an edit stopped it from firing. The
    listing disables rename pairing (``--no-renames``) so the answer does not
    depend on similarity scoring, and the wider answer is the safe side: a
    renamed-away module still gets its tests selected through its old path.
    """
    _git(repo, "mv", "src/pkg/mesh.py", "src/pkg/warp.py")
    assert changed_tests.changed_paths(repo, "master") == [
        "src/pkg/mesh.py",
        "src/pkg/warp.py",
    ]


# ------------------------------------- a stat git trusts for too long (i3af)


def _edit_after_the_guard_was_disarmed(repo: Path, rel: str, text: str) -> None:
    """Edit ``rel`` so that the REAL index calls it unchanged (claunch-i3af).

    ``_blind_setup``/``_blind_edit`` park the entry and the index at the same
    instant, which leaves git's racy-clean rule armed -- ``ce_mtime >=
    index_mtime`` -- so ``git status`` re-reads the content and sees the edit.
    That is why the cases built on them are about the *key* (a copied index
    stamped ``now``), not about the change scan.

    Here the index is moved past the parked instant before the edit, which is
    what any git write a second later does (``read-cache.c`` then finds the
    entry clean for good), and only then the same-size rewrite puts the
    parked mtime back. ``git status`` now answers from ``lstat`` alone: the
    edit is invisible to the real index, not just to a copy of it.
    """
    past = _blind_setup(repo, rel)
    index = Path(_git(repo, "rev-parse", "--absolute-git-dir").strip()) / "index"
    later = past + 5 * 10**9
    os.utime(index, ns=(later, later))
    _blind_edit(repo, rel, text, past)


def test_an_edit_git_cannot_see_is_still_a_changed_path(repo):
    """The selection half of the hole ``worktree_tree`` was fixed for.

    The receipt key was taught to re-read a racy stat (claunch-vuta); the
    change scan was not, and it is the scan that decides which modules run.
    An edit git calls clean is missing from :func:`changed_paths`, its module
    is not selected, and the gate goes green over code it never ran -- the
    same false green, one step earlier, and silent in the same way.

    Nothing here is exotic: an editor save and a git command in the same
    second, a fix that keeps the size, and the stat cache is off the hook.
    """
    _edit_after_the_guard_was_disarmed(repo, "src/pkg/mesh.py", "x = 2\n")
    assert changed_tests.changed_paths(repo, "master") == ["src/pkg/mesh.py"]
    assert _select(repo) == ["tests/test_mesh.py"]


def test_re_arming_the_cache_does_not_widen_a_settled_checkout(repo):
    """Nothing hidden means nothing added: the same answer, before and after."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    before = changed_tests.changed_paths(repo, "master")
    changed_tests.rearm_racy_check(repo)
    assert changed_tests.changed_paths(repo, "master") == before


def test_re_arming_spawns_no_git(repo, monkeypatch):
    """It is an ``os.utime``, not another process -- the gate runs twice a run."""

    def boom(*_args, **_kwargs):
        raise AssertionError("re-arming must not spawn git")

    monkeypatch.setattr(changed_tests, "_git", boom)
    assert changed_tests.rearm_racy_check(repo) in (True, False)


def test_re_arming_answers_false_for_a_repository_it_cannot_read(repo):
    """Bookkeeping never fails the gate: an unknown shape is left alone."""
    (repo / ".git").rename(repo / ".git-moved")
    try:
        assert changed_tests.rearm_racy_check(repo) is False
    finally:
        (repo / ".git-moved").rename(repo / ".git")


# ------------------------------------------------ the base a worker is on (eghh)


@pytest.fixture
def stacked(repo) -> Path:
    """A worker branch on an integration branch on master -- this formation.

    ``master`` -> ``integration`` (two other workers' landed batch) ->
    ``worker`` (one file). Measured against master the worker's change reads
    as the whole batch, which is what three sessions measured at 78%, 80% and
    1945 tests in 221s on one day.
    """
    _git(repo, "checkout", "-q", "master")
    _git(repo, "checkout", "-q", "-b", "integration")
    _write(repo, "src/pkg/batch_one.py")
    _write(repo, "tests/test_batch_one.py")
    _write(repo, "src/pkg/batch_two.py")
    _write(repo, "tests/test_batch_two.py")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "two other workers, already landed")
    _git(repo, "checkout", "-q", "-b", "worker")
    _write(repo, "src/pkg/mesh.py", "mine = 1\n")
    _git(repo, "commit", "-qam", "my one file")
    return repo


def test_base_auto_measures_against_the_branch_this_one_integrates_into(stacked):
    """Both numbers, side by side -- the control's true value is not zero.

    Against master the selection is the batch; against the upstream it is this
    round. Git already records which branch that is, under the name
    ``tools/merge_ready.py`` reads for the same question.
    """
    against_master = changed_tests.select(
        stacked, changed_tests.changed_paths(stacked, "master")
    )
    assert against_master == [
        "tests/test_batch_one.py",
        "tests/test_batch_two.py",
        "tests/test_mesh.py",
    ]

    _git(stacked, "branch", "--set-upstream-to=integration", "worker")
    base, how = changed_tests.resolve_base(stacked, changed_tests.BASE_AUTO)
    assert (base, how) == ("integration", "upstream")
    assert changed_tests.changed_paths(stacked, base) == ["src/pkg/mesh.py"]
    assert changed_tests.select(stacked, changed_tests.changed_paths(stacked, base)) == [
        "tests/test_mesh.py"
    ]


def test_base_auto_with_no_upstream_falls_back_and_names_the_axis(stacked, capsys):
    """Falling back to master is right for a branch cut from master and is the
    original defect for a stacked one, and nothing here can tell those apart.
    So it falls back, says which axis it used, and names the one command that
    settles it -- without changing the exit code, because a missing upstream
    is a thing to fix and not a reason to refuse a verdict."""
    assert changed_tests.resolve_base(stacked, changed_tests.BASE_AUTO) == (
        "master",
        "no-upstream",
    )
    assert changed_tests.main(["--repo", str(stacked), "--base", "auto", "--list"]) == 0
    out = capsys.readouterr().out
    assert "no upstream" in out
    assert "--set-upstream-to" in out


def test_the_output_names_the_axis_it_measured_on(stacked, capsys):
    """A number is only readable next to its axis, and this tool's axis moved."""
    _git(stacked, "branch", "--set-upstream-to=integration", "worker")
    assert changed_tests.main(["--repo", str(stacked), "--base", "auto", "--list"]) == 0
    assert "vs integration (upstream)" in capsys.readouterr().out


def test_an_explicit_base_is_left_exactly_as_given(stacked):
    """``auto`` is opt-in. Every other caller keeps the ref it passed."""
    assert changed_tests.resolve_base(stacked, "master") == ("master", "given")
    assert changed_tests.resolve_base(stacked, "integration") == (
        "integration",
        "given",
    )


def test_the_fallback_base_is_the_shared_rules_default():
    """One default for every gate that falls back (claunch-05d2q.1).

    merge_ready, abandoned-pr and this selection all fall back to the same
    branch when git records no upstream. Pinned against the shared module, so
    a change to one side fails here instead of splitting the gates again.
    """
    from claude_launcher.gates import integration_target

    assert changed_tests.DEFAULT_BASE == integration_target.DEFAULT_TARGET


def test_base_auto_reads_the_upstream_through_the_shared_rule(stacked, monkeypatch):
    """``resolve_base`` asks :mod:`claude_launcher.gates.integration_target`,
    not its own copy of the lookup -- the third copy of the rule that this
    round folded in (claunch-05d2q.1). The shared answer is what comes back."""
    seen = []

    def fake(repo, branch):
        seen.append(branch)
        return "integration", changed_tests.integration_target.UPSTREAM

    monkeypatch.setattr(
        changed_tests.integration_target, "integration_target", fake
    )
    assert changed_tests.resolve_base(stacked, changed_tests.BASE_AUTO) == (
        "integration",
        "upstream",
    )
    assert seen == ["worker"]

    monkeypatch.setattr(
        changed_tests.integration_target,
        "integration_target",
        lambda repo, branch: (
            changed_tests.integration_target.DEFAULT_TARGET,
            changed_tests.integration_target.DEFAULT,
        ),
    )
    assert changed_tests.resolve_base(stacked, changed_tests.BASE_AUTO) == (
        "master",
        "no-upstream",
    )


# --------------------------------- an upstream that is only a push target (d4yo)


@pytest.fixture
def pushed(repo) -> Path:
    """``master``, tracking an ``origin/master`` that is behind it.

    The shape a session on the root checkout stands in: the branch has an
    upstream, so ``--base auto`` finds one, but it names this same branch on a
    remote rather than a branch to integrate into. Nothing here has been
    pushed, so ``origin/master`` sits at the first commit while master carries
    two more. Nothing is ever transferred: ``git remote add`` is here for the
    fetch refspec, without which ``@{upstream}`` cannot map ``refs/heads/master``
    on ``origin`` to the tracking ref and answers "no upstream" instead.
    """
    _git(repo, "checkout", "-q", "master")
    old = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "remote", "add", "origin", str(repo))
    _git(repo, "update-ref", "refs/remotes/origin/master", old)
    _git(repo, "config", "branch.master.remote", "origin")
    _git(repo, "config", "branch.master.merge", "refs/heads/master")

    _write(repo, "src/pkg/batch_one.py")
    _write(repo, "tests/test_batch_one.py")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "another session's landed work")
    _write(repo, "tools/deploy_check.py", "changed = 1\n")
    _git(repo, "commit", "-qam", "and another")
    return repo


def test_base_auto_does_not_measure_against_the_branchs_own_remote_copy(pushed):
    """The defect, and the control next to it -- the unpushed work is not mine.

    ``origin/master`` is where master is pushed, not a branch master
    integrates into, so measuring against it reads everything unpushed as this
    round's change. On the real repository that was 102 paths -> 114 modules
    for a session that had committed nothing (``claunch-d4yo``).
    """
    against_the_remote_copy = changed_tests.select(
        pushed, changed_tests.changed_paths(pushed, "origin/master")
    )
    assert against_the_remote_copy == [
        "tests/test_batch_one.py",
        "tests/test_deploy_check.py",
    ]

    base, how = changed_tests.resolve_base(pushed, changed_tests.BASE_AUTO)
    assert (base, how) == ("master", "self-tracking")
    assert changed_tests.changed_paths(pushed, base) == []
    assert changed_tests.select(pushed, changed_tests.changed_paths(pushed, base)) == []


def test_falling_back_off_a_self_tracking_upstream_says_so_and_still_passes(
    pushed, capsys
):
    """Loud for the same reason ``no-upstream`` is loud.

    The selection line would otherwise read ``vs master`` with nothing to say
    that ``auto`` was asked at all, and an empty selection is a pass the step
    reports on -- so the exit code does not move.
    """
    assert changed_tests.main(["--repo", str(pushed), "--base", "auto", "--list"]) == 0
    out = capsys.readouterr().out
    assert "own remote copy" in out
    assert "--set-upstream-to" in out
    assert "no test modules map to this change" in out


def test_an_upstream_naming_another_branch_holds_even_when_it_is_an_ancestor(stacked):
    """Why the test is ancestry-free: a parent being an ancestor is the stack.

    Three real branches in this repository sit exactly here --
    ``s127-7w7g-gate-dirty``, ``s127-qj03-doc-body`` and ``s217-wf-followup``
    -- so a rule that fell back to master whenever the upstream was an
    ancestor of HEAD would put all three back on the base ``--base auto``
    exists to keep them off.
    """
    _git(stacked, "checkout", "-q", "integration")
    _git(stacked, "merge", "-q", "--ff-only", "worker")
    _git(stacked, "checkout", "-q", "worker")
    _git(stacked, "branch", "--set-upstream-to=integration", "worker")
    assert _git(stacked, "merge-base", "--is-ancestor", "integration", "worker") == ""

    assert changed_tests.resolve_base(stacked, changed_tests.BASE_AUTO) == (
        "integration",
        "upstream",
    )


def test_a_worker_branch_tracking_a_differently_named_remote_ref_is_untouched(repo):
    """The edge of the rule, stated so it is not read as wider than it is.

    ``branch.<X>.merge`` is compared against ``refs/heads/<X>``, so only a
    branch paired with its own name falls back. A worker branch pointed at
    ``origin/master`` names a different branch and keeps that axis, stale or
    not -- this rule is about what an upstream *means*, not about how old one
    is.
    """
    _git(repo, "remote", "add", "origin", str(repo))
    _git(repo, "update-ref", "refs/remotes/origin/master",
         _git(repo, "rev-parse", "master").strip())
    _git(repo, "config", "branch.feature.remote", "origin")
    _git(repo, "config", "branch.feature.merge", "refs/heads/master")

    assert changed_tests.resolve_base(repo, changed_tests.BASE_AUTO) == (
        "origin/master",
        "upstream",
    )


def test_the_board_is_not_a_change_this_branch_made(repo):
    """``.beads`` is tracked, is written by every session, and guards nothing.

    On the root checkout it is uncommitted essentially always, and it maps to
    four modules for a round that committed nothing. The count is not even
    stable -- one tree read 113 then 114 because another session wrote an
    issue in between (``claunch-d4yo``). Subtracted with the set the other two
    gates already subtract, so one rule covers all three.
    """
    _write(repo, ".beads/issues.jsonl", '{"id": "x"}\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "board exists and is tracked")
    _write(repo, ".beads/issues.jsonl", '{"id": "x"}\n{"id": "another session"}\n')

    assert ".beads" in changed_tests.sweep.NON_CODE_ENTRIES
    assert changed_tests.changed_paths(repo, "master") == []

    _write(repo, "src/pkg/mesh.py", "mine = 1\n")
    assert changed_tests.changed_paths(repo, "master") == ["src/pkg/mesh.py"]


def test_the_code_that_handles_the_board_is_not_dropped_with_it(repo):
    """The first question anyone asks of the rule above, pinned rather than answered.

    What comes off is the data under ``.beads/``. A source file that *handles*
    the board has a first path component of ``src`` or ``tools``, so it never
    meets the rule and maps as it always did. Measured on this repository:
    ``src/claude_launcher/daemon/beads.py`` selects ``test_beads_daemon``,
    ``test_beads_protocol`` and ``test_reports``; ``tools/sweep.py`` selects
    eight. A round editing either still gets its gate.
    """
    _write(repo, "src/pkg/beads.py", "board = 1\n")
    _write(repo, "tests/test_beads.py", "from pkg import beads\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "code that handles the board")
    _write(repo, ".beads/issues.jsonl", '{"id": "someone else"}\n')
    _write(repo, "src/pkg/beads.py", "board = 2\n")

    paths = changed_tests.changed_paths(repo, "master")
    assert ".beads/issues.jsonl" not in paths       # the data comes off
    assert "src/pkg/beads.py" in paths              # the code does not
    assert "tests/test_beads.py" in changed_tests.select(repo, paths)


def test_a_path_no_rule_recognises_is_still_code(repo):
    """Subtraction, not selection -- the direction that fails towards running.

    Only the entries named in ``NON_CODE_ENTRIES`` come off. A top-level name
    that merely looks like data keeps its place in the changed set, because
    the cost of running a module nobody needed is one module and the cost of
    skipping the one that guarded the change is a red landing.
    """
    _write(repo, ".beadsdata/issues.jsonl", "{}\n")
    _write(repo, "notes.jsonl", "{}\n")
    assert changed_tests.changed_paths(repo, "master") == [
        ".beadsdata/issues.jsonl",
        "notes.jsonl",
    ]


# --------------------------------------------------------------------------- #
# which tree the gate measures (claunch-7sj, tree axis)
#
# The engine runs a step's verify with cwd set to the RUN's directory, and
# that is not this session's own tree whenever the run was keyed somewhere the
# session does not stand. `landed_check.py` and `merge_ready.py` already route
# the question through `own_checkout`; this gate kept `--repo` defaulting to
# `Path(".")`, so the diff, the selection and the suite were all about
# whatever tree the run happened to be keyed to -- and it reported green about
# it.
# --------------------------------------------------------------------------- #
def test_the_run_directory_is_not_taken_for_the_sessions_tree(
    repo, tmp_path, monkeypatch, capsys
):
    """The rescue: with no ``--repo``, the gate asks where this session stands.

    The working directory here is deliberately NOT the repository, because
    that is the shape the defect needs: before the lookup, the gate measured
    this empty directory instead.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    monkeypatch.setattr(
        checkout, "own_checkout", lambda *a, **k: (str(repo), checkout.SESSION)
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    assert changed_tests.main(["--base", "master", "--list"]) == 0
    out = capsys.readouterr().out
    assert str(repo) in out, "the tree it measured has to be in the output"
    assert "(session)" in out, "and how it came to think so"
    assert "tests/test_mesh.py" in out


def test_an_explicit_repo_survives_the_lookup_failing(repo, monkeypatch, capsys):
    """``--repo`` may not depend on a daemon.

    The case where somebody reaches for it is the case where the machine
    could not work the tree out by itself, so the fallback has to keep the
    named directory rather than the working one.
    """

    def boom(*a, **k):
        raise RuntimeError("no daemon")

    monkeypatch.setattr(checkout, "own_checkout", boom)
    assert changed_tests.main(
        ["--repo", str(repo), "--base", "master", "--list"]
    ) == 0
    out = capsys.readouterr().out
    assert str(repo) in out
    assert "(named)" in out


def test_with_no_lookup_the_working_directory_is_still_the_answer(
    repo, monkeypatch, capsys
):
    """Degrades in one direction only: no package, no daemon and no managed
    session all fall back to what this gate always did."""

    def boom(*a, **k):
        raise RuntimeError("no package")

    monkeypatch.setattr(checkout, "own_checkout", boom)
    monkeypatch.chdir(repo)
    assert changed_tests.main(["--base", "master", "--list"]) == 0
    assert "(run cwd)" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# a re-measure on a preview merge (claunch-873ys, claunch-preview-remeasure-
# wrong-tree-lf5dn)
#
# The rebase step's re-measure builds `<tmp>` from the target, merges the
# branch into it, and runs this gate there. With no `--repo` the lookup above
# answers with the SESSION's tree, so the gate reuses or re-runs that tree and
# exits 0 -- measured twice (s704 2026-09-22: 1351 vs 1363 passed; s875
# 2026-10-08). The shape below is that one: two work trees with different
# trees, the lookup answering one, the caller standing in the other.
# --------------------------------------------------------------------------- #
@pytest.fixture
def preview(repo, tmp_path):
    """A detached work tree of ``repo`` on master with the branch merged in,
    built exactly as the recipe builds it, and holding a different tree."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "branch work")
    where = tmp_path / "preview"
    _git(repo, "worktree", "add", "-q", "--detach", str(where), "master")
    _git(where, "merge", "-q", "--no-ff", "-m", "preview", "feature")
    _write(repo, "tests/test_unrelated.py", "y = 1\n")  # the session's tree moves on
    # Not removed afterwards: both trees live under tmp_path, and a test that
    # chdir'd into this one is still standing there when this would run.
    return where


def _session_is(monkeypatch, repo: Path) -> None:
    monkeypatch.setattr(
        checkout, "own_checkout",
        lambda explicit=None, **k: (
            (str(Path(explicit).resolve()), checkout.NAMED)
            if explicit is not None else (str(repo), checkout.SESSION)
        ),
    )


FOREIGN = "WARNING: the working directory is in another work tree"


def test_standing_in_a_preview_without_repo_says_which_tree_it_measured(
    repo, preview, monkeypatch, capsys
):
    """The lf5dn criterion: run in the preview with no ``--repo``, the gate
    may not hand back the session tree's numbers as the preview's unmarked.

    It still measures the session's tree -- the verify path needs that answer
    (see the next test) -- but it says so before any number, names the tree
    the caller is standing in, and prints the form that measures it.
    """
    _session_is(monkeypatch, repo)
    monkeypatch.chdir(preview)

    assert changed_tests.main(["--base", "master", "--list"]) == 0
    out = capsys.readouterr().out
    assert "(session)" in out
    assert FOREIGN in out
    where = os.path.normcase(str(preview.resolve()))
    assert f"--repo {where}" in out, "the warning has to name the preview"
    assert f"uv sync --extra test --directory {where}" in out
    assert out.index(FOREIGN) < out.index("tests/test_"), (
        "the warning comes before the selection it qualifies"
    )


def test_the_same_shape_in_a_verify_keeps_its_exit_code(
    repo, preview, monkeypatch, capsys
):
    """Why it is a warning and not a refusal: the engine runs a verify with
    cwd = the run's directory, a different work tree from the session's
    whenever the run was keyed elsewhere (claunch-7sj), and there the session
    tree IS the answer. The exit code is the one the gate gives without the
    mismatch."""
    _session_is(monkeypatch, repo)
    monkeypatch.chdir(repo)
    expected = changed_tests.main(["--base", "master", "--list"])
    assert FOREIGN not in capsys.readouterr().out

    monkeypatch.chdir(preview)
    assert changed_tests.main(["--base", "master", "--list"]) == expected


def test_naming_the_preview_measures_it_and_is_silent(
    repo, preview, monkeypatch, capsys
):
    """The recipe's form: ``--repo <tmp>`` measures the preview's own tree."""
    _session_is(monkeypatch, repo)
    monkeypatch.chdir(preview)

    assert changed_tests.main(
        ["--repo", str(preview), "--base", "master", "--list"]
    ) == 0
    out = capsys.readouterr().out
    assert "(named)" in out
    assert str(preview.resolve()) in out
    assert FOREIGN not in out
    assert "tests/test_mesh.py" in out


def test_a_subdirectory_of_the_sessions_own_tree_is_not_another_tree(
    repo, monkeypatch, capsys
):
    """``cd tests`` inside the session's checkout is the same work tree."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _session_is(monkeypatch, repo)
    monkeypatch.chdir(repo / "tests")
    assert changed_tests.main(["--base", "master", "--list"]) == 0
    assert FOREIGN not in capsys.readouterr().out


def test_a_directory_outside_any_work_tree_is_not_a_competing_tree(
    repo, tmp_path, monkeypatch, capsys
):
    """A scratch directory is not a tree somebody meant to measure; the
    lookup's rescue (``test_the_run_directory_is_not_taken...``) stays quiet."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _session_is(monkeypatch, repo)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.chdir(scratch)
    assert changed_tests.main(["--base", "master", "--list"]) == 0
    assert FOREIGN not in capsys.readouterr().out


@pytest.mark.parametrize("how", ["named", "run cwd"])
def test_only_the_session_lookup_can_pick_a_tree_the_caller_is_not_in(
    repo, preview, how
):
    """``named`` is what the caller asked for and ``run cwd`` is where it
    stands; neither is a tree chosen behind the caller's back."""
    assert changed_tests.foreign_cwd(repo, how, cwd=preview) is None
    assert changed_tests.foreign_cwd(repo, "session", cwd=preview) is not None


# --------------------------------------------------------------------------- #
# which pytest would run (claunch-7sj, environment axis)
#
# `uv run --no-sync pytest` resolves a console script: the project
# environment's Scripts/bin first, then the ambient PATH. A worktree whose
# .venv was never built therefore runs ANOTHER checkout's pytest and says
# nothing about it. Measured in this repository on 2026-09-22: a worker
# worktree holding no pytest of its own answered `pytest 9.1.1` out of
# `F:\works\claude-launcher\.venv\Scripts\pytest.EXE`.
# --------------------------------------------------------------------------- #
class _Probe:
    """A stand-in for the one subprocess ``foreign_pytest`` runs."""

    def __init__(self, stdout: str, code: int = 0):
        self.returncode = code
        self.stdout = stdout
        self.stderr = ""


def _answers(monkeypatch, stdout: str, code: int = 0) -> list:
    """Make the probe answer ``stdout``; return the list of calls it saw."""
    seen: list = []

    def fake(cmd, **kw):
        seen.append((cmd, kw))
        return _Probe(stdout, code)

    monkeypatch.setattr(changed_tests.subprocess, "run", fake)
    return seen


UV_COMMAND = ["uv", "run", "--no-sync", "pytest", "tests/test_mesh.py", "-q"]


def test_a_command_that_is_not_uv_has_no_console_script_to_resolve(
    tmp_path, monkeypatch
):
    """The decision that keeps this check off every other caller's back.

    A command that is not ``uv run`` resolves nothing through uv, so there is
    nothing to answer, and a caller substituting its own command is not
    measured against a resolution it never asked for.
    """
    seen = _answers(monkeypatch, "")
    assert changed_tests.foreign_pytest(tmp_path, [sys.executable, "-c", "x"]) is None
    assert seen == [], "it must not even ask"


def test_a_pytest_from_another_checkout_is_named_and_refused(tmp_path, monkeypatch):
    """The finding, in the words the operator needs in order to act on it."""
    stranger = tmp_path / "other" / ".venv" / "Scripts" / "pytest.exe"
    stranger.parent.mkdir(parents=True)
    stranger.write_text("")
    here = tmp_path / "mine"
    here.mkdir()
    _answers(monkeypatch, str(stranger) + "\n")

    note = changed_tests.foreign_pytest(here, UV_COMMAND)
    assert note is not None
    assert str(stranger) in note, "which binary would have run"
    assert str(here) in note, "and which tree it does not belong to"
    assert "uv sync --extra test" in note, "the one action that fixes it"
    assert "claunch-7sj" in note


def test_the_trees_own_pytest_is_not_a_finding(tmp_path, monkeypatch):
    """The ordinary case has to stay silent, or the check is a wall."""
    here = tmp_path / "mine"
    mine = here / ".venv" / "Scripts" / "pytest.exe"
    mine.parent.mkdir(parents=True)
    mine.write_text("")
    _answers(monkeypatch, str(mine) + "\n")
    assert changed_tests.foreign_pytest(here, UV_COMMAND) is None


def test_no_pytest_anywhere_is_left_to_the_run_to_report(tmp_path, monkeypatch):
    """``shutil.which`` found nothing: that is the run's finding rather than
    this one's, and the run states it in the words of whatever is missing."""
    here = tmp_path / "mine"
    here.mkdir()
    _answers(monkeypatch, "\n")
    assert changed_tests.foreign_pytest(here, UV_COMMAND) is None


@pytest.mark.parametrize(
    "explode",
    [
        OSError(2, "no uv"),
        subprocess.TimeoutExpired(cmd="uv", timeout=1),
    ],
    ids=["no-uv", "timeout"],
)
def test_a_probe_that_cannot_run_is_not_an_accusation(tmp_path, monkeypatch, explode):
    """Unmeasurable is a different answer from "another checkout's".

    The command this gate is about to run is itself ``uv run``, so an
    environment that cannot answer fails loudly at the run. Turning a probe's
    silence into a blocked round is the trade this file already refuses to
    make for its git calls.
    """

    def boom(*a, **k):
        raise explode

    monkeypatch.setattr(changed_tests.subprocess, "run", boom)
    assert changed_tests.foreign_pytest(tmp_path, UV_COMMAND) is None


def test_the_gate_refuses_before_it_takes_a_window(repo, gate, monkeypatch, capsys):
    """A refusal starts no run, so it must not hold a slot others queue for.

    The window is made to explode: reaching it at all is the failure this
    case pins, and the exit code has to be ``CANNOT_TELL`` rather than a pass.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    monkeypatch.setattr(
        changed_tests, "foreign_pytest", lambda repo, cmd: "another checkout's pytest"
    )

    def never(*a, **k):
        raise AssertionError("a window was taken for a run that was refused")

    monkeypatch.setattr(changed_tests.test_window, "acquire", never)

    assert gate() == changed_tests.CANNOT_TELL
    assert gate.runs() == 0
    assert "another checkout's pytest" in capsys.readouterr().err


def test_the_stub_command_in_these_tests_is_never_called_foreign(repo, gate):
    """The property the exemption above buys, stated where it can break.

    Every case driven through the ``gate`` fixture substitutes a plain
    ``python -c`` command. If the check ever stopped reading the command and
    began probing the environment regardless, those cases would start
    spawning uv, so this asserts the exemption directly instead of leaving it
    to be noticed as a slowdown.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    assert gate.runs() == 1


# --------------------------------------------------------------------------- #
# git's output is read as UTF-8 (claunch-gds6-subprocess-decode-cp949-ja5ih)
# --------------------------------------------------------------------------- #
def test_a_korean_subject_is_read_whole(tmp_path):
    """git writes UTF-8. Read with the locale codec (cp949 on this machine),
    the first Korean byte kills subprocess.run's reader thread and the gate
    selects from whatever part of the output survived."""
    repo = tmp_path / "ko"
    repo.mkdir()
    _git(repo, "init", "-b", "master")
    _write(repo, "a.py")
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-m", "표적 선택이 한글 제목을 읽는다")

    out = changed_tests._git(repo, "log", "-1", "--format=%s")

    assert out.strip() == "표적 선택이 한글 제목을 읽는다"


# --------------------------------------------------------------------------- #
# claunch-wuaup: failures the merge base has too are reported, not looped on
# --------------------------------------------------------------------------- #
#: The stand-in pytest for ``split_gate``. It fails what ``fails.txt`` in its
#: working directory lists, minus any id passed as an argument (a deselect),
#: and tallies ``h`` when run in the branch's tree and ``b`` anywhere else.
_SPLIT_STUB = """\
import pathlib, sys
tally, repo = sys.argv[1], sys.argv[2]
here = pathlib.Path.cwd().resolve() == pathlib.Path(repo).resolve()
with open(tally, "a") as fh:
    fh.write("h" if here else "b")
p = pathlib.Path("fails.txt")
ids = p.read_text().split() if p.exists() else []
ids = [x for x in ids if x not in sys.argv[3:]]
for i in ids:
    print("FAILED " + i + " - AssertionError: boom")
print(str(len(ids)) + " failed, 3 passed" if ids else "3 passed")
raise SystemExit(1 if ids else 0)
"""


#: The stand-in for the base run's ``--collect-only``. It lists what
#: ``collected.txt`` in its working directory names, or, without that file,
#: what ``fails.txt`` names -- the ids a base that fails them must have.
_COLLECT_STUB = """\
import pathlib
for name in ("collected.txt", "fails.txt"):
    p = pathlib.Path(name)
    if p.exists():
        for i in p.read_text().split():
            print(i)
        break
"""


@pytest.fixture
def split_gate(repo, tmp_path, monkeypatch):
    """A gate whose stand-in pytest fails what ``fails.txt`` in its cwd lists.

    The file is committed, so the throwaway worktree at the merge base reads
    the base's list and the branch reads its own: the two runs differ exactly
    where a real suite's would, by the tree they stand in.
    """
    tally = tmp_path / "runs.txt"
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path / "scratch"))
    seen = {}

    def stub(files, *, basetemp=None, deselect=(), with_tail=False, **_):
        seen["deselect"] = tuple(deselect)
        seen.setdefault("calls", []).append(
            {"files": list(files), "with_tail": with_tail}
        )
        return [sys.executable, "-c", _SPLIT_STUB, str(tally), str(repo), *deselect]

    def collect_stub(modules, *, deselect=(), with_tail=False):
        seen.setdefault("collects", []).append(
            {"modules": list(modules), "with_tail": with_tail}
        )
        return [sys.executable, "-c", _COLLECT_STUB]

    monkeypatch.setattr(changed_tests, "build_command", stub)
    monkeypatch.setattr(changed_tests, "build_collect_command", collect_stub)
    _seed_on_base(repo, {"fails.txt": "tests/test_mesh.py::test_old\n"})

    class Gate:
        receipts = tmp_path / "receipts"
        command = seen

        def __call__(self, *extra):
            return changed_tests.main(
                ["--repo", str(repo), "--base", "master",
                 "--receipts", str(self.receipts), *extra]
            )

        def runs(self):
            return tally.read_text() if tally.exists() else ""

        def receipt(self, deselect=(), variant=""):
            # ``variant`` is part of the targeted key now: a run that carried
            # the tail files under ``@tail``, because a core-only green must
            # not answer for it (claunch-swoah).
            tree = changed_tests.worktree_tree(repo)
            files = changed_tests.select(
                repo, changed_tests.changed_paths(repo, "master")
            )
            path = changed_tests.receipt_path(
                repo, tree, files, self.receipts, tuple(deselect), variant
            )
            return json.loads(path.read_text(encoding="utf-8"))

    return Gate()


def test_a_failure_the_base_has_too_does_not_fail_the_gate(repo, split_gate, capsys):
    """The 21-failure loop of claunch-mli4r, in miniature: new failures 0.

    The run is red, the base is red on the same node id, so the gate passes --
    and says so: the count is on stdout and in the receipt, because an exit 0
    over a failing test is only honest when the failing test is named.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")

    assert split_gate() == 0
    assert split_gate.runs() == "hb"

    receipt = split_gate.receipt()
    assert receipt["exit_code"] == 1, "the run itself stays what it was"
    assert receipt["preexisting"] == ["tests/test_mesh.py::test_old"]
    assert receipt["new_failures"] == []
    assert receipt["base_commit"] == _git(repo, "rev-parse", "master").strip()
    assert receipt["base_cached"] is False
    assert isinstance(receipt["base_seconds"], float)

    out = capsys.readouterr().out
    assert "1 preexisting, 0 new" in out
    assert "  tests/test_mesh.py::test_old" in out
    assert "new failures: 0" in out


def test_check_reads_a_preexisting_only_receipt_as_a_pass_and_names_the_count(
    repo, split_gate, capsys
):
    """``--check`` is the reviewer's door; it must not hide what it stood on."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert split_gate() == 0
    capsys.readouterr()

    assert split_gate("--check") == 0
    out = capsys.readouterr().out
    assert "1 failure(s) preexisting at base" in out
    assert "0 new" in out


def test_a_new_failure_still_fails_and_the_old_one_is_still_reported(repo, split_gate):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _write(repo, "fails.txt", "tests/test_mesh.py::test_old\ntests/test_mesh.py::test_new\n")

    assert split_gate() == 1

    receipt = split_gate.receipt()
    assert receipt["new_failures"] == ["tests/test_mesh.py::test_new"]
    assert receipt["preexisting"] == ["tests/test_mesh.py::test_old"]
    assert split_gate("--check") == changed_tests.CANNOT_TELL


def test_the_base_run_is_paid_once_per_base_and_selection(repo, split_gate):
    """A fix loop re-runs the gate after every edit; the base does not move."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _write(repo, "fails.txt", "tests/test_mesh.py::test_old\ntests/test_mesh.py::test_new\n")
    assert split_gate() == 1
    _write(repo, "src/pkg/mesh.py", "x = 3\n")
    assert split_gate() == 1

    assert split_gate.runs() == "hbh"
    assert split_gate.receipt()["base_cached"] is True


def test_with_tail_runs_the_base_with_the_tail_too(repo, split_gate):
    """claunch-yydhs.1.1: the base side used to drop the tail every time.

    ``--with-tail`` means the head run and the base run measure the same set.
    Leaving ``-m "not slow_tail"`` on the base side while the head ran the
    tail makes every tail failure look new -- the session then has to stand a
    detached worktree at the base commit up by hand to split the failures.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _write(repo, "fails.txt", "tests/test_mesh.py::test_old\n")

    assert split_gate("--with-tail") == 0

    calls = split_gate.command["calls"]
    assert calls, "the gate built no command at all"
    assert all(c["with_tail"] for c in calls), (
        "every command the gate builds -- the branch run, the all-tail "
        "collect check and the base comparison -- carries the tail"
    )
    assert split_gate.receipt(variant=test_tiers.TAIL_VARIANT)["base_with_tail"] is True


def test_without_with_tail_the_base_stays_core_only(repo, split_gate):
    """The default is unchanged: the tail is still left to the full sweep."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _write(repo, "fails.txt", "tests/test_mesh.py::test_old\n")

    assert split_gate() == 0

    calls = split_gate.command["calls"]
    assert calls
    assert not any(c["with_tail"] for c in calls)
    assert split_gate.receipt()["base_with_tail"] is False


def test_no_compare_base_keeps_the_old_red(repo, split_gate):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")

    assert split_gate("--no-compare-base") == 1
    assert split_gate.runs() == "h"
    assert "preexisting" not in split_gate.receipt()


def test_the_base_worktree_is_removed_after_the_run(repo, split_gate):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    split_gate()

    listed = _git(repo, "worktree", "list", "--porcelain")
    assert listed.count("worktree ") == 1, listed


def test_a_failed_remove_drops_only_its_own_worktree(
    repo, split_gate, tmp_path, monkeypatch, capsys
):
    """claunch-wuaup.1: no repository-wide ``git worktree prune`` as fallback.

    Another session's worktree whose directory is out of sight at that moment
    (here: renamed away) is exactly what a global prune would unregister. The
    fallback must leave it registered and still remove the base worktree.
    """
    other, away = tmp_path / "other-wt", tmp_path / "other-wt-away"
    _git(repo, "worktree", "add", "-q", "--detach", str(other), "master")
    other.rename(away)

    real_git = changed_tests._git
    calls = []

    def git(where, *args, **kw):
        calls.append(args)
        if args[:2] == ("worktree", "remove"):
            raise LookupError("simulated: remove refused")
        return real_git(where, *args, **kw)

    monkeypatch.setattr(changed_tests, "_git", git)
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    try:
        assert split_gate() == 0
    finally:
        away.rename(other)

    assert ("worktree", "prune") not in calls
    listed = _git(repo, "worktree", "list", "--porcelain")
    assert listed.count("worktree ") == 2, listed
    assert other.as_posix() in listed.replace("\\", "/"), listed
    assert not list((tmp_path / "scratch").glob("*-base-*"))
    assert "WARNING: the base worktree was not fully removed" not in (
        capsys.readouterr().err
    )


def test_the_base_cache_is_keyed_by_the_interpreter(repo, split_gate, monkeypatch):
    """A base verdict taken under one Python does not answer for another."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert split_gate() == 0
    assert split_gate.receipt()["base_cached"] is False

    monkeypatch.setattr(changed_tests, "interpreter_tag", lambda: "cpython-9.9.9-test")
    _write(repo, "src/pkg/mesh.py", "x = 3\n")
    assert split_gate() == 0

    assert split_gate.runs() == "hbhb"
    assert split_gate.receipt()["base_cached"] is False
    commit = _git(repo, "rev-parse", "master").strip()
    names = sorted(
        p.name
        for p in changed_tests.receipts_dir(repo, split_gate.receipts).glob(
            f"base-{commit}-*.json"
        )
    )
    assert len(names) == 2, names
    assert any(n.endswith("-cpython-9.9.9-test.json") for n in names), names


# --------------------------------------------------------------------------- #
# claunch-3j2lj.2: the base run asks only about the ids that failed here
# --------------------------------------------------------------------------- #
def test_the_base_runs_only_the_ids_that_failed_here(repo, split_gate):
    """The comparison asks one thing per failing id, so only those ids run.

    Before this the base ran the whole selection -- 634 to 1,293 s on the
    measured sample -- to answer for one or two failing ids.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _write(repo, "fails.txt", "tests/test_mesh.py::test_old\ntests/test_mesh.py::test_new\n")

    assert split_gate() == 1

    head, base = split_gate.command["calls"][0], split_gate.command["calls"][-1]
    assert head["files"] == ["tests/test_mesh.py"]
    assert base["files"] == ["tests/test_mesh.py::test_old"], (
        "test_new is not collected at the base, so it is not run there"
    )
    assert split_gate.command["collects"] == [
        {"modules": ["tests/test_mesh.py"], "with_tail": False}
    ]
    receipt = split_gate.receipt()
    assert receipt["base_scope"] == changed_tests.BASE_SCOPE_IDS
    assert receipt["preexisting"] == ["tests/test_mesh.py::test_old"]
    assert receipt["new_failures"] == ["tests/test_mesh.py::test_new"]
    base_receipt = json.loads(Path(receipt["base_receipt"]).read_text("utf-8"))
    assert base_receipt["scope"] == changed_tests.BASE_SCOPE_IDS
    assert base_receipt["requested"] == [
        "tests/test_mesh.py::test_new", "tests/test_mesh.py::test_old",
    ]
    assert base_receipt["not_collected"] == ["tests/test_mesh.py::test_new"]
    assert Path(receipt["base_receipt"]).name.startswith(
        f"base-{receipt['base_commit']}-ids-"
    )


def test_an_id_the_base_does_not_collect_counts_as_new(repo, split_gate, capsys):
    """A renamed parametrize id is not the base's id: no run there, so new."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _write(repo, "fails.txt", "tests/test_mesh.py::test_p[b]\n")

    assert split_gate() == 1

    assert split_gate.runs() == "h", "nothing was collected, so nothing ran"
    receipt = split_gate.receipt()
    assert receipt["new_failures"] == ["tests/test_mesh.py::test_p[b]"]
    assert receipt["preexisting"] == []
    out = capsys.readouterr().out
    assert "not collected at base" in out
    assert "  tests/test_mesh.py::test_p[b]" in out


def test_a_failing_id_that_passes_at_the_base_is_new(repo, split_gate):
    """The direction that would hide a regression: it must stay new."""
    _seed_on_base(repo, {"collected.txt": "tests/test_mesh.py::test_old\n"
                                           "tests/test_mesh.py::test_new\n"})
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _write(repo, "fails.txt", "tests/test_mesh.py::test_old\ntests/test_mesh.py::test_new\n")

    assert split_gate() == 1

    assert split_gate.command["calls"][-1]["files"] == [
        "tests/test_mesh.py::test_new", "tests/test_mesh.py::test_old",
    ]
    receipt = split_gate.receipt()
    assert receipt["new_failures"] == ["tests/test_mesh.py::test_new"]
    assert receipt["preexisting"] == ["tests/test_mesh.py::test_old"]


def test_a_cached_run_of_the_whole_selection_answers_an_id_question(
    repo, split_gate
):
    """The full-selection receipts already on disk are reused, not re-run."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    commit = _git(repo, "rev-parse", "master").strip()
    files = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))
    full = changed_tests.base_receipt_path(
        repo, commit, files, split_gate.receipts,
    )
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(json.dumps({
        "kind": "changed_tests_base", "commit": commit,
        "selection": sorted(files), "ran": sorted(files),
        "failed": ["tests/test_mesh.py::test_old"], "exit_code": 1,
    }), encoding="utf-8")

    assert split_gate() == 0

    assert split_gate.runs() == "h"
    receipt = split_gate.receipt()
    assert receipt["base_cached"] is True
    assert receipt["base_scope"] == changed_tests.BASE_SCOPE_SELECTION
    assert receipt["base_receipt"] == str(full)


def test_a_base_that_cannot_collect_runs_the_whole_selection(
    repo, split_gate, monkeypatch, capsys
):
    """No collection, no id list to trust: the comparison made before this."""
    monkeypatch.setattr(
        changed_tests, "build_collect_command",
        lambda modules, **_: [sys.executable, "-c", "raise SystemExit(2)"],
    )
    _write(repo, "src/pkg/mesh.py", "x = 2\n")

    assert split_gate() == 0

    assert split_gate.command["calls"][-1]["files"] == ["tests/test_mesh.py"]
    receipt = split_gate.receipt()
    assert receipt["base_scope"] == changed_tests.BASE_SCOPE_SELECTION
    assert receipt["preexisting"] == ["tests/test_mesh.py::test_old"]
    assert "could not collect at base" in capsys.readouterr().err


def test_a_full_run_still_runs_its_failing_ids_at_the_base(repo, split_gate):
    """``full`` selects the directory ``tests``; its ids still belong to it.

    Matching the module path for equality alone left every failing id of a
    ``full`` run outside ``["tests"]``: nothing ran at the base and every
    failure counted as new, where the run of the whole tree had split them.
    """
    # ``main --full`` queues for a sweep-class window, which a targeted pytest
    # session cannot grant ("a targeted parent grant cannot cover an exclusive
    # sweep"); the comparison is called with the selection ``full`` builds.
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    commit = _git(repo, "rev-parse", "master").strip()
    failing = ["tests/test_mesh.py::test_new", "tests/test_mesh.py::test_old"]

    split = changed_tests.compare_with_base(repo, commit, ["tests"], failing)

    assert split is not None
    assert split_gate.command["calls"][-1]["files"] == ["tests/test_mesh.py::test_old"]
    assert split_gate.command["collects"][-1]["modules"] == ["tests/test_mesh.py"]
    assert split["base_scope"] == changed_tests.BASE_SCOPE_IDS
    assert split["preexisting"] == ["tests/test_mesh.py::test_old"]
    assert split["new_failures"] == ["tests/test_mesh.py::test_new"]
    base_receipt = json.loads(Path(split["base_receipt"]).read_text("utf-8"))
    assert base_receipt["selection"] == ["tests"]
    assert base_receipt["not_collected"] == ["tests/test_mesh.py::test_new"]


def test_an_id_belongs_to_a_directory_selection_only_below_it():
    """``tests`` holds ``tests/test_x.py``; ``tests_extra/...`` is not under it."""
    present = ["tests"]
    assert changed_tests._in_selection("tests/test_x.py::test_a", present)
    assert changed_tests._in_selection("tests/web/test_y.py::test_b", present)
    assert not changed_tests._in_selection("tests_extra/test_z.py::test_c", present)
    # a subdirectory selection holds what is below it, nothing beside it
    assert changed_tests._in_selection("tests/web/test_y.py::test_b", ["tests/web/"])
    assert not changed_tests._in_selection("tests/test_x.py::test_a", ["tests/web"])
    assert not changed_tests._in_selection("tests/webx/test_y.py::t", ["tests/web"])
    # a file selection holds that module only
    assert changed_tests._in_selection(
        "tests/test_x.py::test_a", ["tests/test_x.py"]
    )
    assert changed_tests._in_selection("tests/test_x.py", ["tests/test_x.py"])
    assert not changed_tests._in_selection(
        "tests/test_x.py::test_a", ["tests/test_xy.py"]
    )


def test_a_failing_id_outside_the_selection_stays_new(repo, split_gate, capsys):
    """An id whose module the selection does not hold is not run at the base.

    It cannot be the base's failure of that selection, so it counts as new --
    the reading this gate gave before the directory rule, kept unchanged.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _write(repo, "fails.txt", "tests/test_mesh.py::test_old\ntests/test_elsewhere.py::test_x\n")

    assert split_gate() == 1

    assert split_gate.command["calls"][0]["files"] == ["tests/test_mesh.py"]
    assert split_gate.command["calls"][-1]["files"] == ["tests/test_mesh.py::test_old"]
    assert split_gate.command["collects"][-1]["modules"] == ["tests/test_mesh.py"]
    receipt = split_gate.receipt()
    assert receipt["preexisting"] == ["tests/test_mesh.py::test_old"]
    assert receipt["new_failures"] == ["tests/test_elsewhere.py::test_x"]
    base_receipt = json.loads(Path(receipt["base_receipt"]).read_text("utf-8"))
    assert base_receipt["not_collected"] == ["tests/test_elsewhere.py::test_x"]
    assert base_receipt["ran"] == ["tests/test_mesh.py"]
    assert "  tests/test_elsewhere.py::test_x" in capsys.readouterr().out


def test_another_set_of_failing_ids_is_another_base_run(repo, split_gate):
    """An id-only receipt answers for its ids, never for a different set."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert split_gate() == 0
    _write(repo, "fails.txt", "tests/test_mesh.py::test_old\ntests/test_mesh.py::test_new\n")

    assert split_gate() == 1

    assert split_gate.runs() == "hbhb"
    assert split_gate.receipt()["base_cached"] is False


def test_deselected_node_ids_reach_the_run_and_the_receipt(repo, split_gate, tmp_path):
    """What a hand-run pytest left nowhere is now in the receipt and its key."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    known = tmp_path / "known.txt"
    known.write_text(
        "# claunch-mli4r, Windows only\n"
        "tests/test_mesh.py::test_old  # fails on master too\n",
        encoding="utf-8",
    )

    assert split_gate("--known-failures", str(known), "--no-compare-base") == 0
    assert split_gate.command["deselect"] == ("tests/test_mesh.py::test_old",)

    receipt = split_gate.receipt(["tests/test_mesh.py::test_old"])
    assert receipt["deselected"] == ["tests/test_mesh.py::test_old"]
    assert receipt["known_failures"] == str(known)
    assert receipt["exit_code"] == 0

    tree = changed_tests.worktree_tree(repo)
    files = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))
    assert changed_tests.find_receipt(repo, tree, files, split_gate.receipts) is None, (
        "a run with a test left out must not answer for the full selection"
    )


# --------------------------------------------------------------------------- #
# claunch-23r7d.1: a module the change never touches, named on the command line
# --------------------------------------------------------------------------- #
def test_include_adds_a_module_the_change_does_not_reach(repo, capsys):
    """The tree axis is run because the workflow asks for it, not because a
    change selected it -- so the diff is the wrong place to learn it must run.

    Two rounds ran ``tests/test_tree_isolation.py`` by hand beside this gate
    for exactly that reason, and the numbers never reached a receipt
    (``claunch-23r7d``, ``claunch-23r7d.1``).
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")

    assert changed_tests.main(["--repo", str(repo), "--list"]) == 0
    assert "tests/test_unrelated.py" not in capsys.readouterr().out

    assert changed_tests.main(
        ["--repo", str(repo), "--list", "--include", "tests/test_unrelated.py"]
    ) == 0
    out = capsys.readouterr().out
    assert "2 test module(s) selected" in out
    assert "tests/test_unrelated.py" in out
    assert "1 of them named by --include" in out


# --------------------------------------------------------------------------- #
# claunch-hu29j: --only runs exactly the named modules, and says so
# --------------------------------------------------------------------------- #
def test_only_replaces_the_selection_and_keys_the_receipt_apart(repo, gate, capsys):
    """A re-measurement narrowed by the advance check runs just the modules
    that check named. The receipt's selection is that list, so it can never
    answer for the whole selection (the ``--check`` lookup of the full list
    finds nothing)."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    tree = changed_tests.worktree_tree(repo)
    derived = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))

    assert gate("--only", "tests/test_unrelated.py") == 0
    out = capsys.readouterr().out
    assert "narrowed: --only runs 1 module(s) instead of the" in out
    assert "1 test module(s) selected" in out

    narrow = ["tests/test_unrelated.py"]
    path = changed_tests.receipt_path(repo, tree, narrow, gate.receipts)
    assert json.loads(path.read_text(encoding="utf-8"))["selection"] == narrow
    assert changed_tests.find_receipt(repo, tree, derived, gate.receipts) is None


def test_only_refuses_a_missing_module_and_the_full_suite(repo, gate, capsys):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate("--only", "tests/test_nope.py") == changed_tests.CANNOT_TELL
    assert gate("--only", "tests/test_unrelated.py", "--full") == changed_tests.CANNOT_TELL
    assert gate.runs() == 0
    assert "--full runs the suite" in capsys.readouterr().out


def test_a_missing_include_fails_before_anything_runs(repo, gate, capsys):
    """A selection quietly smaller than what was asked for is the false green
    this file is about: the caller would read the run as covering the module
    it named, and nothing would say otherwise."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")

    assert gate("--include", "tests/test_nope.py") == changed_tests.CANNOT_TELL
    assert gate.runs() == 0
    out = capsys.readouterr().out
    assert "tests/test_nope.py" in out
    assert "not a file in this checkout" in out


def test_an_include_outside_the_checkout_is_refused(repo, gate):
    """``--include ../elsewhere.py`` would run a file this receipt says
    nothing about."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")

    assert gate("--include", "../elsewhere.py") == changed_tests.CANNOT_TELL
    assert gate("--include", "/etc/hostname") == changed_tests.CANNOT_TELL
    assert gate.runs() == 0


def test_an_included_module_is_in_the_receipt_and_its_key(repo, gate, capsys):
    """The widened selection is the one the receipt speaks for, so a narrower
    run can never answer for it (``claunch-p5n``)."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    assert gate.runs() == 1

    tree = changed_tests.worktree_tree(repo)
    derived = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))
    assert gate("--include", "tests/test_unrelated.py") == 0
    assert gate.runs() == 2, "a wider selection is a different verdict, so it runs"

    widened = sorted(derived + ["tests/test_unrelated.py"])
    path = changed_tests.receipt_path(repo, tree, widened, gate.receipts)
    receipt = json.loads(path.read_text(encoding="utf-8"))
    assert receipt["selection"] == widened
    assert receipt["included"] == ["tests/test_unrelated.py"]
    assert receipt["deselected"] == []
    assert path != changed_tests.receipt_path(repo, tree, derived, gate.receipts)
    assert changed_tests.find_receipt(repo, tree, derived, gate.receipts) is not None
    assert changed_tests.find_receipt(repo, tree, widened, gate.receipts) is not None

    # The reviewer's door reads the same list, so --check answers for the
    # widened selection and abstains for the diff-only one.
    assert gate("--check", "--include", "tests/test_unrelated.py") == 0
    assert gate.runs() == 2
    assert "named by --include" in capsys.readouterr().out


def test_an_include_the_diff_already_reached_is_not_said_to_be_underived(repo, gate, capsys):
    """Naming a module the diff already found adds nothing, so the gate must
    not tell the reader it was not derived from the change -- that reader goes
    looking for a change behind it and there is none (``claunch-23r7d.1.1``).

    Found by the peer review of ``claunch-23r7d.1``: the wording and the
    receipt agreed with each other and not with the selection.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    derived = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))
    assert derived, "this test needs the diff to select something"
    overlap = derived[0]

    assert gate("--include", overlap) == 0
    out = capsys.readouterr().out
    assert "not derived from the change" not in out, out
    assert "named by --include" not in out, out

    tree = changed_tests.worktree_tree(repo)
    path = changed_tests.receipt_path(repo, tree, derived, gate.receipts)
    receipt = json.loads(path.read_text(encoding="utf-8"))
    assert receipt["selection"] == derived
    assert receipt["included"] == [], (
        "the diff reached this module, so it is not a command-line addition"
    )
    # The union is the same list, so the key did not move: a receipt written
    # before this change answers for the run after it.
    assert receipt["selection"] == sorted(set(derived) | {overlap})


def test_an_include_beside_one_the_diff_reached_names_only_the_new_one(repo, gate, capsys):
    """Both kinds on one command line: the receipt's ``included`` is the part
    the diff could not reach, and the printed count says the same. The
    selection is the union of both, unchanged."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    derived = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))
    assert derived, "this test needs the diff to select something"
    overlap = derived[0]
    fresh = "tests/test_unrelated.py"
    assert fresh not in derived

    assert gate("--include", overlap, "--include", fresh) == 0
    out = capsys.readouterr().out
    assert "1 of them named by --include" in out, out
    assert fresh in out

    tree = changed_tests.worktree_tree(repo)
    widened = sorted(set(derived) | {fresh})
    path = changed_tests.receipt_path(repo, tree, widened, gate.receipts)
    receipt = json.loads(path.read_text(encoding="utf-8"))
    assert receipt["selection"] == widened
    assert receipt["included"] == [fresh]


def test_a_receipt_answers_even_with_a_field_this_build_does_not_know(repo, gate):
    """The receipt is a format more than one build reads, so a field added to
    it must not make a reader blind to the receipt (leader, ``claunch-23r7d.1``).

    ``find_receipt``/``receipt_passes`` here and ``sweep.is_green`` ask for the
    fields they judge and pass over the rest; ``merge_ready`` and
    ``delayed_sweep`` read sweep receipts and the sweep job queue, not this
    file. This pins that for ``included`` and for a field nobody has written.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate() == 0
    assert gate.runs() == 1

    tree = changed_tests.worktree_tree(repo)
    files = changed_tests.select(repo, changed_tests.changed_paths(repo, "master"))
    path = changed_tests.receipt_path(repo, tree, files, gate.receipts)
    receipt = json.loads(path.read_text(encoding="utf-8"))
    receipt.pop("included")            # a receipt written before this field
    receipt["some_field_from_a_later_build"] = {"shape": ["nobody", "knows"]}
    path.write_text(json.dumps(receipt), encoding="utf-8")

    assert changed_tests.find_receipt(repo, tree, files, gate.receipts) is not None
    assert gate() == 0
    assert gate.runs() == 1, "it stood on the receipt instead of re-running"


#: The receipt's keys before ``skips`` was added (claunch-1b2d7.1), before
#: ``included`` was (claunch-23r7d.1), and before ``tail_excluded`` /
#: ``tail_counts`` were (claunch-swoah); a run with no comparison and a
#: readable ``HEAD`` writes exactly these plus ``skips``.
_RECEIPT_KEYS = {
    "kind", "tree", "selection", "base", "repo", "command", "exit_code",
    "counts", "failures", "session", "basetemp", "workers", "window",
    "started_at", "finished_at", "seconds", "deselected", "included",
    "known_failures", "commit", "tail_excluded", "tail_counts", "browser",
    # The directory the tool stood in, beside ``repo`` (claunch-sav1d).
    "cwd",
}
#: claunch-va4j5's fields: why the selection is what it is, and per-module time.
_WHY_KEYS = {"changed_paths", "selection_rules", "module_seconds"}
#: claunch-dy7ze: tests this change added or edited that ran past the threshold.
_SLOW_KEYS = {"slow_new_tests"}


def test_the_receipt_names_each_skipped_node_and_its_reason(repo, tmp_path, monkeypatch):
    """``-rs`` would fold both cases into one ``SKIPPED [2] ...:3`` line."""
    monkeypatch.delenv(changed_tests.SLOW_TEST_ENV, raising=False)
    _write(repo, "tests/test_skip.py", (
        "import pytest\n"
        "@pytest.mark.parametrize('h', ['a.cjs', 'b.cjs'])\n"
        "def test_harness(h):\n"
        "    pytest.skip('Playwright is not installed (or not on NODE_PATH)')\n"
        "def test_ok():\n"
        "    pass\n"
    ))
    basetemp = tmp_path / "bt"
    cmd = [sys.executable, "-m", "pytest", "tests/test_skip.py", "-q",
           "-p", "no:cacheprovider", f"--basetemp={basetemp}"]
    receipts = tmp_path / "receipts"
    files = ["tests/test_skip.py"]

    code = changed_tests.run_and_record(repo, files, cmd, "t" * 40, "master", receipts)

    assert code == 0
    receipt = json.loads(changed_tests.receipt_path(
        repo, "t" * 40, files, receipts).read_text(encoding="utf-8"))
    reason = "Playwright is not installed (or not on NODE_PATH)"
    assert receipt["skips"] == [
        {"nodeid": "tests/test_skip.py::test_harness[a.cjs]", "reason": reason},
        {"nodeid": "tests/test_skip.py::test_harness[b.cjs]", "reason": reason},
    ]
    assert set(receipt) - _RECEIPT_KEYS == {"skips", "reuse", "variant", *_WHY_KEYS, *_SLOW_KEYS}
    assert receipt["module_seconds"].keys() == {"tests/test_skip.py"}
    assert receipt["changed_paths"] is None and receipt["selection_rules"] is None
    assert receipt["command"] == cmd, "the junit request rides in the environment"
    assert receipt["counts"] == {"passed": 1, "skipped": 2}
    assert str(basetemp) not in json.dumps(receipt["skips"])
    # The module is new (untracked). Its two skipped cases timed nothing, so
    # only test_ok is checked, and test_harness is unseen.
    assert receipt["slow_new_tests"] == {
        "threshold_seconds": changed_tests.SLOW_TEST_SECONDS, "checked": 1,
        "functions": 2, "unseen": ["tests/test_skip.py::test_harness"],
        "unseen_cases": None, "base_commit": None, "tests": [],
    }


def test_a_new_test_over_the_threshold_is_listed_and_the_run_stays_green(
    repo, tmp_path, capsys
):
    """claunch-dy7ze: display only. ``slow_seconds`` below zero lists every
    changed case without a test having to spend real seconds."""
    _write(repo, "tests/test_mesh.py", "def test_edited():\n    pass\n")
    _write(repo, "tests/test_new.py", "def test_fresh():\n    pass\n")
    basetemp = tmp_path / "bt"
    cmd = [sys.executable, "-m", "pytest", "tests/test_mesh.py", "tests/test_new.py",
           "tests/test_unrelated.py", "-q", "-p", "no:cacheprovider", f"--basetemp={basetemp}"]
    receipts = tmp_path / "receipts"
    files = ["tests/test_mesh.py", "tests/test_new.py", "tests/test_unrelated.py"]

    code = changed_tests.run_and_record(
        repo, files, cmd, "s" * 40, "master", receipts, slow_seconds=-1.0)

    assert code == 0
    receipt = json.loads(changed_tests.receipt_path(
        repo, "s" * 40, files, receipts).read_text(encoding="utf-8"))
    slow = receipt["slow_new_tests"]
    assert slow["threshold_seconds"] == -1.0 and slow["checked"] == 2
    assert {(t["nodeid"], t["change"]) for t in slow["tests"]} == {
        ("tests/test_mesh.py::test_edited", "added"),
        ("tests/test_new.py::test_fresh", "added"),
    }
    out = capsys.readouterr().out
    assert "tests/test_new.py::test_fresh" in out.split("SLOW NEW TESTS", 1)[1]


@pytest.mark.parametrize("mode,known", [("minimal", True), ("failed-only", False)])
def test_a_failed_only_remote_report_files_times_and_skips_as_unknown(
    repo, tmp_path, monkeypatch, mode, known
):
    """claunch-i5bqz.44: a pool worker that sent only the failed testcases
    gave no times and no skips; the receipt says so with null, not with 0 or
    an empty list. A ``minimal`` report carries both."""
    monkeypatch.delenv(changed_tests.SLOW_TEST_ENV, raising=False)
    junit = tmp_path / "junit.xml"
    junit.write_text(
        '<testsuite><testcase classname="tests.test_mesh" file="tests/test_mesh.py" '
        'name="test_a" time="0.5"/><testcase classname="tests.test_mesh" '
        'file="tests/test_mesh.py" name="test_b" time="0.25"><skipped type="pytest.skip" '
        'message="no network"/></testcase></testsuite>', encoding="utf-8")
    remote = {"exit_code": 0, "output": "2 passed\n", "machine": "pool:w", "platform": "linux",
              "tree": "r" * 40, "junit_mode": mode, "duration": 1.0,
              "window_result": {"outcome": "passed", "exit_code": 0}}
    receipts = tmp_path / "receipts"
    files = ["tests/test_mesh.py"]
    code = changed_tests.run_and_record(
        repo, files, [sys.executable, "-m", "pytest", "tests/test_mesh.py"], "r" * 40,
        "master", receipts, remote=remote, remote_junit=junit)
    assert code == 0
    receipt = json.loads(changed_tests.receipt_path(
        repo, "r" * 40, files, receipts).read_text(encoding="utf-8"))
    assert receipt["remote"]["junit_mode"] == mode
    if known:
        assert receipt["module_seconds"] == {"tests/test_mesh.py": 0.75}
        assert receipt["skips"] == [
            {"nodeid": "tests/test_mesh.py::test_b", "reason": "no network"}]
    else:
        assert receipt["module_seconds"] is None and receipt["skips"] is None
        assert receipt["slow_new_tests"] is None


def test_a_run_without_a_basetemp_files_skips_as_unknown(repo, tmp_path):
    cmd = [sys.executable, "-c", "print('1 passed')"]
    receipts = tmp_path / "receipts"
    files = ["tests/test_mesh.py"]
    assert changed_tests.run_and_record(repo, files, cmd, "u" * 40, "master", receipts) == 0
    receipt = json.loads(changed_tests.receipt_path(
        repo, "u" * 40, files, receipts).read_text(encoding="utf-8"))
    assert receipt["skips"] is None
    assert receipt["module_seconds"] is None
    assert receipt["slow_new_tests"] is None
    assert set(receipt) - _RECEIPT_KEYS == {"skips", "reuse", "variant", *_WHY_KEYS, *_SLOW_KEYS}


def test_deselect_flag_reaches_the_real_pytest_command():
    cmd = changed_tests.build_command(
        ["tests/test_a.py"], basetemp="C:/t/x", deselect=("tests/test_a.py::t",)
    )
    assert cmd[cmd.index("--deselect") + 1] == "tests/test_a.py::t"


def test_the_base_run_keeps_this_trees_environment(tmp_path):
    """Same pytest, other source: ``--project`` names the vetted environment."""
    cmd = changed_tests._at_base(
        ["uv", "run", "--no-sync", "pytest", "tests/test_a.py"], tmp_path
    )
    assert cmd[:5] == ["uv", "run", "--no-sync", "--project", str(tmp_path)]
    assert cmd[5:] == ["pytest", "tests/test_a.py"]


def test_the_base_environment_puts_the_base_tree_first(tmp_path):
    """``pythonpath = src`` reaches pytest only; a child needs it on ``PYTHONPATH``.

    Prepended, so the base wins over the venv's editable install -- that
    install names this checkout, which is the tree the comparison is not
    about (claunch-3er6i.1).
    """
    where = tmp_path / "base worktree"
    env = changed_tests._base_environment(
        {"PYTHONPATH": "/elsewhere/src", "KEEP": "1"}, where
    )
    assert env["PYTHONPATH"].split(os.pathsep) == [
        str(where / "src"), "/elsewhere/src",
    ]
    assert env["KEEP"] == "1", "the rest of the environment is passed through"


def test_a_base_environment_without_an_empty_pythonpath_has_no_separator(
    tmp_path,
):
    env = changed_tests._base_environment({"PYTHONPATH": ""}, tmp_path)
    assert env["PYTHONPATH"] == str(tmp_path / "src")


def test_the_base_environment_is_a_copy_of_this_one_when_none_is_given(
    tmp_path, monkeypatch
):
    """``environment=None`` means ``os.environ``; the base run must not edit it."""
    monkeypatch.setenv("PYTHONPATH", "/prior/src")
    monkeypatch.setenv("BASE_ENV_MARKER", "kept")
    env = changed_tests._base_environment(None, tmp_path)
    assert env["PYTHONPATH"] == (
        str(tmp_path / "src") + os.pathsep + "/prior/src"
    )
    assert env["BASE_ENV_MARKER"] == "kept"
    assert os.environ["PYTHONPATH"] == "/prior/src", "no write-through"


_CHILD_IMPORT_STUB = """\
import pathlib, subprocess, sys
here = pathlib.Path.cwd().resolve()
probe = subprocess.run(
    [sys.executable, "-c",
     "import pkg.mesh, sys; sys.stdout.write(pkg.mesh.__file__)"],
    capture_output=True, text=True,
)
seen = pathlib.Path(probe.stdout or "").resolve()
if probe.returncode == 0 and seen.is_relative_to(here):
    print("1 passed")
    raise SystemExit(0)
last = (probe.stderr.strip().splitlines() or [""])[-1]
print("FAILED tests/test_mesh.py::test_child - AssertionError: " + last)
print("1 failed")
raise SystemExit(1)
"""
"""What a test that spawns ``sys.executable`` does, reduced to one question.

It passes only if the child imported the package from the directory the
outer pytest stands in -- which is the base worktree during a base run.
"""


def test_the_base_run_hands_a_spawned_child_the_base_tree(
    repo, tmp_path, monkeypatch
):
    """The measurement the base comparison claims to make, measured.

    Before ``_base_environment`` the pytest process read the base tree while
    the children it spawned read this checkout's editable install. A test
    like this one then failed at the base for a reason the branch caused,
    and the gate filed it as ``preexisting`` (claunch-3er6i.1).
    """
    monkeypatch.setenv("CLAUNCH_SCRATCH", str(tmp_path / "scratch"))
    monkeypatch.setattr(
        changed_tests,
        "build_command",
        lambda files, **_kwargs: [sys.executable, "-c", _CHILD_IMPORT_STUB],
    )
    base = _git(repo, "rev-parse", "master").strip()

    result = changed_tests.base_failures(
        repo, base, ["tests/test_mesh.py"], override=tmp_path / "receipts",
    )

    assert result is not None, "the base run must be measurable here"
    assert result["failed"] == [], result.get("command")
    assert result["exit_code"] == 0


@pytest.mark.parametrize(
    "line, nodeid",
    [
        ("FAILED tests/test_x.py::test_y - AssertionError: a - b", "tests/test_x.py::test_y"),
        ("FAILED tests/test_x.py::test_p[a b] - x", "tests/test_x.py::test_p[a b]"),
        ("ERROR tests/test_x.py - ImportError: no", "tests/test_x.py"),
        ("FAILED tests/test_x.py::test_z", "tests/test_x.py::test_z"),
    ],
)
def test_failed_nodeids_keep_the_id_and_drop_the_message(line, nodeid):
    assert changed_tests.failed_nodeids(f"...\n{line}\n1 failed\n") == [nodeid]


def test_failed_nodeids_ignore_captured_daemon_errors_and_deduplicate():
    # The same trigger exception appears in captured logging and the pytest
    # summary. Only the latter identifies a failed test (claunch-1pmux.1.3).
    nodeids = [f"tests/test_trigger.py::test_push[{i}]" for i in range(17)]
    output = "\n".join([
        "ERROR    claunch.daemon.cflow2.triggers:cflow2_triggers.py:1041 "
        "cflow2 trigger push of /isolated/work/w1@main failed",
        "ERROR unrelated.logger:worker.py:42 background job failed",
        *(f"FAILED {nodeid} - RuntimeError: trigger failed" for nodeid in nodeids),
        f"FAILED {nodeids[0]} - RuntimeError: repeated report",
    ])
    assert changed_tests.failed_nodeids(output) == nodeids


# -- sampling mode (claunch-ce872) -----------------------------------------


@pytest.fixture
def sampled_gate(repo, tmp_path, monkeypatch):
    """``main --sampling`` with stand-ins for collection and for pytest.

    Collection answers twenty node ids for each selected module; the stand-in
    run records its argv and, while ``fail`` names node ids, prints them as
    pytest's FAILED lines and exits 1 -- but only on a pass that ran them
    from an ``@argsfile`` (pass 1). A module-wide run (pass 2) passes unless
    ``fail_again`` is set.
    """
    log = tmp_path / "runs.jsonl"
    # ``tail`` is what collection answers for the promoted tail expression
    # (a list, or None for a collection that failed); ``picked`` gets each
    # pass-1 argsfile's node ids, read when the command is built.
    state = {"fail": [], "fail_again": False, "tail": [], "picked": [], "exprs": []}

    def collect(repo_, files, *, deselect=(), environment=None,
                expr=test_tiers.CORE_EXPR):
        state["exprs"].append(expr)
        if expr == test_tiers.PROMOTED_TAIL_EXPR:
            return None if state["tail"] is None else list(state["tail"])
        return [f"{f}::test_{i:02d}" for f in files for i in range(20)]

    def stub(files, *, basetemp=None, args=None, with_tail=False, **_):
        sampled = bool(args)
        if sampled:
            state["picked"].append(
                Path(args[0][1:]).read_text(encoding="utf-8").split()
            )
        lines = state["fail"] if (sampled or state["fail_again"]) else []
        body = (
            f"import json; open(r{str(log)!r}, 'a').write(json.dumps("
            f"{{'files': {list(files)!r}, 'args': {list(args or [])!r}, "
            f"'with_tail': {with_tail!r}}}) + '\\n'); "
            + "".join(f"print('FAILED {n} - AssertionError: boom'); " for n in lines)
            + ("print('1 failed'); raise SystemExit(1)" if lines else "print('1 passed')")
        )
        return [sys.executable, "-c", body]

    monkeypatch.setattr(changed_tests, "collect_nodeids", collect)
    monkeypatch.setattr(changed_tests, "build_command", stub)

    class Gate:
        receipts = tmp_path / "receipts"

        def __call__(self, *extra):
            return changed_tests.main(
                ["--repo", str(repo), "--base", "master", "--no-compare-base",
                 "--receipts", str(self.receipts), *extra]
            )

        def runs(self):
            if not log.exists():
                return []
            return [json.loads(l) for l in log.read_text().splitlines()]

    gate = Gate()
    gate.state = state
    return gate


def test_sampling_green_first_pass_is_the_verdict(repo, sampled_gate, capsys):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert sampled_gate("--sampling") == 0
    runs = sampled_gate.runs()
    assert len(runs) == 1 and runs[0]["args"][0].startswith("@")
    out = capsys.readouterr().out
    assert "mode    : sampling  (cli;" in out
    assert "first pass runs 6 of 20 test(s)" in out      # 1 + ceil(19 * 0.25)
    assert "first pass green" in out
    receipt = next(sampled_gate.receipts.rglob("*.json"))
    body = json.loads(receipt.read_text())
    assert body["variant"] == "sampling:0.25" and body["sample"]["picked"] == 6
    assert body["changed_paths"] == ["src/pkg/mesh.py"]
    assert body["selection_rules"] == {"tests/test_mesh.py": ["2"]}


def test_sampling_red_first_pass_expands_to_the_failed_node(repo, sampled_gate, capsys):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    sampled_gate.state["fail"] = ["tests/test_mesh.py::test_00"]
    assert sampled_gate("--sampling") == 0, "pass 2 is green, and is the verdict"
    first, second = sampled_gate.runs()
    assert first["args"] and not second["args"]
    assert "tests/test_mesh.py" in second["files"]
    out = capsys.readouterr().out
    assert "first pass red (1 failing node id(s))" in out
    found = changed_tests.find_receipt(
        repo, changed_tests.worktree_tree(repo), ["tests/test_mesh.py"],
        sampled_gate.receipts, (), "sampling:0.25",
    )
    assert found is not None and found["pass"] == 2
    assert found["first_pass_failures"] == ["tests/test_mesh.py::test_00"]
    assert found["changed_paths"] == ["src/pkg/mesh.py"], "pass 2 carries them too"


def test_pass_two_keeps_a_same_prefix_module_outside_the_selection_out(
    repo, sampled_gate, capsys
):
    """claunch-bq56v: a derived node's pass 2 stops at the selection.

    ``tests/test_mesh_other.py`` is in the ``mesh`` node by its prefix and is
    on the base, but nothing in this change selects it; before, a failure in
    ``tests/test_mesh.py`` ran it too.
    """
    _seed_on_base(repo, {"tests/test_mesh_other.py": "def test_unrelated():\n    pass\n"})
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    sampled_gate.state["fail"] = ["tests/test_mesh.py::test_00"]
    assert sampled_gate("--sampling") == 0
    _, second = sampled_gate.runs()
    assert second["files"] == ["tests/test_mesh.py"]
    assert "tests/test_mesh.py  [failed]" in capsys.readouterr().out
    found = changed_tests.find_receipt(
        repo, changed_tests.worktree_tree(repo), ["tests/test_mesh.py"],
        sampled_gate.receipts, (), "sampling:0.25",
    )
    assert found["pass"] == 2
    assert found["expanded_modules"] == ["tests/test_mesh.py"]
    assert found["expansion_rules"] == {"tests/test_mesh.py": "failed"}


def test_sampling_red_second_pass_fails_the_gate(repo, sampled_gate):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    sampled_gate.state["fail"] = ["tests/test_mesh.py::test_00"]
    sampled_gate.state["fail_again"] = True
    assert sampled_gate("--sampling") == 1
    assert len(sampled_gate.runs()) == 2


def test_a_sampled_green_is_not_reused_by_a_partial_run(repo, sampled_gate, capsys):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert sampled_gate("--sampling") == 0
    assert sampled_gate("--sampling") == 0
    assert len(sampled_gate.runs()) == 1, "the same mode stands on its receipt"
    assert sampled_gate("--no-sampling") == 0
    assert len(sampled_gate.runs()) == 2, "partial must not stand on a sampled green"
    assert sampled_gate("--check", "--no-sampling") == 0


def test_with_tail_turns_sampling_off(repo, sampled_gate):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert sampled_gate("--sampling", "--with-tail") == 0
    (run,) = sampled_gate.runs()
    assert not run["args"]


# -- a harness change keeps sampling (claunch-3j2lj.1) ----------------------
#
# The harness door used to turn sampling off: a promoted run ran its whole
# selection, and those runs were 73% of targeted time over 2026-11-12..26.
# Now it samples the core like any sampling run and adds the selection's own
# tail in full. ``--with-tail`` (above) is unchanged: a person's instruction
# for the whole selection.

_TAIL_IDS = ["tests/test_web_topology.py::test_browserless_slow"]


def _promoted_receipts(gate):
    return [json.loads(p.read_text(encoding="utf-8"))
            for p in sorted(gate.receipts.rglob("*.json"))]


def test_a_promoted_sampling_run_samples_and_runs_its_tail_in_full(repo, sampled_gate, capsys):
    _write_harness_change(repo)
    sampled_gate.state["tail"] = list(_TAIL_IDS)

    assert sampled_gate("--sampling") == 0
    (run,) = sampled_gate.runs()
    assert run["args"][0].startswith("@"), "a promoted sampling run is a sample"
    assert run["with_tail"] is True, "and its command lifts the tail"
    (picked,) = sampled_gate.state["picked"]
    assert set(_TAIL_IDS) <= set(picked), "every tail test of the selection runs"
    assert len(picked) < 20 + len(_TAIL_IDS), "the core is sampled, not run whole"
    # The tail is asked of the selection's own files, under its own expression.
    assert sampled_gate.state["exprs"] == [test_tiers.CORE_EXPR, test_tiers.PROMOTED_TAIL_EXPR]
    out = capsys.readouterr().out
    assert "promoted:" in out and "tail test(s)" in out
    (receipt,) = _promoted_receipts(sampled_gate)
    assert receipt["variant"] == "sampling:0.25+tail"
    assert receipt["tail_reason"] == "harness"
    assert receipt["mode"] == "sampling" and receipt["pass"] == 1
    assert receipt["sample"]["tail"] == len(_TAIL_IDS)


def test_a_promoted_red_first_pass_expands_with_the_tail(repo, sampled_gate):
    _write_harness_change(repo)
    sampled_gate.state["tail"] = list(_TAIL_IDS)
    sampled_gate.state["fail"] = ["tests/test_web_topology.py::test_00"]

    assert sampled_gate("--sampling") == 0, "pass 2 is green, and is the verdict"
    first, second = sampled_gate.runs()
    assert first["args"] and not second["args"]
    assert first["with_tail"] is True and second["with_tail"] is True
    found = [r for r in _promoted_receipts(sampled_gate) if r.get("pass") == 2]
    assert len(found) == 1 and found[0]["variant"] == "sampling:0.25+tail"


def test_a_promoted_run_whose_tail_cannot_be_collected_runs_the_whole_selection(
    repo, sampled_gate, capsys
):
    """No sample over a tail nobody could name: the whole selection, keyed ``tail``."""
    _write_harness_change(repo)
    sampled_gate.state["tail"] = None

    assert sampled_gate("--sampling") == 0
    (run,) = sampled_gate.runs()
    assert not run["args"] and run["with_tail"] is True
    (receipt,) = _promoted_receipts(sampled_gate)
    assert receipt["variant"] == test_tiers.TAIL_VARIANT
    assert receipt["sample"] is None and receipt["tail_reason"] == "harness"
    # And that whole-selection green answers the promoted sampling door.
    assert sampled_gate("--sampling") == 0
    assert len(sampled_gate.runs()) == 1, "the whole-selection green was stood on"
    assert sampled_gate("--check", "--sampling") == 0
    # The receipt says the selection under the variant its file is named for,
    # so the other runs filed under ``tail`` stand on it too (s7445-f-gsel-1,
    # th-378bc8: it used to record the run's ``sampling:<rate>+tail``).
    (path,) = sorted(sampled_gate.receipts.rglob("*.json"))
    assert path.stem.endswith("-" + receipt["reuse"]["selection"])
    assert sampled_gate("--sampling", "--with-tail") == 0
    assert sampled_gate("--no-sampling") == 0
    assert len(sampled_gate.runs()) == 1, "--with-tail and a promoted partial run stood on it"
    assert sampled_gate("--check", "--sampling", "--with-tail") == 0
    assert sampled_gate("--check", "--no-sampling") == 0


def test_a_with_tail_green_answers_a_promoted_sampling_run(repo, sampled_gate):
    """A ``--with-tail`` green (the whole selection with its tail) is a superset
    of a promoted sample: the promoted sampling door stands on it, and the
    receipt is compared under the variant it was filed under."""
    _write_harness_change(repo)
    sampled_gate.state["tail"] = list(_TAIL_IDS)

    assert sampled_gate("--sampling", "--with-tail") == 0
    (receipt,) = _promoted_receipts(sampled_gate)
    assert receipt["variant"] == test_tiers.TAIL_VARIANT
    assert sampled_gate("--sampling") == 0
    assert len(sampled_gate.runs()) == 1, "the --with-tail green was stood on"
    assert sampled_gate("--check", "--sampling") == 0
    assert [r["variant"] for r in _promoted_receipts(sampled_gate)] == [test_tiers.TAIL_VARIANT]


def test_the_list_of_a_promoted_sampling_run_collects_the_core_once(repo, sampled_gate, capsys):
    """``--list`` holds no window grant, so every collection queues for the
    test window by itself: the tail is named, not collected a second time."""
    _write_harness_change(repo)
    sampled_gate.state["tail"] = list(_TAIL_IDS)

    assert sampled_gate("--sampling", "--list") == 0
    assert sampled_gate.state["exprs"] == [test_tiers.CORE_EXPR]
    assert sampled_gate.runs() == [], "--list runs nothing"
    out = capsys.readouterr().out
    assert "first pass runs" in out
    assert "sampling: promoted -- the selection's tail tests" in out


def test_a_promoted_sample_and_a_promoted_whole_run_do_not_answer_for_each_other(
    repo, sampled_gate
):
    """The key condition of claunch-3j2lj.1, through ``--check``.

    A sampled green over a harness change must not stand for ``--with-tail``
    (the whole selection with its tail): different keys, and ``--check`` on
    the whole-selection door abstains. The other direction is allowed -- the
    whole selection is a superset of the sample -- and is asserted above.
    """
    _write_harness_change(repo)
    sampled_gate.state["tail"] = list(_TAIL_IDS)
    assert sampled_gate("--sampling") == 0
    assert sampled_gate("--check", "--sampling") == 0
    assert sampled_gate("--check", "--sampling", "--with-tail") == changed_tests.CANNOT_TELL
    assert sampled_gate("--check", "--no-sampling") == changed_tests.CANNOT_TELL

    assert sampled_gate("--sampling", "--with-tail") == 0
    assert len(sampled_gate.runs()) == 2, "the sample did not stand for the whole run"
    variants = sorted(r["variant"] for r in _promoted_receipts(sampled_gate))
    assert variants == ["sampling:0.25+tail", "tail"]


def test_full_mode_runs_the_suite_with_the_tail(repo, gate, monkeypatch, capsys):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    monkeypatch.setenv("CLAUNCH_TEST_MODE", "full")
    assert gate("--list") == 0
    out = capsys.readouterr().out
    assert "mode    : full  (env;" in out
    assert "running the whole suite" in out


def test_ci_without_a_mode_runs_full(repo, gate, monkeypatch, capsys):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    monkeypatch.delenv("CLAUNCH_TEST_MODE")
    monkeypatch.setenv("CI", "true")
    assert gate("--list") == 0
    assert "mode    : full  (ci;" in capsys.readouterr().out


# ── the tail, on the receipt and in the key (claunch-swoah) ──────────────────
#
# T0 and T1 leave the slow tail to the sweep, which on this repository's normal
# landing path never runs. Measured on claunch-q72iy's round: T0 answered 1123
# passed over a tree whose edited browser harness was red. These pin the three
# things that make that sentence impossible to read as a pass again -- the run
# promotes its own tail when the change reaches a harness, the receipt says
# whether the tail was left out and how much of it, and the two runs cannot
# share a receipt key.


def _write_harness_change(repo: Path) -> None:
    """A change that reaches a browser harness, in the fixture repository.

    Two files, because both halves are what make the promotion real: the
    harness itself, and the module ``EXPLICIT_GUARDS`` names as its guard. The
    fixture repo has neither, so a harness file alone selects nothing and the
    gate would return before building a command at all.
    """
    _write(repo, "tests/web/gateaside_browser.cjs", "// harness\n")
    _write(repo, "tests/test_web_topology.py", (
        "def test_browser_harness():\n"
        "    pass\n"
    ))


@pytest.fixture
def tail_gate(repo, tmp_path, monkeypatch):
    """``gate`` that also records whether the tail was lifted, and its key.

    The stub keeps the one part of the real command the receipt reads: the
    ``-m`` core expression. ``run_and_record`` decides ``tail_excluded`` by
    looking for it in the command, so a stub with no ``-m`` would make every
    run look promoted -- the assertion would then be about the stub.
    """
    tally = tmp_path / "runs.txt"
    seen = []
    body = f"open(r{str(tally)!r}, 'a').write('x'); print('1 passed')"

    def stub(files, *, basetemp=None, with_tail=False, **kwargs):
        seen.append({"files": list(files), "with_tail": with_tail})
        argv = [sys.executable, "-c", body]
        argv += ["-m", test_tiers.landing_expr(with_tail)]
        return argv

    monkeypatch.setattr(changed_tests, "build_command", stub)

    class Gate:
        receipts = tmp_path / "receipts"
        calls = seen

        def __call__(self, *extra):
            return changed_tests.main(
                ["--repo", str(repo), "--base", "master",
                 "--no-compare-base", "--receipts", str(self.receipts), *extra]
            )

        def receipt(self):
            # Not keyed by ``worktree_tree(repo)``: the stub appends to a file
            # inside the repo, so the tree hash after the run is not the one
            # the receipt was filed under. Take the one receipt by identity.
            found = sorted(self.receipts.rglob("*.json"))
            assert len(found) == 1, f"expected one receipt, found {found}"
            return json.loads(found[0].read_text(encoding="utf-8"))

        def keys(self):
            return sorted(p.name for p in self.receipts.rglob("*.json"))

    return Gate()


def test_a_harness_change_lifts_the_tail(repo, tail_gate, capsys):
    """The round that motivated this: edit a harness, and the run carries it.

    Without the promotion the tier still answers -- green, over the 296 tests
    left after the 86 that matter were removed. The printed line is asserted
    too: a reader of the log has to be able to see that this run was the
    exception, not infer it from an absent ``-m``.
    """
    _write_harness_change(repo)

    assert tail_gate() == 0
    assert tail_gate.calls[-1]["with_tail"] is True, tail_gate.calls
    assert "promoted:" in capsys.readouterr().out


def test_a_harness_change_owes_the_browser_job_and_never_runs_it(repo, tail_gate, capsys):
    """claunch-ry8in: the promotion lifts the tail minus ``browser``.

    The receipt records the browser tier as not run here and owed to the
    separate job, and the log says so; the command the real builder makes for
    this run still carries an ``-m`` that rejects the harnesses.
    """
    _write_harness_change(repo)

    assert tail_gate() == 0
    out = capsys.readouterr().out
    assert "browser: required, not run here: separate job" in out
    receipt = tail_gate.receipt()
    assert receipt["browser"] == {"run": False, "reason": "separate job",
                                  "required": True, "job": "tools/browser_job.py",
                                  "command": "uv run --no-sync python tools/browser_job.py"}


def test_the_listed_command_of_a_harness_change_keeps_the_browser_filter(repo, capsys):
    """The v9bpb entry path (claunch-ry8in): ``--list`` of a promoted run.

    That round pasted the ``--list`` output into ``claunch window run`` by
    hand, and the promoted command it printed had no ``-m`` at all, so 370
    modules ran with every harness in them. Real ``build_command`` here, no
    stub: the printed command must carry the lifted expression.
    """
    _write_harness_change(repo)

    assert changed_tests.main(
        ["--repo", str(repo), "--base", "master", "--list", "--mode", "partial"]
    ) == 0
    out = capsys.readouterr().out
    (line,) = [ln for ln in out.splitlines() if ln.startswith("$ ")]
    # Read as a shell would: the line is pasted into a shell by hand, so the
    # expression must survive as one argument.
    argv = shlex.split(line[2:])
    assert argv[argv.index("-m") + 1] == test_tiers.LIFTED_EXPR
    assert "browser: required, not run here: separate job" in out


def test_a_change_without_a_harness_records_the_browser_job_as_not_owed(repo, tail_gate, capsys):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")

    assert tail_gate() == 0
    assert "browser: required" not in capsys.readouterr().out
    receipt = tail_gate.receipt()
    assert receipt["browser"]["run"] is False
    assert receipt["browser"]["required"] is False


def test_with_tail_by_hand_still_leaves_the_browser_tier_out(repo, tail_gate):
    """``--with-tail`` is the hand-spelled promotion and gets the same ``-m``."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")

    assert tail_gate("--with-tail") == 0
    assert tail_gate.calls[-1]["with_tail"] is True
    receipt = tail_gate.receipt()
    assert receipt["command"][receipt["command"].index("-m") + 1] == test_tiers.LIFTED_EXPR
    assert receipt["browser"]["run"] is False


def test_a_change_that_reaches_no_harness_leaves_the_tail_alone(repo, tail_gate, capsys):
    """The other half, and the reason this is a selection rule: no free cost."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")

    assert tail_gate() == 0
    assert tail_gate.calls[-1]["with_tail"] is False, tail_gate.calls
    assert "promoted:" not in capsys.readouterr().out


def test_the_receipt_says_whether_the_tail_was_left_out(repo, tail_gate):
    """Two contrasting receipts: the field is a fact about the run, not a constant."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert tail_gate() == 0
    core_only = tail_gate.receipt()
    assert core_only["tail_excluded"] is True
    assert core_only["variant"] == ""

    _write_harness_change(repo)
    assert tail_gate() == 0
    bodies = [json.loads(p.read_text(encoding="utf-8"))
              for p in tail_gate.receipts.rglob("*.json")]
    promoted = [r for r in bodies if r["variant"] == "tail"]
    assert len(promoted) == 1, [r["variant"] for r in bodies]
    assert promoted[0]["tail_excluded"] is False


def test_a_promoted_run_and_a_core_run_do_not_share_a_receipt_key(repo, tail_gate):
    """The defect this closes: same selection, two different answers.

    Both cells of the old key were ``""``, so a run that lifted the tail filed
    its green under the name of the core-only run it exists to be the exception
    to -- and each silently answered for the other on the next ``--check``.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert tail_gate() == 0
    assert tail_gate() == 0
    assert len(tail_gate.keys()) == 1, "the second core run stood on the first's receipt"

    # The same selection with the tail lifted is a different answer, so it
    # gets a different key. ``--with-tail`` is the hand-spelled form of what
    # the promotion does on its own.
    assert tail_gate("--with-tail") == 0
    core, tailed = tail_gate.keys()
    assert core != tailed, (
        "the variant is hashed into the selection key, so two different "
        "answers to one tree must land on two file names"
    )
    (tailed_path,) = [p for p in tail_gate.receipts.rglob("*")
                      if p.is_file() and p.name == tailed]
    body = json.loads(tailed_path.read_text(encoding="utf-8"))
    assert body["variant"] == "tail"
    assert body["tail_excluded"] is False


def test_the_variant_keeps_the_mode_identity_it_had(repo, sampled_gate):
    """``sampling`` keeps its rate whenever it is still a sample (claunch-ce872).

    Overwriting the variant with the tail would let a sampled green answer for
    a run of everything, which is the failure ``selection_key`` exists to make
    impossible.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert sampled_gate("--sampling") == 0
    tree = changed_tests.worktree_tree(repo)
    (path,) = sorted(sampled_gate.receipts.rglob(f"{tree}-*.json"))
    sampled = json.loads(path.read_text(encoding="utf-8"))
    assert sampled["variant"].startswith("sampling:"), sampled["variant"]


def test_full_mode_keeps_its_variant_and_reports_no_excluded_tail(repo, gate, monkeypatch):
    """``full`` already means "tail included", so its key must not move.

    Asserted as a unit on :func:`receipt_variant`: a real full run inside this
    suite would queue for a sweep-class window that a targeted pytest session
    cannot grant, which is a different failure from the one under test.
    """
    ct = changed_tests
    assert ct.receipt_variant("full", "full", True) == "full"
    assert ct.receipt_variant("partial", "", False) == ""
    assert ct.receipt_variant("partial", "", True) == "tail"
    assert ct.receipt_variant("sampling", "sampling:0.3", False) == "sampling:0.3"
    assert ct.receipt_variant("sampling", "sampling:0.3", True) == "sampling:0.3+tail", (
        "a harness-promoted sampling run is still a sample (claunch-3j2lj.1); "
        "its key must not be the promoted-whole 'tail'"
    )
    assert ct.receipt_variant("sampling", "", True) == "tail", (
        "--with-tail turns sampling off: main leaves mode_variant empty, and "
        "the run is the whole selection with its tail"
    )


def _stub_collection(monkeypatch, stdout="86/382 tests collected", code=0):
    """Replace the counter's spawn, and record the command it was given."""
    monkeypatch.setattr(changed_tests, "count_tail_tests", _REAL_COUNT_TAIL_TESTS)
    seen = []
    real = changed_tests.subprocess.run

    class Done:
        returncode = code
        stderr = ""

        def __init__(self, out):
            self.stdout = out

    def fake(argv, **kwargs):
        if "--collect-only" in argv:
            seen.append(list(argv))
            return Done(stdout)
        return real(argv, **kwargs)

    monkeypatch.setattr(changed_tests.subprocess, "run", fake)
    return seen


def test_a_collection_that_fails_is_unknown_not_zero(repo, tail_gate, monkeypatch):
    """``tail_counts: 0`` and ``tail_counts: null`` are different statements.

    The whole point of the field is that a reader can trust "nothing was left
    out". A collection that died would read as ``0`` if the caller folded the
    two together, and the field would then assert the false half of exactly
    this issue -- a green that says the tail was not skipped when nobody
    measured whether it was.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _stub_collection(monkeypatch, stdout="collection exploded", code=3)
    assert tail_gate() == 0, "a broken count must not fail the run"
    assert tail_gate.receipt()["tail_counts"] is None


def test_a_count_that_cannot_be_parsed_is_unknown_not_zero(repo, tail_gate, monkeypatch):
    """Exit 0 with an unreadable line is also "no answer", not "none skipped"."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _stub_collection(monkeypatch, stdout="something else entirely")
    assert tail_gate() == 0
    assert tail_gate.receipt()["tail_counts"] is None


def test_the_tail_count_counts_the_receipts_own_selection(repo, tail_gate, monkeypatch):
    """The count is of ``selection``, not of the argv a run happened to use.

    Measured on a real sampled run: the argv is an ``@argsfile`` of core node
    ids, so counting it answered 0 for a 16-module selection whose topology
    module alone holds every browser harness. The receipt then said
    ``tail_excluded: true, tail_counts: 0`` -- two true-looking fields that
    together read as "nothing was skipped".
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    seen = _stub_collection(monkeypatch)
    assert tail_gate() == 0
    assert tail_gate.receipt()["tail_counts"] == 86
    (cmd,) = seen
    assert "tests/test_mesh.py" in cmd, "the count names the selection's modules"
    assert test_tiers.TAIL_MARKER in cmd
    assert test_tiers.CORE_EXPR not in cmd, "counting the core would report the tail as 0"
    assert not any(a.startswith("@") for a in cmd), "never the run's argsfile"


def test_a_sampled_run_still_counts_its_whole_selection(repo, sampled_gate, monkeypatch):
    """A sample narrows the argv; it does not narrow what the receipt covers."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    seen = _stub_collection(monkeypatch, stdout="7/20 tests collected")
    assert sampled_gate("--sampling") == 0
    tree = changed_tests.worktree_tree(repo)
    (path,) = sorted(sampled_gate.receipts.rglob(f"{tree}-*.json"))
    receipt = json.loads(path.read_text(encoding="utf-8"))
    assert receipt["tail_counts"] == 7
    (cmd,) = seen
    assert not any(a.startswith("@") for a in cmd), (
        "the counting run names the modules, not the sample's argsfile"
    )


def test_the_core_expression_is_not_left_on_the_counting_command(repo, monkeypatch):
    """What the real ``collect_without_core_filter`` does with that command."""
    cmd = changed_tests.build_command(["tests/test_mesh.py"], basetemp="b")
    stripped = changed_tests.collect_without_core_filter(cmd)
    assert test_tiers.CORE_EXPR not in stripped
    counting = list(stripped)
    counting[-2:-2] = ["-m", test_tiers.TAIL_MARKER]
    assert test_tiers.TAIL_MARKER in counting
    assert test_tiers.CORE_EXPR not in counting


def test_the_tail_count_reads_the_first_number_of_the_collected_line():
    """``86/382 tests collected``: the tail is 86, not 382.

    Read by :func:`count_tail_tests` off real output; asserted here on the
    string because the function needs a pytest to spawn and this is the half
    that a wrong pattern gets wrong.
    """
    import re
    pattern = r"(\d+)(?:/\d+)?\s+tests?\s+collected"
    assert re.search(pattern, "86/382 tests collected (296 deselected) in 0.07s").group(1) == "86"
    assert re.search(pattern, "91 tests collected in 1.2s").group(1) == "91"


def test_the_tail_count_survives_a_real_pytest(tmp_path, monkeypatch):
    """The half the other two tests leave out: the spawn and the parse together.

    They pin the command's shape and the pattern separately, so a change that
    broke the join between them -- a flag the counter adds landing in the
    wrong place, a ``-q`` doubling somewhere else -- would pass both. This
    runs one real module through :func:`count_tail_tests` and reads the number
    back. It is a few tenths of a second: one module, three tests, collection
    only.

    ``PYTHONPATH`` is *prepended* to, not replaced (claunch-unah0). A managed
    session's environment names a pytest plugin in ``PYTEST_PLUGINS``
    (``claunch_window_guard``, ``window_enforce.apply``) and puts its
    directory on ``PYTHONPATH``; overwriting the variable left the spawned
    pytest unable to import the plugin it was told to load, so it ended with
    exit 4 and the count came back None -- on master, in every managed
    session, since the guard landed (e97a3ef1d).
    """
    if shutil.which("uv") is None:
        pytest.skip("uv is not on PATH: count_tail_tests spawns `uv run`")
    repo = tmp_path / "tiny"
    repo.mkdir()
    (repo / "tests").mkdir()
    (repo / "tests" / "test_tiny.py").write_text(
        "import pytest\n"
        "@pytest.mark.browser\n"
        "def test_slow_one():\n"
        "    pass\n"
        "@pytest.mark.browser\n"
        "def test_slow_two():\n"
        "    pass\n"
        "def test_fast():\n"
        "    pass\n",
        encoding="utf-8",
    )
    (repo / "pytest.ini").write_text(
        "[pytest]\n"
        "markers =\n"
        "    browser: runs a browser harness\n"
        "    slow_tail: the tier leaves it to the sweep\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        changed_tests, "build_command",
        lambda files, **kw: [sys.executable, "-m", "pytest", *files, "-q"],
    )
    inherited = os.environ.get("PYTHONPATH")
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join([str(tmp_path), inherited]) if inherited else str(tmp_path),
    )

    # The three tests carry the marker but not the promoted ``slow_tail`` one
    # -- that is ``tests/conftest.py``'s job in the real suite, and this
    # throwaway repo has no conftest. So the count here selects on the source
    # marker directly, which is what ``is_tail`` reads too.
    monkeypatch.setattr(changed_tests.test_tiers, "TAIL_MARKER", "browser")
    count = _REAL_COUNT_TAIL_TESTS(repo, ["tests/test_tiny.py"])
    assert count == 2, count
    # The counter sets PYTHONDONTWRITEBYTECODE: collection imports the module,
    # and bytecode written into the measured tree moves the receipt's tree
    # hash (37 tests went red the one time it did).
    assert not list(repo.rglob("__pycache__")), (
        "count_tail_tests wrote bytecode into the tree it measures"
    )


def _tail_count_files() -> list:
    return ["tests/test_mesh.py", "tests/test_deploy_check.py"]


def test_a_tail_count_is_remembered_for_the_tree_it_measured(repo, monkeypatch, capsys):
    """claunch-mtfcz: the second call over the same key collects nothing.

    Collection imports the whole selection, and on a full one it measured
    80.5 s of a 114.9 s process (s7445-f, 2026-11-28) -- paid once per gate
    run for a number the tree, the selection, the expression and the
    deselections already determine. The second call must answer from what
    the first filed, and the log must say so: "no collection pass" is the
    evidence a reader of the gate log can check without a timer.
    """
    seen = _stub_collection(monkeypatch)
    files = _tail_count_files()

    first = changed_tests.count_tail_tests(repo, files)
    second = changed_tests.count_tail_tests(repo, files)

    assert first == second == 86
    assert len(seen) == 1, f"the second call collected again: {seen}"
    assert "no collection pass" in capsys.readouterr().out
    key = changed_tests.tail_count_key(
        changed_tests.worktree_tree(repo), files, test_tiers.TAIL_MARKER
    )
    path = changed_tests.tail_count_cache_path(repo, key)
    assert path.is_file(), "nothing was remembered under the key it measured"
    assert json.loads(path.read_text(encoding="utf-8"))["count"] == 86
    assert not list(path.parent.glob("*.tmp")), (
        "a partial write was left beside the entry"
    )


def test_a_count_is_measured_again_when_any_part_of_its_key_moves(repo, monkeypatch):
    """Selection, deselection and tree each make it a different question.

    Reusing here is the failure the cache is allowed to have once and never:
    a count measured for two modules answering for one, or a count measured
    before an edit answering after it. The expression is the fourth part and
    is tested at the record level below, since this function holds it
    constant.
    """
    seen = _stub_collection(monkeypatch)
    files = _tail_count_files()

    changed_tests.count_tail_tests(repo, files)
    changed_tests.count_tail_tests(repo, files[:1])
    changed_tests.count_tail_tests(
        repo, files, deselect=("tests/test_mesh.py::test_x",)
    )
    _write(repo, "tests/test_mesh.py", "x = 2\n")
    changed_tests.count_tail_tests(repo, files)

    assert len(seen) == 4, f"a changed key answered from the earlier count: {seen}"


def test_a_remembered_count_answers_only_for_its_own_key(tmp_path):
    """The record's body is checked part by part, not trusted from its name."""
    key = changed_tests.tail_count_key(
        "abc123", ["tests/test_x.py"], test_tiers.TAIL_MARKER
    )
    path = tmp_path / "count.json"
    changed_tests.write_tail_count(path, key, 86, seconds=0.4)

    assert changed_tests.read_tail_count(path, key) == 86
    for other in (
        changed_tests.tail_count_key(
            "def456", ["tests/test_x.py"], test_tiers.TAIL_MARKER
        ),
        changed_tests.tail_count_key(
            "abc123", ["tests/test_y.py"], test_tiers.TAIL_MARKER
        ),
        changed_tests.tail_count_key(
            "abc123", ["tests/test_x.py"], "slow_tail and not browser"
        ),
        changed_tests.tail_count_key(
            "abc123", ["tests/test_x.py"], test_tiers.TAIL_MARKER,
            deselect=("tests/test_x.py::test_a",),
        ),
    ):
        assert changed_tests.read_tail_count(path, other) is None, other


def test_a_half_written_or_foreign_record_is_no_answer(tmp_path):
    """A partial write, another kind of record, or a non-count is not 0."""
    key = changed_tests.tail_count_key(
        "abc123", ["tests/test_x.py"], test_tiers.TAIL_MARKER
    )
    path = tmp_path / "count.json"
    path.write_text('{"kind": "tail_count", "tree": "ab', encoding="utf-8")
    assert changed_tests.read_tail_count(path, key) is None
    path.write_text(json.dumps({"kind": "changed_tests", "count": 86}), encoding="utf-8")
    assert changed_tests.read_tail_count(path, key) is None
    record = {"kind": changed_tests.TAIL_COUNT_KIND, **key, "count": None}
    path.write_text(json.dumps(record), encoding="utf-8")
    assert changed_tests.read_tail_count(path, key) is None


def test_the_receipts_tail_count_is_the_same_whether_measured_or_remembered(
    repo, tail_gate, monkeypatch
):
    """Measured first, then read from the record: the receipt says one number.

    This is the contract the receipt reader depends on -- ``tail_counts``
    means the same thing on a cold and a warm cache, so a green filed before
    the cache and a green filed after it are comparable.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    seen = _stub_collection(monkeypatch)

    assert tail_gate() == 0
    receipt = tail_gate.receipt()
    assert receipt["tail_counts"] == 86
    assert len(seen) == 1

    again = changed_tests.count_tail_tests(
        repo, receipt["selection"], tree=receipt["tree"]
    )
    assert again == receipt["tail_counts"]
    assert len(seen) == 1, "the remembered count collected again"


def test_the_tail_reason_names_each_of_its_four_doors():
    """All four, unit-level: three of them are unreachable from ``main`` here.

    A ``full`` run needs a sweep-class window this suite cannot grant, and a
    promoted run and a forced one differ only in which branch was taken. When
    the ``full`` branch was inline, deleting it left all 212 tests green --
    the branch had no test at all. Hence a pure function with one assertion
    per door, and one on the order between them.
    """
    ct = changed_tests
    assert ct.tail_reason_for("fallback", forced=False, promotes=False) is None
    assert ct.tail_reason_for("fallback", forced=True, promotes=False) == "--with-tail"
    assert ct.tail_reason_for("fallback", forced=False, promotes=True) == "harness"
    assert ct.tail_reason_for("full", forced=False, promotes=False) == "full"
    # Order, said apart from the doors: a person's --with-tail outranks the
    # gate's own promotion, and full outranks both because the whole suite is
    # every test whether or not anything asked for the tail.
    assert ct.tail_reason_for("fallback", forced=True, promotes=True) == "--with-tail"
    assert ct.tail_reason_for("full", forced=True, promotes=True) == "full"


def test_the_receipt_says_how_the_tail_was_lifted(repo, tail_gate):
    """``tail_excluded: false`` alone does not say who decided it.

    A reader six rounds later cannot tell a gate that promoted because the
    change reached a harness from someone who typed ``--with-tail``. The
    receipt carries the reason so it does not have to be inferred from a flag
    that is no longer visible (claunch-swoah).
    """
    _write_harness_change(repo)
    assert tail_gate() == 0
    promoted = [json.loads(p.read_text(encoding="utf-8"))
                for p in tail_gate.receipts.rglob("*.json")]
    (body,) = [r for r in promoted if not r["tail_excluded"]]
    assert body["tail_reason"] == "harness"


def test_a_hand_forced_tail_says_so(repo, tail_gate):
    """The same field, from the other door: no change reaches a harness."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert tail_gate("--with-tail") == 0
    (body,) = [json.loads(p.read_text(encoding="utf-8"))
               for p in tail_gate.receipts.rglob("*.json")]
    assert body["tail_excluded"] is False
    assert body["tail_reason"] == "--with-tail"


def test_a_core_run_names_no_reason(repo, tail_gate):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert tail_gate() == 0
    assert tail_gate.receipt()["tail_reason"] is None
    assert tail_gate.receipt()["tail_excluded"] is True


def test_a_large_selection_asks_for_its_width_with_a_bounded_wait(repo, gate, monkeypatch):
    """A selection of WIDE_SELECTION modules or more asks the window for its
    full width as a floor, held for WIDE_WAIT seconds (claunch-xavjh.9): one
    worker granted at a busy moment stays one worker for the whole run."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    seen = []

    class Grant:
        # The CLAUNCH_WINDOW=off grant: this case counts the runs in this
        # process, so the now-default deferrable path must not start a runner.
        source = "disabled"
        advisory_n = 1

        def child_env(self, base=None):
            return dict(os.environ)

        def receipt(self):
            return {"class": "targeted", "workers": 1, "advisory_n": 1}

        def release(self):
            pass

        def verdict(self):
            return None

    def acquire(*args, **kwargs):
        seen.append(kwargs)
        return Grant()

    monkeypatch.setattr(changed_tests.test_window, "acquire", acquire)
    monkeypatch.setattr(changed_tests, "WIDE_SELECTION", 1)
    assert gate() == 0
    assert seen and seen[0]["min_workers"] == seen[0]["workers"]
    assert seen[0]["min_wait"] == changed_tests.WIDE_WAIT

    seen.clear()
    monkeypatch.setattr(changed_tests, "WIDE_SELECTION", 10_000)
    assert gate("--no-reuse") == 0
    assert seen and seen[0]["min_workers"] == 0 and seen[0]["min_wait"] == 0.0


# --------------------------------------------------------------------------- #
# a person's verdict from the window (claunch-az237.8)
# --------------------------------------------------------------------------- #
_SKIP = {"verdict": "skip", "by": "user (web)", "at": "2026-11-23T00:00:00+00:00",
         "reason": "slow"}
_REJECT = {**_SKIP, "verdict": "reject"}


def test_a_skipped_run_exits_green_and_says_so_in_its_receipt(repo, tmp_path, capsys):
    """The person ended a red run with ``skip``: exit 0, ``human_verdict`` in
    the receipt, and the receipt answers ``find_receipt`` -- the skip counts
    as a pass with the failures it had seen by then."""
    cmd = [sys.executable, "-c", "print('1 failed, 2 passed'); raise SystemExit(1)"]
    receipts = tmp_path / "receipts"
    files = ["tests/test_mesh.py"]
    code = changed_tests.run_and_record(
        repo, files, cmd, "s" * 40, "master", receipts,
        compare_at="master", verdict_of=lambda: _SKIP,
    )
    assert code == 0
    receipt = changed_tests.find_receipt(repo, "s" * 40, files, receipts)
    assert receipt is not None
    assert receipt["human_verdict"] == _SKIP
    assert receipt["exit_code"] == 0
    assert receipt["counts"] == {"failed": 1, "passed": 2}
    assert "base_commit" not in receipt, "a judged run runs no base comparison"
    out = capsys.readouterr().out
    assert "HUMAN VERDICT: skip by user (web)" in out
    assert "HUMAN VERDICT skip" in changed_tests.describe(receipt)


def test_a_rejected_run_exits_red_whatever_pytest_said(repo, tmp_path):
    cmd = [sys.executable, "-c", "print('3 passed')"]
    receipts = tmp_path / "receipts"
    files = ["tests/test_mesh.py"]
    code = changed_tests.run_and_record(
        repo, files, cmd, "r" * 40, "master", receipts, verdict_of=lambda: _REJECT,
    )
    assert code == 1
    path = changed_tests.receipt_path(repo, "r" * 40, files, receipts)
    receipt = json.loads(path.read_text(encoding="utf-8"))
    assert receipt["human_verdict"]["verdict"] == "reject"
    assert receipt["exit_code"] == 1
    assert not changed_tests.receipt_passes(receipt)
    assert changed_tests.find_receipt(repo, "r" * 40, files, receipts) is None


def test_describe_names_the_known_failures_a_pool_receipt_excluded():
    """claunch-i5bqz.11: a green receipt whose ``counts`` still hold the
    platform's known failures says how many were taken out, and on which
    baseline. Without the pool's record -- none, or the ``--known-failures``
    path a targeted run files under the same key -- the line is as before."""
    plain = {"counts": {"failed": 2, "passed": 5}, "seconds": 1.0, "session": "s",
             "finished_at": "t", "commit": "c" * 40}
    before = changed_tests.describe(plain)
    assert "known failure" not in before
    assert changed_tests.describe({**plain, "known_failures": "tests/known.txt"}) == before
    one = {**plain, "known_failures": {"excluded": 2, "key": "claunch/linux-wsl-py3.12"}}
    assert changed_tests.describe(one) == (
        before + "; 2 known failure(s) excluded (baseline claunch/linux-wsl-py3.12)"
    )
    shards = {**plain, "known_failures": {"excluded": 2, "keys": ["a/win-py3.12", "a/mac-py3.12"]}}
    assert changed_tests.describe(shards).endswith(
        "; 2 known failure(s) excluded (baseline a/win-py3.12, a/mac-py3.12)"
    )
    assert changed_tests.describe({**plain, "known_failures": {"excluded": 0}}) == before


def test_a_known_failures_run_is_found_again(repo, tmp_path):
    """A run given ``--known-failures`` files the file's path under
    ``known_failures``; the same run asked again finds its green receipt.
    Since the pool's ``known_failures`` record (claunch-i5bqz.5) the judge
    read that string as the record and raised (claunch-i5bqz.13)."""
    cmd = [sys.executable, "-c", "print('3 passed')"]
    receipts = tmp_path / "receipts"
    files = ["tests/test_mesh.py"]
    deselect = ("tests/test_mesh.py::test_known",)
    code = changed_tests.run_and_record(
        repo, files, cmd, "k" * 40, "master", receipts,
        deselect=deselect, known_failures="tests/known.txt",
    )
    assert code == 0
    found = changed_tests.find_receipt(repo, "k" * 40, files, receipts, deselect=deselect)
    assert found is not None and found["known_failures"] == "tests/known.txt"
    assert changed_tests.receipt_passes(found)


def test_a_run_judged_in_the_queue_files_a_receipt_that_did_not_run(
    repo, gate, monkeypatch, capsys
):
    """``skip`` while waiting: no pytest, exit 0, a receipt with no counts and
    ``ran: False`` that the next ``--check`` stands on."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")

    def judged(*args, **kwargs):
        raise changed_tests.test_window.HumanVerdict(_SKIP)

    monkeypatch.setattr(changed_tests.test_window, "acquire", judged)
    assert gate() == 0
    assert gate.runs() == 0
    assert "the tests did not run" in capsys.readouterr().out
    filed = list(changed_tests.receipts_dir(repo, gate.receipts).glob("*.json"))
    assert len(filed) == 1
    receipt = json.loads(filed[0].read_text(encoding="utf-8"))
    assert receipt["ran"] is False and receipt["counts"] == {}
    assert receipt["human_verdict"]["verdict"] == "skip"
    assert gate("--check") == 0


def test_a_run_rejected_in_the_queue_exits_red(repo, gate, monkeypatch):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")

    def judged(*args, **kwargs):
        raise changed_tests.test_window.HumanVerdict(_REJECT)

    monkeypatch.setattr(changed_tests.test_window, "acquire", judged)
    assert gate() == 1
    assert gate.runs() == 0


def test_a_verdict_on_the_first_sampled_pass_skips_the_second(repo, gate, monkeypatch):
    """A rejected first pass is the answer; expanding it would run what the
    person just ended."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _fake_grant(monkeypatch, lambda: None, verdict=_REJECT)
    gate.red()
    assert gate("--mode", "sampling") == 1
    assert gate.runs() <= 1


# --------------------------------------------------------------------------- #
# a person's defer (claunch-az237.8.1): the run goes on in its runner
# --------------------------------------------------------------------------- #
_DEFER = {**_SKIP, "verdict": "defer"}


def test_a_deferred_run_files_its_measured_result_with_the_verdict(repo, tmp_path):
    """The runner ran to the end: its exit and counts are the measurement, the
    verdict rides beside them, and no reader takes it for a skip."""
    receipts = tmp_path / "receipts"
    files = ["tests/test_mesh.py"]
    red = [sys.executable, "-c", "print('1 failed, 2 passed'); raise SystemExit(1)"]
    code = changed_tests.run_and_record(
        repo, files, red, "d" * 40, "master", receipts, verdict_of=lambda: _DEFER,
    )
    assert code == 1, "a defer never turns a red run green"
    receipt = json.loads(changed_tests.receipt_path(
        repo, "d" * 40, files, receipts).read_text(encoding="utf-8"))
    assert receipt["human_verdict"] == _DEFER
    assert receipt["exit_code"] == 1 and receipt["counts"] == {"failed": 1, "passed": 2}
    assert changed_tests.sweep.human_verdict(receipt) is None
    assert not changed_tests.receipt_passes(receipt)
    assert "deferred by user (web) (ran to the end)" in changed_tests.describe(receipt)

    green = [sys.executable, "-c", "print('3 passed')"]
    assert changed_tests.run_and_record(
        repo, files, green, "e" * 40, "master", receipts, verdict_of=lambda: _DEFER,
    ) == 0
    found = changed_tests.find_receipt(repo, "e" * 40, files, receipts)
    assert found is not None and found["counts"] == {"passed": 3}


def test_a_defer_on_the_first_sampled_pass_still_runs_the_second(
    repo, sampled_gate, monkeypatch
):
    """A deferred run goes on as if unjudged: a red first pass expands."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    # A disabled window keeps the tests in this process so both passes are
    # counted here; what the default deferrable path does has its own cases.
    _fake_grant(monkeypatch, lambda: None, verdict=_DEFER)
    sampled_gate.state["fail"] = ["tests/test_mesh.py::test_00"]
    assert sampled_gate("--sampling") == 0, "pass 2 is green, and is the verdict"
    assert len(sampled_gate.runs()) == 2


def test_a_gate_with_no_flag_hands_its_tests_to_a_runner(repo, gate, monkeypatch):
    """Defer is on by default (claunch-tp3ih.1): with no flag at all the root
    asks for a deferrable grant and runs no test itself; the runner is this same
    script with the same arguments."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    seen, handed = [], []

    class Grant:
        source = "daemon"
        advisory_n = 1

        def release(self):
            pass

    def acquire(*args, **kwargs):
        seen.append(kwargs)
        return Grant()

    monkeypatch.setattr(changed_tests.test_window, "acquire", acquire)
    monkeypatch.setattr(changed_tests.test_window, "run_deferrable",
                        lambda grant, argv: handed.append(argv) or 75)
    assert gate() == 75
    assert seen[0]["defer_aware"] is True
    assert gate.runs() == 0, "the root runs no test"
    (argv,) = handed
    assert argv[0] == sys.executable
    assert Path(argv[1]) == Path(changed_tests.__file__).resolve()
    assert argv[2:] == ["--repo", str(repo), "--base", "master",
                        "--receipts", str(gate.receipts)]


def test_the_old_flag_is_still_accepted_and_changes_nothing(repo, gate, monkeypatch):
    """``--defer-aware`` is kept so callers and workflow prose that pass it do
    not break; it asks for what is now the default (claunch-tp3ih.1)."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    seen, handed = [], []

    class Grant:
        source = "daemon"
        advisory_n = 1

        def release(self):
            pass

    monkeypatch.setattr(changed_tests.test_window, "acquire",
                        lambda *a, **kw: seen.append(kw) or Grant())
    monkeypatch.setattr(changed_tests.test_window, "run_deferrable",
                        lambda grant, argv: handed.append(argv) or 75)
    assert gate("--defer-aware") == 75
    assert seen[0]["defer_aware"] is True
    (argv,) = handed
    assert "--defer-aware" in argv, "the flag rides the runner's argv unchanged"


def test_the_internal_no_defer_turns_the_runner_off(repo, gate, monkeypatch):
    """``--no-defer`` is the one way off, and it is not a caller's choice:
    preview_land (the tree it measured is deleted) and improv-worker-v2's
    mode=main rounds (their landing step is skipped) are the two.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    seen, handed = [], []
    monkeypatch.setattr(changed_tests.test_window, "acquire",
                        lambda *a, **kw: seen.append(kw) or _plain_grant())
    monkeypatch.setattr(changed_tests.test_window, "run_deferrable",
                        lambda grant, argv: handed.append(argv) or 75)
    assert gate("--no-defer") == 0
    assert seen[0]["defer_aware"] is False
    assert handed == [] and gate.runs() == 1, "the tests run in this process"



def test_a_gate_deferred_while_waiting_hands_its_place_and_files_nothing(
    repo, gate, monkeypatch
):
    """claunch-az237.8.3: a defer while the run waits is QueuedDefer. A
    deferrable root hands the place to its runner (same argv) and exits 75 with
    no receipt -- the runner files the measured one. With ``--no-defer``
    (the default is now on, claunch-tp3ih.1) nothing is handed and the run
    cannot tell (no receipt)."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    grant = changed_tests.test_window.WindowGrant(
        "targeted", "g-q", 1, "daemon", 0.0, None, _owns=False)
    exc = changed_tests.test_window.QueuedDefer(_DEFER, grant, wait=60, workers=1, label="x")

    def deferred(*args, **kwargs):
        raise exc

    handed = []
    monkeypatch.setattr(changed_tests.test_window, "acquire", deferred)
    monkeypatch.setattr(changed_tests.test_window, "defer_waiting",
                        lambda e, argv: handed.append((e, argv)) or 75)
    assert gate() == 75
    assert gate.runs() == 0
    [(got, argv)] = handed
    assert got is exc
    assert Path(argv[1]) == Path(changed_tests.__file__).resolve()
    assert list(changed_tests.receipts_dir(repo, gate.receipts).glob("*.json")) == []

    handed.clear()
    assert gate("--no-defer") == changed_tests.CANNOT_TELL
    assert handed == [] and gate.runs() == 0


def test_the_runner_of_a_gate_runs_the_tests_and_starts_no_runner(repo, gate, monkeypatch):
    """Whether the default or the old flag got it here, a runner runs the tests
    in this process. ``is_runner()`` is what stops it starting a second runner
    for the same argv."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    monkeypatch.setattr(changed_tests.test_window, "acquire", lambda *a, **kw: _plain_grant())
    monkeypatch.setattr(changed_tests.test_window, "is_runner", lambda: True)
    monkeypatch.setattr(changed_tests.test_window, "run_deferrable",
                        lambda *a: pytest.fail("a runner starts no runner"))
    assert gate() == 0
    assert gate.runs() == 1
    assert gate("--defer-aware") == 0, "the old flag is still accepted"


def test_a_runner_of_a_nested_gate_is_inherited_not_re_deferrable(repo, gate, monkeypatch):
    """``claunch window run -- ... changed_tests.py`` puts two layers of the
    default on at once (claunch-tp3ih.1 nested case, parent review m-34abcbe8,
    reviewer note on stubbing ``acquire``).

    Nothing in the chain is stubbed: the outer root's daemon grant gives the
    environment the wrapped command gets (``WindowGrant.child_env``, which
    ``cli_window`` hands the command), that environment is this process's, and
    the inner gate's real ``test_window.acquire`` reads it. It gets an
    inherited grant, and ``is_runner()`` is false because only the outer
    runner holds ``_runner_state``. So the inner gate measures in this process:
    one runner for the pair, not two.
    """
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    outer = changed_tests.test_window.WindowGrant(
        "targeted", "g-outer", 2, "daemon", 0.0, None)
    env = outer.child_env({})
    for name in (changed_tests.test_window.WINDOW_DEFER_RUNNER_ENV,
                 changed_tests.test_window.WINDOW_MODE_ENV):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        if name.startswith("CLAUNCH_WINDOW"):
            monkeypatch.setenv(name, value)
    monkeypatch.setattr(changed_tests.test_window, "_runner_state", {})
    monkeypatch.setattr(changed_tests.test_window, "run_deferrable",
                        lambda *a: pytest.fail("the inner layer must not start a runner"))
    grants = []
    real_acquire = changed_tests.test_window.acquire

    def spy(*a, **kw):
        grant = real_acquire(*a, **kw)
        grants.append((kw, grant))
        return grant

    monkeypatch.setattr(changed_tests.test_window, "acquire", spy)
    # The inner gate asked for a deferrable grant (it did not say --no-defer),
    # but what the environment gives it is the outer grant: it measures here.
    assert gate() == 0
    kw, grant = grants[0]
    assert kw["defer_aware"] is True, "it did ask"
    assert (grant.source, grant.grant_id) == ("inherited", "g-outer")
    assert not changed_tests.test_window.is_runner()
    assert gate.runs() == 1, "but it ran the tests itself: one runner for the pair"


def _then_script(tmp_path, exit_code, monkeypatch):
    """A ``--then`` step that records the ``--exit`` it was given and exits ``exit_code``.

    The gate accepts only ``preview_land.py --finish-preview <spec>`` next to it, so the
    test points that name at a recording script."""
    out = tmp_path / "then.out"
    # The gate and the step sit in different checkouts, as they do when
    # preview_land.py measures a scratch worktree from the checkout it started in.
    script = tmp_path / "checkout" / "tools" / "preview_land.py"
    script.parent.mkdir(parents=True)
    script.write_text(
        "import sys\n"
        f"open({str(out)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"raise SystemExit({exit_code})\n", encoding="utf-8")
    monkeypatch.setattr(changed_tests, "__file__", str(tmp_path / "scratch" / "tools" / "changed_tests.py"))
    return json.dumps([sys.executable, str(script), "--finish-preview", "spec"]), out


def test_the_step_after_the_measurement_runs_in_the_process_that_measured(
    repo, gate, monkeypatch, tmp_path
):
    """claunch-az237.8.4: ``--then-json`` is what a deferred run's runner (the
    process that ran the tests) does once they ended -- preview_land's ref and
    clean-up. It gets the measured exit and its own exit is the run's."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    monkeypatch.setattr(changed_tests.test_window, "acquire", lambda *a, **kw: _plain_grant())
    then, out = _then_script(tmp_path, 7, monkeypatch)
    assert gate("--no-defer", "--then-json", then) == 0
    assert changed_tests.run_then(0) == 7
    assert out.read_text().split() == ["--finish-preview", "spec", "--exit", "0"]


def test_a_root_that_only_waited_on_its_runner_runs_no_step(repo, gate, monkeypatch, tmp_path):
    """The root exits 75 (deferred) or relays its runner's exit; the runner
    already ran the step, and the root running it again would remove the
    worktree the runner is still measuring."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")

    class Grant:
        source = "daemon"
        advisory_n = 1

        def release(self):
            pass

    monkeypatch.setattr(changed_tests.test_window, "acquire", lambda *a, **kw: Grant())
    monkeypatch.setattr(changed_tests.test_window, "run_deferrable", lambda grant, argv: 75)
    then, out = _then_script(tmp_path, 7, monkeypatch)
    assert gate("--then-json", then) == 75
    assert changed_tests.run_then(75) == 75
    assert not out.exists()


@pytest.mark.parametrize("then", [
    "not json",
    json.dumps(["echo", "hi"]),
    json.dumps([sys.executable, "/elsewhere/preview_land.py", "--finish-preview", "{}"]),
    json.dumps([sys.executable, str(SCRIPT.with_name("preview_land.py")), "--branch", "x"]),
    json.dumps([sys.executable, str(SCRIPT.with_name("merge_ready.py")), "--finish-preview", "{}"]),
])
def test_the_step_is_one_command_and_nothing_else(repo, gate, then):
    """``--then-json`` is not a way to run a command from this gate: only
    a checkout's ``tools/preview_land.py --finish-preview <spec>`` is accepted, and a
    refusal comes before anything is measured."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate("--then-json", then) == changed_tests.CANNOT_TELL
    assert gate.runs() == 0


def _plain_grant():
    class Grant:
        source = "daemon"
        advisory_n = 1

        def child_env(self, base=None):
            return dict(os.environ)

        def receipt(self):
            return {"class": "targeted", "workers": 1, "advisory_n": 1}

        def release(self):
            pass

        def verdict(self):
            return None

    return Grant()


# --------------------------------------------------------------------------- #
# the time budget (claunch-hnv43)
# --------------------------------------------------------------------------- #
@pytest.fixture
def budgeted(monkeypatch):
    """A run with a budget of a few seconds that means what it says.

    The fixed allowances (pass overhead, the reserves for a second pass and a
    base run) are zeroed, the grant is one worker, and the duration sources
    are whatever ``state["estimates"]`` holds -- nothing is read from disk.
    """
    for name in ("PASS_OVERHEAD_SECONDS", "RED_RESERVE_SECONDS", "BASE_RESERVE_SECONDS"):
        monkeypatch.setattr(changed_tests, name, 0.0)
    monkeypatch.setattr(changed_tests, "STOP_GRACE_SECONDS", 2.0)
    _fake_grant(monkeypatch, lambda: None)
    state = {"estimates": changed_tests.Estimates()}
    monkeypatch.setattr(changed_tests, "load_estimates", lambda *a, **k: state["estimates"])
    return state


def _per_test(**seconds) -> "changed_tests.Estimates":
    """Estimates of ``seconds`` a test for ``tests/test_<stem>.py``."""
    return changed_tests.Estimates(receipt_modules={
        f"tests/test_{stem}.py": (each * 20, 20) for stem, each in seconds.items()
    })


def _three_modules(repo: Path) -> list:
    """test_mesh (rule 2), test_deploy_check (rule 2, declared critical) and
    test_unrelated (rule 1, the change's own test module)."""
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _write(repo, "tools/deploy_check.py", "x = 2\n")
    _write(repo, "tests/test_unrelated.py", "x = 2\n")
    _write(repo, "tests/test_tree.yaml", json.dumps({"nodes": [
        {"name": "gate", "modules": ["tests/test_deploy_check.py"], "importance": "critical"},
    ]}))
    return _select(repo)


def _body(gate, repo, variant):
    files = _select(repo)
    path = changed_tests.receipt_path(
        repo, changed_tests.worktree_tree(repo), files, gate.receipts, (), variant)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def test_the_budget_leaves_out_what_does_not_fit_and_keeps_critical(
    repo, sampled_gate, budgeted, capsys
):
    files = _three_modules(repo)
    assert files == ["tests/test_deploy_check.py", "tests/test_mesh.py",
                     "tests/test_unrelated.py"]
    # A sample of 6 tests a module, all 20 of the critical one: 60 s, 200 s, 6 s.
    budgeted["estimates"] = _per_test(mesh=10, deploy_check=10, unrelated=1)
    assert sampled_gate("--sampling", "--budget", "220") == 0
    picked = {n.split("::")[0] for n in sampled_gate.state["picked"][0]}
    assert picked == {"tests/test_deploy_check.py", "tests/test_unrelated.py"}
    out = capsys.readouterr().out
    assert "budget: left out 1 module(s)" in out and "tests/test_mesh.py  (6 test(s), 60s" in out
    body = _body(sampled_gate, repo, "sampling:0.25+budget")
    assert body["exit_code"] == 0
    budget = body["budget"]
    assert budget["verdict"] == changed_tests.BUDGET_TRIMMED
    assert budget["dropped"] == {"tests/test_mesh.py": {
        "tests": 6, "predicted_seconds": 60.0, "pass": "1",
        "reason": "does not fit the budget"}}
    first = budget["passes"][0]
    assert first["forced"] == ["tests/test_deploy_check.py"]
    assert first["predicted_seconds"] == 206.0 and first["whole_seconds"] == 266.0
    assert first["actual_seconds"] is not None
    assert body["reuse"]["selection"] == changed_tests.selection_key(
        files, (), "sampling:0.25+budget")
    assert _body(sampled_gate, repo, "sampling:0.25") is None, (
        "a run the budget narrowed is not filed where the whole sample's verdict goes")


@pytest.mark.parametrize("when, in_force", [
    (["tools/gate_only.py"], False),     # the change does not touch the gate
    (["tools/deploy_check.py"], True),   # it does
])
def test_a_conditional_critical_node_is_sampled_unless_the_change_names_it(
    repo, sampled_gate, budgeted, when, in_force
):
    """claunch-hnv43: ``when_changed`` decides from the run's changed paths
    whether the declared node runs whole and is kept past the budget."""
    _three_modules(repo)
    _write(repo, "tests/test_tree.yaml", json.dumps({"nodes": [
        {"name": "gate", "modules": ["tests/test_deploy_check.py"],
         "importance": "critical", "when_changed": when},
    ]}))
    budgeted["estimates"] = _per_test(mesh=1, deploy_check=1, unrelated=1)
    assert sampled_gate("--sampling", "--budget", "1000") == 0
    picked = [n for n in sampled_gate.state["picked"][0]
              if n.startswith("tests/test_deploy_check.py::")]
    assert len(picked) == (20 if in_force else 6)
    body = _body(sampled_gate, repo, "sampling:0.25")
    assert body["sample"]["critical"] == {"gate": in_force}
    assert body["budget"]["critical"] == {"gate": in_force}
    assert body["budget"]["passes"][0]["forced"] == (
        ["tests/test_deploy_check.py"] if in_force else [])


def test_a_budget_narrowed_green_answers_only_a_budgeted_run(repo, sampled_gate, budgeted):
    _three_modules(repo)
    budgeted["estimates"] = _per_test(mesh=10, deploy_check=10, unrelated=1)
    assert sampled_gate("--sampling", "--budget", "220") == 0
    assert sampled_gate("--sampling", "--budget", "220") == 0
    assert len(sampled_gate.runs()) == 1, "the same budgeted run stands on its receipt"
    assert sampled_gate("--sampling", "--budget", "0") == 0
    assert len(sampled_gate.runs()) == 2, "a run without the budget is wider and runs"
    assert sampled_gate("--check", "--sampling", "--budget", "0") == 0


def test_a_budget_that_leaves_nothing_out_keeps_the_key(repo, sampled_gate, budgeted, capsys):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert sampled_gate("--sampling", "--budget", "220") == 0
    out = capsys.readouterr().out
    assert "budget  : 220s from the window grant (cli;" in out
    assert "priced at the default" in out, "no duration source knows these tests"
    body = _body(sampled_gate, repo, "sampling:0.25")
    assert body["budget"]["verdict"] == changed_tests.BUDGET_COMPLETE
    assert body["budget"]["dropped"] == {}
    first = body["budget"]["passes"][0]
    assert first["default_estimate"] == ["tests/test_mesh.py"]
    # 6 sampled tests at the default estimate.
    assert first["predicted_seconds"] == 6 * changed_tests.DEFAULT_TEST_SECONDS


def test_with_tail_and_full_run_without_a_budget(repo, gate, capsys):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    assert gate("--with-tail", "--budget", "5") == 0
    assert "budget  : off (--with-tail)" in capsys.readouterr().out
    body = next(gate.receipts.rglob("*.json"))
    assert "budget" not in json.loads(body.read_text())
    assert gate("--full", "--list", "--budget", "5") == 0
    assert "budget  : off (--full)" in capsys.readouterr().out


#: A pass that outlives a budget of a few seconds. ``FAILED`` names what it
#: prints when SIGINT stops it, the way pytest prints its summary then.
_SLOW_PASS = """\
import os, signal, sys, time
failed = sys.argv[1:2]
if os.name == "nt":
    # stop_tree sends no SIGINT on Windows (it kills at once), so the
    # failure has to be on the output before the cutoff to be seen.
    for n in failed:
        print("FAILED " + n + " - AssertionError: boom", flush=True)
def stop(*_):
    for n in failed:
        print("FAILED " + n + " - AssertionError: boom")
    print(("1 failed" if failed else "no tests ran") + " in 1.0s", flush=True)
    sys.exit(2)
signal.signal(signal.SIGINT, stop)
print("running", flush=True)
time.sleep(60)
"""


def _slow_partial(monkeypatch, gate_dir: Path, failed=()):
    def stub(files, *, basetemp=None, **_):
        return [sys.executable, "-c", _SLOW_PASS, *failed]

    monkeypatch.setattr(changed_tests, "build_command", stub)
    monkeypatch.setattr(
        changed_tests, "collect_nodeids",
        lambda repo_, files, **k: [f"{f}::test_{i}" for f in files for i in range(3)],
    )


def test_a_run_past_the_budget_is_cut_off_and_cannot_tell(repo, gate, budgeted, monkeypatch, capsys):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _slow_partial(monkeypatch, repo)
    budgeted["estimates"] = _per_test(mesh=0.01)
    started = time.monotonic()
    assert gate("--budget", "1.5") == changed_tests.CANNOT_TELL
    assert time.monotonic() - started < 20, "stopped by the budget, not by the stub's 60 s"
    out = capsys.readouterr().out
    assert "budget: cannot tell" in out
    body = _body(gate, repo, "budget")
    assert body["exit_code"] == changed_tests.CANNOT_TELL
    assert body["budget"]["verdict"] == changed_tests.BUDGET_CANNOT_TELL
    assert body["budget"]["cut_off"] == "partial"
    assert body["budget"]["passes"][0]["predicted_seconds"] == 0.0
    assert not changed_tests.receipt_passes(body), "not green"
    assert changed_tests.receipt_settles(body), "and not holding a landing back"
    assert "cannot tell" in changed_tests.budget_note(body)
    # The reviewer's door finds no green to stand on.
    assert gate("--check", "--budget", "1.5") == changed_tests.CANNOT_TELL


def test_a_failure_seen_before_the_cutoff_keeps_the_run_red(repo, gate, budgeted, monkeypatch, capsys):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _slow_partial(monkeypatch, repo, failed=["tests/test_mesh.py::test_1"])
    budgeted["estimates"] = _per_test(mesh=0.01)
    monkeypatch.setattr(changed_tests, "compare_with_base",
                        lambda *a, **k: pytest.fail("no budget is left for the base"))
    assert gate("--budget", "1.5") == 1
    out = capsys.readouterr().out
    assert "cut off after 1 failure(s) were seen; the run is red" in out
    body = _body(gate, repo, "budget")
    assert body["exit_code"] == 1
    assert body["budget"]["verdict"] == changed_tests.BUDGET_RED
    assert body["budget"]["base"] == "not run: budget spent"
    assert changed_tests.failed_nodeids("\n".join(body["failures"])) == [
        "tests/test_mesh.py::test_1"]
    assert not changed_tests.receipt_settles(body)


def _alive(pid: int) -> bool:
    status = Path(f"/proc/{pid}/status")
    try:
        return "\nState:\tZ" not in status.read_text()
    except OSError:
        return False


_STUBBORN_PASS = """\
import pathlib, signal, subprocess, sys, time
signal.signal(signal.SIGINT, signal.SIG_IGN)
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
pathlib.Path(sys.argv[1]).write_text(f"{child.pid}")
base = [a for a in sys.argv if a.startswith("--basetemp=")][0].split("=", 1)[1]
pathlib.Path(base).mkdir(parents=True, exist_ok=True)
pathlib.Path(base, "claunch-junit.xml").write_text("<testsuites><testsuite>")
print("running", flush=True)
time.sleep(60)
"""


@pytest.mark.skipif(os.name == "nt", reason="reads /proc")
def test_a_pass_that_ignores_sigint_is_killed_with_its_group(
    repo, gate, budgeted, monkeypatch, tmp_path
):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    pidfile, basetemp = tmp_path / "child.pid", tmp_path / "bt"
    monkeypatch.setattr(changed_tests, "STOP_GRACE_SECONDS", 0.5)
    monkeypatch.setattr(
        changed_tests, "build_command",
        lambda files, **k: [sys.executable, "-c", _STUBBORN_PASS, str(pidfile),
                            f"--basetemp={basetemp}"],
    )
    monkeypatch.setattr(changed_tests, "collect_nodeids",
                        lambda repo_, files, **k: [f"{files[0]}::test_0"])
    budgeted["estimates"] = _per_test(mesh=0.01)
    assert gate("--budget", "1.5") == changed_tests.CANNOT_TELL
    child = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while _alive(child) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _alive(child), "the pass's own child went with its group"
    assert not (basetemp / changed_tests.JUNIT_REPORT).exists(), "a killed pass's junit is dropped"
    body = _body(gate, repo, "budget")
    assert body["module_seconds"] is None


def test_the_second_pass_fits_what_the_first_left(repo, sampled_gate, budgeted, capsys):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    _write(repo, "tests/test_mesh_wire.py", "x = 1\n")
    assert _select(repo) == ["tests/test_mesh.py", "tests/test_mesh_wire.py"]
    # Pass 1 samples 6 of each (0.6 s + 60 s); pass 2 would run all 20 of
    # each (2 s + 200 s) and keeps the failing module.
    budgeted["estimates"] = _per_test(mesh=0.1, mesh_wire=10)
    sampled_gate.state["fail"] = ["tests/test_mesh.py::test_00"]
    assert sampled_gate("--sampling", "--budget", "150") == 0
    first, second = sampled_gate.runs()
    assert second["files"] == ["tests/test_mesh.py"]
    body = _body(sampled_gate, repo, "sampling:0.25+budget")
    assert body["pass"] == 2
    assert body["budget"]["dropped"] == {"tests/test_mesh_wire.py": {
        "tests": 20, "predicted_seconds": 200.0, "pass": "2",
        "reason": "does not fit the budget"}}
    assert [p["pass"] for p in body["budget"]["passes"]] == ["1", "2"]
    assert body["budget"]["passes"][1]["forced"] == ["tests/test_mesh.py"]


_SLOW_BASE = """\
import pathlib, sys, time
if pathlib.Path.cwd().resolve() != pathlib.Path(sys.argv[1]).resolve():
    time.sleep(60)
print("FAILED tests/test_mesh.py::test_old - AssertionError: boom")
print("1 failed in 0.1s")
raise SystemExit(1)
"""


def test_a_base_comparison_past_the_budget_is_cut_off(
    repo, split_gate, budgeted, monkeypatch, capsys
):
    _write(repo, "src/pkg/mesh.py", "x = 2\n")
    monkeypatch.setattr(
        changed_tests, "build_command",
        lambda files, **k: [sys.executable, "-c", _SLOW_BASE, str(repo)],
    )
    monkeypatch.setattr(changed_tests, "collect_nodeids",
                        lambda repo_, files, **k: ["tests/test_mesh.py::test_old"])
    budgeted["estimates"] = _per_test(mesh=0.01)
    started = time.monotonic()
    assert split_gate("--budget", "4") == 1, "the base could not say, so the failure is new"
    assert time.monotonic() - started < 30
    assert "base comparison: cut off at base" in capsys.readouterr().out
    body = split_gate.receipt()
    assert body["budget"]["base"] == "cut off"
    assert "new_failures" not in body


def test_estimates_prefer_a_tests_own_time_then_its_module_then_the_default():
    est = changed_tests.Estimates(
        tests={"tests/test_a.py::t1": 2.0, "tests/test_a.py::t2": 4.0,
               "tests/test_b.py::t1": 1.0},
        receipt_modules={"tests/test_b.py": (30.0, 10), "tests/test_c.py": (12.0, None)},
    )
    assert est.of_ids("tests/test_a.py", ["tests/test_a.py::t1"]) == (2.0, "sweep")
    # A new test in a timed module: the module's mean in the sweep.
    assert est.of_ids("tests/test_a.py", ["tests/test_a.py::t1", "tests/test_a.py::new"]) == (5.0, "sweep")
    # A targeted receipt's mean per test answers before the sweep's mean.
    assert est.of_ids("tests/test_b.py", ["tests/test_b.py::new"]) == (3.0, "receipt")
    # A whole-module receipt is divided by this run's collection.
    assert est.of_ids("tests/test_c.py", ["tests/test_c.py::x"] * 4) == (12.0, "receipt")
    assert est.of_ids("tests/test_d.py", ["tests/test_d.py::x"] * 2) == (
        2 * changed_tests.DEFAULT_TEST_SECONDS, "default")
    assert est.of_module("tests/test_a.py") == (2, 6.0, "sweep")
    assert est.of_module("tests/test_zz.py") == (0, changed_tests.DEFAULT_MODULE_SECONDS, "default")


def test_estimates_read_module_seconds_from_the_newest_receipts(repo, tmp_path):
    receipts = tmp_path / "receipts"
    directory = changed_tests.receipts_dir(repo, receipts)
    directory.mkdir(parents=True)
    old = directory / "old.json"
    old.write_text(json.dumps({"module_seconds": {"tests/test_a.py": 100.0}}))
    os.utime(old, (1, 1))
    (directory / "new.json").write_text(json.dumps({
        "pass": 1, "module_seconds": {"tests/test_a.py": 6.0},
        "sample": {"modules": {"tests/test_a.py": ["a", 3, 20]}},
    }))
    (directory / "base-x.json").write_text(json.dumps({"module_seconds": {"tests/test_b.py": 1.0}}))
    est = changed_tests.load_estimates(repo, None, receipts)
    assert est.receipt_modules == {"tests/test_a.py": (6.0, 3)}
    assert est.receipts_read == 2
    assert est.of_ids("tests/test_a.py", ["tests/test_a.py::x"]) == (2.0, "receipt")


# --------------------------------------------------------------------------- #
# a targeted run another machine or a pool worker may run (claunch-i5bqz.9)
# --------------------------------------------------------------------------- #
_POOL_KNOWN = ["tests/test_mesh.py::test_a", "tests/test_mesh.py::test_b"]


def _borrow_gate(repo, tmp_path, *extra):
    receipts = tmp_path / "receipts"
    code = changed_tests.main(
        ["--repo", str(repo), "--base", "master", "--receipts", str(receipts),
         "--mode", "partial", "--no-compare-base", *extra])
    return code, receipts


def _offered(monkeypatch, outcome):
    """Stand in for the window; keep what the run asked it for."""
    asked = []
    # The fixture repository has no environment of its own to refuse.
    monkeypatch.setattr(changed_tests, "foreign_pytest", lambda repo, cmd: None)

    def acquire(cls, *, borrow_judge=False, **kwargs):
        # Named, because the gate sends the keyword only to a test_window that
        # takes it (``_takes_borrow_judge`` reads the signature).
        asked.append({"cls": cls, **kwargs, **({"borrow_judge": True} if borrow_judge else {})})
        raise outcome

    monkeypatch.setattr(changed_tests.test_window, "acquire", acquire)
    return asked


def test_a_targeted_run_offers_its_selection_to_the_pool(repo, tmp_path, monkeypatch):
    """The ``acquire`` call carries the selection as pytest arguments, so the
    window entry holds a ``borrow_info`` the scheduler's dispatch order
    (``pool_dispatch_order``) applies to."""
    from claude_launcher import test_exec
    from claude_launcher.daemon import pool_scheduler
    _write(repo, "tests/test_mesh.py", "x = 2\n")
    _git(repo, "commit", "-qam", "edit the test")
    asked = _offered(monkeypatch, changed_tests.test_window.WindowUnavailable("stop here"))

    code, _ = _borrow_gate(repo, tmp_path)

    assert code == changed_tests.CANNOT_TELL
    assert asked[0]["cls"] == "targeted"
    args = asked[0]["borrow_args"]
    assert "tests/test_mesh.py" in args and "-m" in args
    assert not any(a.startswith("--basetemp") for a in args), "this machine's path"
    assert not any(a.startswith("@") for a in args), "a borrow refuses an @file"
    assert asked[0]["borrow_cwd"] == str(repo)
    assert "borrow_files" not in asked[0], "files would make it a shard: lent at once"
    assert asked[0]["borrow_judge"] is True, "the pool may take known failures out of a gate run"
    info = changed_tests.test_window.borrow_info(args, cwd=asked[0]["borrow_cwd"])
    info["judge"] = True
    assert info["head"] == _git(repo, "rev-parse", "HEAD").strip()
    assert info["dirty"] is False and info["rel_cwd"] == ""
    assert test_exec.vet_borrow(info) is None
    entry = {"cls": asked[0]["cls"], "borrow_info": info}
    assert pool_scheduler.PoolScheduler.kind_of(entry) == "targeted"


@pytest.mark.parametrize("case", ["dirty", "full"])
def test_a_run_that_cannot_be_rebuilt_elsewhere_offers_nothing(repo, tmp_path, monkeypatch, case):
    _write(repo, "tests/test_mesh.py", "x = 2\n")
    if case == "dirty":
        asked = _offered(monkeypatch, changed_tests.test_window.WindowUnavailable("stop"))
        _borrow_gate(repo, tmp_path)
    else:
        _git(repo, "commit", "-qam", "edit the test")
        asked = _offered(monkeypatch, changed_tests.test_window.WindowUnavailable("stop"))
        changed_tests.main(["--repo", str(repo), "--base", "master", "--mode", "full",
                            "--receipts", str(tmp_path / "r")])
    assert asked and "borrow_args" not in asked[0] and "borrow_cwd" not in asked[0]


def _worker_result(tree, *, code=0, failed=2, excluded=_POOL_KNOWN, **over):
    remote = {
        "exit_code": code,
        "output": f"{failed} failed, 5 passed in 3.0s\n",
        "junit": None, "machine": "pool:win-1", "platform": "Windows", "python": "3.12",
        "recipe": "commit", "tree": tree, "duration": 3.0, "worker": "win-1",
        "worker_id": "w-1",
        "argv": ["python", "-m", "pytest", "tests/test_mesh.py"],
        "pool": {"job_id": "g-7.1", "kind": "targeted", "outcome": "failed",
                 "baseline": {"key": "claunch/windows", "commit": "b" * 40,
                              "excluded": list(excluded), "counted": [],
                              "skipped": None}},
    }
    remote.update(over)
    return remote


def _lent(repo, tmp_path, monkeypatch, **over):
    _write(repo, "tests/test_mesh.py", "x = 2\n")
    tree = changed_tests.worktree_tree(repo)
    _offered(monkeypatch, changed_tests.test_window.RemoteResult(
        _worker_result(over.pop("tree", tree), **over)))
    code, receipts = _borrow_gate(repo, tmp_path)
    files = _select(repo)
    path = changed_tests.receipt_path(repo, tree, files, receipts)
    return code, receipts, path, tree


def test_a_worker_run_files_a_receipt_that_names_the_worker(repo, tmp_path, monkeypatch):
    code, receipts, path, tree = _lent(repo, tmp_path, monkeypatch)

    assert code == 0, "every failure was the platform's known failure"
    receipt = json.loads(path.read_text(encoding="utf-8"))
    assert receipt["remote"] == {
        "machine": "pool:win-1", "platform": "Windows", "worker": "win-1",
        "worker_id": "w-1", "job_id": "g-7.1", "python": "3.12", "tree": tree,
        "duration": 3.0, "output_truncated": None, "junit_mode": None}
    assert receipt["window"]["source"] == "borrowed"
    assert receipt["known_failures"] == {
        "excluded": 2, "nodeids": _POOL_KNOWN, "key": "claunch/windows",
        "commit": "b" * 40}
    assert receipt["counts"] == {"failed": 2, "passed": 5}, "counts keep every failure"
    assert receipt["exit_code"] == 0 and receipt["tree"] == tree
    assert receipt["mode"] == "partial" and receipt["tail_reason"] is None
    assert changed_tests.receipt_passes(receipt)
    text = changed_tests.describe(receipt)
    assert "ran remotely on win-1 (Windows, job g-7.1)" in text
    assert "2 known failure(s) excluded (baseline claunch/windows)" in text
    # The next gate run stands on it, and a person's --known-failures file
    # stays its path beside the pool's record.
    assert changed_tests.main(["--repo", str(repo), "--base", "master", "--mode", "partial",
                               "--receipts", str(receipts), "--check"]) == 0


def test_a_worker_run_keeps_the_known_failures_file_beside_the_pool_record(
    repo, tmp_path, monkeypatch
):
    known = tmp_path / "known.txt"
    known.write_text("tests/test_mesh.py::test_old\n", encoding="utf-8")
    _write(repo, "tests/test_mesh.py", "x = 2\n")
    tree = changed_tests.worktree_tree(repo)
    _offered(monkeypatch, changed_tests.test_window.RemoteResult(_worker_result(tree)))
    code, receipts = _borrow_gate(repo, tmp_path, "--known-failures", str(known))
    receipt = json.loads(changed_tests.receipt_path(
        repo, tree, _select(repo), receipts, ("tests/test_mesh.py::test_old",)
    ).read_text(encoding="utf-8"))
    assert code == 0
    assert receipt["known_failures"]["path"] == str(known)
    assert receipt["known_failures"]["excluded"] == 2


def test_a_worker_run_with_a_failure_the_platform_does_not_know_is_red(
    repo, tmp_path, monkeypatch
):
    code, _, path, _ = _lent(
        repo, tmp_path, monkeypatch, code=1,
        pool={"job_id": "g-7.1", "kind": "targeted", "outcome": "failed",
              "baseline": {"key": "claunch/windows", "commit": "b" * 40,
                           "excluded": _POOL_KNOWN[:1], "counted": _POOL_KNOWN[1:],
                           "skipped": None}})
    receipt = json.loads(path.read_text(encoding="utf-8"))
    assert code == 1 and receipt["exit_code"] == 1
    assert receipt["known_failures"]["excluded"] == 1
    assert not changed_tests.receipt_passes(receipt)


@pytest.mark.parametrize("case", ["other tree", "no verdict"])
def test_a_result_that_says_nothing_about_this_tree_is_not_folded_in(
    repo, tmp_path, monkeypatch, case, capsys
):
    """Not green and not red: a worker that ran another tree, or ended with
    no verdict about the tests (timeout, lost lease), files no receipt."""
    over = {"tree": "f" * 40} if case == "other tree" else {"code": 2}
    code, _, path, _ = _lent(repo, tmp_path, monkeypatch, **over)
    assert code == changed_tests.CANNOT_TELL
    assert not path.exists()
    assert "cannot tell" in capsys.readouterr().out


def test_a_local_run_keeps_its_receipt_shape(repo, tmp_path, monkeypatch):
    """The borrow changes nothing a run that stays here files: no ``remote``,
    ``known_failures`` still the ``--known-failures`` path (None here), the same
    keys (``_RECEIPT_KEYS``) and the same variant key."""
    monkeypatch.delenv(changed_tests.SLOW_TEST_ENV, raising=False)
    _write(repo, "tests/test_ok.py", "def test_ok():\n    pass\n")
    cmd = [sys.executable, "-m", "pytest", "tests/test_ok.py", "-q",
           "-p", "no:cacheprovider", f"--basetemp={tmp_path / 'bt'}"]
    receipts = tmp_path / "receipts"
    files = ["tests/test_ok.py"]
    assert changed_tests.run_and_record(repo, files, cmd, "t" * 40, "master", receipts) == 0
    receipt = json.loads(changed_tests.receipt_path(
        repo, "t" * 40, files, receipts).read_text(encoding="utf-8"))
    assert set(receipt) - _RECEIPT_KEYS == {"skips", "reuse", "variant", *_WHY_KEYS, *_SLOW_KEYS}
    assert "remote" not in receipt and receipt["known_failures"] is None
    assert receipt["variant"] == ""
    assert changed_tests.remote_note(receipt) is None


# --- the environment probe's own read (claunch-sw8kg) -------------------------
#
# `environment_identity` runs `uv run --no-sync python -I -c` and parses its
# last line. With `text=True` and no `encoding` the child's output is decoded
# with the process locale -- cp949 here -- and a UTF-8 child kills the reader
# thread, leaving `stdout` None. Today that surfaces as
# `done.stdout.strip()` -> AttributeError, outside the `except (OSError,
# SubprocessError)` above it, and the whole selection dies there.
#
# The asymmetry that makes this a verdict site rather than a log reader: None
# costs one more run (the caller reuses nothing and re-measures), while a
# *corrupted* identity is read back as this environment's and another
# environment's green becomes this one's. So the answer is utf-8 strict and a
# None folded to "no identity" -- never `errors="replace"`, which turns the
# bytes into U+FFFD and parses anyway.

def test_an_identity_the_locale_cannot_decode_is_no_identity(repo, monkeypatch):
    """A dead reader leaves None. That is "could not read", not a crash."""
    def fake(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout=None, stderr="")

    monkeypatch.setattr(changed_tests.subprocess, "run", fake)
    assert _REAL_ENVIRONMENT_IDENTITY(repo) is None


def test_the_identity_read_asks_for_utf8(repo, monkeypatch):
    """Strict utf-8 -- and not `errors=` at all: replace would corrupt a value
    that the reuse key then believes."""
    seen = {}

    def fake(argv, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout='{"python": "3.14.0"}\n', stderr="")

    monkeypatch.setattr(changed_tests.subprocess, "run", fake)
    assert _REAL_ENVIRONMENT_IDENTITY(repo) == {"python": "3.14.0"}
    assert seen.get("encoding") == "utf-8"
    assert "errors" not in seen, "errors=는 값을 U+FFFD로 오염시킨다"
