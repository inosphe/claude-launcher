"""One initialized embedded bd board per pytest run, copied by every test
that needs a fresh one (claunch-ctmem).

``bd init`` on an embedded board takes 20 to 50 s on this machine, and
nearly all of that is waiting for the disk to sync: the same init on tmpfs
takes 2 to 4 s (measured with ``tools/isolated_home.py``; the
claunch-ctmem FOUND comment has the table). Four modules each began with
their own ``bd init --prefix t``: test_cli_beads, test_bd_settle,
test_milestone and test_cflow_landing_queue. Module-scoped fixtures already
kept that to one init per module, but under ``pytest-xdist`` a module-scoped
fixture runs once per worker the module's tests land on, and the four modules
never shared a board.

This module builds the board once for the whole run -- across xdist workers
too -- and hands out copies. A copied board is a board of its own: an issue
created in the copy is not in the original, and nothing in ``.beads`` names
the directory the board was made in (measured for test_cli_beads, which
already copied a module-level board).

**The one board.** ``git init -q -b master`` and then
``bd init --skip-agents --prefix t`` in that directory, with no ``--db``.
The four modules used slightly different argv: test_cli_beads ran
``bd --db <root>/.beads/beads.db init --prefix t`` with no git repository,
test_cflow_landing_queue ran ``bd init --prefix t`` without
``--skip-agents``. Compared on this machine, the boards differ only in the
files around ``.beads``: git hooks under ``.beads/hooks`` when a git
repository is present, and agent instruction files (``AGENTS.md``,
``CLAUDE.md``, ``.claude/``, ``.codex/``, ``.cursor/``, ``.agents/``) without
``--skip-agents``. None of the four tests reads those files. The build pins
the board with ``BEADS_DIR`` and gives no ``--db``, as test_cli_beads already
did: the run's base temp directory may be under the home (a sweep's basetemp
is under the launcher home), and there bd's walk up from the cwd reaches
``~/.beads`` (test_cli_beads ``_board_outside_home``).

**Sharing across workers.** The board lives in the run's base temp root
(the parent of each worker's ``popen-gwN``), so pytest's own basetemp
rotation removes it. The first worker to create ``bd-template.lock`` with
``os.mkdir`` (atomic) builds it in ``bd-template.build`` and renames that to
``bd-template``; the others wait for ``bd-template`` to appear. A build that
fails writes ``bd-template.failed`` with the reason, and the waiting workers
fail with it instead of waiting out the timeout.

Do not write to the template itself: every caller gets a copy.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

NAME = "bd-template"
WAIT_SECONDS = 600


def _root(tmp_path_factory) -> Path:
    base = tmp_path_factory.getbasetemp()
    return base.parent if os.environ.get("PYTEST_XDIST_WORKER") else base


def _build(dest: Path) -> None:
    # ``BEADS_DIR`` pins the board to ``dest``: without it bd resolves the
    # board by walking up from the cwd, and with ``~/.beads/embeddeddolt``
    # present an init under the home exits 0 having written to the home's
    # board (test_cli_beads ``_board_outside_home``, claunch-0vtm9.4.1.1.1).
    env = {**os.environ, "BD_NON_INTERACTIVE": "1",
           "BEADS_DIR": str(dest / ".beads")}
    dest.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "master"], cwd=dest, env=env,
                   check=True, capture_output=True)
    p = subprocess.run(["bd", "init", "--skip-agents", "--prefix", "t"],
                       cwd=dest, env=env, capture_output=True, text=True,
                       timeout=300)
    if p.returncode != 0:
        raise RuntimeError(f"bd init exited {p.returncode}: "
                           f"{(p.stdout + p.stderr)[-1000:]}")
    # exit 0 alone does not say WHERE the board went (see above).
    if not (dest / ".beads" / "embeddeddolt").is_dir():
        raise RuntimeError(f"bd init exited 0 but made no board in {dest}: "
                           f"{(p.stdout + p.stderr)[-1000:]}")


def template(tmp_path_factory) -> Path:
    """The run's initialized board. Built by whichever worker asks first."""
    if shutil.which("bd") is None:
        pytest.skip("bd is not installed on this machine")
    root = _root(tmp_path_factory)
    ready = root / NAME
    failed = root / f"{NAME}.failed"
    if ready.is_dir():
        return ready
    try:
        (root / f"{NAME}.lock").mkdir()
    except FileExistsError:
        deadline = time.monotonic() + WAIT_SECONDS
        while time.monotonic() < deadline:
            if ready.is_dir():
                return ready
            if failed.exists():
                pytest.fail(f"the shared bd board failed to build: "
                            f"{failed.read_text(encoding='utf-8')}")
            time.sleep(0.2)
        pytest.fail(f"the shared bd board did not appear in {root} "
                    f"within {WAIT_SECONDS} s")
    build = root / f"{NAME}.build"
    try:
        _build(build)
    except Exception as exc:
        failed.write_text(str(exc), encoding="utf-8")
        raise
    build.rename(ready)
    return ready


def copy_board(tmp_path_factory, dest: Path) -> Path:
    """A fresh board of its own at ``dest`` (which may already exist, empty
    or not): a copy of the run's template."""
    shutil.copytree(template(tmp_path_factory), dest, symlinks=True,
                    dirs_exist_ok=True)
    return dest
