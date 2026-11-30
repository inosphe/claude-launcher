"""A test daemon must not touch this machine's real boards (claunch-k4trz).

The defect this pins was measured, not theorised. Running
``test_multi_daemon_mesh.py::test_mesh_between_two_daemon_processes`` and
``test_restart_gate.py::test_the_configured_timeout_reaches_the_gate_deadline``
left two ``bd serve`` children running with no owner (pids 1157110 on :44775,
1207601 on :45591), and the second had overwritten the REAL claunch board's
``.beads/bd-serve.addr`` with its own address.

The mechanism, end to end: a test daemon chdirs to the repository root
(``daemon_client.daemon_cwd``), ``board_root_default`` turns that into the
default board's root, ``bd_serve.bootstrap`` reads ``beads_db.listing`` — this
machine's whole registry — and every real board is ``dolt_mode: server``, so
the boot's retroactive serve starts one.

Two independent guards now stand in the way, and this module measures both:

* the HOME is throwaway (conftest's ``home``), so the registry a test daemon
  reads registers nothing real; and
* ``bd_serve.REAL_BOARDS_ENV`` marks the boards this machine really has, so
  even a daemon that finds one refuses to serve it.

The invariant is measured as a DELTA around the offending tests, because this
machine legitimately runs ``bd serve`` children for its live daemon. An
absolute count would fail on a healthy machine — the first version of this
test did exactly that.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]

#: The boards this machine really has. A board is a repository, not something
#: under the launcher home, which is why the home guard alone did not cover
#: them (the parent's condition on claunch-k4trz names exactly these four).
REAL_BOARD_DIRS = [
    "/home/yusanghyun/works/claunch/.beads",
    "/home/yusanghyun/works/gds6/.beads",
    "/home/yusanghyun/works/ecs-sample/.beads",
    "/home/yusanghyun/works/gds5/.beads",
]

ADDR_FILE = "bd-serve.addr"

#: The two tests the parent measured the leak with. They are separate modules
#: on purpose: one is a daemon that runs as a real subprocess, the other
#: builds an in-process ``_serve``. Both are where the leak was observed.
OFFENDING = [
    "tests/test_restart_gate.py::test_the_configured_timeout_reaches_the_gate_deadline",
    "tests/test_multi_daemon_mesh.py::test_mesh_between_two_daemon_processes",
]


def _failure_excerpt(stdout: str, limit: int = 6000) -> str:
    """The child's FAILURES section plus its summary line.

    The last 4000 characters alone were the warnings summary and the
    durations table (job 91a5ce16, claunch-bog3f.1): the child's traceback,
    the one line saying WHICH wait timed out, was cut off before it reached
    the sweep receipt.
    """
    start = stdout.find("= FAILURES =")
    if start < 0:
        start = stdout.find("= ERRORS =")
    if start < 0:
        return stdout[-4000:]
    end = len(stdout)
    for marker in ("= warnings summary =", "= slowest", "= short test summary"):
        at = stdout.find(marker, start)
        if 0 <= at < end:
            end = at
    section = stdout[start:end]
    if len(section) > limit:
        section = section[:limit // 2] + "\n[...]\n" + section[-limit // 2:]
    summary = stdout.rstrip().rsplit("\n", 1)[-1]
    return f"{section}\n{summary}"


def _serve_children() -> list:
    """Every live ``bd serve`` pid on this machine, as text lines."""
    try:
        out = subprocess.run(["pgrep", "-a", "-f", "bd serve"],
                             capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):   # pragma: no cover
        return []
    return sorted(line for line in out.stdout.splitlines() if "pgrep" not in line)


def _addr_snapshot() -> dict:
    """Each real board's address record, verbatim (absent => ``None``)."""
    snap = {}
    for d in REAL_BOARD_DIRS:
        path = Path(d) / ADDR_FILE
        try:
            snap[d] = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            snap[d] = None
    return snap


@pytest.mark.skipif(os.name == "nt", reason="pgrep and /proc are POSIX")
@pytest.mark.skipif(not any(Path(d).is_dir() for d in REAL_BOARD_DIRS),
                    reason="this machine has none of the real boards to protect")
def test_the_marked_boards_are_the_ones_this_machine_really_has():
    """The guard's list names real boards — otherwise the next test is vacuous.

    ``is_real_board`` answering ``True`` for a path that does not exist would
    pass this file while protecting nothing. So the list is checked against
    the filesystem first.
    """
    from claude_launcher.daemon import bd_serve

    present = [d for d in REAL_BOARD_DIRS if Path(d).is_dir()]
    assert present, "none of the four real boards exists here"
    os.environ[bd_serve.REAL_BOARDS_ENV] = os.pathsep.join(present)
    try:
        for d in present:
            assert bd_serve.is_real_board(d) is True, d
    finally:
        os.environ.pop(bd_serve.REAL_BOARDS_ENV, None)


@pytest.mark.skipif(os.name == "nt", reason="pgrep and /proc are POSIX")
@pytest.mark.skipif(not any(Path(d).is_dir() for d in REAL_BOARD_DIRS),
                    reason="this machine has none of the real boards to protect")
def test_running_the_leaking_tests_starts_no_serve_and_rewrites_no_address():
    """The whole point, as a delta: same children, same address files.

    Run as a SUBPROCESS pytest rather than in-process: the offending tests
    start daemons and change the launcher home, and doing that inside this
    process would measure itself. The child pytest gets the same tree and the
    same conftest, so it is the same isolation under test.
    """
    before_children = _serve_children()
    before_addr = _addr_snapshot()

    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    # A throwaway launcher home is a TEST's, not a machine's. Passing it down
    # would make the child read the parent's empty registry and MARK NOTHING —
    # measured: the child's conftest then computed an empty guard list and the
    # leak this module exists to catch walked straight through. The child
    # resolves the machine's real home by itself, as any other pytest run does.
    from claude_launcher import config

    env.pop(config.LAUNCHER_HOME_ENV, None)

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider",
         *OFFENDING],
        cwd=str(HERE), capture_output=True, text=True, timeout=900, env=env,
    )
    # A SKIP is not a pass. test_multi_daemon_mesh needs a relay binary, and a
    # run where it skipped proves nothing about that daemon path — say so
    # rather than letting the delta look green.
    skipped = "skipped" in proc.stdout.split(" in ")[-1]
    assert proc.returncode == 0 or skipped, (
        f"the offending tests failed on their own ({proc.returncode}); the "
        f"delta below would be measuring that, not the leak\n"
        f"{_failure_excerpt(proc.stdout)}\n{proc.stderr[-2000:]}")

    after_children = _serve_children()
    after_addr = _addr_snapshot()

    new_children = [c for c in after_children if c not in before_children]
    assert not new_children, (
        "running the offending tests left bd serve child(ren) behind: "
        f"{new_children} (before: {len(before_children)}, "
        f"after: {len(after_children)})")
    # Compared BOTH ways: a rewrite or a deletion (`-> None`) and a file that
    # appeared where there was none (`None -> ...`) are all "the test touched
    # a real board". The first version only compared non-None before-values,
    # so a test WRITING an address into a board that had none was invisible.
    changed = [d for d in before_addr if before_addr[d] != after_addr.get(d)]
    assert not changed, (
        "a test rewrote a real board's address file: "
        + ", ".join(f"{d}: {before_addr[d]!r} -> {after_addr[d]!r}"
                    for d in changed))


def test_the_failure_excerpt_keeps_the_childs_traceback_past_the_warnings():
    """claunch-bog3f.1: the receipt must name the failing wait, not warnings."""
    failures = ("=================== FAILURES ===================\n"
                "____ test_mesh_between_two_daemon_processes ____\n"
                "E   AssertionError: timed out waiting for daemon instance 'a' to serve\n")
    noise = ("=============== warnings summary ===============\n"
             + "tests/x.py::t\n  DeprecationWarning: noise\n" * 2000
             + "=========== slowest 100 durations ============\n"
             + "30.64s call     tests/test_multi_daemon_mesh.py::t\n"
             + "=========== short test summary info ==========\n"
             + "FAILED tests/test_multi_daemon_mesh.py::t\n")
    stdout = failures + noise + "1 failed, 1 passed, 143 warnings in 52.11s\n"
    assert "daemon instance 'a' to serve" not in stdout[-4000:]   # the old cut

    out = _failure_excerpt(stdout)

    assert "timed out waiting for daemon instance 'a' to serve" in out
    assert "DeprecationWarning" not in out
    assert out.rstrip().endswith("1 failed, 1 passed, 143 warnings in 52.11s")


def test_the_failure_excerpt_falls_back_to_the_tail_without_a_failures_section():
    stdout = "x" * 5000 + "\n1 error in 0.1s"
    assert _failure_excerpt(stdout) == stdout[-4000:]
