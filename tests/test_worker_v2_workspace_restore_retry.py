"""작업 위치 복원 검증의 실패가 회차를 바로 정산으로 떨어뜨리지 않는다 (claunch-0hxoc).

사례: gds6 런 20261207-064257-5e2c5d에서 `workspace-restore-check`의 verify가 도구
오류(exit 2) 한 번으로 실패했고, 세션이 그 단계를 fail로 보고하자 회차가 착지 없이
정산으로 갔다. 정의가 지키는 것을 실제 `workspace-restore-attempts` 프로시저를
돌려 고정한다(verify 명령만 스텁: 보고 결과가 검증 통과·실패를 대신한다).

1. 한 쌍이 실패하면 쌍이 다시 돈다(최대 3회). 재시도 뒤 성공하면 일곱 키 객체가 돌아온다.
2. 세 번 모두 실패하면 런이 실패로 끝나지 않고 질문이 선다(retry-restore | to-settle).
3. to-settle은 종전 동작(fail)이다. retry-restore는 쌍을 다시 3회 돌고 성공하면 이어진다.
4. 3600초 안에 답이 없으면 to-settle로 간다 — 무응답에 런이 영구히 서지 않는다.
5. 회차 흐름의 세 호출 자리가 모두 이 프로시저를 쓴다.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

import claude_launcher
from claude_launcher.cflow2 import frontend, inputs, layers, runtime

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"
T0 = 1000.0
KEYS = ("worktree", "repository", "branch", "base", "base_hash", "board_cwd", "run_cwd")
LOCATION: Dict[str, Any] = {k: None for k in KEYS}
# 호출 자리마다 펼쳐진 프로시저의 restore-ask 자리(test_cflow2_end_nudge.RESTORE_SITES와 같다).
RESTORE_SITES = (
    "round/round-start.if0.0/restore-ask.call",
    "round/round-start.else.8/restore-ask.call",
    "round/work-setup.else.4.if0.1/restore-ask.call",
)
LAST = {**LOCATION, "worktree": "/wt/last"}
BRIEF = {"problem": "p", "options": [
    {"name": n, "summary": "s", "risk": "r", "outcome": "o", "reversibility": "reversible"}
    for n in ("retry-restore", "to-settle")], "recommendation": "to-settle", "why": "w"}


def _doc() -> Dict[str, Any]:
    return yaml.load(V2.read_text(encoding="utf-8"), Loader=frontend._Loader)


@pytest.fixture
def kw(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    return {"cwd": str(tmp_path), "scope": "wsrestore", "now": T0}


def _stub_restore(doc, cwd, locations):
    """``workspace-restore``는 engine 태스크다(claunch-u7zh7): 엔진이
    ``claunch workspace location``을 실행한다. 테스트에서는 그 명령을
    정해진 값 목록을 시도마다 차례로 내는 스텁으로 바꾼다."""
    script = cwd / "location_stub.py"
    script.write_text(
        "import json, pathlib, sys\n"
        "p = pathlib.Path(sys.argv[1]); n = p.with_suffix('.n')\n"
        "i = int(n.read_text()) if n.exists() else 0\n"
        "vals = json.loads(p.read_text(encoding='utf-8'))\n"
        "n.write_text(str(i + 1))\n"
        "print(json.dumps(vals[min(i, len(vals) - 1)]))\n",
        encoding="utf-8",
    )
    data = cwd / "locations.json"
    data.write_text(json.dumps(list(locations)), encoding="utf-8")
    doc["nodes"]["workspace-restore"]["do"][0]["run"]["cmd"] = [
        f"'{Path(sys.executable).as_posix()}'",
        f"'{script.as_posix()}'",
        f"'{data.as_posix()}'",
    ]


def _start(kw, locations=(LOCATION,)):
    doc = _doc()
    doc.pop("spec", None)
    # verify 명령은 스텁: 검증 결과는 단계 보고(ok | fail)가 대신한다.
    doc["nodes"]["workspace-restore-check"].pop("verify", None)
    _stub_restore(doc, Path(kw["cwd"]), locations)
    # 프로시저 다음에 서는 스텁 작업이 bind된 값을 프롬프트로 보여 준다.
    doc["nodes"]["after-restore"] = {"title": "after", "prompt": "MOVE=${data.workspace_move}",
                                     "done_when": "x", "returns": {"ok": {}}, "effects": []}
    doc["body"] = [{"call": "workspace-restore-attempts", "bind": "workspace_move"},
                   "after-restore"]
    chart = frontend.compile_text(json.dumps(doc, ensure_ascii=False), resolve_include=None)
    chart = inputs.apply(chart, {})
    return runtime.start(chart, caps={}, **kw)


def _labels(st):
    return [t["label"] for t in st.get("tasks") or []]


def _moved(st):
    prompt = st["tasks"][0]["prompt"]
    return json.loads(prompt.split("MOVE=", 1)[1].replace("None", "null").replace("'", '"'))


def _pair(st, kw, check_ok: bool, t: float):
    """엔진이 복원한 뒤 선 검증 단계를 ok 또는 fail로 보고한다."""
    assert _labels(st) == ["workspace-restore-check"], _labels(st)
    return runtime.report(st["tasks"][0]["instance"], "ok" if check_ok else "fail",
                          {} if check_ok else {"reason": "verify-location exit 2"},
                          **{**kw, "now": t + 1})


def _three_failed_pairs(kw):
    st = _start(kw)
    for i in range(3):
        st = _pair(st, kw, False, T0 + 10 * (i + 1))
    return st


def test_a_pair_that_passes_after_failures_continues_the_round(kw):
    st = _start(kw, (LOCATION, LOCATION, LAST))
    st = _pair(st, kw, False, T0 + 10)
    st = _pair(st, kw, False, T0 + 20)
    assert st["status"] == "running" and not st.get("asks")
    # 마지막 시도만 다른 값을 낸다 — bind된 값이 마지막 시도의 것이어야 한다.
    st = _pair(st, kw, True, T0 + 30)
    assert _labels(st) == ["after-restore"], _labels(st)
    assert _moved(st) == LAST


def test_three_failed_pairs_raise_a_question_instead_of_ending_the_run(kw):
    st = _three_failed_pairs(kw)
    assert st["status"] == "running", "the run ended without asking"
    assert _labels(st) == ["ask-frame"]
    st = runtime.report(st["tasks"][0]["instance"], "ok", {"brief": BRIEF}, **kw)
    (ask,) = st["asks"]
    assert [o["name"] for o in ask["options"]][:2] == ["retry-restore", "to-settle"]
    assert "flow_nudge" in ask["task_prompt"]


def test_to_settle_is_the_old_behaviour(kw):
    st = _three_failed_pairs(kw)
    runtime.report(st["tasks"][0]["instance"], "ok", {"brief": BRIEF}, **kw)
    runtime.approve(None, decision="to-settle", reason="접는다", **kw)
    assert runtime.status(**kw)["status"] == "failed"


def test_retry_restore_runs_the_pair_again_and_continues_when_it_passes(kw):
    st = _three_failed_pairs(kw)
    runtime.report(st["tasks"][0]["instance"], "ok", {"brief": BRIEF}, **kw)
    runtime.approve(None, decision="retry-restore", reason="도구를 고쳤다", **kw)
    st = runtime.status(**kw)
    # retry-restore는 쌍을 다시 돈다: 엔진이 복원을 실행하고 검증 단계가 선다.
    assert st["status"] == "running" and _labels(st) == ["workspace-restore-check"]
    st = _pair(st, kw, True, T0 + 100)
    assert _labels(st) == ["after-restore"] and _moved(st) == LOCATION


def test_retry_restore_gets_three_more_attempts_then_asks_again(kw):
    st = _three_failed_pairs(kw)
    runtime.report(st["tasks"][0]["instance"], "ok", {"brief": BRIEF}, **kw)
    runtime.approve(None, decision="retry-restore", reason="한 번 더", **kw)
    st = runtime.status(**kw)
    for i in range(3):
        st = _pair(st, kw, False, T0 + 100 + 10 * i)
    assert st["status"] == "running" and _labels(st) == ["ask-frame"]


def test_an_unanswered_question_falls_to_settle_after_the_deadline(kw):
    st = _three_failed_pairs(kw)
    runtime.report(st["tasks"][0]["instance"], "ok", {"brief": BRIEF}, **kw)
    assert runtime.status(**kw)["status"] == "waiting_approval"
    runtime.wait_tick(T0 + 40 + 3601, cwd=kw["cwd"], scope=kw["scope"])
    assert runtime.status(**kw)["status"] == "failed"


def test_the_pair_exists_only_inside_the_attempts_procedure():
    """컴파일된 차트에서 쌍의 task 노드는 모두 프로시저가 펼쳐진 자리(restore-ask를 함께
    가진 자리)에만 있다 — 호출 자리에 흩어진 복사본이 있으면 그 노드는 짝이 없다."""
    chart = layers.load("improv-worker-v2")
    for label in ("workspace-restore", "workspace-restore-check"):
        ids = [n.id for n in chart.nodes.values() if n.type == "task" and n.label == label]
        assert len(ids) == len(RESTORE_SITES), (label, ids)
        for node_id in ids:
            assert node_id.rsplit("/", 1)[0] + "/restore-ask.call" in RESTORE_SITES, node_id


def test_the_check_has_a_done_when():
    check = layers.load("improv-worker-v2").nodes["round/round-start.else.8/workspace-restore-check"]
    assert check.get("done_when"), "done_when is missing for the check"


def _start_with_check(kw, locations=(LOCATION,)):
    """_start와 같되 검증 노드의 verify를 남긴다 — 검증이 받는 env를 잰다."""
    doc = _doc()
    doc.pop("spec", None)
    _stub_restore(doc, Path(kw["cwd"]), locations)
    doc["nodes"]["after-restore"] = {"title": "after", "prompt": "MOVE=${data.workspace_move}",
                                     "done_when": "x", "returns": {"ok": {}}, "effects": []}
    doc["body"] = [{"call": "workspace-restore-attempts", "bind": "workspace_move"},
                   "after-restore"]
    chart = frontend.compile_text(json.dumps(doc, ensure_ascii=False), resolve_include=None)
    return runtime.start(inputs.apply(chart, {}), caps={}, **kw)


VERIFY = ["claunch", "workspace", "verify-location", "--data", "workspace_restore"]


def test_the_check_reads_the_location_this_attempt_restored(kw):
    """검증 명령은 방금 복원한 값을 런 데이터 workspace_restore로 읽는다 (claunch-jj0ts).

    new-task로 이어받은 런은 workspace_move가 일곱 키 모두 null로 시작한다. 그 세션에
    저장된 작업 위치가 있으면 복원은 그 위치를 보고하는데, 검증이 호출 뒤의 bind를
    기다리면 null과 저장 위치를 비교해 세 번 모두 실패한다. 검증하는 동안
    workspace_move는 아직 바뀌지 않는다 — 통과한 값만 호출부가 옮긴다."""
    first = {**LOCATION, "worktree": "/wt/first"}
    st = _start_with_check(kw, (first, LAST))
    seen = []

    def runner(command, cwd, env, timeout):
        attempt = json.loads(env["CFLOW_DATA_WORKSPACE_RESTORE"])
        seen.append((list(command), attempt, json.loads(env["CFLOW_DATA_WORKSPACE_MOVE"])))
        # 첫 시도의 검증은 불일치(exit 1)로 실패하고, 둘째 시도는 통과한다.
        return (1 if attempt == first else 0), "", False

    # 둘째 시도가 앞 시도의 bind 값이 아니라 자기 복원값을 읽는지도 본다.
    for reported in (first, LAST):
        assert _labels(st) == ["workspace-restore-check"], _labels(st)
        check = st["tasks"][0]["instance"]
        runtime.report(check, "ok", {}, verify_runner=runner, **kw)
        runtime.verify_join(30)  # verify는 백그라운드 스레드에서 돈다
        st = runtime.status(**kw)
        if reported is first:
            # 검증이 실패하면 단계는 남는다 — 프롬프트대로 fail로 보고해 쌍을 다시 돈다.
            assert _labels(st) == ["workspace-restore-check"], _labels(st)
            st = runtime.report(check, "fail", {"reason": "verify-location exit 1"}, **kw)
    assert seen == [(VERIFY, first, LOCATION), (VERIFY, LAST, LOCATION)], seen
    assert _labels(st) == ["after-restore"] and _moved(st) == LAST


def test_a_restore_that_never_passes_leaves_workspace_move_as_it_was(kw):
    """세 번 모두 검증에 실패한 시도값은 workspace_move에 들어가지 않는다 (claunch-jj0ts 리뷰).

    시도값은 workspace_restore에만 묶인다. 질문이 열려 있는 동안(최대 3600초)
    workspace_move는 시작 값 그대로이고, to-settle 뒤에는 호출부의 bind가 프로시저의
    fail 결과를 쓴다 — 어느 쪽에서도 검증에 실패한 위치가 작업 위치로 읽히지 않는다."""
    from claude_launcher.cflow2.store import RunStore
    bad = {**LOCATION, "worktree": "/wt/unverified"}
    st = _start_with_check(kw, (bad,))

    def data():
        return json.loads(RunStore(kw["cwd"], kw["scope"]).state_path.read_text(encoding="utf-8"))["data"]

    def runner(command, cwd, env, timeout):
        return 1, "error: run data does not match the saved work location", False

    for _ in range(3):
        assert _labels(st) == ["workspace-restore-check"], _labels(st)
        check = st["tasks"][0]["instance"]
        runtime.report(check, "ok", {}, verify_runner=runner, **kw)
        runtime.verify_join(30)  # verify는 백그라운드 스레드에서 돈다
        assert _labels(runtime.status(**kw)) == ["workspace-restore-check"]
        st = runtime.report(check, "fail", {"reason": "verify-location exit 1"}, **kw)
    assert _labels(st) == ["ask-frame"], _labels(st)
    assert data()["workspace_move"] == LOCATION
    assert data()["workspace_restore"] == bad
    runtime.report(st["tasks"][0]["instance"], "ok", {"brief": BRIEF}, **kw)
    runtime.approve(None, decision="to-settle", reason="접는다", **kw)
    assert runtime.status(**kw)["status"] == "failed"
    assert (data()["workspace_move"] or {}).get("worktree") != bad["worktree"]
