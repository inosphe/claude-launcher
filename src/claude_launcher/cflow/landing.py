"""The git and board reads behind a run's landing queue (``landing_queue:``).

A queue entry is a child's landing request: the issue it is for (the key),
the branch and the frozen tip the child asked to land, who asked and when,
and where the request stands. The entries live in the parent's run state
(see :mod:`cflow.engine`); this module is the part that looks outside the
run — at git, for whether a tip landed, and at the issue board, for whether
the board still agrees with the queue.

Everything here is a read, and every read answers ``None`` when it could not
be made instead of guessing: a queue that marks an entry landed because git
could not be asked has lost exactly the request it exists to keep.

A board read that failed keeps its reason: :func:`in_review_probe` answers
the list or a :class:`BoardUnreadable` naming which of the failures it was
and whether another attempt can answer (claunch-bog3f). The list-only callers
(:func:`in_review_of`, :func:`board_statuses`) still answer ``None``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from . import model

#: How long one git or board read may take. These run under the run's lock
#: (a round's end resets the queue inside the move), so a hung read must not
#: hold the run for longer than an agent would wait on a tool.
READ_TIMEOUT = 10.0

#: Board statuses a queued request is still consistent with.
_BOARD_ACTIVE = ("in_review", "in_progress")


def _git(repo: str, *args: str) -> Optional[subprocess.CompletedProcess]:
    try:
        return subprocess.run(
            ["git", "-C", repo, *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=READ_TIMEOUT, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def head(repo: str) -> Optional[str]:
    """The commit ``repo`` has checked out, or None."""
    proc = _git(repo, "rev-parse", "HEAD")
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def branch(repo: str) -> Optional[str]:
    """The branch ``repo`` has checked out, or None (detached, unreadable)."""
    proc = _git(repo, "symbolic-ref", "--short", "-q", "HEAD")
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def common_dir(repo: str) -> Optional[str]:
    """The git directory every worktree of ``repo``'s repository shares, as
    an absolute normalized path, or None. Two checkouts are the same
    repository exactly when this is equal."""
    proc = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if proc is None or proc.returncode != 0 or not proc.stdout.strip():
        return None
    return os.path.normcase(os.path.normpath(proc.stdout.strip()))


#: How long :func:`common_dir_cached` may answer from an earlier reading.
#: The landing Router asks ``common_dir`` for every live session's directory
#: once per leader it walks (claunch-9hb8z): with ~40 live directories and the
#: wide pass over every mesh's leaders that was hundreds of ``git rev-parse``
#: spawns per ``GET /api/cflow2/landing-target``, 56-144 s on 2026-12-17 under
#: memory pressure -- past the gate's 30 s read, so ``landing-target`` exited
#: 2 and ``landing-review`` asked a person every round. A checkout's common
#: directory changes only when the checkout is removed or re-created, and a
#: routing answer is already a prediction, so a short reuse loses nothing.
COMMON_DIR_TTL = 30.0

_COMMON_DIR_CACHE: Dict[str, Tuple[float, Optional[str]]] = {}


def clear_common_dir_cache() -> None:
    """Forget every :func:`common_dir_cached` reading (tests start clean)."""
    _COMMON_DIR_CACHE.clear()


def common_dir_cached(repo: str, *, ttl: float = COMMON_DIR_TTL,
                      now: Optional[float] = None) -> Optional[str]:
    """:func:`common_dir`, reusing a reading of the same directory taken
    within ``ttl`` seconds. For readers that ask the same directories many
    times in one pass (the landing Router and its slot readers); a caller
    that must see a checkout created a moment ago calls :func:`common_dir`.
    ``None`` is never kept: it is also what a read that did not finish
    (timeout, OSError) answers, and one slow spawn under memory pressure
    must not drop a holder from routing for the whole TTL. A live
    session's directory that is not a repository is rare, so re-reading
    it costs little."""
    import time

    key = os.path.normcase(os.path.normpath(str(repo)))
    t = time.monotonic() if now is None else now
    hit = _COMMON_DIR_CACHE.get(key)
    if hit is not None and t - hit[0] < ttl:
        return hit[1]
    value = common_dir(repo)
    if value is None:
        return None
    _COMMON_DIR_CACHE[key] = (t, value)
    if len(_COMMON_DIR_CACHE) > 4096:
        for k in [k for k, (at, _v) in _COMMON_DIR_CACHE.items() if t - at >= ttl]:
            _COMMON_DIR_CACHE.pop(k, None)
    return value


def landed(repo: str, tip: str, target: str) -> Optional[bool]:
    """Whether ``tip`` is an ancestor of ``target`` in ``repo``.

    ``None`` when git could not answer (no such commit here, no such target,
    no git) -- which is not "no": an entry stays where it was.
    """
    if not tip or not target:
        return None
    proc = _git(repo, "merge-base", "--is-ancestor", tip, target)
    if proc is None:
        return None
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    return None


class BoardUnreadable(RuntimeError):
    """The board could not answer a read, and why (claunch-bog3f).

    ``retryable`` is the one thing a caller that may wait needs: the board
    being written, locked, slow or briefly unreachable answers on a later
    attempt, while the tracker missing, no board, a policy refusal or unparseable
    output answer the same way however often they are retried. ``reason`` is
    the line a reader gets -- it names which of those failures this was, so a
    skipped landing request is diagnosed from its journal instead of being
    re-measured by hand.
    """

    def __init__(self, reason: str, *, retryable: bool) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable


#: What a tracker failure says when the tool itself reports a state that a
#: later attempt can find gone (another writer holding the board, a store
#: still opening). Worded for the reason line, matched case-insensitively.
_TRANSIENT_HINTS = ("locked", "lock", "busy", "timeout", "timed out",
                    "temporar", "unavailable", "connection", "refused",
                    "starting", "not ready")


def _looks_transient(text: str) -> bool:
    low = (text or "").lower()
    return any(hint in low for hint in _TRANSIENT_HINTS)


def _board_rows_or_raise(repo: str, args: Sequence[str],
                         expected_db: Optional[str] = None) -> List[dict]:
    """Run one ``br`` read against the board of ``repo``, or raise
    :class:`BoardUnreadable` naming the failure."""
    from .. import cli_beads

    if shutil.which(cli_beads.BINARY) is None:
        raise BoardUnreadable(
            f"{cli_beads.BINARY} is not installed: this machine cannot read an issue board",
            retryable=False)
    # The same resolution `claunch beads` uses: a registered workspace keeps
    # its board wherever the operator set it, not necessarily under the root.
    try:
        ref = cli_beads.resolve(repo)
    except Exception as exc:
        from ..config import RealHomeInTest
        if isinstance(exc, RealHomeInTest):
            raise
        raise BoardUnreadable(
            f"the board of {repo} could not be resolved: {exc}",
            retryable=False) from None
    if ref is None or not ref.exists():
        raise BoardUnreadable(
            f"{repo} has no issue board ({ref.db if ref is not None else 'no board'})",
            retryable=False)
    if expected_db is not None and os.path.normcase(os.path.abspath(ref.db)) != expected_db:
        raise BoardUnreadable(
            f"the board of {repo} now resolves to a different database "
            f"({ref.db}, expected {expected_db})", retryable=False)
    # br 0.7 refuses a filter on a status the board's policy does not declare
    # while no issue is in it -- in_review_of's own `--status in_review` on a
    # board with nothing in review -- which would read here as "the board
    # could not answer" rather than "nothing". See cli_beads.CUSTOM_STATUSES.
    #
    # The board call policy is consulted here too. This is a THIRD way to
    # reach a board -- it forks the tracker itself rather than going through
    # `Board.br` or `cli_beads.run` -- and a policy checked at two of three
    # doors is one a later change to what `args` this function takes walks
    # around. Today every caller passes a hard-coded `list`, so nothing
    # destructive can arrive; the check is here so that stays true by
    # construction rather than by review.
    try:
        cli_beads.check_call_policy(args)
    except cli_beads.BeadsError as exc:
        raise BoardUnreadable(
            f"the board call policy refused this read ({' '.join(args)}): {exc}",
            retryable=False) from None
    try:
        cli_beads.ensure_policy(Path(ref.root) / cli_beads.BEADS_DIR)
    except OSError:
        pass
    # ``policy.yaml`` above is not what bd reads; this is (see
    # cli_beads.declaration_commands). Callers here pass ``--status
    # in_review``, which bd refuses on a board that has not declared it --
    # and the refusal arrives as ``returncode != 0``, which this function
    # answers as ``None`` ("the board could not answer"), not as an empty
    # list.
    #
    # Gated on the argv for cost: this runs inside the cflow2 trigger poll
    # (``measure_facts`` -> ``in_review_of``), and asking the board costs two
    # invocations (~1.4s measured). An argv that cannot carry a custom status
    # asks nothing, and :func:`cli_beads.declare_for_board` remembers an
    # answer it already gave for this board.
    try:
        if cli_beads.needs_declaration(args):
            cli_beads.declare_for_board(ref)
    except OSError:
        pass
    try:
        proc = subprocess.run(
            [cli_beads.BINARY, "--db", str(ref.db), *args, "--json"],
            cwd=repo, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=READ_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired:
        # The one failure a later attempt answers differently: another writer
        # held the board, or the machine was too loaded to fork in time
        # (claunch-bog3f measured 10 s misses under load 82 on 20 cores).
        raise BoardUnreadable(
            f"the board did not answer within {READ_TIMEOUT:g}s "
            f"({cli_beads.BINARY} {args[0]})", retryable=True) from None
    except OSError as exc:
        raise BoardUnreadable(
            f"{cli_beads.BINARY} could not be started: {exc}",
            retryable=True) from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        detail = detail[0][:200] if detail else f"exit {proc.returncode}"
        raise BoardUnreadable(
            f"the board refused the read ({cli_beads.BINARY} {args[0]}: {detail})",
            retryable=_looks_transient(proc.stderr or "") or _looks_transient(detail))
    try:
        data = json.loads(proc.stdout or "null")
    except ValueError:
        raise BoardUnreadable(
            f"the board's output could not be parsed "
            f"({len(proc.stdout or '')} bytes)", retryable=False) from None
    rows = data.get("issues") if isinstance(data, dict) else data
    return [r for r in (rows or []) if isinstance(r, dict)]


def _board_rows(repo: str, args: Sequence[str], expected_db: Optional[str] = None) -> Optional[List[dict]]:
    """Run one ``br`` read against the board of ``repo``; None if it failed."""
    try:
        return _board_rows_or_raise(repo, args, expected_db=expected_db)
    except BoardUnreadable:
        return None


def in_review_probe(repo: str, session: str, *,
                    expected_db: Optional[str] = None
                    ) -> Tuple[Optional[List[str]], Optional[BoardUnreadable]]:
    """The issues ``session`` holds in review and, when the board could not
    answer, the failure that stopped the read.

    The second half exists so a caller that may wait can tell a board another
    writer held for ten seconds from a board that is not there at all, and
    say which one it was (claunch-bog3f). Callers that only need the list
    read :func:`in_review_of`."""
    args = ["list", "--assignee", session, "--status", "in_review", "--limit", "0"]
    try:
        rows = _board_rows_or_raise(repo, args, expected_db=expected_db)
    except BoardUnreadable as exc:
        return None, exc
    return sorted(str(r["id"]) for r in rows if r.get("id")), None


def in_review_of(repo: str, session: str, *, expected_db: Optional[str] = None) -> Optional[List[str]]:
    """The issues ``session`` holds in review: what its landing request is for.

    Read from the board and not from the worker's words -- the request's
    marker comment goes on exactly these (a batch round moves every carried
    issue to ``in_review``), so this is the list the parent judges. None when
    the board could not answer; :func:`in_review_probe` also says why.
    """
    issues, _ = in_review_probe(repo, session, expected_db=expected_db)
    return issues


def board_statuses(repo: str, issues: Iterable[str]) -> Optional[Dict[str, str]]:
    """The board status of each of ``issues`` (absent ones left out), or None."""
    wanted = {str(i) for i in issues if i}
    if not wanted:
        return {}
    rows = _board_rows(repo, ["list", "--all", "--limit", "0"])
    if rows is None:
        return None
    return {
        str(r["id"]): str(r.get("status") or "")
        for r in rows
        if str(r.get("id")) in wanted
    }


def board_warnings(entries: Sequence[dict], statuses: Dict[str, str]) -> List[str]:
    """Where the board and the queue disagree, one line per entry.

    The queue holds the landing procedure's state and the board holds the
    work's, so neither overrides the other; a disagreement is said, not
    repaired. Three shapes are worth a line:

    - an entry still waiting to land whose issue the board has closed (or
      sent back to open): landed or dropped somewhere the queue did not see;
    - an entry marked landed whose issue is still in review: the child has
      not closed it yet, which its wrapup should;
    - an entry the board does not have at all.
    """
    out: List[str] = []
    for entry in entries:
        issue = str(entry.get("issue") or "")
        status = entry.get("status")
        board = statuses.get(issue)
        if board is None:
            out.append(f"{issue}: queued ({status}) but not on the board")
            continue
        if status in model.LANDING_SETTLED:
            if status == model.LANDING_LANDED and board == "in_review":
                out.append(
                    f"{issue}: landed, but the board still has it in_review "
                    f"(its assignee closes it)"
                )
            continue
        if board not in _BOARD_ACTIVE:
            out.append(
                f"{issue}: queued ({status}) but the board has it {board}"
            )
    return out
