"""리더가 로컬 착지를 거절하면 같은 회차에 PR 로 재발행한다 (claunch-wh20u).

문제: 리더의 착지 큐는 PR 만 받는데(claunch-smv44) `landing-medium` 이
pr-preflight 불가로 로컬 착지를 골라 두면, 그 회차는 리더의 거절에서 막다른
길이 됐다 — 고칠 코드가 없어도 PR 이 없어서 실릴 수 없고, 워크플로에는 로컬
매체를 PR 로 바꾸는 경로가 없었다(관측: claunch-gq5nk 회차 8, 2026-12-01).

사용자 결정(2026-12-01, plan 갈래 b): 리더 거절 뒤 **같은 회차**에서 같은
tip 을 PR 로 재발행하고 착지 요청을 다시 낸다. 이 파일은 정의가 그 전이를
지키는지 고정한다.

* 로컬 매체 + 첫 거절 → pr-open(push·PR) · REISSUED 기록 · 같은 tip 으로
  LANDING REQUEST 재요청(`continue: request-cycle`).
* 재발행은 **회차당 1회**다 — 기록의 `reissued` 가 서면 두 번째 거절은
  재발행하지 않고 기존 `landing-decline` 정산·예산으로 간다(무한 대기 없음).
* PR 을 만들 수 없으면(gihub 인증 없음, push 거절) 회차를 `blocked` 로
  마감한다 — 착지 기록은 건드리지 않고, 같은 실패로 되풀이하지 않는다.
* **medium=pr 회차는 완전히 불활성**이다: 오늘의 정상 경로(push+PR 회차)가
  이 전이를 지나지 않고, 거절은 지금처럼 landing-decline 으로 간다. 모든 워커
  회차가 이 자리를 지나므로 여기서의 회귀는 전 워커를 멈춘다.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict, List

import yaml

import claude_launcher
from claude_launcher.cflow2 import frontend, runtime

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"


def _doc() -> Dict[str, Any]:
    # safe_load, not the frontend loader: what this drive dumps back must be
    # plain data (test_worker_v2_request_cycle reads the same file this way)
    return yaml.safe_load(V2.read_text(encoding="utf-8"))


def _find(tree: Any, key: str, value: Any) -> Any:
    if isinstance(tree, dict):
        if tree.get(key) == value:
            return tree
        for item in tree.values():
            found = _find(item, key, value)
            if found is not None:
                return found
    elif isinstance(tree, list):
        for item in tree:
            found = _find(item, key, value)
            if found is not None:
                return found
    return None


def _keyed(tree: Any) -> Any:
    """PyYAML reads a bare ``on:`` key as ``True``; give it its name back."""
    if isinstance(tree, dict):
        return {("on" if k is True else k): _keyed(v) for k, v in tree.items()}
    if isinstance(tree, list):
        return [_keyed(v) for v in tree]
    return tree


def _stub(name: str, returns: Dict[str, Any], effects: List[str] | None = None) -> Dict[str, Any]:
    return {"title": name, "prompt": name, "done_when": name,
            "returns": returns, "effects": list(effects or [])}


PR_OK = {"url": "https://example.invalid/pr/9", "number": 9, "branch": "b1",
         "base": "master", "tip": "c1", "issues": ["claunch-x"], "title": "t"}
PR_MARK = {"url": PR_OK["url"], "number": PR_OK["number"], "branch": PR_OK["branch"],
           "base": PR_OK["base"], "tip": PR_OK["tip"]}

LANDING_LOCAL = {"medium": "local", "reason": "pr-preflight: blockers=[gh auth]",
                 "remote": "origin", "repo": "example.invalid/repo", "base": "master",
                 "at": "2026-12-01T00:00:00+00:00", "worktree": "/w"}


def _chart(tmp_path, landing: Dict[str, Any]):
    doc = _doc()
    land = doc["procedures"]["land"]
    # the real declined catch: the transition lives there and nowhere else
    attempt = _find(land["body"], "id", "landing-attempt")
    assert attempt is not None, "land lost landing-attempt"
    declined = attempt["catch"]["declined"]
    reissue_route = _find(declined, "id", "decline-reissue-route")
    assert reissue_route is not None, "the declined catch lost decline-reissue-route"
    flow = {
        "cflow": 2, "name": "landing-reissue-drive",
        # the real chart's declaration (improv-worker-v2.yaml): the same type,
        # choices and default, so the drive reads the path the chart reads
        "inputs": {"relation": {"type": "enum",
                                "choices": ["stacked", "independent"],
                                "default": "stacked"}},
        "returns": land["returns"],
        "data": {"landing": dict(landing),
                 "commit": {"tip": "c1"},
                 "claim": {"issue": "claunch-x"}},
        "procedures": {
            # the real record rewrite; the stub decline is another module's
            "landing-reissue-record": _keyed(doc["procedures"]["landing-reissue-record"]),
            "landing-decline": {
                "returns": {"rework": {"reason": "str?"}, "held": {"reason": "str?"}},
                "body": ["decline-settle",
                         {"return": "rework", "value": {"reason": "declined"}}],
            },
            "land": {
                "returns": land["returns"],
                # no relation param: the real land declares mode and allow only,
                # so a $params.relation read inside it is None. The caller side
                # of that fact is what the unmakeable-PR test pins.
                "params": {"mode": {"type": "str", "default": ""},
                           "allow": {"type": "list", "default": []}},
                # every pass of the loop gets the leader's decline again; the
                # second pass must not re-issue
                "body": [{"id": "request-cycle",
                          "loop": {"while": "true", "max": 6,
                                   "do": [{"id": "landing-attempt",
                                           "try": {"raise": "declined"},
                                           "catch": {"declined": copy.deepcopy(_keyed(declined))}}]}}],
            },
        },
        "nodes": {
            "pr-open": _stub("pr-open", {"ok": {"url": "str", "number": "int",
                                                "branch": "str", "base": "str",
                                                "tip": "str", "issues": "list",
                                                "title": "str?"},
                                         "failed": {"reason": "str"}}),
            "landing-reissue-mark": _keyed(doc["nodes"]["landing-reissue-mark"]),
            "decline-settle": _stub("decline-settle", {"ok": {}}),
        },
        "body": [{"id": "land-call", "call": "land", "bind": "land_out"}],
    }
    return frontend.compile_text(yaml.safe_dump(flow, allow_unicode=True, sort_keys=False),
                                 resolve_include=lambda name: None)


def _drive(tmp_path, monkeypatch, landing: Dict[str, Any],
           script: Dict[str, List[Any]]):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    kw = {"cwd": str(tmp_path), "scope": "m", "now": 1.0}
    # the run's start inputs are what the real chart's land reads through
    # ``$data.inputs.relation`` -- give it a distinguishable value. Only the
    # start takes inputs; report takes the run coordinates.
    st = runtime.start(_chart(tmp_path, landing), caps={},
                       inputs={"relation": "stacked"}, **kw)
    answers = {k: list(v) for k, v in script.items()}
    path: List[str] = []
    for _ in range(40):
        choices = {c["label"]: c for c in st.get("choices", [])}
        assert not choices, f"the drive opened a choice: {sorted(choices)}"
        if not st.get("tasks"):
            break
        task = st["tasks"][0]
        label = task["label"].rsplit("/", 1)[-1]
        path.append(label)
        assert answers.get(label), f"{label} reached with no answer scripted: {path}"
        answer = answers[label].pop(0)
        # a tuple names the outcome (pr-open's ``failed``); a bare value is ok
        outcome, value = answer if isinstance(answer, tuple) else ("ok", answer)
        st = runtime.report(task["instance"], outcome, value, **kw)
    run = runtime.Run.load(runtime.RunStore(str(tmp_path), "m"), None)
    return path, run.state


def test_a_local_round_re_issues_the_same_tip_as_a_pr_once(tmp_path, monkeypatch):
    """첫 거절은 PR 로 재발행하고 요청을 다시 내며, 두 번째 거절은 재발행하지
    않는다 — 기록의 reissued 가 회차당 1회를 지킨다."""
    path, state = _drive(tmp_path, monkeypatch, LANDING_LOCAL,
                         {"pr-open": [PR_OK],
                          "landing-reissue-mark": [PR_MARK],
                          "decline-settle": [{}]})
    assert path == ["pr-open", "landing-reissue-mark", "decline-settle"], path
    assert state["data"]["landing"]["medium"] == "pr"
    assert state["data"]["landing"]["pr_number"] == 9
    assert state["data"]["landing"]["pr_url"] == PR_OK["url"]
    assert state["data"]["landing"]["tip"] == "c1"
    assert state["data"]["landing"]["reissued"] is True
    assert state["status"] != "running"
    assert state["outcome"] == "rework"


def test_a_pr_round_never_enters_the_transition(tmp_path, monkeypatch):
    """medium=pr 회차의 거절은 지금 그대로다 — 재발행 노드를 지나지 않는다."""
    path, state = _drive(tmp_path, monkeypatch,
                         dict(LANDING_LOCAL, medium="pr", pr_url="u", pr_number=1),
                         {"decline-settle": [{}]})
    assert path == ["decline-settle"], path
    assert state["outcome"] == "rework"


def test_a_second_decline_after_a_reissue_settles_normally(tmp_path, monkeypatch):
    """재발행이 이미 섰으면(reissued=true) 거절은 재발행 없이 정산으로 간다 —
    같은 전이가 회차 안에서 반복되지 않는다."""
    path, state = _drive(tmp_path, monkeypatch,
                         dict(LANDING_LOCAL, medium="pr", reissued=True,
                              pr_url=PR_OK["url"], pr_number=PR_OK["number"]),
                         {"decline-settle": [{}]})
    assert path == ["decline-settle"], path
    assert state["outcome"] == "rework"


def test_an_unmakeable_pr_blocks_the_round_without_touching_the_record(tmp_path, monkeypatch):
    """PR 을 만들 수 없으면(gh 인증 없음, push 거절) 재발행하지 않고 blocked 로
    마감한다. 착지 기록은 로컬 그대로이고 이슈는 in_review 그대로다 — 거절을
    정산하지 않았으므로 landing-decline 도 부르지 않는다."""
    path, state = _drive(tmp_path, monkeypatch, LANDING_LOCAL,
                         {"pr-open": [("failed", {"reason": "gh auth status: not logged in"})],
                          "decline-settle": [{}]})
    assert path == ["pr-open"], path
    assert state["outcome"] == "blocked"
    # the blocked value carries the run's relation. ``$params.relation`` inside
    # the real land reads nothing (its params are mode and allow), so this
    # assertion is what keeps that regression red -- the drive passes
    # ``inputs.relation == "stacked"`` through the real chart's declaration.
    assert state["value"]["relation"] == "stacked", state["value"]
    assert state["data"]["landing"]["medium"] == "local"
    assert "reissued" not in state["data"]["landing"]


def test_publish_keeps_the_reissue_mark_when_it_rewrites_the_record():
    """publish 도 착지 기록을 통째로 다시 쓴다. 그 재작성에서 표시가 사라지면
    remeasure 가 submit 을 다시 연 회차가 같은 거절에서 두 번 재발행한다 —
    그래서 pr-publish 의 ok 스키마와 값이 `reissued` 를 실어 나른다."""
    publish = _doc()["procedures"]["pr-publish"]
    assert "reissued" in publish["returns"]["ok"]
    attempt = publish["body"]["with"]["attempt"]
    ret = [s for s in attempt if isinstance(s, dict) and s.get("return") == "ok"][0]
    assert ret["value"]["reissued"] == "$params.landing.reissued"


def test_the_mark_reports_the_pr_it_recorded():
    """landing-reissue-mark 는 pr-open 값(url·number·branch·base·tip)을 그대로
    보고한다 — 착지 기록이 그 값으로 다시 쓰인다."""
    node = _doc()["nodes"]["landing-reissue-mark"]
    assert set(node["returns"]["ok"]) == {"url", "number", "branch", "base", "tip"}
    assert "REISSUED:" in node["prompt"]
    assert "landing-decline" in node["prompt"]  # 정산은 이 스텝의 일이 아니라고 적는다
