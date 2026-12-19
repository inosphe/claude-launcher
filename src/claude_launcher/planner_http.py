"""The planner panel of the Fleet status view (claunch-n5fvj): read-only GETs.

A milestone fleet's scopes are designed on a planner server (``planner.kind``
``gds6``: the gds6 delivery plane). When a design waits on a person, the
scheduler's thread and the worker's terminal were the only places that said
so (R2, run.70914f0d8e64), and seeing the stage and the question count took a
``gds6-worker status`` in a shell. This module asks the server itself, over
HTTP, the same endpoints the planner contract v2 names (claunch-n73rk,
gds6-szil.24.13): ``GET /w/<ws>/api/delivery/<run>``, plus the run list of a
frame ``GET /w/<ws>/api/delivery?frame_id=<frame>`` for the window before the
board carries the run id (a decision wait comes before the ``DESIGN`` comment).

It never writes to the planner: :func:`get` builds only ``GET`` requests and
refuses any path outside :data:`ENDPOINTS` -- there is no method argument to
pass. Nothing here carries credentials: a server address with a user or a
password is refused, as gds6-worker refuses it, and the links it hands the
page are the configured public address (a relay URL) or none at all.

The milestone scope workflow's calls (``claunch milestone gds6``, planner
contract v2, claunch-n73rk) include writes (scan, design), so their client is
``milestone_gds6.call`` over ``milestone_gds6.CONTRACT``, not this module; it
reuses :func:`_base` and :func:`_request` here, the same reachability rule.
Neither has a path that answers a decision
(``answer``/``approve``/``reject``/``skip``/``next``/``stop``): those are a
person's, on the planner's delivery screen. :func:`judge` maps a run to the
v1 exit meanings, first match wins, as gds6-worker.mjs ``judge`` does.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Dict, List, Optional, Tuple

from . import planner_token, tls

#: The only paths a request may name (under ``/w/<workspace>``), all GET.
ENDPOINTS = (re.compile(r"^/api/delivery/[^/?#]+$"), re.compile(r"^/api/delivery$"),
             # The milestone progress summary (gds6-8mndu CONTRACT v1, claunch-t9sda).
             re.compile(r"^/api/milestone-progress$"),
             # Every milestone with its spec name and placed frames, read-only
             # (claunch-zgrbz: milestone reconcile, a moved scope's new key).
             re.compile(r"^/api/milestones$"),
             # The milestone clerk's per-scope check records, read-only
             # (gds6-o6zf.4 CONTRACT clerk-check-results v2 + NOTE layers,
             # claunch-bf53p). It answers from the gds6 DB alone: whether the
             # clerk session is alive, held, stopped or absent.
             re.compile(r"^/api/clerk/check-results$"),
             # The clerk session's row and live state (gds6-o6zf.4): the
             # generation and held/stopped/absent a wait card must name as its
             # unlocker (claunch-bf53p READER RULES addendum).
             re.compile(r"^/api/clerk/session$"),
             # The clerk's queue (claunch-rlta1, D2 s6451 m-3646f70f):
             # ``harvest[]`` / ``recheck[]`` (frame ids the clerk will record)
             # and ``blocked[]`` ({frame_id, error}: the server cannot check
             # them). Read to say why a scope waits, never to judge a pass.
             re.compile(r"^/api/clerk/pending$"))
#: Seconds one GET may take before the server counts as unreachable.
TIMEOUT = 3.0
#: Planner kinds this panel can read.
KINDS = ("gds6",)


class Unreachable(Exception):
    """The planner server did not answer (refused, timed out, a relay's
    502/504 with no planner body)."""


class TimedOut(Unreachable):
    """The planner server took longer than the call's timeout (claunch-9xahu):
    a slow answer, which a reader may tell apart from no answer at all."""


def _is_timeout(exc: BaseException) -> bool:
    """Whether ``exc`` (or the ``reason`` a URLError wraps) is a timeout."""
    for e in (exc, getattr(exc, "reason", None)):
        if isinstance(e, (TimeoutError, socket.timeout)):
            return True
        if isinstance(e, str) and "timed out" in e:
            return True
    return False


class Refused(Exception):
    """The planner answered with an error (4xx/5xx with a body). ``status``
    is the HTTP code (0 when the answer was not JSON) and ``body`` the
    decoded JSON object, or ``None`` -- a design 409 carries ``open_run``
    there."""

    def __init__(self, message: str, *, status: int = 0, body: Optional[dict] = None):
        super().__init__(message)
        self.status = status
        self.body = body


def _base(server: str, workspace: str) -> str:
    server = str(server or "").rstrip("/")
    parts = urllib.parse.urlsplit(server)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"planner.server is not an http(s) address: {server!r}")
    if parts.username or parts.password:
        raise ValueError("planner.server carries credentials; it must not")
    if not workspace:
        raise ValueError("planner.workspace is empty")
    return f"{server}/w/{urllib.parse.quote(str(workspace), safe='')}"


#: The machine token a client on another host sends to gds6 (gds6-dypt,
#: claunch-u5ql1): ``Authorization: Bearer <token>``. The spec and the epic
#: never carry it, and a server URL with credentials stays refused
#: (:func:`_base`). Sources, first wins (claunch-vmll8, :mod:`planner_token`):
#: this variable, then the file :data:`TOKEN_FILE_ENV` names (its contents
#: trimmed -- a host keeps it out of the shell's environment), then the token
#: the daemon stores in its own directory (``<daemon dir>/secrets/
#: planner-token``, set on the dashboard's Settings page). The names and
#: rules are gds6-dypt CONTRACT dypt-1 (comment 10687).
TOKEN_ENV = planner_token.TOKEN_ENV
TOKEN_FILE_ENV = planner_token.TOKEN_FILE_ENV

#: A token source is set but unusable -- a setup error, never sent as an
#: anonymous call.
TokenError = planner_token.TokenError


def auth_headers(environ=None) -> Dict[str, str]:
    """``{"authorization": "Bearer <token>"}`` from the first token source
    that is set (:func:`planner_token.resolve`), else ``{}`` (a same-host
    call needs no token -- gds6 lets loopback through without one)."""
    token, _source = planner_token.resolve(environ)
    return {"authorization": f"Bearer {token}"} if token else {}


#: The header gds6 reads a session caller from (gds6-0qw1.68, claunch-px83d).
#: A call that carries it is a session's; gds6 refuses it a person's act
#: (a scheduler stop confirmed as ``caller_kind: person`` is 403
#: ``person_not_allowed``), and on a scheduler write it must equal the body's
#: ``caller`` (400 ``caller_mismatch``).
SESSION_HEADER = "X-Gds6-Session"


def session_value(session: str) -> str:
    """What a session's calls carry in :data:`SESSION_HEADER`, and the
    ``caller`` a scheduler write records: ``claunch:<session>``. One function
    for both, so the header and the body's caller cannot drift apart
    (claunch-px83d DECISION, gds6 scheduler-actions.ts parseCommon)."""
    return f"claunch:{str(session or '').strip()}"


def prepare(req: urllib.request.Request, *, session: str = "", environ=None) -> urllib.request.Request:
    """The one place a gds6 request gets its headers (claunch-px83d): the
    machine token (:func:`auth_headers`) and, only when ``session`` names
    one, :data:`SESSION_HEADER`. The session is the caller's word, passed in:
    this never reads ``CLAUNCH_SESSION`` from an environment, because the
    daemon's own environment may carry the session of the shell that started
    it (claunch-2yiij), and a person's card confirmation sent from the daemon
    with that header would be refused as a session's. A header the request
    already has is kept."""
    for key, value in (auth_headers() if environ is None else auth_headers(environ)).items():
        if not req.has_header(key.capitalize()):
            req.add_header(key.capitalize(), value)
    session = str(session or "").strip()
    if session and not req.has_header(SESSION_HEADER.capitalize()):
        req.add_header(SESSION_HEADER.capitalize(), session_value(session))
    return req


Opener = Callable[[urllib.request.Request, float], object]


def _open(req: urllib.request.Request, timeout: float):
    # The planner server may be reached through a TLS-inspection proxy:
    # verify with the OS trust store, unless the user listed the address in
    # tls_skip_verify_hosts (claunch-nuxyf; tls.context_for logs that).
    context, _skipped = tls.context_for(req.full_url)
    return urllib.request.urlopen(req, timeout=timeout,  # noqa: S310 -- http(s) only, checked in _base
                                  context=context)


def _login_message(req: urllib.request.Request, status: int) -> str:
    """The refusal for an answer that sent the call to a login page (3xx).
    Says whether a token was configured at all, since that decides the fix."""
    head = f"gds6 서버가 로그인으로 돌려보냈다: {req.get_method()} {req.full_url} → {status} — "
    if not auth_headers():
        return head + ("토큰이 설정되지 않았다 "
                       "(CLAUNCH_PLANNER_TOKEN 또는 CLAUNCH_PLANNER_TOKEN_FILE을 설정한다)")
    return head + ("설정된 토큰이 relay·서버의 인증을 통과하지 못했다 "
                   "(relay의 bearer_passthrough를 확인한다)")


def _request(req: urllib.request.Request, timeout: float, opener: Opener, *,
             refuse_redirect: bool = False, raw: bool = False, session: str = ""):
    """One GET or POST. urllib follows a redirect by itself. With
    ``refuse_redirect`` (the milestone wrapper's calls only) a 3xx is the
    planner's login page and is refused with the login guidance; every other
    caller keeps the redirect as it always was. With ``raw`` the answer body
    is returned as text (a YAML spec), not parsed as JSON. ``session`` is the
    calling session for :data:`SESSION_HEADER` (:func:`prepare`); ``""`` --
    a person's shell, the daemon's own reads, a person's card -- sends none."""
    prepare(req, session=session)
    try:
        with opener(req, timeout) as res:  # type: ignore[attr-defined]
            final = getattr(res, "geturl", lambda: req.full_url)()
            if refuse_redirect and final != req.full_url:
                raise Refused(_login_message(req, getattr(res, "status", 0)))
            text = res.read().decode("utf-8", "replace")
            if raw:
                return text
    except urllib.error.HTTPError as exc:
        if refuse_redirect and 300 <= exc.code < 400:
            raise Refused(_login_message(req, exc.code), status=exc.code) from None
        body = exc.read().decode("utf-8", "replace") if exc.fp else ""
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if exc.code in (502, 504) and not (isinstance(data, dict) and data.get("error")):
            raise Unreachable(f"HTTP {exc.code}") from None
        msg = data.get("error") if isinstance(data, dict) else body[:200]
        if exc.code == 401:
            # dypt-1: a 401 carrying X-Relay-Auth is the relay's login gate;
            # without it gds6 refused the token. Neither is retried.
            if (exc.headers.get("X-Relay-Auth") if exc.headers is not None else None):
                msg = f"the relay login gate refused the call (X-Relay-Auth), not a token problem: {msg}"
            else:
                msg = (f"gds6 refused the machine token -- check {TOKEN_ENV} / "
                       f"{TOKEN_FILE_ENV} / the daemon's stored planner token "
                       f"(Settings) against GDS6_MACHINE_TOKEN: {msg}")
        raise Refused(f"HTTP {exc.code}: {msg}", status=exc.code,
                      body=data if isinstance(data, dict) else None) from None
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        if _is_timeout(exc):
            raise TimedOut(str(getattr(exc, "reason", exc)) or "timed out") from None
        raise Unreachable(str(getattr(exc, "reason", exc))) from None
    try:
        data = json.loads(text)
    except ValueError:
        raise Refused("the answer is not JSON") from None
    return data if isinstance(data, dict) else {}


def get(server: str, workspace: str, path: str, query: Optional[Dict[str, str]] = None,
        *, timeout: float = TIMEOUT, opener: Opener = _open, session: str = "") -> dict:
    """``GET <server>/w/<workspace><path>`` and the JSON it answers.
    ``session``: the calling session, for :func:`prepare`."""
    if not any(p.match(path) for p in ENDPOINTS):
        raise ValueError(f"not a planner path this panel reads: {path}")
    url = _base(server, workspace) + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    req = urllib.request.Request(url, method="GET", headers={"accept": "application/json"})
    return _request(req, timeout, opener, session=session)


#: The v1 exit codes a contract v2 answer is read as (gds6-worker.mjs EXIT).
EXIT = {"ok": 0, "refused": 1, "unreachable": 2, "decision": 3, "outside": 4,
        "timeout": 5, "open_run": 6, "retry_needed": 7, "usage": 64}


def judge(run: dict) -> Tuple[int, bool]:
    """``(code, final)`` for one run view, first match wins (contract v2
    「판정」): done -> 0 final; failed phase or stopped -> 1 final; reviewing
    with questions -> 3 final (:func:`is_decision`); else 0, still going."""
    if run.get("status") == "done":
        return EXIT["ok"], True
    if run.get("phase") == "failed" or run.get("status") == "stopped":
        return EXIT["refused"], True
    if is_decision(run):
        return EXIT["decision"], True
    return EXIT["ok"], False


def base_line(b: Optional[dict]) -> str:
    """The design base line gds6-worker prints (gds6-szil.24.12): what the
    run measured and is designed on. The scope workflow reads this line."""
    b = b if isinstance(b, dict) else {}

    def v(key: str, missing: str = "없음") -> str:
        val = b.get(key)
        return missing if val in (None, "") else str(val)
    return (f"설계 기준 — 실측 {v('scan_id')} · 브랜치 {v('branch')} · 커밋 {v('commit_sha')}"
            f" · 루트 {v('root')} · 프레임 판 {v('frame_revision', '-')}")


def delivery_screen(server: str, workspace: str, frame: str) -> str:
    """The delivery screen under the server address itself (gds6-worker's
    ``deliveryScreen``): where a person answers a decision."""
    return (f"{_base(server, workspace)}/plane/#/frames/"
            f"{urllib.parse.quote(str(frame), safe='')}?tab=delivery")


def readiness_screen(server: str, workspace: str, milestone: str) -> str:
    """The readiness screen: where a person puts scopes into the milestone."""
    return (f"{_base(server, workspace)}/plane/#/frames/saved?items=rules&milestone="
            f"{urllib.parse.quote(str(milestone), safe='')}")


def delivery_link(public: str, workspace: str, frame: str) -> str:
    """The delivery screen of ``frame`` under the public address ``public``
    (a relay URL such as ``https://relay.example/t/gds6``), or ``""`` when
    no public address is configured -- the page then says so instead of
    handing out the server's own (loopback) address."""
    public = str(public or "").rstrip("/")
    if not public or not frame:
        return ""
    parts = urllib.parse.urlsplit(public)
    if parts.scheme not in ("http", "https") or parts.username or parts.password:
        return ""
    return (f"{public}/w/{urllib.parse.quote(str(workspace), safe='')}/plane/#/frames/"
            f"{urllib.parse.quote(frame, safe='')}?tab=delivery")


def _owned(run: dict, row: dict) -> bool:
    """Whether a run of the frame is this scope's: started from its worker's
    scope worktree (``…/scope-<id>``, milestone-scope-v2's rebase) or on its
    branch. A run someone opened on the same frame by hand is not. Under
    planner contract v3 the run's root is gds6's own clone, so a scope run on
    another host is known by its work branch ``scope/<id>`` (claunch-u5ql1)."""
    root = str(run.get("root") or "").rstrip("/")
    if root and root.rsplit("/", 1)[-1] == f"scope-{row['id']}":
        return True
    if run.get("branch") == f"scope/{row['id']}":
        return True
    return bool(row.get("branch")) and run.get("branch") == row.get("branch")


def is_decision(run: dict) -> bool:
    """gds6-worker's exit 3: a run under review with questions for a person."""
    return run.get("phase") == "reviewing" and int(run.get("questions") or 0) > 0


#: Scope states whose design the panel asks about.
LIVE_STATES = ("active", "decision", "candidate")


def gds6_panel(planner: dict, rows: List[dict], *, public: str = "",
               opener: Opener = _open, timeout: float = TIMEOUT) -> dict:
    """The gds6 planner panel: per live scope, its design run's id, stage,
    phase, question count and whether it waits on a decision, with the
    delivery screen link. One unreachable answer marks the whole panel
    unreachable and stops asking (the server is one); the scope table is
    the caller's and is drawn either way."""
    server, ws = str(planner.get("server") or ""), str(planner.get("workspace") or "")
    out = {"kind": "gds6", "reachable": True, "error": "", "public": bool(public),
           "workspace": ws, "milestone": str(planner.get("milestone") or ""),
           "runs": []}
    try:
        _base(server, ws)
    except ValueError as exc:
        out.update(reachable=False, error=str(exc))
        return out
    for row in rows:
        if row.get("state") not in LIVE_STATES:
            continue
        item = {"scope": row["id"], "frame": row.get("frame") or "", "run": "",
                "stage": "", "phase": "", "status": "", "questions": 0,
                "decision": row.get("state") == "decision", "branch": "",
                "updated_at": "", "error": "",
                "link": delivery_link(public, ws, row.get("frame") or "")}
        try:
            run_id = row.get("design") if row.get("state") != "decision" else ""
            if not run_id and item["frame"]:
                listed = get(server, ws, "/api/delivery", {"frame_id": item["frame"]},
                             timeout=timeout, opener=opener)
                mine = [r for r in listed.get("runs") or [] if isinstance(r, dict) and _owned(r, row)]
                mine.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
                run_id = str(mine[0].get("run_id") or "") if mine else ""
            run_id = run_id or row.get("design") or ""
            if run_id:
                data = get(server, ws, f"/api/delivery/{urllib.parse.quote(run_id, safe='')}",
                           timeout=timeout, opener=opener)
                run = data.get("run") if isinstance(data.get("run"), dict) else {}
                item.update(run=str(run.get("run_id") or run_id),
                            stage=str(run.get("stage") or ""),
                            phase=str(run.get("phase") or ""),
                            status=str(run.get("status") or ""),
                            questions=int(run.get("questions") or 0),
                            branch=str(run.get("branch") or ""),
                            updated_at=str(run.get("updated_at") or ""))
                item["decision"] = item["decision"] or is_decision(run)
        except Unreachable as exc:
            out.update(reachable=False, error=str(exc))
            out["runs"] = []
            return out
        except Refused as exc:
            item["error"] = str(exc)
        out["runs"].append(item)
    return out


# --------------------------------------------------------------------------- #
# the milestone progress summary (claunch-t9sda)
# --------------------------------------------------------------------------- #

#: Seconds one answer of ``GET /api/milestone-progress`` (gds6-8mndu CONTRACT
#: v1) is reused for. The live answer takes 1.1-2.1 s and the Fleet pane
#: redraws every 30 s per open pane, so every redraw asking again would put
#: that wait on each one; a failed answer is kept as long, so an unreachable
#: server is not asked once per redraw either.
PROGRESS_TTL = 30.0
#: Seconds the progress read may take (claunch-9xahu). :data:`TIMEOUT` (3 s)
#: counted gds6 as down while it answered: measured 4.2/4.2/11.7 s on
#: 2026-12-14 (D09 -> https://yusanghyun-d06:8443/t/gds6). The status build
#: runs behind the cached answer, so only a first read with no answer waits
#: this long.
PROGRESS_TIMEOUT = 20.0
PROGRESS_PATH = "/api/milestone-progress"
#: gds6's liveness read. machineGuard sits in front of routing, so a Bearer
#: token answers 200 JSON (right token) or 401 (wrong token) in ~0.1 s, with
#: none of the cold-start delay of PROGRESS_PATH (claunch-ck617). Not in
#: :data:`ENDPOINTS`: only the Fleet preflight reads it, directly.
HEALTH_PATH = "/api/health"

_progress_cache: Dict[Tuple[str, str], Tuple[float, dict]] = {}
_progress_locks: Dict[Tuple[str, str], threading.Lock] = {}
_progress_guard = threading.Lock()


def _progress_lock(key: Tuple[str, str]) -> threading.Lock:
    with _progress_guard:
        return _progress_locks.setdefault(key, threading.Lock())


def progress_reset() -> None:
    """Forget every cached progress answer (tests)."""
    with _progress_guard:
        _progress_cache.clear()


def _progress_fetch(server: str, ws: str, *, opener: Opener, timeout: float) -> dict:
    """One ``GET`` of the summary as ``{state, error, body}``. ``state``:
    ``ok``; ``timeout`` (no answer within ``timeout`` -- slow, not down);
    ``unreachable`` (no answer, a relay 502/504);
    ``auth`` (401: the relay's login gate or gds6 refusing the machine
    token -- not the same thing as no answer); ``refused`` (any other
    error, or an answer that is not the contract's)."""
    try:
        body = get(server, ws, PROGRESS_PATH, timeout=timeout, opener=opener)
    except TokenError as exc:   # a ValueError: before the address check below
        return {"state": "auth", "error": str(exc), "body": None}
    except ValueError as exc:
        return {"state": "refused", "error": str(exc), "body": None}
    except TimedOut as exc:
        return {"state": "timeout", "error": str(exc) or "timed out", "body": None,
                "timeout": timeout}
    except Unreachable as exc:
        return {"state": "unreachable", "error": str(exc) or "응답 없음", "body": None}
    except Refused as exc:
        return {"state": "auth" if exc.status == 401 else "refused", "error": str(exc),
                "body": None}
    if body.get("ok") is not True or not isinstance(body.get("milestones"), list):
        return {"state": "refused", "error": "the answer is not milestone-progress v1",
                "body": None}
    return {"state": "ok", "error": "", "body": body}


def milestone_progress(planner: dict, *, opener: Opener = _open,
                       timeout: float = PROGRESS_TIMEOUT,
                       ttl: float = PROGRESS_TTL, clock: Callable[[], float] = time.monotonic
                       ) -> dict:
    """The progress row of the planner's milestone, read from its server.

    ``{state, error, row, computed_at, stages, board_error, cached}``:
    ``state`` is :func:`_progress_fetch`'s, or ``missing`` when the server
    answered without a row named ``planner.milestone``. One answer per
    (server, workspace) is kept for ``ttl`` seconds and shared by every
    milestone on that server; callers that miss the cache at the same time
    wait on one lock per key, so the server is asked once (s6451 m-aabab0b5)."""
    server, ws = str(planner.get("server") or ""), str(planner.get("workspace") or "")
    name = str(planner.get("milestone") or "")
    key = (server, ws)
    with _progress_lock(key):
        hit = _progress_cache.get(key)
        cached = bool(hit and clock() - hit[0] < ttl)
        if cached:
            got = hit[1]
        else:
            got = _progress_fetch(server, ws, opener=opener, timeout=timeout)
            _progress_cache[key] = (clock(), got)
    out = {"state": got["state"], "error": got["error"], "row": None, "computed_at": "",
           "stages": None, "board_error": None, "cached": cached,
           "timeout": got.get("timeout")}
    body = got.get("body")
    if got["state"] == "ok" and isinstance(body, dict):
        out.update(computed_at=str(body.get("computed_at") or ""), stages=body.get("stages"),
                   board_error=body.get("board_error"))
        row = next((r for r in body["milestones"]
                    if isinstance(r, dict) and r.get("milestone") == name), None)
        if row is None:
            out.update(state="missing", error=f"gds6 의 milestone-progress 에 {name!r} 행이 없다")
        else:
            out["row"] = row
    return out


# --------------------------------------------------------------------------- #
# the milestone clerk's records (claunch-bf53p / gds6-o6zf.4)
# --------------------------------------------------------------------------- #

#: The per-scope consistency-check records (CONTRACT clerk-check-results v2,
#: NOTE layers). Answered from the gds6 DB only.
CLERK_RESULTS_PATH = "/api/clerk/check-results"
#: The clerk session's row and live state: generation, active|stopped, held.
CLERK_SESSION_PATH = "/api/clerk/session"
#: The clerk's queue of this milestone (claunch-rlta1): which frames it will
#: harvest or recheck, and which the server holds as blocked.
CLERK_PENDING_PATH = "/api/clerk/pending"
#: Seconds one clerk answer is reused for. The Fleet pane redraws every 30 s
#: and ``milestone state`` reads the records for the assignment gate, so the
#: same two GETs are not put on every redraw; a failed answer is kept as long
#: (an unreachable server is not asked twice in one window either).
CLERK_TTL = 30.0

_clerk_cache: Dict[Tuple[str, str, str, str], Tuple[float, dict]] = {}
_clerk_locks: Dict[Tuple[str, str, str, str], threading.Lock] = {}
_clerk_guard = threading.Lock()


def _clerk_lock(key: Tuple[str, str, str, str]) -> threading.Lock:
    with _clerk_guard:
        return _clerk_locks.setdefault(key, threading.Lock())


def clerk_reset() -> None:
    """Forget every cached clerk answer (tests)."""
    with _clerk_guard:
        _clerk_cache.clear()


def _clerk_fetch(server: str, ws: str, path: str, milestone: str, *,
                 opener: Opener, timeout: float) -> dict:
    """One clerk ``GET`` as ``{state, error, body}``. ``state`` is ``ok``,
    ``unreachable`` (no answer, a relay 502/504, the timeout -- the server is
    down, not the scope failed), ``auth`` (401: the relay's login gate or gds6
    refusing the machine token), ``refused`` (any other error, or an answer
    that is not the contract's shape) or ``unset`` (no server/milestone to
    ask)."""
    if not server or not ws or not milestone:
        return {"state": "unset", "error": "planner: server · workspace · milestone 가 필요하다",
                "body": None}
    try:
        body = get(server, ws, path, {"milestone": milestone}, timeout=timeout, opener=opener)
    except TokenError as exc:   # a ValueError: before the address check below
        return {"state": "auth", "error": str(exc), "body": None}
    except ValueError as exc:
        return {"state": "refused", "error": str(exc), "body": None}
    except Unreachable as exc:
        return {"state": "unreachable", "error": str(exc) or "응답 없음", "body": None}
    except Refused as exc:
        return {"state": "auth" if exc.status == 401 else "refused", "error": str(exc),
                "body": None}
    if body.get("ok") is not True:
        return {"state": "refused", "error": "the answer is not ok: true", "body": None}
    if path == CLERK_RESULTS_PATH:
        if not isinstance(body.get("scopes"), list) or not isinstance(body.get("milestone"), str):
            return {"state": "refused",
                    "error": "the answer is not clerk-check-results v2", "body": None}
    elif path == CLERK_PENDING_PATH:
        if not all(isinstance(body.get(k, []), list) for k in ("harvest", "recheck", "blocked")):
            return {"state": "refused", "error": "the answer is not a clerk queue", "body": None}
    elif "row" not in body:
        return {"state": "refused", "error": "the answer is not a clerk session", "body": None}
    return {"state": "ok", "error": "", "body": body}


def _clerk_answer(planner: dict, path: str, *, opener: Opener, timeout: float,
                  ttl: float, clock: Callable[[], float]) -> dict:
    server = str(planner.get("server") or "")
    ws = str(planner.get("workspace") or "")
    milestone = str(planner.get("milestone") or "")
    key = (server, ws, milestone, path)
    with _clerk_lock(key):
        hit = _clerk_cache.get(key)
        cached = bool(hit and clock() - hit[0] < ttl)
        if cached:
            got = hit[1]
        else:
            got = _clerk_fetch(server, ws, path, milestone, opener=opener, timeout=timeout)
            _clerk_cache[key] = (clock(), got)
    return {**got, "cached": cached}


def clerk_check_results(planner: dict, *, opener: Opener = _open, timeout: float = TIMEOUT,
                        ttl: float = CLERK_TTL,
                        clock: Callable[[], float] = time.monotonic) -> dict:
    """The clerk's per-scope check records of ``planner.milestone``.

    ``{state, error, body, cached}``; ``state`` as :func:`_clerk_fetch`'s.
    The body is CONTRACT clerk-check-results v2: ``plan_revision`` and, per
    scope, ``frame_id``, ``state`` (pass | open_flags | check_pending),
    ``verdict`` (pass | pass_held | reject | null), the ``plan_revision`` and
    ``design_ref`` the recorded result covers, ``current_design_ref``,
    ``open_flags``, ``open_flags_now``, ``fail_lines``, ``held_lines``,
    ``checked_at`` and ``checked_by``. Staleness is the reader's to judge:
    the server never does."""
    return _clerk_answer(planner, CLERK_RESULTS_PATH, opener=opener, timeout=timeout,
                         ttl=ttl, clock=clock)


def clerk_session(planner: dict, *, opener: Opener = _open, timeout: float = TIMEOUT,
                  ttl: float = CLERK_TTL, clock: Callable[[], float] = time.monotonic) -> dict:
    """The clerk session of ``planner.milestone``: ``{state, error, body,
    cached}`` with the body's ``row`` (layer row: session, generation,
    active|stopped) or ``None`` (no generation yet) and ``live`` (the daemon's
    ``status``/``held``/``paused``, or ``None`` when it could not be read)."""
    return _clerk_answer(planner, CLERK_SESSION_PATH, opener=opener, timeout=timeout,
                         ttl=ttl, clock=clock)


def clerk_pending(planner: dict, *, opener: Opener = _open, timeout: float = TIMEOUT,
                  ttl: float = CLERK_TTL, clock: Callable[[], float] = time.monotonic) -> dict:
    """The clerk's queue of ``planner.milestone``: ``{state, error, body,
    cached}`` with the body's ``harvest`` and ``recheck`` (frame ids, read
    2026-12-09 off shelter-zero M1 as plain strings) and ``blocked``
    (``{frame_id, error}``)."""
    return _clerk_answer(planner, CLERK_PENDING_PATH, opener=opener, timeout=timeout,
                         ttl=ttl, clock=clock)


def server_public(server: str) -> str:
    """``server`` itself as the public address, or ``""`` (claunch-9xahu,
    the user's decision ①): an https address with no credentials whose host
    is neither loopback nor private (``localhost``, ``127.0.0.1``,
    ``10.x``, ``192.168.x``, link-local) is one a person's browser can open,
    so it serves the links when ``daemon.fleet_planner_public`` names
    nothing for it. The table, when it does, wins (the caller asks it first)."""
    server = str(server or "").strip().rstrip("/")
    try:
        parts = urllib.parse.urlsplit(server)
        host = parts.hostname or ""
        username, password = parts.username, parts.password
    except ValueError:
        return ""
    if parts.scheme != "https" or not host or username or password:
        return ""
    if host == "localhost" or host.endswith(".localhost"):
        return ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return server
    if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified:
        return ""
    return server


def public_path(public: str, path: str) -> str:
    """A screen path gds6 names relative to its server root (``/w/<ws>/...``,
    CONTRACT v1 ``blocker.path``) under the public address, or ``""`` when no
    public address is configured or the path is not one of gds6's."""
    public = str(public or "").rstrip("/")
    path = str(path or "")
    if not public or not path.startswith("/w/"):
        return ""
    parts = urllib.parse.urlsplit(public)
    if parts.scheme not in ("http", "https") or parts.username or parts.password:
        return ""
    return public + path


def _address_ok(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
        return (parts.scheme in ("http", "https") and bool(parts.hostname)
                and not parts.username and not parts.password)
    except ValueError:
        return False


def _address_name(url: str) -> str:
    try:
        return urllib.parse.urlsplit(url).hostname or url
    except ValueError:
        return url


def addresses_of(value) -> List[dict]:
    """The ``[{name, url}, ...]`` of one ``daemon.fleet_planner_public``
    entry (claunch-qssy1): a string is one address (the form every older
    file has), a list holds several -- each ``{name, url}`` or a bare url
    string -- in the order a person picks from. An address with credentials
    or a scheme other than http(s) is left out, as is a repeated url; a
    missing name is the url's host."""
    raw = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    out: List[dict] = []
    seen = set()
    for item in raw:
        if isinstance(item, str):
            url, name = item, ""
        elif isinstance(item, dict):
            url, name = str(item.get("url") or ""), str(item.get("name") or "")
        else:
            continue
        url = url.strip().rstrip("/")
        if not url or url in seen or not _address_ok(url):
            continue
        seen.add(url)
        out.append({"name": name.strip()[:80] or _address_name(url), "url": url})
    return out


def _relay_base(url: str) -> str:
    """A relay's ``ws``/``wss`` address as the ``http``/``https`` root its
    ``/t/<target>`` pages are served under, or ``""``. Only scheme, host and
    port are kept: no credentials, path or query of the row reach a link."""
    try:
        parts = urllib.parse.urlsplit(str(url or "").strip())
        host, port = parts.hostname, parts.port
    except ValueError:
        return ""
    scheme = {"wss": "https", "ws": "http", "https": "https", "http": "http"}.get(parts.scheme)
    if not scheme or not host or parts.username or parts.password:
        return ""
    netloc = f"[{host}]" if ":" in host else host
    if port == {"https": 443, "http": 80}[scheme]:
        port = None
    return f"{scheme}://{netloc}" + (f":{port}" if port else "")


def relay_addresses(server: str, relays) -> List[dict]:
    """The planner screen of ``server`` at every relay of ``relays``
    (``daemon.relays`` rows, claunch-qssy1.4): when ``server`` is some relay's
    ``<root>/t/<target>``, each relay's ``<root>/t/<target>`` as ``{name, url}``
    in the rows' order, named by its host; else ``[]``. Only a row's ``url``
    is read -- its token never reaches an address."""
    try:
        parts = urllib.parse.urlsplit(str(server or "").strip().rstrip("/"))
    except ValueError:
        return []
    if parts.username or parts.password or parts.query or parts.fragment:
        return []
    own = _relay_base(f"{parts.scheme}://{parts.netloc}") if parts.scheme in ("http", "https") else ""
    path = parts.path
    if not path.startswith("/t/") or len(path) <= 3:
        return []
    roots = [_relay_base(r.get("url")) for r in relays or [] if isinstance(r, dict)]
    roots = [r for r in roots if r]
    if not own or own not in roots:
        return []
    return addresses_of([{"name": _address_name(r), "url": r + path} for r in roots])


def _live_relays(cfg: dict) -> list:
    """The relay rows of the ``daemon`` block ``cfg``: ``relays`` when it is a
    list, else the single legacy ``relay`` block (as ``store.relays_config``
    reads them)."""
    rows = cfg.get("relays")
    if isinstance(rows, list):
        return [r for r in rows if isinstance(r, dict)]
    block = cfg.get("relay")
    return [block] if isinstance(block, dict) and block else []


def public_addresses(server: str, table=None, relays=None) -> List[dict]:
    """Every public address a person may open planner ``server`` at, in
    order: the ``daemon.fleet_planner_public`` entry for it when there is one
    (string or list, :func:`addresses_of`), else the server itself when it is
    public (:func:`server_public`); then the same screen at every configured
    relay when the server is a relay page (:func:`relay_addresses`), with a
    url already listed left out. ``table`` and ``relays`` default to the live
    settings."""
    if table is None or relays is None:
        from . import store
        cfg = store.daemon_config()
        if table is None:
            table = cfg.get("fleet_planner_public") or {}
        if relays is None:
            relays = _live_relays(cfg)
    server = str(server or "").strip()
    got: List[dict] = []
    if isinstance(table, dict) and server:
        named = table.get(server)
        if named in (None, "", []):
            named = table.get(server.rstrip("/"))
        got = addresses_of(named)
    if not got:
        own = server_public(server)
        got = [{"name": _address_name(own), "url": own}] if own else []
    seen = {a["url"] for a in got}
    for a in relay_addresses(server, relays):
        if a["url"] not in seen:
            seen.add(a["url"])
            got.append(a)
    return got


def public_for(server: str, table=None) -> str:
    """The first of :func:`public_addresses`, or ``""``: the address every
    single-link view (fleet frame links, delivery links) uses."""
    got = public_addresses(server, table)
    return got[0]["url"] if got else ""


def plane_link(public: str, workspace: str, route: str) -> str:
    """``route`` (a hash route such as ``#/frames/f1?tab=delivery``, checked
    by the caller) of the planner screen of ``workspace`` under ``public``:
    ``<public>/w/<workspace>/plane/<route>``, or ``""`` without a usable
    public address."""
    if not workspace or not str(route or "").startswith("#/"):
        return ""
    return public_path(public, f"/w/{urllib.parse.quote(str(workspace), safe='')}/plane/{route}")


#: gds6's milestone placement read with each scope's prerequisites
#: (gds6-0qw1.26 CONTRACT ``?preds=1``, claunch-5lcol): per scope ``preds``
#: ``[{frame, milestone, kind: manual|computed}]`` and ``order_broken`` (the
#: server ranks the milestones; claunch keeps no order of its own), and
#: ``ledger_error`` when the computed prerequisites could not be read.
PREDS_QUERY = {"preds": "1"}
#: It lists every frame of the workspace (shelter-zero: 577).
PREDS_TIMEOUT = 30.0


def milestone_preds(planner: dict, *, opener: Opener = _open, timeout: float = PREDS_TIMEOUT,
                    ttl: float = CLERK_TTL,
                    clock: Callable[[], float] = time.monotonic) -> dict:
    """``GET /api/milestones?preds=1`` once for the whole workspace:
    ``{state, error, body, cached}``, ``state`` as :func:`_clerk_fetch`'s
    (``ok`` / ``unreachable`` / ``auth`` / ``refused`` / ``unset``). One
    answer serves every scope of every milestone, so a state pass makes one
    call however many scopes it reads (claunch-44l5z)."""
    server = str(planner.get("server") or "")
    ws = str(planner.get("workspace") or "")
    key = (server, ws, "", "/api/milestones?preds=1")
    with _clerk_lock(key):
        hit = _clerk_cache.get(key)
        cached = bool(hit and clock() - hit[0] < ttl)
        if cached:
            got = hit[1]
        else:
            got = _preds_fetch(server, ws, opener=opener, timeout=timeout)
            _clerk_cache[key] = (clock(), got)
    return {**got, "cached": cached}


def _preds_fetch(server: str, ws: str, *, opener: Opener, timeout: float) -> dict:
    if not server or not ws:
        return {"state": "unset", "error": "planner: server · workspace 가 필요하다", "body": None}
    try:
        body = get(server, ws, "/api/milestones", PREDS_QUERY, timeout=timeout, opener=opener)
    except TokenError as exc:
        return {"state": "auth", "error": str(exc), "body": None}
    except ValueError as exc:
        return {"state": "refused", "error": str(exc), "body": None}
    except Unreachable as exc:
        return {"state": "unreachable", "error": str(exc) or "응답 없음", "body": None}
    except Refused as exc:
        return {"state": "auth" if exc.status == 401 else "refused", "error": str(exc),
                "body": None}
    if not isinstance(body, dict) or not isinstance(body.get("milestones"), list):
        return {"state": "refused", "error": "the answer has no milestone list", "body": None}
    return {"state": "ok", "error": "", "body": body}
