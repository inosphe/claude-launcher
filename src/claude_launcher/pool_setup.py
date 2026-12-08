"""The setup protocol of a pool lease (claunch-i5bqz.32).

Before a worker runs a lease's tests it prepares the checkout. Which commands
do that is chosen in this order (user decision setup-protocol 1):

1. ``worker``: the worker's workspace setting ``setup`` (one command list) --
   the operator's place to override what the repository says for this machine;
2. ``file``: ``.claunch/pool.yaml`` in the checkout (the request's commit),
   whose ``setup`` declares the steps -- each a command per platform with a
   default for the others -- and a timeout per step;
3. ``auto``: a rule of claunch's from the lockfile the checkout holds
   (``uv.lock``/``pyproject.toml`` -> uv sync, ``package-lock.json`` ->
   ``npm ci``, ``pnpm-lock.yaml`` -> ``pnpm install --frozen-lockfile``).

None of them: the lease is refused, as before.

The file::

    setup:
      timeout: 1800                         # seconds, per step
      steps:
        - default: npm ci                   # every platform
        - windows: cmake -B build -G Ninja  # this platform's command ...
          default: cmake -B build           # ... else the default one
        - default: cmake --build build -j
        - linux: ./linux-only.sh            # no default: skipped elsewhere

Every step has the same shape: any of ``windows``, ``linux``, ``macos``
(each optional) and ``default``, the fallback for a platform the step names no
command for. A step's text is run by the platform's shell (``sh -c`` /
``cmd /c``); a step with neither this platform's command nor ``default`` is
skipped and recorded as skipped.

The same file may carry a ``test`` block of the same shape (claunch-nb3vu):
the command(s) a milestone's merge candidate must pass, used when the epic's
``planner.candidate_test`` is empty (:func:`read_test`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional

FILE = ".claunch/pool.yaml"
#: The platforms a step may name, and the fallback for the others.
PLATFORMS = ("windows", "linux", "macos")
DEFAULT = "default"
STEP_KEYS = (*PLATFORMS, DEFAULT)
SOURCES = ("worker", "file", "auto")


class SetupError(ValueError):
    """The declaration cannot be used (a malformed file)."""


@dataclass
class Step:
    """One command: ``argv`` to run, ``text`` to show, ``timeout`` seconds;
    ``argv`` None when the step has no command for this platform."""
    text: str
    argv: Optional[List[str]]
    timeout: float


@dataclass
class Plan:
    source: str
    steps: List[Step] = field(default_factory=list)
    #: what the source was read from: the file's path, the lockfile, "workspace setting"
    origin: str = ""


def shell_argv(text: str, os_name: str) -> List[str]:
    return ["cmd", "/c", text] if os_name == "windows" else ["sh", "-c", text]


def _step_text(step: dict, os_name: str) -> Optional[str]:
    if os_name in step:
        return step[os_name]
    return step.get(DEFAULT)


def read_file(checkout: Path, os_name: str, default_timeout: float) -> Optional[Plan]:
    """The file's plan, None when the checkout has no file or the file has no
    ``setup``. Raises SetupError for a file that cannot be read as declared."""
    return _read_block(checkout, "setup", os_name, default_timeout)


def read_test(checkout: Path, os_name: str, default_timeout: float) -> Optional[Plan]:
    """The file's ``test`` block (claunch-nb3vu), the same shape as ``setup``:
    the command(s) that decide whether a merge candidate may be merged. None
    when the checkout has no file or the file has no ``test``; a SetupError
    for a block that cannot be read as declared."""
    return _read_block(checkout, "test", os_name, default_timeout)


def read_test_text(text: str, os_name: str, default_timeout: float) -> Optional[Plan]:
    """:func:`read_test` for the file's text (``git show <ref>:<FILE>``)."""
    return _block_of(text, "test", os_name, default_timeout)


def _read_block(checkout: Path, key: str, os_name: str,
                default_timeout: float) -> Optional[Plan]:
    path = checkout / FILE
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SetupError(f"{FILE}: cannot be read: {exc}") from None
    return _block_of(text, key, os_name, default_timeout)


def _block_of(text: str, key: str, os_name: str, default_timeout: float) -> Optional[Plan]:
    import yaml

    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise SetupError(f"{FILE}: cannot be read: {exc}") from None
    if doc is None:
        return None
    if not isinstance(doc, dict):
        raise SetupError(f"{FILE}: expected a mapping at the top")
    setup = doc.get(key)
    if setup is None:
        return None
    if not isinstance(setup, dict):
        raise SetupError(f"{FILE}: {key}: expected a mapping with steps")
    timeout = setup.get("timeout", default_timeout)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise SetupError(f"{FILE}: {key}.timeout: expected seconds > 0, got {timeout!r}")
    steps = setup.get("steps")
    if not isinstance(steps, list) or not steps:
        raise SetupError(f"{FILE}: {key}.steps: expected a non-empty list")
    plan = Plan("file", origin=FILE)
    for index, step in enumerate(steps, 1):
        if not isinstance(step, dict) or not step:
            raise SetupError(f"{FILE}: {key}.steps[{index}]: expected a mapping")
        unknown = sorted(set(step) - set(STEP_KEYS))
        if unknown:
            raise SetupError(f"{FILE}: {key}.steps[{index}]: unknown key(s) {', '.join(unknown)} "
                             f"(one of {', '.join(STEP_KEYS)})")
        if not all(isinstance(v, str) and v.strip() for v in step.values()):
            raise SetupError(f"{FILE}: {key}.steps[{index}]: each command must be text")
        command = _step_text(step, os_name)
        if command is None:
            shown = ", ".join(f"{k}: {v}" for k, v in step.items())
            plan.steps.append(Step(f"(not on {os_name}) {shown}", None, float(timeout)))
        else:
            plan.steps.append(Step(command, shell_argv(command, os_name), float(timeout)))
    return plan


def auto(checkout: Path, uv_rule: Callable[[Path], Optional[List[str]]],
         default_timeout: float, os_name: str) -> Optional[Plan]:
    """claunch's lockfile rule; ``uv_rule`` is the worker's uv sync rule
    (``worker_lease.default_setup``), so a uv project prepares as before.
    npm and pnpm go through the shell: on Windows they are ``.cmd`` files,
    which a process cannot be started from directly."""
    command = uv_rule(checkout)
    if command is not None:
        return Plan("auto", [Step(" ".join(command), list(command), default_timeout)],
                    origin="pyproject.toml")
    if (checkout / "package-lock.json").is_file():
        text, origin = "npm ci", "package-lock.json"
    elif (checkout / "pnpm-lock.yaml").is_file():
        text, origin = "pnpm install --frozen-lockfile", "pnpm-lock.yaml"
    else:
        return None
    return Plan("auto", [Step(text, shell_argv(text, os_name), default_timeout)], origin=origin)


def plan_for(checkout: Path, *, workspace_setup: Optional[List[str]], os_name: str,
             uv_rule: Callable[[Path], Optional[List[str]]],
             default_timeout: float) -> Optional[Plan]:
    """The setup of ``checkout`` in the protocol's order, or None (refuse)."""
    if workspace_setup:
        command = list(workspace_setup)
        return Plan("worker", [Step(" ".join(command), command, default_timeout)],
                    origin="workspace setting")
    found = read_file(checkout, os_name, default_timeout)
    if found is not None:
        return found
    return auto(checkout, uv_rule, default_timeout, os_name)
