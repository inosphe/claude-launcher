"""Where does a targeted run that a round left running stand?

improv-worker-v2's header-bar defer (claunch-uucld, claunch-az237.8.3) lets a
person close a round without waiting for its targeted tests: the test process
keeps running as the gate's runner, the round records it in the run's ``pending_tests``
queue and moves on, and the result is collected at a later round boundary.
This gate is that queue's ``watch`` probe -- the daemon runs it every minute
for each unsettled record, and the exit code moves the record's status
(``watch.on``). It answers by the record's own status (``--status``):

``running`` / ``lost`` -- has the run finished?
    The run was started as ``( echo $BASHPID > <pid>; <command>; echo $? >
    <done>.tmp && mv <done>.tmp <done> )``, so the done-file appears, whole,
    exactly when the command has ended (its content is the command's exit
    code), and the pid file holds the subshell that lives until then -- a run
    launched with the harness's ``run_in_background`` returns no ``$!``, so
    the pid comes from that file (claunch-exy4i). A done-file that is
    there is 0 (finished). Otherwise a live ``--pid`` is 1 (still running),
    and neither is 3 (lost: the process went away without writing the file --
    the session or its shell ended -- and the run must be started again).
    A ``lost`` record is not reported lost again (1).

``--current`` -- the round's own run, not a leftover
    A launch whose done-file name is fixed to the session, not to the run,
    leaves the previous round's result exactly where this round's probe looks.
    A round that starts while the old done-file is still there was answered
    ``finished`` (0) by it before its own run had done anything (claunch-asfp8,
    measured on s7458-i's round 3). So a launch now writes its done-file under
    a per-run name and leaves a pointer -- ``<measure>-launch.current`` -- whose
    content is that done path (written *before* the command starts, so the probe
    has an answer while the run is going: a live pid is 1).

    Given ``--current``, the gate reads the done path from the pointer, takes
    the pid from the pointer's ``.pid`` sibling when ``--pid`` is empty, and
    answers:

    * 0 / 1 / 3 exactly as above, for the run the pointer names;
    * 2 when the pointer is missing or empty (this round has launched nothing);
    * 2 when ``--since`` (an ISO 8601 instant or epoch seconds; the round's
      start, ``$CFLOW_DATA_ROUND_START``'s ``since`` when not given) is later
      than the pointer's mtime -- the pointer belongs to an earlier round.
      Saying 2, never 0: the old result is not this round's result.

    ``--done`` / ``--pid`` keep their meaning for a record that carries its own
    paths (the ``pending_tests`` watch does), so an unsettled record from an
    earlier round still finds the done-file its launch wrote. An explicit
    ``--done`` wins over ``--current`` when both are given.

Any other status (``finished``, ``green``, ``red``) has nothing to watch: 1.
Landing a green record is a ``land-only`` round of the worker, whose own
landed check confirms the merge -- this gate does not watch merges.

Exit codes:

    0  the run finished (its done-file is there)
    1  nothing changed / not yet
    2  could not tell (bad arguments, no pid recorded, the OS would not
       say). Never folded into a verdict -- the next poll asks again.
    3  lost: no done-file and no live process
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import List, Optional

#: The run data key a probe gets as ``$CFLOW_DATA_ROUND_START``; its ``since``
#: is the round's start instant. cflow2 writes it for probes (:func:`_value_env`).
ROUND_START_DATA = "CFLOW_DATA_ROUND_START"

FINISHED = 0
NOT_YET = 1
CANNOT_TELL = 2
LOST = 3

#: Statuses whose question is "has the run finished?".
RUN_STATUSES = ("running", "lost")


def done_written(path: str) -> bool:
    """The done-file is there and not empty (the wrapper writes the exit code
    to ``<done>.tmp`` and renames it, so a half-written file never shows)."""
    try:
        p = Path(path)
        return p.is_file() and p.stat().st_size > 0
    except OSError:
        return False


def pid_alive(pid: Optional[int]) -> Optional[bool]:
    """Whether ``pid`` lives; None when there is no pid or it cannot tell."""
    if not pid or pid <= 0:
        return None
    from claude_launcher.daemon_client import process_alive

    return process_alive(pid)


def run_state(done: str, pid: Optional[int], status: str) -> int:
    if not done:
        return CANNOT_TELL
    if done_written(done):
        return FINISHED
    if status == "lost":
        return NOT_YET
    alive = pid_alive(pid)
    if alive is True:
        return NOT_YET
    if alive is False:
        return LOST
    # no pid recorded, or the OS would not say: never call it lost on a guess
    return CANNOT_TELL


def _pid(value: str) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _pointer_done(path: str) -> str:
    """The done path a launch's pointer file names (empty when unreadable)."""
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _sibling_pid(done: str) -> Optional[int]:
    """The pid file a launch writes next to its done file (``<done>.pid``)."""
    if not done.endswith(".exit"):
        return None
    try:
        text = Path(done[: -len(".exit")] + ".pid").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return _pid(text)


def _epoch(value: str) -> Optional[float]:
    """An ISO 8601 instant or epoch seconds; None when it is neither."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _round_start_epoch() -> Optional[float]:
    """The round's start, from the run data cflow2 gives a probe.

    The probe string cannot interpolate run data (it runs as a command), so a
    probe that needs the boundary reads this variable instead of carrying it.
    A test or a hand-run has no such variable and no boundary to apply.
    """
    try:
        record = json.loads(os.environ.get(ROUND_START_DATA) or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    return _epoch(str(record.get("since") or ""))


def _pointer_state(pointer: str, since: Optional[float]) -> Optional[str]:
    """None when the pointer is this round's, else the reason it is not."""
    path = Path(pointer)
    try:
        info = path.stat()
    except OSError:
        return (f"targeted-done: cannot tell -- no current-run pointer at {pointer} "
                "(this round has launched nothing)")
    if since is not None and info.st_mtime < since:
        stamp = datetime.fromtimestamp(info.st_mtime).isoformat(timespec="seconds")
        return (f"targeted-done: cannot tell -- the current-run pointer at {pointer} "
                f"predates this round (written {stamp}); its run is an earlier one")
    return None


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="claunch gate targeted-done", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--status", default="running",
                    help="the record's status (the watch passes $CFLOW_ITEM_STATUS)")
    ap.add_argument("--done", default="", help="the run's done-file")
    ap.add_argument("--pid", default="", help="the run's process id (empty: unknown)")
    ap.add_argument("--current", default="",
                    help="the launch's pointer file: its content is this round's "
                         "done-file (see the docstring)")
    ap.add_argument("--since", default="",
                    help="the round's start (ISO 8601 or epoch seconds); a pointer "
                         "written earlier belongs to another round. Defaults to "
                         f"${ROUND_START_DATA}'s since when the probe has it")
    args = ap.parse_args(argv)
    status = (args.status or "").strip()
    done = (args.done or "").strip()
    pid = _pid(args.pid)
    stale = None
    if (args.current or "").strip() and not done:
        pointer = args.current.strip()
        since = _epoch(args.since) or _round_start_epoch()
        stale = _pointer_state(pointer, since)
        done = _pointer_done(pointer)
        if stale is None and not done:
            stale = (f"targeted-done: cannot tell -- the current-run pointer at "
                     f"{pointer} names no done path")
        if stale is None and pid is None:
            pid = _sibling_pid(done)
    if stale is not None:
        code = CANNOT_TELL
    elif status in RUN_STATUSES:
        code = run_state(done, pid, status)
    else:
        code = NOT_YET
    if stale is not None:
        print(stale, file=sys.stderr)
    elif code == CANNOT_TELL and not done:
        # Say why. An empty --done is what a probe gets when the engine did
        # not give it the session's $CLAUNCH_SCRATCH, and three of these in
        # a row made a round's tests-wait undecidable while its run was
        # still going (claunch-6i9b3). The exit code stays 2 -- this gate
        # cannot tell either way -- but the round's journal now carries the
        # reason instead of a bare "exit=2".
        print("targeted-done: cannot tell -- no --done path given "
              "(a probe that names $CLAUNCH_SCRATCH got an empty one; "
              "claunch-6i9b3)", file=sys.stderr)
    print(f"targeted-done: status={status or '-'} exit={code}")
    return code


if __name__ == "__main__":
    sys.exit(main())
