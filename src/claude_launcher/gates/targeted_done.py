"""Where does a targeted run that a round left running stand?

improv-worker-v2's ``keep-continue`` (claunch-uucld) lets a person close a
round without waiting for its targeted tests: the test process keeps running
in the session's shell, the round records it in the run's ``pending_tests``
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
import sys
from pathlib import Path
from typing import List, Optional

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


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="claunch gate targeted-done", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--status", default="running",
                    help="the record's status (the watch passes $CFLOW_ITEM_STATUS)")
    ap.add_argument("--done", default="", help="the run's done-file")
    ap.add_argument("--pid", default="", help="the run's process id (empty: unknown)")
    args = ap.parse_args(argv)
    status = (args.status or "").strip()
    if status in RUN_STATUSES:
        code = run_state(args.done, _pid(args.pid), status)
    else:
        code = NOT_YET
    if code == CANNOT_TELL and not (args.done or "").strip():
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
