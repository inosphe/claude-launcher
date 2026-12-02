"""Collectors: daemon API reads -> ledger events (the Query side's writer).

Every source is polled on its own cadence (claunch-al7b9.1 replaces polling
with a subscription). Each collector is incremental where the source lets it
be: threads by ``updated_at``, transcripts by ``last_output_at``, QA by the
rail's counters, so a cycle reads only what changed.

Source -> event mapping (the decision sources are the ones that end on the
main timeline; claunch-al7b9 D1):

=================  ========  ===============================================
source             kind      key
=================  ========  ===============================================
gate (cflow v2)    decision  gate:<registry key>
qa                 decision  qa:<question id>
thread ask         decision  ask:<thread>:<seq>
kill request       decision  kill:<id>          (display only, D3 Q5)
spawn request      decision  spawn:<id>         (display only)
restart request    decision  restart:<id>       (display only)
plan waiting       decision  plan:<session>     (display only)
wrapup unresolved  decision  wrapup:<session>   (display only)
thread message     report    tmsg:<thread>:<seq>   (agent) / user (user's)
person's message   user      umsg:<thread>:<seq>   state open until an agent
                                                   writes after it (5cijd.27)
guest's message    report    gmsg:<thread>:<seq>   on the WRITER's session,
                                                   the owner in the payload
                                                   (5cijd.32)
transcript text    report    say:<session>:<seq>
flow nudge         report    nudge:<id>
session start/end  life      life:<session>:start|end
landing transition landing   land:<run>:<issue>:<status>:<ts>
test window span   span      win:<grant>:<wait|hold>
=================  ========  ===============================================

``landing`` and ``span`` are the two kinds added for claunch-mlarx: a
leader's landing-queue state transition, and one session's wait for or hold
of the machine's test window. Both are lane marks, not decisions -- nobody
answers them.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from .client import DaemonClient, DaemonError
from .ledger import Ledger

log = logging.getLogger("timeline.collect")

#: How long a mesh's roster read by the ``meshes`` collector is kept when the
#: mesh's index row has not moved, in seconds (claunch-wj2xp). Which members
#: are current changes with their sessions' lifecycle, which the row does
#: not carry; ten runs of the 60 s slow loop bound that staleness.
MESH_ROSTER_MAX_AGE = 600.0

#: Sessions with no activity for longer than this are not read at all.
SESSION_HORIZON = timedelta(days=14)
#: Seconds the fast collectors wait between passes (claunch-0ephi.11: was 5).
#: ``Collector.kick`` wakes the wait early, so a command or a thread read is
#: still re-read at once; the timer is the bound for everything else.
COLLECT_INTERVAL = 30.0
#: Passes of the session collector between full reads. A pass that sends a
#: ``changed_since`` cursor only receives changed rows, which cannot reveal a
#: row that changed in a way no stamp records (or one that left the
#: listing), so every this many passes reads the whole list again.
FULL_SESSION_REFRESH = 20
#: Rows of the registry's open-gate list read for ``gates()``'s ``seen`` set.
#: The answer is 798,408 B over 239 open gates at 2026-12-02; the limit is
#: only there to bound a pathological registry, and a pass that hits it does
#: not close anything.
GATE_OPEN_LIMIT = 5000
#: The session list read. The state is spelled here, not left to the route's
#: default: tests/test_session_list_state_calls.py holds every in-tree list
#: read to naming it (claunch-0ephi.9).
SESSIONS_PATH = "/api/sessions?fields=timeline&state=all"
#: Most issue summaries one batch read asks for. The daemon caps a batch at
#: ``api.ISSUE_BATCH_MAX`` (100); 80 is also the per-pass fetch bound below,
#: so a pass normally asks once.
ISSUE_BATCH = 80
#: Issues ``board()`` fetches in one pass (claunch-0ephi.12). The remainder
#: is picked up by the next pass: a cold collector must not read a whole
#: board at once.
BOARD_FETCH_LIMIT = 80
#: Seconds a fetched issue record is reused before ``board()`` reads it again.
ISSUE_CACHE_AGE = 600.0
#: How ``gates()`` closes a decision the registry's open list no longer names.
GATE_STALE_CLOSER = "게이트 목록에 없음 (닫힘 시점 미기록)"
#: How ``window()`` names a grant-less wait that did not run into the
#: ceiling. ``end`` carries the raw value into ``payload["end"]``; this is
#: only what the title says, and the rest of the timeline is Korean
#: (claunch-d4klf.1). A reason missing here is shown as its raw ``end``.
GRANTLESS_END_LABEL = {
    "reaped": "회수됨",
    "disconnected": "연결 끊김",
    "cancelled": "취소됨",
    "unreported": "사유 미기록",
}
#: Transcript records read per session per refresh.
TRANSCRIPT_PAGE = 120
#: Sessions whose transcript is read in one cycle (the rest wait a cycle).
TRANSCRIPTS_PER_CYCLE = 6
#: Leader runs whose journal is read for landing transitions per cycle. A
#: leader's journal is large; the slow pass already bounds how often.
LANDING_RUNS_PER_CYCLE = 6
#: The window history kept by the daemon (``window.HISTORY_RETENTION_DAYS``).
WINDOW_DAYS = 7
#: Rows of the window history read per cycle (newest first). This TRUNCATES:
#: a 24-hour span of the ledger is ~1,846 rows, so the timeline draws the
#: newest 400 and nothing says the rest exist. The page's give-up count
#: therefore cannot be reconciled against a 24-hour `no_grant_ends` total --
#: compare it with the same newest-400 slice instead (claunch-d4klf.1 review).
WINDOW_HISTORY_LIMIT = 400


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def norm_t(value: Any) -> Optional[str]:
    """Any daemon timestamp (ISO with offset, 'Z', epoch float) -> 'YYYY-MM-DDTHH:MM:SSZ'."""
    if value is None or value == "":
        return None
    try:
        if isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(float(value), tz=timezone.utc)
        else:
            s = str(value).strip().replace("Z", "+00:00")
            # nanosecond fractions (beads) -> microseconds
            if "." in s:
                head, rest = s.split(".", 1)
                frac = "".join(ch for ch in rest if ch.isdigit())
                tz = rest[len(frac):]
                s = f"{head}.{frac[:6]}{tz}"
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OSError, OverflowError):
        return None


def _gate_deadline(card: dict) -> Dict[str, Any]:
    """``{"deadline": <ISO>}`` from a v2 gate card's ``closes_at``, else ``{}``.

    The rail writes ``closes_at`` in epoch seconds; ``projection``
    ``decision_words`` parses ISO, so it is normalized here rather than
    handed on raw (claunch-pgsuo.1). A card without the key -- every card a
    kind other than a v2 gate writes -- adds nothing to the payload."""
    iso = norm_t(card.get("closes_at")) if isinstance(card, dict) else None
    return {} if iso is None else {"deadline": iso}


def session_category(s: dict) -> str:
    """The daemon's seven partitions (daemon/session.py session_category), from the API row."""
    if s.get("archived_at"):
        return "archived"
    if s.get("status") == "exited":
        if s.get("held_at"):
            return "delayed" if s.get("delayed_at") else "hold"
        if s.get("failed_at"):
            return "failed"
        return "paused" if s.get("paused_at") else "killed"
    return "running"


#: cflow v2 run states that mean the workflow has not finished.
RUN_ACTIVE = ("running", "waiting_approval")


def thread_author(m: dict) -> tuple:
    """Who wrote thread message ``m``: ``("user" | "agent" | "guest", guest)``,
    or ``(None, "")`` for a daemon notice. The same split as the context
    summary's ``daemon/ctxsum_events.thread_events`` (user, agent, and any other
    author a session whose name is ``m["guest"]``); tests/test_timeline.py
    holds the two together (claunch-5cijd.32)."""
    kind, author = m.get("kind") or "message", m.get("author")
    if kind in ("system", "dispatch") or author == "system":
        return None, ""
    if author in ("user", "agent"):
        return author, ""
    return "guest", str(m.get("guest") or "")


def first_line(text: Any, n: int = 140) -> str:
    s = str(text or "").strip().splitlines()
    return (s[0] if s else "")[:n]


#: Node journals read per gates pass: the first passes meet the whole backlog
#: of closed gates, newest first; the rest are read on the passes after.
GATE_HOW_PER_PASS = 20
HUMAN_BY = ("user", "web", "cli", "human")
WHY = {"timeout": "기한 초과로 취소됨 (응답 없음)",
       "par settled (race)": "병렬 갈래가 먼저 끝나 취소됨"}


def how_closed(events: List[dict]) -> Optional[tuple]:
    """(state, closer) from one gate instance's journal events, or None."""
    for e in events:
        if e.get("event") == "ask_answered":
            by = str(e.get("by") or "")
            human = by in HUMAN_BY or e.get("channel") == "human"
            return ("user" if human else "other",
                    f"응답: {e.get('decision') or '?'} ({by or '주체 미기록'})")
        if e.get("event") == "selected":
            by = str(e.get("by") or "")
            return ("user" if by in HUMAN_BY else "other",
                    f"선택: {e.get('option') or '?'} ({by or '주체 미기록'})")
    for e in events:
        if e.get("event") == "left":
            if e.get("outcome") == "cancelled":
                why = str(e.get("why") or "")
                return "other", WHY.get(why, f"취소됨 ({why or '이유 미기록'})")
            return "other", f"진행됨 ({e.get('outcome') or 'ok'}, 응답 주체 미기록)"
    return None


class Collector:
    def __init__(self, client: DaemonClient, ledger: Ledger) -> None:
        self.c = client
        self.l = ledger
        self.status: Dict[str, Dict[str, Any]] = {}
        self._thread_seen: Dict[str, str] = {}
        self._qa_seen: Dict[str, Any] = {}
        self._tx_seen: Dict[str, str] = {}
        self._tx_queue: List[str] = []
        self._sessions: Dict[str, dict] = {}
        self._gate_how: Dict[str, Optional[tuple]] = {}  # gate key -> (state, closer) from its run
        self.kick = asyncio.Event()  # set by the command side: re-read now
        # The session list cursor (claunch-0ephi.11): None -- a fresh
        # collector, i.e. every restart -- reads the whole list, and a pass
        # only advances it after that pass was read successfully.
        self._changed_since: Optional[str] = None
        self._session_passes = 0
        # The mesh index and rosters between runs (`meshes`, claunch-wj2xp).
        self._mesh_stamp = ""
        self._mesh_rows: Dict[str, dict] = {}
        self._mesh_rosters: Dict[str, tuple] = {}  # name -> (monotonic, rows)

    # -- bookkeeping ---------------------------------------------------------
    def _ok(self, name: str, n: int = 0) -> None:
        self.status[name] = {"ok": True, "at": now_iso(), "changed": n}

    def _fail(self, name: str, exc: Exception) -> None:
        self.status[name] = {"ok": False, "at": now_iso(), "error": str(exc)[:300]}
        log.warning("collector %s failed: %s", name, exc)

    async def _run(self, name: str, fn) -> None:
        try:
            n = await fn()
            self._ok(name, n or 0)
        except DaemonError as exc:
            self._fail(name, exc)
        except Exception as exc:  # a collector bug must not stop the others
            log.exception("collector %s crashed", name)
            self._fail(name, exc)

    # -- sessions ------------------------------------------------------------
    async def sessions(self) -> int:
        # The ``timeline`` preset carries every key this document reads
        # (daemon/session_listing.py). Every session: which ones are kept is
        # decided below (the horizon, open decisions), not by a list filter
        # (claunch-pxir7.4).
        #
        # A pass after the first sends ``changed_since`` (claunch-0ephi.11):
        # the daemon keeps only sessions whose own stamps moved at or after
        # that instant, so a quiet pass reads changed rows instead of all
        # ~2,900. The cursor is the pass's start, never a row's stamp, so a
        # row that changes while this answer is being built is still in the
        # next one. Arriving rows are merged into the map rather than
        # replacing it -- the other collectors read ``self._sessions`` as the
        # set of sessions to look at -- and every FULL_SESSION_REFRESH passes
        # the whole list is read again to catch what no stamp records and to
        # drop rows that left the listing.
        started_at = now_iso()
        since = None
        if self._session_passes % FULL_SESSION_REFRESH:
            since = self._changed_since
        self._session_passes += 1
        # The state is spelled in the request this file makes, not left to the
        # route's default (see SESSIONS_PATH).
        path = SESSIONS_PATH
        if since:
            path += "&changed_since=" + quote(since, safe="")
        data = await self.c.get(path)
        runs = (await self.c.get("/api/cflow2/runs")).get("runs") or []
        active_runs: Dict[str, dict] = {}
        for r in runs:
            if r.get("status") in RUN_ACTIVE and r.get("session"):
                active_runs[r["session"]] = {"workflow": r.get("workflow"), "status": r.get("status")}
        horizon = datetime.now(timezone.utc) - SESSION_HORIZON
        pinned = self.l.open_decision_sessions()
        rows, refs, n = [], [], 0
        # A full pass is the whole listing, so it rebuilds the map: a session
        # that left the listing must leave the map too. Only a partial pass
        # merges -- its answer carries the changed rows, not the set.
        keep: Dict[str, dict] = {} if since is None else dict(self._sessions)
        for s in data.get("sessions") or []:
            name = s.get("name")
            if not name:
                continue
            stamps = [norm_t(s.get(k)) for k in ("created_at", "last_activity_at", "exited_at",
                                                 "last_output_at", "last_input_at")]
            stamps = [x for x in stamps if x]
            latest = max(stamps) if stamps else None
            alive = s.get("status") not in ("exited",)
            if not alive and name not in pinned and (not latest or latest < horizon.strftime("%Y-%m-%dT%H:%M:%SZ")):
                keep.pop(name, None)
                continue
            doc = {
                "name": name, "status": s.get("status"), "cwd": s.get("cwd"),
                "project": s.get("project"), "issue": s.get("issue"), "parent": s.get("parent"),
                "role": s.get("role"), "created_at": norm_t(s.get("created_at")),
                "exited_at": norm_t(s.get("exited_at")), "archived_at": norm_t(s.get("archived_at")),
                "last_activity_at": norm_t(s.get("last_activity_at")),
                "last_output_at": norm_t(s.get("last_output_at")),
                # ``task_line`` is the preset's first line of the task; a
                # full row (an older daemon) carries ``task`` itself.
                "task": first_line(s.get("task_line") or s.get("task"), 200),
                "branch": s.get("branch"),
                "harness": s.get("harness"), "category": session_category(s),
                "run": active_runs.get(name),
            }
            keep[name] = doc
            refs.append((name, doc))
            if doc["created_at"]:
                rows.append({"key": f"life:{name}:start", "kind": "life", "source": "session",
                             "session": name, "t": doc["created_at"],
                             "title": f"{name} 시작", "body": doc["task"] or "",
                             "payload": {"parent": doc["parent"], "role": doc["role"]}})
            end = doc["exited_at"] if not alive else None
            if end:
                rows.append({"key": f"life:{name}:end", "kind": "life", "source": "session",
                             "session": name, "t": end, "title": f"{name} 종료",
                             "payload": {"status": doc["status"]}})
        self._sessions = keep
        # One locked batch on the writer thread: a per-row ``put_ref`` held the
        # loop for every session on a full pass (claunch-0ephi.11 review).
        await self.l.a_put_refs("sessions", refs)
        n += await self.l.a_upsert_events(rows)
        self._changed_since = started_at
        return n

    # -- cflow v2 gates ------------------------------------------------------
    async def gate_how(self, g: dict) -> Optional[tuple]:
        """How a gate the registry closed as 'resolved' really closed, read from
        its node's journal (/api/cflow2/node): the registry writes 'resolved'
        for every gate that left the run's waiting list, so an answer and a
        deadline that cancelled an unanswered question looked the same
        (th-43d76f 2026-11-10). None when the journal does not say."""
        card = g.get("card") or {}
        inst = str(card.get("instance") or (g.get("item") if "@" in str(g.get("item") or "") else "") or "")
        if not inst or not g.get("cwd") or not g.get("scope"):
            return None
        try:
            doc = await self.c.get("/api/cflow2/node", cwd=g["cwd"], scope=g["scope"],
                                   node=inst.rsplit("@", 1)[0])
        except DaemonError:
            return None
        return how_closed([e for e in (doc or {}).get("journal") or [] if e.get("instance") == inst])

    async def gates(self) -> int:
        data = await self.c.get("/api/gates", state="all", limit=3000)
        rows = []
        budget = GATE_HOW_PER_PASS
        for g in sorted(data.get("gates") or [], key=lambda x: -(x.get("closed_at") or 0)):
            card = g.get("card") or {}
            closed = norm_t(g.get("closed_at"))
            reason = g.get("close_reason") or ""
            state = "open" if not closed else "other"
            closer = None
            if closed:
                closer = {"resolved": "런의 대기 목록에서 빠짐 (경로 미기록)", "run ended": "run 종료",
                          "session archived": "세션 보관", "session removed": "세션 제거"
                          }.get(reason, reason or "닫힘")
                key = g.get("key")
                if reason == "resolved":
                    if key not in self._gate_how and budget > 0:
                        budget -= 1
                        self._gate_how[key] = await self.gate_how(g)
                    how = self._gate_how.get(key)
                    if how:
                        state, closer = how
            rows.append({
                "key": f"gate:{g.get('key')}", "kind": "decision", "source": "gate",
                "session": g.get("session") or "",
                "t": norm_t(g.get("opened_at")) or norm_t(g.get("recorded_at")) or now_iso(),
                "t_close": closed, "state": state, "closer": closer,
                "title": card.get("label") or g.get("label") or g.get("kind") or "gate",
                "body": card.get("prompt_md") or card.get("prompt") or card.get("question") or "",
                "payload": {"gate_kind": g.get("kind"), "card": card, "cwd": g.get("cwd"),
                            "scope": g.get("scope"), "workflow": g.get("workflow"),
                            "item": g.get("item"), "run_id": g.get("run_id"),
                            # when the window this gate sits in closes
                            # (claunch-pgsuo.1). ``projection.decision_words``
                            # raises ``expiring`` from this top-level key, so
                            # a v2 person gate can finally read as about to
                            # close instead of as one that waits forever.
                            # ``card.closes_at`` is epoch seconds from the
                            # rail; the projection parses ISO, so convert.
                            **_gate_deadline(card)},
            })
        n = await self.l.a_upsert_events(rows)
        # A gate the registry no longer lists as open has closed -- often
        # between two collector passes, or while the collector was stopped.
        # The ``seen`` set is read from ``state=open`` itself, not from the
        # ``state=all`` pass above: open gates sort last in that answer
        # (``closed_at`` desc, and they have none) and the 3,000-row cap cuts
        # them (2026-12-02: 42 open in a 5,000-row ``all`` read against 239 in
        # ``state=open``). Closing on the truncated read would close live
        # gates. A pass whose open read hits its own limit closes nothing.
        open_rows = (await self.c.get("/api/gates", state="open",
                                      limit=GATE_OPEN_LIMIT)).get("gates") or []
        if len(open_rows) < GATE_OPEN_LIMIT:
            seen = {f"gate:{g.get('key')}" for g in open_rows}
            n += await self.l.a_close_missing("gate", seen, now_iso(), GATE_STALE_CLOSER)
        return n

    # -- approval requests (display only in phase 1) -------------------------
    async def requests(self) -> int:
        # The moment this pass reads the daemon's request lists. A request
        # reopened or created after it was never in this read, so
        # close_missing must not close it (claunch-rcl3h: a dashboard answer
        # reopening a restart request lost this race and the next press saw
        # a row the pass had just closed).
        since = await self.l.a_now()
        rows = []
        kills = (await self.c.get("/api/kill-requests")).get("requests") or []
        for r in kills:
            st = r.get("status")
            state = "open" if st == "pending" else ("user" if r.get("decided_by") in ("web", "user", "cli") else "other")
            rows.append({
                "key": f"kill:{r['id']}", "kind": "decision", "source": "kill",
                "session": r.get("target") or r.get("session") or "",
                "t": norm_t(r.get("requested_at")) or now_iso(),
                "t_close": norm_t(r.get("decided_at")) if state != "open" else None,
                "state": state, "closer": None if state == "open" else f"{st} ({r.get('decided_by') or '주체 미기록'})",
                "title": f"kill 승인 요청: {r.get('target')}", "body": r.get("reason") or "",
                "payload": {"requester": r.get("session"), "force": r.get("force"), "status": st,
                            "target_role": r.get("target_role")},
            })
        spawns = (await self.c.get("/api/spawn-requests")).get("requests") or []
        for r in spawns:
            st = r.get("status")
            spec = r.get("spec") or {}
            state = "open" if st == "pending" else ("user" if r.get("decided_by") in ("web", "user", "cli") else "other")
            rows.append({
                "key": f"spawn:{r['id']}", "kind": "decision", "source": "spawn",
                "session": r.get("session") or "",
                "t": norm_t(r.get("requested_at")) or now_iso(),
                "t_close": norm_t(r.get("decided_at")) if state != "open" else None,
                "state": state, "closer": None if state == "open" else f"{st} ({r.get('decided_by') or '주체 미기록'})",
                "title": f"{r.get('kind') or 'spawn'} 승인 요청: {spec.get('name') or spec.get('handle') or ''}",
                "body": (r.get("reason") or "") + ("\n\n" + spec.get("task", "") if spec.get("task") else ""),
                "payload": {"deadline": r.get("deadline"), "spec": {k: spec.get(k) for k in ("name", "handle", "role", "workflow")}, "status": st,
                            "kind": r.get("kind"), "scope": r.get("scope"), "target": r.get("target")},
            })
        # An agent's request to adopt a session as its child (claunch-v5cav.2.1).
        # The daemon's adopt gate has no timer: the row carries no deadline, so
        # the card reads 「마감 없음」. ``moving`` is the approved request while
        # the reparent runs; it is still open until the daemon settles it.
        adopts = (await self.c.get("/api/adopt-requests")).get("requests") or []
        for r in adopts:
            st = r.get("status")
            state = "open" if st in ("pending", "moving") else ("user" if r.get("decided_by") in ("web", "user", "cli") else "other")
            rows.append({
                "key": f"adopt:{r['id']}", "kind": "decision", "source": "adopt",
                "session": r.get("target") or r.get("session") or "",
                "t": norm_t(r.get("requested_at")) or now_iso(),
                "t_close": norm_t(r.get("decided_at")) if state != "open" else None,
                "state": state, "closer": None if state == "open" else f"{st} ({r.get('decided_by') or '주체 미기록'})",
                "title": f"adopt 승인 요청: {r.get('session')} → {r.get('target')}", "body": r.get("reason") or "",
                "payload": {"requester": r.get("session"), "status": st,
                            "target_role": r.get("target_role"), "target_parent": r.get("target_parent")},
            })
        rr = (await self.c.get("/api/daemon/restart-request")).get("request")
        if isinstance(rr, dict) and rr:
            rid = rr.get("id") or rr.get("requested_at") or "current"
            st = rr.get("status") or "pending"
            rows.append({
                "key": f"restart:{rid}", "kind": "decision", "source": "restart",
                "session": rr.get("session") or "", "t": norm_t(rr.get("requested_at")) or now_iso(),
                "state": "open" if st == "pending" else "other", "closer": None if st == "pending" else st,
                "title": "데몬 재기동 승인 요청", "body": rr.get("reason") or "",
                "payload": {"deadline": rr.get("deadline"), "status": st},
            })
        nudges = (await self.c.get("/api/flow-nudges")).get("requests") or []
        for r in nudges:
            rows.append({
                "key": f"nudge:{r['id']}", "kind": "report", "source": "nudge",
                "session": r.get("session") or "", "t": norm_t(r.get("opened")) or now_iso(),
                "title": (f"런 시작 실패 ({r.get('workflow') or '?'})"
                          if r.get("kind") == "start-failure"
                          else "사람 응답 재촉 (flow_nudge)"),
                "body": r.get("message") or "",
                "payload": {"items": r.get("items"), "status": r.get("status")},
            })
        n = await self.l.a_upsert_events(rows)
        # A request the daemon no longer lists is not waiting any more. The
        # restart slot holds one request and empties once it is carried out,
        # so without this every earlier restart request stayed open, and its
        # button would have answered whichever request holds the slot now.
        for source, closer in (("kill", "kill 요청 목록에서 사라짐 (주체 미기록)"),
                               ("spawn", "spawn 요청 목록에서 사라짐 (주체 미기록)"),
                               ("adopt", "adopt 요청 목록에서 사라짐 (주체 미기록)"),
                               ("restart", "재기동 요청 슬롯에서 사라짐 (주체 미기록)")):
            seen = {r["key"] for r in rows if r["source"] == source and r["state"] == "open"}
            n += await self.l.a_close_missing(source, seen, now_iso(), closer, since)
        return n

    # -- QA ------------------------------------------------------------------
    async def qa(self) -> int:
        rail = (await self.c.get("/api/qa/rail")).get("sessions") or {}
        rows = []
        for session, info in rail.items():
            sig = (info.get("total"), info.get("unresolved"), info.get("agent_seq"),
                   tuple((w.get("id"), w.get("revision"), w.get("status")) for w in info.get("waiting") or []))
            if self._qa_seen.get(session) == sig:
                continue
            if session not in self._sessions and not info.get("unresolved"):
                self._qa_seen[session] = sig
                continue
            doc = await self.c.get("/api/qa", session=session)
            for q in doc.get("questions") or []:
                st = q.get("status")
                ans = q.get("answer") or {}
                if st in ("open", "stale"):
                    state, closer, tc = "open", None, None
                elif ans:
                    state, closer = "user", f"사용자 답변 ({st})"
                    tc = norm_t(ans.get("at")) or norm_t(q.get("updated_at"))
                else:
                    state, closer, tc = "other", st or "닫힘", norm_t(q.get("updated_at"))
                rows.append({
                    "key": f"qa:{q['id']}", "kind": "decision", "source": "qa", "session": session,
                    "t": norm_t(q.get("created_at")) or now_iso(), "t_close": tc,
                    "state": state, "closer": closer, "title": q.get("title") or q["id"],
                    "body": q.get("body") or "",
                    "payload": {"id": q["id"], "options": q.get("options") or [],
                                "multi": q.get("multi"), "revision": q.get("revision"),
                                "rediscuss": q.get("rediscuss"), "status": st, "answer": ans,
                                "thread": q.get("thread")},
                })
            self._qa_seen[session] = sig
        return await self.l.a_upsert_events(rows)

    # -- threads -------------------------------------------------------------
    async def threads(self) -> int:
        idx = await self.c.get("/api/threads/index")
        horizon = (datetime.now(timezone.utc) - SESSION_HORIZON).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = []
        todo = []
        for t in idx.get("threads") or []:
            up = norm_t(t.get("updated_at")) or ""
            if up < horizon:
                continue
            # the person's read position moves without touching updated_at, so
            # it is part of what this pass looks at (th-e526d4)
            seen = f"{up}#{t.get('user_read') or 0}"
            if self._thread_seen.get(t["id"]) == seen:
                continue
            todo.append((t, up, seen))
        for t, up, seen in todo[:60]:  # bound one cycle; the rest come next cycle
            doc = await self.c.get(f"/api/threads/{t['id']}")
            td = doc.get("thread") or {}
            title = t.get("title") or t["id"]
            msgs = doc.get("messages") or []
            # Thread reports as decisions (th-4c735a 2026-11-10, tier 2): in each
            # run of agent messages between two user messages, the LAST one is a
            # decision -- the person is to read it. It closes when the person
            # writes in the thread after it (state user), when the thread is
            # closed (other), by 「읽음 처리」 in the timeline (thread.ack, user),
            # or when the person reads that far in the dashboard's thread panel
            # (th-e526d4: user_read).
            closed = (t.get("status") or td.get("status")) == "closed"
            uread = int(td.get("user_read") or t.get("user_read") or 0)
            # the moment a report closed is the first read that COVERED it, not
            # the latest one: user_read_at follows every re-read, and using it
            # moved a past report's t_close when the person came back to the
            # thread. A single first-read time is no better -- a report written
            # after that read would close before it existed -- so the store
            # keeps one row per read position (claunch-ue1q6.3.1).
            reads = sorted(((int(r.get("seq") or 0), norm_t(r.get("at")))
                            for r in (td.get("user_reads") or []) if norm_t(r.get("at"))),
                           key=lambda r: r[0])
            latest_read_at = norm_t(td.get("user_read_at") or t.get("user_read_at"))

            def read_at(seq):
                """When the person's reading first reached message ``seq``: the
                earliest logged read at or past it. A database written before
                the read log has one pair, the latest -- fall back to it."""
                for pos, at in reads:
                    if pos >= seq:
                        return at
                return latest_read_at
            heads = {}
            pending = None
            for m in msgs:
                if m.get("kind") == "message" and m.get("author") == "agent":
                    pending = m
                elif m.get("kind") == "message" and m.get("author") == "user":
                    if pending is not None:
                        heads[pending.get("seq")] = ("user", norm_t(m.get("at")), "사용자가 thread에 답함")
                    pending = None
            if pending is not None:
                heads[pending.get("seq")] = (("other", up, "thread 닫힘") if closed else ("open", None, None))
            # A person's message waits on the agent until an agent writes in
            # the thread after it -- a message or an ask, any agent (the
            # mirror of the report rule above; reply_to is left out because
            # most answers carry none: claunch-5cijd.27, plan d27). The first
            # such write closes it ('agent'); a closed thread closes the rest.
            answered: Dict[Any, Optional[str]] = {}
            nxt: Optional[str] = None
            for m in reversed(msgs):
                if m.get("author") == "agent" and m.get("kind") in ("message", "ask"):
                    nxt = norm_t(m.get("at")) or up
                elif m.get("kind") == "message" and m.get("author") == "user":
                    answered[m.get("seq")] = nxt
            for m in msgs:
                kind = m.get("kind")
                author = m.get("author")
                at = norm_t(m.get("at")) or up
                base = {"session": t.get("session") or "", "t": at,
                        "payload": {"thread": t["id"], "thread_title": title, "seq": m.get("seq"),
                                    "author": author}}
                if kind == "ask" and author == "agent":
                    data = m.get("data") or {}
                    ans = data.get("answer") or {}
                    base["payload"].update({"ask_type": data.get("type", "text"),
                                            "choices": data.get("choices") or [], "answer": ans})
                    rows.append({**base, "key": f"ask:{t['id']}:{m['seq']}", "kind": "decision",
                                 "source": "ask", "title": f"[{title}] " + first_line(m.get("body"), 100),
                                 "body": m.get("body") or "",
                                 "state": "user" if ans.get("at") else "open",
                                 "t_close": norm_t(ans.get("at")),
                                 "closer": "사용자 답변" if ans.get("at") else None})
                elif kind == "message" and author == "agent":
                    head = heads.get(m.get("seq"))
                    row = {**base, "key": f"tmsg:{t['id']}:{m['seq']}", "kind": "report",
                           "source": "thread", "title": f"[{title}]", "body": m.get("body") or ""}
                    if head:
                        state, t_close, closer = head
                        if state == "open" and m.get("seq") is not None and uread >= int(m["seq"]):
                            # the person read this far in the dashboard's
                            # thread panel: the report has been read, at the
                            # moment a read first covered it (th-e526d4,
                            # claunch-ue1q6.3.1)
                            state, t_close, closer = ("user", read_at(int(m["seq"])) or up,
                                                      "사용자가 thread를 읽음")
                        row.update({"kind": "decision", "state": state, "t_close": t_close,
                                    "closer": closer,
                                    "title": f"[{title}] " + first_line(m.get("body"), 100)})
                    rows.append(row)
                elif kind == "message" and thread_author(m)[0] == "guest":
                    # a guest's message (claunch-5cijd.32): on the session that
                    # wrote it -- its activity is that session's -- with the
                    # thread's owner beside it. It answers nobody: the person's
                    # message waits on the owner's agent (claunch-5cijd.27).
                    by = thread_author(m)[1]
                    if by:
                        base["session"] = by
                        base["payload"].update({"guest": by, "owner": t.get("session") or ""})
                        rows.append({**base, "key": f"gmsg:{t['id']}:{m['seq']}", "kind": "report",
                                     "source": "thread", "title": f"[{title}] {by}",
                                     "body": m.get("body") or ""})
                elif kind == "message" and author == "user":
                    reply = answered.get(m.get("seq"))
                    state, t_close, closer = (
                        ("agent", reply, "에이전트가 thread에 답함") if reply
                        else ("other", up, "thread 닫힘") if closed
                        else ("open", None, None))
                    rows.append({**base, "key": f"umsg:{t['id']}:{m['seq']}", "kind": "user",
                                 "source": "thread", "title": f"[{title}] 사용자",
                                 "body": m.get("body") or "", "state": state,
                                 "t_close": t_close, "closer": closer})
            self._thread_seen[t["id"]] = seen
        return await self.l.a_upsert_events(rows)

    # -- transcripts: what the agent said to the user ------------------------
    async def transcripts(self) -> int:
        for name, s in self._sessions.items():
            mark = s.get("last_output_at") or s.get("last_activity_at") or ""
            if mark and self._tx_seen.get(name) != mark and name not in self._tx_queue:
                self._tx_queue.append(name)
        # newest activity first
        self._tx_queue.sort(key=lambda n: (self._sessions.get(n) or {}).get("last_output_at") or "",
                            reverse=True)
        batch, self._tx_queue = self._tx_queue[:TRANSCRIPTS_PER_CYCLE], self._tx_queue[TRANSCRIPTS_PER_CYCLE:]
        rows = []
        for name in batch:
            s = self._sessions.get(name) or {}
            try:
                doc = await self.c.get(f"/api/sessions/{name}/transcript", limit=TRANSCRIPT_PAGE)
            except DaemonError as exc:
                if exc.status in (404, 409, 410):
                    self._tx_seen[name] = s.get("last_output_at") or ""
                    continue
                raise
            for rec in doc.get("records") or []:
                if rec.get("role") != "assistant" or rec.get("sidechain"):
                    continue
                text = "\n".join(b.get("text") or "" for b in rec.get("blocks") or []
                                 if b.get("type") == "text").strip()
                if not text:
                    continue
                rows.append({"key": f"say:{name}:{rec.get('seq')}", "kind": "report",
                             "source": "transcript", "session": name,
                             "t": norm_t(rec.get("ts")) or now_iso(),
                             "title": first_line(text, 120), "body": text,
                             "payload": {"seq": rec.get("seq")}})
            self._tx_seen[name] = s.get("last_output_at") or s.get("last_activity_at") or ""
        return await self.l.a_upsert_events(rows)

    # -- plan / wrapup (display only) ----------------------------------------
    async def plan_wrapup(self) -> int:
        rows = []
        seen = set()
        plan = (await self.c.get("/api/plan/rail")).get("sessions") or {}
        for session, p in plan.items():
            waiting = int(p.get("waiting_decisions") or 0)
            if not waiting:
                continue
            key = f"plan:{session}:{p.get('revision')}"
            seen.add(key)
            prev = self.l.event(key)
            rows.append({"key": key, "kind": "decision", "source": "plan", "session": session,
                         "t": prev["t"] if prev else (norm_t(p.get("updated_at")) or now_iso()),
                         "state": "open", "title": f"plan 결정 {waiting}건: {p.get('title') or ''}",
                         "body": "", "payload": {"issue": p.get("issue"), "waiting": waiting,
                                                 "revision": p.get("revision")}})
        wr = (await self.c.get("/api/wrapup/rail")).get("sessions") or {}
        for session, w in wr.items():
            un = int(w.get("unresolved") or 0)
            if not un:
                continue
            key = f"wrapup:{session}"
            seen.add(key)
            prev = self.l.event(key)
            counts = w.get("counts") or {}
            rows.append({"key": key, "kind": "decision", "source": "wrapup", "session": session,
                         "t": prev["t"] if prev else (norm_t(w.get("updated_at")) or now_iso()),
                         "state": "open",
                         "title": "wrapup 검토 " + ", ".join(f"{k} {v}" for k, v in counts.items() if v),
                         "body": "", "payload": {"counts": counts}})
        n = await self.l.a_upsert_events(rows)
        n += await self.l.a_close_missing("plan", seen, now_iso(), "plan 결정 해소 (주체 미기록)")
        n += await self.l.a_close_missing("wrapup", seen, now_iso(), "wrapup 해소 (주체 미기록)")
        return n

    # -- board, categories, meshes (slow) ------------------------------------
    async def board(self) -> int:
        """A session's issue and its ancestors, in batches (claunch-0ephi.12).

        Each pass reads up to :data:`BOARD_FETCH_LIMIT` issues in ONE batch
        request instead of one ``GET /api/beads/<id>`` each. The per-issue
        route also reads comments, family and reports, none of which this
        collector keeps, and a pass of 80 of them was 80 requests.

        The bound and the ``parent`` recursion are unchanged: a pass asks for
        at most the bound and follows each answer's parent on the next loop,
        so the next pass picks up whatever did not fit. A batch answer's
        ``missing`` list is "no board has it" (recorded for
        :data:`ISSUE_CACHE_AGE` so it is not asked again); anything else that
        did not come back is retried on the next pass rather than recorded.
        """
        issues = self.l.refs("issues")
        want = {s.get("issue") for s in self._sessions.values() if s.get("issue")}
        n = 0
        seen = set()
        fetched = 0
        while want and fetched < BOARD_FETCH_LIMIT:
            batch: List[str] = []
            while want and fetched + len(batch) < BOARD_FETCH_LIMIT:
                iid = want.pop()
                if iid in seen:
                    continue
                seen.add(iid)
                cached = issues.get(iid)
                if cached and cached.get("_at", 0) > time.time() - ISSUE_CACHE_AGE:
                    if cached.get("parent"):
                        want.add(cached["parent"])
                    continue
                batch.append(iid)
            if not batch:
                break
            doc = await self.c.get("/api/beads/issues", ids=",".join(batch))
            found = {i.get("id"): i for i in doc.get("issues") or [] if i.get("id")}
            missing = set(doc.get("missing") or [])
            for iid in batch:
                i = found.get(iid)
                if i is None:
                    if iid in missing:
                        self.l.put_ref("issues", iid, {
                            "id": iid, "missing": True, "_at": time.time()})
                    continue
                fetched += 1
                rec = {"id": iid, "title": i.get("title"), "status": i.get("status"),
                       "parent": i.get("parent"), "priority": i.get("priority"),
                       "workspace": i.get("workspace"),
                       "updated_at": norm_t(i.get("updated_at")), "_at": time.time()}
                self.l.put_ref("issues", iid, rec)
                n += 1
                if rec["parent"]:
                    want.add(rec["parent"])
        return n

    async def issue_links(self) -> int:
        """Which issues each session works on (link / assignee / task; not created_by).

        The daemon's fleet view tags every issue with the sessions it matches and
        why (``daemon/beads.py`` fleet_view, ``via``). ``created_by`` alone is not
        work on the issue -- a leader files dozens -- so it is left out. Used to
        put one session's issues on one lane group (th-4c735a 2026-11-10).
        """
        if time.time() - getattr(self, "_links_at", 0) < 300:
            return 0
        data = await self.c.get("/api/beads/issue-links")
        known = set(self._sessions)
        out: Dict[str, List[str]] = {}
        for iid, names in (data.get("links") or {}).items():
            kept = sorted({n for n in names or () if n in known})
            if kept:
                out[iid] = kept
        self.l.put_ref("refs", "issue_sessions", out)
        # Titles the fleet answer used to carry. One batch summary read for
        # the linked issues the board collector has not fetched yet; these
        # records carry ``_at: 0`` so ``board()`` still refreshes them when
        # it reaches them (the old ``from_fleet`` seed did the same).
        issues = self.l.refs("issues")
        want = [iid for iid in out if iid not in issues]
        for start in range(0, len(want), ISSUE_BATCH):
            chunk = want[start:start + ISSUE_BATCH]
            doc = await self.c.get("/api/beads/issues", ids=",".join(chunk))
            for i in doc.get("issues") or []:
                iid = i.get("id")
                if not iid:
                    continue
                self.l.put_ref("issues", iid, {
                    "id": iid, "title": i.get("title"), "status": i.get("status"),
                    "parent": i.get("parent"), "priority": i.get("priority"),
                    "workspace": i.get("workspace"),
                    "updated_at": norm_t(i.get("updated_at")),
                    "_at": 0, "from_fleet": True,
                })
        self._links_at = time.time()
        return len(out)

    async def categories(self) -> int:
        issues = self.l.refs("issues")
        workspaces = sorted({i.get("workspace") for i in issues.values() if i.get("workspace")})
        assign: Dict[str, dict] = {}
        for ws in workspaces:
            try:
                tree = await self.c.get("/api/category", workspace=ws)
            except DaemonError:
                continue
            nodes = {n["id"]: n for n in tree.get("nodes") or []}

            def path(nid):
                out = []
                while nid and nid in nodes and len(out) < 8:
                    out.append(nodes[nid]["label"])
                    nid = nodes[nid].get("parent_id")
                return list(reversed(out))

            for nid, node in nodes.items():
                try:
                    items = await self.c.get(f"/api/category/nodes/{nid}/items", workspace=ws)
                except DaemonError:
                    continue
                for it in items.get("items") or []:
                    key = f"{it.get('kind')}:{it.get('ref') or it.get('id') or it.get('item')}"
                    assign[key] = {"node": nid, "label": node["label"], "path": path(nid),
                                   "workspace": ws}
        self.l.put_ref("refs", "categories", assign)
        return len(assign)

    async def meshes(self) -> int:
        """Every mesh's current roster, read incrementally (claunch-wj2xp).

        The mesh list is an index now: one row per mesh and a ``stamp``.
        This keeps the index and each mesh's roster between runs, sends the
        stamp back as ``since`` so only the meshes that changed come back,
        and reads a roster (``/api/mesh/<name>/members``, a page at a time)
        only for a mesh whose row changed or whose roster was read more than
        :data:`MESH_ROSTER_MAX_AGE` ago -- the members' lifecycle (which of
        them are current) moves without the row moving. It used to read the
        whole fleet's rosters and member graphs in one answer every run:
        29.5 MB on the daemon that measured it.
        """
        data = await self.c.get("/api/mesh", since=self._mesh_stamp or None)
        if not data.get("partial"):
            self._mesh_rows = {}
        for name in data.get("removed") or []:
            self._mesh_rows.pop(name, None)
            self._mesh_rosters.pop(name, None)
        changed = set()
        for row in data.get("meshes") or []:
            self._mesh_rows[row["name"]] = row
            changed.add(row["name"])
        for name in list(self._mesh_rosters):
            if name not in self._mesh_rows:
                del self._mesh_rosters[name]
        now = time.monotonic()
        for name in self._mesh_rows:
            held = self._mesh_rosters.get(name)
            if held is not None and name not in changed and now - held[0] < MESH_ROSTER_MAX_AGE:
                continue
            try:
                rows = await self._mesh_roster(name)
            except DaemonError as exc:
                if exc.status in (400, 404):
                    continue  # gone between the index and the roster read
                raise
            self._mesh_rosters[name] = (now, rows)
        self._mesh_stamp = data.get("stamp") or ""
        out = []
        for name, m in self._mesh_rows.items():
            members = (self._mesh_rosters.get(name) or (0, []))[1]
            out.append({"name": m.get("name"), "project": m.get("project"),
                        "members": [{"session": x.get("session"), "handle": x.get("handle"),
                                     "role": x.get("role"), "parent": x.get("parent"),
                                     "joined_at": norm_t(x.get("joined_at"))}
                                    for x in members]})
        self.l.put_ref("refs", "meshes", out)
        self.l.put_ref("refs", "relay", data.get("relay") or {})
        projects = await self.c.get("/api/projects")
        self.l.put_ref("refs", "projects", [p.get("name") for p in projects.get("projects") or []])
        return len(out)

    async def _mesh_roster(self, name: str) -> List[dict]:
        """``name``'s current members, every page of them, one request after
        another."""
        from urllib.parse import quote

        rows: List[dict] = []
        cursor = None
        while True:
            page = await self.c.get(f"/api/mesh/{quote(name, safe='@')}/members",
                                    cursor=cursor)
            rows.extend(page.get("members") or [])
            cursor = page.get("next_cursor")
            if not cursor:
                return rows

    # -- landing queue (leader merges) ---------------------------------------
    def leader_sessions(self) -> set:
        """The sessions a mesh roster gives the ``leader`` role.

        Read from the ledger's roster the ``meshes`` collector wrote, so this
        collector does not poll ``/api/mesh`` itself. Empty when the roster has
        not been read yet -- :meth:`landing` then falls back to the run's
        workflow name.
        """
        out = set()
        for m in self.l.ref("meshes", []) or []:
            for mem in m.get("members") or []:
                if mem.get("role") == "leader" and mem.get("session"):
                    out.add(mem["session"])
        return out

    async def landing(self) -> int:
        """The leader's landing queue as state transitions (claunch-mlarx).

        A leader's ``landing:`` collection is where a worker's merge request
        waits (``improv-common.yaml`` ``landing-queue``). The queue's current
        records say what is waiting *now*; what the page must draw is *when*
        each record entered each status, and only the run journal keeps that
        (``collection_pushed`` / ``collection_set`` / ``collection_removed``,
        each stamped with the run's own clock). So this reads the journal of
        the leader runs, one record per transition.

        Which runs are read: the active ones driven by a session the mesh
        roster calls ``leader``. When the roster is empty (the ``meshes``
        collector has not run yet) a run whose workflow names a leader is
        read instead -- the fallback is the workflow, not a guess at a role.

        The record key is ``land:<run>:<issue>:<status>:<ts>``, so two
        records of one issue (waiting then landed) are two events and one
        issue's history is one prefix. ``session`` is the leader's, so the
        marks land on the leader's lane.
        """
        runs = (await self.c.get("/api/cflow2/runs")).get("runs") or []
        leaders = self.leader_sessions()
        todo = []
        for r in runs:
            if not r.get("session"):
                continue
            if leaders:
                if r["session"] not in leaders:
                    continue
            elif "leader" not in str(r.get("workflow") or ""):
                continue
            # A leader's run can be ``done`` and still hold a landing queue
            # (it finished a round, not the session): its waiting merges are
            # exactly what the person asked to see, so the run's status is not
            # a filter here -- the queue's records are.
            todo.append(r)
        rows = []
        for r in todo[:LANDING_RUNS_PER_CYCLE]:
            try:
                doc = await self.c.get("/api/cflow2/run", cwd=r.get("cwd"), scope=r.get("scope"))
            except DaemonError:
                continue
            items = ((doc.get("collections") or {}).get("landing") or {}).get("items") or []
            journal = [e for e in doc.get("journal") or []
                       if e.get("collection") == "landing"
                       and e.get("event") in ("collection_pushed", "collection_set",
                                              "collection_removed")]
            for e in journal:
                ts = norm_t(e.get("ts"))
                issue = e.get("key")
                if not ts or not issue:
                    continue
                ev = e.get("event")
                rec = e.get("item") if ev == "collection_pushed" else (e.get("before") or {})
                fields = e.get("fields") or {}
                # The key must be stable across reads: the journal tail slides,
                # so an ordinal would re-key the same transition every cycle
                # and duplicate it. The writer's own epoch stamp is what the
                # collection records carry (``at``; microsecond resolution),
                # and it survives the tail moving.
                stamp = e.get("at")
                if stamp is None:
                    stamp = rec.get("at")
                stamp_s = (f"{float(stamp):.6f}" if isinstance(stamp, (int, float))
                           else (str(stamp) if stamp else ts))
                if ev == "collection_pushed":
                    status = str((e.get("item") or {}).get("status") or "requested")
                elif ev == "collection_set":
                    status = str(fields.get("status") or "")
                    if not status:
                        continue
                else:
                    status = "removed"
                note = fields.get("note")
                if note is None and ev == "collection_pushed":
                    note = (e.get("item") or {}).get("note")
                pr = (e.get("item") or {}).get("pr_number") or fields.get("pr_number")
                body = " · ".join(str(x) for x in (
                    f"PR #{pr}" if pr else "", note or "") if x)
                rows.append({
                    "key": f"land:{r.get('run') or r.get('scope')}:{issue}:{status}:{stamp_s}",
                    "kind": "landing", "source": "landing", "session": r["session"],
                    "t": ts, "title": f"착지 {status}: {issue}", "body": body,
                    "payload": {"issue": issue, "status": status, "by": e.get("by"),
                                "principal": e.get("principal"), "run": r.get("run"),
                                "scope": r.get("scope"), "workflow": r.get("workflow"),
                                "branch": (rec.get("branch")),
                                "tip": (rec.get("tip") or fields.get("tip")),
                                "pr_url": (rec.get("pr_url") or fields.get("pr_url")),
                                "pr_number": pr, "note": note},
                })
            # A record whose only trace is its current status (the journal
            # tail rolled past it) still gets one mark, at its ``since``.
            seen = {x["payload"]["issue"] for x in rows if x["session"] == r["session"]}
            for rec in items:
                issue = rec.get("issue")
                status = rec.get("status")
                since = norm_t(rec.get("since"))
                if not issue or not status or not since or issue in seen:
                    continue
                rows.append({
                    "key": f"land:{r.get('run') or r.get('scope')}:{issue}:{status}:{since}:cur",
                    "kind": "landing", "source": "landing", "session": r["session"],
                    "t": since, "title": f"착지 {status}: {issue}",
                    "body": str(rec.get("note") or ""),
                    "payload": {"issue": issue, "status": status, "by": rec.get("by"),
                                "run": r.get("run"), "scope": r.get("scope"),
                                "workflow": r.get("workflow"), "branch": rec.get("branch"),
                                "tip": rec.get("tip"), "pr_url": rec.get("pr_url"),
                                "pr_number": rec.get("pr_number"), "note": rec.get("note"),
                                "from_record": True},
                })
        return await self.l.a_upsert_events(rows)

    # -- the machine's test window -------------------------------------------
    async def window(self) -> int:
        """Every session's test-run wait and hold as spans (claunch-mlarx).

        ``daemon/window.py`` arbitrates one machine-wide window: a run
        requests it, waits, then holds it while pytest runs. Two intervals
        per run are what the page must show -- the wait
        (``requested_at`` -> ``acquired_at``) and the hold
        (``acquired_at`` -> ``ended_at``) -- so each becomes one ``span``
        event, open (no ``t_close``) while it is still going.

        Both live state and the kept log are read: ``/api/window`` is the
        holders and the queue *now* (their ends are not written yet), and
        ``/api/window/history`` is every finished run of the last 7 days.
        The history is the record; the live read keeps the spans of runs in
        flight visible while they are still open.

        Lane: the run's ``session`` when it names one, else its
        ``requested_by`` -- a delayed sweep carries no session but is the
        leader's, and attributing it to nothing would hide exactly the waits
        that block everyone else.
        """
        live = await self.c.get("/api/window")
        hist = await self.c.get("/api/window/history", days=WINDOW_DAYS,
                                limit=WINDOW_HISTORY_LIMIT)
        rows = []
        for h in hist.get("entries") or []:
            gid = h.get("grant_id")
            who = h.get("session") or h.get("requested_by") or ""
            req = norm_t(h.get("requested_at"))
            acq = norm_t(h.get("acquired_at"))
            end = norm_t(h.get("ended_at"))
            label = str(h.get("label") or "")
            cls = h.get("cls")
            if req and acq:
                rows.append({
                    "key": f"win:{gid}:wait", "kind": "span", "source": "window",
                    "session": who, "t": req, "t_close": acq, "state": "done",
                    "title": f"{cls} 창 대기", "body": label,
                    "payload": {"phase": "wait", "cls": cls, "grant": gid,
                                "workers": h.get("workers"), "end": h.get("end")},
                })
            elif req and not acq:  # never got the window
                # Only a wait that ran into the ceiling is a give-up
                # (claunch-d4klf.1). The other grant-less ends are recorded
                # per reason, so a row that was reaped mid-wait must not be
                # drawn as the session giving up. The page draws every class
                # on one canvas, so the count a reader adds up here is the
                # `no_grant_ends["timeout"]` of an UNFILTERED `window
                # history` -- not the per-class `gave_up_waiting`.
                #
                # `grantless` is what tells the page this row's `end` is a
                # WAIT reason (claunch-d4klf.1 review). A grant-acquired wait
                # (the branch above) carries `end` too, but there it is why
                # the HOLD ended -- `released`, which the page must not draw
                # as if the session had ended its wait. Without the flag the
                # page's endLabel painted `released` on nearly every row it
                # reads, because grant-acquired waits outnumber grant-less
                # ones by roughly two orders of magnitude in the window this
                # collector reads.
                #
                # No count is pinned here: the ledger moves, so a number
                # written down stops reproducing within the hour (this one
                # was corrected twice for that). To measure it, take the
                # newest WINDOW_HISTORY_LIMIT rows of window-history.jsonl
                # and compare `acquired_at` set against unset.
                #
                # The flag is added rather than dropping `end` from the
                # granted branch. The ledger comment at the top of this
                # module (GRANTLESS_END_LABEL) and claunch-d4klf.1's record
                # both say the raw value stays in `payload["end"]` so a
                # script reading it sees what the ledger said -- deleting it
                # to suit the screen would break that. The flag tells the
                # page which population the value belongs to; `end` keeps
                # carrying the raw form.
                reason = h.get("end") or "unreported"
                gave_up = reason == "timeout"
                rows.append({
                    "key": f"win:{gid}:wait", "kind": "span", "source": "window",
                    "session": who, "t": req, "t_close": end or req, "state": "done",
                    "title": f"{cls} 창 대기 "
                             + ("포기" if gave_up else GRANTLESS_END_LABEL.get(reason, reason)),
                    "body": label,
                    "payload": {"phase": "wait", "cls": cls, "grant": gid,
                                "grantless": True, "gave_up": gave_up, "end": reason},
                })
            if acq:
                rows.append({
                    "key": f"win:{gid}:hold", "kind": "span", "source": "window",
                    "session": who, "t": acq, "t_close": end, "state": "done" if end else "open",
                    "title": f"{cls} 창 점유", "body": label,
                    "payload": {"phase": "hold", "cls": cls, "grant": gid,
                                "workers": h.get("workers"), "end": h.get("end"),
                                "result": (h.get("result") or {}).get("outcome")},
                })
        for holder in live.get("holders") or []:
            gid = holder.get("grant_id")
            who = holder.get("session") or holder.get("requested_by") or ""
            req = norm_t(holder.get("requested_at"))
            acq = norm_t(holder.get("acquired_at"))
            label = str(holder.get("label") or "")
            cls = holder.get("cls")
            if req and acq and req != acq:
                rows.append({"key": f"win:{gid}:wait", "kind": "span", "source": "window",
                             "session": who, "t": req, "t_close": acq, "state": "done",
                             "title": f"{cls} 창 대기", "body": label,
                             "payload": {"phase": "wait", "cls": cls, "grant": gid,
                                         "workers": holder.get("workers"), "live": True}})
            if acq:
                rows.append({"key": f"win:{gid}:hold", "kind": "span", "source": "window",
                             "session": who, "t": acq, "t_close": None, "state": "open",
                             "title": f"{cls} 창 점유 (진행 중)", "body": label,
                             "payload": {"phase": "hold", "cls": cls, "grant": gid,
                                         "workers": holder.get("workers"), "live": True}})
        for q in live.get("queue") or []:
            gid = q.get("grant_id")
            who = q.get("session") or q.get("requested_by") or ""
            enq = norm_t(q.get("enqueued_at"))
            label = str(q.get("label") or "")
            cls = q.get("cls")
            if enq:
                rows.append({"key": f"win:{gid}:wait", "kind": "span", "source": "window",
                             "session": who, "t": enq, "t_close": None, "state": "open",
                             "title": f"{cls} 창 대기열", "body": label,
                             "payload": {"phase": "wait", "cls": cls, "grant": gid,
                                         "workers": q.get("requested"), "queued": True}})
        return await self.l.a_upsert_events(rows)

    # -- loops ---------------------------------------------------------------
    async def run(self) -> None:
        fast = [("sessions", self.sessions), ("gates", self.gates), ("requests", self.requests),
                ("qa", self.qa), ("threads", self.threads), ("transcripts", self.transcripts)]
        slow = [("plan_wrapup", self.plan_wrapup), ("issue_links", self.issue_links), ("board", self.board),
                ("meshes", self.meshes), ("categories", self.categories),
                ("landing", self.landing), ("window", self.window)]
        last_slow = 0.0
        while True:
            # Cleared *before* the pass, so a kick that arrives while a pass
            # is in flight is not swallowed by the next wait (claunch-0ephi.11):
            # the wait below then returns at once and another pass starts.
            self.kick.clear()
            for name, fn in fast:
                await self._run(name, fn)
            if time.time() - last_slow > 60:
                for name, fn in slow:
                    await self._run(name, fn)
                last_slow = time.time()
            try:
                # The timer is the bound on how late a change no kick names
                # (an agent's answer, a run ending) reaches the ledger; a
                # command's own read (``h_cmd``) and a thread mark-read kick.
                await asyncio.wait_for(self.kick.wait(), timeout=COLLECT_INTERVAL)
            except asyncio.TimeoutError:
                pass
