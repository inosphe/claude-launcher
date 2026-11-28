"""Join worker rail snapshots to landing owners, once per owner per poll."""
from __future__ import annotations

import time

from ..cflow2 import ir, landing_receipts, runtime
from ..cflow2.store import RunStore, StoreError


def worker_route(state: dict, chart) -> dict | None:
    """Only the current submission's await/nudge/loop-limit interval."""
    waiting = False
    for iid in state.get("active", []):
        inst = state.get("inst", {}).get(iid, {})
        try:
            node = chart.node(inst.get("node"))
        except ir.IRError:
            continue
        # ``landing-watch`` is where the wait stands from claunch-az237.20 on;
        # ``await-landing`` and the old ``await`` loop are what runs started
        # before it stand on.
        if node.label in ("landing-watch", "await-landing", "landing-nudge") or (
                node.label == "await" and chart.by_label("await-landing") is not None):
            waiting = True
    if not waiting:
        return None
    route = state.get("landing_request")
    latest = state.get("landing_request_trigger")
    if latest and (route or {}).get("trigger_id") != latest:
        return {"pending": True}
    if not route or route.get("worker_run") != state.get("run_id") or \
            route.get("worker_round") != runtime.round_of(state, chart):
        pending = any(t.get("do") == "enqueue-landing" or
                      str((t.get("push") or {}).get("to")) in ("parent:landing", "leader:landing")
                      for t in state.get("triggers", []))
        return {"pending": True} if pending else {"legacy": True}
    # The new integration-request result supersedes an older attempt before
    # its trigger has routed. Do not display the old acknowledgement then.
    result = state.get("result", {}).get("integration-request", {})
    tip = (result.get("value") or {}).get("tip")
    if tip and tip != route.get("tip"):
        if route.get("failure"):
            return route
        return {"pending": True}
    return route


def enrich(rows: dict, now: float | None = None) -> None:
    now = time.time() if now is None else now
    owners = {}
    for row in rows.values():
        route = row.pop("_landing_route", None)
        if route is None:
            continue
        if route.get("legacy"):
            row["landing_wait"] = {"state": "unsupported", "message": "접수 정보 미지원(구형 요청)"}
            continue
        if route.get("pending"):
            row["landing_wait"] = {"state": "routing", "message": "라우팅 결과 확인 중"}
            continue
        if route.get("failure"):
            row["landing_wait"] = {"state": "failed", "message": route["failure"]}
            continue
        if not route.get("supported"):
            row["landing_wait"] = {"state": "unsupported", "message": "접수 정보 미지원(v1 큐)",
                                   "owner": route.get("owner")}
            continue
        key = (route["owner_cwd"], route["owner_scope"])
        if key not in owners:
            try:
                owners[key] = RunStore(*key).load_state()
            except (StoreError, OSError, ValueError):
                owners[key] = None
        owner = owners[key]
        if owner is None:
            row["landing_wait"] = {"state": "unavailable", "message": "큐 소유 실행을 읽을 수 없음",
                                   "owner": route.get("owner")}
        else:
            view = landing_receipts.project(owner, route, now)
            view["owner_run_status"] = owner.get("status")
            if owner.get("status") in ("done", "aborted") and view.get("state") != "landed":
                view["freshness"] = "stale"
                view["expected_start"] = None
            row["landing_wait"] = view


def loop_limit_landing(route: dict | None, now: float | None = None) -> dict | None:
    """Who holds the landing request and where it stands in their queue, for
    the loop-limit card of a worker whose landing request is queued
    (claunch-az237.16.1). On the queued path that card is the one signal a
    person sees (claunch-az237.16 DECISION A), so it names whom to ask.

    ``route`` is :func:`worker_route`'s value. ``None`` when there is none.
    ``position``/``total`` are ``None`` when the owner's queue cannot place
    the request -- unknown is not 0, and the text says so."""
    if route is None:
        return None
    rows = {"row": {"_landing_route": dict(route)}}
    enrich(rows, now)
    view = rows["row"].get("landing_wait")
    if not view:
        return None
    pos = view.get("position") if isinstance(view.get("position"), dict) else {}
    index = pos.get("index")
    total = pos.get("total")
    return {"owner": view.get("owner") or route.get("owner"),
            "position": index if isinstance(index, int) else None,
            "total": total if isinstance(total, int) else None,
            "state": view.get("state")}


def landing_text(hint: dict | None) -> str:
    """One line for :func:`loop_limit_landing`: ``landing owner s29 · queue
    position 2/3 (1 ahead)``; an unknown position reads ``unknown``."""
    if not hint:
        return ""
    owner = hint.get("owner") or "unknown"
    index, total = hint.get("position"), hint.get("total")
    if index is None:
        where = "queue position unknown"
    else:
        where = f"queue position {index}/{total if total is not None else '?'} ({index - 1} ahead)"
    return f"landing owner {owner} · {where}"
