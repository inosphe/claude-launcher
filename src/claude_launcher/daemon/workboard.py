"""The work board (claunch-7oy1d): open epics and their progress events.

Rows are the top-level beads issues (epics, or a session tree when the work
has no issue on the board). Each row carries a list of ``events``: every
element a person watches on a piece of work -- the sessions on it and their
state, the child issues, the thread messages, the plan, the mesh messages,
the gates and nudges that wait on a person, and the pins a session put on
the issue as its interest -- plus the row's ``issue_edges`` for the flow
graph the page draws (time left to right, related work in bands).

Each row also carries its activity dispersion: ``first_activity_at``,
``last_activity_at``, ``activity_span`` (seconds), ``active_days`` (UTC days
with events) and ``activity_count`` (events with a timestamp). The page uses
them to keep recent or long-running recurring rows (and always pinned rows
or rows with a user decision) visible while hiding stale one-off rows.

An open issue an agent session filed (``created_by`` is a session name) that
belongs to no row -- unassigned, not in progress, under no row -- rides the
creating session's event as ``created_issues``, so the page shows it inside
that session's flow and detail card.

Wait relations come from beads ``blocks`` edges (``from`` waits on ``to``).
An issue event carries its open blockers (``waits_on``) and active waiters
(``waiters``, ``waiter_count``): ``waiting`` is true when it waits on some
issue, ``sync`` when it waits on two or more, and ``bottleneck`` when two or
more issues wait on it. A closed or deferred issue and a closed blocker drop
out of the waits. The row lists ``waits`` (with ``to_in_row`` so the page
knows which wait edges have both ends on the canvas) and its
``bottlenecks``; ``counts.waiting`` and ``counts.bottlenecks`` count them.

One read, ``GET /api/workboard``, built on demand from the daemon's own
records -- the session registry, the beads boards' issue graphs, the gate
registry, the spawn/kill/adopt/restart gates, the QA store, the thread store,
the plan rail, the nudge board, the mesh log and the pin store. Nothing is
copied into a ledger and no model is called, so the answer cannot drift from
the records it is read from.

A session pins an issue with ``work_pin`` (MCP), ``claunch work pin`` (CLI)
or ``POST /api/work/pins``. A pin is a weak relation: the row it names comes
first on the board and the pin itself is an event on that row. ``assignee``
and the issue graph are not touched.

Each decision is an event on the row of the session that waits on it:

``needs_user``
    The event asks the person to decide or answer.
``parked``
    The session that waits is no longer running (held, paused, delayed,
    failed). The event is still shown, but it is not counted on the row's
    ``needs_user`` and the row does not sort ahead of a running wait.
``for_parent``
    A gate the parent session answers; ``needs_user`` is false.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from datetime import datetime, timezone
from itertools import combinations
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from aiohttp import web

from . import paths
from .work_favorites import FavoriteError, FavoriteStore
from .work_pins import PinError, PinStore

log = logging.getLogger(__name__)

#: Session categories the board reads (``session.session_category``).
#: ``archived`` and ``killed`` records are finished and not read.
RUNNING = "running"
READ_CATEGORIES = frozenset({RUNNING, "hold", "paused", "delayed", "failed"})

#: Issue statuses that mean someone is working the issue right now.
IN_PROGRESS_STATUSES = frozenset({"in_progress", "in_review", "blocked"})

#: Statuses that end a wait (the blocker or the waiter is no longer active).
WAIT_ENDED_STATUSES = frozenset({"closed", "deferred", "done", "cancelled",
                                "tombstone"})

#: Agent session names (``s1457``, ``s1433-bu``) as beads stamps them in
#: ``created_by``. A creator in the session registry also counts as an agent.
SESSION_NAME_RE = re.compile(r"^s\d+(?:[-_.][A-Za-z0-9_.-]+)?$")

#: How much of a decision's prompt rides the row.
DETAIL_CHARS = 280

#: Rows of the gate registry's open list read per answer.
GATE_LIMIT = 5000

#: Per-row caps on repeated event kinds. The counts of the whole set stay on
#: the row (``counts`` / ``progress``); the caps only bound the answer.
ISSUE_EVENT_LIMIT = 80
THREAD_EVENT_LIMIT = 40
MESSAGE_EVENT_LIMIT = 25

#: Waiters listed on an issue that others wait on (the count stays whole).
WAITERS_LIMIT = 20

#: Virtual grouping (claunch-7oy1d): session-set subsets considered per row.
GROUP_SUBSET_LIMIT = 4
#: Session sources a row's virtual group key can come from.
GROUP_SOURCES = ("creator", "thread", "working")
GROUP_MODES = ("creator", "thread", "working", "union")

#: Favorite weights in a row's cumulative sort score: a favorited row adds
#: this much, and every favorited event card in the row adds the event weight.
FAVORITE_ROW_WEIGHT = 3.0
FAVORITE_EVENT_WEIGHT = 1.0

#: Mesh log window: this many newest messages per mesh and nothing older
#: than this age.
MESH_LOG_LIMIT = 40
MESH_MAX_AGE = 86400.0

#: Decision kinds, in the words the page shows. The last six are event kinds
#: that are not decisions.
KIND_LABEL = {
    "gate": "런 게이트",
    "spawn": "생성 승인",
    "kill": "종료 승인",
    "adopt": "입양 승인",
    "restart": "재기동 승인",
    "qa": "QA 질문",
    "ask": "스레드 질문",
    "nudge": "nudge",
    "session": "세션",
    "plan": "plan",
    "issue": "일감",
    "thread": "스레드",
    "message": "메시지",
    "pin": "pin",
}

#: Within a row: pinned first, then open decisions, then by kind, newest first.
KIND_ORDER = {
    "nudge": 0, "gate": 1, "ask": 2, "qa": 3, "spawn": 4, "kill": 5, "adopt": 6,
    "restart": 7, "session": 8, "plan": 9, "issue": 10, "thread": 11,
    "message": 12, "pin": 13,
}

#: Issue statuses in the order child issues are listed (open work first).
ISSUE_STATUS_RANK = {
    "in_progress": 0, "in_review": 1, "blocked": 2, "in_ready": 3,
    "open": 4, "closed": 5,
}


def to_epoch(value: Any) -> Optional[float]:
    """Epoch seconds from an epoch number or an ISO-8601 string; None for
    anything else."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        s = str(value).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def first_line(text: Any, limit: int = 200) -> str:
    lines = str(text or "").strip().splitlines()
    return (lines[0] if lines else "")[:limit]


def excerpt(text: Any, limit: int = DETAIL_CHARS) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


# --------------------------------------------------------------------------- #
# decisions from each source
# --------------------------------------------------------------------------- #


def gate_decisions(rows: Iterable[Mapping[str, Any]]) -> List[dict]:
    """Open gate-registry rows as decisions. ``for_parent`` marks a gate the
    parent session holds (``card.held_by_parent``)."""
    out = []
    for g in rows:
        if g.get("closed_at"):
            continue
        card = g.get("card") if isinstance(g.get("card"), dict) else {}
        options = [o.get("name") for o in card.get("options") or []
                   if isinstance(o, dict) and o.get("name")]
        out.append({
            "key": f"gate:{g.get('key') or g.get('seq')}",
            "kind": "gate",
            "session": str(g.get("session") or ""),
            "title": str(g.get("label") or card.get("label") or g.get("item") or "gate"),
            "detail": excerpt(card.get("prompt")),
            "opened_at": to_epoch(g.get("opened_at")),
            "closes_at": to_epoch(card.get("closes_at")),
            "urgent": bool(card.get("urgent")),
            "options": options,
            "recommended": card.get("recommended") or None,
            "workflow": g.get("workflow") or "",
            "for_parent": bool(card.get("held_by_parent")),
        })
    return out


def request_decisions(*, spawn: Iterable[Mapping[str, Any]] = (),
                      kill: Iterable[Mapping[str, Any]] = (),
                      adopt: Iterable[Mapping[str, Any]] = (),
                      restart: Optional[Mapping[str, Any]] = None) -> List[dict]:
    """The pending approval requests. Each sits on the session that asked."""
    out = []
    for r in spawn:
        if r.get("status") != "pending":
            continue
        spec = r.get("spec") if isinstance(r.get("spec"), dict) else {}
        role = spec.get("role") or ""
        out.append({
            "key": f"spawn:{r.get('id')}", "kind": "spawn",
            "session": str(r.get("session") or ""),
            "title": "자식 세션 생성" + (f" ({role})" if role else ""),
            "detail": excerpt(r.get("reason") or spec.get("task")),
            "opened_at": to_epoch(r.get("requested_at")),
            "closes_at": to_epoch(r.get("deadline")),
            "urgent": False, "options": [], "for_parent": False,
        })
    for r in kill:
        if r.get("status") != "pending":
            continue
        out.append({
            "key": f"kill:{r.get('id')}", "kind": "kill",
            "session": str(r.get("session") or ""),
            "title": f"세션 종료: {r.get('target') or '?'}",
            "detail": excerpt(r.get("reason")),
            "opened_at": to_epoch(r.get("requested_at")),
            "closes_at": None, "urgent": False, "options": [], "for_parent": False,
        })
    for r in adopt:
        if r.get("status") not in ("pending", "moving"):
            continue
        out.append({
            "key": f"adopt:{r.get('id')}", "kind": "adopt",
            "session": str(r.get("session") or ""),
            "title": f"세션 입양: {r.get('target') or '?'}",
            "detail": excerpt(r.get("reason")),
            "opened_at": to_epoch(r.get("requested_at")),
            "closes_at": None, "urgent": False, "options": [], "for_parent": False,
        })
    if restart and restart.get("status") == "pending":
        out.append({
            "key": f"restart:{restart.get('id')}", "kind": "restart",
            "session": str(restart.get("session") or ""),
            "title": "데몬 재기동",
            "detail": excerpt(restart.get("reason")),
            "opened_at": to_epoch(restart.get("requested_at")),
            "closes_at": to_epoch(restart.get("deadline")),
            "urgent": True, "options": [], "for_parent": False,
        })
    return out


def qa_decisions(rail: Mapping[str, Any]) -> List[dict]:
    """Open QA questions (``QAStore.rail()``'s ``waiting`` lists)."""
    out = []
    for session, row in (rail or {}).items():
        for q in (row or {}).get("waiting") or []:
            out.append({
                "key": f"qa:{q.get('id')}", "kind": "qa", "session": str(session),
                "title": str(q.get("title") or "QA"),
                "detail": "답이 낡음 — 다시 답해야 함" if q.get("status") == "stale" else "",
                "opened_at": to_epoch(q.get("updated_at")),
                "closes_at": None, "urgent": False, "options": [], "for_parent": False,
            })
    return out


def ask_decisions(asks: Iterable[Mapping[str, Any]]) -> List[dict]:
    """Unanswered thread asks that carry no run gate (a gate ask is the same
    decision as its gate-registry row)."""
    out = []
    for a in asks:
        out.append({
            "key": f"ask:{a.get('thread')}:{a.get('id')}", "kind": "ask",
            "session": str(a.get("session") or ""),
            "title": str(a.get("title") or "스레드 질문"),
            "detail": excerpt(a.get("text")),
            "opened_at": to_epoch(a.get("at")),
            "closes_at": None, "urgent": False,
            "options": [c for c in a.get("choices") or [] if isinstance(c, str)],
            "thread": a.get("thread"), "for_parent": False,
        })
    return out


def nudge_decisions(nudges: Iterable[Mapping[str, Any]]) -> List[dict]:
    """Pending flow nudges (``flow_nudge.NudgeBoard.list``) as decisions."""
    out = []
    for n in nudges or ():
        if not isinstance(n, dict) or n.get("status") != "pending":
            continue
        items = [str(i) for i in (n.get("items") or []) if i]
        workflow = str(n.get("workflow") or "")
        title = "nudge" + (f": {workflow}" if workflow else "")
        detail = excerpt(n.get("message"))
        if items:
            detail = (detail + " · " if detail else "") + " · ".join(items[:4])
        out.append({
            "key": f"nudge:{n.get('id')}", "kind": "nudge",
            "session": str(n.get("session") or ""),
            "title": title, "detail": detail,
            "opened_at": to_epoch(n.get("opened")),
            "closes_at": None, "urgent": False, "options": [],
            "for_parent": False, "nudge_kind": n.get("kind") or "flow",
            "items": items, "run": n.get("run"),
        })
    return out


# --------------------------------------------------------------------------- #
# events and the board
# --------------------------------------------------------------------------- #


def event(kind: str, *, id: str, issue: Optional[str] = None, title: str = "",
          detail: str = "", at: Optional[float] = None,
          session: Optional[str] = None, href: Optional[str] = None,
          needs_user: bool = False, urgent: bool = False, pinned: bool = False,
          parked: bool = False, **extra: Any) -> dict:
    """One progress element on a row, in the board's common shape."""
    out = {
        "id": id,
        "kind": kind,
        "kind_label": KIND_LABEL.get(kind, kind),
        "issue": issue,
        "session": session,
        "title": title,
        "detail": detail,
        "at": at,
        "href": href,
        "needs_user": bool(needs_user),
        "urgent": bool(urgent),
        "pinned": bool(pinned),
        "parked": bool(parked),
    }
    out.update(extra)
    return out


def _event_sort_key(e: Mapping[str, Any]):
    t = e.get("at")
    return (
        not e.get("pinned"),
        not (e.get("needs_user") and not e.get("parked")),
        KIND_ORDER.get(str(e.get("kind") or ""), 50),
        t is None, -(t or 0.0), str(e.get("id") or ""),
    )


def _session_state(s: Mapping[str, Any]) -> str:
    if not s.get("live"):
        return str(s.get("category") or "ended")
    status = s.get("status")
    if status in ("busy", "starting"):
        return status
    return "idle"


def _norm_issue(raw: Mapping[str, Any]) -> dict:
    return {
        "id": str(raw.get("id") or "").strip(),
        "title": str(raw.get("title") or ""),
        "status": str(raw.get("status") or ""),
        "priority": raw.get("priority"),
        "issue_type": str(raw.get("issue_type") or raw.get("type") or "task"),
        "assignee": str(raw.get("assignee") or ""),
        "parent": str(raw.get("parent") or "") or None,
        "created_by": str(raw.get("created_by") or ""),
        "updated_at": to_epoch(raw.get("updated_at")),
        "created_at": to_epoch(raw.get("created_at")),
        "board": str(raw.get("board") or raw.get("workspace") or ""),
    }


def issue_summary(it: Optional[Mapping[str, Any]], fallback_id: str) -> dict:
    if not it:
        return {"id": fallback_id, "title": fallback_id, "status": "", "priority": None,
                "issue_type": "", "assignee": "", "created_at": None, "updated_at": None,
                "board": ""}
    return {k: it.get(k) for k in ("id", "title", "status", "priority", "issue_type",
                                   "assignee", "created_at", "updated_at", "board")}


def _group_name_ok(name: str) -> bool:
    return bool(name) and name not in ("user", "system") and not name.startswith("operator:")


def _source_rank_for(sources: Mapping[str, Any], name: str) -> float:
    creator = name in (sources.get("creator") or ())
    thread = name in (sources.get("thread") or ())
    if creator and thread:
        return 3.0
    if creator:
        return 2.0
    if thread:
        return 1.0
    return 0.0


def _group_one_mode(sets_by_row: Mapping[str, set], base: Mapping[str, Mapping[str, set]],
                    mode: str, min_purity: float) -> dict:
    sets = {rid: S for rid, S in sets_by_row.items() if S}
    empty = {"groups": [], "assignment": {},
             "metrics": {"assigned": 0, "explained": 0.0, "avg_purity": 0.0,
                         "group_count": 0}}
    if not sets:
        return empty
    candidate_keys = set()
    for names in sets.values():
        ordered = sorted(names)
        upto = min(len(ordered), GROUP_SUBSET_LIMIT)
        for size in range(1, upto + 1):
            candidate_keys.update(combinations(ordered, size))
        if len(ordered) > GROUP_SUBSET_LIMIT:
            candidate_keys.add(tuple(ordered))
    session_rows: Dict[str, set] = {}
    for rid, names in sets.items():
        for name in names:
            session_rows.setdefault(name, set()).add(rid)
    candidates: List[dict] = []
    for key in candidate_keys:
        members: Optional[set] = None
        for name in key:
            rows_with = session_rows.get(name) or set()
            members = set(rows_with) if members is None else (members & rows_with)
            if not members:
                break
        if not members or len(members) < 2:
            continue
        if min_purity > 0:
            members = {rid for rid in members
                       if (len(key) / len(sets[rid])) + 1e-12 >= min_purity}
            if len(members) < 2:
                continue
        explained = sum(len(key) / len(sets[rid]) for rid in members)
        source_rank = sum(
            max(_source_rank_for(base[rid], name) for rid in members)
            for name in key) / len(key)
        candidates.append({
            "key": key, "members": members, "explained": explained,
            "support": len(members), "size": len(key),
            "source_rank": source_rank,
        })
    candidates.sort(key=lambda c: (
        -c["explained"], -c["support"], -c["size"], -c["source_rank"], c["key"]))
    assigned: Dict[str, dict] = {}
    groups: List[dict] = []
    for cand in candidates:
        remaining = {rid for rid in cand["members"] if rid not in assigned}
        if len(remaining) < 2:
            continue
        key = cand["key"]
        explained = sum(len(key) / len(sets[rid]) for rid in remaining)
        purity = explained / len(remaining)
        digest = hashlib.sha1("\x00".join(key).encode("utf-8")).hexdigest()[:12]
        group = {
            "id": f"grp:{digest}", "key": list(key), "sessions": list(key),
            "source": mode, "row_ids": sorted(remaining),
            "explained": round(explained, 4), "purity": round(purity, 4),
            "source_rank": round(cand["source_rank"], 4),
        }
        groups.append(group)
        for rid in remaining:
            assigned[rid] = group
    explained_total = sum(
        len(g["key"]) / len(sets[rid]) for g in groups for rid in g["row_ids"])
    assigned_count = len(assigned)
    return {
        "groups": groups,
        "assignment": assigned,
        "metrics": {
            "assigned": assigned_count,
            "explained": round(explained_total, 4),
            "avg_purity": round(explained_total / assigned_count, 4) if assigned_count else 0.0,
            "group_count": len(groups),
        },
    }


def compute_groups(row_sources: Mapping[str, Mapping[str, Iterable[str]]], *,
                   mode: str = "auto", min_purity: float = 0.0) -> dict:
    """Virtual groups of rows keyed by an unordered session-set tuple.

    Each row carries its session sets by source (``creator``, ``thread``,
    ``working``). Every non-empty subset of a row's tuple up to
    ``GROUP_SUBSET_LIMIT`` (plus the whole tuple when it is longer) is a
    candidate key. A candidate needs at least two rows containing it; a
    ``min_purity`` above zero also drops rows whose overlap ratio
    ``|key| / |row set|`` falls below it. Candidates are ranked by
    ``explained`` (sum of that ratio over members), support, key length,
    source rank, then the key tuple, and assigned greedily so a row belongs to
    one group. Unassigned rows stay standalone.

    ``mode`` chooses the source: ``creator``, ``thread``, ``working``, or
    ``union``. ``auto`` runs all four and picks the one with the highest
    ``(assigned, explained, avg_purity, -group_count)``.
    """
    requested = mode if mode in GROUP_MODES or mode == "auto" else "auto"
    base: Dict[str, Dict[str, set]] = {}
    for rid, srcs in row_sources.items():
        entry = {
            src: {str(n) for n in (srcs.get(src) or ()) if _group_name_ok(str(n))}
            for src in GROUP_SOURCES
        }
        entry["union"] = set().union(*(entry[src] for src in GROUP_SOURCES))
        base[rid] = entry
    modes = GROUP_MODES if requested == "auto" else (requested,)
    results: Dict[str, dict] = {}
    for name in modes:
        sets_by_row = {rid: base[rid][name] for rid in row_sources}
        results[name] = _group_one_mode(sets_by_row, base, name, min_purity)
    selected = requested
    if requested == "auto":
        def score(name: str):
            m = results[name]["metrics"]
            return (m["assigned"], m["explained"], m["avg_purity"], -m["group_count"])
        selected = max(modes, key=score)
    chosen = results[selected]
    return {
        "requested": requested,
        "selected": selected,
        "min_purity": min_purity,
        "metrics": {name: results[name]["metrics"] for name in modes},
        "groups": chosen["groups"],
        "assignment": chosen["assignment"],
    }


def build(sessions: Iterable[Mapping[str, Any]], decisions: Iterable[Mapping[str, Any]],
          *, issues: Iterable[Mapping[str, Any]] = (),
          edges: Iterable[Mapping[str, Any]] = (), pins: Iterable[Mapping[str, Any]] = (),
          plans: Optional[Mapping[str, Mapping[str, Any]]] = None,
          threads: Iterable[Mapping[str, Any]] = (),
          messages: Iterable[Mapping[str, Any]] = (),
          nudges: Iterable[Mapping[str, Any]] = (),
          favorites: Iterable[Mapping[str, Any]] = (),
          now: Optional[float] = None, project: str = "",
          session: str = "",
          group_mode: str = "auto", min_purity: float = 0.0) -> dict:
    """The board from session rows, decisions and the issue graph.

    ``sessions``: dicts with ``name``, ``parent``, ``category``, ``status``
    and optionally ``project``, ``issue``, ``refs``, ``task_line``, ``role``,
    ``created_at``, ``last_activity_at``, ``held_at``.
    ``issues``: beads listing rows (``id``, ``title``, ``status``, ``priority``,
    ``issue_type``, ``assignee``, ``parent``, ``created_by``, ``updated_at``,
    ``board``).
    ``edges``: ``{from, to, type}`` dependency edges (``from`` is the child).
    ``pins``: ``{session, issue, note, at}``.
    ``plans``: the plan rail (session -> summary).
    ``threads``: ``ThreadStore.work_threads`` rows.
    ``messages``: ``{id, mesh, from, to, type, body, at, sessions}``.
    ``nudges``: ``NudgeBoard.list`` rows (pending ones become events).
    ``favorites``: ``FavoriteStore.list`` rows (``kind``, ``row_id``,
    ``event_id``, ``title``, ``at``); a row favorite adds
    ``FAVORITE_ROW_WEIGHT`` and each favorited event adds
    ``FAVORITE_EVENT_WEIGHT`` to the row's favorite score, which sorts first.
    ``project``: keep only rows filed under it (``"default"`` matches no
    project).
    ``session``: keep only virtual groups related to this session (its name
    is in the group key or on one of the group's member rows) and the rows of
    those groups; the groups are still computed from the whole board so the
    session page sees the same groups as the board page.
    ``group_mode``: virtual group key source (``auto``, ``creator``,
    ``thread``, ``working``, ``union``). ``min_purity``: optional minimum
    overlap ratio for a row joining a group key.
    """
    now = time.time() if now is None else float(now)
    plans = plans or {}
    row_favorites: Dict[str, float] = {}
    event_favorites: Dict[tuple, dict] = {}
    for f in favorites or ():
        if not isinstance(f, Mapping):
            continue
        kind = str(f.get("kind") or "")
        rid = str(f.get("row_id") or "")
        if not rid:
            continue
        at = f.get("at")
        at = float(at) if isinstance(at, (int, float)) else 0.0
        if kind == "row":
            row_favorites[rid] = max(row_favorites.get(rid, 0.0), at)
        elif kind == "event":
            eid = str(f.get("event_id") or "")
            if not eid:
                continue
            title = str(f.get("title") or "")
            key = (rid, eid)
            prev = event_favorites.get(key)
            if prev is None or at > prev["at"]:
                event_favorites[key] = {
                    "row_id": rid, "event_id": eid, "title": title, "at": at,
                }
    event_favorites_by_row: Dict[str, List[dict]] = {}
    for info in event_favorites.values():
        event_favorites_by_row.setdefault(info["row_id"], []).append(info)

    # -- sessions and their spawn trees ------------------------------------
    sess: Dict[str, dict] = {}
    for s in sessions:
        name = str(s.get("name") or "")
        if not name or s.get("category") not in READ_CATEGORIES:
            continue
        sess[name] = {
            "name": name,
            "parent": s.get("parent") or None,
            "category": s.get("category"),
            "status": s.get("status") or "",
            "live": s.get("category") == RUNNING,
            "project": s.get("project") or "default",
            "issue": s.get("issue") or None,
            "refs": [str(r) for r in (s.get("refs") or []) if r],
            "task_line": first_line(s.get("task_line") or s.get("task")),
            "role": s.get("role") or None,
            "created_at": to_epoch(s.get("created_at")),
            "last_activity_at": to_epoch(s.get("last_activity_at")),
            "held_at": to_epoch(s.get("held_at")),
            "children": [],
        }
    for r in sess.values():
        p = r["parent"]
        if p and p in sess and p != r["name"]:
            sess[p]["children"].append(r["name"])
        else:
            r["parent_gone"] = bool(p)
            r["parent"] = None

    def tree_root(name: str) -> str:
        seen = set()
        while sess[name]["parent"] and name not in seen:
            seen.add(name)
            name = sess[name]["parent"]
        return name

    for r in sess.values():
        r["tree_root"] = tree_root(r["name"])

    # -- the issue graph ---------------------------------------------------
    by_id: Dict[str, dict] = {}
    for raw in issues:
        it = _norm_issue(raw)
        if it["id"]:
            by_id[it["id"]] = it
    parent_of: Dict[str, str] = {}
    edge_list: List[dict] = []
    for e in edges or ():
        if not isinstance(e, Mapping):
            continue
        frm, to = str(e.get("from") or ""), str(e.get("to") or "")
        typ = str(e.get("type") or "")
        if not frm or not to or frm == to:
            continue
        edge_list.append({"from": frm, "to": to, "type": typ})
        if typ != "parent-child":
            continue
        child, parent = frm, to
        if child in by_id and parent in by_id:
            parent_of.setdefault(child, parent)
    for iid, it in by_id.items():
        p = it.get("parent")
        if p and p in by_id and p != iid:
            parent_of.setdefault(iid, p)
    children_of: Dict[str, List[str]] = {}
    for child, parent in parent_of.items():
        children_of.setdefault(parent, []).append(child)

    # -- who waits on whom (beads ``blocks`` edges: from waits on to) -------
    blocker_of: Dict[str, List[str]] = {}
    waiters_of: Dict[str, List[str]] = {}
    for e in edge_list:
        if e["type"] != "blocks":
            continue
        waiter, blocker = e["from"], e["to"]
        if waiter in by_id and blocker in by_id:
            blocker_of.setdefault(waiter, []).append(blocker)
            waiters_of.setdefault(blocker, []).append(waiter)

    def wait_active(iid: str) -> bool:
        it = by_id.get(iid)
        return bool(it) and it.get("status") not in WAIT_ENDED_STATUSES

    def issue_ref(iid: str) -> dict:
        it = by_id.get(iid) or {}
        return {
            "id": iid,
            "title": str(it.get("title") or iid),
            "status": str(it.get("status") or ""),
            "assignee": str(it.get("assignee") or ""),
            "row": issue_root(iid) if iid in by_id else None,
        }

    def wait_summary(iid: str) -> dict:
        if not wait_active(iid):
            return {"waits_on": [], "waiters": [], "waiter_count": 0,
                    "waiting": False, "sync": False, "bottleneck": False}
        waits_on = [issue_ref(b) for b in sorted(set(blocker_of.get(iid, [])))
                    if wait_active(b)]
        waiters = [issue_ref(w) for w in sorted(set(waiters_of.get(iid, [])))
                   if wait_active(w)]
        return {
            "waits_on": waits_on,
            "waiters": waiters[:WAITERS_LIMIT],
            "waiter_count": len(waiters),
            "waiting": bool(waits_on),
            "sync": len(waits_on) >= 2,
            "bottleneck": len(waiters) >= 2,
        }

    def issue_root(iid: str) -> str:
        seen = set()
        cur = iid
        while cur in parent_of and cur not in seen:
            seen.add(cur)
            cur = parent_of[cur]
        return cur

    def descendants(root: str) -> List[str]:
        out: List[str] = []
        stack, seen = [root], {root}
        while stack:
            cur = stack.pop()
            for c in children_of.get(cur, ()):
                if c in seen or c not in by_id:
                    continue
                seen.add(c)
                out.append(c)
                stack.append(c)
        return out

    # -- who works on what -------------------------------------------------
    issue_sessions: Dict[str, set] = {}
    session_issues: Dict[str, set] = {}

    def link(name: str, iid: str) -> None:
        if name in sess and iid:
            issue_sessions.setdefault(iid, set()).add(name)
            session_issues.setdefault(name, set()).add(iid)

    for name, r in sess.items():
        if r["issue"]:
            link(name, r["issue"])
        for iid in r["refs"]:
            link(name, iid)
    for iid, it in by_id.items():
        who = it.get("assignee")
        if who and who in sess:
            link(who, iid)
    pin_rows: List[dict] = []
    for p in pins or ():
        if not isinstance(p, Mapping):
            continue
        name, iid = str(p.get("session") or ""), str(p.get("issue") or "")
        if not name or not iid:
            continue
        rec = {"session": name, "issue": iid, "note": str(p.get("note") or ""),
               "at": to_epoch(p.get("at"))}
        pin_rows.append(rec)
        link(name, iid)

    def own_roots(name: str) -> set:
        return {issue_root(iid) for iid in session_issues.get(name, ())}

    _eff_cache: Dict[str, set] = {}

    def effective_roots(name: str) -> set:
        if name in _eff_cache:
            return _eff_cache[name]
        own = own_roots(name)
        if not own:
            p = sess[name]["parent"]
            own = effective_roots(p) if p and p in sess else set()
        _eff_cache[name] = own
        return own

    # -- which roots become rows -------------------------------------------
    roots: set = set()
    for iid in issue_sessions:
        roots.add(issue_root(iid))
    for iid, it in by_id.items():
        if it["status"] in IN_PROGRESS_STATUSES:
            roots.add(issue_root(iid))
    pin_by_root: Dict[str, List[dict]] = {}
    for rec in pin_rows:
        root = issue_root(rec["issue"])
        pin_by_root.setdefault(root, []).append(rec)
        roots.add(root)

    row_map: Dict[str, dict] = {}
    for root in roots:
        it = by_id.get(root)
        row_map[root] = {
            "id": root,
            "kind": "epic" if it and it.get("issue_type") == "epic" else "issue",
            "issue_id": root,
            "issue": issue_summary(it, root) if it else None,
            "title": (it["title"] if it and it["title"] else root),
            "project": "default",
            "pinned": bool(pin_by_root.get(root)),
            "needs_user": 0,
            "parked": 0,
            "live": 0,
            "busy": 0,
            "sessions": 0,
            "ended": 0,
            "progress": {"total": 0, "done": 0, "current": 0, "percent": 0},
            "last_activity_at": None,
            "first_activity_at": None,
            "activity_span": 0.0,
            "active_days": 0,
            "activity_count": 0,
            "counts": {},
            "events": [],
            "issue_edges": [],
            "waits": [],
            "bottlenecks": [],
        }

    # A session tree with no issue root of its own is a row of its own.
    for name, r in sess.items():
        if effective_roots(name):
            continue
        tr = r["tree_root"]
        key = f"session:{tr}"
        if key in row_map:
            continue
        top = sess[tr]
        row_map[key] = {
            "id": key, "kind": "session", "issue_id": None, "issue": None,
            "title": top["task_line"] or tr, "project": top["project"],
            "pinned": False, "needs_user": 0, "parked": 0,
            "live": 0, "busy": 0, "sessions": 0, "ended": 0,
            "progress": {"total": 0, "done": 0, "current": 0, "percent": 0},
            "last_activity_at": None,
            "first_activity_at": None, "activity_span": 0.0,
            "active_days": 0, "activity_count": 0,
            "counts": {}, "events": [],
            "issue_edges": [],
            "waits": [], "bottlenecks": [],
        }

    # -- which sessions belong to which row --------------------------------
    row_sessions: Dict[str, set] = {key: set() for key in row_map}
    for name in sess:
        eff = [r for r in effective_roots(name) if r in row_map]
        if eff:
            for root in eff:
                row_sessions[root].add(name)
        else:
            key = f"session:{sess[name]['tree_root']}"
            if key in row_map:
                row_sessions[key].add(name)

    def agent_created(by: str) -> bool:
        return bool(by) and (by in sess or SESSION_NAME_RE.match(by) is not None)

    def row_keys_for_session(name: Optional[str]) -> List[str]:
        if not name or name not in sess:
            return []
        eff = [r for r in effective_roots(name) if r in row_map]
        if eff:
            return eff
        key = f"session:{sess[name]['tree_root']}"
        return [key] if key in row_map else []

    def add_event(key: str, ev: dict) -> None:
        row = row_map.get(key)
        if row is None:
            return
        item = dict(ev)
        item["issue"] = row["issue_id"]
        row["events"].append(item)

    # -- pins --------------------------------------------------------------
    for rec in pin_rows:
        key = issue_root(rec["issue"])
        if key not in row_map:
            continue
        sess_live = rec["session"] in sess and sess[rec["session"]]["live"]
        add_event(key, event(
            "pin", id=f"pin:{rec['session']}:{rec['issue']}",
            title=rec["session"], detail=rec["note"], at=rec["at"],
            session=rec["session"], href=f"#/s/{rec['session']}",
            pinned=True, note=rec["note"], live=sess_live,
            pin_issue=rec["issue"],
        ))

    # -- child issues and progress -----------------------------------------
    for key, row in row_map.items():
        if row["issue_id"] is None:
            continue
        kids = descendants(key)
        total = len(kids)
        done = sum(1 for k in kids if by_id[k]["status"] == "closed")
        current = sum(1 for k in kids if by_id[k]["status"] in IN_PROGRESS_STATUSES)
        it = by_id.get(key)
        percent = int(round(100.0 * done / total)) if total else (
            100 if it and it["status"] == "closed" else 0)
        row["progress"] = {"total": total, "done": done, "current": current,
                           "percent": percent}
        ordered = sorted(kids, key=lambda k: (
            ISSUE_STATUS_RANK.get(by_id[k]["status"], 9),
            -(by_id[k]["updated_at"] or 0.0), k))
        row["counts"]["issues"] = total
        id_set = set(kids) | {key}
        row_edges = [dict(e) for e in edge_list if e["from"] in id_set and e["to"] in id_set]
        have_parent = {(e["from"], e["to"]) for e in row_edges if e["type"] == "parent-child"}
        for kid in kids:
            parent = parent_of.get(kid)
            if parent in id_set and (kid, parent) not in have_parent:
                row_edges.append({"from": kid, "to": parent, "type": "parent-child"})
        row["issue_edges"] = row_edges
        row_waits: List[dict] = []
        row_bottlenecks: List[dict] = []
        waiting_issues = 0
        for iid in sorted(id_set):
            if iid not in by_id:
                continue
            ws = wait_summary(iid)
            if ws["waiting"]:
                waiting_issues += 1
            for blocker in ws["waits_on"]:
                row_waits.append({
                    "from": iid,
                    "to": blocker["id"],
                    "from_title": str(by_id[iid]["title"] or iid),
                    "to_title": blocker["title"],
                    "to_status": blocker["status"],
                    "to_row": blocker["row"],
                    "to_in_row": blocker["id"] in id_set,
                })
            if ws["bottleneck"]:
                ref = issue_ref(iid)
                ref["waiter_count"] = ws["waiter_count"]
                ref["waiters"] = ws["waiters"]
                row_bottlenecks.append(ref)
        row_bottlenecks.sort(key=lambda r: (-r["waiter_count"], r["id"]))
        row["waits"] = row_waits
        row["bottlenecks"] = row_bottlenecks
        row["counts"]["waiting"] = waiting_issues
        row["counts"]["bottlenecks"] = len(row_bottlenecks)
        for kid in ordered[:ISSUE_EVENT_LIMIT]:
            itk = by_id[kid]
            who = itk.get("assignee") or ""
            ws = wait_summary(kid)
            add_event(key, event(
                "issue", id=f"issue:{kid}", title=itk["title"] or kid,
                detail=f"{kid}" + (f" · {who}" if who else ""),
                at=itk.get("updated_at"), session=who if who in sess else None,
                href=f"#/beads/{kid}",
                issue_id=kid, status=itk["status"], priority=itk.get("priority"),
                issue_type=itk.get("issue_type"), assignee=who,
                parent_issue=parent_of.get(kid),
                depth=1 + _depth_in_tree(kid, key, parent_of),
                sessions=sorted(issue_sessions.get(kid, ())),
                waits_on=ws["waits_on"], waiters=ws["waiters"],
                waiter_count=ws["waiter_count"], waiting=ws["waiting"],
                sync=ws["sync"], bottleneck=ws["bottleneck"],
            ))

    # -- agent-created issues that belong to no row ------------------------
    # An issue an agent session filed (created_by is a session) that is still
    # open but whose root has no row: nobody holds it, no session works it and
    # it is not in progress, so the flow above never shows it. Put these in
    # the creator session's own event rather than a board-level backlog.
    created_by_creator: Dict[str, List[dict]] = {}
    for iid, it in by_id.items():
        if it["status"] in WAIT_ENDED_STATUSES:
            continue
        by = it.get("created_by") or ""
        if not agent_created(by):
            continue
        root = issue_root(iid)
        if root in row_map:
            continue
        created_by_creator.setdefault(by, []).append({
            "id": iid, "title": it["title"], "status": it["status"],
            "priority": it.get("priority"), "issue_type": it.get("issue_type"),
            "assignee": it.get("assignee") or "", "created_by": by,
            "created_at": it.get("created_at"), "updated_at": it.get("updated_at"),
            "parent": it.get("parent"), "root": root, "board": it.get("board") or "",
            "project": sess[by]["project"] if by in sess else "default",
        })
    for refs in created_by_creator.values():
        refs.sort(key=lambda i: (-(i.get("created_at") or 0.0), i["id"]))

    # -- sessions ----------------------------------------------------------
    for key, names in row_sessions.items():
        row = row_map[key]
        pinned_here = {r["session"] for r in pin_by_root.get(key, [])}
        for name in sorted(names):
            s = sess[name]
            st = _session_state(s)
            add_event(key, event(
                "session", id=f"session:{name}", title=name,
                detail=s["task_line"] or "", at=s.get("last_activity_at"),
                session=name, href=f"#/s/{name}",
                pinned=name in pinned_here,
                state=st, status=s["status"], category=s["category"],
                live=s["live"], busy=s["status"] == "busy",
                role=s["role"], parent=s["parent"], project=s["project"],
                issue=s["issue"], issues=sorted(session_issues.get(name, ())),
                created_issues=created_by_creator.get(name, []),
                task=s["task_line"],
                input=True,
            ))

    # -- plans -------------------------------------------------------------
    plan_seen = set()
    for name, plan in plans.items():
        if not isinstance(plan, Mapping):
            continue
        iid = str(plan.get("issue") or "").strip()
        if iid:
            keys = [issue_root(iid)] if issue_root(iid) in row_map else []
            if not keys:
                keys = row_keys_for_session(name)
        else:
            keys = row_keys_for_session(name)
        if not keys:
            continue
        waiting = int(plan.get("waiting") or 0)
        steps = int(plan.get("steps") or 0)
        done = int(plan.get("done") or 0)
        ev = event(
            "plan", id=f"plan:{name}", title=str(plan.get("title") or "plan"),
            detail=f"{done}/{steps} 단계" + (f" · 대기 {waiting}" if waiting else ""),
            at=to_epoch(plan.get("updated_at")), session=name,
            href=f"#/s/{name}",
            needs_user=waiting > 0,
            steps=steps, done=done, current=plan.get("current"),
            waiting=waiting, blocked=int(plan.get("blocked") or 0),
            closable=bool(plan.get("closable")), plan_issue=iid or None,
        )
        for key in keys:
            sig = (key, name)
            if sig in plan_seen:
                continue
            plan_seen.add(sig)
            add_event(key, ev)

    # -- decisions and nudges ----------------------------------------------
    all_decisions = list(decisions or ()) + nudge_decisions(nudges)
    for d in all_decisions:
        name = d.get("session") or ""
        keys = row_keys_for_session(name)
        if not keys:
            continue
        live = name in sess and sess[name]["live"]
        for_parent = bool(d.get("for_parent"))
        ev = event(
            d["kind"], id=str(d.get("key") or ""), title=str(d.get("title") or ""),
            detail=str(d.get("detail") or ""), at=d.get("opened_at"), session=name,
            href=f"#/s/{name}" if name else None,
            needs_user=not for_parent, urgent=bool(d.get("urgent")),
            parked=not live and not for_parent, for_parent=for_parent,
            options=list(d.get("options") or []),
            closes_at=d.get("closes_at"),
            kind_label=d.get("kind_label") or KIND_LABEL.get(d["kind"], d["kind"]),
            recommended=d.get("recommended"), workflow=d.get("workflow") or "",
            thread=d.get("thread"), live=live,
            nudge_kind=d.get("nudge_kind"), items=d.get("items"),
        )
        for key in keys:
            add_event(key, ev)

    # -- threads -----------------------------------------------------------
    thread_seen = set()
    thread_sources: Dict[str, set] = {}
    for t in threads or ():
        tid = str(t.get("id") or t.get("thread") or "")
        if not tid:
            continue
        owner = str(t.get("session") or "")
        keys = []
        for iid in t.get("issues") or ():
            root = issue_root(str(iid))
            if root in row_map:
                keys.append(root)
        if not keys:
            keys = row_keys_for_session(owner)
        if not keys:
            continue
        participants = [str(x) for x in (t.get("participants") or ()) if x]
        if not participants and owner:
            participants = [owner]
        for key in keys:
            thread_sources.setdefault(key, set()).update(participants)
        ev = event(
            "thread", id=f"thread:{tid}", title=str(t.get("title") or tid),
            detail=excerpt(t.get("topic") or t.get("excerpt") or ""),
            at=to_epoch(t.get("updated_at")), session=owner or None,
            href=f"#/threads/tree/{tid.lower()}",
            status=str(t.get("status") or ""),
            open_asks=int(t.get("open_asks") or 0),
            topic=str(t.get("topic") or ""), excerpt_text=str(t.get("excerpt") or ""),
            issues=list(t.get("issues") or ()), thread=tid,
        )
        for key in keys:
            sig = (key, tid)
            if sig in thread_seen:
                continue
            thread_seen.add(sig)
            add_event(key, ev)

    # -- mesh messages -----------------------------------------------------
    message_seen = set()
    for m in messages or ():
        mid = str(m.get("id") or "")
        if not mid:
            continue
        senders = [str(x) for x in (m.get("sessions") or ()) if x]
        keys = []
        for name in senders:
            for key in row_keys_for_session(name):
                if key not in keys:
                    keys.append(key)
        if not keys:
            continue
        frm = str(m.get("from") or "")
        to = m.get("to") or []
        if isinstance(to, str):
            to = [to]
        add_ev = event(
            "message", id=f"message:{mid}",
            title=f"{frm} → {', '.join(str(x) for x in to) or '?'}",
            detail=excerpt(m.get("body"), 200), at=to_epoch(m.get("at")),
            session=senders[0] if senders else None,
            mesh=str(m.get("mesh") or ""), from_=frm, to=list(to),
            msg_type=str(m.get("type") or ""), sessions=senders,
        )
        for key in keys:
            sig = (key, mid)
            if sig in message_seen:
                continue
            message_seen.add(sig)
            row = row_map.get(key)
            if row is None:
                continue
            have = sum(1 for e in row["events"] if e["kind"] == "message")
            if have >= MESSAGE_EVENT_LIMIT:
                continue
            add_event(key, dict(add_ev))

    # -- trim, count and order ---------------------------------------------
    for key, row in row_map.items():
        events = row["events"]
        # keep the newest threads / messages when a row overflows the caps
        for kind, cap in (("thread", THREAD_EVENT_LIMIT),):
            matching = [e for e in events if e["kind"] == kind]
            if len(matching) > cap:
                drop = {id(e) for e in sorted(matching, key=_event_sort_key)[cap:]}
                events = [e for e in events if id(e) not in drop]
        events.sort(key=_event_sort_key)
        row["events"] = events
        row["needs_user"] = sum(1 for e in events
                                if e["needs_user"] and not e["parked"] and not e.get("for_parent"))
        row["parked"] = sum(1 for e in events if e["needs_user"] and e["parked"])
        row["counts"].update({
            "sessions": len(row_sessions.get(key, ())),
            "issues": row["counts"].get("issues", 0),
            "threads": sum(1 for e in events if e["kind"] == "thread"),
            "messages": sum(1 for e in events if e["kind"] == "message"),
            "pins": sum(1 for e in events if e["kind"] == "pin"),
            "waiting": row["counts"].get("waiting", 0),
            "bottlenecks": row["counts"].get("bottlenecks", 0),
        })
        names = row_sessions.get(key, set())
        live_names = [n for n in names if sess[n]["live"]]
        row["sessions"] = len(names)
        row["live"] = len(live_names)
        row["busy"] = sum(1 for n in live_names if sess[n]["status"] == "busy")
        row["ended"] = len(names) - len(live_names)
        if row["kind"] == "session":
            row["project"] = sess[next(iter(names))]["project"] if names else row["project"]
        elif names:
            # a row's project is the project of the sessions working it
            projects = [sess[n]["project"] for n in names if sess[n]["project"] != "default"]
            row["project"] = max(sorted(set(projects)), key=projects.count) if projects else "default"
        acts = [e["at"] for e in events if e.get("at") is not None]
        acts += [sess[n].get("last_activity_at") for n in names if sess[n].get("last_activity_at")]
        if row["issue"] and row["issue"].get("updated_at"):
            acts.append(row["issue"]["updated_at"])
        bounds = [a for a in acts if a is not None]
        for n in names:
            for field in ("created_at", "held_at"):
                val = sess[n].get(field)
                if val is not None:
                    bounds.append(val)
        if row["issue"]:
            for field in ("created_at", "updated_at"):
                val = row["issue"].get(field)
                if val is not None:
                    bounds.append(val)
        row["last_activity_at"] = max(bounds) if bounds else None
        row["first_activity_at"] = min(bounds) if bounds else None
        row["activity_span"] = (max(bounds) - min(bounds)) if bounds else 0.0
        event_times = [e["at"] for e in events if e.get("at") is not None]
        row["active_days"] = len({int(t // 86400) for t in event_times})
        row["activity_count"] = len(event_times)

    # -- favorites ---------------------------------------------------------
    # A favorited row adds FAVORITE_ROW_WEIGHT and every favorited event card
    # in the row adds FAVORITE_EVENT_WEIGHT. The cumulative weight puts the
    # row first in the board order; the row and event also carry the flag so
    # the page can emphasize them.
    for key, row in row_map.items():
        rid = row["id"]
        row_fav = rid in row_favorites
        ev_favs = event_favorites_by_row.get(rid, [])
        weight = ((FAVORITE_ROW_WEIGHT if row_fav else 0.0)
                  + FAVORITE_EVENT_WEIGHT * len(ev_favs))
        times = ([row_favorites[rid]] if row_fav else []) + [e["at"] for e in ev_favs]
        row["favorite"] = row_fav
        row["favorite_weight"] = round(weight, 4) if weight else 0.0
        row["favorite_at"] = max(times) if times else None
        for e in row["events"]:
            info = event_favorites.get((rid, str(e.get("id") or "")))
            if info:
                e["favorite"] = True
                e["favorite_at"] = info["at"]
            else:
                e["favorite"] = False

    rows = list(row_map.values())
    projects = sorted({r["project"] for r in rows})
    if project:
        rows = [r for r in rows if r["project"] == project]

    def row_key(r: Mapping[str, Any]):
        return (
            -(r.get("favorite_weight") or 0.0),
            -(r.get("favorite_at") or 0.0),
            not r["pinned"],
            r["needs_user"] == 0,
            r["live"] == 0,
            r["kind"] == "session",
            -(r["last_activity_at"] or 0.0),
            r["id"],
        )

    rows.sort(key=row_key)

    # -- virtual session-set groups ---------------------------------------
    row_sources: Dict[str, Dict[str, set]] = {}
    for r in rows:
        rid = r["id"]
        creator: set = set()
        if r["issue_id"]:
            id_set = set(descendants(rid)) | {rid}
            for iid in id_set:
                it = by_id.get(iid)
                if not it:
                    continue
                by = it.get("created_by") or ""
                if by and agent_created(by):
                    creator.add(by)
        row_sources[rid] = {
            "creator": creator,
            "thread": set(thread_sources.get(rid, ())),
            "working": set(row_sessions.get(rid, ())),
        }
    grouping = compute_groups(row_sources, mode=group_mode, min_purity=min_purity)
    row_by_id = {r["id"]: r for r in rows}
    order_index = {r["id"]: i for i, r in enumerate(rows)}
    for r in rows:
        r["group"] = None
    groups = grouping["groups"]
    for g in groups:
        g["row_ids"].sort(key=lambda rid: order_index.get(rid, len(order_index)))
        members = [row_by_id[rid] for rid in g["row_ids"] if rid in row_by_id]
        g["counts"] = {
            "rows": len(members),
            "pinned": sum(1 for r in members if r["pinned"]),
            "needs_user": sum(r["needs_user"] for r in members),
            "live": sum(r["live"] for r in members),
            "busy": sum(r["busy"] for r in members),
            "waiting": sum(r["counts"].get("waiting", 0) for r in members),
            "bottlenecks": sum(r["counts"].get("bottlenecks", 0) for r in members),
            "favorite_weight": round(
                sum(r.get("favorite_weight") or 0.0 for r in members), 4),
        }
        g["pinned"] = g["counts"]["pinned"] > 0
        g["last_activity_at"] = max(
            (r["last_activity_at"] for r in members
             if r["last_activity_at"] is not None), default=None)
    groups.sort(key=lambda g: (
        -g["counts"]["favorite_weight"],
        not g["pinned"],
        -g["counts"]["needs_user"],
        -g["counts"]["live"],
        -(g["last_activity_at"] or 0.0),
        g["id"],
    ))
    for g in groups:
        brief = {
            "id": g["id"], "key": list(g["key"]), "sessions": list(g["key"]),
            "source": g["source"], "purity": g["purity"],
        }
        for rid in g["row_ids"]:
            if rid in row_by_id:
                row_by_id[rid]["group"] = brief

    if session:
        keep_groups = set()
        for g in groups:
            if session in (g.get("key") or ()):
                keep_groups.add(g["id"])
                continue
            if any(session in row_sessions.get(rid, ()) for rid in g["row_ids"]):
                keep_groups.add(g["id"])
        groups = [g for g in groups if g["id"] in keep_groups]
        rows = [r for r in rows
                if r.get("group") and r["group"]["id"] in keep_groups]
        projects = sorted({r["project"] for r in rows})

    attention: List[dict] = []
    for r in rows:
        for e in r["events"]:
            interested = bool(e.get("pinned") or r["pinned"])
            e["interested"] = interested
            if not (interested and e["needs_user"] and not e["parked"]
                    and not e.get("for_parent")):
                continue
            attention.append({
                "row_id": r["id"], "row_title": r["title"],
                "row_issue": r["issue_id"], "event_id": e["id"],
                "kind": e["kind"], "kind_label": e["kind_label"],
                "title": e["title"], "session": e.get("session"),
                "at": e.get("at"), "href": e.get("href"),
                "urgent": bool(e.get("urgent")),
            })
    all_events = [e for r in rows for e in r["events"]]
    included_ids = {r["id"] for r in rows}
    favorite_rows_out = [
        {"id": rid, "at": at} for rid, at in row_favorites.items()
        if rid in included_ids
    ]
    favorite_rows_out.sort(key=lambda f: (-f["at"], f["id"]))
    favorite_events_out = [
        dict(info) for info in event_favorites.values()
        if info["row_id"] in included_ids
    ]
    favorite_events_out.sort(
        key=lambda f: (-f["at"], f["row_id"], f["event_id"]))
    return {
        "generated_at": now,
        "project": project or None,
        "session": session or None,
        "projects": projects,
        "counts": {
            "rows": len(rows),
            "pinned_rows": sum(1 for r in rows if r["pinned"]),
            "needs_user": sum(r["needs_user"] for r in rows),
            "parked": sum(r["parked"] for r in rows),
            "events": len(all_events),
            "live_sessions": sum(r["live"] for r in rows),
            "busy_sessions": sum(r["busy"] for r in rows),
            "interested_waiting": len(attention),
            "waiting_issues": sum(r["counts"].get("waiting", 0) for r in rows),
            "bottlenecks": sum(r["counts"].get("bottlenecks", 0) for r in rows),
            "groups": len(groups),
            "favorite_rows": sum(1 for r in rows if r.get("favorite")),
            "favorite_events": len(favorite_events_out),
        },
        "attention": attention,
        "grouping": {
            "requested": grouping["requested"],
            "selected": grouping["selected"],
            "min_purity": grouping["min_purity"],
            "metrics": grouping["metrics"],
        },
        "groups": groups,
        "favorites": {
            "rows": favorite_rows_out,
            "events": favorite_events_out,
        },
        "rows": rows,
    }


def _depth_in_tree(iid: str, root: str, parent_of: Mapping[str, str]) -> int:
    depth, cur, seen = 0, iid, set()
    while cur in parent_of and cur not in seen and cur != root:
        seen.add(cur)
        cur = parent_of[cur]
        depth += 1
    return depth


# --------------------------------------------------------------------------- #
# reading the daemon
# --------------------------------------------------------------------------- #


def session_rows(manager) -> List[dict]:
    """The registry's records the board reads, as plain dicts."""
    return session_rows_of(list(manager.list()))


def session_rows_of(sessions: Iterable[Any]) -> List[dict]:
    from . import session as session_mod

    out = []
    for s in sessions:
        try:
            category = session_mod.session_category(s)
        except Exception:  # noqa: BLE001 - a broken record is left off
            continue
        if category not in READ_CATEGORIES:
            continue
        sdef = s.sdef
        try:
            status = s.status()
        except Exception:  # noqa: BLE001
            status = ""
        try:
            last = s.last_activity_at()
        except Exception:  # noqa: BLE001
            last = None
        refs: List[str] = []
        try:
            from . import beads as beads_mod
            refs = beads_mod.issue_refs(getattr(sdef, "task", None))
        except Exception:  # noqa: BLE001
            refs = []
        out.append({
            "name": sdef.name, "parent": sdef.parent, "category": category,
            "status": status, "project": sdef.project, "issue": sdef.issue,
            "refs": refs,
            "task_line": first_line(sdef.task), "role": sdef.role,
            "created_at": getattr(s, "created_at", None), "last_activity_at": last,
            "held_at": getattr(s, "held_at", None),
        })
    return out


def plain_asks(threads, owners: Iterable[str]) -> List[dict]:
    if threads is None:
        return []
    try:
        return threads.open_plain_asks(list(owners))
    except Exception:  # noqa: BLE001 - the board answers without them
        log.exception("workboard: thread asks unreadable")
        return []


def mesh_messages(mesh, names: Sequence[str], *, now: float,
                  limit: int = MESH_LOG_LIMIT, max_age: float = MESH_MAX_AGE) -> List[dict]:
    """Recent mesh messages involving ``names``. Never raises: a mesh that
    cannot be read leaves the board without message events."""
    if mesh is None or not names:
        return []
    wanted = set(names)
    try:
        meshes = set()
        for name in names:
            for row in mesh.meshes_for_session(name) or ():
                if row.get("mesh"):
                    meshes.add(row["mesh"])
    except Exception:  # noqa: BLE001
        log.exception("workboard: mesh membership unreadable")
        return []
    out: List[dict] = []
    seen = set()
    for mname in sorted(meshes):
        try:
            history = mesh.history(mname, limit=limit)
        except Exception:  # noqa: BLE001
            continue
        for msg in history or ():
            if not isinstance(msg, Mapping):
                continue
            mid = str(msg.get("id") or "")
            if not mid or mid in seen:
                continue
            at = to_epoch(msg.get("ts"))
            if at is None or now - at > max_age:
                continue
            frm = str(msg.get("from") or "")
            to = msg.get("to") or []
            if isinstance(to, str):
                to = [to]
            to = [str(x) for x in to]
            involved = [n for n in [frm, *to] if n in wanted]
            if not involved:
                continue
            seen.add(mid)
            out.append({
                "id": mid, "mesh": mname, "from": frm, "to": to,
                "type": str(msg.get("type") or ""),
                "body": excerpt(msg.get("body"), 200), "at": at,
                "sessions": involved,
            })
    out.sort(key=lambda m: m["at"], reverse=True)
    return out[:limit * 4]


def _read_sync_sources(app: Mapping[str, Any], names: Sequence[str],
                       live_names: Sequence[str], issue_ids: Sequence[str],
                       now: float) -> dict:
    """Blocking reads (gates, requests, QA, asks, threads, plans, pins,
    favorites, nudges, mesh) gathered off the event loop."""
    sources: Dict[str, str] = {}
    decisions: List[dict] = []
    plans: Dict[str, Any] = {}
    threads: List[dict] = []
    nudges: List[dict] = []
    pins: List[dict] = []
    favorites: List[dict] = []
    messages: List[dict] = []

    def read(label, fn, absent=False):
        if fn is None or absent:
            sources[label] = "absent"
            return
        try:
            fn()
            sources[label] = "ok"
        except Exception as exc:  # noqa: BLE001 - one source down, the rest answer
            log.exception("workboard: %s unreadable", label)
            sources[label] = f"error: {exc}"

    gates = app.get("gates")
    read("gates", (lambda: decisions.extend(
        gate_decisions(gates.rows(state="open", limit=GATE_LIMIT)))) if gates is not None else None)

    spawn_gate, kill_gate = app.get("spawn_gate"), app.get("kill_gate")
    adopt_gate, restart_gate = app.get("adopt_gate"), app.get("restart_gate")

    def requests():
        decisions.extend(request_decisions(
            spawn=spawn_gate.list() if spawn_gate is not None else (),
            kill=kill_gate.list() if kill_gate is not None else (),
            adopt=adopt_gate.list() if adopt_gate is not None else (),
            restart=restart_gate.get() if restart_gate is not None else None,
        ))
    read("requests", requests, absent=not any((spawn_gate, kill_gate, adopt_gate, restart_gate)))

    qa = app.get("qa")
    read("qa", (lambda: decisions.extend(qa_decisions(qa.rail()))) if qa is not None else None)

    threads_store = app.get("threads")
    read("asks", (lambda: decisions.extend(ask_decisions(plain_asks(threads_store, names))))
         if threads_store is not None else None)
    read("threads", (lambda: threads.extend(threads_store.work_threads(live_names, issue_ids)))
         if threads_store is not None else None)

    plans_store = app.get("plans")
    read("plans", (lambda: plans.update(plans_store.rail())) if plans_store is not None else None)

    pin_store = app.get("work_pins")
    read("pins", (lambda: pins.extend(pin_store.list())) if pin_store is not None else None)

    favorite_store = app.get("work_favorites")
    read("favorites", (lambda: favorites.extend(favorite_store.list()))
         if favorite_store is not None else None)

    nudge_board = app.get("flow_nudge")
    read("nudges", (lambda: nudges.extend(
        [n for n in nudge_board.list() if n.get("status") == "pending"]))
         if nudge_board is not None else None)

    mesh = app.get("mesh")
    read("messages", (lambda: messages.extend(mesh_messages(mesh, live_names, now=now)))
         if mesh is not None else None)

    return {"sources": sources, "decisions": decisions, "plans": plans,
            "threads": threads, "nudges": nudges, "pins": pins,
            "favorites": favorites, "messages": messages}


def _board_issues(entry: Mapping[str, Any]) -> List[dict]:
    board_name = str(entry.get("board") or _path_name(entry.get("root")))
    out = []
    for raw in entry.get("issues") or ():
        if not isinstance(raw, Mapping):
            continue
        out.append({
            "id": raw.get("id"), "title": raw.get("title"),
            "status": raw.get("status"), "priority": raw.get("priority"),
            "issue_type": raw.get("issue_type") or raw.get("type"),
            "assignee": raw.get("assignee"), "parent": raw.get("parent"),
            "created_by": raw.get("created_by"),
            "updated_at": raw.get("updated_at"), "created_at": raw.get("created_at"),
            "board": board_name,
        })
    return out


def _path_name(value: Any) -> str:
    s = str(value or "").rstrip("/\\")
    return s.replace("\\", "/").rsplit("/", 1)[-1] if s else ""


async def collect(app: Mapping[str, Any], *, project: str = "",
                  session: str = "", group_mode: str = "auto",
                  min_purity: float = 0.0,
                  now: Optional[float] = None) -> dict:
    """Read every source and build the work board."""
    now = time.time() if now is None else float(now)
    manager = app["manager"]
    all_sessions = await asyncio.to_thread(lambda: list(manager.list()))
    sessions = await asyncio.to_thread(session_rows_of, all_sessions)
    names = [s["name"] for s in sessions]
    live_names = [s["name"] for s in sessions if s["category"] == RUNNING]
    sources: Dict[str, str] = {}
    issues: List[dict] = []
    edges: List[dict] = []

    board = app.get("beads")
    if board is None:
        sources["beads"] = "absent"
    else:
        try:
            view = await board.work_boards(all_sessions)
            for entry in view.get("boards") or ():
                label = f"beads:{entry.get('board') or _path_name(entry.get('root'))}"
                if entry.get("error"):
                    sources[label] = f"error: {entry['error']}"
                    continue
                issues.extend(_board_issues(entry))
                edges.extend(entry.get("edges") or ())
            if view.get("error"):
                sources["beads"] = f"error: {view['error']}"
            else:
                sources["beads"] = "ok"
        except Exception as exc:  # noqa: BLE001
            log.exception("workboard: beads unreadable")
            sources["beads"] = f"error: {exc}"

    issue_ids = sorted({i["id"] for i in issues if i.get("id")})
    gathered = await asyncio.to_thread(
        _read_sync_sources, app, names, live_names, issue_ids, now)
    sources.update(gathered["sources"])
    result = build(
        sessions, gathered["decisions"], issues=issues, edges=edges,
        pins=gathered["pins"], plans=gathered["plans"], threads=gathered["threads"],
        messages=gathered["messages"], nudges=gathered["nudges"],
        favorites=gathered["favorites"],
        now=now, project=project, session=session, group_mode=group_mode,
        min_purity=min_purity,
    )
    result["sources"] = sources
    return result


# --------------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------------- #


async def h_workboard(request: web.Request) -> web.Response:
    project = str(request.query.get("project") or "").strip()
    session = str(request.query.get("session") or "").strip()
    group_mode = str(request.query.get("group") or "auto").strip()
    try:
        min_purity = float(request.query.get("purity") or 0.0)
    except ValueError:
        min_purity = 0.0
    min_purity = max(0.0, min(1.0, min_purity))
    board = await collect(request.app, project=project, session=session,
                          group_mode=group_mode, min_purity=min_purity)
    return web.json_response(board)


def _bad(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status)


async def h_work_pins(request: web.Request) -> web.Response:
    store: PinStore = request.app["work_pins"]
    session = str(request.query.get("session") or "").strip()
    pins = await asyncio.to_thread(store.list)
    if session:
        pins = [p for p in pins if p["session"] == session]
    return web.json_response({"pins": pins})


async def h_work_pin_add(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        return _bad("body must be a JSON object")
    store: PinStore = request.app["work_pins"]
    try:
        row = await asyncio.to_thread(
            store.pin, body.get("session"), body.get("issue"), body.get("note") or "")
    except PinError as exc:
        return _bad(str(exc))
    return web.json_response({"pin": row})


async def h_work_pin_remove(request: web.Request) -> web.Response:
    store: PinStore = request.app["work_pins"]
    issue = str(request.match_info.get("issue") or "")
    session = str(request.query.get("session") or "").strip()
    if not session:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        if isinstance(body, dict):
            session = str(body.get("session") or "").strip()
    try:
        removed = await asyncio.to_thread(store.unpin, session, issue)
    except PinError as exc:
        return _bad(str(exc))
    return web.json_response({"removed": removed, "session": session, "issue": issue})


async def h_work_favorites(request: web.Request) -> web.Response:
    store: FavoriteStore = request.app["work_favorites"]
    favorites = await asyncio.to_thread(store.list)
    return web.json_response({"favorites": favorites})


async def h_work_favorite_add(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        return _bad("body must be a JSON object")
    store: FavoriteStore = request.app["work_favorites"]
    kind = str(body.get("kind") or "").strip()
    try:
        if kind == "row":
            favorite = await asyncio.to_thread(
                store.add_row, body.get("row_id"))
        elif kind == "event":
            favorite = await asyncio.to_thread(
                store.add_event, body.get("row_id"), body.get("event_id"),
                body.get("title") or "")
        else:
            raise FavoriteError("kind must be 'row' or 'event'")
    except FavoriteError as exc:
        return _bad(str(exc))
    return web.json_response({"favorite": favorite})


async def h_work_favorite_remove(request: web.Request) -> web.Response:
    store: FavoriteStore = request.app["work_favorites"]
    kind = str(request.query.get("kind") or "").strip()
    row_id = str(request.query.get("row_id") or "").strip()
    event_id = str(request.query.get("event_id") or "").strip()
    if not kind or not row_id:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        if isinstance(body, dict):
            kind = kind or str(body.get("kind") or "").strip()
            row_id = row_id or str(body.get("row_id") or "").strip()
            event_id = event_id or str(body.get("event_id") or "").strip()
    try:
        if kind == "row":
            removed = await asyncio.to_thread(store.remove_row, row_id)
        elif kind == "event":
            removed = await asyncio.to_thread(store.remove_event, row_id, event_id)
        else:
            raise FavoriteError("kind must be 'row' or 'event'")
    except FavoriteError as exc:
        return _bad(str(exc))
    return web.json_response({
        "removed": removed, "kind": kind, "row_id": row_id,
        "event_id": event_id if kind == "event" else "",
    })


def install(app: web.Application, store: Optional[PinStore] = None) -> None:
    app["work_pins"] = store or PinStore(paths.work_pins())
    app["work_favorites"] = FavoriteStore(paths.work_favorites())
    app.router.add_get("/api/workboard", h_workboard)
    app.router.add_get("/api/work/pins", h_work_pins)
    app.router.add_post("/api/work/pins", h_work_pin_add)
    app.router.add_delete("/api/work/pins/{issue}", h_work_pin_remove)
    app.router.add_get("/api/work/favorites", h_work_favorites)
    app.router.add_post("/api/work/favorites", h_work_favorite_add)
    app.router.add_delete("/api/work/favorites", h_work_favorite_remove)
