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

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Dict, List, Optional, Tuple

#: The only paths a request may name (under ``/w/<workspace>``), all GET.
ENDPOINTS = (re.compile(r"^/api/delivery/[^/?#]+$"), re.compile(r"^/api/delivery$"))
#: Seconds one GET may take before the server counts as unreachable.
TIMEOUT = 3.0
#: Planner kinds this panel can read.
KINDS = ("gds6",)


class Unreachable(Exception):
    """The planner server did not answer (refused, timed out, a relay's
    502/504 with no planner body)."""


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
#: claunch-u5ql1): ``Authorization: Bearer <token>``. The value comes from the
#: environment of the calling session -- the spec and the epic never carry it,
#: and a server URL with credentials stays refused (:func:`_base`).
TOKEN_ENV = "CLAUNCH_PLANNER_TOKEN"
#: Or a file holding the token, its contents trimmed (a host keeps it out of
#: the shell's environment). :data:`TOKEN_ENV` wins when both are set. The
#: names and rules are gds6-dypt CONTRACT dypt-1 (comment 10687).
TOKEN_FILE_ENV = "CLAUNCH_PLANNER_TOKEN_FILE"


class TokenError(ValueError):
    """:data:`TOKEN_FILE_ENV` names a file that cannot be read or is empty --
    a setup error, never sent as an anonymous call."""


def auth_headers(environ=None) -> Dict[str, str]:
    """``{"authorization": "Bearer <token>"}`` from :data:`TOKEN_ENV` or the
    trimmed contents of :data:`TOKEN_FILE_ENV`, else ``{}`` (a same-host call
    needs no token -- gds6 lets loopback through without one)."""
    env = os.environ if environ is None else environ
    token = str(env.get(TOKEN_ENV) or "").strip()
    path = str(env.get(TOKEN_FILE_ENV) or "").strip()
    if not token and path:
        try:
            with open(path, encoding="utf-8") as fh:
                token = fh.read().strip()
        except OSError as exc:
            raise TokenError(f"{TOKEN_FILE_ENV}={path}: {exc.strerror or exc}") from None
        if not token:
            raise TokenError(f"{TOKEN_FILE_ENV}={path}: the file is empty")
    if any(c.isspace() for c in token):
        # dypt-1 clarification: trimmed, a token holds no whitespace or line
        # break (gds6-worker exits 64, the gds6 server refuses to start).
        raise TokenError("the planner token holds whitespace or spans more than one line")
    return {"authorization": f"Bearer {token}"} if token else {}


Opener = Callable[[urllib.request.Request, float], object]


def _open(req: urllib.request.Request, timeout: float):
    return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 -- http(s) only, checked in _base


def _request(req: urllib.request.Request, timeout: float, opener: Opener) -> dict:
    for key, value in auth_headers().items():
        if not req.has_header(key.capitalize()):
            req.add_header(key.capitalize(), value)
    try:
        with opener(req, timeout) as res:  # type: ignore[attr-defined]
            text = res.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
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
                       f"{TOKEN_FILE_ENV} against GDS6_MACHINE_TOKEN: {msg}")
        raise Refused(f"HTTP {exc.code}: {msg}", status=exc.code,
                      body=data if isinstance(data, dict) else None) from None
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise Unreachable(str(getattr(exc, "reason", exc))) from None
    try:
        data = json.loads(text)
    except ValueError:
        raise Refused("the answer is not JSON") from None
    return data if isinstance(data, dict) else {}


def get(server: str, workspace: str, path: str, query: Optional[Dict[str, str]] = None,
        *, timeout: float = TIMEOUT, opener: Opener = _open) -> dict:
    """``GET <server>/w/<workspace><path>`` and the JSON it answers."""
    if not any(p.match(path) for p in ENDPOINTS):
        raise ValueError(f"not a planner path this panel reads: {path}")
    url = _base(server, workspace) + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    req = urllib.request.Request(url, method="GET", headers={"accept": "application/json"})
    return _request(req, timeout, opener)


#: The v1 exit codes a contract v2 answer is read as (gds6-worker.mjs EXIT).
EXIT = {"ok": 0, "refused": 1, "unreachable": 2, "decision": 3, "outside": 4,
        "timeout": 5, "open_run": 6, "usage": 64}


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
