"""Projection: ledger -> the view the page draws (read only).

Lanes (Y) follow claunch-al7b9 D2:

* a lane is a beads issue; a session with no issue is its own lane;
* L1 -- parent-child issues form the lane tree (a child lane sits under its
  parent, indented);
* L2 -- the category node of the tree's root (or of any issue in it) is the
  band the tree sits in; trees with no node sit in the 「미분류」 band;
* project and mesh are overlays: segments of (lane, session span), drawn over
  the lanes and used only as the last tie-break among siblings.

The main timeline's x positions (D1: occurrence time, collisions pushed right
by a screen-space gap) depend on zoom, so the page computes them; this module
hands it the decisions in occurrence order.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from ledger import Ledger

UNCATEGORIZED = "미분류"
NO_ISSUE = "이슈 없는 세션"
SYSTEM_LANE = "system"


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
    ("release-decision", "improv-worker-v2 settle 단계의 세션 정리 질문 (데모 규칙)"),
)


def decision_words(ev: dict, now: datetime) -> Dict[str, Any]:
    p = ev.get("payload") or {}
    card = p.get("card") or {}
    words = set(w for w in card.get("criteria") or [] if isinstance(w, str))
    if card.get("urgent"):
        words.add("urgent")
    if ev["source"] in ("gate", "qa", "ask", "kill", "spawn", "restart", "plan", "wrapup"):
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
    if ev["source"] == "wrapup":
        words.add("deferrable")
        rule = "wrapup 검토는 세션 진행을 막지 않음 (데모 규칙)"
    tier = 0 if words & {"fatal", "urgent", "expiring"} else (2 if "deferrable" in words else 1)
    return {"words": sorted(words), "tier": tier, "tier_rule": rule}


def build_view(ledger: Ledger, hours: float, collector_status: dict, extra: dict,
               focus: bool = True) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    t_from = _iso(now - timedelta(hours=hours))
    now_s = _iso(now)
    sessions = ledger.refs("sessions")
    issues = ledger.refs("issues")
    cats = ledger.ref("categories", {}) or {}
    meshes = ledger.ref("meshes", []) or []

    mesh_of: Dict[str, List[str]] = {}
    for m in meshes:
        for mem in m.get("members") or []:
            if mem.get("session"):
                mesh_of.setdefault(mem["session"], []).append(m["name"])

    def watched(name: str) -> bool:
        if not name:
            return True
        doc = sessions.get(name)
        if not doc:
            return False
        return doc.get("category") in FOCUS_CATEGORIES or bool(doc.get("run"))

    hidden = {"open_by_category": {}, "sessions": 0, "events": 0}

    def lane_of_session(name: str) -> str:
        s = sessions.get(name) or {}
        if s.get("issue"):
            return f"issue:{s['issue']}"
        return f"session:{name}" if name else SYSTEM_LANE

    rows = ledger.events_since(t_from)
    events = []
    lanes_used: Dict[str, dict] = {}
    for r in rows:
        if focus and not watched(r["session"]):
            hidden["events"] += 1
            if r["kind"] == "decision" and r["state"] == "open":
                cat = (sessions.get(r["session"]) or {}).get("category") or "기록 없음"
                hidden["open_by_category"][cat] = hidden["open_by_category"].get(cat, 0) + 1
            continue
        lane = lane_of_session(r["session"])
        ev = {"key": r["key"], "kind": r["kind"], "source": r["source"], "session": r["session"],
              "t": r["t"], "t_close": r["t_close"], "state": r["state"], "closer": r["closer"],
              "title": r["title"], "lane": lane}
        if r["kind"] == "decision":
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
        else:
            ev["excerpt"] = (r["body"] or "")[:240]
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
        if lane.startswith("issue:"):
            p = (issues.get(lane[6:]) or {}).get("parent")
            return f"issue:{p}" if p else None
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
            return {"kind": "issue", "ref": lid[6:], "title": i.get("title") or lid[6:],
                    "status": i.get("status"), "workspace": i.get("workspace")}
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
    for root in roots:
        cat = category_of_tree(root)
        if cat:
            name = " / ".join(cat.get("path") or [cat.get("label")])
        elif root.startswith("issue:"):
            name = UNCATEGORIZED
        elif root.startswith("session:"):
            name = NO_ISSUE
        else:
            name = "기타"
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
    for b in sorted(bands.values(), key=band_key):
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
    return {
        "now": now_s, "from": t_from, "hours": hours, "version": ledger.version,
        "bands": ordered, "events": [e for e in events if e["kind"] != "decision"],
        "decisions": decisions, "segments": segments, "edges": edges,
        "sessions": {n: {k: s.get(k) for k in ("status", "category", "run", "project", "issue", "role", "task", "parent")}
                     for n, s in sessions.items() if lane_of_session(n) in lanes},
        "focus": focus, "hidden": {**hidden, "sessions": sum(
            1 for n in sessions if not watched(n))} if focus else None,
        "collectors": collector_status, **extra,
    }


def _neg(iso: str) -> str:
    # sort descending on an ISO string inside an ascending key
    return "".join(chr(0x10FFFF - ord(c)) if c.isdigit() else c for c in iso)
