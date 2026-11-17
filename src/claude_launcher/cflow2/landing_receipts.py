"""Durable landing acknowledgements, separate from git's landing verdict.

The owner run stores receipts in the same transaction as collection pushes.
Readers join them to current collection rows by sequence, never by prose or
tip alone. All functions taking a Run are called under its store lock.
"""
from __future__ import annotations

import copy
import hashlib
import math
from datetime import datetime
from typing import Any

PHASES = ("queued", "preflight", "preview", "merging", "deferred")
PROCESSING = ("preflight", "preview", "merging")


def request_id(run: str, token: str) -> str:
    return "lr-" + hashlib.sha256(f"{run}\0{token}".encode()).hexdigest()[:32]


def routed_request_id(state: dict, token: str) -> str:
    """Recover a replay's receipt even after explicit owner-run adoption."""
    rid = request_id(state["run_id"], token)
    if rid in state.get("landing_receipts", {}):
        return rid
    for rec in views(state):
        if any(request_id(old, token) == rec["request_id"] for old in rec.get("adopted_from", [])):
            return rec["request_id"]
    return rid


def token_of(tid: str, item: dict, by: str) -> str:
    # Trigger record indices belong to one submitted batch.
    if tid and tid.rpartition(":")[2].isdigit():
        return tid.rpartition(":")[0]
    return tid or f"manual:{by}:{item.get('requested_by')}:{item.get('branch')}:{item.get('tip')}"


def observe_push(r: Any, event: dict, by: str, tid: str | None) -> None:
    item = event.get("item") or {}
    if not all(item.get(k) for k in ("issue", "tip", "branch", "requested_by")):
        return
    rid = request_id(r.state["run_id"], token_of(tid or "", item, by))
    receipts = r.state.setdefault("landing_receipts", {})
    if event.get("replay"):
        return
    rec = receipts.setdefault(rid, {
        "request_id": rid, "owner_run": r.state["run_id"],
        "requested_by": item["requested_by"], "branch": item["branch"],
        "tip": item["tip"], "rows": {}, "registered_at": r.now,
        "revision": 0, "ack": None,
    })
    if rec.get("ack") is not None:
        rec["ack"] = None
        rec["revision"] += 1
    rec["rows"][item["issue"]] = item["seq"]
    # Retain history in the journal; bound the state to live requests plus
    # recent completed attempts, even on a long lived leader service run.
    if len(receipts) > 256:
        current = {i.get("issue"): i.get("seq") for i in
                   r.state.get("collections", {}).get("landing", {}).get("items", [])
                   if i.get("status") not in ("landed", "rejected")}
        for key, old in list(receipts.items()):
            if len(receipts) <= 256:
                break
            if key != rid and not any(current.get(i) == seq for i, seq in old["rows"].items()):
                del receipts[key]
    r.emit("landing_receipt_registered", request_id=rid, issue=item["issue"], tip=item["tip"])


def views(state: dict) -> list[dict]:
    rows = {i.get("issue"): i for i in state.get("collections", {}).get("landing", {}).get("items", [])}
    out = []
    for rec in state.get("landing_receipts", {}).values():
        current = [rows[i] for i, seq in rec["rows"].items()
                   if i in rows and rows[i].get("seq") == seq and rows[i].get("tip") == rec["tip"]]
        if not current:
            continue
        v = copy.deepcopy(rec)
        v["issues"] = [i["issue"] for i in current]
        statuses = {i.get("status", "requested") for i in current}
        v["queue_status"] = next((s for s in ("rejected", "deferred", "requested", "waiting", "landed")
                                  if s in statuses), "requested")
        if (v.get("ack") or {}).get("phase") == "deferred" and v["queue_status"] != "deferred":
            v["ack"] = None
        v["complete"] = len(current) == len(rec["rows"]) and rec.get("batch_complete", True)
        v["target"] = state.get("landing_receipt_target")
        v["pr_url"] = current[0].get("pr_url")
        v["note"] = current[0].get("note")
        out.append(v)
    return out


def inherit(r: Any, previous: dict) -> None:
    """Adopt only rows the collection lifecycle actually carried over."""
    rows = {i.get("issue"): i for i in r.state.get("collections", {}).get("landing", {}).get("items", [])}
    for rid, old in previous.get("landing_receipts", {}).items():
        if not all(i in rows and rows[i].get("seq") == seq and rows[i].get("tip") == old["tip"]
                   for i, seq in old["rows"].items()):
            continue
        rec = copy.deepcopy(old)
        rec.update(owner_run=r.state["run_id"], ack=None, revision=old["revision"] + 1)
        rec["adopted_from"] = list(dict.fromkeys(old.get("adopted_from", []) + [previous["run_id"]]))
        r.state.setdefault("landing_receipts", {})[rid] = rec
        r.emit("landing_receipt_adopted", request_id=rid, owner_run=r.state["run_id"])
    if r.state.get("landing_receipts"):
        r.state["landing_receipt_target"] = previous.get("landing_receipt_target")


def epoch(value: Any, label: str) -> float:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError
            value = parsed.timestamp()
        except ValueError:
            raise ValueError(f"{label} must be a timezone-qualified timestamp") from None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label} must be a finite timestamp")
    return float(value)


def apply_ack(r: Any, updates: Any, owner_run: str) -> list[dict]:
    if owner_run != r.state.get("run_id"):
        raise ValueError("landing owner run changed; read the current receipts")
    if not isinstance(updates, list) or not updates or len(updates) > 100:
        raise ValueError("updates must contain 1..100 acknowledgements")
    current = {v["request_id"]: v for v in views(r.state)}
    changes, seen = [], set()
    for update in updates:
        if not isinstance(update, dict):
            raise ValueError("each update must be an object")
        unknown = set(update) - {"request_id", "expected_revision", "expected_tip", "phase",
                                 "order_key", "message", "review_by", "expected_start"}
        if unknown:
            raise ValueError("unknown acknowledgement fields: " + ", ".join(sorted(unknown)))
        rid = update.get("request_id")
        if not isinstance(rid, str) or rid in seen or rid not in current:
            raise ValueError("unknown, superseded or duplicate request_id")
        seen.add(rid)
        rec = current[rid]
        revision = update.get("expected_revision")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision != rec["revision"]:
            raise ValueError(f"revision conflict for {rid}; read the current receipts")
        if update.get("expected_tip") != rec["tip"]:
            raise ValueError(f"tip conflict for {rid}")
        phase = update.get("phase")
        if phase not in PHASES:
            raise ValueError(f"phase must be one of {', '.join(PHASES)}")
        if not rec["complete"] or rec["queue_status"] in ("landed", "rejected"):
            raise ValueError("cannot acknowledge an incomplete or settled request")
        if (phase == "deferred") != (rec["queue_status"] == "deferred"):
            raise ValueError("deferred phase must agree with the landing queue status")
        message = update.get("message")
        if not isinstance(message, str) or not message.strip() or len(message) > 240:
            raise ValueError("message must contain 1..240 characters")
        order = update.get("order_key")
        if isinstance(order, bool) or not isinstance(order, int) or order < 0:
            raise ValueError("order_key must be a nonnegative integer")
        review = epoch(update.get("review_by", r.now + 600), "review_by")
        if not r.now < review <= r.now + 86400:
            raise ValueError("review_by must be within the next 24 hours")
        expected = update.get("expected_start")
        if expected is not None:
            if phase != "queued" or not isinstance(expected, dict):
                raise ValueError("expected_start is only allowed for queued requests")
            early = epoch(expected.get("earliest"), "expected_start.earliest")
            late = epoch(expected.get("latest"), "expected_start.latest")
            if early > late or late <= r.now or late > r.now + 86400:
                raise ValueError("expected_start must be ordered and within the next 24 hours")
            expected = {"earliest": early, "latest": late, "source": "leader_estimate"}
        changes.append((rid, {"phase": phase, "message": message.strip(), "order_key": order,
                              "review_by": review, "expected_start": expected,
                              "updated_at": r.now,
                              "acknowledged_at": (rec.get("ack") or {}).get("acknowledged_at", r.now)}))
    # Validate the entire reordering before touching any receipt.
    for rid, ack in changes:
        rec = r.state["landing_receipts"][rid]
        rec["ack"] = ack
        rec["revision"] += 1
        r.emit("landing_receipt_updated", request_id=rid, revision=rec["revision"], ack=ack)
    return views(r.state)


def project(state: dict, route: dict, now: float) -> dict:
    """A worker's view of its exact submitted request; no I/O or writes."""
    all_views = views(state)
    rec = next((v for v in all_views if v["request_id"] == route.get("request_id")), None)
    if state.get("run_id") != route.get("owner_run") and \
            (not rec or route.get("owner_run") not in rec.get("adopted_from", [])):
        return {"state": "owner-changed", "message": "큐 소유 실행 변경 · 재접수 필요"}
    if not rec or rec["tip"] != route.get("tip") or rec["requested_by"] != route.get("worker"):
        return {"state": "unavailable", "message": "접수 정보 없음 · 재요청 또는 큐 정리됨"}
    ack = rec.get("ack")
    status = rec["queue_status"]
    # A deferred->requested lifecycle reset needs a new acknowledgement.
    if ack and ack["phase"] == "deferred" and status != "deferred":
        ack = None
    phase = status if status in ("landed", "rejected", "deferred") else (ack or {}).get("phase", "unacknowledged")
    # A new queue round requires a new plan, even if an old receipt survives.
    stale = bool(ack and (now >= ack["review_by"] or
                         (ack.get("expected_start") and now > ack["expected_start"]["latest"])))
    candidates = [v for v in all_views if v["queue_status"] in ("requested", "waiting") and v["complete"]]
    planned = bool(ack)
    candidates = [v for v in candidates if bool(v.get("ack")) == planned]
    candidates.sort(key=lambda v: (0 if (v.get("ack") or {}).get("phase") in PROCESSING else 1,
                                   (v.get("ack") or {}).get("order_key", 0),
                                   v["registered_at"], v["request_id"]))
    ids = [v["request_id"] for v in candidates]
    complete = rec["complete"] and set(rec["issues"]) == set(route.get("issues", []))
    position = None
    if rec["request_id"] in ids and complete:
        position = {"index": ids.index(rec["request_id"]) + 1, "total": len(ids),
                    "basis": "leader_plan" if planned else "registration", "provisional": not planned}
    message = (ack or {}).get("message", "큐 등록됨 · 리더 접수 대기")
    if status == "landed":
        message = "큐에서 git 착지 확인됨"
    elif status == "rejected":
        message = rec.get("note") or "큐에서 요청 거절됨"
    elif status == "deferred" and (ack or {}).get("phase") != "deferred":
        message = rec.get("note") or "큐에서 보류됨 · 리더 응답 갱신 대기"
    return {"request_id": rec["request_id"], "revision": rec["revision"], "state": phase,
            "queue_status": status, "tip": rec["tip"], "issues": rec["issues"],
            "pr_url": rec["pr_url"], "target": rec["target"], "position": position,
            "registered_at": rec["registered_at"], "updated_at": (ack or {}).get("updated_at"),
            "review_by": (ack or {}).get("review_by"), "freshness": "stale" if stale else "fresh",
            "expected_start": None if stale or not complete or phase != "queued" else ack.get("expected_start"),
            "message": message,
            "owner_run": state.get("run_id"),
            "partial": not complete, "owner": route["owner"]}
