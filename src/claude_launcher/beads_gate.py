"""The shared-server init gate: who holds it, and how an init gets through.

**The gate.** ``bd init --shared-server`` takes an EXCLUSIVE ``flock`` on
``~/.beads/shared-server/dolt.gate.lock`` before it writes anything, and
gives up after a fixed 5.1 s wait that no environment variable tunes.
Measured 2026-11-20: a running ``bd serve`` holds a SHARED ``flock`` on that
same inode for its whole lifetime (holder pid 914032, gds5's serve), so
every shared-server init on a machine with a serve running is refused with::

    bd init refuses to run over live bd activity on this workspace:
    workspacegate: ~/.beads/shared-server/dolt.gate.lock (exclusive mode)
    held by another process

The refusal is upstream's and correct; what this module supplies is the part
claunch can do about it — stop the serves this daemon owns for the duration
of the init, and retry so a short-lived foreign holder is waited out.

**Who else holds it.** Every ``bd`` command that opens a shared-server board
takes a brief SHARED flock too — measured: eleven distinct holders in 60 s,
each a ``bd ... list --all --limit 0 --json`` that lived well under a
second. A single query is harmless (its ~0.07 s read fits inside bd's 5.1 s
wait), but ``flock`` gives no writer priority, so enough overlapping readers
livelock the EX attempt. Measured in isolation on a throwaway lock at the
same 0.07 s hold: K=15 readers → 3/3 inits pass, K=20 → 0/3, and raising the
wait from 5 s to 20 s changed nothing. So the retry is bounded and the
window is *drained*: :class:`BoardDrain` stops the daemon's own board calls
from starting, lets the in-flight ones finish, and only then runs the init.
That is the only share of the reader traffic claunch can remove — another
session's ``bd list`` is not ours to stop, which is why the refusal names
the holders it could see.

**What is never done here.** No process is killed unless the daemon started
it (or adopted the record of one it is configured to serve). No port is
bound, no board's ``dolt_mode`` is written, and a board that is embedded is
never gated — an embedded init does not take this lock at all.
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

log = logging.getLogger(__name__)

#: The lock file's name inside the shared server's directory.
GATE_NAME = "dolt.gate.lock"

#: ``bd``'s own words when the gate is held. Matched on the init's STDERR so
#: a refusal is retried and a real failure (a taken database name, a bad
#: prefix) is not -- the two arrive as the same non-zero exit.
REFUSAL_MARKERS = (
    "workspacegate:",
    "held by another process",
    "Could not acquire lock",
    "could not acquire lock",
)

#: How many init attempts one gate window allows. Six tries at a 5.1 s
#: internal wait plus backoff fits comfortably inside :data:`RETRY_CAP`.
RETRY_TRIES = 6

#: The wall-clock cap for all attempts together.
RETRY_CAP = 180.0

#: Stop early after this many refusals whose holder set did not change. A
#: holder that never lets go (a serve nobody owns) is not a race; waiting
#: out the rest of the budget only delays the report the operator needs.
IDENTICAL_ABORT = 3

#: Seconds to wait between attempts. The first gap is short because a brief
#: holder is the common case; it doubles up to the last value.
BACKOFF = (0.5, 1.0, 2.0, 4.0, 8.0)

#: How long :class:`BoardDrain` lets in-flight daemon calls finish before
#: the init starts anyway. A ``bd`` call is capped at the board's own
#: deadline (60 s); this is shorter on purpose -- a scan that cannot finish
#: in this window is cached or dropped, and holding the init behind it would
#: turn one slow read into a refused migration.
DRAIN_TIMEOUT = 15.0

#: The longest a closed window may stand before it opens itself. The resume
#: is a separate request from the pause, so any way of losing the process in
#: between (SIGKILL, a closed shell, a daemon that restarted) leaves a window
#: nobody will close. Five minutes is longer than a migration's init and short
#: enough that an operator notices the log line rather than a dead board.
DRAIN_TTL = 300.0


class GateRefused(Exception):
    """The gate stayed held through the whole retry budget.

    ``holders`` is what was visible when the last attempt was refused, and
    ``attempts`` is how many were made. The message names them because the
    operator's next move depends on who they are: a holder this daemon owns
    should have been paused (a bug), and one it does not own is not ours to
    stop.
    """

    def __init__(self, message: str, *, holders: Sequence["Holder"] = (),
                 attempts: int = 0) -> None:
        super().__init__(message)
        self.holders = list(holders)
        self.attempts = attempts


@dataclass(frozen=True)
class Holder:
    """One process holding the gate, as ``/proc/locks`` names it."""

    pid: int
    mode: str          #: ``READ`` or ``WRITE``
    command: str       #: ``/proc/<pid>/cmdline``, when it is still alive

    def describe(self) -> str:
        return f"pid {self.pid} ({self.mode}) {self.command or '<gone>'}"

    def to_dict(self) -> dict:
        return {"pid": self.pid, "mode": self.mode, "command": self.command}


# --------------------------------------------------------------------------- #
# where the gate is, and who holds it
# --------------------------------------------------------------------------- #
def shared_dir() -> Path:
    """The shared server's state directory — ``bd``'s own choice."""
    from . import beads_service

    return beads_service.shared_dir()


def gate_path(directory: Optional[Path] = None) -> Path:
    """``<shared dir>/dolt.gate.lock``; ``directory`` is for a test."""
    return Path(directory or shared_dir()) / GATE_NAME


def lock_ident(path: Path) -> Optional[str]:
    """``/proc/locks``'s identity for ``path``: hex ``major:minor`` + DECIMAL inode.

    **The two halves print in different bases, and that is the whole trap.**
    Measured 2026-11-21 on this machine, with a real ``flock -s`` held on a
    temp file::

        st_ino = 7021863 -> hex 6b2527
        kernel line: FLOCK  ADVISORY  READ 1681722 08:30:7021863 0 EOF

    So the kernel writes the device as two hex fields and the inode as a
    plain decimal integer. Formatting the inode in hex too -- what this
    function did first -- matches nothing, and the reader answers "no
    holder" for a lock that is plainly held. The first version's docstring
    asserted the opposite from reading only the first two fields.

    The reviewer found this from a real flock, not from a fixture; the
    fixtures now carry a verbatim kernel line for the same reason.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not hasattr(os, "major"):
        # Windows has neither os.major/os.minor nor /proc/locks. There is no
        # identity to compare against, so this answers "unknown" and holders()
        # returns empty -- the same answer a machine without /proc/locks gets,
        # instead of an AttributeError that stops an init dead.
        return None
    return "%02x:%02x:%d" % (os.major(st.st_dev), os.minor(st.st_dev),
                             st.st_ino)


#: The name the first version used. Kept so an older caller keeps working;
#: same function, so the base fix reaches both names.
_lock_id = lock_ident


def _command_of(pid: int) -> str:
    """The process's argv, space-joined, or ``""`` when it is already gone.

    The ambiguity is real and deliberate: a short-lived holder is gone
    before a slow reader reaches it, so ``""`` means "was there and is not
    now", the same as a pid that never existed. The mode is still reported,
    which is what says the lock was taken at all.
    """
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return " ".join(part.decode("utf-8", "replace")
                    for part in raw.split(b"\0") if part)


def holders(path: Optional[Path] = None,
            locks: Optional[Path] = None) -> List[Holder]:
    """Every process holding ``path``'s flock, from ``/proc/locks``.

    Read-only, and honest about its limits: a holder that exited between the
    kernel writing the line and this reading ``cmdline`` answers with an
    empty command rather than being dropped, so a refused init can still
    report that *something* held it. On a machine without ``/proc/locks``
    this answers empty and the caller says "no holder visible", never "no
    holder".

    A pid counts once (claunch-q9iu1). The kernel hands ``/proc/locks`` out
    about a page per ``read()`` (4044 of 84027 bytes, measured), and the lock
    list can change between reads, so one lock can be listed again at a later
    ordinal. Measured with one ``flock -s`` held through one fd while other
    processes took and dropped flocks: the same pid twice in 180 of 2000
    calls. The same shift can also skip a held lock's line (161 of 2000), and
    no read of this file avoids that, so an empty or short answer here is
    "not visible in this read", never proof that nothing holds the lock.
    """
    ident = _lock_id(Path(path) if path is not None else gate_path())
    if ident is None:
        return []
    found: List[Holder] = []
    seen = set()
    try:
        fh = open(locks or Path("/proc/locks"), encoding="utf-8",
                  errors="replace")
    except OSError:
        return []
    with fh:
        for line in fh:
            parts = line.split()
            # "54: FLOCK  ADVISORY  READ 1574321 08:30:6522003 0 EOF"
            if len(parts) < 6:
                continue
            if parts[1] != "FLOCK" or parts[5] != ident:
                continue
            try:
                pid = int(parts[4])
            except ValueError:
                continue
            if pid in seen:
                continue
            seen.add(pid)
            found.append(Holder(pid=pid, mode=parts[3],
                                command=_command_of(pid)))
    return found


def describe_holders(found: Iterable[Holder]) -> str:
    """One line naming each holder, for a refusal message or a log line."""
    rows = [h.describe() for h in found]
    return "; ".join(rows) if rows else "no holder visible"


def is_refusal(code: int, err: str, out: str = "") -> bool:
    """Whether a non-zero exit was the gate and not a real failure."""
    if code == 0:
        return False
    text = f"{err or ''}\n{out or ''}"
    return any(marker in text for marker in REFUSAL_MARKERS)


# --------------------------------------------------------------------------- #
# the pauser
# --------------------------------------------------------------------------- #
@dataclass
class Paused:
    """What a pause did, and what a resume needs to undo it.

    ``boards`` is the list :meth:`resume` starts again. ``urls`` is kept for
    the log and for a human reading the refusal — it is NOT what resume
    restores, because a restarted serve gets a new ephemeral port and the
    fresh address comes from the start itself.
    """

    boards: List[str] = field(default_factory=list)
    urls: Dict[str, str] = field(default_factory=dict)
    why: str = ""

    def to_dict(self) -> dict:
        return {"boards": list(self.boards), "urls": dict(self.urls),
                "why": self.why}


class Pauser:
    """What the gate needs from whoever owns the serves.

    Two methods and no policy: the daemon implements it against
    :class:`~claude_launcher.daemon.bd_serve.ServeManager`, a CLI process
    implements it over the daemon's HTTP API, and a caller with no daemon
    uses :class:`NoDaemonPauser`.
    """

    def pause_all(self, token: Optional[Paused] = None) -> Paused:  # pragma: no cover
        """Stop the serves; **fill and return ``token`` if one is given**.

        The optional token is what makes a PARTIAL pause resumable by the
        caller. ``run_init`` builds one before the window opens and keeps
        its own reference, so when a pauser raises half-way the boards it
        had already recorded are still reachable — the exception need not
        carry them. A pauser that ignores the argument still works (it
        returns its own token), it just loses that guarantee, and
        :meth:`ServePauser.pause_all` keeps its internal rollback for the
        callers that do not pass one.
        """
        raise NotImplementedError

    def resume(self, token: Paused) -> None:   # pragma: no cover - interface
        raise NotImplementedError


class NoDaemonPauser(Pauser):
    """For a caller with no daemon to ask: nothing is paused, so say so.

    This is not a silent fallback. The init still runs and still retries —
    a serve the daemon does not own cannot be stopped by anyone — but the
    caller's output names the fact, because "the tool paused the serves" is
    false here and an operator debugging a refusal needs to know they were
    never stopped.
    """

    def __init__(self, why: str = "no daemon is running; nothing was paused") -> None:
        self._why = why

    def pause_all(self, token: Optional["Paused"] = None) -> Paused:
        if token is not None:
            token.why = self._why
            return token
        return Paused(why=self._why)

    def resume(self, token: Paused) -> None:
        return None


# --------------------------------------------------------------------------- #
# a CLI's pauser: the daemon over HTTP
# --------------------------------------------------------------------------- #
#: The two routes :class:`CliPauser` speaks. Split rather than one
#: round-trip, because the init runs BETWEEN them and the daemon has to hold
#: the paused state across a request it is not part of.
PAUSE_PATH = "/api/beads/gate/pause"
RESUME_PATH = "/api/beads/gate/resume"


class CliPauser(Pauser):
    """A CLI process's pauser — the daemon's own save/resume, over HTTP.

    ``connect`` is injected so a test drives a fake daemon. When nothing
    connects, this is a :class:`NoDaemonPauser` in everything but name: the
    init proceeds and the caller's output says nothing was paused.

    ``resume`` is best-effort and idempotent on the daemon's side (an unknown
    token is a 404, answered ``False``, not raised): it runs in a ``finally``
    after an init that may itself have taken the daemon down, and a resume
    that raised would replace the init's real error with a connection one.
    """

    def __init__(self, connect: Optional[Callable[[], object]] = None) -> None:
        if connect is None:
            from . import daemon_client

            connect = daemon_client.connect
        self._connect = connect
        self._token: Optional[str] = None
        self._fell_back = False

    def pause_all(self, token: Optional["Paused"] = None) -> Paused:
        if token is None:
            token = Paused()
        client = self._connect()
        if client is None:
            self._fell_back = True
            token.why = "no daemon is running; nothing was paused"
            return token
        try:
            doc = client.post(PAUSE_PATH, {})
        except Exception as exc:      # noqa: BLE001 — see the class note
            log.info("beads gate: pause could not reach the daemon: %s", exc)
            token.why = f"the daemon did not pause anything: {exc}"
            return token
        self._token = str(doc.get("token") or "") or None
        token.boards = list(doc.get("boards") or [])
        token.urls = dict(doc.get("urls") or {})
        token.why = str(doc.get("why") or "")
        return token

    def resume(self, token: Paused) -> None:
        if not self._token:
            return
        client = self._connect()
        if client is None:
            return
        try:
            client.post(RESUME_PATH, {"token": self._token})
        except Exception as exc:      # noqa: BLE001
            log.warning(
                "beads gate: the serves paused for this init (%s) could not "
                "be resumed over the daemon API and are still stopped: %s",
                ", ".join(token.boards) or "none asked", exc)
        finally:
            self._token = None


def pauser_for_cli(connect: Optional[Callable[[], object]] = None) -> Pauser:
    """The pauser a CLI-side caller uses: the daemon's, over HTTP."""
    return CliPauser(connect=connect)


# --------------------------------------------------------------------------- #
# the init window
# --------------------------------------------------------------------------- #
def run_init(
    attempt: Callable[[], Tuple[int, str, str]],
    *,
    pauser: Pauser,
    lock_path: Optional[Path] = None,
    locks_path: Optional[Path] = None,
    tries: int = RETRY_TRIES,
    cap: float = RETRY_CAP,
    abort_after: int = IDENTICAL_ABORT,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Tuple[int, str, str]:
    """Run ``attempt`` through one gate window; answer its ``(code, out, err)``.

    The window is: pause the serves the pauser owns, try the init, retry
    while the refusal is the gate's, and resume in ``finally`` — including
    when every try was refused and when ``attempt`` raised.

    A non-refusal failure is returned at once. Retrying it would be waiting
    out a race that is not happening, and the operator's fix (a different
    prefix, a database that already exists) does not change with time.

    The two abort rules are different questions. ``tries``/``cap`` bound the
    work; ``abort_after`` bounds the *hope* — three refusals with the same
    holder set mean the holder is resident, so the remaining budget is spent
    on a report rather than on more waiting.
    """
    start = clock()
    last: Tuple[int, str, str] = (1, "", "")
    last_holders: Optional[List[tuple]] = None
    identical = 0
    made = 0
    # The token is built HERE, before the pauser runs, so a pause that
    # stops some serves and then raises still leaves the caller holding the
    # record of which ones. The pauser fills it (see the protocol note); a
    # pauser that returns its own token instead is still honoured.
    token: Paused = Paused()
    # ``pause_all()`` is INSIDE the try. It used to be above it, and that is
    # a leak with the exact shape this module exists to prevent: a pause that
    # stops three serves and then raises on the fourth left all three stopped
    # forever, because the only thing that resumes them is the ``finally``.
    try:
        filled = pauser.pause_all(token)
        if filled is not None:
            token = filled
        for made in range(1, max(1, tries) + 1):
            code, out, err = attempt()
            last = (code, out, err)
            if code == 0 or not is_refusal(code, err, out):
                return _with_pause_note(last, token)
            seen = holders(lock_path, locks=locks_path)
            signature = sorted((h.pid, h.mode) for h in seen)
            identical = identical + 1 if signature == last_holders else 1
            last_holders = signature
            if identical >= abort_after:
                raise _refused(seen, made, why=(
                    f"the same {len(seen)} holder(s) refused {identical} tries "
                    f"in a row, so they are resident rather than racing"),
                    token=token)
            if made >= tries:
                break
            if clock() - start + _gap(made) >= cap:
                raise _refused(seen, made, why=(
                    f"the {cap:g}s budget was spent before another try could "
                    f"finish"), token=token)
            sleep(_gap(made))
        raise _refused(holders(lock_path, locks=locks_path), made, why=(
            f"all {made} tries were refused"), token=token)
    except BaseException:
        # A pause that raised part-way has stopped some serves already, and
        # the ``finally`` below is what starts them again -- not this block.
        # (An earlier version assigned a ``pause_error`` here and read it
        # nowhere, with a comment promising the caller's error would say so.
        # A comment describing a sentence nothing builds is worse than none.)
        raise
    finally:
        # Resume unconditionally: a raise above, an `attempt` that blew up,
        # and a success all leave the same obligation.
        pauser.resume(token)


def _gap(made: int) -> float:
    return BACKOFF[min(made - 1, len(BACKOFF) - 1)]


#: What the caller's output says about the pause, per outcome. Kept out of
#: the assigned message literals above for the single-writer guard's sake,
#: and short enough to read as a clause.
def _pause_note(token: Optional["Paused"]) -> str:
    """The sentence that tells the operator whether anything was paused.

    Two states an operator cannot tell apart without it: "the tool stopped
    the serves for this window" and "there was no daemon to stop them".
    Silent about neither -- a refusal that does not say which is a refusal
    the operator diagnoses in the wrong direction.
    """
    if token is None:
        return ""
    if token.why:
        return f" ({token.why})"
    if token.boards:
        return f" (paused {len(token.boards)} serve(s): {', '.join(token.boards)})"
    return " (no serves were running)"


def _with_pause_note(answer: Tuple[int, str, str],
                     token: Optional["Paused"]) -> Tuple[int, str, str]:
    """``answer`` with the pause situation appended to its stderr."""
    code, out, err = answer
    note = _pause_note(token)
    if not note:
        return answer
    return code, out, (err or "") + note


def _refused(seen: Sequence[Holder], attempts: int, *, why: str,
             token: Optional["Paused"] = None) -> GateRefused:
    # No assigned literal here may spell the mode key with its hyphen. Nothing
    # in this module writes a board's mode, but the AST guard that keeps the
    # one writer single reads any string bound to a name as a candidate file
    # body and cannot tell an error message from a document. Rewording is the
    # cheap side of that trade: the guard stays as broad as it is.
    message = " ".join([
        f"the gate for this shared board's init stayed held after "
        f"{attempts} attempt(s) — {why}.",
        f"Holders: {describe_holders(seen)}.",
        f"The gate is {gate_path()}; a holder claunch does not own is not "
        f"ours to stop — wait for it to finish, or stop it yourself.",
    ])
    return GateRefused(message + _pause_note(token), holders=seen,
                       attempts=attempts)


# --------------------------------------------------------------------------- #
# the daemon's own traffic
# --------------------------------------------------------------------------- #
class BoardDrain:
    """Admit-window for the daemon's own bd calls against shared-server boards.

    The point is the livelock: ``flock`` has no writer priority, so twenty
    overlapping readers keep the EX attempt out forever. This stops NEW
    calls at the door, lets the in-flight ones finish, and only then opens
    the init window. Calls that arrive during the window wait outside it.

    The counters are ``asyncio`` primitives and are created unbound (Python
    3.10+ binds them on first ``await``), so a test may drive one in its own
    loop. ``enter``/``leave`` must be paired; the caller uses ``try/finally``.
    """

    def __init__(self, ttl: float = DRAIN_TTL,
                 clock: Optional[Callable[[], float]] = None) -> None:
        import asyncio

        self._asyncio = asyncio
        self.paused = False
        self.inflight = 0
        self._ttl = ttl
        self._clock = clock or time.monotonic
        self._closed_at: Optional[float] = None
        self._idle = asyncio.Event()
        self._idle.set()
        self._open = asyncio.Event()
        self._open.set()

    async def enter(self) -> None:
        if self.paused:
            # **A window nobody closed is not an infinite window.** The
            # resume route is a separate HTTP request: a CLI killed between
            # pause and resume (SIGKILL, closed shell) leaves the drain shut
            # with nothing left that can open it, and then EVERY
            # shared-server board read in this daemon stops until a restart
            # -- the same class of accident this module exists to prevent,
            # arriving from the other side. So a window past its TTL opens
            # itself, loudly.
            #
            # ONE path, not two. An earlier version had an ``if left <= 0``
            # branch beside this wait; it was dead, because ``wait_for`` with
            # a non-positive timeout raises immediately and the check below
            # expires the window anyway. A branch that cannot be reached is
            # a branch no test can fail on, so it went.
            with contextlib.suppress(self._asyncio.TimeoutError):
                await self._asyncio.wait_for(self._open.wait(),
                                             self._remaining())
            if self.paused:
                self._expire()
        self.inflight += 1
        self._idle.clear()

    def _remaining(self) -> float:
        if self._closed_at is None:
            return 0.0
        return self._ttl - (self._clock() - self._closed_at)

    def _expire(self) -> None:
        log.warning(
            "beads gate: the init window was left open for %.0fs and has "
            "expired; board reads are admitted again. A resume that never "
            "arrived means the process that opened the window died.", self._ttl)
        self.reopen()

    async def leave(self) -> None:
        self.inflight -= 1
        if self.inflight <= 0:
            self._idle.set()

    async def close(self, timeout: float = DRAIN_TIMEOUT) -> bool:
        """Stop admitting and wait for in-flight calls; ``False`` on timeout.

        A timeout is not a failure: the init proceeds anyway and the retry
        is what covers the reader that outlived the window. Answering
        ``False`` is how the caller says so in its output.
        """
        self.paused = True
        self._closed_at = self._clock()
        self._open.clear()
        if self.inflight <= 0:
            return True
        try:
            await self._asyncio.wait_for(self._idle.wait(), timeout)
        except self._asyncio.TimeoutError:
            return False
        return True

    def reopen(self) -> None:
        self.paused = False
        self._closed_at = None
        self._open.set()


__all__ = [
    "BACKOFF", "BoardDrain", "DRAIN_TIMEOUT", "DRAIN_TTL", "GateRefused", "GATE_NAME",
    "Holder", "IDENTICAL_ABORT", "NoDaemonPauser", "Paused", "Pauser",
    "REFUSAL_MARKERS", "RETRY_CAP", "RETRY_TRIES", "describe_holders",
    "gate_path", "holders", "is_refusal", "run_init", "shared_dir",
]
