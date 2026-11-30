"""Mechanical retrospective signals and the collection (claunch-1uvx5.7/.8):
retro_facts.py, the ``claunch retrospection`` commands, the Retrospection
record's version-2 fields, and the improv-worker-v2 settle tail where the agent
picks retrospect or skip (retro-choice)."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
import yaml

import claude_launcher
from claude_launcher import cli, retro_facts, retrospection
from claude_launcher.cflow2 import frontend, layers, runtime

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"
PACK = Path(claude_launcher.__file__).parent / "prompt_packs" / "retrospective.md"


def ev(event, ts, **kw):
    return {"ts": f"2026-11-30T{ts}+00:00", "event": event, **kw}


def journal(*extra, round_end="03:30:00"):
    """One round, one item: a clean run unless ``extra`` adds events."""
    return [
        ev("started", "01:00:00", run="R1", workflow="improv-worker-v2", source="/p/w.yaml", driver="s1"),
        ev("entered", "01:00:01", node="round", instance="round@1", type="scope", label="round"),
        ev("entered", "01:00:02", node="round/item", instance="round/item@2", type="scope", label="item"),
        ev("entered", "01:00:03", node="round/item/work", instance="round/item/work@3", type="task",
           label="work"),
        ev("reported", "01:30:00", node="round/item/work", instance="round/item/work@3", outcome="ok"),
        ev("left", "01:30:00", node="round/item/work", instance="round/item/work@3", outcome="ok"),
        *extra,
        ev("left", round_end, node="round", instance="round@1", outcome="ok"),
    ]


def facts_of(events):
    return retro_facts.run_facts(events)


def ids(events, **kw):
    return [s["id"] for s in retro_facts.signals(facts_of(events), **kw)]


# -- the signals ----------------------------------------------------------------

def test_a_clean_run_shows_no_signal():
    f = facts_of(journal())
    assert retro_facts.signals(f) == []
    assert f["run"] == "R1" and f["workflow"] == "improv-worker-v2" and f["driver"] == "s1"
    assert f["rounds"] == [{"n": 1, "start": "2026-11-30T01:00:01+00:00", "seconds": 9000 - 1}]
    assert f["nodes"]["work"] == {"type": "task", "visits": 1, "seconds": 1797, "rework": 0}
    assert f["pick"] is None
    assert "skipped -- (no reason in the journal) | mechanical signals: none" in retro_facts.quiet_line(f)


def test_the_agents_pick_and_reason_are_read_from_the_selected_line():
    f = facts_of(journal(ev("selected", "03:00:00", node="settle/retro-choice", option="skip",
                            reason="한 회차에 재작업 없이\n착지했다", by="agent")))
    assert f["pick"]["option"] == "skip" and f["pick"]["by"] == "agent"
    line = retro_facts.quiet_line(f, retro_facts.signals(f))
    assert line.startswith("RETRO @ R1: skipped -- 한 회차에 재작업 없이 착지했다 | mechanical signals: none")
    other = facts_of(journal(ev("selected", "03:00:00", node="land/landing-target", option="merge",
                                reason="x", by="agent")))
    assert other["pick"] is None


def test_a_second_report_of_a_work_node_in_one_item_is_rework_and_a_new_item_is_not():
    again = [ev("entered", "02:00:00", node="round/item/work", instance="round/item/work@9", type="task",
                label="work"),
             ev("reported", "02:10:00", node="round/item/work", instance="round/item/work@9", outcome="ok")]
    assert ids(journal(*again)) == ["rework"]
    next_item = [ev("entered", "01:59:00", node="round/item", instance="round/item@8", type="scope",
                    label="item"), *again]
    assert ids(journal(*next_item)) == []
    # a node that repeats by design is not counted
    nudge = [ev("reported", "02:00:00", node="round/land/landing-nudge", outcome="ok"),
             ev("reported", "02:05:00", node="round/land/landing-nudge", outcome="ok")]
    assert ids(journal(*nudge)) == []


@pytest.mark.parametrize("extra,sid", [
    ([ev("ask_answered", "02:00:00", node="round/land/peer-review", ask="a1", decision="changes", by="rv")],
     "rejection"),
    ([ev("ask_answered", "02:00:00", node="round/land/peer-review", ask="a1", decision="pass", by="rv"),
      ev("verify_failed", "02:01:00", node="round/item/x", exit=1)], "rejection"),
    ([ev("forced", "02:00:00", node="round/land", by="user")], "human"),
    ([ev("input_set", "02:00:00", name="x", value=1, by="user")], "human"),
    ([ev("reported", "02:00:00", node="round/item/targeted-test", outcome="ok", by="user")], "human"),
    ([ev("selected", "02:00:00", node="round/land/await-landing", option="rebase", by="agent")], "landing"),
    ([ev("ask_answered", "02:00:00", node="x/ask-pose", ask="a2", decision="freeze-and-close", by="user")],
     "landing"),
    ([ev("reported", "02:00:00", node="round/item/targeted-test", outcome="fail")], "failure"),
    ([ev("delegate_failed", "02:00:00", node="round/round-report", outcome="failed", reason="r")],
     "failure"),
])
def test_each_signal_is_read_from_its_events(extra, sid):
    assert ids(journal(*extra)) == [sid]


def test_routine_answers_and_agent_moves_are_not_signals():
    extra = [ev("ask_answered", "02:00:00", node="x/parent-plan-accept", ask="a", decision="accept", by="user"),
             ev("ask_answered", "02:00:01", node="x/peer-review", ask="b", decision="pass", by="rv"),
             ev("forced", "02:00:02", node="x", by="s1"),
             ev("selected", "02:00:03", node="x/test-skip-gate", option="skip", by="user"),
             ev("selected", "02:00:04", node="x/await-landing", option="nudge", by="window")]
    assert ids(journal(*extra)) == []


def test_a_slow_round_is_measured_against_the_stated_threshold():
    events = journal(round_end="10:00:01")              # 540 minutes
    assert ids(events) == ["slow_round"]
    assert ids(events, max_round_minutes=600) == []
    assert retro_facts.MAX_ROUND_MINUTES == 480


def test_the_brief_names_every_signal_with_its_evidence():
    events = journal(ev("ask_answered", "02:00:00", node="r/peer-review", ask="a", decision="changes", by="rv"))
    f = facts_of(events)
    text = retro_facts.brief(f, retro_facts.signals(f))
    assert "signals: rejection=1" in text and "- rejection: peer-review:changes" in text


def test_compact_drops_the_cheapest_nodes_first():
    f = facts_of(journal())
    f["nodes"] = {f"n{i}": {"type": "task", "visits": 1, "seconds": i, "rework": 0} for i in range(2000)}
    small = retro_facts.compact(f, limit=8000)
    assert len(json.dumps(small)) <= 8000 and small["nodes_dropped"] > 0
    assert "n1999" in small["nodes"] and "n0" not in small["nodes"]


# -- the legacy record parse --------------------------------------------------------

LEGACY = """RETRO @ R0
## A. 세션 회고
...
## B. cflow 정의 리뷰
#### 제안 1: 착지 대상이 없을 때 상위 세션 인계 갈래를 둔다
- 위치: `src/claude_launcher/workflows/v2/improv-worker-v2.yaml`:8147 — `landing-target-gate` / `x`
- 우선순위: P2

#### 제안 2: closure-choice 질문은 clear면 열지 않는다 (P3)
- 위치: 같은 파일 — `settle/closure-choice`, `settle/closure-wait-timed`
"""


def test_old_records_are_read_by_parsing_their_proposal_blocks():
    got = retro_facts.legacy_findings(LEGACY)
    assert got == [{"title": "착지 대상이 없을 때 상위 세션 인계 갈래를 둔다", "node": "landing-target-gate",
                    "priority": "P2"},
                   {"title": "closure-choice 질문은 clear면 열지 않는다 (P3)", "node": "closure-choice",
                    "priority": "P3"}]


# -- the record format ------------------------------------------------------------

def test_the_record_keeps_form_facts_signals_and_findings(home):
    f = retro_facts.compact(facts_of(journal()))
    rec = retrospection.create(workspace="w", session="s1", payload={
        "title": "t", "body": "RETRO @ R1", "run": "R1", "form": "full", "facts": f,
        "signals": ["human", "rework"],
        "findings": [{"node": "work", "problem": "p", "evidence": "e", "change": "c", "priority": "p2"}]})
    assert rec["form"] == "full" and rec["signals"] == ["rework", "human"]
    assert rec["findings"] == [{"node": "work", "problem": "p", "evidence": "e", "change": "c",
                                "priority": "P2"}]
    assert rec["proposals"] == 1 and rec["facts"]["run"] == "R1"
    listed = retrospection.search()[0]
    assert "facts" not in listed and listed["findings"] and listed["form"] == "full"
    assert retrospection.records(workflow="")[0]["facts"]["run"] == "R1"
    with pytest.raises(retrospection.RetrospectionError, match="priority"):
        retrospection.clean({"title": "t", "body": "b", "findings": [{"problem": "p", "priority": "P1"}]})
    with pytest.raises(retrospection.RetrospectionError, match="signals"):
        retrospection.clean({"title": "t", "body": "b", "signals": ["mood"]})
    with pytest.raises(retrospection.RetrospectionError, match="form"):
        retrospection.clean({"title": "t", "body": "b", "form": "long"})
    with pytest.raises(retrospection.RetrospectionError, match="findings"):
        retrospection.clean({"title": "t", "body": "b", "findings": [{"node": "x"}] * 11})


def test_a_store_written_before_the_new_fields_is_migrated_and_its_rows_read_as_legacy(home, tmp_path):
    import sqlite3
    path = tmp_path / "old.sqlite3"
    db = sqlite3.connect(str(path))
    db.executescript(retrospection._SCHEMA)
    db.execute("INSERT INTO records VALUES ('rt-1','w','s1','run','R0','improv-worker-v2','i','t',?,1,2,'[]',"
               "'',1,'2026-11-01T00:00:00+00:00')", (LEGACY,))
    db.commit()
    db.close()
    old = retrospection.get("rt-1", path=path)
    assert old["form"] == "" and old["facts"] == {} and old["findings"] == [] and old["signals"] == []
    new = retrospection.create(workspace="w", session="s2", payload={"title": "t", "body": "b", "form": "quiet"},
                               path=path)
    assert new["form"] == "quiet"


def test_the_daemon_fills_the_facts_of_a_draft_that_names_its_run(tmp_path):
    from claude_launcher.daemon import wrapup_api
    slot = tmp_path / ".cflow2" / "runs" / "s1@main"
    slot.mkdir(parents=True)
    (slot / "journal.jsonl").write_text("\n".join(json.dumps(e) for e in journal()) + "\n")
    session = type("S", (), {"sdef": type("D", (), {"cwd": str(tmp_path)})()})()
    out = wrapup_api.retro_facts_for(session, {"title": "t", "body": "b", "run": "R1"})
    assert out["facts"]["run"] == "R1" and out["signals"] == []
    typed = {"title": "t", "body": "b", "run": "R1", "facts": {"run": "typed"}}
    assert wrapup_api.retro_facts_for(session, typed) is typed
    other = {"title": "t", "body": "b", "run": "R9"}
    assert wrapup_api.retro_facts_for(session, other) is other


# -- the commands --------------------------------------------------------------------

def _slot(tmp_path, events, scope="s1@main", archived=False):
    slot = (tmp_path / ".cflow2" / "archive" / scope / events[0]["run"]) if archived else \
        (tmp_path / ".cflow2" / "runs" / scope)
    slot.mkdir(parents=True)
    (slot / "journal.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")
    return slot


def test_signals_exits_0_on_a_signal_1_without_and_2_without_a_journal(tmp_path, capsys):
    quiet = _slot(tmp_path, journal())
    assert cli.main(["retrospection", "signals", "--journal", str(quiet / "journal.jsonl")]) == 1
    assert "signals: none" in capsys.readouterr().out
    loud = _slot(tmp_path, journal(ev("forced", "02:00:00", node="x", by="user")), scope="s2@main")
    assert cli.main(["retrospection", "signals", "--journal", str(loud)]) == 0
    assert "signals: human=1" in capsys.readouterr().out
    assert cli.main(["retrospection", "signals", "--journal", str(tmp_path / "none")]) == 2


def test_quiet_files_a_one_line_record_with_the_facts(tmp_path, capsys, monkeypatch):
    slot = _slot(tmp_path, journal(ev("selected", "03:00:00", node="settle/retro-choice", option="skip",
                                      reason="남길 일 없음", by="agent")))
    monkeypatch.setenv("CFLOW_DATA_CLAIM", json.dumps({"issue": "claunch-x1"}))
    monkeypatch.setenv("CFLOW_IN_RETROSPECTION_AUTO_RECORD", "false")
    assert cli.main(["retrospection", "quiet", "--journal", str(slot), "--dry-run"]) == 0
    body = json.loads(capsys.readouterr().out)
    p = body["payload"]
    assert body["kind"] == "retrospection" and body["auto"] is False
    assert p["form"] == "quiet" and p["issue"] == "claunch-x1" and p["run"] == "R1"
    assert p["body"].startswith("RETRO @ R1: skipped -- 남길 일 없음") and "\n" not in p["body"]
    assert p["facts"]["pick"]["option"] == "skip"
    assert p["facts"]["rounds"][0]["n"] == 1 and p["signals"] == []
    retrospection.clean(p)          # the store takes it as it is

    sent = []

    class C:
        def post(self, path, body):
            sent.append((path, body))
            return {"draft": {"id": "wd-1", "status": "confirmed", "applied": {"id": "rt-9"}}}

    from claude_launcher import daemon_client
    monkeypatch.setattr(daemon_client, "connect_with_diagnosis", lambda: (C(), None))
    monkeypatch.setenv("CLAUNCH_SESSION", "s1")
    assert cli.main(["retrospection", "quiet", "--journal", str(slot)]) == 0
    assert sent[0][0] == "/api/wrapup" and sent[0][1]["session"] == "s1"
    assert "rt-9" in capsys.readouterr().out


def test_collect_aggregates_runs_and_records_of_the_window(home, tmp_path, capsys):
    _slot(tmp_path, journal())
    rework = journal(ev("entered", "02:00:00", node="round/item/work", instance="round/item/work@9",
                        type="task", label="work"),
                     ev("reported", "02:10:00", node="round/item/work", instance="round/item/work@9",
                        outcome="ok"),
                     ev("ask_answered", "02:20:00", node="round/land/peer-review", ask="a",
                        decision="changes", by="rv"))
    rework[0] = {**rework[0], "run": "R2"}
    rework.insert(-1, ev("selected", "03:00:00", node="settle/retro-choice", option="skip",
                         reason="r", by="agent"))
    _slot(tmp_path, rework, scope="s2@main", archived=True)
    old = copy.deepcopy(journal())
    old[0] = {**old[0], "run": "R3", "ts": "2026-10-01T00:00:00+00:00"}
    _slot(tmp_path, old, scope="s3@main")
    retrospection.create(workspace="w", session="s9", payload={
        "title": "t", "body": LEGACY, "workflow": "improv-worker-v2"})
    retrospection.create(workspace="w", session="s8", payload={
        "title": "t", "body": "b", "workflow": "improv-worker-v2", "form": "full",
        "findings": [{"node": "landing-target-gate", "problem": "p", "change": "c", "priority": "P3"}]})
    retrospection.create(workspace="w", session="s7", payload={
        "title": "t", "body": "q", "workflow": "improv-worker-v2", "form": "quiet"})
    assert cli.main(["retrospection", "collect", "--root", str(tmp_path), "--since", "2026-11-01",
                     "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["runs"] == 2 and doc["runs_with_signal"] == 1
    assert doc["signals"]["rework"] == 1 and doc["signals"]["rejection"] == 1
    work = next(n for n in doc["nodes"] if n["node"] == "work")
    assert work["runs"] == 2 and work["visits"] == 2 and work["rework"] == 1
    assert doc["picks"] == {"skip": {"signals": 1, "no_signals": 0},
                            "none": {"signals": 0, "no_signals": 1}}
    assert doc["records"] == {"total": 3, "structured": 1, "legacy": 1, "quiet": 1}
    top = doc["recurring"][0]
    assert top["node"] == "landing-target-gate" and top["sessions"] == 2 and top["findings"] == 2
    assert cli.main(["retrospection", "collect", "--root", str(tmp_path), "--since", "2026-11-01"]) == 0
    out = capsys.readouterr().out
    assert "| landing-target-gate | 2 | 2 |" in out and "| skip | 1 | 0 |" in out


# -- the definition and the pack -------------------------------------------------------

def _settle_tail():
    doc = yaml.load(V2.read_text(encoding="utf-8"), Loader=frontend._Loader)
    body = doc["procedures"]["settle"]["body"]
    tail = [s for s in body if isinstance(s, dict) and "try" in s
            and any(isinstance(x, dict) and x.get("id") == "retro-choice" for x in s["try"]["seq"])]
    assert len(tail) == 1
    return doc, tail[0]


def test_the_settle_tail_leaves_the_retrospective_to_the_agents_two_option_pick():
    doc, tail = _settle_tail()
    (pick,) = tail["try"]["seq"]
    ch = pick["choose"]
    assert ch["chooser"] == "agent" and ch["require_reason"] is True
    assert set(ch["options"]) == {"retrospect", "skip"}
    assert ch["options"]["retrospect"]["then"] == ["retrospective"]
    (quiet,) = ch["options"]["skip"]["then"]
    assert quiet["wait"]["probe"] == ["claunch", "retrospection", "quiet"]
    text = V2.read_text(encoding="utf-8")
    assert "retro_signal" not in text and "retro-signal" not in text and "retro-route" not in text
    assert "retro_signal" not in doc["data"]
    node = doc["nodes"]["retrospective"]
    assert "retro-choice" in node["prompt"] and "retro-choice" in node["done_when"]
    assert "(B)" not in node["prompt"] and "개선 제안 수" not in node["done_when"]


def test_the_pack_has_no_definition_review_and_asks_for_structured_findings():
    text = PACK.read_text(encoding="utf-8")
    assert "retro-choice" in text and "claunch retrospection signals" in text
    assert "## B" not in text and "(B) cflow 정의 리뷰" not in text and "#### 제안" not in text
    assert "improv-retrospection-v2" in text and "`findings`" in text and "`form`: `full`" in text


def _drive_tail(tmp_path, monkeypatch, option, quiet_code=0):
    """The packaged settle tail with a stub retrospective: the agent picks
    ``option`` and a probe runner answers the quiet record with ``quiet_code``."""
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    doc = yaml.safe_load(V2.read_text(encoding="utf-8"))
    tail = next(s for s in doc["procedures"]["settle"]["body"] if isinstance(s, dict) and "try" in s
                and any(isinstance(x, dict) and x.get("id") == "retro-choice" for x in s["try"]["seq"]))

    def fix(x):     # a bare ``on:`` loads as True under YAML 1.1
        if isinstance(x, dict):
            return {("on" if k is True else k): fix(v) for k, v in x.items()}
        if isinstance(x, list):
            return [fix(v) for v in x]
        return x
    tail = fix(copy.deepcopy(tail))
    flow = {"cflow": 2, "name": "retro-tail-drive",
            "nodes": {"retrospective": {"title": "r", "prompt": "r", "done_when": "r",
                                        "returns": {"ok": {}}, "effects": []},
                      "after": {"title": "a", "prompt": "a", "done_when": "a", "returns": {"ok": {}},
                                "effects": []}},
            "body": [tail, "after"]}
    chart = frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                  resolve_include=layers.resolver(str(tmp_path)))
    kw = {"cwd": str(tmp_path), "scope": "r"}
    calls = []

    def runner(probe, cwd, *a, **k):
        calls.append(probe)
        return quiet_code, "quiet out"
    runtime.start(chart, caps={}, now=1.0, **kw)
    st = runtime.select(None, option, "남길 일 하나", now=2.0, **kw)
    for t in (2.0, 8.0, 14.0, 20.0):
        st = runtime.wait_tick(t, probe_runner=runner, **kw)
    tasks = [t["label"].rsplit("/", 1)[-1] for t in st.get("tasks") or []]
    return tasks, calls


def test_retrospect_runs_the_retrospective_and_files_no_quiet_record(tmp_path, monkeypatch):
    tasks, calls = _drive_tail(tmp_path, monkeypatch, "retrospect")
    assert tasks == ["retrospective"] and calls == []


def test_skip_files_the_quiet_record_and_moves_on_without_an_agent_turn(tmp_path, monkeypatch):
    tasks, calls = _drive_tail(tmp_path, monkeypatch, "skip")
    assert tasks == ["after"] and len(calls) == 1 and "quiet" in str(calls[0])


def test_a_quiet_record_that_cannot_be_filed_does_not_hold_the_end(tmp_path, monkeypatch):
    tasks, calls = _drive_tail(tmp_path, monkeypatch, "skip", quiet_code=1)
    assert tasks == ["after"]


def test_collect_out_auto_writes_to_the_driving_sessions_scratch(home, tmp_path, capsys, monkeypatch):
    from claude_launcher.daemon import paths
    _slot(tmp_path, journal())
    monkeypatch.setenv("CLAUNCH_SESSION", "s5")
    monkeypatch.setenv("CFLOW2_RUN", "RUN9")
    assert cli.main(["retrospection", "collect", "--root", str(tmp_path), "--since", "2026-11-01",
                     "--out", "auto"]) == 0
    line = capsys.readouterr().out.strip()
    out = paths.session_scratch_dir("s5") / "retrospection-RUN9.md"
    assert line.startswith(f"wrote {out}") and "runs 1" in line and "\n" not in line
    assert out.is_file() and json.loads(out.with_suffix(".json").read_text())["runs"] == 1
