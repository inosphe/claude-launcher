"""Mechanical facts about cflow v2 runs, for retrospectives (claunch-1uvx5.7/.8).

Three readers share this module:

* the session retrospective's quiet path (D-3a): whether to write a
  retrospective is the session's own pick at improv-worker-v2's
  ``retro-choice`` (retrospect | skip, the user's decision -- not judged
  mechanically). On skip, ``claunch retrospection quiet`` files a one-line
  record with the pick's reason (read here from the journal, ``pick``) and
  no agent turn is spent. The mechanical signals -- rework, a gate rejection,
  human intervention, a landing detour, a slow round, a failure -- are kept
  as recorded facts beside the pick, so the cross-session analysis can
  compare "the agent skipped" with "signals were present"
  (``claunch retrospection signals`` prints them for a person).
* the Retrospection record: the facts of the run (:func:`run_facts`) are
  stored with the record as JSON, so a later analysis has them even after the
  worktree holding the journal is gone (D-3b's record format).
* the retrospection workflow (improv-retrospection-v2): ``claunch
  retrospection collect`` aggregates many runs' journals and records into one
  compact table -- per node visits, time, rework, rejections, waits; signal
  frequency; recurring findings -- so the analysing agent reads a table, not
  raw journals.

Everything here is a pure function of journal events (a list of dicts as
``journal.jsonl`` holds them) except the small file helpers at the end. The
signal thresholds are module constants so a test, the CLI and the workflow
text quote the same numbers.
"""
from __future__ import annotations

import hashlib
import json
import re
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

#: Version of the facts document stored with a record.
FACTS_VERSION = 1

#: The signal ids, in the order they are reported.
SIGNALS = ("rework", "rejection", "human", "landing", "slow_round", "failure")

#: A task node reported more than once within one round is rework. These are
#: the nodes that do the round's work; the other tasks repeat by design
#: (landing-nudge, ask-frame, merge-ready ...), so they are not counted.
REWORK_NODES = ("work", "implement", "targeted-test", "commit", "integration-validation")

#: An ask answered with one of these is a rejection: the reviewer, the parent
#: or a person sent the work back or refused the step.
REJECT_DECISIONS = ("changes", "revise", "reject", "decline", "declined", "rework", "hold",
                    "request-changes")

#: Events a person caused outside the graph's own questions: a forced move,
#: an approved move, a step-out, a changed input, a task reported for the
#: driver, an abort. ``by == "user"`` is how the engine journals a person.
HUMAN_EVENTS = ("forced", "move_approved", "stepped_out", "input_set", "reported", "cursor_moved")

#: Landing detours: options of the landing choices and answers of the landing
#: questions that mean the first landing attempt did not hold.
LANDING_OPTIONS = ("rebase", "declined", "reopen", "no-target", "escalate")
LANDING_DECISIONS = ("rebase-and-repost", "freeze-and-close", "merge-by-person", "retry")

#: A round whose wall time is above this is slow. The 2026-11-30 measurement
#: (claunch-1uvx5) put the merged round's median at 143 minutes; over the 1,083
#: improv-worker-v2 journals on this machine (claunch-1uvx5.7) the round
#: median was 103 min and p90 758 min, and 240 min marked 337 runs slow, 480
#: min 221. 480 is the value; ``--max-round-minutes`` overrides it.
MAX_ROUND_MINUTES = 480

#: Task outcomes that are failures (a task reported with one of these).
FAIL_OUTCOMES = ("fail", "failed", "stall")

#: Node types whose entered->left time is a step's time.
LEAF_TYPES = ("task", "wait", "choose", "ask", "timeout")

#: Waiting node types (time spent there is waiting, not working).
WAIT_TYPES = ("wait", "choose", "ask", "timeout")

_CAP = 20

#: The choice where a session decides whether to write a retrospective
#: (improv-worker-v2 settle, claunch-1uvx5.7: the agent's judgment, two
#: options). Its ``selected`` line carries the option and the reason.
PICK_NODE = "retro-choice"
PICK_OPTIONS = ("retrospect", "skip")


def _ts(text: Any) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(text)).timestamp()
    except (TypeError, ValueError):
        return None


def label_of(ev: Dict[str, Any]) -> str:
    """The node's short name: its label, else the last path component."""
    lab = ev.get("label")
    if lab:
        return str(lab)
    node = str(ev.get("node") or "")
    return node.rsplit("/", 1)[-1]


def _short(ev: Dict[str, Any], *keys: str) -> Dict[str, Any]:
    out = {"node": label_of(ev), "ts": ev.get("ts")}
    for k in keys:
        if ev.get(k) not in (None, ""):
            out[k] = ev.get(k)
    return out


def definition_digest(path: Optional[Path]) -> str:
    """sha256 (12 hex) of a run's definition snapshot, '' when unreadable."""
    if not path:
        return ""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]
    except OSError:
        return ""


def run_facts(events: List[Dict[str, Any]], *, definition: str = "") -> Dict[str, Any]:
    """The mechanical facts of one run from its journal events.

    ``definition`` is the digest of the run's definition snapshot when the
    caller can read it (:func:`definition_digest` of the slot's chart file).
    Lists are capped at 20 entries; their full sizes are in ``counts``."""
    started = next((e for e in events if e.get("event") == "started"), {})
    open_: Dict[str, Tuple[float, str, str, int]] = {}
    nodes: Dict[str, Dict[str, Any]] = {}
    # reports per (round, work item, node): a second report of a work node
    # inside one item of one round is rework; a new item is not
    per_round: Dict[Tuple[int, int, str], int] = {}
    rounds: List[Dict[str, Any]] = []
    rnd = 0
    item = 0
    lists: Dict[str, List[Dict[str, Any]]] = {k: [] for k in
                                               ("rejections", "verify_failed", "human", "landing", "failures")}
    asks_routed = asks_human = 0
    human_wait = 0.0
    ask_open: Dict[str, float] = {}
    status = "open"
    pick: Optional[Dict[str, Any]] = None
    first = _ts(events[0].get("ts")) if events else None
    last = _ts(events[-1].get("ts")) if events else None
    for ev in events:
        e = ev.get("event")
        t = _ts(ev.get("ts"))
        if e == "entered":
            if ev.get("node") == "round":
                rnd += 1
                rounds.append({"n": rnd, "start": ev.get("ts"), "seconds": None})
            typ = str(ev.get("type") or "")
            if typ == "scope" and label_of(ev) == "item":
                item += 1
            if typ in LEAF_TYPES and t is not None:
                open_[str(ev.get("instance"))] = (t, typ, label_of(ev), rnd)
        elif e == "left":
            if ev.get("node") == "round" and rounds and rounds[-1]["seconds"] is None:
                t0 = _ts(rounds[-1]["start"])
                if t0 is not None and t is not None:
                    rounds[-1]["seconds"] = int(t - t0)
            got = open_.pop(str(ev.get("instance")), None)
            if got and t is not None:
                t0, typ, lab, r = got
                n = nodes.setdefault(lab, {"type": typ, "visits": 0, "seconds": 0})
                n["visits"] += 1
                n["seconds"] += int(t - t0)
        elif e == "reported":
            lab = label_of(ev)
            if str(ev.get("by") or "") == "user":
                lists["human"].append(_short(ev, "event", "outcome"))
            per_round[(rnd, item, lab)] = per_round.get((rnd, item, lab), 0) + 1
            if str(ev.get("outcome") or "") in FAIL_OUTCOMES:
                lists["failures"].append(_short(ev, "outcome"))
        elif e == "ask_answered":
            dec = str(ev.get("decision") or "")
            by = str(ev.get("by") or "")
            if dec in REJECT_DECISIONS:
                lists["rejections"].append(_short(ev, "decision", "by"))
            if dec in LANDING_DECISIONS:
                lists["landing"].append(_short(ev, "decision"))
            if by == "user":
                asks_human += 1
                t0 = ask_open.pop(str(ev.get("ask")), None)
                if t0 is not None and t is not None:
                    human_wait += t - t0
        elif e in ("ask_routed", "fallback") and ev.get("ask"):
            if e == "ask_routed":
                asks_routed += 1
            if t is not None:
                ask_open.setdefault(str(ev.get("ask")), t)
        elif e == "selected":
            if label_of(ev) == PICK_NODE:
                pick = {"option": str(ev.get("option") or ""), "reason": str(ev.get("reason") or "")[:2000],
                        "by": str(ev.get("by") or ""), "ts": ev.get("ts")}
            if str(ev.get("option") or "") in LANDING_OPTIONS:
                lists["landing"].append(_short(ev, "option"))
        elif e in ("verify_failed", "acceptance_failed"):
            lists["verify_failed"].append(_short(ev, "exit"))
        elif e == "delegate_failed":
            lists["failures"].append(_short(ev, "outcome", "reason"))
        elif e == "aborted":
            status = "aborted"
            lists["human"].append({"node": "", "ts": ev.get("ts"), "event": "aborted"})
        elif e == "done":
            status = "done"
        if e in HUMAN_EVENTS and e != "reported" and str(ev.get("by") or "") == "user":
            hit = _short(ev)
            hit["event"] = e
            lists["human"].append(hit)
    rework = {}
    for (_r, _i, lab), k in per_round.items():
        if lab in REWORK_NODES and k > 1:
            rework[lab] = rework.get(lab, 0) + (k - 1)
    for lab, n in nodes.items():
        n["rework"] = rework.get(lab, 0)
    out = {
        "v": FACTS_VERSION,
        "run": str(started.get("run") or ""),
        "workflow": str(started.get("workflow") or ""),
        "source": str(started.get("source") or ""),
        "definition": definition,
        "driver": str(started.get("driver") or ""),
        "started": started.get("ts") or (events[0].get("ts") if events else None),
        "ended": events[-1].get("ts") if events else None,
        "status": status,
        "wall_s": int(last - first) if first is not None and last is not None else 0,
        "rounds": rounds,
        "nodes": nodes,
        "rework": rework,
        "asks": {"routed": asks_routed, "human": asks_human, "human_wait_s": int(human_wait)},
        "counts": {k: len(v) for k, v in lists.items()},
        # the session's own answer at improv-worker-v2's retro-choice (the last
        # one): retrospect or skip, and the reason it gave (claunch-1uvx5.7)
        "pick": pick,
    }
    for k, v in lists.items():
        out[k] = v[:_CAP]
    return out


def compact(facts: Dict[str, Any], limit: int = 30 * 1024) -> Dict[str, Any]:
    """``facts`` small enough to store with a record: the nodes with the least
    time go first (``nodes_dropped`` counts them), then the capped lists."""
    out = dict(facts)
    nodes = dict(out.get("nodes") or {})
    dropped = 0
    while nodes and len(json.dumps({**out, "nodes": nodes}, ensure_ascii=False)) > limit:
        drop = sorted(nodes, key=lambda k: (nodes[k].get("seconds", 0), k))[: max(1, len(nodes) // 10)]
        for k in drop:
            nodes.pop(k)
            dropped += 1
    out["nodes"] = nodes
    if dropped:
        out["nodes_dropped"] = dropped
    for key in ("rejections", "verify_failed", "human", "landing", "failures", "rounds"):
        if len(json.dumps(out, ensure_ascii=False)) <= limit:
            break
        out[key] = (out.get(key) or [])[:5]
    return out


def signals(facts: Dict[str, Any], *, max_round_minutes: int = MAX_ROUND_MINUTES) -> List[Dict[str, Any]]:
    """The signals ``facts`` shows, each ``{id, count, detail}``; [] = none."""
    out: List[Dict[str, Any]] = []
    counts = facts.get("counts") or {}

    def add(sid: str, count: int, detail: str) -> None:
        if count > 0:
            out.append({"id": sid, "count": int(count), "detail": detail})

    rework = facts.get("rework") or {}
    add("rework", sum(rework.values()),
        ", ".join(f"{k} +{v}" for k, v in sorted(rework.items())))
    rej = facts.get("rejections") or []
    add("rejection", counts.get("rejections", len(rej)) + counts.get("verify_failed", 0),
        ", ".join(f"{r['node']}:{r.get('decision')}" for r in rej[:5])
        + ("; verify_failed " + ", ".join(v["node"] for v in (facts.get("verify_failed") or [])[:5])
           if counts.get("verify_failed") else ""))
    hum = facts.get("human") or []
    add("human", counts.get("human", len(hum)),
        ", ".join(f"{h.get('event')}@{h.get('node')}" for h in hum[:5]))
    land = facts.get("landing") or []
    add("landing", counts.get("landing", len(land)),
        ", ".join(f"{x['node']}:{x.get('option') or x.get('decision')}" for x in land[:5]))
    slow = [r for r in facts.get("rounds") or []
            if r.get("seconds") is not None and r["seconds"] > max_round_minutes * 60]
    add("slow_round", len(slow),
        ", ".join(f"round {r['n']} {r['seconds'] // 60} min > {max_round_minutes}" for r in slow[:5]))
    fails = facts.get("failures") or []
    add("failure", counts.get("failures", len(fails)),
        ", ".join(f"{f['node']}:{f.get('outcome')}" for f in fails[:5]))
    return out


def brief(facts: Dict[str, Any], sigs: List[Dict[str, Any]]) -> str:
    """The probe's output: what the retrospective prompt quotes."""
    rounds = facts.get("rounds") or []
    head = (f"run {facts.get('run')} ({facts.get('workflow')}"
            + (f" @{facts['definition']}" if facts.get("definition") else "")
            + f"): {len(rounds)} round(s), wall {facts.get('wall_s', 0) // 60} min, "
            f"asks to a person {facts.get('asks', {}).get('human', 0)}")
    if not sigs:
        return head + "\nsignals: none"
    lines = [head, "signals: " + ", ".join(f"{s['id']}={s['count']}" for s in sigs)]
    lines += [f"- {s['id']}: {s['detail']}" for s in sigs]
    return "\n".join(lines)


def quiet_line(facts: Dict[str, Any], sigs: Optional[List[Dict[str, Any]]] = None) -> str:
    """The one-line record of a session that chose skip: its reason (from the
    journal's ``selected`` line) and the mechanical signals, for comparison."""
    rounds = facts.get("rounds") or []
    pick = facts.get("pick") or {}
    reason = " ".join(str(pick.get("reason") or "").split()) or "(no reason in the journal)"
    sig = ", ".join(f"{s['id']}={s['count']}" for s in sigs) if sigs else "none"
    return (f"RETRO @ {facts.get('run') or '-'}: skipped -- {reason} | mechanical signals: {sig} | "
            f"{len(rounds)} round(s), wall {facts.get('wall_s', 0) // 60} min")


# -- legacy records -----------------------------------------------------------

_PROPOSAL = re.compile(r"^#{3,4} 제안 \d+[:：.]?\s*(?P<title>.*)$", re.M)
_SKIP = {"src", "claude", "launcher", "claude_launcher", "workflows", "v2", "yaml", "md", "py"}


def node_of(location: str) -> str:
    """The node a proposal's ``위치:`` line names: the last path component of
    the first node-like token after the dash (or anywhere, without one)."""
    text = location.split("—", 1)[1] if "—" in location else location
    for tok in re.findall(r"`?([a-z][a-z0-9_-]*(?:[/.][a-z0-9_-]+)*)`?", text):
        if tok in _SKIP or tok.endswith((".yaml", ".py", ".md")) or "-v2." in tok or tok.startswith(
                ("src/", "claude_launcher", "tests/", "tools/")):
            continue
        return tok.split("/")[-1].split(".")[0]
    return ""


def legacy_findings(body: str) -> List[Dict[str, str]]:
    """Proposals parsed from a record written before ``findings`` existed
    (the pack's ``#### 제안 n:`` blocks). Best effort: a block the parser
    cannot read gives a title and an empty node."""
    out = []
    marks = list(_PROPOSAL.finditer(body or ""))
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(body)
        block = body[m.end():end]
        loc = re.search(r"위치[:：]\s*(.*)", block)
        pri = re.search(r"(P[2-4])", m.group("title") + " " + block)
        out.append({"title": m.group("title").strip()[:200],
                    "node": node_of(loc.group(1)) if loc else "",
                    "priority": pri.group(1) if pri else ""})
    return out


# -- files ---------------------------------------------------------------------

def read_journal(path: Path) -> List[Dict[str, Any]]:
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def first_event(path: Path) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.loads(fh.readline() or "{}")
    except (OSError, ValueError):
        return {}


def slot_facts(slot: Path) -> Optional[Dict[str, Any]]:
    """Facts of the run whose slot (or archived run) directory is ``slot``."""
    j = slot / "journal.jsonl"
    if not j.is_file():
        return None
    from .cflow2 import store as store_mod
    return run_facts(read_journal(j), definition=definition_digest(slot / store_mod.CHART_FILE))


def run_slots(root: Path) -> Iterable[Path]:
    """Every main-run slot under ``root``: live ones and archived ones."""
    base = Path(root) / ".cflow2"
    for d in sorted((base / "runs").glob("*")):
        if "~" not in d.name and (d / "journal.jsonl").is_file():
            yield d
    for d in sorted((base / "archive").glob("*/*")):
        if "~" not in d.parent.name and (d / "journal.jsonl").is_file():
            yield d


def find_run(cwd: str, run: str, session: str = "") -> Optional[Path]:
    """The slot of run ``run`` under ``cwd`` (a live slot first)."""
    for slot in run_slots(Path(cwd)):
        if session and not slot.name.startswith(session) and not slot.parent.name.startswith(session):
            continue
        if first_event(slot / "journal.jsonl").get("run") == run:
            return slot
    return None


# -- the collection -------------------------------------------------------------

def _pct(xs: List[float], q: float) -> float:
    if not xs:
        return 0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


def collect(runs: List[Dict[str, Any]], records: List[Dict[str, Any]], *,
            max_round_minutes: int = MAX_ROUND_MINUTES, top: int = 25) -> Dict[str, Any]:
    """The cross-run table: ``runs`` are :func:`run_facts` documents (one per
    run id), ``records`` Retrospection rows (``facts``/``findings`` decoded;
    old rows have neither and their proposals are parsed from the body)."""
    node_rows: Dict[str, Dict[str, Any]] = {}
    sig_runs: Dict[str, int] = {s: 0 for s in SIGNALS}
    with_signal = 0
    round_min: List[float] = []
    # the agent's pick against the mechanical signals (claunch-1uvx5.7)
    picks: Dict[str, Dict[str, int]] = {}
    for f in runs:
        sigs = signals(f, max_round_minutes=max_round_minutes)
        if sigs:
            with_signal += 1
        option = ((f.get("pick") or {}).get("option") or "none")
        row = picks.setdefault(option, {"signals": 0, "no_signals": 0})
        row["signals" if sigs else "no_signals"] += 1
        for s in sigs:
            sig_runs[s["id"]] += 1
        for r in f.get("rounds") or []:
            if r.get("seconds") is not None:
                round_min.append(r["seconds"] / 60)
        rej_by = {}
        for r in f.get("rejections") or []:
            rej_by[r["node"]] = rej_by.get(r["node"], 0) + 1
        for lab, n in (f.get("nodes") or {}).items():
            row = node_rows.setdefault(lab, {"node": lab, "type": n.get("type"), "runs": 0, "visits": 0,
                                             "seconds": 0, "rework": 0, "rejections": 0, "per_visit": []})
            row["runs"] += 1
            row["visits"] += n.get("visits", 0)
            row["seconds"] += n.get("seconds", 0)
            row["rework"] += n.get("rework", 0)
            row["rejections"] += rej_by.get(lab, 0)
            if n.get("visits"):
                row["per_visit"].append(n["seconds"] / n["visits"])
    table = []
    for row in node_rows.values():
        pv = row.pop("per_visit")
        row["median_s"] = int(statistics.median(pv)) if pv else 0
        row["wait"] = row["type"] in WAIT_TYPES
        table.append(row)
    table.sort(key=lambda r: -r["seconds"])
    # findings: new records carry them; old ones are parsed
    by_node: Dict[str, Dict[str, Any]] = {}
    legacy = structured = quiet = 0
    for rec in records:
        if rec.get("form") == "quiet":
            quiet += 1
            continue
        fs = rec.get("findings") or []
        if fs:
            structured += 1
            items = [{"title": x.get("change") or x.get("problem") or "", "node": x.get("node") or "",
                      "priority": x.get("priority") or ""} for x in fs]
        else:
            legacy += 1
            items = legacy_findings(rec.get("body") or "")
        for it in items:
            key = (it["node"] or "(none)").rsplit("/", 1)[-1]
            g = by_node.setdefault(key, {"node": key, "findings": 0, "sessions": set(), "P2": 0,
                                         "samples": []})
            g["findings"] += 1
            g["sessions"].add(rec.get("session"))
            if it.get("priority") == "P2":
                g["P2"] += 1
            if len(g["samples"]) < 3 and it["title"]:
                g["samples"].append({"title": it["title"][:160], "record": rec.get("id"),
                                     "session": rec.get("session")})
    recurring = []
    for g in by_node.values():
        g["sessions"] = len(g["sessions"])
        recurring.append(g)
    recurring.sort(key=lambda g: (-g["sessions"], -g["findings"]))
    return {
        "runs": len(runs),
        "runs_with_signal": with_signal,
        "signals": sig_runs,
        "picks": picks,
        "rounds": {"count": len(round_min), "median_min": round(_pct(round_min, 0.5), 1),
                   "p90_min": round(_pct(round_min, 0.9), 1), "max_round_minutes": max_round_minutes},
        "nodes": table[:top * 2],
        "records": {"total": len(records), "structured": structured, "legacy": legacy, "quiet": quiet},
        "recurring": recurring[:top],
    }


def render(doc: Dict[str, Any]) -> str:
    """The collection as a compact Markdown table set."""
    r = doc["rounds"]
    lines = [f"# retrospection collect: {doc.get('workflow') or '*'} {doc.get('since', '')}..{doc.get('until', '')}",
             "",
             f"runs {doc['runs']}, with a signal {doc['runs_with_signal']}; rounds {r['count']} "
             f"(median {r['median_min']} min, p90 {r['p90_min']} min, slow > {r['max_round_minutes']} min)",
             "",
             "| signal | runs |", "|---|---|"]
    lines += [f"| {k} | {v} |" for k, v in doc["signals"].items()]
    lines += ["", "| agent pick (retro-choice) | runs with signals | runs without |", "|---|---|---|"]
    lines += [f"| {k} | {v['signals']} | {v['no_signals']} |" for k, v in sorted(doc.get("picks", {}).items())]
    lines += ["", "| node | type | runs | visits | total min | median s/visit | rework | rejections |",
              "|---|---|---|---|---|---|---|---|"]
    for n in doc["nodes"]:
        lines.append(f"| {n['node']} | {n['type']} | {n['runs']} | {n['visits']} | {n['seconds'] // 60} | "
                     f"{n['median_s']} | {n['rework']} | {n['rejections']} |")
    rec = doc["records"]
    lines += ["", f"records {rec['total']}: structured {rec['structured']}, legacy (parsed) {rec['legacy']}, "
                  f"quiet {rec['quiet']}", "",
              "| node | findings | sessions | P2 | samples (record: title) |", "|---|---|---|---|---|"]
    for g in doc["recurring"]:
        sample = "; ".join(f"{s['record']}: {s['title']}".replace("|", "/") for s in g["samples"])
        lines.append(f"| {g['node']} | {g['findings']} | {g['sessions']} | {g['P2']} | {sample} |")
    return "\n".join(lines) + "\n"


def in_window(ts: Any, since: Optional[float], until: Optional[float]) -> bool:
    t = _ts(ts)
    if t is None:
        return False
    return (since is None or t >= since) and (until is None or t < until)


def parse_since(text: str, now: Optional[float] = None) -> Optional[float]:
    """``7d``, ``36h`` or an ISO date/time; '' = no bound."""
    text = (text or "").strip()
    if not text:
        return None
    now = now if now is not None else datetime.now(timezone.utc).timestamp()
    m = re.fullmatch(r"(\d+)([dh])", text)
    if m:
        return now - int(m.group(1)) * (86400 if m.group(2) == "d" else 3600)
    t = _ts(text if "T" in text or "+" in text else text + "T00:00:00+00:00")
    if t is None:
        raise ValueError(f"cannot read the time {text!r} (7d, 36h or an ISO date)")
    return t
