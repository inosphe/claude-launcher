"""``claunch milestone gds6 ...`` -- the scope workflow's planner calls over HTTP.

Planner contract v2 (gds6 ``notes/planner-contract-v2.md``, gds6-szil.24.13;
claunch side claunch-n73rk): the milestone scope workflow calls the gds6
delivery plane's HTTP endpoints directly instead of running the
``gds6-worker`` command named by ``planner.command``. The connection is the
epic's recorded planner block (``server``, ``workspace``, ``milestone``), so
nothing has to be installed on the worker's PATH and the spec carries no
machine-specific path.

The six operations and their exit codes are gds6-worker's (the reference
client, ``issue-gen/bin/gds6-worker.mjs`` @ 5306d94a), so the workflow's rules
for each code carry over unchanged: 0 ok, 1 refused, 2 unreachable, 3 decision
wait, 4 frame outside the milestone, 5 wait timed out, 6 an open old run on
another base, 7 retry needed (the design's last run turn failed; ``retry
--run`` sets it up again), 64 usage. ``retry`` is the one write besides design
and scan: it sends ``POST .../retry`` only when the run's phase is ``failed``. The printed lines are gds6-worker's too -- the workflow reads
the 「설계 기준 — …」 line.

One behaviour differs from gds6-worker on purpose: a design ``409`` without
``open_run`` means the planner has no measurement for that branch and root
(contract v2 「design」: "먼저 scan 을 부른다"), so ``design`` calls ``scan``
once and asks again instead of stopping on a refusal.

The decision verbs (``decision answer`` answers a gds6 card, ``decision new``
opens a card the scheduler raised; claunch-by2wu.1) are the two calls in
:data:`CONTRACT` that write a decision. Every call is in :data:`CONTRACT` and
nothing else. The write-capable client lives here and not in :mod:`planner_http`,
which the Fleet panel reads through and which stays GET-only
(tests/test_fleet_status.py test_the_client_has_no_way_to_write).
"""
from __future__ import annotations

import hashlib
import contextlib
import datetime
import ipaddress
import json
import os
import re
import time
import urllib.parse
import urllib.request
from typing import Callable, Dict, Optional

from . import commit_ref, planner_http, request_context
from .planner_http import EXIT, Refused, Unreachable

#: Seconds between two run reads while waiting (gds6-worker: 5000 ms).
POLL = 5.0
#: Default wait before exit 5 (gds6-worker: 1800 s).
WAIT_TIMEOUT = 1800
#: Seconds one HTTP call may take; design and scan can take longer than a read.
CALL_TIMEOUT = 60.0

Out = Callable[[str], object]


#: Planner contract v2 (gds6 notes/planner-contract-v2.md): every method and
#: path the scope workflow may call under ``/w/<workspace>``. Nothing else.
CONTRACT = (
    ("POST", re.compile(r"^/api/scan$")),
    ("GET", re.compile(r"^/api/milestones/[^/?#]+$")),
    ("POST", re.compile(r"^/api/delivery$")),
    ("GET", re.compile(r"^/api/delivery$")),
    ("GET", re.compile(r"^/api/delivery/[^/?#]+$")),
    ("GET", re.compile(r"^/api/delivery/[^/?#]+/packet$")),
    ("POST", re.compile(r"^/api/delivery/[^/?#]+/retry$")),
    ("POST", re.compile(r"^/api/delivery/[^/?#]+/reject$")),
    ("GET", re.compile(r"^/api/milestone-spec/[^/?#]+$")),
    ("POST", re.compile(r"^/api/plane/decisions/external$")),
    ("POST", re.compile(r"^/api/plane/decisions/[^/?#]+/resolve$")),
    ("GET", re.compile(r"^/api/plane/ui-designs$")),
    ("GET", re.compile(r"^/api/resource-needs/unsecured$")),
    # resources --ensure (claunch-0136j): the automatic measurement, measured
    # only when not current, and its status. POST /api/catalog (a person's
    # re-read, and the forced reimport button) stays outside.
    ("POST", re.compile(r"^/api/catalog/ensure$")),
    ("GET", re.compile(r"^/api/catalog/status$")),
)

#: Exit code of ``spec`` when gds6 answers 409 (the milestone cannot be
#: exported as asked, e.g. a predecessor is not included). Not one of
#: gds6-worker's codes: 1 stays "refused" for every other refusal.
EXIT_SPEC_CONFLICT = 8

#: Exit code of ``decision answer`` and ``decision new`` when gds6 answers 409
#: (the card's revision moved, or it is answered already; an open card with the
#: same question exists). Nothing is written. 1 stays "refused" for the rest.
EXIT_DECISION_CONFLICT = 10

#: Exit code of ``resources --ensure`` when gds6 answered 5xx with an error of
#: its own (claunch-0136j): gds6 is there and failed, which is neither a 4xx
#: refusal (1) nor no answer (2). Not one of the milestone commands' other
#: codes: 8 spec conflict, 9 refused by the permissions table, 10 decision
#: conflict, 11 design held by a prerequisite mismatch (milestone.EXIT_PREREQ_MISMATCH).
EXIT_SERVER_ERROR = 12

#: Most options a gds6 decision card takes (gds6 plane gaps.ts MAX_OPTIONS).
MAX_DECISION_OPTIONS = 4

#: The source gds6 files a scheduler-raised decision under (gds6
#: external-decisions.ts EXTERNAL_SOURCES).
SCHEDULER_SOURCE = "스케줄러"


def call(server: str, workspace: str, method: str, path: str, body: Optional[dict] = None,
         query: Optional[Dict[str, str]] = None, *, timeout: float = CALL_TIMEOUT,
         opener: planner_http.Opener = planner_http._open, raw: bool = False,
         session: str = ""):
    """One planner contract v2 call: ``<method> <server>/w/<workspace><path>``
    with a JSON body for POST. A method and path outside :data:`CONTRACT`
    is refused before anything is sent. ``raw`` returns the body as text.
    ``session`` is the calling session (:func:`planner_http.prepare`)."""
    if not any(m == method and p.match(path) for m, p in CONTRACT):
        raise ValueError(f"not a planner contract v2 call: {method} {path}")
    url = planner_http._base(server, workspace) + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"accept": "application/json"}
    if data is not None:
        headers["content-type"] = "application/json"
    req = urllib.request.Request(url, method=method, data=data, headers=headers)
    return planner_http._request(req, timeout, opener, refuse_redirect=True, raw=raw,
                                 session=session)


def _listed(items, key: str) -> str:
    """``n (id, id)`` for a gds6 list of objects, ``0`` when it is empty."""
    rows = [str(x.get(key, "")) for x in items or [] if isinstance(x, dict)]
    return f"{len(rows)} ({', '.join(rows)})" if rows else "0"


def _pending_lines(data: dict) -> list:
    """The summary lines for the export envelope's ``pending_decisions`` and
    ``pending_decisions_error`` (claunch-by2wu). gds6 sends both keys in the
    same envelope; an error is printed even when the list is empty, so an
    unreadable plane is never read as "no pending decisions". An envelope with
    neither key comes from an older gds6 and is printed as absent."""
    if "pending_decisions" not in data and "pending_decisions_error" not in data:
        return ["pending_decisions: (absent from the answer)"]
    lines = []
    if "pending_decisions" in data:
        lines.append("pending_decisions: "
                     + json.dumps(data["pending_decisions"], ensure_ascii=False))
    if data.get("pending_decisions_error"):
        lines.append(f"pending_decisions_error: {data['pending_decisions_error']}")
    return lines


def export(conn: dict, milestone: str, out: Out, err: Out, *, dest: str = "",
           server: str = "", frames: str = "", drop_unincluded: bool = False,
           opener=planner_http._open) -> int:
    """``GET /api/milestone-spec/<milestone>`` -- exports the milestone's spec
    yaml. gds6 also reopens ended scopes of the milestone (gds6-5ogt) and
    records the export; the server does both, and this op prints that effect.
    A 200 writes the yaml to ``dest`` (or prints it); a 409 prints gds6's
    error and returns :data:`EXIT_SPEC_CONFLICT`. Any other refusal (the 302
    login answer included) is raised for :func:`run` to map. The pending
    decisions come in the same envelope and are printed in the summary."""
    path = "/api/milestone-spec/" + urllib.parse.quote(milestone, safe="")
    query = {"format": "json"}
    if server:
        query["server"] = server
    if frames:
        query["frames"] = frames
    if drop_unincluded:
        query["drop_unincluded"] = "1"
    try:
        data = call(conn["server"], conn["workspace"], "GET", path, None,
                    query=query, timeout=CALL_TIMEOUT, opener=opener,
                    session=conn.get("session") or "")
    except planner_http.Refused as exc:
        if exc.status != 409:
            raise
        reason = (exc.body or {}).get("error") or str(exc)
        err(f"gds6 서버가 명세를 거절했다({milestone}): {reason}")
        return EXIT_SPEC_CONFLICT
    text = data.get("yaml")
    if not isinstance(text, str):
        raise planner_http.Refused("the export answer carries no yaml")
    # The bytes written and the bytes hashed are the same UTF-8 encoding of the
    # yaml string: gds6 sends no newline the client must add or strip.
    raw = text.encode("utf-8")
    spec_server = ((data.get("spec") or {}).get("planner") or {}).get("server", "")
    summary = [
        f"file: {data.get('file', '')}",
        f"server: {spec_server}",
        f"sha256: {hashlib.sha256(raw).hexdigest()}",
        f"bytes: {len(raw)}",
        f"adopted: {_listed(data.get('adopted'), 'frame_id')}",
        f"dropped: {_listed(data.get('dropped'), 'frame_id')}",
        f"excluded: {_listed(data.get('excluded'), 'frame_id')}",
        f"warnings: {'; '.join(data.get('warnings') or []) or '0'}",
    ] + _pending_lines(data)
    if dest:
        with open(dest, "wb") as fh:
            fh.write(raw)
        out(f"명세 {milestone} 를 {dest} 에 썼다")
        for line in summary:
            out(line)
    else:
        out(text.rstrip("\n"))
        for line in summary:
            err(line)
    return EXIT["ok"]



class Usage(Exception):
    """A call that cannot be made as given (exit 64)."""


def connection(planner: dict, session: str = "") -> dict:
    """``{server, workspace, milestone, session}`` from the epic's planner
    block, or :class:`Usage` when the block cannot reach a gds6 server.
    ``session`` is the session the calls are made for -- the CLI passes its
    caller's (:func:`request_context.session`), ``""`` in a person's shell --
    and every call through this connection carries it in
    :data:`planner_http.SESSION_HEADER` (claunch-px83d)."""
    kind = str(planner.get("kind") or "")
    if kind and kind not in planner_http.KINDS:
        raise Usage(f"planner.kind is {kind!r}; this client speaks {', '.join(planner_http.KINDS)}")
    server = str(planner.get("server") or "").rstrip("/")
    workspace = str(planner.get("workspace") or "")
    try:
        planner_http._base(server, workspace)
    except ValueError as exc:
        raise Usage(str(exc)) from None
    return {"server": server, "workspace": workspace,
            "milestone": str(planner.get("milestone") or ""),
            "session": str(session or "").strip()}


def _call(conn: dict, method: str, path: str, body: Optional[dict] = None, *,
          opener, timeout: float) -> dict:
    return call(conn["server"], conn["workspace"], method, path, body,
                timeout=timeout, opener=opener, session=conn.get("session") or "")


def _run_path(run: str) -> str:
    return f"/api/delivery/{urllib.parse.quote(run, safe='')}"


def _run_line(run: dict) -> str:
    q = int(run.get("questions") or 0)
    return (f"실행 {run.get('run_id')} · 프레임 {run.get('frame_id')} · {run.get('stage')} 단계"
            f" · {run.get('phase')}" + (f" · 질문 {q}개" if q else "")
            + (f" · 브랜치 {run['branch']}" if run.get("branch") else ""))


def _failed_turn(run: dict, code: int) -> bool:
    """A run whose last turn failed: the judgment says refused and the phase
    is ``failed``. ``done`` wins in :func:`planner_http.judge`, so a done run
    is never this."""
    return code == EXIT["refused"] and run.get("phase") == "failed"


def _retry_line(run: dict) -> str:
    return f"claunch milestone gds6 retry --run {run.get('run_id')}"


#: gds6-0qw1.53: a job the retirement sweep folds to ``abandoned`` keeps its
#: exhausted reason in ``job.error`` after this marker.
LAST_REJECTION_MARK = " — 마지막 거절: "
#: How ``job.error`` starts when a session's retirement wrote over the reason.
SESSION_ENDED = "세션이 끝났다"
UNREADABLE_REASON = "사유를 읽을 수 없음"
OVERWRITTEN_NOTE = "(세션 종료로 덮인 값일 수 있음 — 시도별 사유는 아직 API에 없다)"


def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _error_reason(error: str) -> tuple:
    """(reason, maybe overwritten) from a ``job.error``-shaped string."""
    if LAST_REJECTION_MARK in error:
        return error.split(LAST_REJECTION_MARK, 1)[1].strip(), False
    return error, error.startswith(SESSION_ENDED)


def _failure_reason(job: dict, last_round: dict) -> tuple:
    """The failed turn's reason, first found wins (claunch-7pbgz):
    ``job.last_rejection`` (gds6-0qw1.52) → the reason after
    :data:`LAST_REJECTION_MARK` in ``job.error`` (gds6-0qw1.53) →
    ``job.error`` → the last ``failures[]`` entry of the last round (kept
    after a retry nulls ``job.error``, gds6-0qw1.52) → unreadable. Returns
    (reason, maybe overwritten); nothing is invented."""
    lr = _dict(job.get("last_rejection"))
    if lr.get("reason"):
        rule = f" (규칙 {lr['rule']})" if lr.get("rule") else ""
        return f"{lr['reason']}{rule}", False
    if job.get("error"):
        return _error_reason(str(job["error"]))
    failures = [f for f in last_round.get("failures") or [] if isinstance(f, dict)]
    if failures and failures[-1].get("error"):
        reason, overwritten = _error_reason(str(failures[-1]["error"]))
        return f"{reason} (retry 전 실패 job {failures[-1].get('job_id')})", overwritten
    return UNREADABLE_REASON, False


def _failed_turn_line(run: dict) -> str:
    """One line on the failed turn of an exit-7 run: its stage and round
    (the last of ``run.rounds``), the job's kind, status and attempts, and
    the reason. A field the answer lacks is left out, never invented."""
    job = _dict(run.get("job"))
    rounds = [r for r in run.get("rounds") or [] if isinstance(r, dict)]
    last = rounds[-1] if rounds else {}
    where = str(last.get("stage") or run.get("stage") or "?")
    if last.get("round") is not None:
        where += f" round {last['round']}"
    parts = [where]
    if job:
        parts.append(f"job {job.get('kind') or '?'} {job.get('status') or '?'}")
        if job.get("attempts") is not None:
            parts.append(f"시도 {job['attempts']}")
    reason, overwritten = _failure_reason(job, last)
    parts.append(f"사유: {reason}")
    return "실패 회차 — " + " · ".join(parts) + (f" {OVERWRITTEN_NOTE}" if overwritten else "")


def _decision_lines(run: dict) -> list:
    """The decision bodies of a reviewing run, read from ``run.proposal``
    (gds6 RunView: the body sits there, not at the top level). Only the
    decisions the run still waits on are printed, when the run names them in
    ``blocking``; a blocking id that the proposal has no body for prints as
    one line, never dropped (gds6 ``impl.`` gate ids). A proposal without a
    ``decisions`` key (the wiring shape) prints no decision lines. Each
    uncovered item is ``{rule_id, reason}``. A missing field prints as missing,
    never invented."""
    proposal = run.get("proposal") if isinstance(run.get("proposal"), dict) else {}
    lines = []
    if "decisions" in proposal:
        decisions = [d for d in proposal.get("decisions") or [] if isinstance(d, dict)]
        blocking = run.get("blocking")
        if isinstance(blocking, list):
            keys = {d.get("key") for d in decisions}
            decisions = [d for d in decisions if d.get("key") in blocking]
            for gate_id in blocking:
                if gate_id not in keys:
                    what = ("계약 게이트가 기다리는 구현 결정" if str(gate_id).startswith("impl.")
                            else "본문 없음 (proposal.decisions 에 없다)")
                    lines.append(f"결정 {gate_id} · {what}")
        for d in decisions:
            lines.append(f"결정 {d.get('key')} — {d.get('question')}")
            for o in d.get("options") or []:
                if isinstance(o, dict):
                    lines.append(f"  선택지 {o.get('id')} · {o.get('label')} — {o.get('consequence')}")
            rec = d.get("recommended")
            if rec:
                why = f" — {d['rationale']}" if d.get("rationale") else ""
                lines.append(f"  권장 {rec}{why}")
    for u in proposal.get("uncovered") or []:
        if isinstance(u, dict):
            lines.append(f"미정 — {u.get('rule_id')} · {u.get('reason')}")
        else:
            lines.append(f"미정 — {u}")
    return lines


def _verdict_lines(conn: dict, run: dict, code: int) -> list:
    screen = planner_http.delivery_screen(conn["server"], conn["workspace"],
                                          str(run.get("frame_id") or ""))
    if code == EXIT["retry_needed"]:
        return [f"재시도 필요 — 설계 진행 화면: {screen}", _failed_turn_line(run)]
    if code == EXIT["ok"]:
        return [f"끝 — 패킷: claunch milestone gds6 packet --run {run.get('run_id')}"]
    if code == EXIT["refused"]:
        job = run.get("job") if isinstance(run.get("job"), dict) else {}
        err = f": {job['error']}" if job.get("error") else ""
        return [f"멈췄다{err} — {screen}"]
    return [f"결정 대기 — 사람이 답할 질문 {int(run.get('questions') or 0)}개. "
            f"설계 진행 화면: {screen}"]


def where(root: str = "", remote: str = "", sha: str = "") -> dict:
    """The part of a scan or design body that says which tree to read.

    Planner contract v3 (gds6-cvgj CONTRACT comment 10670, claunch-u5ql1): a
    worker on another host sends ``{remote, sha}`` -- a remote name configured
    in gds6's code-root clone and the full SHA it pushed there -- and gds6
    fetches that branch and scans the commit; the answer's ``root`` is gds6's
    own path, never resolved here. v2's ``{root}`` (a path on gds6's disk)
    stays for a worker on gds6's machine. Both at once is refused before
    anything is sent, as the server would (400)."""
    if remote or sha:
        if root:
            raise Usage("--root and --sha are two request shapes; give one "
                        "(v3: --remote and --sha, v2: --root)")
        if not (remote and sha):
            raise Usage("v3 needs both --remote and --sha")
        if not commit_ref.FULL_SHA.match(sha):
            raise Usage(f"--sha must be a full 40-hex lowercase SHA, got {sha!r}")
        return {"remote": remote, "sha": sha}
    if not root:
        raise Usage("needs --root (v2) or --remote and --sha (v3)")
    return {"root": root}


def scan(conn: dict, root, branch: str, out: Out, *, opener=planner_http._open,
         timeout: float = CALL_TIMEOUT) -> int:
    """``root`` is a path (v2) or a :func:`where` dict (v2 or v3)."""
    tree = root if isinstance(root, dict) else {"root": root}
    try:
        r = _call(conn, "POST", "/api/scan", {**tree, "branch": branch},
                  opener=opener, timeout=timeout)
    except Refused as exc:
        body = exc.body or {}
        if exc.status == 409 and body.get("remote_sha"):
            out(f"원격 끝 불일치 — {tree.get('remote')}/{branch} 는 {body['remote_sha']}, "
                f"요청은 {tree.get('sha')}: push 한 뒤 다시 부른다")
        if exc.status == 503 and "sha" in tree:
            # v3: gds6 could not fetch from the git host -- retryable, and
            # not a refusal of this scope (exit 2, like an unreachable gds6).
            raise Unreachable(f"gds6 could not fetch {tree.get('remote')}/{branch}: "
                              f"{body.get('error') or exc}") from None
        raise
    out(f"실측 {r.get('scan_id')} · 브랜치 {r.get('branch') or '-'} · "
        f"커밋 {r.get('commit_sha') or '-'} · 루트 {r.get('root')}"
        + (f" · 원격 {r['remote_ref']}" if r.get("remote_ref") else ""))
    return EXIT["ok"]


def design(conn: dict, frame: str, branch: str, root, out: Out, *, stage: str = "wiring",
           opener=planner_http._open, timeout: float = CALL_TIMEOUT,
           ran: Optional[dict] = None) -> int:
    """``root`` is a path (v2) or a :func:`where` dict (v2 or v3). ``ran``,
    when given, receives ``run``: the id of the run this call started or
    took up (not an open run of another base it was refused for)."""
    tree = root if isinstance(root, dict) else {"root": root}
    if not conn["milestone"]:
        raise Usage("planner.milestone is empty -- only milestone scopes are designed")
    m = _call(conn, "GET", f"/api/milestones/{urllib.parse.quote(conn['milestone'], safe='')}",
              opener=opener, timeout=timeout)
    scopes = [s for s in m.get("scopes") or [] if isinstance(s, dict)]
    if not any(s.get("frame_id") == frame for s in scopes):
        have = (f"범위 {len(scopes)}개: " + ", ".join(str(s.get("frame_id")) for s in scopes[:5])
                + (" …" if len(scopes) > 5 else "")) if scopes else "든 범위(저장된 작업 범위)가 없다"
        out(f"프레임 {frame} 는 마일스톤 {conn['milestone']} 의 범위가 아니다({have}) — "
            f"설계하지 않는다. 준비 상태 화면: "
            + planner_http.readiness_screen(conn["server"], conn["workspace"], conn["milestone"]))
        return EXIT["outside"]
    body = {"frame_id": frame, "stage": stage, "branch": branch, **tree,
            "source": "queue", "policy": "auto_until_question", "reuse": "same_base"}
    scanned = False
    while True:
        try:
            r = _call(conn, "POST", "/api/delivery", body, opener=opener, timeout=timeout)
            break
        except Refused as exc:
            if exc.status != 409:
                raise
            o = (exc.body or {}).get("open_run")
            if isinstance(o, dict):
                err = (exc.body or {}).get("error") or f"프레임 {frame} 에 기준이 다른 열린 실행이 있다"
                out(f"열린 옛 실행 — {err}")
                out(f"옛 실행 {o.get('run_id')} · {o.get('stage')} 단계 · {o.get('status')} · "
                    f"생성 {o.get('created_at')}")
                out(f"옛 실행의 {planner_http.base_line(o)}")
                out("사람이 설계 진행 화면에서 끝내거나 중단한다: "
                    + planner_http.delivery_screen(conn["server"], conn["workspace"], frame))
                return EXIT["open_run"]
            if scanned:
                raise
            # contract v2: a 409 without open_run is "no measurement for that
            # branch and root yet" -- measure once, then ask again.
            out(f"실측 없음 — {(exc.body or {}).get('error') or exc}; 실측을 먼저 쌓는다")
            scan(conn, tree, branch, out, opener=opener, timeout=timeout)
            scanned = True
    run = r.get("run") if isinstance(r.get("run"), dict) else {}
    if ran is not None and run.get("run_id"):
        ran["run"] = str(run["run_id"])
    # 이어 붙은 실행의 마지막 회차가 failed면 wait 는 옛 실패만 돌려준다 — 성공처럼 찍지 않고
    # 재시도 명령을 첫 줄에 준다(gds6-worker design, gds6-0qw1.36.1).
    # 사유는 wait·status 의 exit 7 과 같은 한 줄로 싣는다(claunch-v1o9n).
    if r.get("reused") and run.get("phase") == "failed":
        out(f"claunch milestone gds6 retry --run {run.get('run_id')}")
        out(f"재시도 필요 — 같은 기준의 열린 실행 {run.get('run_id')} 의 마지막 회차가 실패했다")
        out(_failed_turn_line(run))
        out("이어 쓰기만 했고 새 회차는 세우지 않았다 — 위 명령 한 줄이 회차를 다시 세운다"
            "(이번 입력·커밋으로). 그 뒤 wait.")
        out(planner_http.base_line(r.get("base")))
        out("설계 진행 화면: " + planner_http.delivery_screen(conn["server"], conn["workspace"], frame))
        return EXIT["retry_needed"]
    out(f"{'이어 씀 — 같은 기준의 열린 실행' if r.get('reused') else '설계 시작 — 실행'} "
        f"{run.get('run_id')} · 실측 {run.get('scan_id')} · 브랜치 {run.get('branch')}")
    out(planner_http.base_line(r.get("base")))
    out(f"기다림: claunch milestone gds6 wait --run {run.get('run_id')}")
    return EXIT["ok"]


def status(conn: dict, run_id: str, out: Out, *, opener=planner_http._open,
           timeout: float = CALL_TIMEOUT) -> int:
    v = _call(conn, "GET", _run_path(run_id), opener=opener, timeout=timeout)
    run = v.get("run") if isinstance(v.get("run"), dict) else {}
    code, final = planner_http.judge(run)
    if _failed_turn(run, code):
        code = EXIT["retry_needed"]
        out(_retry_line(run))
    out(_run_line(run))
    out(planner_http.base_line(v.get("base")))
    if run.get("phase") == "reviewing":
        for line in _decision_lines(run):
            out(line)
    if final:
        for line in _verdict_lines(conn, run, code):
            out(line)
    return code


def wait(conn: dict, run_id: str, out: Out, *, wait_timeout: float = WAIT_TIMEOUT,
         poll: float = POLL, opener=planner_http._open, timeout: float = CALL_TIMEOUT,
         clock: Callable[[], float] = time.monotonic,
         sleep: Callable[[float], object] = time.sleep) -> int:
    deadline = clock() + wait_timeout
    last = ""
    while True:
        v = _call(conn, "GET", _run_path(run_id), opener=opener, timeout=timeout)
        run = v.get("run") if isinstance(v.get("run"), dict) else {}
        code, final = planner_http.judge(run)
        line = _run_line(run)
        if line != last:
            out(line)
            last = line
        if final:
            if _failed_turn(run, code):
                code = EXIT["retry_needed"]
                out(_retry_line(run))
            for extra in _verdict_lines(conn, run, code):
                out(extra)
            return code
        if clock() >= deadline:
            out(f"기다림 시간 초과 — 아직 진행 중이다: claunch milestone gds6 status --run {run_id}")
            return EXIT["timeout"]
        sleep(poll)


def retry(conn: dict, run_id: str, out: Out, *, opener=planner_http._open,
          timeout: float = CALL_TIMEOUT) -> int:
    """Set up a failed run's last turn again (gds6-worker ``retry``). Only a
    run whose phase is ``failed`` is retried; any other phase is refused
    before the POST is sent."""
    v = _call(conn, "GET", _run_path(run_id), opener=opener, timeout=timeout)
    run = v.get("run") if isinstance(v.get("run"), dict) else {}
    if run.get("phase") != "failed":
        raise planner_http.Refused(
            f"다시 세우지 않는다 — 실행 {run.get('run_id')} 는 {run.get('phase')} "
            f"({run.get('status')}) 이고 마지막 회차가 실패가 아니다. 진행 중이면 wait, "
            "끝났으면 packet.")
    _call(conn, "POST", _run_path(run_id) + "/retry", opener=opener, timeout=timeout)
    out(f"재시도 — 실행 {run.get('run_id')} 의 회차를 다시 세웠다")
    out(f"기다림: claunch milestone gds6 wait --run {run.get('run_id')}")
    return EXIT["ok"]


def packet(conn: dict, run_id: str, out: Out, *, opener=planner_http._open,
           timeout: float = CALL_TIMEOUT) -> int:
    r = _call(conn, "GET", _run_path(run_id) + "/packet", opener=opener, timeout=timeout)
    out(str(r.get("text") or ""))
    return EXIT["ok"]


def _server_public(server: str) -> str:
    """``server`` itself when it is a public https address, else ``""``: no
    credentials, and a host that is neither loopback nor private (claunch-9xahu,
    the user's decision (1)). The same rule as 9xahu's ``planner_http.server_public``,
    kept here until that lands; when it does this calls it."""
    server = str(server or "").strip().rstrip("/")
    try:
        parts = urllib.parse.urlsplit(server)
        host, user, password = parts.hostname or "", parts.username, parts.password
    except ValueError:
        return ""
    if parts.scheme != "https" or not host or user or password:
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


def _public_for(server: str) -> str:
    """The public address of a planner server: ``daemon.fleet_planner_public``
    when it names one (the table wins), else the server's own address when that
    is public (:func:`_server_public`), else ``""``."""
    from . import store
    table = store.daemon_config().get("fleet_planner_public") or {}
    if isinstance(table, dict):
        named = str(table.get(server) or table.get(server.rstrip("/")) or "")
        if named:
            return named
    return _server_public(server)


def _draft_link(public: str, path: str) -> str:
    """The draft's start link under ``public``, or ``""`` when none can be made.

    gds6 puts the outside prefix (``X-Forwarded-Prefix``, ``mount``) in front of
    ``path`` when a relay serves it (``/t/gds6/w/<ws>/plane/...``). A ``public``
    that already ends with that mount (``https://relay/t/gds6``, the usual
    ``planner.server``) takes the rest of the path once; one without it takes the
    path whole, so the mount is never doubled and never lost."""
    path = str(path or "")
    cut = path.find("/w/")
    if cut < 0:
        return ""
    mount, rest = path[:cut], path[cut:]
    public = str(public or "").rstrip("/")
    if mount and public.endswith(mount):
        return planner_http.public_path(public, rest)
    # ``public_path`` takes a ``/w/...`` path: a public without the mount gets the
    # mount as part of its base, so the address check stays in one place.
    return planner_http.public_path(public + mount, rest)


def ui_drafts(conn: dict, out: Out, err: Out, *, public: str = "", opener=planner_http._open,
              timeout: float = CALL_TIMEOUT) -> int:
    """``GET /api/plane/ui-designs`` -- the UI design request drafts gds6 computes
    on each read (gds6-0qw1.62), as one JSON line. Reads only; nothing is written.

    Only a draft with a non-empty ``blocked_by`` is listed: the same set gds6's
    menu badge and banner count (a draft from a document line alone blocks no
    scope). ``url`` is the draft's ``path`` under ``public``; with no public
    address it is ``""`` -- gds6 builds its own ``url`` from the Host header the
    call used, which can be the internal address, so that field is not passed on.
    ``draft_id`` is ``ui_id``: gds6 gives a draft no id of its own (the screen id
    is the key of ``?draft=<ui_id>``).
    """
    r = _call(conn, "GET", "/api/plane/ui-designs", opener=opener, timeout=timeout)
    rows = [d for d in (r.get("drafts") or []) if isinstance(d, dict)]
    drafts = []
    for d in rows:
        blocked = [str(b) for b in (d.get("blocked_by") or [])]
        if not blocked:
            continue
        ui_id = str(d.get("ui_id") or "")
        drafts.append({"ui_id": ui_id, "draft_id": ui_id, "title": str(d.get("title") or ui_id),
                       "url": _draft_link(public, d.get("path")),
                       "blocked_by": blocked})
    if drafts and not public:
        err("공개 주소 미설정 — 시작 링크를 내지 않는다(daemon.fleet_planner_public)")
    elif any(not x["url"] for x in drafts):
        err("공개 주소는 있으나 일부 초안의 path 를 읽지 못해(/w/ 없음) 그 시작 링크를 내지 않는다")
    out(json.dumps({"op": "ui-drafts", "count": len(drafts), "drafts": drafts,
                    "unblocked_skipped": len(rows) - len(drafts)},
                   ensure_ascii=False, sort_keys=True))
    return EXIT["ok"]


#: Shown when the catalog has not been measured; re-reading it writes real data
#: (POST /api/catalog), so it is a person's step and ``resources`` never does it.
RESOURCES_UNMEASURED = ("아직 재지 않음 — gds6 리소스 요구 목록에서 카탈로그 다시 읽기 필요(사람 몫)")


def _resource_row(row: dict) -> str:
    place = row.get("place") if isinstance(row.get("place"), dict) else None
    text = f"  - {row.get('need_id', '')}"
    if place:
        fields = ", ".join(str(f) for f in place.get("fields") or [])
        text += f"  넣을 자리: {place.get('file', '')}" + (f" ({fields})" if fields else "")
    return text


def _resource_lines(data: dict) -> list:
    """The human summary of ``GET /api/resource-needs/unsecured``. ``via`` and
    ``strength`` are gds6's own words: a value this client does not know is
    printed as given and only ``strength == "weak"`` is told apart."""
    counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
    measured = data.get("measured") if isinstance(data.get("measured"), dict) else None
    count_line = "counts: " + " ".join(
        f"{k}={counts[k]}" for k in ("measured", "found", "missing", "unmeasured", "unsecured")
        if k in counts)
    if measured is None or counts.get("unmeasured"):
        head = ["측정: 없음" if measured is None else
                f"측정: {measured.get('ref', '')}@{str(measured.get('sha', ''))[:12]} "
                f"({measured.get('checked_at', '')})"]
        return head + [count_line, RESOURCES_UNMEASURED]
    lines = [f"측정: {measured.get('ref', '')}@{str(measured.get('sha', ''))[:12]} "
             f"({measured.get('checked_at', '')})", count_line]
    needs = {n.get("need_id"): n for n in data.get("unsecured") or [] if isinstance(n, dict)}
    for scope in data.get("by_scope") or []:
        if not isinstance(scope, dict):
            continue
        lines.append(f"{scope.get('milestone', '')} #{scope.get('position', '')} "
                     f"{scope.get('frame_id', '')}")
        for row in scope.get("rows") or []:
            need = needs.get(row.get("need_id"), {})
            kind = f"{need.get('engine_kind', '')}:{need.get('subject', '')}"
            line = _resource_row({**row, "need_id": kind if need else row.get("need_id")})
            uses = [u for u in need.get("uses") or [] if isinstance(u, dict)
                    and u.get("frame_id") == scope.get("frame_id")]
            for u in uses:
                via = str(u.get("via", ""))
                if u.get("strength") == "weak":
                    line += f"  [근거 약함: via {via} — 글에서 이름으로만 이어짐]"
                else:
                    line += f"  [via {via}]"
            content = need.get("content") if isinstance(need.get("content"), dict) else {}
            if content.get("tried"):
                line += "  tried: " + ", ".join(str(t) for t in content["tried"])
            lines.append(line)
    return lines


def resources(conn: dict, out: Out, *, as_json: bool = False, opener=planner_http._open,
              timeout: float = CALL_TIMEOUT) -> int:
    """``GET /api/resource-needs/unsecured`` -- the resource needs nothing secures
    yet (gds6-0qw1.64). Reads only: re-reading the catalog (``POST /api/catalog``)
    writes real data and is not here. An older gds6 answers 404 for the path."""
    try:
        r = _call(conn, "GET", "/api/resource-needs/unsecured", opener=opener, timeout=timeout)
    except Refused as exc:
        if exc.status == 404:
            raise Refused(f"{exc} — 이 gds6 에는 리소스 미확보 목록(GET /api/resource-needs/unsecured)이 "
                          "없다(옛 gds6)", status=404, body=exc.body) from None
        raise
    if as_json:
        out(json.dumps(r, ensure_ascii=False, sort_keys=True))
    else:
        for line in _resource_lines(r):
            out(line)
    return EXIT["ok"]


#: The trigger name gds6 records with a measurement the scheduler asked for
#: (POST /api/catalog/ensure ``trigger``; gds6 catalog-job.ts keeps it on the job).
ENSURE_TRIGGER = "scheduler"

#: The line a ``--ensure`` that did not wait prints in place of the result:
#: the measurement runs on in gds6 and nothing after it is known here.
ENSURE_UNCONFIRMED = "실측 시작됨 — 결과 미확인"


def _ts(value) -> Optional[datetime.datetime]:
    """An ISO 8601 instant as an aware UTC datetime, or None when missing or
    unparseable (claunch-v8hpq). Z and +00:00, and any number of fractional
    digits, are the same instant; a value without a zone is read as UTC."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def _unsecured_count(conn: dict, *, opener, timeout: float):
    """``(count, note)`` from ``GET /api/resource-needs/unsecured``: the
    count is ``counts.unsecured`` or None; ``note`` is None, or ``"HTTP <n>"``
    when gds6 refused the read with a 4xx (other than 404): the count is
    then unknown, and the measurement goes on (claunch-v8hpq). A 5xx or an
    unreachable server raises as before. 404 (an older gds6) is (None, None)."""
    try:
        r = _call(conn, "GET", "/api/resource-needs/unsecured", opener=opener, timeout=timeout)
    except Refused as exc:
        if 400 <= exc.status < 500:
            return None, (None if exc.status == 404 else f"HTTP {exc.status}")
        raise
    counts = r.get("counts") if isinstance(r.get("counts"), dict) else {}
    n = counts.get("unsecured")
    return (n if isinstance(n, int) else None), None


def resources_ensure(conn: dict, out: Out, err: Out, *, as_json: bool = False,
                     wait_timeout: float = 0.0, poll: float = POLL,
                     opener=planner_http._open, timeout: float = CALL_TIMEOUT,
                     clock=time.monotonic, sleep=time.sleep) -> int:
    """``resources --ensure`` (claunch-0136j): ask gds6 for a measurement
    when its catalog is not current (``POST /api/catalog/ensure``, trigger
    :data:`ENSURE_TRIGGER`). gds6 answers ``fresh`` (nothing to do),
    ``skipped`` (it cannot scan this workspace), or ``started``/``joined``
    without waiting for the measurement, which can take tens of minutes
    (gds6 catalog-job.ts ``ensureCatalog``). With ``wait_timeout`` > 0 this
    reads ``GET /api/catalog/status`` every ``poll`` seconds until nothing is
    measuring, then reports the last measurement (time, ref@sha) and the
    unsecured count before and after. Without waiting, or when the wait runs
    out, the after values are None: the result is not known, and the count
    before is never shown as the count after. There is no forced
    measurement here: that is a person's button in gds6.

    Exit 0 fresh or measured, 1 refused (4xx), skipped, or the measurement
    failed, 2 unreachable, 5 still measuring when the wait ran out,
    :data:`EXIT_SERVER_ERROR` gds6 answered 5xx.

    A ``last_error`` counts as this measurement's failure only when its
    ``at`` and the run's ``started_at`` both read as instants and
    ``at >= started_at``; an older one is ignored. When either cannot be
    read the failure is neither counted nor cleared: result is
    ``unconfirmed`` (exit 0, like a run without waiting), the error is
    reported as it is, and no after count is read (claunch-v8hpq). A 4xx
    reading of the unsecured count leaves that count unknown (``before_note``
    / ``after_note`` ``"HTTP <n>"``) and does not stop the measurement."""
    rec: dict = {"op": "ensure", "trigger": ENSURE_TRIGGER, "state": None, "fresh": False,
                 "waited": wait_timeout > 0, "result": None, "started_at": None,
                 "measure": None, "triggers": None, "finished_at": None,
                 "measured_ref": None, "measured_sha": None, "catalog_id": None,
                 "unsecured": {"before": None, "after": None}, "last_error": None,
                 "last_error_attribution": None, "reason": None}

    def emit(code: int, lines) -> int:
        if as_json:
            out(json.dumps(rec, ensure_ascii=False, sort_keys=True))
        else:
            for line in lines:
                out(line)
        return code
    try:
        before, before_note = _unsecured_count(conn, opener=opener, timeout=timeout)
        rec["unsecured"]["before"] = before
        if before_note:
            rec["unsecured"]["before_note"] = before_note
        r = _call(conn, "POST", "/api/catalog/ensure", {"trigger": ENSURE_TRIGGER},
                  opener=opener, timeout=timeout)
        state = str(r.get("state") or "")
        rec["state"] = state
        if state == "fresh":
            rec["fresh"], rec["result"] = True, "fresh"
            return emit(EXIT["ok"], ["실측 최신(fresh) — 새 실측 없음"])
        if state == "skipped":
            rec["result"], rec["reason"] = "skipped", r.get("reason")
            err(f"gds6 가 이 워크스페이스를 잴 수 없다(skipped): {r.get('reason') or '-'}")
            return emit(EXIT["refused"], [f"실측 건너뜀(skipped): {r.get('reason') or '-'}"])
        if state not in ("started", "joined"):
            raise Refused(f"POST /api/catalog/ensure answered an unknown state {state!r}", body=r)
        job = r.get("measuring") if isinstance(r.get("measuring"), dict) else {}
        rec.update(started_at=job.get("started_at"), measure=job.get("measure"),
                   triggers=job.get("triggers"))
        head = (f"실측 {'시작' if state == 'started' else '합류'}({state}) "
                f"{job.get('measure') or '-'} · {job.get('started_at') or '-'}")
        if wait_timeout <= 0:
            rec["result"] = "unconfirmed"
            return emit(EXIT["ok"], [head, ENSURE_UNCONFIRMED])
        deadline = clock() + wait_timeout
        while True:
            st = _call(conn, "GET", "/api/catalog/status", opener=opener, timeout=timeout)
            if not st.get("measuring"):
                break
            if clock() >= deadline:
                rec["result"] = "timeout"
                return emit(EXIT["timeout"], [head, f"{ENSURE_UNCONFIRMED} "
                                              f"({wait_timeout:g}초 안에 끝나지 않음)"])
            sleep(poll)
        failure = st.get("last_error") if isinstance(st.get("last_error"), dict) else None
        if failure:
            started_ts = _ts(rec["started_at"])
            at_ts = _ts(failure.get("at"))
            if started_ts is None or at_ts is None:
                # This run's start (or the error's time) cannot be compared:
                # not this run's failure, and not a confirmed measurement
                # either (claunch-v8hpq, s1433 decision). The error is shown
                # as it is; the after count is not read.
                rec.update(result="unconfirmed", last_error=failure,
                           last_error_attribution="unknown")
                note = f"이번 측정의 오류인지 알 수 없음: {failure.get('at') or '-'} {failure.get('message') or ''}".rstrip()
                err(note)
                return emit(EXIT["ok"], [head, ENSURE_UNCONFIRMED, note])
            if at_ts >= started_ts:
                rec["result"], rec["last_error"] = "failed", failure
                err(f"gds6 실측 실패: {failure.get('message')}")
                return emit(EXIT["refused"], [head, f"실측 실패: {failure.get('message')}"])
        last = st.get("last") if isinstance(st.get("last"), dict) else {}
        rec.update(finished_at=last.get("finished_at"), measured_ref=last.get("measured_ref"),
                   measured_sha=last.get("measured_sha"), catalog_id=last.get("catalog_id"),
                   result="measured")
        after, after_note = _unsecured_count(conn, opener=opener, timeout=timeout)
        rec["unsecured"]["after"] = after
        if after_note:
            rec["unsecured"]["after_note"] = after_note
    except Refused as exc:
        if exc.status >= 500:
            err(f"gds6 서버 오류(HTTP {exc.status}): {exc}")
            rec.update(result="server_error", reason=str(exc))
            return emit(EXIT_SERVER_ERROR, [])
        raise
    def _count_text(key: str) -> str:
        value = rec["unsecured"][key]
        note = rec["unsecured"].get(key + "_note")
        if note:
            return f"알 수 없음({note})"
        return "?" if value is None else str(value)

    change = f"미확보 {_count_text('before')} → {_count_text('after')}"
    return emit(EXIT["ok"], [head, f"실측 끝남 {rec['finished_at'] or '-'} · 기준 "
                                   f"{rec['measured_ref'] or '-'}@{str(rec['measured_sha'] or '-')[:12]}",
                             change])


def _request_id(*parts: str) -> str:
    """An idempotence key from the call's own inputs: the same answer or the
    same new question sent again carries the same key, so gds6 replays it."""
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:32]


def _conflict(exc: Refused, err: Out, what: str) -> int:
    """gds6 answered 409: print its error and the state it names (the card's
    current revision and answer, when it sent them) to ``err``, the channel
    the export 409 uses. Nothing is written here."""
    body = exc.body or {}
    err(f"{what}: gds6 answered 409 -- {body.get('error', exc)}")
    detail = {k: v for k, v in body.items() if k not in ("ok", "error")}
    if detail:
        err("current: " + json.dumps(detail, ensure_ascii=False))
    return EXIT_DECISION_CONFLICT


def decision_answer(conn: dict, decision_id: str, chosen: int, revision: int, ref: str,
                    session: str, out: Out, err: Out, *, opener=planner_http._open) -> int:
    """``POST /api/plane/decisions/<id>/resolve`` -- answers one card with an
    option's ordinal. ``revision`` is the card revision the answer was read at;
    gds6 answers 409 when it has moved. ``ref`` names where the answer came
    from and feeds the request id, so a retry of the same answer replays."""
    path = f"/api/plane/decisions/{urllib.parse.quote(decision_id, safe='')}/resolve"
    body = {"chosen": chosen, "expected_revision": revision,
            "request_id": _request_id("resolve", decision_id, str(revision), str(chosen), ref),
            "source": {"session": session, "ref": ref}}
    try:
        data = _call(conn, "POST", path, body, opener=opener, timeout=CALL_TIMEOUT)
    except Refused as exc:
        if exc.status == 409:
            return _conflict(exc, err, f"decision {decision_id}")
        raise
    card = data.get("decision") or {}
    # gds6 counts options from 0; the card shows them from 1 (the CLI converted
    # the typed number), so the line reports the number the person typed.
    out(f"decision {decision_id} answered: option {chosen + 1}, revision {card.get('revision', '')}")
    return EXIT["ok"]


def decision_new(conn: dict, question: str, options: list, rules: list, ref: str,
                 session: str, out: Out, err: Out, *, opener=planner_http._open) -> int:
    """``POST /api/plane/decisions/external`` -- opens a card the scheduler
    raised. ``options`` is ``[(label, proposal), ...]``; ``rules`` are lineage
    ids (gds6 refuses a lineage that is not current). The same question from
    the same ``ref`` replays: gds6 answers 200 with ``replayed: true`` and the
    card it made first, instead of a second one."""
    body = {"source": SCHEDULER_SOURCE, "question": question,
            "options": [{"label": label, "proposal": proposal} for label, proposal in options],
            "refs": list(rules), "evidence": ref,
            "reporter": session, "source_session": session,
            "create_request_id": _request_id("new", question,
                                             json.dumps(options, ensure_ascii=False),
                                             ",".join(rules), ref)}
    try:
        data = _call(conn, "POST", "/api/plane/decisions/external", body,
                     opener=opener, timeout=CALL_TIMEOUT)
    except Refused as exc:
        if exc.status == 409:
            return _conflict(exc, err, "decision new")
        raise
    card = data.get("decision") or {}
    replayed = " (replayed)" if data.get("replayed") else ""
    out(f"decision {card.get('decision_id', '')} revision {card.get('revision', '')}{replayed}")
    return EXIT["ok"]


def decision(sub: str, conn: dict, opts: dict, out: Out, err: Out, *,
             opener=planner_http._open) -> int:
    """``decision answer`` or ``decision new`` (claunch-by2wu.1). Usage errors
    raise :class:`Usage`, which :func:`run` prints and maps to 64."""
    ref = opts.get("ref") or ""
    session = opts.get("session") or ""
    if not ref:
        raise Usage("decision needs --ref (where the answer or question came from)")
    if not session:
        raise Usage("decision needs --session <scheduler session> (or CLAUNCH_SESSION)")
    if sub == "answer":
        if not opts.get("decision") or opts.get("chosen") is None or opts.get("revision") is None:
            raise Usage("decision answer needs --decision, --option <number>, --revision")
        return decision_answer(conn, opts["decision"], opts["chosen"], opts["revision"],
                               ref, session, out, err, opener=opener)
    if sub == "new":
        if not opts.get("question") or not opts.get("rules"):
            raise Usage("decision new needs --question and --rule <lineage id>")
        if not 2 <= len(opts.get("options") or []) <= MAX_DECISION_OPTIONS:
            raise Usage(f"decision new needs --option label=proposal, "
                        f"{2} to {MAX_DECISION_OPTIONS} of them")
        return decision_new(conn, opts["question"], opts["options"], opts["rules"],
                            ref, session, out, err, opener=opener)
    raise Usage("decision takes answer or new")


# -- reject: send a design round back (claunch-ncqpn) ---------------------------

#: gds6's cap on a reject reason (delivery-service.ts ``reject``: 2000 characters).
MAX_FEEDBACK = 2000


def _round_of(run: dict, number) -> dict:
    for row in run.get("rounds") or []:
        if isinstance(row, dict) and row.get("round") == number:
            return row
    return {}


def _reject_replay(run_id: str, ref: str, path) -> Optional[int]:
    """The round an earlier ``reject --apply`` with this ``--ref`` was aimed at,
    from the call record; ``None`` when there is none. gds6's reject takes no
    request id, so this record is the only thing that tells a second call it
    has been answered."""
    target = cli_calls_path() if path is None else path
    found = None
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if (isinstance(row, dict) and row.get("op") == "reject" and row.get("apply")
                and row.get("run") == run_id and row.get("ref") == ref
                and isinstance(row.get("round"), int)):
            found = row["round"]
    return found


@contextlib.contextmanager
def _reject_lock(path):
    """One reject at a time on this machine: the record check, the POST and the
    record write are one step, so two calls with the same ``--ref`` cannot both
    pass the check. No ``fcntl`` (Windows): no lock."""
    try:
        import fcntl
    except ImportError:
        yield
        return
    target = cli_calls_path() if path is None else path
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(str(target) + ".lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def reject(conn: dict, run_id: str, feedback: str, out: Out, err: Out, *, apply: bool = False,
           keep: bool = False, ref: str = "", round_=None, intent: Callable[[], None] = None,
           calls_path=None, opener=planner_http._open, timeout: float = CALL_TIMEOUT) -> int:
    """``POST /api/delivery/<run>/reject`` -- send the run's open design round
    back with a reason; gds6 closes it as ``rejected`` and opens the next round
    with the reason in its prompt. ``keep`` also pins the reason on the frame.

    Without ``apply`` this reads the run and prints what would happen; nothing
    is written. ``apply`` needs ``--ref`` (where the reject was decided) and
    ``--round`` (the round the preview named): if the run has moved on since,
    nothing is sent and the call exits 10. The same ``--ref`` on the same run
    is applied once: a repeat finds its round already closed and prints the
    current state with ``replayed: true`` instead of rejecting the next round.
    One JSON object on ``out``."""
    reason = (feedback or "").strip()
    if not reason:
        raise Usage("reject needs --feedback <reason> (the next round reads it)")
    if len(reason) > MAX_FEEDBACK:
        raise Usage(f"reject --feedback is {len(reason)} characters; gds6 takes {MAX_FEEDBACK} at most")
    if apply and not ref:
        raise Usage("reject --apply needs --ref (where the reject was decided: a thread or message id)")
    if apply and round_ is None:
        raise Usage("reject --apply needs --round <n>, the round the preview named")
    quoted = _run_path(run_id)

    def emit(**fields):
        out(json.dumps({"op": "reject", "run": run_id, **fields}, ensure_ascii=False, sort_keys=True))

    def _run_view() -> dict:
        v = _call(conn, "GET", quoted, opener=opener, timeout=timeout)
        return v.get("run") if isinstance(v.get("run"), dict) else {}

    with (_reject_lock(calls_path) if apply else contextlib.nullcontext()):
        run = _run_view()
        if apply:
            earlier = _reject_replay(run_id, ref, calls_path)
            if earlier is not None and _round_of(run, earlier).get("outcome") not in (None, "pending"):
                emit(applied=False, replayed=True, ref=ref, rejected_round=earlier,
                     outcome=_round_of(run, earlier).get("outcome"), new_round=run.get("round"),
                     job_id=_round_of(run, run.get("round")).get("job_id"), phase=run.get("phase"))
                return EXIT["ok"]
        current = run.get("round")
        open_round = _round_of(run, current).get("outcome") == "pending"
        if round_ is not None and round_ != current:
            err(f"reject: 실행 {run_id} 는 이제 {current}회차다 — 미리보기는 {round_}회차였다. "
                "아무것도 보내지 않았다. 다시 미리보기로 확인한다.")
            return EXIT_DECISION_CONFLICT
        if not open_round:
            raise planner_http.Refused(
                f"반려하지 않는다 — 실행 {run_id} 의 {current}회차는 열려 있지 않다"
                f"({run.get('phase')}, {run.get('status')}).")
        if not apply:
            emit(applied=False, preview=True, frame=run.get("frame_id"), stage=run.get("stage"),
                 phase=run.get("phase"), status=run.get("status"), round=current,
                 questions=int(run.get("questions") or 0), feedback=reason, keep=keep,
                 would_open_round=int(current) + 1,
                 apply_with=f"--apply --round {current} --ref <where>")
            return EXIT["ok"]
        if intent is not None:
            try:
                intent()
            except OSError as exc:
                err(f"gds6 호출 기록을 남기지 못했다(같은 --ref 의 두 번째 호출을 막지 못한다): {exc}")
        data = _call(conn, "POST", quoted + "/reject", {"feedback": reason, "keep": bool(keep)},
                     opener=opener, timeout=timeout)
    after = data.get("run") if isinstance(data.get("run"), dict) else {}
    emit(applied=True, replayed=False, ref=ref, keep=bool(keep), rejected_round=current,
         outcome=_round_of(after, current).get("outcome"), new_round=after.get("round"),
         job_id=_round_of(after, after.get("round")).get("job_id"), phase=after.get("phase"),
         wait=f"claunch milestone gds6 wait --run {run_id}")
    return EXIT["ok"]


# -- the CLI call record (claunch-ovb96.3) ------------------------------------
#
# A gds6 design/wait/retry called from a shell, outside any cflow run, leaves
# its run id nowhere a run lookup reads. Each such call appends one JSON line
# to CLI_CALLS_FILE in the daemon directory, and ``cflow2 find <run.id>``
# (:func:`..cflow_watch.find_runs`) reads its tail. Appended by many sessions
# at once: one line is one write on a file opened for append, and a reader
# skips a line that does not parse.

#: The record, in :func:`cli_calls_path`'s directory.
CLI_CALLS_FILE = "gds6-cli-calls.jsonl"
#: The operations recorded: the ones that start, wait on or retry a run.
RECORDED_OPS = ("design", "wait", "retry", "reject")


def cli_calls_path():
    """``<daemon dir>/gds6-cli-calls.jsonl`` of the active daemon instance."""
    from .daemon import paths

    return paths.daemon_dir() / CLI_CALLS_FILE


def record_call(op: str, run_id: str, planner: dict, opts: dict, code: int, *,
                path=None, clock: Callable[[], float] = time.time) -> None:
    """Append one call of ``op`` on ``run_id`` to the record. Raises
    ``OSError`` when it cannot be written; :func:`run` reports that and
    keeps its exit code."""
    row = {
        "ts": datetime.datetime.fromtimestamp(clock(), datetime.timezone.utc)
        .strftime("%Y-%m-%dT%H:%M:%SZ"),
        "run": run_id,
        "session": (opts.get("session") or request_context.session() or None),
        "milestone": planner.get("milestone") or None,
        "frame": opts.get("frame") or None,
        "op": op,
        "cwd": request_context.cwd(),
        "exit": code,
    }
    if op == "reject":
        # The idempotence key of an applied reject (see :func:`reject`): the
        # caller's --ref and the round the reject was aimed at.
        row.update({"ref": opts.get("ref") or None, "round": opts.get("round"),
                    "apply": bool(opts.get("apply"))})
    target = cli_calls_path() if path is None else path
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(row, ensure_ascii=False) + "\n"
    with open(target, "a", encoding="utf-8", newline="") as f:
        f.write(line)


def run(op: str, planner: dict, opts: dict, out: Out, err: Out, *,
        opener=planner_http._open, calls_path=None, session: str = "") -> int:
    """One operation; returns the exit code. Refusals and unreachable
    servers are printed to ``err`` and mapped to 1 and 2. A design, wait
    or retry that names a run is recorded (:func:`record_call`); a record
    that cannot be written is one line on ``err`` and changes nothing else."""
    ran: dict = {}
    code = _run_op(op, planner, opts, out, err, opener=opener, ran=ran, calls_path=calls_path,
                   session=session)
    # A reject preview writes nothing to gds6 and leaves no record either.
    if op in RECORDED_OPS and not (op == "reject" and not opts.get("apply")):
        run_id = ran.get("run") if op == "design" else str(opts.get("run") or "")
        if run_id:
            try:
                record_call(op, run_id, planner, opts, code, path=calls_path)
            except OSError as exc:
                err(f"gds6 호출 기록을 남기지 못했다(cflow2 find 가 이 호출을 찾지 못한다): {exc}")
    return code


def _run_op(op: str, planner: dict, opts: dict, out: Out, err: Out, *,
            opener, ran: dict, calls_path=None, session: str = "") -> int:
    try:
        conn = connection(planner, session)
        need = {"scan": ("branch",), "design": ("frame", "branch"),
                "wait": ("run",), "status": ("run",), "packet": ("run",),
                "retry": ("run",), "export": (), "decision": (),
                "reject": ("run", "feedback"), "ui-drafts": (), "resources": ()}[op]
        missing = [k for k in need if not opts.get(k)]
        if (opts.get("ensure") or opts.get("ensure_wait")) and op != "resources":
            raise Usage("--ensure and --wait belong to resources")
        if opts.get("ensure_wait") and not opts.get("ensure"):
            raise Usage("resources --wait needs --ensure")
        if missing:
            raise Usage(f"{op} needs " + ", ".join(f"--{k}" for k in missing))
        if op == "export":
            milestone = opts.get("milestone") or conn["milestone"]
            if not milestone:
                raise Usage("export needs --milestone (the epic's planner has no milestone)")
            return export(conn, milestone, out, err, dest=opts.get("out") or "",
                          server=opts.get("server") or "", frames=opts.get("frames") or "",
                          drop_unincluded=bool(opts.get("drop_unincluded")), opener=opener)
        if op == "decision":
            return decision(opts.get("sub") or "", conn, opts, out, err, opener=opener)
        if op == "resources":
            if opts.get("ensure"):
                wait_for = opts.get("ensure_wait")
                poll = opts.get("poll")
                return resources_ensure(conn, out, err, as_json=bool(opts.get("json")),
                                        wait_timeout=float(wait_for or 0),
                                        poll=POLL if poll is None else float(poll), opener=opener)
            return resources(conn, out, as_json=bool(opts.get("json")), opener=opener)
        if op == "ui-drafts":
            public = opts["public"] if "public" in opts else _public_for(conn["server"])
            return ui_drafts(conn, out, err, public=public, opener=opener)
        if op in ("scan", "design"):
            tree = where(opts.get("root") or "", opts.get("remote") or "",
                         (opts.get("sha") or "").strip())
        if op == "scan":
            return scan(conn, tree, opts["branch"], out, opener=opener)
        if op == "design":
            return design(conn, opts["frame"], opts["branch"], tree, out,
                          stage=opts.get("stage") or "wiring", opener=opener, ran=ran)
        if op == "status":
            return status(conn, opts["run"], out, opener=opener)
        if op == "packet":
            return packet(conn, opts["run"], out, opener=opener)
        if op == "retry":
            return retry(conn, opts["run"], out, opener=opener)
        if op == "reject":
            return reject(conn, opts["run"], opts["feedback"], out, err, opener=opener,
                          apply=bool(opts.get("apply")), keep=bool(opts.get("keep")),
                          ref=opts.get("ref") or "", round_=opts.get("round"),
                          intent=lambda: record_call("reject", opts["run"], planner, opts, None,
                                                     path=calls_path),
                          calls_path=calls_path)
        # 0 is a value here (wait once), so only a missing option takes the default.
        timeout = opts.get("timeout")
        poll = opts.get("poll")
        return wait(conn, opts["run"], out, opener=opener,
                    wait_timeout=WAIT_TIMEOUT if timeout is None else float(timeout),
                    poll=POLL if poll is None else float(poll))
    except (Usage, planner_http.TokenError) as exc:
        err(f"usage: {exc}")
        return EXIT["usage"]
    except Unreachable as exc:
        err(f"gds6 서버에 닿지 못했다({planner.get('server')}): {exc}")
        return EXIT["unreachable"]
    except Refused as exc:
        err(f"gds6 서버가 거절했다: {exc}")
        return EXIT["refused"]
