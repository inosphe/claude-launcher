"""One-way backup of a shared-server board to its code repo (claunch-v9bpb).

**Backup only.** The user's decision (2026-11-21, Thread #15, plan
``dec-sync-*``): the boards push to ``refs/dolt/data`` in their own git
repositories and nothing ever pulls from there. Recovery is a deliberate,
manual act; nothing in this module runs in that direction.

Four rules the module exists to keep:

* **Never adopt.** ``bd dolt push`` will derive a Dolt remote from the git
  ``origin`` when none is configured, and that turns a wrapper into an
  unconsented remote registration. Every push here passes ``--no-adopt
  --remote <name>`` and the remote is registered explicitly by claunch.
* **Never force.** A remote that is ahead is a state a person must look at.
  ``--force`` does not appear in this file, and the caller reports the refusal
  rather than retrying it.
* **Never ``sync.remote``.** ``bd init`` used to write that key and the user
  had it removed from all four boards. Nothing here writes it back.
* **Commits before pushing.** ``bd dolt push`` sends commits, not working-set
  changes. ``dolt.auto-commit`` defaults to ``on`` (measured), but a board
  that turned it ``off`` would push nothing while reporting success, so the
  setting is read and a ``bd dolt commit`` happens first when it is not on.

The debounce is the interesting part and it is deliberately NOT a timer: a
board is pushed ``quiet`` seconds after its LAST write, which a periodic
sweep can decide by comparing the recorded write time with the clock. That
makes the rule testable without sleeping and keeps the daemon loop out of it.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import cli_beads, beads_service

log = logging.getLogger(__name__)

#: Seconds of quiet after the last write before the push is due. The user's
#: default; ``backup.quiet_s`` overrides it per machine.
DEFAULT_QUIET_S = 600.0

#: Seconds between safety-net pushes when a board saw no writes at all. The
#: user asked for one a day; a board with no writes is pushed anyway because
#: "nothing changed" is a belief and a daily push is how it stays checked.
DEFAULT_DAILY_S = 86400.0

#: The Dolt remote name claunch registers. Deliberately the same word as git's
#: ``origin`` because it points at the same repository -- but it is a Dolt
#: remote, registered by claunch, and the wrapper always names it explicitly.
REMOTE_NAME = "origin"


class BackupError(Exception):
    """A backup step failed and the caller must report it, not retry."""


@dataclass
class BoardBackup:
    """What is known about one board's backup."""

    name: str
    root: Path
    db: Path
    #: Epoch seconds of the last write seen, or ``None`` when none since the
    #: daemon started. ``None`` is not 0: it means "no write to debounce".
    last_write: Optional[float] = None
    #: Epoch seconds of the last SUCCESSFUL push, from the state file.
    last_push: Optional[float] = None
    #: The last failure, kept so the dashboard can show it. Cleared by success.
    last_error: str = ""
    #: The last successful push's ref, for the dashboard.
    last_ref: str = ""

    def due(self, now: float, quiet: float = DEFAULT_QUIET_S,
            daily: float = DEFAULT_DAILY_S) -> bool:
        """Whether a push is due, by the user's two rules.

        ``quiet`` since the last WRITE, or ``daily`` since the last PUSH when
        there were no writes at all. A board that has never been pushed and
        never written is not due -- there is nothing to send and no schedule
        to keep.
        """
        if self.last_write is not None and now - self.last_write >= quiet:
            return True
        if self.last_push is None:
            return False
        return now - self.last_push >= daily


def state_path(launcher_home: Optional[Path] = None) -> Path:
    """Where the last-push state lives. Inside the launcher home, not a board."""
    root = launcher_home or Path(os.path.expanduser("~/.claude-launcher"))
    return Path(root) / "beads-backup.json"


def load_state(path: Optional[Path] = None) -> Dict[str, dict]:
    """The recorded state, or ``{}``. A corrupt file is not fatal.

    A board whose state cannot be read is treated as never pushed: that costs
    one push, and refusing to start would cost the backup.
    """
    p = path or state_path()
    try:
        raw = p.read_text()
    except OSError:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def save_state(state: Dict[str, dict], path: Optional[Path] = None) -> None:
    p = path or state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False))
    tmp.replace(p)


def _run(argv: Sequence[str], cwd: str, *, timeout: float = 300.0,
         env: Optional[dict] = None) -> Tuple[int, str, str]:
    if env:
        env = {**os.environ, **env}
    try:
        proc = subprocess.run(argv, cwd=cwd, check=False, capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout}s"
    return proc.returncode, proc.stdout, proc.stderr


def register_remote(board: BoardBackup, url: str,
                    runner: Callable = _run) -> str:
    """Give the board its Dolt remote, explicitly. Answers the remote name.

    ``bd dolt remote add`` refuses a URL that equals the git origin unless
    ``--allow-git-origin`` is passed; our URLs ARE the git origin on purpose,
    so the flag is the documented way through rather than a workaround.
    """
    code, out, err = runner(
        [cli_beads.BINARY, "--db", str(board.db), "dolt", "remote", "add",
         REMOTE_NAME, url, "--allow-git-origin"], str(board.root))
    if code != 0:
        raise BackupError(
            f"{board.name}: dolt remote add failed ({code}): "
            f"{(err or out).strip()[:300]}")
    return REMOTE_NAME


def auto_commit_setting(board: BoardBackup, runner: Callable = _run) -> str:
    """``dolt.auto-commit`` as bd reports it, lowercased, or ``""``."""
    code, out, _ = runner(
        [cli_beads.BINARY, "--db", str(board.db), "config", "get",
         "dolt.auto-commit"], str(board.root))
    if code != 0:
        return ""
    return out.strip().lower()


def push(board: BoardBackup, runner: Callable = _run) -> Tuple[str, bool]:
    """Push the flipped board. Answers ``(message, ok)``; never raises.

    Failure is a RESULT here, not an exception: the caller records it for the
    dashboard and goes on to the next board. An exception would end the sweep
    and leave the remaining boards unbacked.
    """
    # **No remote registered, nothing happens.** ``--no-adopt`` stops bd
    # DERIVING a remote from the git origin, but a wrapper that pushes anyway
    # would still be acting on a board whose owner never chose a target. The
    # remote is registered by claunch, explicitly, or this board is skipped.
    if REMOTE_NAME not in registered_remotes(board, runner=runner):
        return ("no Dolt remote is registered on this board; set it up with "
                "`claunch beads backup setup` before any backup can run",
                False)

    setting = auto_commit_setting(board, runner=runner)
    if setting != "on":
        # push sends commits; with auto-commit off the board's writes sit in
        # the working set and the push would carry none of them while saying
        # "Push complete".
        code, out, err = runner(
            [cli_beads.BINARY, "--db", str(board.db), "dolt", "commit"],
            str(board.root))
        if code != 0:
            return (f"commit before push failed ({code}): "
                    f"{(err or out).strip()[:200]}", False)

    code, out, err = runner(
        [cli_beads.BINARY, "--db", str(board.db), "dolt", "push",
         "--no-adopt", "--remote", REMOTE_NAME], str(board.root))
    blob = f"{out}\n{err}".strip()
    if code != 0:
        # "--force" is never appended: a remote that moved on is a person's
        # decision, and this message is what puts it in front of them.
        return (f"push failed ({code}): {blob[:300]}", False)
    if "no-adopt" in blob or "adopt" in blob.lower():
        return (f"push reported an adoption path: {blob[:200]}", False)
    return (blob[:200] or "Push complete.", True)


def registered_remotes(board: BoardBackup,
                       runner: Callable = _run) -> Tuple[str, ...]:
    """The Dolt remotes the board already has, by name.

    Read from ``bd dolt remote list``; a line is a remote when one of its
    fields looks like a remote URL (the same shape rule the migration guard
    uses, so a banner line is not mistaken for one).
    """
    code, out, _ = runner(
        [cli_beads.BINARY, "--db", str(board.db), "dolt", "remote", "list"],
        str(board.root))
    if code != 0:
        return ()
    names = []
    for line in out.splitlines():
        fields = line.split()
        if len(fields) >= 2 and any(
                "://" in f or f.startswith(("file:", "git+", "aws:", "gs:", "s3:"))
                for f in fields[1:]):
            names.append(fields[0])
    return tuple(names)


def refs_summary(board: BoardBackup, runner: Callable = _run) -> str:
    """The board's Dolt remotes, for the dashboard and the tests."""
    code, out, _ = runner(
        [cli_beads.BINARY, "--db", str(board.db), "dolt", "remote", "list"],
        str(board.root))
    return out.strip() if code == 0 else ""


def sweep(boards: Sequence[BoardBackup], state: Dict[str, dict], now: float,
          *, quiet: float = DEFAULT_QUIET_S, daily: float = DEFAULT_DAILY_S,
          runner: Callable = _run) -> List[dict]:
    """Push every due board, updating ``state`` and answering the results.

    Pure enough to test: ``now`` and ``runner`` are injected, so the debounce
    is decided without sleeping and the push is decided without a real bd.
    """
    results: List[dict] = []
    for board in boards:
        board.last_push = _epoch(state.get(board.name, {}).get("last_push"))
        if not board.due(now, quiet=quiet, daily=daily):
            results.append({"board": board.name, "pushed": False,
                            "why": "not due"})
            continue
        message, ok = push(board, runner=runner)
        entry = state.setdefault(board.name, {})
        if ok:
            entry["last_push"] = now
            entry["last_error"] = ""
            entry["last_message"] = message
        else:
            entry["last_error"] = message
            entry["last_failed_at"] = now
        board.last_error = "" if ok else message
        results.append({"board": board.name, "pushed": ok,
                        "message": message})
    return results


def _epoch(value) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# the boards this machine backs up
# --------------------------------------------------------------------------- #
def boards_from_registry(launcher_home: Optional[Path] = None,
                         state: Optional[Dict[str, dict]] = None
                         ) -> List[BoardBackup]:
    """Every registered board, in registry order, as a ``BoardBackup``.

    The registry is claunch's ``workspaces`` list; a board is included when
    its ``.beads`` says it is a shared-server board, because a backup target
    is the shared root's data and an embedded board has none.
    """
    from . import workspaces
    out: List[BoardBackup] = []
    st = state or {}
    for ws in workspaces.list_all():
        name, root = ws.name, ws.path
        beads = Path(root) / cli_beads.BEADS_DIR
        if not beads.is_dir():
            continue
        try:
            if beads_service.board_board_mode(beads) != beads_service.BOARD_SERVER:
                continue
        except Exception:
            continue
        entry = st.get(name, {})
        out.append(BoardBackup(
            name=name, root=Path(root), db=beads / "beads.db",
            last_push=_epoch(entry.get("last_push")),
            last_error=entry.get("last_error", "") or "",
            last_ref=entry.get("last_ref", "") or ""))
    return out


# --------------------------------------------------------------------------- #
# the trigger's input: a write marks its board
# --------------------------------------------------------------------------- #
#: The subcommands whose RUN means the board changed. Read-only verbs are
#: absent on purpose: ``list``/``show``/``export`` are most of the traffic and
#: marking them would make every board perpetually "just written" and never
#: quiet.
MARKING_SUBCOMMANDS = frozenset({
    "create", "update", "close", "reopen", "delete", "comment", "comments",
    "dep", "label", "assign", "claim", "release", "import", "batch",
    "mol", "wisp", "config", "restore", "bootstrap",
})


def verb_of(words: Sequence[str]) -> str:
    """The subcommand in a ``bd`` argv, on claunch's EXISTING policy layer.

    **Not a second parser.** ``cli_beads.normalized_for_policy`` already drops
    br/bd's global options positionally and handles the shapes that used to be
    holes: a global option AFTER the first word, ``--flag=value``, a value
    taken by ``--db``/``--actor`` (so a PATH is not mistaken for a word),
    joined short forms and ``--``. Writing my own scan here would be a third
    reading of the same argv, and the two would drift.

    The first surviving word is the subcommand.
    """
    normalized = cli_beads.normalized_for_policy(words)
    return normalized[0] if normalized else ""


def marks_a_write(words: Sequence[str]) -> bool:
    """Whether this ``bd`` invocation changed the board.

    Deliberately conservative in ONE direction: a write this does not
    recognise costs a delayed push (the daily net catches it), while calling
    a read a write would keep the board from ever going quiet.
    """
    return verb_of(words) in MARKING_SUBCOMMANDS


def record_write(name: str, state: Dict[str, dict], now: float) -> None:
    """Stamp the board's last write. ``state`` is mutated in place."""
    state.setdefault(name, {})["last_write"] = now


#: The restore procedure as data, so the rule that a person stops the server
#: can be asserted rather than remembered. Step 2 does not delete: ``cp``
#: breaks Dolt and ``rm`` has no rollback, so the old store is moved aside and
#: removing that archive is a person's act.
#:
#: Adopted from the coordinator's review (msg-182a949dfa9a): 2a comes before
#: the move because a backup that has never been read is not yet a backup.
RESTORE_STEPS = (
    {"n": 1, "action": "check the shared server is stopped",
     "needs_server_stopped": True, "by": "person",
     "if_running": "stop and tell a person; never stop it ourselves"},
    {"n": "2a", "action": "dolt clone to a scratch path and read four axes",
     "needs_server_stopped": False, "by": "claunch",
     "why": "a backup nobody has read is not yet a backup"},
    {"n": 2, "action": "mv <shared>/dolt/<db> aside to a dated name",
     "needs_server_stopped": True, "by": "claunch", "touches_data_root": True,
     "why": "cp breaks Dolt; rm has no rollback; deleting the archive is a "
            "person's"},
    {"n": 3, "action": "dolt clone from the git remote into <shared>/dolt/<db>",
     "needs_server_stopped": True, "by": "claunch"},
    {"n": 4, "action": "open the board with bd and read it",
     "needs_server_stopped": False, "by": "claunch"},
    {"n": 5, "action": "compare the four axes",
     "needs_server_stopped": False, "by": "claunch"},
)


# --------------------------------------------------------------------------- #
# the daemon worker that runs the sweep
# --------------------------------------------------------------------------- #
#: Seconds between sweeps. The quiet window is minutes, so a sweep this often
#: cannot miss it by more than this; it also bounds how long a manual request
#: waits before the next natural pass.
SWEEP_INTERVAL = 30.0


class BackupWorker:
    """Runs ``sweep`` on a timer inside the daemon's event loop.

    Deliberately thin: it owns the clock, the config read and the state file,
    and everything it decides is in :func:`sweep`, which is tested without it.
    A push forks ``bd``, so the sweep runs in a thread -- the same reason
    ``ProfileFacts`` does: a synchronous stretch on the loop delays every
    terminal at once.
    """

    def __init__(self, *, quiet: float = DEFAULT_QUIET_S,
                 daily: float = DEFAULT_DAILY_S,
                 interval: float = SWEEP_INTERVAL,
                 state_file: Optional[Path] = None,
                 runner: Callable = _run,
                 boards: Optional[Callable[[dict], List[BoardBackup]]] = None,
                 clock: Callable[[], float] = time.time,
                 on_result: Optional[Callable[[List[dict]], None]] = None):
        self.quiet = quiet
        self.daily = daily
        self.interval = interval
        self.state_file = state_file
        self.runner = runner
        self.boards = boards or (lambda st: boards_from_registry(state=st))
        self.clock = clock
        self.on_result = on_result
        self._task: Optional[asyncio.Task] = None
        self._wake = None
        #: The most recent results, for the dashboard between sweeps.
        self.last: List[dict] = []
        self.last_at: Optional[float] = None

    def start(self) -> None:
        if self._task is None:
            self._wake = asyncio.Event()
            self._task = asyncio.ensure_future(self._loop())

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def request_now(self) -> None:
        """The manual button: make the loop sweep on its next wake-up."""
        if self._wake is not None:
            self._wake.set()

    def sweep_once(self) -> List[dict]:
        """One pass, synchronously. What the thread runs; also what a test calls."""
        state = load_state(self.state_file)
        boards = self.boards(state)
        now = self.clock()
        results = sweep(boards, state, now, quiet=self.quiet,
                        daily=self.daily, runner=self.runner)
        save_state(state, self.state_file)
        self.last = results
        self.last_at = now
        if self.on_result is not None:
            self.on_result(results)
        return results

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.sweep_once)
            except Exception as exc:                      # noqa: BLE001
                # A sweep that raises must not kill the loop: the next pass is
                # the only thing that would back the boards up.
                log.warning("beads backup sweep failed: %s", exc)
            if self._wake is None:
                return
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    def report(self, state: Dict[str, dict]) -> List[dict]:
        """The dashboard's rows: last success, last failure, per board."""
        out = []
        for board in self.boards(state):
            entry = state.get(board.name, {})
            out.append({
                "board": board.name,
                "last_push": entry.get("last_push"),
                "last_error": entry.get("last_error", ""),
                "last_message": entry.get("last_message", ""),
            })
        return out

