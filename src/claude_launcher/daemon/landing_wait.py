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
        if node.label in ("await-landing", "landing-nudge") or (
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
