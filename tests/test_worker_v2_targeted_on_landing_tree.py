"""A branch behind its target is measured on the landing tree (claunch-ary2g.2).

The worker's targeted test runs before the commit, and the preview ref the
landing gate reads needs the commit. Measuring the branch alone and then the
preview ran the same selection twice (322 rounds, 190 did). ``targeted-test``
now measures a behind branch with ``preview_land.py --worktree`` and
``merge_ready`` accepts that receipt as the preview (tests/test_merge_ready.py,
tests/test_preview_land.py pin the tools). These tests pin the prompt that
tells the worker to do it, and the two wording fixes of claunch-gote6.
"""

from __future__ import annotations

from pathlib import Path

import yaml

import claude_launcher

V2 = Path(claude_launcher.__file__).parent / "workflows" / "v2" / "improv-worker-v2.yaml"


def _tasks():
    return yaml.safe_load(V2.read_text(encoding="utf-8"))["nodes"]


def test_targeted_test_measures_a_behind_branch_on_the_landing_tree():
    prompt = _tasks()["targeted-test"]["prompt"]
    assert "git rev-list --count HEAD..<대상>" in prompt
    assert "tools/preview_land.py --worktree --base <대상>" in prompt
    assert "landing tree: <해시>" in prompt
    # the conflict falls back to the branch's own tree and says so
    assert "exit 3(충돌)" in prompt
    # narrowed or deselected runs are not the preview
    assert "--deselect" in prompt and "--only" in prompt
    # the hit leaves the preview ref the leader's advance check reads
    assert "`refs/claunch/preview/<브랜치>`" in prompt
    assert "`--allow-target-advance`" in prompt


def test_integration_validation_says_when_it_does_not_stand():
    prompt = _tasks()["integration-validation"]["prompt"]
    assert "claunch-ary2g.2" in prompt and "이 스텝은 서지 않는다" in prompt


def test_integration_request_no_longer_expects_no_lag_after_a_remeasure():
    prompt = _tasks()["integration-request"]["prompt"]
    assert "뒤처짐은 없어야 정상이다" not in prompt
    assert "뒤처짐이 남는 것이 정상" in prompt


def test_merge_approval_gate_comment_names_the_remeasure_reentry():
    text = V2.read_text(encoding="utf-8")
    assert "승인한 트리가 요청되는" not in text
    assert "request-cycle로 재진입해 이 게이트를 다시 지나지" in text
