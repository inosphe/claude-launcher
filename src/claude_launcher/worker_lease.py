"""Running one lease on the test worker (docs/test-worker-pool.md section 4).

A lease names a workspace, a commit and the tree hash the daemon expects. The
worker runs it in a checkout of its own local clone of that workspace:

    fetching   the commit from the clone's remote (``ref``, then the SHA)
    checkout   a slot (``worker_slots``: a detached worktree the workspace
               keeps under <launcher home>/worker/slots, set to the commit),
               or for a baseline job a throwaway worktree under
               <launcher home>/worker/runs/<lease>; the tree hash is compared
               with the lease's
    setup      the workspace's setup command (default ``uv sync``, with
               ``--extra test`` when the project declares that extra);
               left out when the slot's stamp still holds
    testing    pytest with a junit report, in an isolated launcher home; the
               job's ``files`` go in an argsfile outside the checkout
    reporting  the result posted back

and a throwaway checkout is removed whatever happened (a slot stays, unless the
run was cut short). The run pieces are the
borrower's (``test_exec``).

Each phase's output -- the commands run, what they print, how they ended --
goes to the daemon while the run goes on (``worker_logs.LeaseLog``, every
``worker_logs.FLUSH_EVERY`` seconds, and what is left before the result or
the release), masked first (claunch-i5bqz.26).

What goes back:

* a lease this worker cannot take on -- the workspace is not set up here, the
  commit cannot be fetched, the tree differs -- is released with the reason,
  so the job returns to the queue for a worker that can;
* a lease whose environment fails (the setup command, no interpreter, a
  refused argument) is answered ``outcome: error``;
* otherwise ``passed``, ``failed``, ``error`` (pytest's own errors, exit
  codes above 1) or ``timeout``.

A cancel (the daemon answered ``cancel``, or the daemon stayed unreachable
past the lease's lifetime) stops the run where it is, kills the process tree
and sends nothing: the daemon has already given the job back.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import platform as platform_mod
import re
import shutil
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional

from . import (config, log_redact, pool_ref, pool_setup, pytest_basetemp, test_exec,
               test_window, tree_setup, worker_logs, worker_slots)

log = logging.getLogger(__name__)


def push_mismatch(repo: str, remote: str, push) -> Optional[str]:
    """When the lease's ``push`` ({remote, url}: where the daemon pushed the
    job's ref, claunch-r1u0c) names another repository than ``remote`` of the
    clone ``repo``, a sentence naming both URLs; else None (also for a lease
    without ``push``, from a daemon that does not say it). URLs go through
    :func:`pool_ref.public_url`: no userinfo is said."""
    if not isinstance(push, dict) or not push.get("url"):
        return None
    pushed = pool_ref.public_url(str(push["url"]))
    named = str(push.get("remote") or "")
    where = f"{pushed} ({named} on the daemon)" if named else pushed
    mine = pool_ref.remote_url(repo, remote)
    if mine is None:
        return f"the daemon pushed to {where}, and this clone has no remote {remote!r}"
    if pool_ref.repo_key(mine) == pool_ref.repo_key(pushed):
        return None
    return (f"the daemon pushed to {where}, but this worker fetches from {remote} = {mine}: "
            f"another repository (make the daemon's push remote for this workspace and "
            f"this worker's workspace remote name one repository)")

KINDS = ("sweep", "shard", "targeted")


#: How long a lease may run as a whole, in seconds (claunch-i5bqz.48). The
#: daemon sends its setting ``pool_lease_limit`` in the job as ``lease_limit``;
#: a job from a daemon older than the setting names none and gets this.
DEFAULT_LEASE_LIMIT = 10800.0


def lease_limit_of(job: dict) -> float:
    """The job's ``lease_limit`` when it is a positive number, else
    :data:`DEFAULT_LEASE_LIMIT`."""
    value = job.get("lease_limit")
    if isinstance(value, bool):
        return float(DEFAULT_LEASE_LIMIT)
    try:
        limit = float(value)
    except (TypeError, ValueError):
        return float(DEFAULT_LEASE_LIMIT)
    return limit if limit > 0 and limit == limit and limit != float("inf") else float(DEFAULT_LEASE_LIMIT)


def checkout_repeat_of(job: dict) -> int:
    """How many slots may fail with the same error before the lease is given
    back (claunch-efwmg): the daemon's ``pool_checkout_repeat`` as the lease
    carries it, else ``worker_slots.CHECKOUT_REPEAT``."""
    value = job.get("checkout_repeat")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 1:
        return worker_slots.CHECKOUT_REPEAT
    return int(value)


def runs_root() -> Path:
    return config.launcher_home() / "worker" / "runs"


def window_class(kind: str) -> str:
    """The window class a lease's suite runs as (the conftest reads it)."""
    return test_window.SWEEP if kind in ("sweep", "shard") else test_window.TARGETED


def default_setup(checkout: Path) -> Optional[List[str]]:
    """The borrower's ``uv sync`` rule, and the same command for a uv
    project without a committed ``uv.lock`` (this repository has none)."""
    command = test_exec.setup_command(checkout)
    if command is not None:
        return command
    if not (checkout / "pyproject.toml").exists():
        return None
    try:
        import tomllib
    except ImportError:  # Python < 3.11
        return ["uv", "sync"]
    try:
        doc = tomllib.loads((checkout / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ["uv", "sync"]
    extras = (doc.get("project") or {}).get("optional-dependencies") or {}
    return ["uv", "sync", "--extra", "test"] if "test" in extras else ["uv", "sync"]


def write_argsfile(path: Path, files: List[str]) -> Path:
    """One test path per line, the form ``pytest @file`` reads."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{f}\n" for f in files), encoding="utf-8")
    return path


def check_files(files: Any) -> Optional[str]:
    """Why the job's ``files`` cannot be run, or None. Each must be a path
    inside the checkout (no absolute path, no ``..``)."""
    if files is None:
        return None
    if not isinstance(files, list) or not all(isinstance(f, str) and f for f in files):
        return "files must be a list of paths"
    for f in files:
        if test_exec._escapes(f.split("::", 1)[0]):
            return f"file {f!r} is outside the checkout"
    return None


#: The word of a command job the worker replaces with its Python
#: (``test_window.PYTHON_TOKEN``, written by the requester).
PYTHON_TOKEN = test_window.PYTHON_TOKEN


def check_command(command: Any):
    """A lease's ``command``: None (a pytest job), the word list, or the
    text of why the worker refuses it."""
    if command is None:
        return None
    # The first word is the program and must name one; a later word is an
    # argument and may be empty (``pytest -m ''`` is an ordinary argv).
    if (not isinstance(command, list) or not command
            or not isinstance(command[0], str) or not command[0]
            or not all(isinstance(w, str) for w in command)):
        return "command must be a non-empty list of words"
    return list(command)


def resolve_command(command: List[str], python: Optional[Path],
                    path: Optional[str]):
    """The argv of a command job: the Python token becomes ``python``; the
    first word, a bare program name, is found on ``path``. Returns the text
    of the refusal when the program is not on this machine."""
    argv = [str(python) if word == PYTHON_TOKEN and python is not None else word
            for word in command]
    first = argv[0]
    if command[0] != PYTHON_TOKEN and not os.path.isabs(first) and os.sep not in first \
            and "/" not in first:
        found = shutil.which(first, path=path)
        if found is None:
            return f"the command's program {first!r} is not on this worker's PATH"
        argv[0] = found
    return argv


def junit_counts(text: Optional[str]) -> Optional[Dict[str, int]]:
    """``{passed, failed, skipped, errors}`` from a junit report."""
    if not text:
        return None
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    total = failed = errors = skipped = 0
    for suite in suites:
        try:
            total += int(suite.get("tests") or 0)
            failed += int(suite.get("failures") or 0)
            errors += int(suite.get("errors") or 0)
            skipped += int(suite.get("skipped") or 0)
        except ValueError:
            return None
    return {"passed": max(0, total - failed - errors - skipped), "failed": failed,
            "skipped": skipped, "errors": errors}


#: ``junit_mode`` values of a result: what the ``junit`` field holds.
#: ``full`` the file as pytest wrote it; ``minimal`` every testcase with only
#: its ``classname``, ``file`` and ``name`` and an empty marker of its verdict
#: (the file was over ``JUNIT_MAX``); ``failed-only`` just the failed and
#: errored testcases (even the minimal report was over the limit); ``dropped``
#: nothing (no file, or one that does not parse); ``none`` a job with no junit.
JUNIT_MODES = ("full", "minimal", "failed-only", "dropped", "none")


def _case_xml(classname: str, file: str, name: str, verdict: str, time: str = "") -> str:
    attrs = f"classname={quoteattr(classname)} name={quoteattr(name)}"
    if file:
        attrs += f" file={quoteattr(file)}"
    if time:
        attrs += f" time={quoteattr(time)}"
    return f"<testcase {attrs}>{verdict}</testcase>"


def _skipped_xml(mark: ET.Element) -> str:
    """A ``<skipped>`` with what ``sweep.parse_skips`` reads: ``type`` (an
    ``xfail`` is told from a skip by it), ``message``, and for a module skipped
    at collection the text that holds the reason."""
    attrs = "".join(f" {k}={quoteattr(mark.get(k) or '')}" for k in ("type", "message")
                    if mark.get(k) is not None)
    text = mark.text if mark.get("message") == "collection skipped" else None
    return f"<skipped{attrs}>{escape(text.strip())}</skipped>" if text else f"<skipped{attrs}/>"


def shrink_junit(path: Path, limit: int) -> Dict[str, Any]:
    """Read the junit report at ``path`` for a result: ``{text, mode, bytes,
    counts, reason}``. A report within ``limit`` goes whole. A bigger one is
    read as a stream and rewritten with only what the daemon reads from it
    (``pool_baseline.parse_junit``: each testcase's id and whether it failed,
    errored, was skipped or passed), so its verdict survives; if even that is
    over ``limit`` the passed and skipped testcases go and the failed and
    errored ones stay. ``counts`` come from every testcase of the file."""
    out: Dict[str, Any] = {"text": None, "mode": "dropped", "bytes": None,
                           "counts": None, "reason": None}
    try:
        size = path.stat().st_size
    except OSError as exc:
        out["reason"] = f"no junit file ({exc.__class__.__name__})"
        return out
    out["bytes"] = size
    if size <= limit:
        try:
            out.update(text=path.read_text(encoding="utf-8", errors="replace"), mode="full")
        except OSError as exc:
            out["reason"] = f"junit file unreadable ({exc.__class__.__name__})"
        return out
    verdict_tag = {"failed": "<failure/>", "error": "<error/>", "skipped": "<skipped/>",
                   "passed": ""}
    bad: List[str] = []
    rest: List[str] = []
    counts = {"passed": 0, "failed": 0, "skipped": 0, "errors": 0}
    try:
        for _, elem in ET.iterparse(str(path), events=("end",)):
            if elem.tag != "testcase":
                continue
            kinds = {child.tag for child in elem}
            kind = ("error" if "error" in kinds else "failed" if "failure" in kinds
                    else "skipped" if "skipped" in kinds else "passed")
            mark = elem.find("skipped") if kind == "skipped" else None
            xml = _case_xml(elem.get("classname") or "", elem.get("file") or "",
                            elem.get("name") or "",
                            _skipped_xml(mark) if mark is not None else verdict_tag[kind],
                            elem.get("time") or "")
            counts["errors" if kind == "error" else kind] += 1
            (bad if kind in ("failed", "error") else rest).append(xml)
            elem.clear()
    except (ET.ParseError, OSError) as exc:
        out["reason"] = (f"{size} bytes, over the {limit} limit, and it does not parse "
                         f"({exc.__class__.__name__})")
        return out

    def render(cases: List[str]) -> str:
        total = sum(counts.values())
        return ('<testsuite name="claunch-reduced" '
                f'tests="{total}" failures="{counts["failed"]}" errors="{counts["errors"]}" '
                f'skipped="{counts["skipped"]}">' + "".join(cases) + "</testsuite>")

    text = render(bad + rest)
    mode = "minimal"
    if len(text.encode("utf-8")) > limit:
        text, mode = render(bad), "failed-only"
    out.update(text=text, mode=mode, counts=counts,
               reason=f"{size} bytes, over the {limit} limit")
    return out


def outcome_of(exit_code: int) -> str:
    return "passed" if exit_code == 0 else "failed" if exit_code == 1 else "error"


#: Characters of the running command the heartbeat carries (after masking).
COMMAND_MAX = 200
# pytest's own progress words: ``[ 42%]`` at the end of a ``-q`` line, and
# the count it collected (``collected 123 items``, or xdist's ``[123 items]``).
_PERCENT = re.compile(r"\[\s*(\d{1,3})%\]")
_TOTAL = re.compile(r"(?:collected (\d+) items?|\[(\d+) items?\])")


class PytestProgress:
    """The last ``[ NN%]`` and the collected count in a pytest run's output,
    read as the output comes (a chunk may end inside the words)."""

    def __init__(self) -> None:
        self.percent: Optional[int] = None
        self.total: Optional[int] = None
        self._tail = ""

    def feed(self, text: str) -> None:
        text = self._tail + text
        for m in _TOTAL.finditer(text):
            self.total = int(m.group(1) or m.group(2))
        found = _PERCENT.findall(text)
        if found:
            self.percent = min(100, int(found[-1]))
        self._tail = text[-32:]

    def view(self) -> Optional[dict]:
        if self.percent is None and self.total is None:
            return None
        out: Dict[str, int] = {}
        if self.percent is not None:
            out["percent"] = self.percent
        if self.total is not None:
            out["total"] = self.total
        return out


class Release(Exception):
    """This worker gives the lease back: the job goes to another worker."""

    #: What the release body carries besides its reason (``checkout_failed``).
    extra: Dict[str, Any] = {}


class CheckoutRelease(Release):
    """The checkout failed the same way in more than one slot (claunch-efwmg):
    the release says so, and the daemon ends the lease ``checkout-failed``
    and runs the request on its own machine. A daemon from before reads
    the release as any other."""

    def __init__(self, error: str, attempts: int) -> None:
        super().__init__(f"checkout failed {attempts} time(s) with the same error: {error}")
        self.extra = {"checkout_failed": {"error": error, "attempts": attempts}}


class Refuse(Exception):
    """The lease cannot run anywhere as given: answered ``outcome: error``."""


class LeaseRun:
    """One lease from start to cleanup.

    ``post(path, body)`` is the daemon call (``worker_process`` binds the
    connection and the worker token); it returns ``(status, body)`` and
    raises ``worker_transport.Unreachable``. ``workspace`` is the worker's
    entry for the job's workspace (None when it has none). ``kill`` ends a
    process tree (``test_exec.kill_tree``).
    """

    setup_of = staticmethod(default_setup)
    python_of = staticmethod(test_exec._python)

    def __init__(self, lease: dict, *, post: Callable[[str, dict], Awaitable[tuple]],
                 workspace: Optional[dict], width: int, platform: dict,
                 root: Optional[Path] = None, kill=test_exec.kill_tree,
                 result_deadline: float = 60.0, uv_system_certs: bool = False,
                 secrets: Iterable[str] = (), flush_every: float = worker_logs.FLUSH_EVERY,
                 allow_commands: bool = True) -> None:
        self.lease = lease
        self.lease_id = str(lease["lease_id"])
        self.job = dict(lease.get("job") or {})
        self.kind = self.job.get("kind") or "targeted"
        self.width = max(1, int(width))
        self.phase = "fetching"
        self.outcome: Optional[str] = None
        self.note = ""
        self._post = post
        self._workspace = workspace
        self._uv_system_certs = bool(uv_system_certs)
        self._platform = platform
        self._root = root or runs_root()
        self._kill = kill
        self._result_deadline = result_deadline
        self.state: dict = {}
        self._redact = log_redact.Redactor([*log_redact.secret_env_values(), *secrets])
        self.log = worker_logs.LeaseLog(self._redact)
        self._phase_started = time.monotonic()
        self.command: Optional[str] = None  # the phase's last command, masked
        self.pytest = PytestProgress()
        self._flush_every = flush_every
        # Whether a lease may run a command other than pytest (worker setting
        # ``allow_commands``, claunch-i5bqz.32, .38).
        self._allow_commands = bool(allow_commands)

    # ---- the process tree, for the usage meter ------------------------- #

    def pids(self) -> List[int]:
        proc = self.state.get("proc")
        return [proc.pid] if proc is not None and proc.returncode is None else []

    def progress_facts(self) -> dict:
        """What the heartbeat reports besides the phase: seconds since the
        running command last printed, and whether it is alive. Absent between
        commands (claunch-i5bqz.23)."""
        proc = self.state.get("proc")
        if proc is None:
            return {}
        stamp = self.state.get("last_output")
        out = {"proc_alive": proc.returncode is None}
        if stamp is not None:
            out["output_idle"] = round(max(0.0, time.monotonic() - stamp), 1)
        return out

    def activity(self) -> dict:
        """What the lease is doing inside its phase (claunch-i5bqz.26.1):
        seconds in the phase, its last command (masked, cut), the running
        process and pytest's progress. ``output_idle``/``proc_alive`` stay
        the .23 fields beside it."""
        out: Dict[str, Any] = {
            "phase_age": round(max(0.0, time.monotonic() - self._phase_started), 1)}
        if self.command:
            out["command"] = self.command
        proc = self.state.get("proc")
        if proc is not None and proc.returncode is None:
            out["pid"] = proc.pid
        if self.phase == "testing":
            progress = self.pytest.view()
            if progress is not None:
                out["pytest"] = progress
        return out

    def _set_phase(self, phase: str) -> None:
        if phase != self.phase:
            self._phase_started = time.monotonic()
            self.command = None
        self.phase = phase

    def _line(self, phase: str, text: str) -> None:
        """A line of the worker's own in the phase's log; a ``$ `` line is
        the phase's command from here on."""
        if text.startswith("$ ") and phase == self.phase:
            self.command = self._redact(text[2:])[:COMMAND_MAX]
        self.log.line(phase, text)

    def _output(self, phase: str, text: str) -> None:
        if phase == "testing":
            self.pytest.feed(text)
        self.log.output(phase, text)

    # ---- calls ------------------------------------------------------------ #

    async def _progress(self, phase: str, detail: str = "") -> None:
        self._set_phase(phase)
        from .worker_transport import Unreachable

        try:
            status, body = await self._post(
                f"/pool/lease/{self.lease_id}/progress",
                {"protocol": 1, "phase": phase, "detail": detail[:200]})
        except Unreachable:
            return  # the heartbeat decides whether the daemon is gone
        if status == 410 or body.get("cancel"):
            raise asyncio.CancelledError()

    async def _release(self, reason: str, extra: Optional[Dict[str, Any]] = None) -> None:
        from .worker_transport import Unreachable

        with contextlib.suppress(Unreachable):
            await self._post(f"/pool/lease/{self.lease_id}/release",
                             {"protocol": 1, "reason": reason[:500], **(extra or {})})

    async def _send_result(self, body: dict) -> str:
        """Post the result, retrying while the daemon may still take it."""
        from .worker_transport import Unreachable

        deadline = time.monotonic() + self._result_deadline
        while True:
            try:
                status, answer = await self._post(f"/pool/lease/{self.lease_id}/result", body)
            except Unreachable as exc:
                last = f"unanswered: {exc}"
            else:
                if status == 200 and answer.get("accepted"):
                    return "accepted"
                if status in (404, 409, 410):
                    return f"discarded ({answer.get('code') or status})"
                last = f"HTTP {status} {answer.get('code') or ''}".strip()
            if time.monotonic() >= deadline:
                return last
            await asyncio.sleep(2.0)

    # ---- the log ---------------------------------------------------------- #

    async def _pump(self) -> None:
        """Upload the phase output every ``flush_every`` seconds."""
        while await self.log.upload(self._post, self.lease_id):
            await asyncio.sleep(self._flush_every)

    async def _flush_log(self, pump: asyncio.Task) -> None:
        """What is left of the output, before the result or the release
        ends the lease (the daemon takes pieces after, but a reader polling
        the finished lease should find it whole)."""
        pump.cancel()
        await asyncio.gather(pump, return_exceptions=True)
        with contextlib.suppress(Exception):
            await self.log.drain(self._post, self.lease_id, time.monotonic() + 10.0)

    async def _run_logged(self, phase: str, argv: List[str], **kwargs):
        """``test_exec._run_proc`` with the command, its output and its end
        in the phase's log."""
        self._line(phase, "$ " + " ".join(str(a) for a in argv))
        started = time.monotonic()
        try:
            code, out = await test_exec._run_proc(
                argv, state=self.state, kill=self._kill,
                on_output=lambda text: self._output(phase, text), **kwargs)
        except test_exec.RunTimeout:
            self.log.line(phase, f"[killed: no end after {time.monotonic() - started:.1f}s]")
            raise
        self.log.line(phase, f"[exit {code} after {time.monotonic() - started:.1f}s]")
        return code, out

    # ---- the run ---------------------------------------------------------- #

    async def run(self) -> str:
        """Run the lease to its end. Returns what became of it:
        ``accepted``, ``discarded (...)``, ``released: <reason>`` or
        ``cancelled``."""
        workdir = self._root / self.lease_id
        clock = time.monotonic()
        pump = asyncio.ensure_future(self._pump())
        try:
            try:
                body = await self._bounded(workdir, clock)
            except Release as exc:
                self.outcome = "released"
                self.note = str(exc)
                self.log.line(self.phase, f"[released: {exc}]")
                await self._flush_log(pump)
                await self._release(str(exc), exc.extra)
                return f"released: {exc}"
            except Refuse as exc:
                self.log.line(self.phase, f"[refused: {exc}]")
                body = self._result("error", None, f"{exc}\n", clock)
            except test_exec.RunTimeout as exc:
                self._cut_short()
                self.log.line(self.phase, f"[timeout: {exc}]")
                body = self._result("timeout", None, f"{exc}\n", clock)
            except asyncio.CancelledError:
                self._cut_short()
                self.outcome = "cancelled"
                raise
            except Exception as exc:  # noqa: BLE001 -- any failure is an error result
                self._cut_short()
                log.warning("lease %s failed: %s", self.lease_id, exc)
                self.log.line(self.phase, f"[error: {exc}]")
                body = self._result("error", None, f"{exc}\n", clock)
            self.outcome = body["outcome"]
            self._set_phase("reporting")
            with contextlib.suppress(asyncio.CancelledError):
                await self._progress("reporting")
            self.log.line("reporting", f"[outcome {body['outcome']}, exit {body['exit_code']}, "
                                       f"{body['duration']}s]")
            await self._flush_log(pump)
            verdict = await self._send_result(body)
            self.note = verdict
            return verdict
        finally:
            if not pump.done():
                pump.cancel()
                await asyncio.gather(pump, return_exceptions=True)
            proc = self.state.get("proc")
            if proc is not None and proc.returncode is None:
                self._cut_short()
                self._kill(proc)
            ended = await test_exec._uncancelled(asyncio.to_thread(
                self._cleanup, self.state.get("repo"), workdir, self.state.get("basetemp")))
            if ended is False:
                self.log.line(self.phase, "[cleanup: git did not end; the slot is kept dirty]")
                self._cut_short()
            await test_exec._uncancelled(asyncio.to_thread(self._release_slot))

    async def _bounded(self, workdir: Path, clock: float) -> dict:
        """:meth:`_execute` within the lease's limit. The limit counts from the
        start of the run and covers every phase; a command under it is ended
        by the cancel (``test_exec._run_proc``) and the run takes the
        ``timeout`` path. ``job.timeout``, the testing command's own limit,
        still applies inside it, so the smaller of the two ends the run."""
        limit = lease_limit_of(self.job)
        try:
            return await asyncio.wait_for(self._execute(workdir, clock), limit)
        except asyncio.TimeoutError:
            raise test_exec.RunTimeout(f"the lease did not end in {limit:.0f}s "
                                       f"(lease limit, phase {self.phase})") from None

    def _cut_short(self) -> None:
        """The run ended without its processes finishing: what they left in
        the slot's environment directories is not known, so the slot goes."""
        slot = self.state.get("slot")
        if slot is not None:
            slot.dirty = True

    def _release_slot(self) -> None:
        slot = self.state.pop("slot", None)
        if slot is not None:
            worker_slots.release(slot, lambda line: log.info("lease %s: %s", self.lease_id, line))

    @staticmethod
    def _cleanup(repo: Optional[str], workdir: Path, basetemp: Optional[Path]) -> bool:
        """The checkout, the work directory and the lease's pytest basetemp.
        The daemon's basetemp reaper sweeps by session name and has no
        session for a pool lease on a worker machine, so nothing else
        removes ``pool-<lease_id>w`` (claunch-i5bqz.2 review R1)."""
        ended = test_exec.remove_checkout(repo, workdir, workdir / "checkout")
        if basetemp is not None:
            shutil.rmtree(basetemp, ignore_errors=True)
        return ended

    def _result(self, outcome: str, exit_code: Optional[int], output: str,
                clock: float, junit: Optional[str] = None,
                report: Optional[Dict[str, Any]] = None) -> dict:
        report = report or {}
        return {
            "protocol": 1,
            "outcome": outcome,
            "exit_code": exit_code,
            "platform": self._platform,
            "commit": self.job.get("commit"),
            "tree": self.state.get("tree"),
            "duration": round(time.monotonic() - clock, 1),
            "counts": report.get("counts") or junit_counts(junit),
            "output_tail": output[-test_exec.OUTPUT_TAIL:],
            "junit": junit,
            # What ``junit`` is and how big the file was (claunch-i5bqz.44): a
            # daemon of the version before them reads neither and is not
            # told anything it would misread.
            "junit_mode": report.get("mode") or ("full" if junit else "none"),
            "junit_bytes": report.get("bytes"),
            "origin": self.job.get("origin") or {},
            "setup": self.state.get("setup"),
        }

    async def _setup(self, checkout: Path, ws: dict) -> None:
        """Prepare the checkout by the setup protocol (``pool_setup``):
        the workspace setting, else the checkout's ``.claunch/pool.yaml``,
        else claunch's lockfile rule; none of them, or a step that fails,
        refuses the lease (the request runs locally). What ran is kept in
        ``state["setup"]`` and goes out with the result."""
        try:
            plan = pool_setup.plan_for(
                checkout, workspace_setup=ws.get("setup"),
                os_name=str(self._platform.get("os") or "linux"),
                uv_rule=self.setup_of, default_timeout=test_exec.SETUP_TIMEOUT)
        except pool_setup.SetupError as exc:
            raise Refuse(f"setup: {exc}") from None
        if plan is None:
            raise Refuse("no setup for this checkout: the workspace sets no setup command, "
                         f"the checkout has no {pool_setup.FILE} and no lockfile claunch knows "
                         "(uv.lock/pyproject.toml, package-lock.json, pnpm-lock.yaml)")
        record: dict = {"source": plan.source, "origin": plan.origin, "steps": [],
                        "skipped": False, "reason": "fresh checkout", "slot": None}
        self.state["setup"] = record
        slot = self.state.get("slot")
        stamp_file = fp = None
        if slot is not None:
            # The stamp the last setup in this slot left decides whether this
            # one runs. The input files are hashed now, before the steps: a
            # ``uv sync`` that writes an uncommitted ``uv.lock`` leaves a file
            # the next lease's ``git clean`` removes.
            record["slot"] = slot.number
            stamp_file = worker_slots.stamp_path(checkout)
            fp = tree_setup.fingerprint(checkout, str(self._platform.get("os") or "linux"))
            stamp = tree_setup.read_stamp(stamp_file) if stamp_file else None
            why = worker_slots.why_setup(stamp, fp, plan, checkout)
            if why is None:
                record["skipped"], record["reason"] = True, "stamp holds"
                self._line("setup", f"[setup skipped: slot {slot.number} holds the stamp of "
                                    f"{plan.source} setup]")
                return
            record["reason"] = why
            self._line("setup", f"[setup runs: {why}]")
            if stamp_file is not None:
                with contextlib.suppress(OSError):
                    stamp_file.unlink()
        env = dict(os.environ)
        for name in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "CLAUNCH_SESSION"):
            env.pop(name, None)
        if self._uv_system_certs:
            # Only the setup commands: a test run must not depend on the proxy's CA.
            # A value the worker's own environment already holds stays.
            env.setdefault("UV_SYSTEM_CERTS", "1")
        total = len(plan.steps)
        for index, step in enumerate(plan.steps, 1):
            if step.argv is None:
                self._line("setup", f"[step {index}/{total} skipped: {step.text}]")
                record["steps"].append({"command": step.text, "skipped": True})
                continue
            await self._progress("setup", f"{index}/{total} {step.text}")
            started = time.monotonic()
            code, out = await self._run_logged("setup", step.argv, cwd=checkout, env=env,
                                               timeout=step.timeout)
            record["steps"].append({"command": step.text, "exit": code,
                                    "seconds": round(time.monotonic() - started, 1)})
            if code != 0:
                raise Refuse(f"setup step {index}/{total} ({plan.source}) {step.text} "
                             f"exit {code}: {out[-400:]}")
        if stamp_file is not None and fp is not None:
            try:
                tree_setup.write_stamp(stamp_file, fp, checkout, plan,
                                       extra={"env_paths": worker_slots.env_paths(checkout)})
            except OSError as exc:
                self._line("setup", f"[stamp not written: {exc}]")

    async def _execute(self, workdir: Path, clock: float) -> dict:
        job = self.job
        ws = self._workspace
        if not ws:
            raise Release(f"workspace {job.get('workspace')!r} is not set up on this worker")
        repo = str(Path(ws["path"]))
        if not (Path(repo) / ".git").exists():
            raise Release(f"workspace {job.get('workspace')!r}: {repo} is not a git clone")
        command_job = check_command(job.get("command"))
        if isinstance(command_job, str):
            raise Refuse(f"the worker refused the job: {command_job}")
        if command_job is not None and not self._allow_commands:
            raise Refuse(f"the worker does not allow commands "
                         f"(workspace {job.get('workspace')!r}, setting allow_commands)")
        args = [str(a) for a in job.get("args") or []]
        refused = test_exec.vet_borrow({"pytest_args": args, "rel_cwd": ""})
        if refused:
            raise Refuse(f"the worker refused the job: {refused}")
        files = job.get("files")
        refused = check_files(files)
        if refused:
            raise Refuse(f"the worker refused the job: {refused}")
        commit = str(job.get("commit") or "")
        expected = str(job.get("tree") or "")
        if not commit or not expected:
            raise Refuse("the lease names no commit or tree")

        await self._progress("fetching", commit[:12])
        remote = ws.get("remote") or "origin"
        mismatch = await asyncio.to_thread(push_mismatch, repo, remote, job.get("push"))
        if mismatch:
            self._line("fetching", f"[{mismatch}]")
        # Said in the thread, written on the loop (the log is the loop's) as
        # it is said: a fetch that hangs shows its command while it hangs.
        loop = asyncio.get_running_loop()

        def say(line: str) -> None:
            loop.call_soon_threadsafe(self._line, "fetching", line)

        try:
            await asyncio.to_thread(test_exec.fetch_commit, repo, remote, commit, job.get("ref"),
                                    say)
        except RuntimeError as exc:
            said = f"commit not available: {exc}"
            raise Release(f"{said}; {mismatch}" if mismatch else said) from None

        await self._progress("checkout")
        workdir.mkdir(parents=True, exist_ok=True)
        self.state["repo"] = repo
        if worker_slots.is_baseline(job):
            # A baseline's failures excuse every later verdict on the
            # platform: it runs in a checkout nothing has touched.
            checkout = workdir / "checkout"
            self._line("checkout", f"$ git -C {repo} worktree add --detach {checkout} {commit}")
            await asyncio.to_thread(test_exec.add_detached, repo, checkout, commit)
        else:
            def say_checkout(line: str) -> None:
                loop.call_soon_threadsafe(self._line, "checkout", line)

            try:
                slot = await asyncio.to_thread(worker_slots.acquire, str(job.get("workspace")),
                                               repo, commit, say_checkout,
                                               repeat=checkout_repeat_of(job))
            except worker_slots.CheckoutFailed as exc:
                raise CheckoutRelease(exc.error, exc.attempts) from None
            except worker_slots.SlotError as exc:
                raise Refuse(str(exc)) from None
            self.state["slot"] = slot
            checkout = slot.checkout
        tree = await asyncio.to_thread(test_exec.tree_of, checkout)
        self.state["tree"] = tree
        self.log.line("checkout", f"tree {tree}, lease {expected}")
        if tree != expected:
            raise Release(f"tree mismatch: checkout {tree[:12]}, lease {expected[:12]}")
        info = {"pytest_args": args, "rel_cwd": ""}
        await asyncio.to_thread(test_exec._lent_cwd, checkout, info)

        await self._progress("setup")
        await self._setup(checkout, ws)
        python: Optional[Path] = None
        if command_job is None or PYTHON_TOKEN in command_job:
            python = Path(ws["python"]) if ws.get("python") else self.python_of(checkout)
            if command_job is not None and not ws.get("python") and not python.exists():
                # A checkout that is not a uv project has no environment of
                # its own (gds6 is an npm project whose runner is a stdlib
                # script): the worker's own interpreter runs it.
                python = Path(sys.executable)
            if not python.exists():
                raise Refuse(f"no Python interpreter at {python}")
        # Setup ran code in the checkout and could have moved a link.
        await asyncio.to_thread(test_exec._lent_cwd, checkout, info)

        await self._progress("testing")
        home = workdir / "home"
        home.mkdir(parents=True, exist_ok=True)
        result_file = workdir / "result.json"
        junit = workdir / "junit.xml"
        basetemp = pytest_basetemp.ensure(pytest_basetemp.root()) / f"pool-{self.lease_id}w"
        self.state["basetemp"] = basetemp
        env = test_exec.suite_env(home, grant_id=f"pool-{self.lease_id}",
                                  cls=window_class(self.kind), width=self.width,
                                  result_file=result_file)
        timeout = job.get("timeout")
        if command_job is not None:
            argv = resolve_command(command_job, python, env.get("PATH"))
            if isinstance(argv, str):
                raise Refuse(argv)
            code, output = await self._run_logged(
                "testing", argv, cwd=checkout,
                timeout=float(timeout) if timeout else None, env=env)
            # The exit code is the command's own answer, replayed to the
            # requester; ``error`` would send the request back to run locally.
            return self._result("passed" if code == 0 else "failed", code, output, clock, None)
        argv = [str(python), "-m", "pytest", *args]
        if files:
            argv.append("@" + str(write_argsfile(workdir / "args.txt", files)))
        argv += [f"--basetemp={basetemp}", f"--junit-xml={junit}", "-o", "junit_family=xunit1"]
        code, output = await self._run_logged(
            "testing", argv, cwd=checkout,
            timeout=float(timeout) if timeout else None, env=env)
        report = await asyncio.to_thread(shrink_junit, junit, test_exec.JUNIT_MAX)
        if report["mode"] != "full":
            # A report that could not go whole is told here, with its size: the
            # lease's log is where a person looks for why the daemon saw less.
            self.log.line("reporting", f"[junit {report['reason'] or 'not sent'}: "
                                       f"sent as {report['mode']}"
                                       + (f", {len(report['text'])} bytes" if report["text"] else "")
                                       + "]")
        return self._result(outcome_of(code), code, output, clock, report["text"], report)


def platform_info(*, system: Optional[str] = None, release: Optional[str] = None,
                  machine: Optional[str] = None, python: Optional[str] = None,
                  proc_version: Optional[str] = None) -> dict:
    """The ``platform`` the protocol carries (section 2.2). Every input is
    injectable; WSL is read from ``/proc/version``."""
    system = (system or platform_mod.system()).lower()
    os_name = {"windows": "windows", "darwin": "macos"}.get(system, "linux")
    out = {
        "os": os_name,
        "arch": (machine or platform_mod.machine() or "").lower() or "unknown",
        "release": release or platform_mod.release(),
        "python": python or platform_mod.python_version(),
    }
    if os_name == "linux":
        if proc_version is None:
            try:
                proc_version = Path("/proc/version").read_text(encoding="utf-8", errors="replace")
            except OSError:
                proc_version = ""
        if "microsoft" in proc_version.lower():
            out["wsl"] = True
    return out
