"""land가 blocked로 끝난 회차는 머지 전에 settle로 들어가지 않는다 (claunch-dglwq).

사용자 지시(2026-11-09, 스레드 th-8b6412): 「머지 전에 settle로 못 들어가도록
맞춰줘.」 사례는 런 `20261109-054134-ddca08` — 이슈 `claunch-umf88.1.1`의
PR #952가 열린 채 `land`가 `blocked`(착지 요청 없음)로 끝났는데
`wrapup → recheck → settle → end-decision`까지 갔다. `landed-wait`(머지 대기)는
`landing` 갈래에서만 서므로, 요청을 세우지 않은 `blocked`에는 기다릴 대상이
없었다.

정의가 지키는 것 셋을 여기서 고정한다.

1. `worker-round`의 `blocked` catch가 그 회차를 표시하고(`round-blocked-mark`),
   회차의 마지막 `round-outcome`이 그 표시를 값(`blocked: true`)으로 내보낸다.
2. `rounds` 루프는 그 값(`$data.round.blocked`)을 읽어 `queue-recheck`를 부르지
   않고 `blocked-before-settle`로 간다 — 그 절차는 대기 뒤 `next: next-round`를
   돌려주므로 회차 루프가 끝나지 않고(`settle`의 finally가 돌지 않는다) 회차가
   다시 선다.
3. 나머지 네 결과(`landed`·`held`·`rework`·`pr-submitted`)의 경로는 그대로다:
   `blocked`가 아닌 회차는 지금처럼 `queue-recheck`를 지나며, `done`이면 settle로
   간다.

앞의 둘은 정의 로딩 결과(구조)로, 셋째는 실제 `rounds` 루프 노드를 스텁 위에서
돌려(경로 판정) 고정한다.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

import claude_launcher
from claude_launcher.cflow2 import frontend, inputs, runtime

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"
T0 = 1000.0


def _doc() -> Dict[str, Any]:
    return yaml.load(V2.read_text(encoding="utf-8"), Loader=frontend._Loader)


def _node(body: List[Any], node_id: str) -> Dict[str, Any]:
    for item in body:
        if isinstance(item, dict) and item.get("id") == node_id:
            return item
    raise AssertionError(f"the definition lost node {node_id}")


def _batch_catch(doc: Dict[str, Any]) -> Dict[str, Any]:
    """round-body(작업 회차 갈래) 안의 batch 루프의 catch."""
    round_proc = doc["procedures"]["worker-round"]
    round_body = _node(round_proc["body"], "round-body")
    work_branch = [b for b in round_body["cond"] if "else" in b][0]["else"]
    batch = _node(work_branch, "batch")
    return batch["loop"]["do"]["catch"]


# ── 1. 정의 구조 ────────────────────────────────────────────────────────────

def test_a_blocked_land_marks_the_round_and_lets_it_be_reported():
    """blocked catch가 표시를 세우고, 회차 끝이 그 표시를 값으로 낸다.

    표시가 없으면 회차를 부른 쪽(rounds)은 이 회차가 착지 없이 끝났다는 것을
    알 수 없고, 게이트가 설 자리가 없다.
    """
    doc = _doc()
    handler = _batch_catch(doc)["blocked"]
    marks = [n for n in handler
             if isinstance(n, dict) and n.get("call") == "round-blocked-mark"]
    assert marks, "the blocked catch no longer marks the round"
    assert marks[0]["with"] == {"blocked": True}
    assert marks[0]["bind"] == "blocked_round"
    # 표시한 뒤 배치를 나온다 — wrapup·round-report를 지나 회차 끝에 닿는다.
    assert handler[-1] == {"break": "batch"}

    round_proc = doc["procedures"]["worker-round"]
    outcome = _node(round_proc["body"], "round-outcome")
    guarded = [b for b in outcome["cond"]
               if isinstance(b, dict) and "blocked" in str(b.get("if") or "")]
    assert guarded, "round-outcome no longer emits the blocked flag"
    assert guarded[0]["then"]["return"] == "ok"
    assert guarded[0]["then"]["value"] == {"blocked": True}
    assert round_proc["returns"]["ok"]["blocked"] == "bool?"


def test_the_rounds_loop_skips_queue_recheck_when_the_round_ended_blocked():
    """blocked 회차의 갈래에는 queue-recheck가 없고 게이트가 있다."""
    doc = _doc()
    rounds = _node(doc["body"]["try"], "rounds")
    # the step right after the round call; the pending gates (claunch-uucld)
    # stand before the round, so the position is read from the round's id
    do = rounds["loop"]["do"]
    at = [i for i, n in enumerate(do) if isinstance(n, dict) and n.get("id") == "round"][0]
    after_round = do[at + 1]["cond"]
    guards = [b for b in after_round if isinstance(b, dict) and "if" in b]
    blocked = [b for b in guards if "$data.round.blocked == true" in b["if"]]
    assert blocked, "the rounds loop lost the blocked guard"
    assert blocked[0]["then"] == [{"id": "blocked-before-settle",
                                   "call": "blocked-before-settle",
                                   "bind": "recheck"}]
    # queue-recheck는 다른 갈래에만 있다 — blocked 회차는 done을 받지 않는다.
    assert not any(n.get("call") == "queue-recheck" for n in blocked[0]["then"])
    other = [b for b in after_round if "else" in b][0]["else"]
    assert any(n.get("call") == "queue-recheck" for n in other)


def test_blocked_before_settle_waits_and_keeps_the_round_loop_running():
    """게이트의 반환값은 done이 아니다 — while이 회차를 다시 돌린다."""
    doc = _doc()
    proc = doc["procedures"]["blocked-before-settle"]
    # 대기는 사람의 처분 선택과 race로 선다(claunch-az237.6) — 대기 갈래를 찾는다.
    race = _node(_node(proc["body"], "blocked-race")["try"], "blocked-race-par")
    wait = race["par"]["branches"]["wait"]
    assert wait["id"] == "blocked-wait", "the gate no longer waits — a blocked round would spin"
    assert wait["wait"]["seconds"] > 0
    assert wait["wait"].get("probe") is None  # 타이머다(차단은 재는 값이 아니다)
    last = proc["body"][-1]
    assert last["return"] == "ok"
    assert last["value"]["next"] != "done"
    assert last["value"]["next"] == "next-round"


def test_the_mark_resets_when_the_round_starts():
    """앞 회차의 표시가 다음 회차로 새지 않는다(claunch-k3p0g).

    지우는 자리는 worker-round의 첫 노드다 — land에 닿지 않는 회차
    (feasibility-hold, 조사·설계, 협의 대기)도 그 자리는 지난다. 지우는 자리가
    land의 입구였던 동안에는 그 회차들이 앞 회차의 true를 그대로 내보냈고,
    사용자가 착수를 거절한 회차가 blocked 대기로 1800초마다 다시 섰다(런
    20261123-073129-13762f).
    """
    doc = _doc()
    body = doc["procedures"]["worker-round"]["body"]
    first = body[0]
    assert first.get("id") == "round-blocked-reset", "the reset is not the round's first node"
    assert first["call"] == "round-blocked-mark"
    assert first["with"] == {"blocked": False}
    assert first["bind"] == "blocked_round"
    # land에는 남지 않는다 — 리셋 자리는 하나다.
    land = doc["procedures"]["land"]
    assert not [n for n in land["body"]
                if isinstance(n, dict) and n.get("call") == "round-blocked-mark"]


def test_queue_recheck_does_not_reopen_a_round_on_a_held_issue():
    """feasibility-hold가 남긴 HOLD 이슈만 남으면 queue-recheck는 next-round가 아니다.

    회차 시작 리셋 뒤 decline 회차는 blocked가 아니므로 queue-recheck를 지난다.
    그 판정이 HOLD를 읽지 않으면 blocked-wait 대신 queue-recheck에서 같은
    루프가 선다 — 그 판정은 에이전트의 선택이라 아래 경로 테스트는 스텁하고,
    여기서 그 선택의 규칙 문구를 고정한다.
    """
    doc = _doc()
    prompt = doc["procedures"]["queue-recheck"]["body"]["choose"]["prompt"]
    assert "해소되지 않은 `HOLD:` 코멘트가 붙은 in_progress 이슈는" in prompt
    assert "착수할 수 없다" in prompt
    assert "그것만 남았으면 next-round가 아니고" in prompt
    hold = doc["nodes"]["feasibility-hold"]["prompt"]
    assert "HOLD: feasibility rejected by user" in hold
    # 앞 회차의 미착지는 HOLD 코멘트에 실려 settle-check가 상위에게 묻는다.
    assert "${data.round.blocked}" in hold


# ── 2. 경로 판정: 실제 rounds 노드를 스텁 위에서 돌린다 ─────────────────────

def _drive(tmp_path, blocked: bool):
    """실제 `rounds` 루프 노드를 돌린다. 회차·큐 재판정·정산만 스텁이다.

    `blocked-before-settle`과 `round-blocked-mark`는 정본 그대로 쓴다 — 이
    테스트가 재는 것이 그 둘과 rounds의 배선이기 때문이다.
    """
    doc = _doc()
    doc.pop("spec", None)
    rounds = copy.deepcopy(_node(doc["body"]["try"], "rounds"))
    settle_finally = copy.deepcopy(doc["body"]["finally"])
    doc["procedures"]["worker-round"] = {
        "returns": {"ok": {"release": "bool?", "blocked": "bool?"}},
        "body": [{"return": "ok", "value": {"blocked": blocked}}],
    }
    doc["procedures"]["queue-recheck"] = {
        "returns": {"ok": {"next": "str", "mode": "str"}},
        "body": [{"return": "ok", "value": {"next": "done", "mode": "full"}}],
    }
    doc["procedures"]["settle"] = {"body": ["settle-stand-in"]}
    # 정본의 루트 본문 구조(try: 회차 루프 / finally: settle)를 그대로 쓴다 —
    # finally를 빼면 settle이 도는지 자체를 잴 수 없다.
    doc["procedures"]["drive-rounds"] = {
        "params": {"verify": {"type": "str", "default": ""}},
        "body": {"try": [rounds], "finally": settle_finally},
    }
    doc["nodes"]["settle-stand-in"] = {"title": "settle", "prompt": "settle",
                                       "done_when": "settle",
                                       "returns": {"ok": {}}, "effects": []}
    doc["body"] = [{"call": "drive-rounds"}]
    chart = frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                  resolve_include=None)
    chart = inputs.apply(chart, {})
    kw = {"cwd": str(tmp_path), "scope": "blocked-settle", "now": T0}
    return runtime.start(chart, caps={}, **kw), kw


def _settle_ran(st) -> bool:
    """settle이 돌았는가 — settle 절차에만 있는 스탠드인 작업이 서 있는가/실행됐는가.

    settle은 마지막 finally이므로, 그 안의 작업이 한 번이라도 섰으면 settle이
    실행된 것이다. 이 테스트의 스텁 `settle` 절차는 그 작업 하나뿐이다.
    """
    labels = [t["label"] for t in st.get("tasks") or []]
    if "settle-stand-in" in labels:
        return True
    return any("settle-stand-in" in str(key) for key in (st.get("result") or {}))


def test_a_blocked_round_does_not_reach_settle_and_stands_again(tmp_path):
    st, kw = _drive(tmp_path, blocked=True)
    # 회차 하나: blocked로 끝났고 루프가 끝나지 않았다.
    assert not _settle_ran(st), "settle ran after a blocked round"
    waits = [w for w in st.get("waits") or [] if "blocked-wait" in str(w.get("node"))]
    assert waits, f"no blocked wait; tasks {[t['label'] for t in st['tasks']]}"

    st = runtime.wait_tick(T0 + 1801, cwd=kw["cwd"], scope=kw["scope"])
    # 대기가 끝나면 회차가 다시 선다(rounds 루프 2번째 반복). settle은 여전히
    # 돌지 않았고, 다시 선 회차도 blocked로 끝나 같은 대기에 서 있다.
    assert not _settle_ran(st), "settle ran after the blocked round stood again"
    assert st.get("round_now") == 2
    assert [w.get("node") for w in st.get("waits") or []] == [
        "body.0/blocked-before-settle/blocked-wait"]


def test_an_unblocked_round_still_ends_in_settle(tmp_path):
    """게이트는 blocked에만 선다 — 나머지 결과의 경로는 그대로다."""
    st, _ = _drive(tmp_path, blocked=False)
    assert _settle_ran(st), "settle did not run for a round that did not block"
    assert [t["label"] for t in st["tasks"]] == ["settle-stand-in"]


# ── 3. 회차 시작 리셋: 실제 리셋·표시·round-outcome 위에서 회차를 이어 돌린다 ──

def _drive_rounds(tmp_path, monkeypatch):
    """rounds 루프와 worker-round의 리셋·blocked 표시·round-outcome을 정본 그대로 쓴다.

    worker-round의 나머지(intake부터 land·wrapup까지)는 선택 하나
    `round-end`로 줄인다: `land-blocked`는 land의 blocked catch가 하는 일
    (정본의 blocked-mark 노드)을, `feasibility-hold`는 그 회차가 land에 닿지
    않는다는 것(아무 표시도 하지 않는다)을 나타낸다. queue-recheck는 HOLD
    이슈만 남은 큐의 판정(done)으로 스텁한다 — 그 규칙 문구는
    test_queue_recheck_does_not_reopen_a_round_on_a_held_issue가 고정한다.
    """
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    doc = _doc()
    doc.pop("spec", None)
    real = doc["procedures"]["worker-round"]
    reset = copy.deepcopy(real["body"][0])
    outcome = copy.deepcopy(_node(real["body"], "round-outcome"))
    mark = copy.deepcopy(_batch_catch(doc)["blocked"][0])
    assert reset["id"] == "round-blocked-reset" and mark["id"] == "blocked-mark"
    doc["procedures"]["worker-round"] = {
        "params": copy.deepcopy(real["params"]),
        "returns": copy.deepcopy(real["returns"]),
        "body": [
            reset,
            {"id": "round-end", "choose": {
                "chooser": "agent",
                "prompt": "이 회차가 어떻게 끝났는가",
                "options": {
                    "land-blocked": {"description": "land가 blocked로 끝났다", "then": [mark]},
                    "feasibility-hold": {"description": "사용자가 착수를 거절했다", "then": []},
                    "landed": {"description": "착지했다", "then": []},
                }}},
            outcome,
        ],
    }
    doc["procedures"]["queue-recheck"] = {
        "returns": {"ok": {"next": "str", "mode": "str"}},
        "body": [{"return": "ok", "value": {"next": "done", "mode": "full"}}],
    }
    doc["procedures"]["blocked-freeze-record"] = {"body": []}
    rounds = copy.deepcopy(_node(doc["body"]["try"], "rounds"))
    settle_finally = copy.deepcopy(doc["body"]["finally"])
    doc["procedures"]["settle"] = {"body": ["settle-stand-in"]}
    doc["procedures"]["drive-rounds"] = {
        "params": {"verify": {"type": "str", "default": ""}},
        "body": {"try": [rounds], "finally": settle_finally},
    }
    doc["nodes"]["settle-stand-in"] = {"title": "settle", "prompt": "settle",
                                       "done_when": "settle",
                                       "returns": {"ok": {}}, "effects": []}
    doc["body"] = [{"call": "drive-rounds"}]
    chart = frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                  resolve_include=None)
    chart = inputs.apply(chart, {})
    kw = {"cwd": str(tmp_path), "scope": "blocked-reset"}
    return runtime.start(chart, caps={}, now=T0, **kw), kw


def _end_round(st, how, kw, now):
    [gate] = [c for c in st["choices"] if c["label"] == "round-end"]
    return runtime.select(gate["instance"], how, reason="test", now=now, **kw)


def _round_ends_open(st):
    return [c for c in st.get("choices") or [] if c["label"] == "round-end"]


def test_a_declined_round_after_a_blocked_round_reaches_settle(tmp_path, monkeypatch):
    """회차1 blocked → 회차2 feasibility decline → settle. 회차3은 서지 않는다."""
    st, kw = _drive_rounds(tmp_path, monkeypatch)
    st = _end_round(st, "land-blocked", kw, T0 + 1)
    assert not _settle_ran(st)
    assert [w["node"] for w in st["waits"]] == ["body.0/blocked-before-settle/blocked-wait"]

    st = runtime.wait_tick(T0 + 1802, cwd=kw["cwd"], scope=kw["scope"])
    assert st["round_now"] == 2
    # 회차 2의 첫 노드가 앞 회차의 표시를 지웠다.
    assert st["data"]["blocked_round"] == {"blocked": False}
    st = _end_round(st, "feasibility-hold", kw, T0 + 1803)

    assert _settle_ran(st), "a round the user declined did not reach settle"
    assert [t["label"] for t in st["tasks"]] == ["settle-stand-in"]
    assert not st.get("waits"), st.get("waits")
    assert not _round_ends_open(st), "a third round stood"
    assert st["round_now"] == 2
    assert st["data"]["round"]["blocked"] is False


def test_a_declined_first_round_reaches_settle(tmp_path, monkeypatch):
    """앞 회차가 없는 decline 회차도 settle로 간다."""
    st, kw = _drive_rounds(tmp_path, monkeypatch)
    st = _end_round(st, "feasibility-hold", kw, T0 + 1)
    assert _settle_ran(st)
    assert [t["label"] for t in st["tasks"]] == ["settle-stand-in"]
    assert st["round_now"] == 1
    assert not _round_ends_open(st)


def test_two_blocked_rounds_still_wait_each_time(tmp_path, monkeypatch):
    """리셋은 그 회차의 blocked를 지우지 않는다 — blocked로 끝난 회차는 매번 대기한다."""
    st, kw = _drive_rounds(tmp_path, monkeypatch)
    st = _end_round(st, "land-blocked", kw, T0 + 1)
    st = runtime.wait_tick(T0 + 1802, cwd=kw["cwd"], scope=kw["scope"])
    st = _end_round(st, "land-blocked", kw, T0 + 1803)
    assert not _settle_ran(st)
    assert [w["node"] for w in st["waits"]] == ["body.0/blocked-before-settle/blocked-wait"]
    assert st["round_now"] == 2


def test_merge_by_person_opens_a_fresh_round_that_settles(tmp_path, monkeypatch):
    """az237.6의 merge-by-person: 새 회차는 표시 없이 시작하고, 착지로 끝나면 settle이다."""
    st, kw = _drive_rounds(tmp_path, monkeypatch)
    st = _end_round(st, "land-blocked", kw, T0 + 1)
    [gate] = [c for c in st["choices"] if c["label"] == "blocked-disposition"]
    st = runtime.select(gate["instance"], "merge-by-person", reason="사람", caller="user",
                        now=T0 + 2, **kw)
    st = runtime.wait_tick(T0 + 3, probe_runner=lambda *a, **k: (0, ""),
                           cwd=kw["cwd"], scope=kw["scope"])
    assert st["round_now"] == 2
    assert st["data"]["blocked_round"] == {"blocked": False}
    st = _end_round(st, "landed", kw, T0 + 4)
    assert _settle_ran(st)
    assert [t["label"] for t in st["tasks"]] == ["settle-stand-in"]
