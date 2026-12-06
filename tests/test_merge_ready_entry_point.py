"""``tools/merge_ready.py`` is the entry point of the package verdict (claunch-ll42g).

The workflow calls ``tools/merge_ready.py``; the verdict is in
``claude_launcher.gates.merge_ready``. The entry point must resolve that module
from THIS checkout's ``src`` and not from whatever else is installed, or a
branch that changes the verdict is measured by someone else's copy
(claunch-kst3n). These tests start a fresh interpreter, because pytest has
already imported the package in this one.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "tools" / "merge_ready.py"
MODULE = ROOT / "src" / "claude_launcher" / "gates" / "merge_ready.py"

_WHERE = textwrap.dedent("""
    import importlib.util, sys
    spec = importlib.util.spec_from_file_location("merge_ready_entry", sys.argv[1])
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    print(mod._impl.__file__)
    print(mod.main.__module__)
""")


def _env(**extra):
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.update(extra)
    return env


def _decoy(tmp_path: Path) -> Path:
    """A ``claude_launcher`` that would break loudly if the entry point used it."""
    pkg = tmp_path / "decoy" / "claude_launcher"
    (pkg / "gates").mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "gates" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "gates" / "merge_ready.py").write_text(
        "raise RuntimeError('the entry point used an installed copy')\n", encoding="utf-8")
    return tmp_path / "decoy"


def _where(env) -> list:
    proc = subprocess.run([sys.executable, "-c", _WHERE, str(ENTRY)], capture_output=True,
                          text=True, encoding="utf-8", env=env, cwd=str(ROOT))
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.splitlines()


def test_the_entry_point_loads_the_verdict_from_this_checkouts_src():
    path, module = _where(_env())
    assert Path(path).resolve() == MODULE.resolve()
    assert module == "claude_launcher.gates.merge_ready"


def test_the_entry_point_ignores_an_other_copy_ahead_on_pythonpath(tmp_path):
    path, _ = _where(_env(PYTHONPATH=str(_decoy(tmp_path))))
    assert Path(path).resolve() == MODULE.resolve()


def _deps(script: Path, env=None):
    proc = subprocess.run([sys.executable, str(script), "--deps"], capture_output=True,
                          text=True, encoding="utf-8", env=env or _env(), cwd=str(ROOT))
    return proc.returncode, sorted(proc.stdout.splitlines())


def test_the_entry_point_and_the_module_report_the_same_dependency_set():
    entry_code, entry_deps = _deps(ENTRY)
    module_code, module_deps = _deps(MODULE)
    assert entry_code == module_code == 0
    assert entry_deps == module_deps
    assert any("src/claude_launcher/gates/merge_ready.py" in line for line in entry_deps)
    assert any("tools/merge_ready.py" in line for line in entry_deps)


def test_the_entry_point_ends_its_output_with_the_exit_line(tmp_path):
    """The workflow reads ``exit: N`` from the last line of stdout; run through the entry
    point, outside a repository, so the code is a refusal and not a measurement."""
    proc = subprocess.run([sys.executable, str(ENTRY), "--repo", str(tmp_path)],
                          capture_output=True, text=True, encoding="utf-8", env=_env(),
                          cwd=str(ROOT))
    assert proc.returncode != 0
    last = proc.stdout.strip().splitlines()[-1]
    assert last == f"exit: {proc.returncode}"
