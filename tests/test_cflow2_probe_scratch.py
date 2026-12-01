"""A wait probe is given the session's ``$CLAUNCH_SCRATCH`` (claunch-6i9b3).

The daemon clock runs probes, and its own environment is not a session's: it
has no ``CLAUNCH_SCRATCH``. improv-worker-v2's ``tests-wait`` probe names it --
``claunch gate targeted-done --current "$CLAUNCH_SCRATCH/targeted-launch.current"``
-- so with nothing to expand the gate was asked about ``""``, answered
``cannot tell`` (2) without a word, and three of those (90 s) sent a round to
``tests-cannot-tell`` while its targeted run was still going.

The fix is one variable, not the session's environment: a probe that inherited
everything would start depending on values no other gate promises. These tests
pin both halves of that decision:

- a driver with a scratch directory gets it, and nothing else is added;
- a driver without one gets it as the empty string -- the key is written, so
  a value the daemon's own process carries is overwritten rather than
  inherited (claunch-6i9b3.1) -- and the gate says why it cannot tell instead
  of answering with a bare exit 2.

The second half matters as much as the first: folding "no scratch" into a
successful answer would be the same kind of false green this issue is about.
The last test reads the real workflow below, so a change to the probe's
wording is seen here instead of only in the workflow file.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import yaml

from claude_launcher.cflow2 import frontend, layers, runtime
from claude_launcher.daemon import paths

T0 = 1_000_000.0
SCOPE = "w1"

V2_DIR = layers.live_package_dir()

CHART = "cflow: 2\nname: t\n" + textwrap.dedent(
    """
    nodes:
      fin:
        prompt: done
    body:
      - seq:
          - id: hold
            wait:
              probe: ["true"]
              poll: 60
              seconds: 600
          - fin
    """
)

#: The probe improv-worker-v2's ``tests-wait`` declares, as the engine runs it.
TESTS_WAIT_PROBE = (
    'claunch gate targeted-done --current "$CLAUNCH_SCRATCH/targeted-launch.current"'
)


def _start(tmp_path, driver):
    runtime.start(frontend.compile_text(CHART), cwd=str(tmp_path), scope=SCOPE,
                  driver=driver, now=T0)


def _env_given_to_the_probe(tmp_path):
    """The ``env`` the engine hands a wait probe on its first tick."""
    seen = {}

    def runner(probe, cwd, *args, env=None, **kwargs):
        seen.update(env or {})
        return (1, "not yet")

    runtime.wait_tick(T0 + 1, runner, cwd=str(tmp_path), scope=SCOPE)
    return seen


def test_a_probe_is_given_its_drivers_scratch_directory_and_nothing_else(
    tmp_path, monkeypatch,
):
    """The one variable the probe reads is added; the environment is not widened.

    The process environment names a *different* directory first: the value
    the engine passes is the driver's own, not whatever the daemon inherited.
    """
    driver = "s9-with-scratch"
    scratch = paths.session_scratch_dir(driver)
    scratch.mkdir(parents=True)
    monkeypatch.setenv(runtime.SCRATCH_ENV, str(tmp_path / "not-this-one"))
    _start(tmp_path, driver)

    env = _env_given_to_the_probe(tmp_path)

    assert env.get("CLAUNCH_SCRATCH") == str(scratch)
    assert env.get(runtime.store_mod.SESSION_ENV) == driver
    # Nothing else from a session environment rides along: the value set is
    # the CFLOW_* variables, the run's session, and now its scratch.
    unexpected = {
        key for key in env
        if not key.startswith("CFLOW")
        and key not in (runtime.store_mod.SESSION_ENV, runtime.SCRATCH_ENV)
    }
    assert unexpected == set(), unexpected


def test_without_a_scratch_directory_the_probe_is_told_why_it_cannot_tell(
    tmp_path, monkeypatch,
):
    """No directory, an empty value -- and the gate says so out loud.

    The key is written even when there is no directory (claunch-6i9b3.1):
    leaving it out let a ``CLAUNCH_SCRATCH`` in the daemon's own process
    environment reach the probe, so a driver with no scratch was handed
    another session's. ``monkeypatch.setenv`` puts such a value there, as
    the daemon that was started inside a session has one.

    The answer stays "cannot tell" (exit 2), never a silent success: the run
    may well be alive, and calling that green is the failure this issue is
    about.
    """
    driver = "s9-no-scratch"
    assert not paths.session_scratch_dir(driver).exists()
    monkeypatch.setenv(runtime.SCRATCH_ENV, str(tmp_path / "someone-elses-scratch"))
    _start(tmp_path, driver)

    env = _env_given_to_the_probe(tmp_path)

    assert env.get("CLAUNCH_SCRATCH") == ""
    assert env.get(runtime.store_mod.SESSION_ENV) == driver

    # The same probe with the empty expansion the engine would give it.
    done = subprocess.run(
        [sys.executable, "-m", "claude_launcher.gates.targeted_done",
         "--done", "", "--pid", "0"],
        capture_output=True, text=True,
    )
    assert done.returncode == 2, done
    assert "no --done path" in (done.stdout + done.stderr)
    assert "CLAUNCH_SCRATCH" in (done.stdout + done.stderr)


def _tests_wait_probes(node, out):
    """Every ``wait.probe`` in a parsed workflow document, as written."""
    if isinstance(node, dict):
        wait = node.get("wait")
        if isinstance(wait, dict) and "probe" in wait:
            out.append(wait["probe"])
        for value in node.values():
            _tests_wait_probes(value, out)
    elif isinstance(node, list):
        for value in node:
            _tests_wait_probes(value, out)
    return out


def _probe_text(probe) -> str:
    return " ".join(str(part) for part in probe) if isinstance(probe, list) else str(probe)


def test_the_tests_wait_probe_string_is_the_one_this_fix_serves():
    """The workflow's own probe names the variable; if that changes, so must this.

    The probe is read from the packaged ``workflows/v2/improv-worker-v2.yaml``
    (the definition a daemon re-pins at start), not from a copy in this file:
    a copy stayed green while the workflow it was written for could change
    (claunch-6i9b3.1)."""
    doc = yaml.safe_load(
        (V2_DIR / "improv-worker-v2.yaml").read_text(encoding="utf-8")
    )
    probes = [
        probe for probe in _tests_wait_probes(doc, [])
        if "targeted-launch.current" in _probe_text(probe)
    ]
    assert probes, "improv-worker-v2 has no wait probe naming targeted-launch.current"
    probe = _probe_text(probes[0])
    assert "$CLAUNCH_SCRATCH/" in probe
    # the pointer names this round's done file (claunch-asfp8); a probe that
    # named a fixed done path would read the previous round's result
    assert "targeted-done --current" in probe
    assert ".exit" not in probe and ".pid" not in probe, probe
