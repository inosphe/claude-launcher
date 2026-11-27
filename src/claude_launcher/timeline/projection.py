"""Projection: ledger -> the view the page draws (read only).

Lanes (Y) follow claunch-al7b9 D2, in one of two lane modes. ``group``
picks it; ``group="session"`` is the page's default (the user's ask
2026-11-12, thread th-b8af04: "세션 위상으로 정렬해줘").

* ``session`` mode -- a lane is a session; the spawn tree orders the lanes
  inside a band (a child session's lane sits under the session that spawned
  it, indented), and the band is the category node of the session (its own
  item, else the category of an issue it works on; 「미분류」 otherwise).
* ``pm`` / ``cat`` modes (the issue tree) -- a lane is a beads issue; a
  session with no issue is its own lane;
  * L1 -- parent-child issues form the lane tree (a child lane sits under its
    parent, indented);
  * L2 -- the band is the (project, mesh) pair (``pm``) or the category node
    of the tree's root (or of any issue in it) (``cat``); trees with no node
    sit in the 「미분류」 band;
* project and mesh are overlays in every mode: segments of (lane, session
  span), drawn over the lanes and used only as the last tie-break among
  siblings.

The main timeline's x positions (D1: occurrence time, collisions pushed right
by a screen-space gap) depend on zoom, so the page computes them; this module
hands it the decisions in occurrence order.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from .ledger import Ledger

UNCATEGORIZED = "미분류"
NO_ISSUE = "이슈 없는 세션"
SYSTEM_LANE = "system"



# Daemon approval requests (kill / spawn / restart / adopt): addressed to the user, not
# to the session they name, so the focus filter keeps them on the line.
ALWAYS_SHOWN = frozenset({"kill", "spawn", "restart", "adopt"})

def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


#: Session partitions a person watches (user, th-4c735a 2026-11-10): running, hold
#: (and its delayed variant), paused -- plus any session whose workflow run is
#: still going. Everything else (killed, failed, archived without a live run) is
#: hidden from the view and counted in ``hidden``.
FOCUS_CATEGORIES = {"running", "hold", "delayed", "paused"}

#: Notice criteria words (web/static/app.js NOTICE_CRITERIA) -> timeline tier.
#: 0: fatal / urgent / expiring; 1: blocking (the default); 2: deferrable.
EXPIRING_S = 30 * 60

#: Demo-side rule until the workflow declares it (see th-4c735a): these
#: decisions read as ``deferrable``.
DEFERRABLE_RULES = (
    ("release-decision", "improv-worker-v2 settle 단계의 세션 정리 질문 (타임라인 규칙)"),
)


def decision_words(ev: dict, now: datetime) -> Dict[str, Any]:
    p = ev.get("payload") or {}
    card = p.get("card") or {}
    words = set(w for w in card.get("criteria") or [] if isinstance(w, str))
    if card.get("urgent"):
        words.add("urgent")
    if ev["source"] in ("gate", "qa", "ask", "kill", "spawn", "restart", "adopt", "plan", "wrapup"):
        words.add("blocking")
    deadline = p.get("deadline")
    if deadline:
        try:
            d = datetime.fromisoformat(str(deadline).replace("Z", "+00:00"))
            if (d - now).total_seconds() <= EXPIRING_S:
                words.add("expiring")
        except ValueError:
            pass
    rule = None
    label = (ev.get("title") or "") + " " + str(card.get("label") or "")
    for needle, why in DEFERRABLE_RULES:
        if needle in label:
            words.add("deferrable")
            rule = why
    if ev["source"] == "thread":
        words.add("deferrable")
        rule = "thread 보고: 사용자가 읽을 글 (사용자 지정 2026-11-10)"
    if ev["source"] == "wrapup":
        words.add("deferrable")
        rule = "wrapup 검토는 세션 진행을 막지 않음 (타임라인 규칙)"
    tier = 0 if words & {"fatal", "urgent", "expiring"} else (2 if "deferrable" in words else 1)
    return {"words": sorted(words), "tier": tier, "tier_rule": rule}


def last_active(doc: dict) -> str:
    return max((doc.get(k) or "") for k in ("last_activity_at", "last_output_at", "last_input_at", "exited_at",
                                              "created_at"))


def hidden_reason(sessions: Dict[str, dict], name: str, active_from: str) -> Optional[str]:
    """None when the focus filter keeps session ``name``; else the reason it
    is hidden."""
    if not name:
        return None
    doc = sessions.get(name)
    if not doc:
        return "기록 없음"
    if not (doc.get("category") in FOCUS_CATEGORIES or doc.get("run")):
        return doc.get("category") or "기록 없음"
    if active_from and last_active(doc) < active_from:
        return "비활성"
    return None


def row_hidden(r, sessions: Dict[str, dict], active_from: str) -> Optional[str]:
    """The focus filter over one ledger row: its session's reason, except an
    open daemon approval request, which waits on the user whatever the
    session it names (th-4c735a 2026-11-10)."""
    why = hidden_reason(sessions, r["session"], active_from)
    if why and r["kind"] == "decision" and r["state"] == "open" and r["source"] in ALWAYS_SHOWN:
        return None
    return why


def build_view(ledger: Ledger, hours: float, collector_status: dict, extra: dict,
               focus: bool = True, active_hours: float = 24,
               group: str = "pm") -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    t_from = _iso(now - timedelta(hours=hours))
    now_s = _iso(now)
    lane_mode = "session" if group == "session" else "issue"
    sessions = ledger.refs("sessions")
    issues = ledger.refs("issues")
    cats = ledger.ref("categories", {}) or {}
    meshes = ledger.ref("meshes", []) or []

    mesh_of: Dict[str, List[str]] = {}
    mesh_member: Dict[tuple, dict] = {}  # (mesh, session) -> {role, parent}
    for m in meshes:
        for mem in m.get("members") or []:
            if mem.get("session"):
                mesh_of.setdefault(mem["session"], []).append(m["name"])
                mesh_member[(m["name"], mem["session"])] = mem

    active_from = _iso(now - timedelta(hours=active_hours)) if active_hours > 0 else ""

    def why_hidden(name: str) -> Optional[str]:
        return hidden_reason(sessions, name, active_from)

    def watched(name: str) -> bool:
        return why_hidden(name) is None

    hidden = {"open_by_category": {}, "sessions": 0, "events": 0}

    # -- one session, several issues: one lane group (th-4c735a 2026-11-10) --
    # Issues a watched session works on (its own ``issue`` plus the fleet view's
    # link / assignee / task matches) are merged with union-find; the group's
    # lane is named after the representative issue and lists the others.
    links = ledger.ref("issue_sessions", {}) or {}
    issues_of: Dict[str, set] = {}
    for iid, names in links.items():
        for n in names:
            issues_of.setdefault(n, set()).add(iid)
    parent_uf: Dict[str, str] = {}

    def find(x: str) -> str:
        parent_uf.setdefault(x, x)
        while parent_uf[x] != x:
            parent_uf[x] = parent_uf[parent_uf[x]]
            x = parent_uf[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent_uf[max(ra, rb)] = min(ra, rb)

    primary: Dict[str, str] = {}
    if lane_mode == "issue":
        for name, doc in sessions.items():
            if focus and not watched(name):
                continue
            mine = set(issues_of.get(name, set()))
            if doc.get("issue"):
                mine.add(doc["issue"])
            if not mine:
                continue
            primary[name] = doc.get("issue") or sorted(mine)[0]
            first = sorted(mine)[0]
            for iid in mine:
                union(first, iid)
    groups: Dict[str, List[str]] = {}
    for iid in list(parent_uf):
        groups.setdefault(find(iid), []).append(iid)
    # representative: the issue the most recently active session is on
    rep_of: Dict[str, str] = {}
    for root, members in groups.items():
        best = None
        for name, iid in primary.items():
            if find(iid) == root:
                key = last_active(sessions.get(name) or {})
                if best is None or key > best[0]:
                    best = (key, iid)
        rep = best[1] if best else sorted(members)[0]
        for iid in members:
            rep_of[iid] = rep
    group_members: Dict[str, List[str]] = {}
    for iid, rep in rep_of.items():
        group_members.setdefault(rep, []).append(iid)

    def lane_of_session(name: str) -> str:
        if lane_mode == "session":
            # a session is its own lane whatever issue it works on: the Y
            # order is the spawn tree, not the board (user, 2026-11-12)
            return f"session:{name}" if name else SYSTEM_LANE
        if name in primary:
            return f"issue:{rep_of.get(primary[name], primary[name])}"
        s = sessions.get(name) or {}
        if s.get("issue"):
            return f"issue:{rep_of.get(s['issue'], s['issue'])}"
        return f"session:{name}" if name else SYSTEM_LANE

    rows = ledger.events_since(t_from)
    # Decisions the person marked ignored (``decision.ignore``, th-e526d4).
    # They stay on the canvas and in the full walk; the page drops them from
    # the waiting walk and the waiting count.
    ignored = ledger.ignored_keys()
    # Which sessions the mesh roster calls ``leader``: the landing marks and
    # the test-window spans are drawn on their session's lane and the page
    # labels that lane (claunch-mlarx, the user's ask 2026-11-12).
    leader_names = {mem.get("session") for m in meshes
                    for mem in (m.get("members") or []) if mem.get("role") == "leader"
                    and mem.get("session")}
    events = []
    lanes_used: Dict[str, dict] = {}
    for r in rows:
        why = row_hidden(r, sessions, active_from) if focus else None
        if why:
            hidden["events"] += 1
            if r["kind"] == "decision" and r["state"] == "open":
                hidden["open_by_category"][why] = hidden["open_by_category"].get(why, 0) + 1
            continue
        lane = lane_of_session(r["session"])
        ev = {"key": r["key"], "kind": r["kind"], "source": r["source"], "session": r["session"],
              "t": r["t"], "t_close": r["t_close"], "state": r["state"], "closer": r["closer"],
              "title": r["title"], "lane": lane}
        if r["kind"] == "decision":
            ev["ignored"] = r["key"] in ignored
            body = r["body"] or ""
            # an open decision carries a preview; a closed one is fetched when selected
            keep = 700 if r["state"] == "open" else 0
            ev["body"] = body[:keep]
            ev["body_more"] = len(body) > keep
            ev["payload"] = json.loads(r["payload"] or "{}")
            card = ev["payload"].get("card")
            if r["state"] != "open":
                ev["payload"] = {k: v for k, v in ev["payload"].items()
                                 if k in ("thread", "thread_title", "id", "seq")}
            elif isinstance(card, dict):  # the panel needs the options, not the card's prose twice
                ev["payload"]["card"] = {k: v for k, v in card.items() if k not in ("prompt", "prompt_md")}
            ev.update(decision_words(ev, now))
        elif r["kind"] in ("landing", "span"):
            # A landing transition or a test-window interval: a lane mark with
            # its own payload, and an interval's other end for the band.
            ev["payload"] = json.loads(r["payload"] or "{}")
            ev["excerpt"] = (r["body"] or "")[:240]
        else:
            ev["excerpt"] = (r["body"] or "")[:240]
            if THREAD_MSG.match(r["key"] or ""):
                # a thread message's thread and writer (claunch-5cijd.32): the
                # attention path's thread_msgs reads them
                p = json.loads(r["payload"] or "{}")
                ev["payload"] = {k: p[k] for k in THREAD_PAYLOAD if p.get(k) not in (None, "")}
        events.append(ev)
        info = lanes_used.setdefault(lane, {"first": r["t"], "last": r["t"], "open": 0})
        info["first"] = min(info["first"], r["t"])
        info["last"] = max(info["last"], r["t"])
        if r["kind"] == "decision" and r["state"] == "open":
            info["open"] += 1

    # sessions alive in the window keep their lane even without events
    for name, s in sessions.items():
        if focus and not watched(name):
            continue
        start = s.get("created_at") or t_from
        end = s.get("exited_at") if s.get("status") == "exited" else now_s
        if end and end >= t_from and start <= now_s:
            lanes_used.setdefault(lane_of_session(name), {"first": max(start, t_from),
                                                          "last": min(end or now_s, now_s), "open": 0})

    # -- lane tree (L1) ------------------------------------------------------
    def parent_lane(lane: str) -> Optional[str]:
        """The parent issue's lane; a parent inside the same group is skipped over."""
        if not lane.startswith("issue:"):
            return None
        me = lane[6:]
        rep = rep_of.get(me, me)
        cur = me
        for _ in range(12):
            p = (issues.get(cur) or {}).get("parent")
            if not p:
                # a merged group: the parent of any member that leaves the group
                for m in group_members.get(rep, []):
                    mp = (issues.get(m) or {}).get("parent")
                    if mp and rep_of.get(mp, mp) != rep:
                        return f"issue:{rep_of.get(mp, mp)}"
                return None
            if rep_of.get(p, p) != rep:
                return f"issue:{rep_of.get(p, p)}"
            cur = p
        return None

    lanes: Dict[str, dict] = {}

    def ensure(lane: str, depth_guard: int = 0) -> None:
        if lane in lanes or depth_guard > 12:
            return
        parent = parent_lane(lane)
        lanes[lane] = {"id": lane, "parent": parent, "children": [], "sessions": []}
        if parent:
            ensure(parent, depth_guard + 1)

    for lane in list(lanes_used):
        ensure(lane)
    for lane in lanes.values():
        if lane["parent"] and lane["parent"] in lanes:
            lanes[lane["parent"]]["children"].append(lane["id"])
    for name, s in sessions.items():
        lane = lane_of_session(name)
        if lane in lanes and (not focus or watched(name)):
            lanes[lane]["sessions"].append(name)

    def label(lane: dict) -> dict:
        lid = lane["id"]
        if lid.startswith("issue:"):
            i = issues.get(lid[6:]) or {}
            members = sorted(m for m in group_members.get(lid[6:], []) if m != lid[6:])
            return {"kind": "issue", "ref": lid[6:], "title": i.get("title") or lid[6:],
                    "status": i.get("status"), "workspace": i.get("workspace"),
                    "members": [{"id": m, "title": (issues.get(m) or {}).get("title") or m,
                                 "status": (issues.get(m) or {}).get("status")} for m in members]}
        if lid.startswith("session:"):
            s = sessions.get(lid[8:]) or {}
            return {"kind": "session", "ref": lid[8:],
                    "title": s.get("task") or f"(task 없음 · {s.get('role') or '역할 미지정'} · {s.get('status') or ''})",
                    "status": s.get("status")}
        return {"kind": "system", "ref": "", "title": "세션 밖의 사건"}

    def root_of(lid: str) -> str:
        seen = 0
        while lanes[lid]["parent"] and lanes[lid]["parent"] in lanes and seen < 12:
            lid = lanes[lid]["parent"]
            seen += 1
        return lid

    def category_of_tree(root: str) -> Optional[dict]:
        stack = [root]
        while stack:
            lid = stack.pop(0)
            key = ("issue:" + lid[6:]) if lid.startswith("issue:") else ("session:" + lid[8:])
            if key in cats:
                return cats[key]
            for name in lanes[lid]["sessions"]:
                if f"session:{name}" in cats:
                    return cats[f"session:{name}"]
            stack.extend(lanes[lid]["children"])
        return None

    def category_of_session(name: str) -> Optional[dict]:
        """The category node a session's lane is banded by.

        The session's own item first; a session is rarely filed itself, but
        the issues it works on are, so an issue's node (the session's own
        ``issue``, then its fleet links, lowest id first) is the fallback.
        Nothing filed: ``None`` -- the lane sits in 「미분류」.
        """
        hit = cats.get(f"session:{name}")
        if hit:
            return hit
        mine = set(issues_of.get(name, set()))
        doc = sessions.get(name) or {}
        if doc.get("issue"):
            mine.add(doc["issue"])
        for iid in sorted(mine):
            hit = cats.get(f"issue:{iid}")
            if hit:
                return hit
        return None

    def project_of(lid: str) -> str:
        for name in lanes[lid]["sessions"]:
            p = (sessions.get(name) or {}).get("project")
            if p:
                return p
        return ""

    def stat(lid: str) -> dict:
        return lanes_used.get(lid) or {"first": now_s, "last": t_from, "open": 0}

    def subtree_stat(lid: str) -> dict:
        out = dict(stat(lid))
        for c in lanes[lid]["children"]:
            sub = subtree_stat(c)
            out["first"] = min(out["first"], sub["first"])
            out["last"] = max(out["last"], sub["last"])
            out["open"] += sub["open"]
        return out

    # -- bands (L2) ----------------------------------------------------------
    roots = [lid for lid, l in lanes.items() if not l["parent"] or l["parent"] not in lanes]
    bands: Dict[str, dict] = {}
    band_of: Dict[str, tuple] = {}
    for root in roots:
        if lane_mode == "session" and root.startswith("session:"):
            cat = category_of_session(root[8:])
        else:
            cat = category_of_tree(root)
        if cat:
            name = " / ".join(cat.get("path") or [cat.get("label")])
        elif root.startswith("issue:"):
            name = UNCATEGORIZED
        elif root.startswith("session:"):
            name = UNCATEGORIZED if lane_mode == "session" else NO_ISSUE
        else:
            name = "기타"
        # ``path`` is the category node's path ([] when nothing filed): the
        # page's tier walk measures a category gap from it (claunch-rtkda).
        band_of[root] = (name, bool(cat),
                         list(cat.get("path") or [cat.get("label")]) if cat else [])
        b = bands.setdefault(name, {"name": name, "roots": [], "open": 0, "last": t_from,
                                    "first_open": None, "categorized": bool(cat)})
        b["roots"].append(root)
        st = subtree_stat(root)
        b["open"] += st["open"]
        b["last"] = max(b["last"], st["last"])

    open_first: Dict[str, str] = {}
    for ev in events:
        if ev["kind"] == "decision" and ev["state"] == "open":
            r = root_of(ev["lane"]) if ev["lane"] in lanes else ev["lane"]
            open_first[r] = min(open_first.get(r, ev["t"]), ev["t"])
    for b in bands.values():
        firsts = [open_first[r] for r in b["roots"] if r in open_first]
        b["first_open"] = min(firsts) if firsts else None

    def band_key(b: dict):
        # bands with waiting decisions first (oldest wait first), then most recent activity;
        # the catch-all bands last
        catch_all = b["name"] in (UNCATEGORIZED, NO_ISSUE, "기타")
        return (b["first_open"] is None, b["first_open"] or "", catch_all, _neg(b["last"]))

    def sibling_key(lid: str):
        st = subtree_stat(lid)
        return (st["first"], project_of(lid), lid)

    ordered: List[dict] = []
    if lane_mode == "session":
        ordered = _session_bands(lanes, stat, label, project_of, sessions, mesh_of,
                                 mesh_member, events, band_of)
    elif group == "pm":
        ordered = _pm_bands(lanes, stat, label, project_of, sessions, mesh_of, mesh_member,
                            lane_of_session, watched if focus else (lambda n: True), events)
    for b in (sorted(bands.values(), key=band_key) if not ordered else []):
        b_lanes = []

        def walk(lid: str, depth: int) -> None:
            l = lanes[lid]
            st = stat(lid)
            b_lanes.append({"id": lid, "depth": depth, "parent": l["parent"],
                            "sessions": l["sessions"], "open": st["open"],
                            "project": project_of(lid), **label(l)})
            for c in sorted(l["children"], key=sibling_key):
                walk(c, depth + 1)

        for root in sorted(b["roots"], key=sibling_key):
            walk(root, 0)
        ordered.append({"name": b["name"], "categorized": b["categorized"], "open": b["open"],
                        "lanes": b_lanes})

    # -- overlays + fork/join edges -----------------------------------------
    segments = []
    edges = []
    for name, s in sessions.items():
        lane = lane_of_session(name)
        if lane not in lanes or (focus and not watched(name)):
            continue
        start = s.get("created_at") or t_from
        end = s.get("exited_at") if s.get("status") == "exited" and s.get("exited_at") else now_s
        if end < t_from:
            continue
        segments.append({"session": name, "lane": lane, "start": max(start, t_from), "end": end,
                         "project": s.get("project") or "", "meshes": mesh_of.get(name, []),
                         "status": s.get("status"), "role": s.get("role")})
        parent = s.get("parent")
        if parent and parent in sessions:
            plane = lane_of_session(parent)
            if plane in lanes and plane != lane:
                if start >= t_from:
                    edges.append({"type": "fork", "from": plane, "to": lane, "t": start,
                                  "session": name})
                if s.get("status") == "exited" and s.get("exited_at") and s["exited_at"] >= t_from:
                    edges.append({"type": "join", "from": lane, "to": plane, "t": s["exited_at"],
                                  "session": name})

    decisions = sorted((e for e in events if e["kind"] == "decision"), key=lambda e: (e["t"], e["key"]))
    landings = sorted((e for e in events if e["kind"] == "landing"), key=lambda e: (e["t"], e["key"]))
    spans = sorted((e for e in events if e["kind"] == "span"), key=lambda e: (e["t"], e["key"]))
    return {
        "now": now_s, "from": t_from, "hours": hours, "version": ledger.version,
        "bands": ordered, "events": [e for e in events if e["kind"] not in ("decision", "landing", "span")],
        "decisions": decisions, "segments": segments, "edges": edges,
        # the person's unanswered thread messages, whatever their time, and
        # the range's answered ones (claunch-5cijd.27): the waits list's other
        # direction
        "user_waits": user_waits(ledger, sessions, active_from, focus, t_from),
        # A leader's landing-queue transitions, and every session's test-window
        # intervals (wait / hold, ``t_close`` NULL while still open). Both are
        # lane marks the page draws over the lanes (claunch-mlarx); they are
        # kept out of ``events`` so one mark is drawn once.
        "landings": landings, "spans": spans,
        "leaders": sorted(leader_names),
        "sessions": {n: {k: s.get(k) for k in ("status", "category", "run", "project", "issue", "role", "task", "parent")}
                     for n, s in sessions.items() if lane_of_session(n) in lanes},
        "focus": focus, "active_hours": active_hours, "group": group,
        "hidden": {**hidden, "sessions": sum(1 for n in sessions if not watched(n)),
                   "sessions_by_reason": _count(why_hidden(n) for n in sessions)} if focus else None,
        "collectors": collector_status, **extra,
    }


#: The fields a caller outside the timeline page reads from the view, per
#: ``shape`` (claunch-5cijd.28). The whole view of an hour was 0.8 MB, most of
#: it decision bodies and lane bands the attention path draws nothing from;
#: the attention path's waits list reads only the open decisions and whether
#: their session exited.
DECISION_FIELDS = ("key", "source", "session", "t", "t_close", "state", "title", "ignored")
PAYLOAD_FIELDS = ("item", "id", "thread", "cwd", "scope")
SHAPES = {
    # the waits list: open, unignored decisions and each session's status
    "waits": {"decisions": "open", "sessions": ("status",)},
    # the attention path's picture: every decision, the activity times, and
    # the session fields a row's label (issue, task), its parent before the
    # range (parent) and the waits list (status) read
    "path": {"decisions": "all", "activity": True, "threads": True,
             "sessions": ("status", "issue", "task", "parent")},
}

#: A thread message's ledger key: the person's (umsg), an agent's report
#: (tmsg) or question (ask), a guest session's (gmsg, claunch-5cijd.32).
THREAD_MSG = re.compile(r"^(umsg|tmsg|ask|gmsg):(th-[0-9a-z]+):(\d+)$")
#: who wrote it, by key prefix: the split of collect.thread_author
THREAD_AUTHOR = {"umsg": "user", "tmsg": "agent", "ask": "agent", "gmsg": "guest"}
#: the payload fields a thread message event keeps in the view
THREAD_PAYLOAD = ("thread", "thread_title", "seq", "guest", "owner")
#: how much of a message one thread_msgs entry carries: the tooltip line
#: shows its start (claunch-5cijd.32)
THREAD_MSG_BODY = 80


def thread_msgs(view: Dict[str, Any]) -> Dict[str, Any]:
    """Every thread message of the view's range, oldest first: the person's,
    an agent's report or question, and a guest session's (claunch-5cijd.32),
    each on the session its event is on -- the writer's for a guest, the
    thread owner's otherwise. Read from the view's own events and decisions:
    no ledger read of its own. A decision open from before the range (the
    view keeps it whatever its time) is not a message of the range.

    ``{"msgs": [...], "titles": {thread: title}}``. An entry is ``key``
    (``<prefix>:<thread>:<seq>``: the thread and the seq are read from it),
    ``session``, ``t``, ``author`` and ``body``; a guest's adds ``by`` and
    ``owner``, everyone else's owner is its session. A thread's title is said
    once in ``titles``: repeated on each entry it was a third of the list at
    168 hours (measure on claunch-5cijd.32)."""
    t_from = view.get("from") or ""
    out, titles = [], {}
    for e in list(view.get("events") or []) + list(view.get("decisions") or []):
        m = THREAD_MSG.match(e.get("key") or "")
        if not m or (e.get("t") or "") < t_from:
            continue
        p = e.get("payload") or {}
        title = p.get("thread_title") or ""
        if e.get("kind") == "decision":
            text = e.get("title") or ""
            if title and text.startswith(f"[{title}] "):
                text = text[len(title) + 3:]
        else:
            text = e.get("excerpt") or ""
        text = " ".join(text.split())
        author = THREAD_AUTHOR[m.group(1)]
        item = {"key": e["key"], "session": e.get("session"), "t": e.get("t"), "author": author,
                "body": text[:THREAD_MSG_BODY] + ("…" if len(text) > THREAD_MSG_BODY else "")}
        if author == "guest":
            item.update(by=p.get("guest") or e.get("session"), owner=p.get("owner") or "")
        if title:
            titles[m.group(2)] = title
        out.append(item)
    out.sort(key=lambda x: (x["t"] or "", x["key"]))
    return {"msgs": out, "titles": titles}


#: How much of a person's message a user wait carries: the list shows its
#: start, not the message (claunch-5cijd.27).
USER_WAIT_BODY = 140


def user_waits(ledger: Ledger, sessions: Dict[str, dict], active_from: str,
               focus: bool, t_from: str) -> List[Dict[str, Any]]:
    """The person's thread messages no agent has answered (state 'open', set
    by the threads collector), and the answered ones written since ``t_from``
    with ``answered`` the time of the first answer (state 'agent'), oldest
    first, through the same focus filter as the decisions: the other
    direction of the waits list, the person waiting on an agent
    (claunch-5cijd.27). Kept out of ``decisions`` -- nobody is asked to pick,
    and the decision counts and band order must not move."""
    out = []
    for r in ledger.user_waits(t_from):
        if focus and row_hidden(r, sessions, active_from):
            continue
        p = json.loads(r["payload"] or "{}")
        body = " ".join((r["body"] or "").split())
        out.append({"key": r["key"], "session": r["session"], "t": r["t"], "title": r["title"],
                    "body": body[:USER_WAIT_BODY] + ("…" if len(body) > USER_WAIT_BODY else ""),
                    "thread": p.get("thread"), "thread_title": p.get("thread_title"),
                    "seq": p.get("seq"), "answered": r["t_close"] if r["state"] == "agent" else None})
    return out


def build_waits(ledger: Ledger, hours: float, focus: bool = True,
                active_hours: float = 24) -> Dict[str, Any]:
    """The open decisions :func:`build_view` would answer, read alone: the
    ``waits`` shape without the range's events, the lanes and the bands
    (claunch-5cijd.28). An open decision is in the view whatever its time
    (``Ledger.events_since``), so ``hours`` fills the header and bounds only
    the answered user messages (:func:`user_waits`, claunch-5cijd.27). The same
    focus filter (:func:`row_hidden`) decides; ``shape_view(build_view(...),
    "waits")`` and ``shape_view(build_waits(...), "waits")`` agree, which
    tests/test_timeline.py holds."""
    now = datetime.now(timezone.utc)
    active_from = _iso(now - timedelta(hours=active_hours)) if active_hours > 0 else ""
    sessions = ledger.refs("sessions")
    ignored = ledger.ignored_keys()
    t_from = _iso(now - timedelta(hours=hours))
    decisions = []
    for r in ledger.open_decisions():
        if focus and row_hidden(r, sessions, active_from):
            continue
        decisions.append({"key": r["key"], "kind": r["kind"], "source": r["source"],
                          "session": r["session"], "t": r["t"], "t_close": r["t_close"],
                          "state": r["state"], "title": r["title"], "ignored": r["key"] in ignored,
                          "payload": json.loads(r["payload"] or "{}")})
    decisions.sort(key=lambda e: (e["t"], e["key"]))
    users = user_waits(ledger, sessions, active_from, focus, t_from)
    named = {d["session"] for d in decisions} | {u["session"] for u in users}
    return {"now": _iso(now), "from": t_from, "hours": hours,
            "version": ledger.version, "decisions": decisions, "user_waits": users,
            "sessions": {n: {"status": (sessions.get(n) or {}).get("status")} for n in named
                         if n in sessions}}


def shape_view(view: Dict[str, Any], shape: str) -> Dict[str, Any]:
    """The part of ``view`` (:func:`build_view`'s result) one :data:`SHAPES`
    entry names; the view itself is unchanged."""
    spec = SHAPES[shape]

    def decision(d: dict) -> dict:
        out = {k: d.get(k) for k in DECISION_FIELDS}
        p = d.get("payload") or {}
        out["payload"] = {k: p[k] for k in PAYLOAD_FIELDS if k in p}
        return out

    decs = view.get("decisions") or []
    if spec["decisions"] == "open":
        decs = [d for d in decs if d.get("state") == "open" and not d.get("ignored")]
    out: Dict[str, Any] = {k: view.get(k) for k in ("now", "from", "hours", "version")}
    out["shape"] = shape
    out["decisions"] = [decision(d) for d in decs]
    # the person's thread messages (unanswered, and the range's answered
    # ones): both shapes draw the waits list
    out["user_waits"] = list(view.get("user_waits") or [])
    keep = spec["sessions"]
    out["sessions"] = {n: {k: s.get(k) for k in keep} for n, s in (view.get("sessions") or {}).items()}
    if spec.get("threads"):
        threads = thread_msgs(view)
        out["thread_msgs"] = threads["msgs"]
        out["thread_titles"] = threads["titles"]
    if spec.get("activity"):
        for k in ("events", "spans"):
            out[k] = [{"session": e.get("session"), "t": e.get("t")} for e in view.get(k) or []]
    return out


NO_PROJECT = "project 없음"
NO_MESH = "mesh 없음"


ROLE_RANK = {"leader": 0, "worker+merger": 1, "merger": 1, "worker": 2, "free-role": 3,
             "reviewer": 4}


def _pm_bands(lanes, stat, label, project_of, sessions, mesh_of, mesh_member,
              lane_of_session, watched, events) -> List[dict]:
    """Bands by (project, mesh); lanes inside a band in topological order.

    Edges point parent -> child: the beads parent of an issue lane, the spawn
    parent of a session, and the session's parent in the mesh tree. Only edges
    inside one band order anything; an edge across bands does not move a lane.
    Among lanes free to go next (Kahn), a child of the most recently placed lane
    goes first, so a subtree stays contiguous; then the mesh role (leader,
    merger, worker, free-role, reviewer); then the earliest open decision; then
    the earliest activity. A cycle is broken by taking the lane with the fewest
    unplaced parents. Indent depth is the longest path from a source inside the
    band, capped at 4.
    """
    def mesh_main(lid: str) -> str:
        count: Dict[str, int] = {}
        for n in lanes[lid]["sessions"]:
            for m in mesh_of.get(n, [])[:1]:
                count[m] = count.get(m, 0) + 1
        return min(count, key=lambda m: (-count[m], m)) if count else NO_MESH

    key_of = {lid: (project_of(lid) or NO_PROJECT, mesh_main(lid)) for lid in lanes}

    def inherited(lid: str, guard: int = 0):
        # an ancestor issue with no session of its own sits with its first child
        if lanes[lid]["sessions"] or guard > 12:
            return key_of[lid]
        for c in lanes[lid]["children"]:
            k = inherited(c, guard + 1)
            if k != (NO_PROJECT, NO_MESH):
                return k
        return key_of[lid]
    key_of = {lid: inherited(lid) for lid in lanes}
    edges = set()
    for lid, l in lanes.items():
        if l["parent"] and l["parent"] in lanes:
            edges.add((l["parent"], lid))
    for name, doc in sessions.items():
        if not watched(name):
            continue
        pars = [doc.get("parent")] + [(mesh_member.get((m, name)) or {}).get("parent")
                                      for m in mesh_of.get(name, [])[:1]]
        for par in pars:
            if not par or par not in sessions:
                continue
            a, b = lane_of_session(par), lane_of_session(name)
            if a in lanes and b in lanes and a != b:
                edges.add((a, b))

    def role_rank(lid: str) -> int:
        mesh = key_of[lid][1]
        return min((ROLE_RANK.get((mesh_member.get((mesh, n)) or {}).get("role"), 5)
                    for n in lanes[lid]["sessions"]), default=5)
    first_open: Dict[str, str] = {}
    for ev in events:
        if ev["kind"] == "decision" and ev["state"] == "open" and ev["lane"] in lanes:
            first_open[ev["lane"]] = min(first_open.get(ev["lane"], ev["t"]), ev["t"])

    def prio(lid: str):
        fo = first_open.get(lid)
        return (role_rank(lid), fo is None, fo or "", stat(lid)["first"], lid)

    groups: Dict[tuple, List[str]] = {}
    for lid, k in key_of.items():
        groups.setdefault(k, []).append(lid)
    out = []
    for k, members in groups.items():
        mset = set(members)
        inc = {lid: set() for lid in members}
        outs = {lid: set() for lid in members}
        for a, b in edges:
            if a in mset and b in mset:
                inc[b].add(a)
                outs[a].add(b)
        order: List[str] = []
        depth: Dict[str, int] = {}
        left = set(members)
        placed_at: Dict[str, int] = {}
        while left:
            free = [x for x in left if not (inc[x] & left)]
            if not free:  # cycle: take the lane with the fewest unplaced parents
                free = [min(left, key=lambda x: (len(inc[x] & left), prio(x)))]
            nxt = min(free, key=lambda x: (-max((placed_at.get(p, -1) for p in inc[x]),
                                                 default=-1), prio(x)))
            placed_at[nxt] = len(order)
            depth[nxt] = min(4, max((depth.get(p, -1) + 1 for p in inc[nxt] if p in depth),
                                    default=0))
            order.append(nxt)
            left.discard(nxt)
        b_lanes = []
        for lid in order:
            l = lanes[lid]
            ps = [p for p in inc[lid] if p in depth]
            b_lanes.append({"id": lid, "depth": depth[lid], "parent": ps[0] if ps else None,
                            "sessions": l["sessions"], "open": stat(lid)["open"],
                            "project": project_of(lid), **label(l)})
        n_open = sum(stat(x)["open"] for x in members)
        fo = min((first_open[x] for x in members if x in first_open), default=None)
        last = max(stat(x)["last"] for x in members)
        out.append({"name": f"{k[0]} · {k[1]}", "project": k[0], "mesh": k[1],
                    "categorized": k[0] != NO_PROJECT, "open": n_open, "lanes": b_lanes,
                    "_key": (k[0] == NO_PROJECT, fo is None, fo or "", _neg(last))})
    out.sort(key=lambda b: b.pop("_key"))
    return out


def _session_bands(lanes, stat, label, project_of, sessions, mesh_of, mesh_member,
                   events, band_of) -> List[dict]:
    """Bands by category node; lanes are sessions in spawn-topology order.

    Edges point parent -> child: the session that spawned the other
    (``sessions[name].parent``) and its mesh parent (the tree the mesh roster
    draws). Only edges inside one band order anything; an edge across bands
    does not move a lane. Among lanes free to go next (Kahn), a child of the
    most recently placed lane goes first, so a subtree stays contiguous; then
    the mesh role (leader, merger, worker, free-role, reviewer); then the
    earliest open decision; then the earliest activity. A cycle is broken by
    taking the lane with the fewest unplaced parents. Indent depth is the
    longest path from a source inside the band, capped at 4.
    """
    def role_rank(lid: str) -> int:
        return min((ROLE_RANK.get((mesh_member.get((m, n)) or {}).get("role"), 5)
                    for n in lanes[lid]["sessions"] for m in mesh_of.get(n, [])[:1]), default=5)

    edges = set()
    # The spawn parent of each lane, kept apart from ``edges``: ordering uses
    # an edge only inside one band (:673), but the page's tier walk measures
    # distance across bands too, so it needs the parent itself (claunch-rtkda).
    spawn_par: Dict[str, str] = {}
    for name, doc in sessions.items():
        lid = f"session:{name}"
        if lid not in lanes:
            continue
        pars = [doc.get("parent")] + [(mesh_member.get((m, name)) or {}).get("parent")
                                      for m in mesh_of.get(name, [])[:1]]
        for par in pars:
            if not par or par not in sessions:
                continue
            a = f"session:{par}"
            if a in lanes and a != lid:
                edges.add((a, lid))
                spawn_par.setdefault(lid, a)

    first_open: Dict[str, str] = {}
    for ev in events:
        if ev["kind"] == "decision" and ev["state"] == "open" and ev["lane"] in lanes:
            first_open[ev["lane"]] = min(first_open.get(ev["lane"], ev["t"]), ev["t"])

    def prio(lid: str):
        fo = first_open.get(lid)
        return (role_rank(lid), fo is None, fo or "", stat(lid)["first"], lid)

    groups: Dict[str, List[str]] = {}
    for lid in lanes:
        groups.setdefault(band_of.get(lid, (UNCATEGORIZED, False))[0], []).append(lid)
    out = []
    for name, members in groups.items():
        mset = set(members)
        inc = {lid: set() for lid in members}
        for a, b in edges:
            if a in mset and b in mset:
                inc[b].add(a)
        order: List[str] = []
        depth: Dict[str, int] = {}
        left = set(members)
        placed_at: Dict[str, int] = {}
        while left:
            free = [x for x in left if not (inc[x] & left)]
            if not free:  # cycle: take the lane with the fewest unplaced parents
                free = [min(left, key=lambda x: (len(inc[x] & left), prio(x)))]
            nxt = min(free, key=lambda x: (-max((placed_at.get(p, -1) for p in inc[x]),
                                                 default=-1), prio(x)))
            placed_at[nxt] = len(order)
            depth[nxt] = min(4, max((depth.get(p, -1) + 1 for p in inc[nxt] if p in depth),
                                    default=0))
            order.append(nxt)
            left.discard(nxt)
        b_lanes = []
        for lid in order:
            l = lanes[lid]
            ps = [p for p in inc[lid] if p in depth]
            b_lanes.append({"id": lid, "depth": depth[lid], "parent": ps[0] if ps else None,
                            "spawn_parent": spawn_par.get(lid),
                            "category_path": band_of.get(lid, (UNCATEGORIZED, False, []))[2],
                            "sessions": l["sessions"], "open": stat(lid)["open"],
                            "project": project_of(lid), **label(l)})
        n_open = sum(stat(x)["open"] for x in members)
        fo = min((first_open[x] for x in members if x in first_open), default=None)
        last = max(stat(x)["last"] for x in members)
        cat = any(band_of.get(x, (name, False))[1] for x in members)
        out.append({"name": name, "categorized": cat, "open": n_open, "lanes": b_lanes,
                    "_key": (not cat, fo is None, fo or "", _neg(last))})
    out.sort(key=lambda b: b.pop("_key"))
    return out


def _count(values) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for v in values:
        if v:
            out[v] = out.get(v, 0) + 1
    return out


def _neg(iso: str) -> str:
    # sort descending on an ISO string inside an ascending key
    return "".join(chr(0x10FFFF - ord(c)) if c.isdigit() else c for c in iso)
