"""기착 게이트와 재심의 순서 (claunch-eyz0s.2).

``land``의 착지 게이트(확인 넷, 열린 제동 마커 없음)는 ``submit``보다 앞이고,
그 마커를 풀 수 있는 재심(``peer-review``)은 ``submit`` 안에 있다. 그래서
재작업 회차는 자기 리뷰 지적이 남아 있는 한 게이트를 통과할 수 없었고, 고칠
수 있는 유일한 세션(리뷰어)은 그 게이트를 통과해야만 불렸다 — 실측에서 이
런이 그 자리에서 사흘 가까이 사람 결정을 기다렸다.

이 파일이 고정하는 것 둘:

1. **순서** — 실제 ``land`` 본문을 재작업 회차로 몰아, 재심이 통합 요청보다
   앞에 선다는 것. 그 순서가 재작업 대기 판정의 방어선이다: 새 리뷰 판정이
   요청보다 먼저 보드에 서고, 다시 ``changes``면 요청이 나가지 않는다.
2. **마커 표기** — 리뷰어의 ``CHANGES REQUESTED``가 심사한 tip을 함께 적는다.
   tip이 없으면 어느 회차의 판정인지 보드에서 갈리지 않는다. 마커 낱말
   ``CHANGES REQUESTED``는 ``gates/review_marker.py``가 보드 코멘트에서
   읽는 낱말이므로, 마커를 쓰라고 지시하는 자리의 꼴만 고정한다.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

import claude_launcher
from claude_launcher.cflow2 import frontend, layers, runtime

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"

#: ``land``가 부르는 잎 중 셸·데몬·보드가 필요한 것. 본문·게이트·재심 ·
#: 대기는 파일 자신의 것을 쓴다 — 스텁은 판정 대상이 아니다.
STUB = {
    "merge-ready": {"prompt": "merge-ready", "returns": {"ok": {"code": "int"}}},
    "rebase": {"prompt": "rebase", "returns": {"ok": {"tip": "str?"}}},
    "reviewer-ensure": {"prompt": "reviewer-ensure", "returns": {"ok": {"code": "int"}}},
    # claunch-ui7wj: submit이 reviewer-ensure와 peer-review 사이에 여는 리뷰
    # 보고 쓰레드. 판정 대상(정렬·재심 순서)이 아니므로 스텁한다 — 이 파일이
    # 고정하는 것은 peer-review가 integration-request 앞에 서는가다.
    "review-report-thread": {"prompt": "review-report-thread",
                             "returns": {"ok": {"thread_id": "str?",
                                                "invited": "bool?"}}},
    # claunch-u3hmg: 손님 초대는 peer-review 답 뒤에 서는 별도 노드다. 같은
    # 이유로 스텁한다 — 이 파일이 고정하는 것은 재심의 순서이고, 리뷰어가
    # 답한 뒤 되감기 전에 초대가 서는지는 여기서 재지 않는다.
    "review-invite": {"prompt": "review-invite",
                      "returns": {"ok": {"reviewer": "str?", "invited": "bool?",
                                         "why": "str?"}}},
    "confirm-landed": {"prompt": "confirm-landed",
                       "returns": {"ok": {"merge": "str", "tip": "str?"}}},
    "integration-request": {"prompt": "integration-request",
                            "returns": {"ok": {"tip": "str", "issues": "list"},
                                        "blocked": {"reason": "str"}}},
    "integration-validation": {"prompt": "integration-validation",
                               "returns": {"ok": {"state": "str", "tip": "str",
                                                  "target": "str", "evidence": "str"}}},
    "pr-publish": {"prompt": "pr-publish", "returns": {"ok": {}}},
    "ensure-issue": {"prompt": "ensure-issue", "returns": {"ok": {"issue": "str"}}},
    "landing-nudge": {"prompt": "landing-nudge", "returns": {"ok": {}}},
    "landing-review": {"prompt": "landing-review",
                       "returns": {"ok": {}, "hold": {"reason": "str?"}}},
    "landing-review-leader": {"prompt": "landing-review-leader",
                              "returns": {"ok": {}, "hold": {"reason": "str?"}}},
    "peer-review": {"prompt": "peer-review",
                    "returns": {"ok": {}, "changes": {"what": "str?"},
                                "unrouted": {"reason": "str"}}},
    "landed": {"prompt": "landed",
               "returns": {"ok": {"tip": "str", "merge": "str", "target": "str"}}},
}

VALUES = {
    "merge-ready": {"code": 0},
    "rebase": {"tip": "abc"},
    "reviewer-ensure": {"code": 0},
    "review-report-thread": {"invited": True},
    "review-invite": {"reviewer": "s7091-rev", "invited": True},
    "confirm-landed": {"merge": "m"},
    "integration-request": {"tip": "abc", "issues": ["i"]},
    "integration-validation": {"state": "ready", "tip": "abc",
                               "target": "base", "evidence": "measured"},
    "landed": {"tip": "abc", "merge": "m", "target": "master"},
}


def _land_chart(tmp_path):
    """``land`` 하나를 시작 본문으로 세운 차트. 절차 본문·submit의 순서·
    대기 갈래는 정의 파일 그대로다."""
    doc = yaml.load(V2.read_text(encoding="utf-8"), Loader=frontend._Loader)
    for name, node in STUB.items():
        doc["nodes"][name] = node
    doc["body"] = [{"id": "land-call", "call": "land", "bind": "land_out"}]
    doc.pop("spec", None)
    # 착지 요청에 실을 이슈는 이미 귀속됐다고 둔다 — ensure-issue가 대신 설
    # 자리를 없애 그 노드가 경로에 끼어들지 않게 한다.
    doc["data"] = {"claim": {"issue": "probe-issue", "how": "claimed"},
                   "landing": {"medium": "local"},
                   # 작업 위치가 옮겨진 세션으로 두어 정렬 게이트를 merge-ready
                   # 스텁이 재게 한다(merge-measure의 프로브 갈래는
                   # tests/test_merge_ready_stale_gate.py가 고정한다, claunch-1uvx5.5).
                   "workspace_move": {"worktree": "/elsewhere"},
                   "merge_gate": {"code": None, "verdict": None, "target": None,
                                  "output": None, "by": None},
                   "landing_channel": {"state": None, "by": None}}
    doc["returns"] = {"landed": {"merge": "str", "tip": "str?"},
                      "held": {"reason": "str?", "rework": "bool?"},
                      "rework": {"reason": "str?", "rework": "bool"},
                      "blocked": {"reason": "str"}}
    return frontend.compile_text(json.dumps(doc, ensure_ascii=False),
                                 resolve_include=layers.resolver(str(tmp_path)))


def _real_review_outcome(answer: str) -> str:
    """이 파일의 스텁이 그 선택지에 대해 보고해야 하는 outcome 이름.

    스텁은 이 파일이 세운 것이지만 **무엇을 보고**하는지는 정본에서 읽는다.
    스텁이 ``"changes"``를 하드코딩하면 ``options.changes.outcome``을 ``ok``로
    바꾼 변이가 살아남는다(재심 지적, s1262-rev): 그러면 실제 워크플로에서는
    재심이 고칠 것을 골라도 요청이 나가는데 테스트는 green이다. 그래서 선택지
    → outcome 매핑은 정의 파일에서 읽고, 그 이름이 선언돼 있지 않으면 그
    자리에서 죽는다(스텁이 낼 수 없는 이름을 지어내지 않는다).
    """
    doc = yaml.safe_load(V2.read_text(encoding="utf-8"))
    options = (doc["nodes"]["peer-review"].get("ask") or {}).get("options") or {}
    declared = [str((o or {}).get("outcome") or "") for o in options.values()]
    named = {str(name): str((o or {}).get("outcome") or "")
             for name, o in options.items()}
    # ``answer``는 이 파일이 쓰는 답의 이름이다. 옵션 이름이면 그 옵션의
    # outcome을, 이미 outcome 이름이면 그대로 쓴다.
    outcome = named.get(answer) or (answer if answer in declared else "")
    assert outcome, f"peer-review declares no such option or outcome: {answer!r} ({named})"
    return outcome


def _probe(command, *a, **k):
    text = " ".join(command) if isinstance(command, (list, tuple)) else str(command)
    if "landing-target" in text:
        return 0, "target; channel connected"
    return 1, "not yet"


def _drive(tmp_path, monkeypatch, review_answer):
    """실제 ``land``를 몰고 지나간 라벨을 순서대로 낸다.

    ``review_answer``는 ``peer-review``가 낼 답이다. 게이트에서는 ``request``를
    고른다 — 재작업 회차가 스스로 낼 수 있는 유일한 갈래이고, 이 파일이
    검증하는 것은 그 선택이 사람을 세우지 않고 재심까지 가는가다.
    """
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    # 매핑을 정본에서 먼저 읽는다 — 스텁이 낼 수 없는 이름이면 그 자체가
    # 드리프트이므로 아래 report가 거절하고 테스트가 그 자리에서 죽는다.
    review_outcome = _real_review_outcome(review_answer)
    st = runtime.start(_land_chart(tmp_path), caps={}, **kw)
    path, humans = [], []
    for _ in range(60):
        if st.get("asks"):
            # 이 자리에 사람이 서면 그 사실 자체가 실패다 (landing-review는
            # 상위 세션의 질문이고, ask-user는 사람의 문이다).
            humans.append(st["asks"][0]["label"].rsplit("/", 1)[-1])
            break
        choices = [c for c in st.get("choices", []) if not c.get("optional")]
        if choices:
            names = [o["name"] for o in choices[0]["options"]]
            # already-merged(claunch-yzwut.2): 이 회차는 아직 통합 대상에 없다
            pick = next((n for n in ("request", "not-landed") if n in names), names[0])
            path.append("CHOICE:" + pick)
            st = runtime.select(choices[0]["instance"], pick, "확인 셋이 참", **kw)
            continue
        if not st.get("tasks"):
            if st.get("status") == "running" and not st.get("outcome"):
                # 엔진의 프로브(claunch-1uvx5.4/.5): landed-check는 「아직」(1),
                # 착지 채널은 connected(0)로 답한다.
                # 진입 시각이 kw의 now(1.0)로 고정이므로 그 1초 뒤에 잰다 —
                # 프로브의 seconds 안이다. 1은 그 기한(10초) 뒤에 판정된다.
                runtime.wait_tick(2.0, probe_runner=_probe, **{k: v for k, v in kw.items()
                                                              if k != "now"})
                runtime.wait_tick(30.0, probe_runner=_probe,
                                  **{k: v for k, v in kw.items() if k != "now"})
                st = runtime.status(**{k: v for k, v in kw.items() if k != "now"})
                if st.get("tasks") or st.get("choices") or st.get("asks"):
                    path.append("PROBE")
                    continue
            path.append("END:" + str(st.get("outcome")))
            break
        task = st["tasks"][0]
        label = task["label"].rsplit("/", 1)[-1]
        path.append(label)
        if label == "peer-review":
            st = runtime.report(task["instance"], review_outcome,
                                {"what": "1) 표적 테스트가 범위를 덮지 않는다"} if
                                review_outcome == "changes" else {}, **kw)
        else:
            st = runtime.report(task["instance"], "ok", VALUES.get(label, {}), **kw)
    return path, humans


def test_the_rereview_runs_before_the_request_on_a_rework_round(tmp_path, monkeypatch):
    """재작업 회차가 게이트를 통과하면 사람을 세우지 않고, 재심이 통합 요청
    앞에 선다. 이 순서가 「옛 마커가 있는 채로 요청이 나가지 않는다」의
    근거다 — 리뷰어의 새 판정이 요청보다 먼저 보드에 선다."""
    path, humans = _drive(tmp_path, monkeypatch, "ok")
    assert humans == [], f"이 경로에 사람의 문이 섰다: {humans}"
    assert "CHOICE:request" in path, path
    for label in ("merge-ready", "reviewer-ensure", "peer-review", "integration-request"):
        assert label in path, (label, path)
    assert (path.index("reviewer-ensure") < path.index("peer-review")
            < path.index("integration-request")), path
    # 정렬이 재심보다 앞이다 — 리뷰어가 보는 트리가 상위가 머지할 트리다
    assert path.index("merge-ready") < path.index("peer-review"), path


def test_a_second_changes_verdict_stops_the_request(tmp_path, monkeypatch):
    """재심이 다시 고칠 것을 고르면 통합 요청은 나가지 않고 배치가 되감긴다.
    게이트를 재심 대기로 읽은 것이 방어선을 지운 것이 아님을 이 한 줄이
    고정한다: 요청은 재심의 판정 뒤에만 있다."""
    path, _ = _drive(tmp_path, monkeypatch, "changes")
    assert "peer-review" in path, path
    assert "integration-request" not in path, path
    assert path[-1] == "END:rework", path


# --------------------------------------------------------------------------- #
# 마커 표기 — 보드에 쓰는 마커의 꼴
# --------------------------------------------------------------------------- #
def _walk(o):
    if isinstance(o, dict):
        for key, value in o.items():
            if key == "prompt" and isinstance(value, str):
                yield value
            else:
                yield from _walk(value)
    elif isinstance(o, list):
        for item in o:
            yield from _walk(item)


def _words(text: str) -> str:
    return " ".join(text.split())


def test_the_leader_canon_names_the_declines_marker_form():
    """워커의 판독이 tip으로 두 출처를 가르는 이상, 상위가 남기는 거절의
    꼴도 리더 쪽 정본에 있어야 한다. 없으면 리더는 tip을 붙일 수도, 붙이지
    말아야 한다는 것을 알 수도 없다 — 이 이슈 이전에 그 파일에는
    ``CHANGES REQUESTED``가 0건이었다(claunch-eyz0s.2.2 실측)."""
    leader = V2.parent / "improv-leader-v2.yaml"
    text = _words(leader.read_text(encoding="utf-8"))
    assert "`CHANGES REQUESTED: <무엇을>`" in text, text[:400]


def test_the_shared_marker_list_shows_the_tip_form():
    """공통 조각이 tip 없는 형태를 정본으로 보여 주면, 그 조각을 읽는 리뷰어는
    tip 없는 마커를 쓴다 — 새 확인 4는 그것을 escalate한다. 표기를 의무화한
    변경이 공통 규칙에서도 서야 재작업 회차의 원래 결함이 그 경로로 남지
    않는다(s597-rev·s1304·s1389-rev 지적)."""
    common = V2.parent / "improv-common.yaml"
    doc = yaml.safe_load(common.read_text(encoding="utf-8"))
    block = _words(doc["fragments"]["beads-common"])
    assert "`CHANGES REQUESTED @ <hash>: <무엇을>`" in block


@pytest.mark.parametrize("where", ["peer-review", "reviewer-ensure"])
def test_the_rereview_is_told_to_write_the_tip(where):
    """리뷰어가 그 표기를 실제로 쓰도록 시키는 자리는 둘이다 — 질문(peer-review)과
    스폰된 리뷰어의 과제(reviewer-ensure). 한쪽만 고치면 나머지 경로가 tip 없는
    마커를 남긴다."""
    doc = yaml.safe_load(V2.read_text(encoding="utf-8"))
    text = " ".join(str(v) for v in _walk(doc["nodes"][where]))
    # claunch-72cmk: reviewer-ensure's text is a fragment of the shared
    # review-request-common library (the review button runs the same text)
    lib = yaml.safe_load((V2.parent / "review-request-common.yaml").read_text(encoding="utf-8"))
    text = _words(re.sub(r"\$\{frag:([\w-]+)\}",
                         lambda m: str(lib["fragments"].get(m.group(1), m.group(0))), text))
    assert "CHANGES REQUESTED @ <tip>: <무엇을>" in text, text[:400]
