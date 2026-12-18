"""The gds6 scheduler actions client (claunch-6m94o, gds6-0qw1.13).

A milestone scope can lock: its design was abandoned because a state it
builds on is not in the code yet (shelter-zero-2-2ne). gds6 offers the
scheduler a machine-token API to move such a scope out of the way -- defer
it, put it after the scopes it needs, close the abandoned design run -- with
every call recorded (reason, caller, the value before) and the first two
revertible. The shape is the one agreed on th-cfea91 (m-ee065397, gds6 board
gds6-0qw1.13 「API DRAFT v2」):

* base URL and token: ``planner.server`` and the machine token
  (:func:`planner_http.auth_headers`, the same machineGuard);
* write body ``{caller, reason (1..500), request_id? (idempotent: the same
  value answers the first answer), dry_run?}``;
* answer ``{ok, action_id, kind, frame_id|run_id, before, after, revertible,
  revert, milestone_changed?}``; a scope's ``before``/``after`` is
  ``{milestone, position, after: [frame_id], in_milestone}``, a run's
  ``{run_id, stage, status}``; an error ``{ok: false, error, code}``.

Every method and path it may send is :data:`CONTRACT` and nothing else. The
write client lives here, as ``milestone_gds6`` does, and not in
:mod:`planner_http`, which the Fleet panel reads through and which stays
GET-only (tests/test_fleet_status.py test_the_client_has_no_way_to_write).
Nothing here answers a person's question: a run that waits on one is
gds6's 409 ``waiting_human``, and the answer stays on the delivery screen.

The policy -- when the scheduler may call these on its own, how often, and
what goes to the board -- is :mod:`milestone_unlock`'s.
"""
from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
import uuid
from typing import Any, Dict, List, Optional

from . import planner_http
from .planner_http import Refused, Unreachable

#: Whether the scheduler paths sit under ``/w/<workspace>`` as planner
#: contract v2 does. The agreed draft names only ``planner.server`` as the
#: base; the one constant to flip if gds6 serves them at the server root.
UNDER_WORKSPACE = True
#: Seconds one call may take.
TIMEOUT = 30.0
#: The reason's length gds6 accepts.
REASON_MAX = 500

_SEG = r"[^/?#]+"
#: The kinds of write, as gds6 names them in an answer's ``kind``.
WRITES = ("defer", "move-after", "close-abandoned", "stop")
#: Every method and path this client may send (under the base).
CONTRACT = (
    ("POST", re.compile(rf"^/api/scheduler/scopes/{_SEG}/defer$")),
    ("POST", re.compile(rf"^/api/scheduler/scopes/{_SEG}/move-after$")),
    ("POST", re.compile(rf"^/api/scheduler/scopes/{_SEG}/pred-override$")),
    ("POST", re.compile(rf"^/api/scheduler/scopes/{_SEG}/external-pred$")),
    ("POST", re.compile(rf"^/api/scheduler/runs/{_SEG}/close-abandoned$")),
    ("POST", re.compile(rf"^/api/scheduler/runs/{_SEG}/stop$")),
    ("POST", re.compile(rf"^/api/scheduler/actions/{_SEG}/revert$")),
    ("GET", re.compile(r"^/api/scheduler/actions$")),
    ("GET", re.compile(rf"^/api/scheduler/scopes/{_SEG}/prereq-candidates$")),
)


def _q(value: str) -> str:
    return urllib.parse.quote(str(value), safe="")


def base(server: str, workspace: str) -> str:
    """Where the paths start: ``<server>/w/<ws>`` (:data:`UNDER_WORKSPACE`)
    or the server root -- the same address checks either way."""
    root = planner_http._base(server, workspace)
    return root if UNDER_WORKSPACE else root.rsplit("/w/", 1)[0]


def call(server: str, workspace: str, method: str, path: str, body: Optional[dict] = None,
         query: Optional[Dict[str, str]] = None, *, timeout: float = TIMEOUT,
         opener: planner_http.Opener = planner_http._open, session: str = "") -> dict:
    """One scheduler call. A method and path outside :data:`CONTRACT` is
    refused before anything is sent. ``session`` is the calling session
    (:func:`planner_http.prepare`); ``""`` sends no session header."""
    if not any(m == method and p.match(path) for m, p in CONTRACT):
        raise ValueError(f"not a gds6 scheduler call: {method} {path}")
    url = base(server, workspace) + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"accept": "application/json"}
    if data is not None:
        headers["content-type"] = "application/json"
    req = urllib.request.Request(url, method=method, data=data, headers=headers)
    return planner_http._request(req, timeout, opener, session=session)


#: The caller a call made for no session records (a person's shell).
NO_SESSION = "unknown"


def caller_name(session: str = "") -> str:
    """The ``caller`` gds6 records: ``claunch:<session>``
    (:func:`planner_http.session_value`, the same string a session's calls
    carry in :data:`planner_http.SESSION_HEADER` -- gds6 refuses a write whose
    header and caller differ, 400 ``caller_mismatch``). The session comes from
    the caller, the same source as the header: this never reads
    ``CLAUNCH_SESSION``, which in the daemon is the session of the shell that
    started it (claunch-2yiij) and would be recorded as the caller of a call
    no session made (px83d review c). No session is :data:`NO_SESSION`."""
    return planner_http.session_value(session or NO_SESSION)


def new_request_id(caller: str) -> str:
    return f"{caller}:{uuid.uuid4().hex[:12]}"


def check_reason(reason: str) -> str:
    reason = str(reason or "").strip()
    if not reason:
        raise ValueError("reason is required (1..500 characters)")
    if len(reason) > REASON_MAX:
        raise ValueError(f"reason is {len(reason)} characters; gds6 takes at most {REASON_MAX}")
    return reason


def code_of(exc: Refused) -> str:
    """The ``code`` of a gds6 error answer (``open_runs``, ``waiting_human``,
    ...), or ``""``."""
    body = exc.body if isinstance(exc.body, dict) else {}
    return str(body.get("code") or "")


def _write(conn: dict, path: str, extra: dict, *, caller: str, reason: str,
           request_id: str = "", dry_run: bool = False, opener=planner_http._open,
           timeout: float = TIMEOUT) -> dict:
    body = {"caller": caller, "reason": check_reason(reason), **extra}
    body["request_id"] = request_id or new_request_id(caller)
    if dry_run:
        body["dry_run"] = True
    session = str(conn.get("session") or "")
    if session and caller != planner_http.session_value(session):
        # gds6 would answer 400 caller_mismatch; say so before sending.
        raise ValueError(f"caller {caller!r} is not this session's "
                         f"({planner_http.session_value(session)!r})")
    try:
        out = call(conn["server"], conn["workspace"], "POST", path, body,
                   timeout=timeout, opener=opener, session=session)
    except Unreachable:
        # The request id makes the write idempotent: asking again with it
        # answers the first answer if the first call did land.
        out = call(conn["server"], conn["workspace"], "POST", path, body,
                   timeout=timeout, opener=opener, session=session)
    return {**out, "request_id": body["request_id"]}


def defer(conn: dict, frame: str, **kw) -> dict:
    """Take ``frame`` out of its milestone (404, 400 already OUT, 409
    open_runs, 409 ended)."""
    return _write(conn, f"/api/scheduler/scopes/{_q(frame)}/defer", {}, **kw)


def move_after(conn: dict, frame: str, after: List[str], *, milestone: str = "", **kw) -> dict:
    """Put ``frame`` after the frames ``after`` (400 cycle, 400 order, 409
    open_runs); ``milestone`` moves it to that milestone too."""
    extra: dict = {"after": list(after)}
    if milestone:
        extra["milestone"] = milestone
    return _write(conn, f"/api/scheduler/scopes/{_q(frame)}/move-after", extra, **kw)


#: The states of an external prerequisite (gds6-0qw1.67): the caller reads
#: them off the board -- gds6 does not.
EXTERNAL_STATES = ("open", "merged")


def external_pred(conn: dict, frame: str, issue: str, state: str, *,
                  title: Optional[str] = None, provides: Optional[str] = None,
                  **kw) -> dict:
    """Attach the board issue ``issue`` to ``frame`` as an external
    prerequisite, or update its ``state`` (gds6-0qw1.67): outside gds6's
    order and cycle checks, no 409 on open runs (400 bad_*, 404
    not_in_milestone). ``title`` and ``provides`` are required the first
    time; an update sends ``issue`` and ``state`` only. A dry run answers
    the one already attached as ``previous``."""
    if state not in EXTERNAL_STATES:
        raise ValueError(f"state must be one of {', '.join(EXTERNAL_STATES)}, not {state!r}")
    extra: dict = {"issue": issue, "state": state}
    if title is not None:
        extra["title"] = title
    if provides is not None:
        extra["provides"] = provides
    return _write(conn, f"/api/scheduler/scopes/{_q(frame)}/external-pred", extra, **kw)


#: The modes of a predecessor override (claunch-smu29): ``flip`` makes
#: ``frame`` follow ``pred`` where it did not and the reverse, ``remove`` drops
#: ``pred`` from ``frame``'s predecessors.
PRED_MODES = ("flip", "remove")


def pred_override(conn: dict, frame: str, pred: str, mode: str, **kw) -> dict:
    """Flip or remove the predecessor ``pred`` of ``frame`` (400 cycle with
    ``cycle_path``, 409 open_runs, 404). ``dry_run=True`` answers what would
    change, including ``cycles``, and writes nothing."""
    if mode not in PRED_MODES:
        raise ValueError(f"mode must be one of {', '.join(PRED_MODES)}, not {mode!r}")
    return _write(conn, f"/api/scheduler/scopes/{_q(frame)}/pred-override",
                  {"pred": pred, "mode": mode}, **kw)


def close_abandoned(conn: dict, run_id: str, **kw) -> dict:
    """Close an abandoned design run with the reason (409 run_alive, 409
    waiting_human)."""
    return _write(conn, f"/api/scheduler/runs/{_q(run_id)}/close-abandoned", {}, **kw)


def stop_run(conn: dict, run_id: str, *, person: str = "", expect: Optional[dict] = None,
             **kw) -> dict:
    """Stop a delivery run (gds6-0qw1.68, claunch-px83d). Without ``person``
    it is a judgement only -- ``200 {written: false, needs_person, question,
    recommendation, evidence{run_id, round, round_stage, scan_id,
    commit_sha}, revertible: false}`` -- whatever ``dry_run`` says. With
    ``person`` (the person who pressed the card) it is sent as
    ``caller_kind: person``, which gds6 takes only without the session header
    (403 ``person_not_allowed``): the connection must carry no session. A
    confirmation sends the judgement's ``expect`` (``round``, ``round_stage``,
    ``scan_id``) and the judgement's ``request_id``: 201 ``written: true
    action_id``; 409 ``stale`` with a new judgement when the run moved on;
    409 ``run_ended``; the same ``request_id`` again answers 200
    ``replayed``."""
    extra: dict = {}
    if person:
        if conn.get("session"):
            raise ValueError("a person's stop is sent without a session (gds6 403 person_not_allowed)")
        extra = {"caller_kind": "person", "person": person}
        if expect:
            extra["expect"] = {k: expect.get(k) for k in ("round", "round_stage", "scan_id")}
    return _write(conn, f"/api/scheduler/runs/{_q(run_id)}/stop", extra, **kw)


def stop_by_agent(conn: dict, run_id: str, **kw) -> dict:
    """Stop a delivery run as the calling agent session (gds6-0qw1.78,
    claunch-5snza): ``caller_kind: "agent"``, the session in
    :data:`planner_http.SESSION_HEADER` (the connection's ``session``), no
    person's card. gds6 answers 409 job_active (the run's last job is
    running, queued, or rejected with attempts left), run_ended or
    request_id_reused, 404 no_run, 400 agent_needs_session, caller_mismatch
    or bad_reason. The permission ``milestone.run.stop.agent`` is claunch's
    and is checked by the CLI before this call. The answer is read by
    :func:`agent_stop_result` -- the one place that knows its shape."""
    if not str(conn.get("session") or "").strip():
        raise ValueError("an agent's stop names its session (x-gds6-session); "
                         "this call has none -- run it from a claunch session")
    if kw.pop("dry_run", False):
        raise ValueError("an agent's stop is the write; its judgement is stop_run without person")
    return _write(conn, f"/api/scheduler/runs/{_q(run_id)}/stop", {"caller_kind": "agent"}, **kw)


#: What an agent's stop loses, as :func:`agent_stop_result` reads it.
LOST_KEYS = ("open_questions", "chosen_answers", "last_job")


#: gds6's refusals of an agent's stop (gds6-0qw1.78), as the CLI explains
#: them: ``(exit, what it means)``. 1 is "refused", 64 "usage" (the call was
#: malformed on this side).
AGENT_STOP_REFUSALS = {
    "job_active": (1, "the run's last job is running or queued -- stop it once that job ends"),
    "run_ended": (1, "the run has already ended"),
    "request_id_reused": (1, "this request id was used for another request"),
    "no_run": (1, "gds6 has no such run"),
    "agent_needs_session": (64, "gds6 got no x-gds6-session header"),
    "caller_mismatch": (64, "the caller and the x-gds6-session header differ"),
    "bad_reason": (64, "gds6 refused the reason (1..500 characters)"),
}


def agent_stop_result(answer: Any) -> dict:
    """gds6's answer to :func:`stop_by_agent`, read into ``{written,
    action_id, replayed, stopped_by, lost: {open_questions, chosen_answers,
    last_job}}`` -- the one reader of that shape.

    The shape (gds6-0qw1.78, s6451 th-16de28 m-4314a3c6): ``201 {written:
    true, needs_person: false, stopped_by: {kind: "agent", session, reason,
    at}, lost: {open_questions: int, chosen_answers: [{key, option, by}],
    last_job: {job_id, status, attempts} | null}, action_id, kind: "stop_run",
    run_id, frame_id, before, after, evidence, revertible: false}``. The same
    ``request_id`` again answers ``200 replayed: true`` with the first answer,
    which is a stop written. A key gds6 did not send is ``None`` -- unknown,
    which a reader never prints as zero; ``last_job: null`` (sent) is no job."""
    a = answer if isinstance(answer, dict) else {}
    lost_raw = a.get("lost") if isinstance(a.get("lost"), dict) else {}
    lost = {k: (lost_raw[k] if k in lost_raw else a.get(k)) for k in LOST_KEYS}
    lost["last_job_sent"] = "last_job" in lost_raw or "last_job" in a
    replayed = a.get("replayed") is True
    stopped_by = a.get("stopped_by") if isinstance(a.get("stopped_by"), dict) else {}
    return {"written": a.get("written") is True or replayed,
            "action_id": str(a.get("action_id") or ""),
            "replayed": replayed,
            "stopped_by": stopped_by,
            "lost": lost}


def revert(conn: dict, action_id: str, **kw) -> dict:
    """Revert a defer, move-after or external-pred (409 stale, already_reverted). gds6 takes
    no dry run here."""
    if kw.pop("dry_run", False):
        raise ValueError("revert takes no dry run")
    return _write(conn, f"/api/scheduler/actions/{_q(action_id)}/revert", {}, **kw)


def actions(conn: dict, *, frame_id: str = "", run_id: str = "", caller: str = "",
            limit: int = 0, before: str = "", opener=planner_http._open,
            timeout: float = TIMEOUT) -> dict:
    """The recorded actions, newest first; ``next`` is the cursor for
    ``before``."""
    query = {k: str(v) for k, v in (("frame_id", frame_id), ("run_id", run_id),
                                     ("caller", caller), ("limit", limit),
                                     ("before", before)) if v}
    return call(conn["server"], conn["workspace"], "GET", "/api/scheduler/actions",
                query=query or None, timeout=timeout, opener=opener,
                session=str(conn.get("session") or ""))


def prereq_candidates(conn: dict, frame: str, *, opener=planner_http._open,
                      timeout: float = TIMEOUT) -> List[dict]:
    """The scopes ``frame`` could follow: ``[{frame_id, milestone, position,
    shared_anchors}]`` (gds6-0qw1.12)."""
    out = call(conn["server"], conn["workspace"], "GET",
               f"/api/scheduler/scopes/{_q(frame)}/prereq-candidates",
               timeout=timeout, opener=opener, session=str(conn.get("session") or ""))
    rows = out.get("candidates")
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
