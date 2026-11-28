"""``claunch cflow2 pre-review``: ask the reviewer to read the plan before work.

improv-worker-v2 reviews a round after the code exists (peer-review, and the
``리뷰 보고 —`` thread that carries the verdicts to the user). With the start
input ``initial_reviewer`` on, the round also asks for a review of the *plan*,
before the person answers the plan and coding-approval gates (claunch-72cmk):
a review that came before the work was measured to help (s7371).

The daemon does it, not the agent: the workflow puts this command in a
``wait: probe`` in front of plan-wait and in front of the approval gate, and the
daemon's clock runs it as the run's driver (``CLAUNCH_SESSION``). What it does:

1. find the run's pre-review thread -- open, owned by the driver, titled
   ``사전 리뷰 — <issue>`` -- or open one (it is apart from the post-review
   ``리뷰 보고 —`` thread);
2. invite the reviewer the run settled on (``data.pre_review.reviewer``, the
   ``reviewer-ensure`` report the workflow binds) as a guest, unless it is one;
3. post the plan with ``@<reviewer>``, so the daemon types it into the
   reviewer's terminal.

A request for a plan revision that was already asked about is not posted
again: the message carries a marker line (``요청 표식: pre-review rev <n>``)
and the command reads the thread for it. So the second request (in front of
the approval gate) goes out only when the plan changed after the first one;
``--phase manual`` (the session header's button, claunch-72cmk.1) always
posts -- a person pressed it.

Exit code. A wait probe re-polls on 1 and counts anything else but 0 as
undecided, so every outcome this command handles -- posted, skipped,
failed for a reason it can name -- is 0 with the reason on stdout, and 1 is
never used: a probe that answered 1 would post again on every poll. Only an
unexpected error is 2. The workflow reads 2 (and 127, an old install without
this command) as "go on": a pre-review never holds a round.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from typing import Any, Dict, List, Optional, Tuple

#: The title prefix of the pre-review thread. The post-review thread is
#: ``리뷰 보고 — <issue>`` (improv-worker-v2 review-report-thread).
TITLE_PREFIX = "사전 리뷰 — "

#: The marker line a request carries, one per plan revision.
MARKER = "요청 표식: pre-review rev {rev}"

PHASES = ("plan", "approval", "manual")

PHASE_TEXT = {
    "plan": "계획 결정(plan 대기) 직전",
    "approval": "코딩 승인 게이트 직전",
    "manual": "사용자 요청(세션 헤더의 리뷰 요청 버튼)",
}

#: How many messages back the marker is looked for: one page of the newest.
SCAN = 200

#: A plan step's detail is cut to this many characters in the request.
DETAIL_MAX = 300


class Outcome:
    """What the command did, as the one line it prints."""

    def __init__(self, status: str, why: str, **extra: Any) -> None:
        self.status = status
        self.why = why
        self.extra = extra

    def line(self) -> str:
        return f"{self.status}: {self.why}"

    def to_dict(self) -> Dict[str, Any]:
        return {"status": self.status, "why": self.why, **self.extra}


def _json_env(name: str) -> Any:
    raw = os.environ.get(name) or ""
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def reviewer_from_env() -> str:
    """The reviewer the run settled on: ``data.pre_review.reviewer``
    (``CFLOW_DATA_PRE_REVIEW``, a bound ``reviewer-ensure`` report)."""
    value = _json_env("CFLOW_DATA_PRE_REVIEW")
    if isinstance(value, dict):
        return str(value.get("reviewer") or "").strip()
    return ""


def issue_from_env() -> str:
    """The round's issue: ``data.claim.issue``, else the start input."""
    claim = _json_env("CFLOW_DATA_CLAIM")
    if isinstance(claim, dict) and claim.get("issue"):
        return str(claim["issue"]).strip()
    return (os.environ.get("CFLOW_IN_ISSUE") or "").strip()


def thread_title(issue: str, session: str) -> str:
    return TITLE_PREFIX + (issue or session)


def read_plan(session: str, path: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], str]:
    """(the session's plan document, why there is none). Read-only, like the
    plan-waiting gate: the probe never changes what the user is looking at."""
    if path is None:
        from .gates import plan_waiting

        path = plan_waiting.db_path()
    if not path:
        return None, "no plan database"
    try:
        uri = "file:{}?mode=ro".format(path.replace("?", "%3f").replace("#", "%23"))
        db = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        return None, f"cannot open the plan database ({exc})"
    try:
        row = db.execute("SELECT revision, doc FROM plans WHERE session = ?", (session,)).fetchone()
    except sqlite3.Error as exc:
        return None, f"cannot read the plans table ({exc})"
    finally:
        db.close()
    if row is None:
        return None, f"session {session!r} has no plan"
    try:
        doc = json.loads(row[1] or "{}")
    except ValueError as exc:
        return None, f"the plan is not JSON ({exc})"
    if not isinstance(doc, dict):
        return None, "the plan is not an object"
    doc.setdefault("revision", row[0])
    return doc, ""


def _clip(text: str, limit: int = DETAIL_MAX) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _step_lines(steps: List[Dict[str, Any]], depth: int = 0) -> List[str]:
    out: List[str] = []
    pad = "  " * depth
    for st in steps or []:
        if not isinstance(st, dict):
            continue
        sid = st.get("id") or ""
        title = st.get("title") or ""
        if st.get("kind") == "decision":
            choice = ((st.get("result") or {}).get("choice")) or "미결정"
            out.append(f"{pad}- 결정 `{sid}` {title} → **{choice}**")
        else:
            out.append(f"{pad}- `{sid}` {title}")
            if st.get("detail"):
                out.append(f"{pad}  {_clip(st['detail'])}")
        out.extend(_step_lines(st.get("children") or [], depth + 1))
    return out


def request_text(*, reviewer: str, session: str, issue: str, phase: str,
                 plan: Optional[Dict[str, Any]], rev: Any) -> str:
    """The message the reviewer is typed: the plan and what is asked."""
    lines = [f"@{reviewer} 사전 리뷰 요청 — {PHASE_TEXT.get(phase, phase)}", ""]
    lines.append(f"이슈: `{issue or '-'}` · 세션: `{session}` · plan rev {rev}")
    if plan:
        if plan.get("title"):
            lines += ["", f"**계획**: {plan['title']}"]
        if plan.get("goal"):
            lines.append(_clip(plan["goal"], 800))
        steps = _step_lines(plan.get("steps") or [])
        if steps:
            lines += ["", "**단계·결정**", *steps]
    else:
        lines += ["", "계획 패널을 읽지 못했다. 이슈 기록과 쓰레드의 앞 글을 근거로 본다."]
    lines += [
        "",
        "**요청**: 코드를 쓰기 전의 계획을 읽고 결함·빠진 범위·위험·더 단순한 대안을 "
        f"이 쓰레드에 `@{session}`로 답한다. 근거는 이슈(`claunch beads show {issue or '<이슈>'}`)"
        "와 저장소의 현재 코드다. 코드 수정·커밋·이슈 생성은 하지 않는다. "
        "답을 기다리지 않고 런은 진행한다 — 구현 시작 때 워커가 이 쓰레드의 의견을 읽고 "
        "반영 여부를 보고한다.",
        "",
        MARKER.format(rev=rev),
    ]
    return "\n".join(lines)


def find_thread(client, session: str, title: str) -> Optional[Dict[str, Any]]:
    """The newest open thread of ``session`` titled ``title``. A closed one
    is not reused: a new request opens a new thread."""
    import urllib.parse

    res = client.get("/api/threads?" + urllib.parse.urlencode({"session": session, "closed": "0"}))
    best = None
    for t in (res or {}).get("threads") or []:
        if not isinstance(t, dict):
            continue
        if t.get("session") != session or t.get("title") != title:
            continue
        if t.get("status") not in (None, "open"):
            continue
        if best is None or str(t.get("updated_at") or "") > str(best.get("updated_at") or ""):
            best = t
    return best


def already_requested(client, tid: str, rev: Any) -> bool:
    """Has this thread a request for plan revision ``rev`` already?"""
    marker = MARKER.format(rev=rev)
    res = client.get(f"/api/threads/{tid}?before=0&limit={SCAN}")
    return any(marker in str((m or {}).get("body") or "")
               for m in (res or {}).get("messages") or [])


def run(*, session: str, reviewer: str, issue: str, phase: str, client=None,
        plan_path: Optional[str] = None) -> Outcome:
    if not session:
        return Outcome("skipped", "no session: CLAUNCH_SESSION is unset and --session was not given")
    if not reviewer:
        return Outcome("skipped", "no reviewer: reviewer-ensure reported none "
                                  "(data.pre_review.reviewer is empty)")
    if reviewer == session:
        return Outcome("skipped", f"the reviewer {reviewer!r} is this session")
    plan, why_no_plan = read_plan(session, plan_path)
    rev = (plan or {}).get("revision", "?")
    from . import daemon_client

    if client is None:
        client = daemon_client.connect()
    if client is None:
        return Outcome("failed", "no daemon answered")
    # The thread writes are ``session``'s (claunch-ra1vt): the daemon judges
    # an actor by its header before a body ``session``, so a caller that names
    # another session with --session is not read as the shell's own session.
    # With no session there is nothing to declare: an empty ``agent`` header
    # would read as the person anyway and leave a declaration that disagrees
    # with the judgement (claunch-ra1vt.1), so the header stays unset.
    from .daemon import actors

    if session:
        client.actor = actors.header_value(actors.AGENT, session)
    title = thread_title(issue, session)
    try:
        thread = find_thread(client, session, title)
        opened = False
        if thread is None:
            first = (f"이 쓰레드는 `{issue or session}`의 사전 리뷰(계획 단계) 자리다. "
                     "구현 뒤 리뷰는 `리뷰 보고 —` 쓰레드에 따로 모인다.")
            # Muted for the person (claunch-1a6ol): the workflow opens it by
            # rote; the reviewer's @user and the run's asks still notify.
            res = client.post("/api/threads", {"session": session, "title": title, "text": first,
                                               "muted": True})
            thread = (res or {}).get("thread") or {}
            if not thread.get("id"):
                return Outcome("failed", f"the thread could not be opened ({(res or {}).get('error') or res})")
            opened = True
        tid = thread["id"]
        guests = {g.get("session") for g in thread.get("guests") or [] if isinstance(g, dict)}
        invited = False
        if reviewer not in guests:
            res = client.post(f"/api/threads/{tid}/guests", {"session": session, "guest": reviewer})
            if (res or {}).get("error"):
                return Outcome("failed", f"invite {reviewer!r} into {tid}: {res['error']}",
                               thread=tid, opened=opened)
            invited = True
        if phase != "manual" and plan is not None and already_requested(client, tid, rev):
            return Outcome("skipped", f"plan rev {rev} was already sent to review in {tid}",
                           thread=tid, opened=opened, invited=invited, rev=rev)
        text = request_text(reviewer=reviewer, session=session, issue=issue, phase=phase,
                            plan=plan, rev=rev)
        res = client.post(f"/api/threads/{tid}/messages", {"session": session, "text": text})
        if (res or {}).get("error"):
            return Outcome("failed", f"post into {tid}: {res['error']}", thread=tid,
                           opened=opened, invited=invited)
    except daemon_client.DaemonClientError as exc:
        # A refusal (404 for a reviewer that is no session here, 403) or an
        # unreachable daemon is a reason the probe reports, not a crash.
        return Outcome("failed", f"daemon: {exc}")
    plan_note = "" if plan is not None else f" (plan unread: {why_no_plan})"
    return Outcome("posted", f"plan rev {rev} sent to @{reviewer} in {tid}{plan_note}",
                   thread=tid, opened=opened, invited=invited, rev=rev, reviewer=reviewer)


def main(argv: Optional[List[str]] = None, args: Optional[argparse.Namespace] = None) -> int:
    if args is None:
        parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
        add_arguments(parser)
        args = parser.parse_args(argv)
    try:
        out = run(session=(args.session or os.environ.get("CLAUNCH_SESSION") or "").strip(),
                  reviewer=(args.reviewer or reviewer_from_env()).strip(),
                  issue=(args.issue or issue_from_env()).strip(),
                  phase=args.phase)
    except Exception as exc:  # noqa: BLE001 -- the probe's "cannot tell"
        print(f"error: {exc.__class__.__name__}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(out.to_dict(), ensure_ascii=False) if args.json else out.line())
    return 0


def add_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("--phase", choices=PHASES, required=True,
                   help="where the request is made: 'plan' before plan-wait, 'approval' before "
                        "the coding-approval gate, 'manual' from the session header's button "
                        "(always posts)")
    p.add_argument("--session", help="the run's driver (default: $CLAUNCH_SESSION)")
    p.add_argument("--reviewer", help="the reviewer's session name (default: "
                                      "$CFLOW_DATA_PRE_REVIEW's reviewer)")
    p.add_argument("--issue", help="the round's issue (default: $CFLOW_DATA_CLAIM's issue, "
                                   "else $CFLOW_IN_ISSUE)")
    p.add_argument("--json", action="store_true", help="print the outcome as JSON")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
