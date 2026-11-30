"""Is there a session that would take this worker's landing request?

``improv-worker-v2``'s landing gate used to look at everything except the
one fact that decides whether its request can go anywhere. Five machine
checks passed, the worker chose ``request``, and only then -- at
``integration-request``, as the daemon filed the push -- was the routing
attempted. When it failed, the board had already moved to ``in_review`` and
the failure arrived as a journal line:

    result: NOT queued -- parent `s1524` holds no `merger` role in the
    worker's mesh (`s1524`); mesh leader fallback: no leader in mesh `s1524`

and then as a nudge loop that reported ``outcome=ok`` twenty-five times over
about four hours without sending anything (claunch-od1mx; measured on run
``20261027-192120-21d28c``). The person learned about it from the worker's
prose, after the time had been spent.

The routing rule already existed and already answered the question. It is
:class:`claude_launcher.daemon.landing_route.Router`, the code the push clock
runs, so asking it before the request and then pushing through it cannot
disagree about who can merge. This gate is the asking: it adds no rule, and
its verdict is the Router's own.

Exit code 0 = there is a target, 1 = there is none, 2 = this could not be
told. The three values are the convention ``landed_check`` established for
this workflow's other gates, and they mean what they mean there -- except
that here the middle one has a consequence: it is the branch that turns a
round away from ``request`` and toward a person, so "could not tell" must
never be spelled as "none". That distinction is carried by
:attr:`~claude_launcher.daemon.landing_route.Target.undecidable`, set by the
Router itself where its walk stopped on a fact it could not read -- not by
matching the wording of a reason, which a reworded sentence would silently
reclassify as a definite nobody.

``--channel`` (claunch-1uvx5.5) adds two codes for a probe that branches on
the message channel rather than on the routing alone: 3 = there is a target
and the receiver is in a mesh this session can join (``channel.join``), 4 =
there is a target and no channel to it. 0 then means target *and* channel
connected; 1 and 2 keep their meaning, and an answer without ``channel``
(a daemon serving only the plain path) is 2. Without ``--channel`` the codes
are the three above, unchanged.

It runs the Router where the Router lives. A worker's routing reads the
daemon's session table, its mesh rosters and its run slots; none of that is
in this process, so the gate asks ``GET /api/cflow2/landing-target`` and the
daemon's handler builds the answer from the same objects the clock pushes
through (see the handler's docstring for why its directory set matches the
trigger path's). The gate therefore holds the standard library plus
:mod:`claude_launcher.daemon_client`, which is stdlib-only by design -- the
same constraint every gate here is under (``uv run --no-sync`` never
populates a worktree's ``.venv``).

The direction comes from the run, not from the caller: ``relation`` is the
start input ``integration-request``'s own triggers branch on
(``stacked`` -> ``parent:landing``, ``independent`` -> ``leader:landing``).
Taking it as an argument would put a second reading of the same value in the
gate's path, where it could differ from the push's. ``--relation`` exists
only for a caller asking about a run it has no scope for.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

#: There is somebody to take the request.
TARGET = 0
#: There is nobody -- a definite answer.
NO_TARGET = 1
#: The question could not be answered (no daemon, an unreadable run, a walk
#: that stopped on a fact it could not read). Never folded into NO_TARGET.
CANNOT_TELL = 2

#: ``--channel`` only: there is a target and the channel to it could not be
#: opened in any mesh, but the receiver is in a mesh this session can join
#: (the answer's ``channel.join``, gds6-l9uv).
JOINABLE = 3
#: ``--channel`` only: there is a target and no channel to it, and no mesh to
#: join either (no member in the run's mesh, the run names no mesh, the link
#: could not be set).
NO_CHANNEL = 4

#: The path the daemon serves the answer on.
PATH = "/api/cflow2/landing-target"
#: The same answer, after the daemon opens the message channel between the
#: run's session and the receiver it names (``--connect``, claunch-4ec0k).
CONNECT_PATH = PATH + "/connect"

#: How long the daemon call may take. A gate sits on the way out of a step,
#: so this is the ceiling on what it may add; the Router walk itself is
#: local reads.
TIMEOUT = 30.0

#: How long a "no target" whose receiver is only between rounds
#: (``deferred`` in the answer: its slot declares a landing queue and is not
#: live now) is asked again before it stands (claunch-az237.6). Measured on
#: s29: the gap between a round's end and the next round's run is 62-75 s
#: (the recur minimum of 60 s plus 2-15 s to start), and an agent's Bash call
#: is cut at 90 s by default -- 80 s is the longest measured gap plus 5 s and
#: still 10 s under that cut.
DEFERRED_WAIT = 80.0
#: How often it is asked again meanwhile.
DEFERRED_EVERY = 10.0


def _session_from_env() -> str:
    """The session this probe acts as. A v2 probe is given the run's driver
    (``cflow2.runtime._probe_session``), never the daemon's own ambient
    name, so reading the environment is reading the run."""
    return (os.environ.get("CLAUNCH_SESSION") or "").strip()


def ask(cwd: str, scope: str, relation: str = "",
        timeout: float = TIMEOUT, connect: bool = False, join: bool = False,
        ) -> Tuple[Optional[Dict[str, Any]], str]:
    """(the daemon's answer, why there is none). A None answer is never an
    empty one: it says the question did not reach the place that answers it,
    which the caller reports as :data:`CANNOT_TELL`.

    The two reasons are kept apart because they lead a reader to different
    places. A daemon that did not answer may be restarting; a daemon that
    answered ``404`` for this path is running a build that does not have it
    -- the workflow came from a newer package than the process serving it --
    and no amount of retrying will change that. Both are ``2`` here; the
    difference is in the sentence, and in what the reader has to do.

    ``connect`` asks the daemon to open the channel too (POST
    :data:`CONNECT_PATH`); the answer then carries ``channel``. ``join``
    (with ``connect``) lets it join this session to the mesh the receiver
    was found in when that is the only way to reach it (``channel.join``).
    """
    from .. import daemon_client

    client = daemon_client.connect()
    if client is None:
        return None, "the daemon is not reachable"
    query = f"cwd={_quote(cwd)}&scope={_quote(scope)}"
    if relation:
        query += f"&relation={_quote(relation)}"
    if connect and join:
        query += "&join=1"
    path = CONNECT_PATH if connect else PATH
    try:
        if connect:
            doc = client.post(f"{path}?{query}", timeout=timeout)
        else:
            doc = client.get(f"{path}?{query}", timeout=timeout)
    except daemon_client.DaemonClientError as exc:
        if getattr(exc, "status", None) == 404:
            return None, (
                f"this daemon has no {path} route -- it is running a build older "
                f"than the workflow asking, so the routing cannot be measured "
                f"until a daemon running this code serves it (a person restarts "
                f"it; a session may not)"
            )
        return None, f"the daemon did not answer ({exc})"
    return (doc if isinstance(doc, dict) else None), (
        "" if isinstance(doc, dict) else "the daemon's answer was not an object")


def _quote(value: str) -> str:
    from urllib.parse import quote

    return quote(str(value or ""), safe="")


def verdict(doc: Optional[Dict[str, Any]]) -> int:
    """The exit code for one answer. ``undecidable`` wins over everything:
    a walk that could not read a roster has not shown that nobody can
    merge, and the workflow acts on the difference."""
    if doc is None:
        return CANNOT_TELL
    if doc.get("undecidable"):
        return CANNOT_TELL
    return TARGET if doc.get("holder") else NO_TARGET


def channel_verdict(doc: Optional[Dict[str, Any]]) -> int:
    """The exit code of ``--channel``: the routing verdict, and on a target
    the state of the message channel the daemon just tried to open
    (claunch-1uvx5.5). improv-worker-v2's ``landing-channel`` used to ask its
    agent to re-derive that state from four commands (receiver, run mesh,
    handles, connected pairs) -- the same facts the daemon's
    ``channel.connected`` already answers, read by the same roster. Without a
    ``channel`` in the answer (a daemon that served the plain path) this
    cannot tell."""
    code = verdict(doc)
    if code != TARGET:
        return code
    ch = (doc or {}).get("channel")
    if not isinstance(ch, dict):
        return CANNOT_TELL
    if ch.get("connected"):
        return TARGET
    if ch.get("join"):
        return JOINABLE
    return NO_CHANNEL


def ask_through_gap(cwd: str, scope: str, relation: str = "", timeout: float = TIMEOUT,
                    connect: bool = False, join: bool = False, *,
                    wait: float = DEFERRED_WAIT, every: float = DEFERRED_EVERY,
                    sleep: Any = None, clock: Any = None,
                    ) -> Tuple[Optional[Dict[str, Any]], str]:
    """:func:`ask`, asked again while the answer is "no target" only because
    the receiver is between rounds (``deferred``), for up to ``wait`` seconds.

    A leader's queue is a run, and between two rounds there is no run for
    about a minute: the slot is ``done`` until the next round stands up. A
    probe taken in that minute used to answer "has no run in this repository
    that declares a landing queue" -- the reason a leader that holds no queue
    at all gets -- and the round went to the no-target branch (claunch-az237.6).
    The daemon now says ``deferred`` for that case; this waits it out.

    The answer that stands carries ``deferred_wait``: how many times it was
    asked again and for how long, so a reader can tell a gap that closed from
    one that did not. Every other answer (a target, a definite nobody, cannot
    tell) is returned at once."""
    import time

    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    start = clock()
    asked = 0
    while True:
        doc, why = ask(cwd, scope, relation, timeout, connect=connect, join=join)
        if doc is None or verdict(doc) != NO_TARGET or not doc.get("deferred"):
            break
        left = wait - (clock() - start)
        if left <= 0:
            break
        sleep(min(every, left))
        asked += 1
    if doc is not None and asked:
        doc["deferred_wait"] = {"asked_again": asked,
                                "seconds": round(clock() - start, 1),
                                "limit": wait}
    return doc, why


def _render(doc: Optional[Dict[str, Any]], code: int, why: str = "") -> str:
    """One line a reader (and the agent's journal) can act on: the Router's
    own sentences, not a paraphrase of them."""
    if doc is None:
        return f"cannot tell: {why or 'the routing could not be measured'}"
    if code == TARGET:
        h = doc.get("holder") or {}
        where = f"{h.get('cwd')} {h.get('run') or 'main'} ({h.get('version')})"
        note = ""
        if doc.get("found_in"):
            note = (f" -- found in mesh {doc['found_in']!r}, not one of the "
                    f"worker's own")
        if doc.get("demoted"):
            note += f" -- {doc['demoted']}"
        if doc.get("passed"):
            note += f" -- passed over: {'; '.join(doc['passed'])}"
        return f"target: {doc.get('owner')!r} at {where}{note}{_channel(doc)}"
    if code == CANNOT_TELL:
        return f"cannot tell: {doc.get('why') or 'the walk could not be read'}"
    line = f"no target: {doc.get('why') or 'nobody can merge this request'}"
    waited = doc.get("deferred_wait")
    if doc.get("deferred"):
        line += f" -- the receiver's queue is declared and not live: {doc['deferred']}"
        if isinstance(waited, dict):
            line += (f" (asked again {waited.get('asked_again')} times over "
                     f"{waited.get('seconds')}s, limit {waited.get('limit')}s)")
    return line


def _channel(doc: Dict[str, Any]) -> str:
    """The ``--connect`` part of the line, or nothing without one."""
    ch = doc.get("channel")
    if not isinstance(ch, dict):
        return ""
    if ch.get("connected"):
        how = "opened" if ch.get("opened") else "already there"
        if ch.get("joined"):
            how = "joined the mesh and opened"
        return (f" -- channel: connected ({how}) in mesh {ch.get('mesh')!r}: "
                f"{ch.get('handle')} <-> {ch.get('owner_handle')}")
    if ch.get("join"):
        return (f" -- channel: missing, joinable in mesh {ch['join']!r} "
                f"({ch.get('why') or 'not opened'})")
    return f" -- channel: missing ({ch.get('why') or 'not opened'})"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--repo",
        default=None,
        help="the checkout the question is asked from (default: this "
             "session's own, as the daemon records it; else the working "
             "directory)",
    )
    parser.add_argument(
        "--scope",
        default=None,
        help="the run's scope (default: this probe's session -- a v2 probe "
             "is given the run's driver)",
    )
    parser.add_argument(
        "--relation",
        default=None,
        help="stacked | independent. Omitted: the run's own inputs.relation, "
             "which is what the push branches on -- pass this only when "
             "asking about a run you have no scope for",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="print the daemon's whole answer (owner, holder, why, passed, "
             "refused, undecidable, demoted) instead of the one-line verdict",
    )
    parser.add_argument(
        "--connect", action="store_true",
        help="also have the daemon open the message channel between this "
             "run's session and the receiver it names, in the run's mesh "
             "(the answer gains 'channel'; the exit code is still the "
             "routing verdict)",
    )
    parser.add_argument(
        "--join", action="store_true",
        help="with --connect: when the receiver is only in a mesh this "
             "session is not in (the answer's 'channel.join'), join that mesh "
             "and link to the receiver alone",
    )
    parser.add_argument(
        "--channel", action="store_true",
        help="implies --connect: the exit code also says whether the channel "
             f"stands -- {TARGET} target and channel connected, {NO_TARGET} no "
             f"target, {CANNOT_TELL} cannot tell (also: no channel in the "
             f"answer), {JOINABLE} target in a mesh this session can join "
             f"(channel.join), {NO_CHANNEL} target and no channel. For a probe "
             "that branches on the channel (improv-worker-v2 landing-channel)",
    )
    parser.add_argument(
        "--deferred-wait", type=float, default=DEFERRED_WAIT,
        help=f"when the only reason for 'no target' is a receiver between "
             f"rounds (the answer's 'deferred'), ask again every "
             f"{DEFERRED_EVERY:g}s for up to this many seconds (default "
             f"{DEFERRED_WAIT:g}; 0 answers at once)")
    parser.add_argument("--timeout", type=float, default=TIMEOUT,
                        help=f"how long the daemon call may take (default {TIMEOUT:g}s)")
    args = parser.parse_args(argv)

    from ..daemon.work_location import WorkLocationError
    try:
        cwd = args.repo or _own_checkout()
    except WorkLocationError as exc:
        print(f"cannot tell: {exc}", file=sys.stderr)
        return CANNOT_TELL
    scope = args.scope or _session_from_env()
    doc, why = ask_through_gap(cwd, scope, (args.relation or "").strip(), args.timeout,
                               connect=args.connect or args.channel, join=args.join,
                               wait=max(0.0, args.deferred_wait))
    code = verdict(doc)
    if args.json:
        print(json.dumps(doc if doc is not None else {"error": why}, ensure_ascii=False))
    else:
        print(_render(doc, code, why), file=sys.stdout if code != CANNOT_TELL else sys.stderr)
    if args.channel:
        code = channel_verdict(doc)
        if code == CANNOT_TELL and doc is not None and verdict(doc) == TARGET:
            print("cannot tell: the answer carries no channel", file=sys.stderr)
    return code


def _own_checkout() -> str:
    """The session's own tree, resolved the way every gate in this package
    resolves it: ``--repo`` never comes here, so a run keyed elsewhere than
    the session stands still asks about the session's tree.

    Anything that goes wrong falls back to the working directory -- the
    answer every caller gave before ``own_checkout`` existed."""
    try:
        from ..cflow import checkout

        return checkout.own_checkout(None)[0]
    except Exception as exc:  # noqa: BLE001 - no package, no daemon, no session
        from ..config import RealHomeInTest
        from ..daemon.work_location import WorkLocationError
        if isinstance(exc, (WorkLocationError, RealHomeInTest)):
            raise
        return os.getcwd()


if __name__ == "__main__":
    raise SystemExit(main())
