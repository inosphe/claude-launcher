"""The work board (claunch-29dda): every task tree and what it waits on.

Replaces the decision timeline (``timeline/``) and the context page
(``ctxsum*``, the attention path). ``docs/workboard.md`` records why those
two failed and why the unit here is the spawn tree.

One read, ``GET /api/workboard``, built on demand from the daemon's own
records -- the session registry, the gate registry, the spawn/kill/adopt/
restart gates, the QA store and the thread store. Nothing is copied into a
ledger, nothing is polled in the background, and no model is called, so the
answer cannot drift from the records it is read from.

The unit is the **task tree**: a root session (one with no parent, or whose
parent record is gone) and every session spawned under it. A root is what a
person started for one request, so a tree is one piece of the person's work;
project is a filter over trees, and a mesh is a messaging topology that spans
projects, so neither is the unit.

Each open decision is put in one of two buckets:

``needs``
    Waiting on the person and holding up a session that is still running:
    a run gate the parent does not hold, a spawn/kill/adopt/restart request,
    an open QA question, an unanswered thread ask. One list, oldest first --
    the person's single queue.
``parked``
    A decision of a session that is no longer running (held, paused,
    delayed, failed). Most of these are ``settle/release-decision`` asks of
    sessions that finished their work and were put on hold; they are kept
    off the queue because answering them does not move any running work.
    (2026-12-07: 234 of 264 open gates were these.)

A gate whose card says ``held_by_parent`` is the parent's to answer and is
counted on the node as ``parent_waits``, not on either list.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional

from aiohttp import web

log = logging.getLogger(__name__)

#: Session categories the board reads (``session.session_category``).
#: ``archived`` and ``killed`` records are finished and not read.
RUNNING = "running"
READ_CATEGORIES = frozenset({RUNNING, "hold", "paused", "delayed", "failed"})

#: How much of a decision's prompt rides the row.
DETAIL_CHARS = 280

#: Rows of the gate registry's open list read per answer. 264 open gates on
#: 2026-12-07; the bound only guards a pathological registry.
GATE_LIMIT = 5000

#: Decision kinds, in the words the page shows.
KIND_LABEL = {
    "gate": "런 게이트",
    "spawn": "생성 승인",
    "kill": "종료 승인",
    "adopt": "입양 승인",
    "restart": "재기동 승인",
    "qa": "QA 질문",
    "ask": "스레드 질문",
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


# --------------------------------------------------------------------------- #
# the board
# --------------------------------------------------------------------------- #


def _sort_key(d: Mapping[str, Any]):
    # urgent first, then oldest first; an unknown time goes last
    t = d.get("opened_at")
    return (not d.get("urgent"), t is None, t or 0.0, d.get("key") or "")


def build(sessions: Iterable[Mapping[str, Any]], decisions: Iterable[Mapping[str, Any]],
          *, now: Optional[float] = None, project: str = "") -> dict:
    """The board from session rows and decisions.

    ``sessions``: dicts with ``name``, ``parent``, ``category``, ``status``
    and optionally ``project``, ``issue``, ``task_line``, ``role``,
    ``created_at``, ``last_activity_at``, ``held_at``, ``failed_at``.
    ``decisions``: the dicts the ``*_decisions`` functions return.
    ``project``: keep only the trees whose root is filed under it
    (``"default"`` matches a root with no project).
    """
    now = time.time() if now is None else float(now)
    rows: Dict[str, dict] = {}
    for s in sessions:
        name = str(s.get("name") or "")
        if not name or s.get("category") not in READ_CATEGORIES:
            continue
        rows[name] = {
            "name": name,
            "parent": s.get("parent") or None,
            "category": s.get("category"),
            "status": s.get("status") or "",
            "live": s.get("category") == RUNNING,
            "project": s.get("project") or "default",
            "issue": s.get("issue") or None,
            "task_line": first_line(s.get("task_line") or s.get("task")),
            "role": s.get("role") or None,
            "created_at": to_epoch(s.get("created_at")),
            "last_activity_at": to_epoch(s.get("last_activity_at")),
            "held_at": to_epoch(s.get("held_at")),
            "needs": 0, "parked": 0, "parent_waits": 0,
            "children": [],
        }

    # The tree: a parent that is not on the board (archived, killed, never
    # known) makes its child a root, and says so.
    for r in rows.values():
        p = r["parent"]
        if p and p in rows and p != r["name"]:
            rows[p]["children"].append(r["name"])
        else:
            r["parent_gone"] = bool(p)
            r["parent"] = None

    def root_of(name: str) -> str:
        seen = set()
        while rows[name]["parent"] and name not in seen:
            seen.add(name)
            name = rows[name]["parent"]
        return name

    for r in rows.values():
        r["root"] = root_of(r["name"])

    needs: List[dict] = []
    parked: List[dict] = []
    dropped = 0
    for d in decisions:
        r = rows.get(d.get("session") or "")
        if r is None:
            dropped += 1
            continue
        item = dict(d)
        item["root"] = r["root"]
        item["kind_label"] = KIND_LABEL.get(item.get("kind"), item.get("kind"))
        if item.pop("for_parent", False):
            r["parent_waits"] += 1
            continue
        if r["live"]:
            r["needs"] += 1
            needs.append(item)
        else:
            r["parked"] += 1
            parked.append(item)
    needs.sort(key=_sort_key)
    parked.sort(key=_sort_key)

    def order(names: List[str]) -> List[str]:
        # live before ended, then most recently active first, then by name
        return sorted(names, key=lambda n: (not rows[n]["live"],
                                            -(rows[n]["last_activity_at"] or 0.0), n))

    trees: List[dict] = []
    for root in order([n for n, r in rows.items() if r["parent"] is None]):
        top = rows[root]
        if project and top["project"] != project:
            continue
        flat: List[dict] = []
        stack = [(root, 0)]
        guard = set()
        while stack:
            name, depth = stack.pop()
            if name in guard:
                continue
            guard.add(name)
            r = rows[name]
            node = {k: v for k, v in r.items() if k not in ("children", "root")}
            node["depth"] = depth
            node["child_count"] = len(r["children"])
            flat.append(node)
            for child in reversed(order(r["children"])):
                stack.append((child, depth + 1))
        tree_needs = [d for d in needs if d["root"] == root]
        tree_parked = [d for d in parked if d["root"] == root]
        acts = [n["last_activity_at"] for n in flat if n["last_activity_at"]]
        trees.append({
            "root": root,
            "project": top["project"],
            "issue": top["issue"],
            "task_line": top["task_line"],
            "active": any(n["live"] for n in flat),
            "sessions": len(flat),
            "live": sum(1 for n in flat if n["live"]),
            "busy": sum(1 for n in flat if n["live"] and n["status"] == "busy"),
            "ended": sum(1 for n in flat if not n["live"]),
            "needs": len(tree_needs),
            "parked": len(tree_parked),
            "oldest_need_at": min((d["opened_at"] for d in tree_needs if d["opened_at"]),
                                  default=None),
            "last_activity_at": max(acts, default=None),
            "nodes": flat,
        })

    # Active trees: those waiting on the person first (oldest wait first),
    # then those working, then the idle ones by recent activity.
    def tree_key(t):
        return (t["needs"] == 0, t["oldest_need_at"] or 0.0, t["busy"] == 0,
                -(t["last_activity_at"] or 0.0), t["root"])

    active = sorted((t for t in trees if t["active"]), key=tree_key)
    resting = sorted((t for t in trees if not t["active"]),
                     key=lambda t: (-(t["last_activity_at"] or 0.0), t["root"]))
    kept = {t["root"] for t in trees}
    needs = [d for d in needs if d["root"] in kept]
    parked = [d for d in parked if d["root"] in kept]
    projects = sorted({r["project"] for r in rows.values() if r["parent"] is None})
    return {
        "generated_at": now,
        "project": project or None,
        "projects": projects,
        "counts": {
            "needs": len(needs),
            "parked": len(parked),
            "active_trees": len(active),
            "resting_trees": len(resting),
            "live_sessions": sum(t["live"] for t in active),
            "busy_sessions": sum(t["busy"] for t in active),
            "dropped_decisions": dropped,
        },
        "needs": needs,
        "trees": active,
        "resting": resting,
        "parked": parked,
    }


# --------------------------------------------------------------------------- #
# reading the daemon
# --------------------------------------------------------------------------- #


def session_rows(manager) -> List[dict]:
    """The registry's records the board reads, as plain dicts."""
    from . import session as session_mod

    out = []
    for s in manager.list():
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
        out.append({
            "name": sdef.name, "parent": sdef.parent, "category": category,
            "status": status, "project": sdef.project, "issue": sdef.issue,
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


def collect(app: Mapping[str, Any], *, project: str = "") -> dict:
    """Read every source and build the board. Blocking: run off the loop."""
    manager = app["manager"]
    sessions = session_rows(manager)
    names = [s["name"] for s in sessions]
    decisions: List[dict] = []
    sources: Dict[str, str] = {}

    def read(label, fn):
        try:
            decisions.extend(fn())
            sources[label] = "ok"
        except Exception as exc:  # noqa: BLE001 - one source down, the rest still answer
            log.exception("workboard: %s unreadable", label)
            sources[label] = f"error: {exc}"

    gates = app.get("gates")
    if gates is not None:
        read("gates", lambda: gate_decisions(gates.rows(state="open", limit=GATE_LIMIT)))
    else:
        sources["gates"] = "absent"

    def requests():
        restart = app.get("restart_gate")
        return request_decisions(
            spawn=app["spawn_gate"].list() if app.get("spawn_gate") is not None else (),
            kill=app["kill_gate"].list() if app.get("kill_gate") is not None else (),
            adopt=app["adopt_gate"].list() if app.get("adopt_gate") is not None else (),
            restart=restart.get() if restart is not None else None,
        )

    read("requests", requests)
    qa = app.get("qa")
    if qa is not None:
        read("qa", lambda: qa_decisions(qa.rail()))
    else:
        sources["qa"] = "absent"
    read("asks", lambda: ask_decisions(plain_asks(app.get("threads"), names)))
    board = build(sessions, decisions, project=project)
    board["sources"] = sources
    return board


async def h_workboard(request: web.Request) -> web.Response:
    project = str(request.query.get("project") or "").strip()
    board = await asyncio.to_thread(collect, request.app, project=project)
    return web.json_response(board)


def install(app: web.Application) -> None:
    app.router.add_get("/api/workboard", h_workboard)
