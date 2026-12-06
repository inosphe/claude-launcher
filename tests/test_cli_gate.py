"""``claunch gate``: a packaged workflow's gate answers in any repository.

improv-worker-v2's landed-wait probe named ``tools/landed_check.py`` by
relative path. The workflow ships to every repository and that file exists only
in a claude-launcher checkout, so elsewhere python exited 2 on the missing
file -- the gate's own "could not tell" -- and every round ended at the
landed-unclear question (claunch-eyajw, claunch-bxxji). These pin the two
halves of the replacement: outside a checkout the installed package's copy
answers 0/1, inside one the checkout's own script runs for the gate whose
verdict is the tree's own (merge-ready) and the installed copy for every other
gate (claunch-kst3n).
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from claude_launcher import cli, cli_gate
from claude_launcher.cflow2 import layers

ROOT = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=str(repo), capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


@pytest.fixture
def plain_repo(tmp_path) -> Path:
    """A repository that is not a claude-launcher checkout: no tools/, no src/.
    ``feature`` has one commit of its own on top of ``master``."""
    repo = tmp_path / "plain"
    repo.mkdir()
    _git(repo, "init", "-b", "master")
    _git(repo, "commit", "--allow-empty", "-m", "base")
    _git(repo, "checkout", "-b", "feature")
    _git(repo, "commit", "--allow-empty", "-m", "work")
    return repo


def test_outside_a_checkout_the_packaged_check_answers(plain_repo, capsys):
    assert cli_gate.checkout_script("landed_check", str(plain_repo)) is None
    args = ["--repo", str(plain_repo)]
    assert cli_gate.run_gate("landed-check", args, cwd=str(plain_repo)) == 1
    assert "not yet" in capsys.readouterr().out

    _git(plain_repo, "checkout", "master")
    _git(plain_repo, "merge", "--no-ff", "feature", "-m", "merge feature")
    _git(plain_repo, "checkout", "feature")
    assert cli_gate.run_gate("landed-check", args, cwd=str(plain_repo)) == 0
    assert "landed" in capsys.readouterr().out


def test_the_cli_passes_flags_through_to_the_gate(plain_repo, monkeypatch):
    monkeypatch.chdir(plain_repo)
    assert cli.main(["gate", "landed-check", "--repo", str(plain_repo), "--target", "master"]) == 1
    _git(plain_repo, "checkout", "master")
    _git(plain_repo, "merge", "--no-ff", "feature", "-m", "merge feature")
    _git(plain_repo, "checkout", "feature")
    assert cli.main(["gate", "landed-check", "--repo", str(plain_repo), "--target", "master"]) == 0


def _fake_checkout(tmp_path: Path) -> Path:
    co = tmp_path / "checkout"
    (co / "src" / "claude_launcher").mkdir(parents=True)
    (co / "src" / "claude_launcher" / "__init__.py").write_text("", encoding="utf-8")
    (co / "tools").mkdir()
    _git(co, "init", "-b", "master")
    return co


def test_inside_a_checkout_the_tree_finder_names_its_script(tmp_path):
    """``checkout_script`` still names ``tools/<module>.py`` of the checkout
    ``cwd`` is in; which gates it is asked for is :data:`TREE_GATES`."""
    co = _fake_checkout(tmp_path)
    (co / "tools" / "landed_check.py").write_text("raise SystemExit(7)\n", encoding="utf-8")
    assert cli_gate.checkout_script("landed_check", str(co)) == co / "tools" / "landed_check.py"


INSTALLED = sorted(n for n, m in cli_gate.GATES.items() if m not in cli_gate.TREE_GATES)


@pytest.mark.parametrize("name", INSTALLED)
def test_a_state_gate_runs_the_installed_copy_not_the_trees_script(name, tmp_path, monkeypatch):
    """claunch-kst3n: a gate whose verdict is git/daemon/board/process state runs
    the installed package inside a checkout too. The tree's ``tools/`` script
    for it is a decoy that must not run."""
    co = _fake_checkout(tmp_path)
    module = cli_gate.GATES[name]
    marker = tmp_path / "tree-script-ran"
    (co / "tools" / f"{module}.py").write_text(
        f"open(r'{marker}', 'w').write('x')\nraise SystemExit(7)\n", encoding="utf-8")
    seen = {}

    class _Impl:
        @staticmethod
        def main(argv):
            seen["argv"] = list(argv)
            return 11

    monkeypatch.setattr(cli_gate.importlib, "import_module", lambda mod: _Impl)
    assert cli_gate.run_gate(name, ["--flag", "v"], cwd=str(co)) == 11
    assert seen["argv"] == ["--flag", "v"]
    assert not marker.exists()


def test_every_gate_is_in_exactly_one_place():
    """Each gate runs the tree's script (TREE_GATES) or the installed copy. The
    tree set names real gates and holds merge-ready alone: a gate joins it only
    when its verdict is made by the tree's own tests or receipts."""
    modules = set(cli_gate.GATES.values())
    assert cli_gate.TREE_GATES <= modules
    assert cli_gate.TREE_GATES == {"merge_ready"}
    assert set(INSTALLED) == {n for n, m in cli_gate.GATES.items() if m not in cli_gate.TREE_GATES}


def test_a_stale_tree_script_does_not_break_a_new_probe_flag(tmp_path):
    """claunch-kst3n, the observed case: the workflow definition passes
    ``targeted-done --current <pointer>``; the checkout is a branch cut before
    ``--current`` existed, so its ``tools/targeted_done.py`` rejects the flag
    with a usage error (exit 2, which a probe reads as "cannot tell"). The gate
    must answer from the installed copy: the done-file there is 0."""
    co = _fake_checkout(tmp_path)
    (co / "tools" / "targeted_done.py").write_text(
        "import argparse\n"
        "ap = argparse.ArgumentParser()\n"
        "ap.add_argument('--status'); ap.add_argument('--done'); ap.add_argument('--pid')\n"
        "ap.parse_args()\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    stale = subprocess.run(
        [sys.executable, str(co / "tools" / "targeted_done.py"), "--current", "x"],
        capture_output=True, text=True,
    )
    assert stale.returncode == 2 and "unrecognized arguments: --current" in stale.stderr

    done = tmp_path / "targeted-launch-1.exit"
    done.write_text("0", encoding="utf-8")
    pointer = tmp_path / "targeted-launch.current"
    pointer.write_text(str(done), encoding="utf-8")
    assert cli_gate.run_gate("targeted-done", ["--current", str(pointer)], cwd=str(co)) == 0


def test_a_repository_with_a_tools_dir_but_no_package_is_not_a_checkout(tmp_path):
    repo = tmp_path / "other"
    (repo / "tools").mkdir(parents=True)
    (repo / "tools" / "landed_check.py").write_text("raise SystemExit(9)\n", encoding="utf-8")
    _git(repo, "init", "-b", "master")
    assert cli_gate.checkout_script("landed_check", str(repo)) is None


def test_this_tree_carries_the_script_a_gate_would_run():
    """The half that does not ask git: this tree has the checkout's shape, so
    ``claunch gate landed-check`` has a script of this tree to run. True in a
    worktree and in an exported copy of one alike (claunch-wzqwe)."""
    assert cli_gate.script_in_tree("landed_check", ROOT) == ROOT / "tools" / "landed_check.py"
    assert cli_gate.script_in_tree("no_such_gate", ROOT) is None


def test_this_checkout_resolves_to_its_own_tools_script():
    """The git half, stated for whatever this tree is.

    It used to assert the checkout answer outright, which is true only when
    the suite runs from a git checkout: from a ``git archive`` export it
    failed on unchanged code. The expectation is now read off git first, so
    each kind of tree is held to its own answer rather than skipped.
    """
    own = ROOT / "tools" / "landed_check.py"
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=str(ROOT), capture_output=True,
        text=True, encoding="utf-8", errors="replace",
    )
    got = cli_gate.checkout_script("landed_check", str(ROOT))
    if proc.returncode != 0 or not proc.stdout.strip():
        # Not a git checkout (an exported tree): git cannot name a toplevel,
        # and the dispatcher falls back to the installed package.
        assert got is None
    elif Path(proc.stdout.strip()).resolve() == ROOT:
        assert got == own
    else:
        # An exported tree nested inside some other repository: the toplevel
        # is that repository's, so this tree's script must not be the answer.
        assert got != own


# Probes that still name a tools/ script, each measuring claude-launcher's own
# daemon, so only meaningful in this repository. Moving them into the package
# is claunch-bxxji / claunch-l6aay.1; a new entry here needs the same reason.
_TOOLS_PROBES_STILL_ALLOWED = {
    ("improv-leader-v2.yaml", "tools/deploy_check.py"),
    # reflect's sweep-idle wait asks about the sweep queue of the daemon whose
    # restart hook is this repository's tools/restart_live.py (claunch-tafim)
    ("improv-leader-v2.yaml", "tools/restart_live.py"),
    ("perf-monitor-v2.yaml", "tools/perf_probe.py"),
}


def test_no_packaged_v2_probe_names_a_tools_script():
    """A v2 definition is read from the package in every repository; a probe
    naming this repository's tools/ cannot run anywhere else."""
    for path in sorted(layers.package_dir().glob("*.yaml")):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip().startswith("probe:"):
                continue
            for script in re.findall(r"tools/[\w.-]+", line):
                assert (path.name, script) in _TOOLS_PROBES_STILL_ALLOWED, \
                    f"{path.name}:{n}: {line.strip()}"


def test_the_landed_wait_probe_uses_claunch_gate():
    text = (layers.package_dir() / "improv-worker-v2.yaml").read_text(encoding="utf-8")
    probes = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("probe:")]
    assert any("claunch gate landed-check --landing" in p for p in probes), probes


# --------------------------------------------------------------------------- #
# merge-ready: checkout-only (claunch-1uvx5.5)
# --------------------------------------------------------------------------- #
def test_merge_ready_runs_the_checkouts_script_with_its_flags_and_exit(tmp_path):
    co = tmp_path / "checkout"
    (co / "src" / "claude_launcher").mkdir(parents=True)
    (co / "src" / "claude_launcher" / "__init__.py").write_text("", encoding="utf-8")
    (co / "tools").mkdir()
    marker = tmp_path / "ran.txt"
    (co / "tools" / "merge_ready.py").write_text(
        "import sys\n"
        f"open(r'{marker}', 'w').write(' '.join(sys.argv[1:]))\n"
        "sys.exit(5)\n",
        encoding="utf-8",
    )
    _git(co, "init", "-b", "master")
    args = ["--allow-target-advance", "--landed-exit", "--fetch-if-remote"]
    assert cli_gate.run_gate("merge-ready", args, cwd=str(co)) == 5
    assert marker.read_text(encoding="utf-8") == " ".join(args)


def test_merge_ready_in_this_tree_is_this_trees_script():
    assert cli_gate.GATES["merge-ready"] == "merge_ready"
    assert cli_gate.script_in_tree("merge_ready", ROOT) == ROOT / "tools" / "merge_ready.py"


def test_merge_ready_elsewhere_cannot_tell(plain_repo, capsys):
    """No packaged copy exists: outside a checkout the answer is 2 with the
    reason, which the workflow's probe hands to its agent step -- never 0."""
    assert cli_gate.checkout_script("merge_ready", str(plain_repo)) is None
    assert cli_gate.run_gate("merge-ready", ["--landed-exit"], cwd=str(plain_repo)) == 2
    err = capsys.readouterr().err
    assert "cannot tell" in err and "claude-launcher checkout" in err


def test_the_merge_measure_probe_uses_claunch_gate():
    text = (layers.package_dir() / "improv-worker-v2.yaml").read_text(encoding="utf-8")
    flat = " ".join(text.split())
    assert ("probe: [claunch, gate, merge-ready, --allow-target-advance, --landed-exit, "
            "--fetch-if-remote]") in flat


def test_every_gate_is_packaged_or_checkout_only():
    import importlib.util

    for name, module in cli_gate.GATES.items():
        packaged = importlib.util.find_spec(f"claude_launcher.gates.{module}") is not None
        assert packaged, name
        # A checkout-only gate's packaged module loads files of a checkout's
        # tools/ at import (merge_ready: sweep.py), so outside a checkout it
        # cannot run: the dispatcher answers 2 instead of importing it
        # (claunch-ll42g). The checkout's script is what runs inside one.
        if module in cli_gate.CHECKOUT_ONLY:
            assert (ROOT / "tools" / f"{module}.py").is_file(), name
