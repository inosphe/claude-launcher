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
transcript text    report    say:<session>:<seq>
flow nudge         report    nudge:<id>
session start/end  life      life:<session>:start|end
=================  ========  ===============================================
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from .client import DaemonClient, DaemonError
from .ledger import Ledger

log = logging.getLogger("timeline.collect")

#: Sessions with no activity for longer than this are not read at all.
SESSION_HORIZON = timedelta(days=14)
#: Transcript records read per session per refresh.
TRANSCRIPT_PAGE = 120
#: Sessions whose transcript is read in one cycle (the rest wait a cycle).
TRANSCRIPTS_PER_CYCLE = 6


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
        data = await self.c.get("/api/sessions")
        runs = (await self.c.get("/api/cflow2/runs")).get("runs") or []
        active_runs: Dict[str, dict] = {}
        for r in runs:
            if r.get("status") in RUN_ACTIVE and r.get("session"):
                active_runs[r["session"]] = {"workflow": r.get("workflow"), "status": r.get("status")}
        horizon = datetime.now(timezone.utc) - SESSION_HORIZON
        with self.l.lock:  # sessions an open decision still waits on are kept past the horizon
            pinned = {r[0] for r in self.l.db.execute(
                "SELECT DISTINCT session FROM events WHERE kind='decision' AND state='open'")}
        rows, n = [], 0
        keep = {}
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
                continue
            doc = {
                "name": name, "status": s.get("status"), "cwd": s.get("cwd"),
                "project": s.get("project"), "issue": s.get("issue"), "parent": s.get("parent"),
                "role": s.get("role"), "created_at": norm_t(s.get("created_at")),
                "exited_at": norm_t(s.get("exited_at")), "archived_at": norm_t(s.get("archived_at")),
                "last_activity_at": norm_t(s.get("last_activity_at")),
                "last_output_at": norm_t(s.get("last_output_at")),
                "task": first_line(s.get("task"), 200), "branch": s.get("branch"),
                "harness": s.get("harness"), "category": session_category(s),
                "run": active_runs.get(name),
            }
            keep[name] = doc
            self.l.put_ref("sessions", name, doc)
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
        n += self.l.upsert_events(rows)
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
        return self.l.upsert_events(rows)

    # -- approval requests (display only in phase 1) -------------------------
    async def requests(self) -> int:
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
                "title": "사람 응답 재촉 (flow_nudge)", "body": r.get("message") or "",
                "payload": {"items": r.get("items"), "status": r.get("status")},
            })
        n = self.l.upsert_events(rows)
        # A request the daemon no longer lists is not waiting any more. The
        # restart slot holds one request and empties once it is carried out,
        # so without this every earlier restart request stayed open, and its
        # button would have answered whichever request holds the slot now.
        for source, closer in (("kill", "kill 요청 목록에서 사라짐 (주체 미기록)"),
                               ("spawn", "spawn 요청 목록에서 사라짐 (주체 미기록)"),
                               ("restart", "재기동 요청 슬롯에서 사라짐 (주체 미기록)")):
            seen = {r["key"] for r in rows if r["source"] == source and r["state"] == "open"}
            n += self.l.close_missing(source, seen, now_iso(), closer)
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
        return self.l.upsert_events(rows)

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
            if self._thread_seen.get(t["id"]) == up:
                continue
            todo.append((t, up))
        for t, up in todo[:60]:  # bound one cycle; the rest come next cycle
            doc = await self.c.get(f"/api/threads/{t['id']}")
            title = t.get("title") or t["id"]
            msgs = doc.get("messages") or []
            # Thread reports as decisions (th-4c735a 2026-11-10, tier 2): in each
            # run of agent messages between two user messages, the LAST one is a
            # decision -- the person is to read it. It closes when the person
            # writes in the thread after it (state user), when the thread is
            # closed (other), or by 「읽음 처리」 in the timeline (thread.ack, user).
            # The earlier messages of the run stay reports.
            closed = (t.get("status") or doc.get("status")) == "closed"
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
                        row.update({"kind": "decision", "state": head[0], "t_close": head[1],
                                    "closer": head[2],
                                    "title": f"[{title}] " + first_line(m.get("body"), 100)})
                    rows.append(row)
                elif kind == "message" and author == "user":
                    rows.append({**base, "key": f"umsg:{t['id']}:{m['seq']}", "kind": "user",
                                 "source": "thread", "title": f"[{title}] 사용자",
                                 "body": m.get("body") or ""})
            self._thread_seen[t["id"]] = up
        return self.l.upsert_events(rows)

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
        return self.l.upsert_events(rows)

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
        n = self.l.upsert_events(rows)
        n += self.l.close_missing("plan", seen, now_iso(), "plan 결정 해소 (주체 미기록)")
        n += self.l.close_missing("wrapup", seen, now_iso(), "wrapup 해소 (주체 미기록)")
        return n

    # -- board, categories, meshes (slow) ------------------------------------
    async def board(self) -> int:
        issues = self.l.refs("issues")
        want = {s.get("issue") for s in self._sessions.values() if s.get("issue")}
        n = 0
        seen = set()
        fetched = 0
        while want and fetched < 80:
            iid = want.pop()
            if iid in seen:
                continue
            seen.add(iid)
            cached = issues.get(iid)
            if cached and cached.get("_at", 0) > time.time() - 600:
                if cached.get("parent"):
                    want.add(cached["parent"])
                continue
            try:
                doc = await self.c.get(f"/api/beads/{iid}")
            except DaemonError as exc:
                if exc.status == 404:
                    self.l.put_ref("issues", iid, {"id": iid, "missing": True, "_at": time.time()})
                    continue
                raise
            fetched += 1
            i = doc.get("issue") or {}
            rec = {"id": iid, "title": i.get("title"), "status": i.get("status"),
                   "parent": i.get("parent"), "priority": i.get("priority"),
                   "workspace": doc.get("workspace"), "updated_at": norm_t(i.get("updated_at")),
                   "_at": time.time()}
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
        data = await self.c.get("/api/beads")
        known = set(self._sessions)
        out: Dict[str, List[str]] = {}
        meta: Dict[str, dict] = {}
        for b in data.get("boards") or []:
            for i in b.get("issues") or []:
                names = []
                for t in i.get("sessions") or []:
                    via = t.get("via")
                    via = set(via) if isinstance(via, list) else {via}
                    if via - {"created_by"} and t.get("name") in known:
                        names.append(t["name"])
                if names:
                    out[i["id"]] = sorted(set(names))
                    meta[i["id"]] = {"title": i.get("title"), "status": i.get("status")}
        self.l.put_ref("refs", "issue_sessions", out)
        issues = self.l.refs("issues")
        for iid, m in meta.items():  # titles for issues the board collector has not fetched
            if iid not in issues:
                self.l.put_ref("issues", iid, {"id": iid, "title": m["title"], "status": m["status"],
                                               "parent": None, "_at": 0, "from_fleet": True})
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
        data = await self.c.get("/api/mesh")
        out = []
        for m in data.get("meshes") or []:
            out.append({"name": m.get("name"), "project": m.get("project"),
                        "members": [{"session": x.get("session"), "handle": x.get("handle"),
                                     "role": x.get("role"), "parent": x.get("parent"),
                                     "joined_at": norm_t(x.get("joined_at"))}
                                    for x in m.get("members") or []]})
        self.l.put_ref("refs", "meshes", out)
        self.l.put_ref("refs", "relay", data.get("relay") or {})
        projects = await self.c.get("/api/projects")
        self.l.put_ref("refs", "projects", [p.get("name") for p in projects.get("projects") or []])
        return len(out)

    # -- loops ---------------------------------------------------------------
    async def run(self) -> None:
        fast = [("sessions", self.sessions), ("gates", self.gates), ("requests", self.requests),
                ("qa", self.qa), ("threads", self.threads), ("transcripts", self.transcripts)]
        slow = [("plan_wrapup", self.plan_wrapup), ("issue_links", self.issue_links), ("board", self.board),
                ("meshes", self.meshes), ("categories", self.categories)]
        last_slow = 0.0
        while True:
            for name, fn in fast:
                await self._run(name, fn)
            if time.time() - last_slow > 60:
                for name, fn in slow:
                    await self._run(name, fn)
                last_slow = time.time()
            self.kick.clear()
            try:
                await asyncio.wait_for(self.kick.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass
