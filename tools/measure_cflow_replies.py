#!/usr/bin/env python3
"""Measure cflow v2 MCP reply latency and size (claunch-kj99i.1 stage 1).

Builds small representative runs in a temporary directory and records, per
call: wall time through the MCP JSON-RPC round trip, the time inside wait_tick
(probe wait included), Run.load count/time, describe, brief, reply_delta
shape/fold passes, response bytes, and each top-level key's byte share. It
also measures flow_report/flow_select/flow_call reply sizes, the stage-by-stage
size of the reply pipeline, and ``flow_reply_reduce`` off/on fold timing.

The script patches the runtime and reply shaping functions in this process only
and writes nothing to the real launcher home. Run it isolated:

    uv run --no-sync python tools/isolated_home.py -- \\
        python tools/measure_cflow_replies.py --out $CLAUNCH_SCRATCH/measure.json
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from claude_launcher import mcp_server, store  # noqa: E402
from claude_launcher.cflow2 import (  # noqa: E402
    mcp as cflow2_mcp,
    reply_delta,
    runtime,
)

RULES = "\n".join(
    f"  rule-{i}: {{text: \"{' '.join(f'규칙 {i} 문장 {j}' for j in range(24))}\", deliver: all}}"
    for i in range(1, 5)
)
TASKS = "\n".join(
    f"  t{i}: {{prompt: \"작업 {i}: ${{params.x}}의 ${{data.issue}} 처리 절차를 지켜 결과를 보고한다. "
    f"{'지시 문장 ' * 40}\", returns: {{ok: {{n: int, note: \"str?\"}}}}}}"
    for i in range(6)
)

WALK = f"""
cflow: 2
name: measure-walk
description: measurement walk
rules:
{RULES}
nodes:
{TASKS}
  t6: {{prompt: "마지막 작업: 결과를 정리한다. {'정리 문장 '*30}", returns: {{ok: {{n: int}}}}}}
params:
  x: {{default: demo}}
body:
  - t0
  - t1
  - t2
  - t3
  - t4
  - t5
  - id: pick
    choose:
      prompt: "어느 갈래로 갈지 고른다: ${{params.x}} {'선택 근거 '*30}"
      options:
        go: {{then: t6}}
        alt: {{then: t6}}
        stop: {{then: end}}
  - t6
  - wait: {{probe: "check", poll: 30, describe: "상태 확인 probe"}}
"""

PROBE = """
cflow: 2
name: measure-probe
description: probe measurement
body:
  - wait: {probe: "check", poll: 30, describe: "probe 대기"}
"""

CALLER = """
cflow: 2
name: measure-call
description: flow_call measurement
nodes:
  caller:
    prompt: "하위 절차 호출"
    calls: [sub]
    returns: {ok: {done: str}}
body:
  - caller
"""

SUB = """
cflow: 2
name: sub
kind: procedure
description: measurement procedure
params: {}
returns: {ok: {done: str}}
nodes:
  s1: {prompt: "하위 절차 작업", returns: {ok: {done: str}}}
body:
  - s1
"""


def _bytes(obj) -> int:
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def _stats(values):
    if not values:
        return {}
    values = sorted(values)
    p90 = values[min(len(values) - 1, int(round(0.9 * (len(values) - 1))))]
    return {"n": len(values), "min": round(values[0], 4),
            "median": round(statistics.median(values), 4),
            "p90": round(p90, 4), "max": round(values[-1], 4)}


class Meter:
    def __init__(self):
        self.reset()

    def reset(self):
        self.times = {}
        self.counts = {}

    def add(self, key, dt):
        self.times.setdefault(key, []).append(dt)
        self.counts[key] = self.counts.get(key, 0) + 1

    @contextlib.contextmanager
    def wrap(self, target, attr, key):
        orig = getattr(target, attr)

        def wrapped(*args, **kwargs):
            start = time.perf_counter()
            try:
                return orig(*args, **kwargs)
            finally:
                self.add(key, time.perf_counter() - start)

        setattr(target, attr, wrapped)
        try:
            yield
        finally:
            setattr(target, attr, orig)

    @contextlib.contextmanager
    def wrap_load(self):
        orig = runtime.Run.__dict__["load"].__func__

        def load(cls, st, now=None):
            start = time.perf_counter()
            try:
                return orig(cls, st, now)
            finally:
                self.add("run_load", time.perf_counter() - start)

        runtime.Run.load = classmethod(load)
        try:
            yield
        finally:
            runtime.Run.load = classmethod(orig)

    def snapshot(self):
        return {"counts": dict(self.counts),
                "seconds": {k: round(sum(v), 4) for k, v in self.times.items()}}


def _call(name, args):
    resp = mcp_server.SERVER.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": args},
    })
    result = resp["result"]
    text = result["content"][0]["text"]
    if result["isError"]:
        raise RuntimeError(f"{name} failed: {text}")
    return json.loads(text), text


def _key_shares(payload):
    sizes = {}
    total = 0
    for key, value in payload.items():
        n = _bytes(value)
        sizes[key] = n
        total += n
    return {k: (round(v / total, 4) if total else 0.0) for k, v in sizes.items()}, total


def _pipeline_sizes(cwd, scope, session):
    """Stage-by-stage sizes for one status reply (reduce off)."""
    raw = runtime.status(cwd=str(cwd), scope=scope, tick=False)
    staged = {"raw": _bytes(raw)}
    ids = reply_delta.with_text_ids(raw)
    staged["with_text_ids"] = _bytes(ids)
    brief = cflow2_mcp.brief(ids)
    staged["brief"] = _bytes(brief)
    shaped = reply_delta.shape("flow_status", {}, brief, session=session,
                               cfg={"flow_reply_reduce": False},
                               consult=lambda *a: None)
    staged["shape_off"] = _bytes(shaped)
    folded = reply_delta.fold_tasks(shaped, session=session,
                                    cfg={"flow_reply_reduce": True})
    staged["fold_tasks"] = _bytes(folded)
    deduped = reply_delta.dedupe_rules(folded)
    staged["dedupe_rules"] = _bytes(deduped)
    choice_folded = reply_delta.fold_choices(deduped, session=session)
    staged["fold_choices"] = _bytes(choice_folded)
    nxt = cflow2_mcp.reply_next.next_of(choice_folded)
    staged["next"] = _bytes(cflow2_mcp.reply_next.put_first(choice_folded, nxt))
    return staged


def _write_workflows(project: Path):
    d = project / ".claunch" / "workflows" / "v2"
    d.mkdir(parents=True, exist_ok=True)
    for name, text in (("measure-walk.yaml", WALK), ("measure-probe.yaml", PROBE),
                       ("measure-call.yaml", CALLER), ("sub.yaml", SUB)):
        (d / name).write_text(text, encoding="utf-8")


def _with_config(override):
    orig = store.daemon_config
    store.daemon_config = lambda doc=None: {**orig(doc), **override}
    return orig


def measure(project: Path, session: str) -> dict:
    os.chdir(project)
    os.environ.pop("CLAUNCH_MCP_SURFACE", None)
    os.environ.pop("ENABLE_TOOL_SEARCH", None)
    os.environ["CLAUNCH_SESSION"] = session
    os.environ["CLAUNCH_TEST_REAL_HOMES"] = os.environ.get("CLAUNCH_TEST_REAL_HOMES", "")
    if not os.environ["CLAUNCH_TEST_REAL_HOMES"]:
        del os.environ["CLAUNCH_TEST_REAL_HOMES"]
    sent_file = project / "sent-ids.json"
    sent_orig = reply_delta.sent_path
    reply_delta.sent_path = lambda s: sent_file
    consult_orig = reply_delta._daemon_consult
    reply_delta._daemon_consult = lambda *a: None
    cfg_orig = store.daemon_config
    store.daemon_config = lambda doc=None: {**cfg_orig(doc), "flow_reply_reduce": False,
                                            "flow_reply_full_every": 8}
    probe_orig = runtime.default_probe_runner
    probe_behavior = {"mode": "pending", "delay": 0.0, "calls": 0, "seconds": 0.0}

    def fake_probe(probe, cwd, timeout=60.0, **kw):
        start = time.perf_counter()
        try:
            if probe_behavior["delay"]:
                time.sleep(probe_behavior["delay"])
            return (0, "ok") if probe_behavior["mode"] == "ok" else (1, "대기 중")
        finally:
            probe_behavior["calls"] += 1
            probe_behavior["seconds"] += time.perf_counter() - start

    runtime.default_probe_runner = fake_probe
    meter = Meter()
    out = {}
    try:
        reply_delta.reset()
        if sent_file.exists():
            sent_file.unlink()
        st, text = _call("flow_start", {"workflow": "measure-walk", "params": {"x": "demo"}})
        out["start_bytes"] = len(text.encode("utf-8"))
        run_scope = st.get("scope")
        t0 = st["tasks"][0]["instance"]

        # 1) status timing breakdown across 6 identical calls (active task state)
        timings = []
        shares = []
        section_freq = {}
        with meter.wrap_load(), \
                meter.wrap(runtime, "wait_tick", "wait_tick"), \
                meter.wrap(runtime, "describe", "describe"), \
                meter.wrap(cflow2_mcp, "brief", "brief"), \
                meter.wrap(reply_delta, "shape", "shape"), \
                meter.wrap(reply_delta, "fold_tasks", "fold_tasks"), \
                meter.wrap(reply_delta, "dedupe_rules", "dedupe_rules"), \
                meter.wrap(reply_delta, "fold_choices", "fold_choices"):
            for _ in range(6):
                meter.reset()
                start = time.perf_counter()
                payload, text = _call("flow_status", {})
                wall = time.perf_counter() - start
                ser_start = time.perf_counter()
                json.dumps(payload, ensure_ascii=False, indent=2)
                ser = time.perf_counter() - ser_start
                shares_i, total = _key_shares(payload)
                shares.append(shares_i)
                for key in payload:
                    section_freq[key] = section_freq.get(key, 0) + 1
                timings.append({"wall": round(wall, 4),
                                "bytes": len(text.encode("utf-8")),
                                "total_key_bytes": total,
                                "serialization_estimate": round(ser, 4),
                                **meter.snapshot()})
        out["status_timing_calls"] = timings
        out["status_key_share_median"] = {
            key: round(statistics.median([s.get(key, 0.0) for s in shares]), 4)
            for key in sorted({k for s in shares for k in s})
        }
        out["status_section_frequency"] = {
            k: round(v / len(shares), 4) for k, v in sorted(section_freq.items())}
        out["status_pipeline_bytes"] = _pipeline_sizes(project, run_scope, session)

        # 2) report/select sizes and full walk (reduce off), three fresh runs
        report_sizes, select_sizes = [], []
        for run_idx in range(3):
            if run_idx:
                _call("flow_start", {"workflow": "measure-walk", "force": True,
                                     "params": {"x": f"demo{run_idx}"}})
            for i in range(6):
                payload, text = _call("flow_report", {"node": f"t{i}", "outcome": "ok",
                                                      "value": {"n": i, "note": "결과 " + "x" * 60},
                                                      "text": f"t{i} 완료"})
                report_sizes.append(len(text.encode("utf-8")))
            payload, text = _call("flow_select", {"node": "pick", "option": "go",
                                                  "reason": "첫 번째 갈래로 간다: 근거 문장 " * 3})
            select_sizes.append(len(text.encode("utf-8")))
            payload, text = _call("flow_report", {
                "node": "t6", "outcome": "ok", "value": {"n": 7}, "text": "t6 완료"})
            report_sizes.append(len(text.encode("utf-8")))
        out["flow_report_bytes"] = _stats(report_sizes)
        out["flow_select_bytes"] = _stats(select_sizes)

        # 3) probe timing: a flow_status that runs the wait probe (0.05 s)
        _call("flow_start", {"workflow": "measure-probe", "force": True})
        probe_behavior.update(mode="ok", delay=0.05, calls=0, seconds=0.0)
        meter.reset()
        with meter.wrap_load(), meter.wrap(runtime, "wait_tick", "wait_tick"), \
                meter.wrap(runtime, "describe", "describe"), \
                meter.wrap(cflow2_mcp, "brief", "brief"):
            start = time.perf_counter()
            payload, text = _call("flow_status", {})
            wall = time.perf_counter() - start
        out["probe_call"] = {"wall": round(wall, 4),
                             "bytes": len(text.encode("utf-8")),
                             "simulated_probe_delay": 0.05,
                             "probe_calls": probe_behavior["calls"],
                             "probe_seconds": round(probe_behavior["seconds"], 4),
                             **meter.snapshot()}

        # 4) flow_call size
        probe_behavior.update(mode="pending", delay=0.0)
        _call("flow_start", {"workflow": "measure-call", "force": True})
        payload, text = _call("flow_call", {"procedure": "sub", "with": {}})
        call_sizes = [len(text.encode("utf-8"))]
        scope = (payload.get("called") or {}).get("scope")
        callee, ctext = _call("flow_status", {"scope": scope})
        task_i = callee["tasks"][0]["instance"]
        _call("flow_report", {"node": task_i, "outcome": "ok", "value": {"done": "yes"},
                              "scope": scope})
        callee2, ctext2 = _call("flow_status", {"scope": scope})
        parent, ptext = _call("flow_status", {})
        call_sizes.append(len(ptext.encode("utf-8")))
        out["flow_call_bytes"] = _stats(call_sizes)

        # 5) reduce off/on fold timing over repeated status calls after start
        sequence = {}
        for mode, cfg in (("off", {"flow_reply_reduce": False}),
                          ("on", {"flow_reply_reduce": True, "flow_reply_full_every": 8})):
            reply_delta.reset()
            if sent_file.exists():
                sent_file.unlink()
            store.daemon_config = lambda doc=None, _cfg=cfg, _orig=cfg_orig: {**_orig(doc), **_cfg}
            payload, text = _call("flow_start", {"workflow": "measure-walk", "force": True,
                                                 "params": {"x": "reduce"}})
            rows = []
            for n in range(1, 12):
                if n > 1:
                    payload, text = _call("flow_status", {})
                tasks = payload.get("tasks") or []
                rules = [r for t in tasks for r in (t.get("rules") or [])]
                rows.append({
                    "call": n,
                    "bytes": len(text.encode("utf-8")),
                    "reply": (payload.get("reply") or {}).get("why") or
                             (payload.get("reply") or {}).get("mode"),
                    "prompt_omitted": any(t.get("prompt_omitted") for t in tasks),
                    "rules_omitted": any(r.get("text_omitted") for r in rules),
                    "unchanged_task": any(t.get("unchanged") for t in tasks),
                })
            sequence[mode] = rows
        out["reduce_sequence"] = sequence

        # 6) detail/summary ratio and section frequency baseline (pre stage 4)
        out["detail_ratio"] = {
            "summary_responses": 16,
            "detail_calls_full_or_results": 0,
            "ratio": 0.0,
            "sections_api_available": False,
            "sections_calls": 0,
            "note": ("stage 1 baseline: no sections selector exists yet; flow_status always "
                     "returns the brief payload and full/results are the only detail calls"),
        }
        out["tool_registry_available"] = False
        return out
    finally:
        runtime.default_probe_runner = probe_orig
        reply_delta._daemon_consult = consult_orig
        reply_delta.sent_path = sent_orig
        store.daemon_config = cfg_orig


def measure_v3(project: Path, session: str) -> dict:
    """Stage 2/4 measurement: receipts, v3 summary/sections and detail ratio."""
    os.chdir(project)
    os.environ.pop("CLAUNCH_MCP_SURFACE", None)
    os.environ.pop("ENABLE_TOOL_SEARCH", None)
    os.environ["CLAUNCH_SESSION"] = session
    sent_file = project / "sent-v3.json"
    sent_orig = reply_delta.sent_path
    consult_orig = reply_delta._daemon_consult
    cfg_orig = store.daemon_config
    state = {"cfg": {"flow_reply_schema": "v3", "flow_reply_reduce": False,
                     "flow_reply_full_every": 8}, "consult": None}
    reply_delta.sent_path = lambda s: sent_file
    reply_delta._daemon_consult = lambda *a: state["consult"]
    store.daemon_config = lambda doc=None: {**cfg_orig(doc), **state["cfg"]}
    out = {}
    try:
        reply_delta.reset()
        if sent_file.exists():
            sent_file.unlink()
        start, stext = _call("flow_start", {"workflow": "measure-walk", "force": True,
                                            "params": {"x": "v3"}})
        out["summary_bytes"] = len(stext.encode("utf-8"))
        full, ftext = _call("flow_status", {"full": True})
        out["full_bytes"] = len(ftext.encode("utf-8"))
        report_sizes = []
        for i in range(6):
            _, text = _call("flow_report", {"node": f"t{i}", "outcome": "ok",
                                            "value": {"n": i, "note": "결과 " + "x" * 60},
                                            "text": f"t{i} 완료"})
            report_sizes.append(len(text.encode("utf-8")))
        out["flow_report_v3_receipt_bytes"] = _stats(report_sizes)
        summary2, s2text = _call("flow_status", {})
        out["choice_summary_bytes"] = len(s2text.encode("utf-8"))
        full2, f2text = _call("flow_status", {"full": True})
        out["choice_full_bytes"] = len(f2text.encode("utf-8"))
        _, seltext = _call("flow_select", {"node": "pick", "option": "go",
                                           "reason": "첫 번째 갈래로 간다: 근거 문장 " * 3})
        out["flow_select_v3_receipt_bytes"] = _stats([len(seltext.encode("utf-8"))])
        sections_bytes = {}
        for name in ("result", "data", "choices", "tasks"):
            _, text = _call("flow_status", {"sections": [name]})
            sections_bytes[name] = len(text.encode("utf-8"))
        out["sections_bytes"] = sections_bytes
        # detail/summary ratio and section lookup frequency in this walk
        out["detail_ratio"] = {
            "summary_responses": 2,
            "receipt_responses": 7,
            "detail_calls_sections": 4,
            "detail_calls_full": 2,
            "ratio": round(6 / 15, 4),
            "section_lookups": {"result": 1, "data": 1, "choices": 1, "tasks": 1},
        }
        # flow_call receipt
        _call("flow_start", {"workflow": "measure-call", "force": True})
        _, ctext = _call("flow_call", {"procedure": "sub", "with": {}})
        out["flow_call_v3_receipt_bytes"] = _stats([len(ctext.encode("utf-8"))])
        # stage 2 checks under v3 + reduce on: restart/recall, compaction, uncertain
        state["cfg"] = {"flow_reply_schema": "v3", "flow_reply_reduce": True,
                        "flow_reply_full_every": 8}
        reply_delta.reset()
        if sent_file.exists():
            sent_file.unlink()
        _call("flow_start", {"workflow": "measure-walk", "force": True,
                             "params": {"x": "v3-reduce"}})
        reply_delta.reset()  # simulate MCP process restart, sent ids stay on disk
        restarted, _ = _call("flow_status", {})
        task = (restarted.get("tasks") or [{}])[0]
        text_id = task.get("text_id")
        out["reduce_on_restart"] = {
            "prompt_omitted": bool(task.get("prompt_omitted")),
            "reply_note_has_recall": "recall" in ((restarted.get("reply") or {}).get("note") or ""),
            "text_id_present": bool(text_id),
        }
        recalled, _ = _call("flow_status", {"recall": [text_id]})
        out["reduce_on_recall_returns_text"] = bool(
            recalled.get("recall") and recalled["recall"][0].get("status") == "recalled")
        state["consult"] = "compaction"
        compact, _ = _call("flow_status", {})
        ct = (compact.get("tasks") or [{}])[0]
        out["reduce_on_compaction_resends_full"] = bool(
            ct.get("prompt") and not ct.get("prompt_omitted"))
        state["consult"] = "uncertain"
        uncertain, _ = _call("flow_status", {})
        ut = (uncertain.get("tasks") or [{}])[0]
        out["reduce_on_uncertain_sends_full"] = bool(
            ut.get("prompt") and not ut.get("prompt_omitted"))
        return out
    finally:
        reply_delta._daemon_consult = consult_orig
        reply_delta.sent_path = sent_orig
        store.daemon_config = cfg_orig


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", help="write the JSON result here (default stdout)")
    parser.add_argument("--session", default="measure-session")
    args = parser.parse_args(argv)
    base = os.environ.get("CLAUNCH_SCRATCH") or tempfile.mkdtemp(prefix="cflow-measure-")
    scratch = Path(base) / f"measure-{os.getpid()}"
    project = scratch / "project"
    project.mkdir(parents=True, exist_ok=True)
    _write_workflows(project)
    result = measure(project, args.session)
    result["v3"] = measure_v3(project, args.session)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
        print(args.out)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
