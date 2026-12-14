"""The wrapup quotes the ``round-report`` skill instead of carrying the report
spec inline (claunch-mxxm).

The wrapup instructions are re-emitted from the front at 1200 characters, and the inline spec was the reason
most of the step never reached the reminder. So the canonical text lives in
``report_spec.SKILL_MD`` and the yaml carries only the quote — these tests pin
both sides of that arrangement, the way the layer-composition tests pin the
project layer against the package bytes.
"""

from pathlib import Path

import yaml as pyyaml

from claude_launcher import report_spec
from claude_launcher.cflow import state as state_mod


def _worker_path() -> Path:
    return Path(dict(state_mod.bundled_workflows())["improv-worker"])


def _worker_yaml() -> str:
    return _worker_path().read_text(encoding="utf-8")


def test_the_spec_itself_left_the_yaml():
    # phrases only the full spec carried must not linger as a half-copy
    text = _worker_yaml()
    for orphan in ["자기 칭찬이 아니라", "파일 이름이 곧 색인이다", "단독 파일로 쓴다"]:
        assert orphan not in text


def test_the_skill_canonically_holds_what_the_yaml_names():
    # (다) the quote must resolve to a canonical that really carries the spec
    body = report_spec.SKILL_MD
    assert "round-report" in body.split("\n", 1)[0] or "name: round-report" in body
    for load_bearing in [
        "원래 문제",
        "완료 기준 표",
        "독자가 할 일",
        "data-claunch-landing",
        "산출물 자체",
        "claunch report path",
        "claunch report ls",
    ]:
        assert load_bearing in body, load_bearing


def test_write_skill(tmp_path):
    path = report_spec.write_skill(tmp_path)
    assert path == tmp_path / "round-report" / "SKILL.md"
    assert path.read_text(encoding="utf-8") == report_spec.SKILL_MD


def test_install_registers_the_skill():
    from claude_launcher import install

    src = Path(install.__file__).read_text(encoding="utf-8")
    assert "report_spec.write_skill" in src


def test_the_install_check_knows_this_skill(tmp_path):
    """The check that reports a missing skill must list this one (claunch-r0z6w.1).

    A grep of ``install.py`` says the installer mentions the skill; it does not
    say the check that a session runs when a skill will not open would name it.
    The name comes from the writer here, so the two cannot drift: rename the
    directory in ``report_spec`` and this fails rather than the check going
    quietly blind.
    """
    from claude_launcher import install

    name = report_spec.write_skill(tmp_path).parent.name
    assert name in install.skill_names()
    # The directory only has this one skill, so every other name is a gap and
    # this one is not: the check reads what is there, not what was intended.
    assert name not in install.skill_gaps(tmp_path)
    assert set(install.skill_gaps(tmp_path)) == set(install.skill_names()) - {name}

    # ...and it names this skill once its directory is gone, which is the
    # state the profile in claunch-r0z6w.1 was in.
    (tmp_path / name / "SKILL.md").unlink()
    assert name in install.skill_gaps(tmp_path)


def test_skill_frontmatter_is_valid():
    front = report_spec.SKILL_MD.split("---\n")[1]
    meta = pyyaml.safe_load(front)
    assert meta["name"] == "round-report"
    assert "스킬" in meta["description"] or "skill" in meta["description"].lower()


def test_the_skill_limits_the_product_to_what_is_already_recorded():
    # claunch-igkbo.2: "a command's output" read as licence to re-run the
    # harnesses; the product section quotes recorded bytes, it does not remake them
    body = " ".join(report_spec.SKILL_MD.split())
    assert "a command's output" not in body
    assert "이미 기록된 출력" in body
    assert "다시 만들지 말고 커밋이나 기록에서 잘라 싣는다" in body
    # the code-only allowance stays: the section is not mandatory
    assert "코드뿐인 회차는 이 절을 쓰지 않는다" in body


def test_the_skill_keeps_verification_out_of_the_report():
    body = " ".join(report_spec.SKILL_MD.split())
    assert "산출물과 검증은 다른 절이다" in body
    assert "테스트·스윕을 다시 돌리지 않고" in body
    assert "원인을 조사하지 않는다" in body
    assert "기록에 없으면 없다고 적는다" in body


# -- claunch-1uvx5.6: the reader, the verdict, the budget, the rules ---------


def _flat() -> str:
    return " ".join(report_spec.SKILL_MD.split())


def test_the_skill_names_its_reader_and_puts_the_verdict_on_top():
    body = _flat()
    assert "이 일을 지시한 사람이다" in body and "2분" in body
    # the verdict block comes before everything else the page carries
    top = body.index("## 맨 위: 판정")
    assert top < body.index("## 분량과 구성") < body.index("## 쓸 자리")
    for verdict in ("달성 / 미달 / 미확인", "해결됨 / 일부 해결 / 미해결 / 미확인", "「없음」"):
        assert verdict in body, verdict
    # the work list that used to open every page is gone
    assert "한 것과 나온 것" not in body


def test_the_skill_sets_a_length_budget_and_omits_empty_sections():
    body = _flat()
    assert "한 화면" in body and "<details>" in body
    assert "쓸 내용이 없는 절은 만들지 않는다" in body


def test_the_skill_carries_the_repository_writing_rules():
    body = _flat()
    for rule in ("표준 용어", "비유를 쓰지 않는다", "중립 명사", "대조 구문",
                 "「원인 미상」이라고만 쓰고", "구어체", "의인화하지 않는다"):
        assert rule in body, rule


def test_the_skill_shows_bad_and_rewritten_sentences_and_a_check():
    body = report_spec.SKILL_MD
    assert body.count("- 나쁨:") >= 3 and body.count("고침:") == body.count("- 나쁨:")
    assert "## 제출 전 점검" in body and "맨 위 다섯 줄" in body


def test_the_skill_is_shorter_than_before_the_rewrite():
    # 4,963 characters before claunch-1uvx5.6; a long prompt was part of the
    # problem the rewrite answered
    assert len(report_spec.SKILL_MD) < 4963
