"""claunch-32drk: a stalled v2 run's first reminder folds the choices that
share a label and a body, instead of typing each option's prompt in full.

The shape it has to fold is the coordinator's: one ``issue-action`` per job,
all sharing label and body, differing only in the first line's issue id.
"""
from __future__ import annotations

from claude_launcher.daemon import cflow_clock


def _choice(label: str, prompt: str, instance: str, **extra) -> dict:
    return {"instance": instance, "node": label, "label": label, "prompt": prompt,
            "chooser": "agent", "choosers": ["agent"], **extra}


def _payload(choices: list) -> dict:
    return {"scope": "s", "workflow": "w", "run": "r", "status": "running",
            "tasks": [], "choices": choices}


def _choice_rows(block: str) -> list:
    return [line for line in block.splitlines() if line.startswith("choice ")]


def test_same_label_and_prompt_is_one_body_with_every_instance():
    """Three choices with the same prompt: the body is printed once and each
    instance is listed, so the driver can still pick any one of them."""
    prompt = "다음 일감을 처리한다.\n보드를 읽고 결과를 보드에 적는다."
    block = cflow_clock.v2_reminder_block(_payload([
        _choice("issue-action", prompt, "issue-action@1"),
        _choice("issue-action", prompt, "issue-action@2"),
        _choice("issue-action", prompt, "issue-action@3"),
    ]), 600)

    assert block.count("보드를 읽고 결과를 보드에 적는다.") == 1
    assert len(_choice_rows(block)) == 1
    assert "issue-action@1" in block
    assert "issue-action@2" in block
    assert "issue-action@3" in block


def test_first_line_alone_differs_folds_and_names_each_choice():
    """The coordinator's shape: same label and body, the first line carrying
    the issue id. The body is printed once; each row names its own id."""
    head = "claunch / {issue}의 다음 행동을 현재 보드와 수신으로 고른다."
    body = "사건이 없으면 선택하지 않고 입력을 기다린다."
    block = cflow_clock.v2_reminder_block(_payload([
        _choice("issue-action", head.format(issue="claunch-aaaa1") + "\n" + body,
                "issue-action@7"),
        _choice("issue-action", head.format(issue="claunch-bbbb2") + "\n" + body,
                "issue-action@8"),
        _choice("issue-action", head.format(issue="claunch-cccc3") + "\n" + body,
                "issue-action@9"),
    ]), 600)

    assert block.count(body) == 1
    assert len(_choice_rows(block)) == 1
    # The identifier is the first line's differing token, with only the
    # shared suffix (the particle) trimmed: 'claunch-aaaa1의' -> 'claunch-aaaa1'.
    assert "claunch-aaaa1" in block
    assert "claunch-bbbb2" in block
    assert "claunch-cccc3" in block
    assert "issue-action@7" in block and "issue-action@8" in block and "issue-action@9" in block
    # A: the differing first line is not printed (flow_status still has it).
    assert "현재 보드와 수신으로 고른다" not in block


def test_other_labels_and_prompts_still_print_in_full():
    """Choices that do not share a body stay as they were: one line each,
    prompt in full, so nothing is folded across different questions."""
    first = "접수 종료를 결정한다.\n진행 중인 일감을 정산한다."
    second = "이 일감을 보류할지 묻는다.\n미완료 범위를 보드에 남긴다."
    block = cflow_clock.v2_reminder_block(_payload([
        _choice("stop-intake", first, "stop-intake@3"),
        _choice("defer", second, "defer@4"),
    ]), 600)

    assert f"choice stop-intake: {first}" in block
    assert f"choice defer: {second}" in block


def test_a_folded_group_and_a_single_choice_share_the_block():
    """A fold does not swallow its neighbours: the group folds and the lone
    choice is printed as before, in the order the choices appear."""
    prompt = "다음 일감을 처리한다.\n보드를 읽는다."
    block = cflow_clock.v2_reminder_block(_payload([
        _choice("issue-action", prompt, "issue-action@1"),
        _choice("issue-action", prompt, "issue-action@2"),
        _choice("defer", "보류할지 묻는다.\n미완료 범위를 남긴다.", "defer@5"),
    ]), 600)

    assert block.count("보드를 읽는다.") == 1
    assert "choice defer: 보류할지 묻는다.\n미완료 범위를 남긴다." in block
    assert "issue-action@1" in block and "issue-action@2" in block


def test_first_lines_differing_in_two_columns_are_not_folded():
    """One identifier cannot stand for two differences: when the first lines
    differ in the issue id *and* the action, folding would drop the words
    that tell the choices apart, so each keeps its full prompt (review of
    claunch-32drk)."""
    body = "공통 본문이다."
    approve = "claunch-aaaa1: 이 일감을 승인한다.\n" + body
    reject = "claunch-bbbb2: 이 일감을 거절한다.\n" + body
    block = cflow_clock.v2_reminder_block(_payload([
        _choice("issue-action", approve, "issue-action@1"),
        _choice("issue-action", reject, "issue-action@2"),
    ]), 600)

    assert f"choice issue-action: {approve}" in block
    assert f"choice issue-action: {reject}" in block
    assert "승인한다." in block and "거절한다." in block
    assert "  · " not in block


def test_first_lines_with_different_token_counts_are_not_folded():
    """A differing token count is difference the identifier column cannot
    hold -- the extra words would vanish, so the group stays in full."""
    body = "공통 본문이다."
    short = "claunch-aaaa1: 이 일감을 승인한다.\n" + body
    long = "claunch-bbbb2: 이 일감을 승인한다. 다만 예산을 넘는다.\n" + body
    block = cflow_clock.v2_reminder_block(_payload([
        _choice("issue-action", short, "issue-action@1"),
        _choice("issue-action", long, "issue-action@2"),
    ]), 600)

    assert f"choice issue-action: {short}" in block
    assert f"choice issue-action: {long}" in block
    assert "다만 예산을 넘는다." in block


def test_a_one_line_prompt_is_never_folded():
    """Without a second line there is no body to fold: listing it once would
    hide the only text the choice has."""
    block = cflow_clock.v2_reminder_block(_payload([
        _choice("issue-action", "고른다.", "issue-action@1"),
        _choice("issue-action", "고른다.", "issue-action@2"),
        _choice("issue-action", "고른다.", "issue-action@3"),
    ]), 600)

    assert len(_choice_rows(block)) == 3
    assert block.count("고른다.") == 3


def test_a_group_of_one_is_not_folded():
    """A single member keeps today's line exactly — folding it would add an
    instance row under the same body and only make the block longer."""
    prompt = "다음 일감을 처리한다.\n보드를 읽는다."
    block = cflow_clock.v2_reminder_block(_payload([
        _choice("issue-action", prompt, "issue-action@1"),
    ]), 600)

    assert f"choice issue-action: {prompt}" in block
    assert "  · " not in block


def test_held_and_quiet_choices_stay_out_of_the_fold():
    """Only the choices the driver is waited on are folded — a choice held for
    a window is not something this reminder asks the driver to take."""
    prompt = "다음 일감을 처리한다.\n보드를 읽는다."
    block = cflow_clock.v2_reminder_block(_payload([
        _choice("issue-action", prompt, "issue-action@1"),
        _choice("issue-action", prompt, "issue-action@2"),
        _choice("issue-action", prompt, "issue-action@3", held=True),
        _choice("issue-action", prompt, "issue-action@4", quiet=True),
    ]), 600)

    assert "issue-action@1" in block and "issue-action@2" in block
    assert "issue-action@3" not in block
    assert "issue-action@4" not in block


def test_the_short_form_is_unchanged():
    """The repeat form names the position and quotes no prompt — it never had
    choice rows, and the fold must not add any."""
    prompt = "다음 일감을 처리한다.\n보드를 읽는다."
    block = cflow_clock.v2_reminder_block(_payload([
        _choice("issue-action", prompt, "issue-action@1"),
        _choice("issue-action", prompt, "issue-action@2"),
    ]), 600, stalled_for=1200)

    assert not _choice_rows(block)
    assert "보드를 읽는다." not in block
    assert "flow_nudge" in block
