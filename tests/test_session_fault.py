"""Session faults: harness messages that stop a session for account reasons.

The catalogue is data (``session_faults.yaml``); every ``sample`` in it is
matched here against its declared kind, so a pattern that drifts away from
the message it was collected from fails the suite instead of silently
missing live faults. The detector is read from the bottom of the rendered
screen, skips diff and tool-call rows, and keeps a fault until its window
(or the reset time the message names) runs out -- or until a changed screen
no longer shows the message, which closes the run early (claunch-4ghrr).
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher.daemon import actors, api, fault_pause, session_fault
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.harness import SessionDef
from claude_launcher.daemon.manager import SessionManager
from claude_launcher.daemon.session import DeadSession, Session

BEARER = {"Authorization": "Bearer sekrit"}

WEEKLY = "You've hit your weekly limit · resets Oct 26, 9am (Asia/Seoul)"
LOGIN = "●Please run /login · API Error: 401 Invalid bearer token"
KIMI_429 = (
    "API Error: Request rejected (429) · You've reached your weekly (7-day) "
    "usage limit. Your quota will reset when the current 7-day window ends."
)
FIREWORKS_412 = (
    "API Error: 412 Account yusanghyun-uuplax3zp is suspended, possibly due "
    "to reaching the monthly spending limit or failure to pay past invoices. "
    "Please go to https://fireworks.ai/account/billing for more information."
)

# The two screens `awaiting_input` was collected from (2026-10-25): a
# permission-mode prompt and an announcement. Both stop the session on a
# keystroke and end on the same footer.
AWAITING_CONFIRM = "  Enter to confirm · Esc to cancel"
AWAITING_CONTINUE = "  Enter to continue · Esc to cancel"
AWAITING_PROMPT = (
    "  Teach auto mode about your environment?",
    "  ❯ 1. Yes",
    "    2. Not now",
    "    3. Don't show again",
    "",
    AWAITING_CONFIRM,
)
AWAITING_NOTICE = (
    "  We're changing auto mode to no longer charge for classifier requests"
    " in Claude Code.",
    "",
    AWAITING_CONTINUE,
)

# The tool-approval prompt (claunch-xzaza.1), collected 2026-12-08 from four
# sessions whose terminals were parked on one: s36 (a Bash command) and s10
# (a file edit). It is the same kind of stop as the modal above and draws a
# different footer -- "Esc to cancel · Tab to amend" -- which neither modal
# pattern matches, so this screen read as nothing at all until the two
# patterns below were added. The option labels carry the `❯` cursor row and
# the `(shift+tab)` hint, so the screen is copied as the terminal drew it.
AWAITING_APPROVAL_BASH = (
    "  Bash command",
    "  echo $CLAUNCH_SESSION; claunch mesh members claunch",
    "  Check session, mesh membership, stance, history",
    "",
    "  Do you want to proceed?",
    "  ❯ 1. Yes",
    "    2. Yes, and switch to auto mode · auto mode handles these prompts for you",
    "    3. No",
    "",
    "  Esc to cancel · Tab to amend",
)
AWAITING_APPROVAL_EDIT = (
    "  Do you want to make this edit to notebook.ts?",
    "  ❯ 1. Yes",
    "    2. Yes, and switch to accept edits (auto-approve file edits and common"
    " file commands) for this session (shift+tab)",
    "    3. No",
    "",
    "  Esc to cancel · Tab to amend",
)


class _Screen:
    """The slice of ScreenState the detector reads."""

    def __init__(self, *rows: str) -> None:
        self.rows = list(rows)

    def tail_lines(self, count: int):
        return self.rows[-max(1, int(count)):]


def _detector(harness="claude", catalog=None):
    now = {"t": 1_000_000.0}
    det = session_fault.Detector(
        harness, catalog=catalog, clock=lambda: now["t"]
    )
    return det, now


def scan(det, screen, now=None):
    """Drive :meth:`Detector.scan` from a sync test.

    The scan is async because the catalogue match runs on a worker thread
    (claunch-0ephi.20); a test has no loop of its own, so it brings one.
    """
    return asyncio.run(det.scan(screen, now=now))


# ------------------------------------------------------------------ catalogue

def test_the_packaged_catalogue_loads_and_its_samples_match():
    catalog = session_fault.default()
    checked = 0
    for harness, patterns in catalog.harnesses.items():
        for pattern in patterns:
            if not pattern.sample:
                continue
            found = catalog.match(harness, pattern.sample)
            assert found is not None, f"{harness}: sample does not match: {pattern.sample}"
            assert found[0].name == pattern.kind, (
                f"{harness}: {pattern.source!r} matched {found[0].name}, "
                f"declared {pattern.kind}"
            )
            checked += 1
    for pattern in catalog.common:
        if not pattern.sample:
            continue
        found = catalog.match("claude", pattern.sample)
        assert found is not None and found[0].name == pattern.kind
        checked += 1
    # The catalogue is the project's collected evidence; an empty one would
    # make every other test here pass for the wrong reason.
    assert checked >= 6


def test_the_weekly_limit_message_is_a_usage_limit():
    catalog = session_fault.default()
    found = catalog.match("claude", WEEKLY)
    assert found and found[0].name == "usage_limit"


def test_a_provider_quota_sentence_wins_over_the_generic_429():
    """The Kimi 429 also contains "Request rejected (429)"; the quota
    sentence is the more specific reading and must be chosen."""
    found = session_fault.default().match("claude", KIMI_429)
    assert found and found[0].name == "usage_limit"


def test_a_bare_429_is_a_rate_limit():
    found = session_fault.default().match("claude", "API Error: Request rejected (429)")
    assert found and found[0].name == "rate_limit"


def test_common_patterns_apply_to_a_harness_with_no_list_of_its_own():
    found = session_fault.default().match("codex", '"code":"UNAUTHORIZED"')
    assert found and found[0].name == "auth"


def test_a_suspended_account_is_its_own_fault():
    found = session_fault.default().match("claude", FIREWORKS_412)
    assert found and found[0].name == "account_suspended"


@pytest.mark.parametrize("rows", [AWAITING_PROMPT, AWAITING_NOTICE],
                         ids=["confirm", "continue"])
def test_an_observed_prompt_screen_reads_as_awaiting_input(rows):
    """The session cannot move until somebody presses a key on its terminal;
    nothing about the account or the service is wrong (claunch-pczoc.3)."""
    det, now = _detector("claude")
    scan(det, _Screen(*rows), now=now["t"])
    view = det.view(now=now["t"])
    assert view["kind"] == "awaiting_input", view["message"]
    assert view["label"] == "waiting for input"
    assert view["resolved_by"] == "input"


@pytest.mark.parametrize("rows", [AWAITING_APPROVAL_BASH, AWAITING_APPROVAL_EDIT],
                         ids=["approve-bash", "approve-edit"])
def test_an_observed_tool_approval_reads_as_awaiting_input(rows):
    """The tool-approval prompt is the same stop as the modal above and draws
    a footer neither modal pattern matches (claunch-xzaza.1). The tool request
    it is asking about is in flight while it waits, so without this reading
    the session is drawn as a provider wait or as idle -- both wrong: nothing
    but its person's keystroke moves it."""
    det, now = _detector("claude")
    scan(det, _Screen(*rows), now=now["t"])
    view = det.view(now=now["t"])
    assert view["kind"] == "awaiting_input", view["message"]
    assert view["resolved_by"] == "input"
    # The message kept for the tooltip is the row the match started on, and
    # the footer is the lowest of the two patterns, so it is the footer --
    # the same rule every other entry follows. The question line above it is
    # what supplies the context when the footer's halves are split apart.
    assert "esc to cancel" in view["message"].lower()


def test_the_approval_question_is_read_once_its_options_are_drawn():
    """A screen caught mid-paint can show the question before the footer is
    drawn; the question pattern carries that window.

    It ends on the THIRD option row, which is the deliberate cost of the
    three-row anchor (see the catalogue comment): a screen caught before all
    three are drawn is not read. A prompt stays up until it is answered, so
    the next scan reads it. What this test pins is the window the second
    pattern exists for -- question drawn first, footer not yet painted."""
    det, now = _detector("claude")
    scan(det, _Screen(AWAITING_APPROVAL_EDIT[0], AWAITING_APPROVAL_EDIT[1],
                      AWAITING_APPROVAL_EDIT[2], AWAITING_APPROVAL_EDIT[3]),
         now=now["t"])
    view = det.view(now=now["t"])
    assert view["kind"] == "awaiting_input", view
    assert "make this edit" in view["message"].lower()


@pytest.mark.parametrize("rows", [
    # The whole prompt as drawn.
    AWAITING_APPROVAL_BASH,
    AWAITING_APPROVAL_EDIT,
    # A narrow terminal drops the footer's right half. All three option rows
    # and the footer's left half are still there, so the prompt is still read.
    ("  Do you want to proceed?", "  ❯ 1. Yes", "    2. No", "    3. No", "",
     "  Esc to cancel"),
    # The question and its options, caught before the footer is painted; the
    # question pattern ends on the third option row, which carries that window.
    ("  Do you want to make this edit to notebook.ts?",
     "  ❯ 1. Yes",
     "    2. Yes, and switch to accept edits (shift+tab)",
     "    3. No"),
    # The option rows and the footer, caught before the question is painted.
    ("  ❯ 1. Yes", "    2. No", "    3. No", "", "  Esc to cancel · Tab to amend"),
])
def test_a_tool_approval_is_read_while_any_part_of_it_is_drawn(rows):
    """A prompt stays up until somebody answers it, so a screen is caught at
    whatever point it has been painted to. What every one of these has is all
    three option rows; that is the anchor both patterns use.

    An earlier version of this test said a bare `Esc to cancel` or a bare
    `Tab to amend` was enough. It was not -- neither pattern matched them --
    and the name and docstring claimed otherwise (peer review,
    claunch-xzaza.1). The claim is now the code's: without the option row a
    footer alone is not read, deliberately, because the catalogue's own
    comments quote that footer verbatim (see the prose test below).
    """
    det, now = _detector("claude")
    scan(det, _Screen(*rows), now=now["t"])
    view = det.view(now=now["t"])
    assert view["kind"] == "awaiting_input", view


@pytest.mark.parametrize("rows", [
    # This catalogue's own comments and docs quote both phrases. A session
    # reading this file, or a session writing about it, must not read its own
    # screen as a fault -- found by peer review (claunch-xzaza.1), where the
    # first version matched both.
    ("  the prompt reads", "  Do you want to proceed?", "  That is the row."),
    ("  ends in", "  Esc to cancel · Tab to amend", "  which the modal misses."),
    # A line that quotes the anchor AND a footer inside a sentence. This is
    # the case the first anchor missed: `❯ 1. Yes` anywhere was enough, so
    # the sentence that explains the anchor read as a prompt. Both patterns
    # now require the anchor to start a row (peer review, second round).
    ("  The anchor is `❯ 1. Yes` and the footer is `Esc to cancel`.",),
    ("  그중 첫 선택지가 `❯ 1. Yes`인 선택지 화면(`Enter to select … "
     "Esc to cancel` 푸터)은 첫 패턴에 걸린다.",),
    # A different keystroke prompt (`Enter to select …`), not an approval.
    ("  6. Chat about this",
     "  Enter to select · Tab/Arrow keys to navigate · Esc to cancel"),
])
def test_prose_about_an_approval_prompt_is_not_one(rows):
    """The two approval patterns anchor on the first option row (`❯ 1. Yes`)
    starting a row, which prose does not draw. Without that anchor the
    catalogue matched its own documentation and every session that quoted it;
    with an anchor that matched anywhere, the sentence explaining the anchor
    did the same (peer review, claunch-xzaza.1)."""
    det, now = _detector("claude")
    scan(det, _Screen(*rows), now=now["t"])
    view = det.view(now=now["t"])
    assert view is None or view["kind"] != "awaiting_input", view


def test_no_window_of_the_catalogue_or_its_docs_reads_as_a_prompt():
    """The two files this change edits quote the prompt's own rows. A session
    whose screen happens to show either file -- reading it, grepping it,
    writing about it -- must not read itself as parked on a prompt.

    The unit is the DETECTOR's: `_window` joins 16 rows with single spaces
    and hands that one string to the patterns. A test that scans one line at
    a time measures a unit the code never uses -- three review rounds found
    the same class of defect, and the third one was this test itself, green
    while the detector read a prose paragraph as a prompt (peer review,
    claunch-xzaza.1). So this walks every 16-row window of both files.

    Windows that touch a fenced block (the doc's observed screens) or a
    `sample:` body (the catalogue's) are skipped: a window that reproduces a
    whole prompt screen reads as a prompt because it is one, and that is the
    reading docs/session-faults.md states as the accepted residue.

    Scoped to the two approval patterns. The modal footer ("Enter to
    confirm · Esc to cancel") is matched by its own pattern when a window
    holds it -- a pre-existing reading this change does not touch, since a
    window that IS that footer is indistinguishable from the prompt it came
    from. Including every pattern would fail on the doc's own modal screen."""
    import re

    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    catalog = session_fault.default()
    approval = [
        pattern for pattern in catalog.patterns_for("claude")
        if pattern.kind == "awaiting_input"
        and ("Do you want to" in pattern.source or "3\\." in pattern.source)
    ]
    assert len(approval) == 2, [p.source for p in approval]

    def quoted(lines):
        """True per line that sits inside a fence or a block scalar."""
        flags = [False] * len(lines)
        if lines is None:
            return flags
        inside = False
        for index, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("```"):
                inside = not inside
                flags[index] = True
            elif inside:
                flags[index] = True
            elif re.match(r"^(pattern|sample):\s*\|-?\s*$", stripped):
                flags[index] = True
                for ahead in range(index + 1, len(lines)):
                    body = lines[ahead]
                    if body.strip() and not body.startswith("        "):
                        break
                    flags[ahead] = True
        return flags

    offenders = []
    for name in ("docs/session-faults.md", "src/claude_launcher/session_faults.yaml"):
        lines = (root / name).read_text(encoding="utf-8").splitlines()
        skip = quoted(lines)
        rows = [(index, line) for index, line in enumerate(lines) if line.strip()]
        size = session_fault.SCAN_ROWS
        for start in range(max(1, len(rows) - size + 1)):
            chunk = rows[start:start + size]
            if any(skip[index] for index, _ in chunk):
                continue
            text = " ".join(line for _, line in chunk)
            for pattern in approval:
                if pattern.regex.search(text):
                    first = chunk[0][0] + 1
                    offenders.append(f"{name}:{first}: {chunk[0][1].strip()[:60]}")
                    break
    assert not offenders, "a prose window read as a prompt:\n" + "\n".join(offenders)


@pytest.mark.parametrize("footer", [
    AWAITING_CONFIRM,
    AWAITING_CONTINUE,
    # The separator between the two halves is drawn by the terminal, so the
    # pattern must not read it: a two-space footer is the same prompt.
    "Enter to confirm  Esc to cancel",
])
def test_the_prompt_footer_does_not_depend_on_how_the_terminal_separates_it(footer):
    found = session_fault.default().match("claude", footer)
    assert found and found[0].name == "awaiting_input"


def test_the_prompt_footer_is_read_only_for_the_harness_it_was_seen_in():
    """Both observations are `claude` screens. A harness that draws the same
    footer has not been seen, and the catalogue keeps readings where they
    were collected (docs/session-faults.md, `awaiting_input`)."""
    catalog = session_fault.default()
    assert catalog.match("claude", AWAITING_CONTINUE) is not None
    assert catalog.match("pi", AWAITING_CONTINUE) is None


def test_a_prompt_footer_is_a_named_cause_so_the_lower_row_decides():
    """The footer names a stop the terminal holds; a limit line names a stop
    the account holds. Both are named, so the row painted last decides --
    the same rule as any other two named causes."""
    for rows, kind in (
        ((WEEKLY, AWAITING_CONFIRM), "awaiting_input"),
        ((AWAITING_CONFIRM, WEEKLY), "usage_limit"),
    ):
        det, now = _detector("claude")
        scan(det, _Screen(*rows), now=now["t"])
        assert det.view()["kind"] == kind, f"{rows} read {det.view()['kind']}"


def test_every_packaged_kind_says_what_clears_it():
    """The table in docs/session-faults.md, held as data: a kind added to the
    YAML without a decision about who or what resolves it fails here, and so
    does a grade changed on one side only."""
    graded = {
        name: kind.resolved_by
        for name, kind in session_fault.default().kinds.items()
    }
    assert graded == {
        "usage_limit": "account",
        "account_suspended": "account",
        "rate_limit": "provider",
        "overloaded": "provider",
        "auth": "account",
        "api_status": "provider",
        "network": "provider",
        "policy_blocked": "policy",
        "awaiting_input": "input",
    }


def test_a_status_code_with_no_pattern_is_api_status_and_keeps_the_code():
    det, now = _detector()
    scan(det, _Screen("API Error: 503 Service Unavailable"), now=now["t"])
    view = det.view()
    assert view["kind"] == "api_status"
    assert view["code"] == "503"




def test_overloaded_expires_sooner_than_api_status():
    """A 529 is usually one retry; api_status's 30 minutes would leave the
    pill up long after the provider took the request again."""
    catalog = session_fault.default()
    assert catalog.kinds["overloaded"].window < catalog.kinds["api_status"].window


def test_the_generic_fallback_does_not_swallow_codes_with_their_own_reading():
    """The fallback sits in `common`, which is matched before a harness's own
    list, so the codes with a specific reading must be stated above it or a
    401 would come out as api_status."""
    catalog = session_fault.default()
    cases = {
        "API Error: 500 Internal Server Error": "api_status",
        "API Error: 503 Service Unavailable": "api_status",
        "API Error: 401 Invalid bearer token": "auth",
        "API Error: 412 Account x is suspended": "account_suspended",
        "API Error: 429 Too Many Requests": "rate_limit",
        # claude's own 429 wording, listed here because it must still read as
        # a rate window now that the code-level entry sits above it in
        # `common` (a pattern lower in the list never gets to speak first).
        "API Error: Request rejected (429)": "rate_limit",
    }
    for harness in ("claude", "codex"):
        for line, kind in cases.items():
            if harness != "claude" and "Request rejected" in line:
                continue  # this harness did not paint that wording
            found = catalog.match(harness, line)
            assert found is not None, f"{harness}: {line!r} matched nothing"
            assert found[0].name == kind, (
                f"{harness}: {line!r} matched {found[0].name}, expected {kind}")


def test_a_quota_sentence_beats_the_code_level_429():
    """Both are in `common` now; the sentence must still win, or an exhausted
    plan would be reported as a 15-minute rate window."""
    found = session_fault.default().match("codex", KIMI_429)
    assert found is not None
    assert found[0].name == "usage_limit"


def test_the_529_fault_is_marked_and_keeps_the_status_code():
    det, now = _detector()
    scan(det, _Screen(OVERLOADED), now=now["t"])
    view = det.view()
    assert view["kind"] == "overloaded"
    assert view["code"] == "529"
    assert view["active"] is True
    # The shorter window is what the rail reads: five minutes later it is
    # expired, where api_status would still be active.
    assert det.view(now=now["t"] + 301)["active"] is False


PI_TIMEOUT = "Error: Request timed out."
PI_RETRIES_EXHAUSTED = "Error: Retry failed after 3 attempts: Request timed out."


def test_the_exhausted_retry_line_is_the_one_recorded():
    """Both lines are `network`, so the kind does not separate them; what
    does is position -- the screen that ends with "Retry failed after N
    attempts" is the one where the client stopped, and the lowest matching
    row is what a person reads in the tooltip."""
    det, now = _detector("pi")
    scan(det, _Screen(PI_TIMEOUT, PI_TIMEOUT, PI_TIMEOUT, PI_RETRIES_EXHAUSTED),
             now=now["t"])
    view = det.view()
    assert view["kind"] == "network"
    assert view["harness"] == "pi"
    assert view["message"] == PI_RETRIES_EXHAUSTED


API_WAIT = "* Waiting for API response · will retry in 1m 24s · check your network"


def test_the_api_wait_line_is_recorded_with_its_countdown():
    """The countdown is the one value the line carries that the kind does not:
    it says when the next attempt is, so the tooltip keeps the whole row."""
    det, now = _detector("claude")
    scan(det, _Screen(API_WAIT), now=now["t"])
    view = det.view()
    assert view["kind"] == "network"
    assert view["harness"] == "claude"
    assert view["message"] == API_WAIT


SAFEGUARDS = (
    "API Error: Opus 5.5's safeguards flagged this message "
    "(https://www.anthropic.com/legal/aup)."
)


@pytest.mark.parametrize("rows, kind", [
    ((WEEKLY, API_WAIT), "usage_limit"),
    ((API_WAIT, WEEKLY), "usage_limit"),
    ((SAFEGUARDS, API_WAIT), "policy_blocked"),
    ((API_WAIT, SAFEGUARDS), "policy_blocked"),
])
def test_a_named_cause_beats_the_api_wait_line_on_either_side(rows, kind):
    """The wait line is `fallback`: it says the client is still waiting, not
    why. Without the marker a session stuck behind an exhausted plan would be
    reported as a 15-minute network fault whenever this row sat below the
    quota sentence."""
    det, now = _detector("claude")
    scan(det, _Screen(*rows), now=now["t"])
    view = det.view()
    assert view["kind"] == kind, f"{rows} read {view['kind']}"


def test_the_api_wait_line_and_a_bare_code_are_both_fallbacks_so_position_decides():
    """Neither line names a cause, so nothing outranks the other: the lower
    row wins. Below the code the wait line reads `network`; above it the code
    reads `api_status`. Measured 2026-10-27 and written up in
    docs/session-faults.md's limits."""
    catalog = session_fault.default()
    code = "API Error: 500 Internal Server Error"
    below = catalog.match("claude", " ".join((code, API_WAIT)))
    above = catalog.match("claude", " ".join((API_WAIT, code)))
    assert below is not None and above is not None
    assert below[0].name == "network"
    assert above[0].name == "api_status"


API_RETRYING = "✻ API error · Retrying in 0s · attempt 1/10"


@pytest.mark.parametrize("line, kind", [
    ("API Error: 401", "auth"),
    ("API Error: 412", "account_suspended"),
    ("API Error: 429", "rate_limit"),
    ("API Error: 529", "overloaded"),
])
def test_a_bare_status_code_keeps_its_own_reading_by_list_order(line, kind):
    """Each of these codes starts at the same character as the generic
    `API Error: <code>` fallback, and both are `fallback` entries, so nothing
    but catalogue order separates them: the code's own entry is listed above
    the generic one. Move it below and a bare 529 reads `api_status`."""
    found = session_fault.default().match("codex", line)
    assert found is not None, f"{line} matched nothing"
    assert found[0].name == kind, f"{line} read {found[0].name}"


OVERLOADED = "API Error: 529 Overloaded — retrying in 30s (attempt 3/10)"


@pytest.mark.parametrize("line, kind", [
    # The status fallback lives in `common`: a harness with no list of its
    # own read nothing before claunch-pczoc.2.
    pytest.param(OVERLOADED, "overloaded", id="a_529_is_read_in_every_harness"),
    # pi (s1736) painted this line; until claunch-pczoc.2.1 the pattern sat
    # in `harnesses.claude`, so every other harness read nothing.
    pytest.param(PI_TIMEOUT, "network", id="a_timed_out_request_is_read_in_every_harness"),
    pytest.param(PI_RETRIES_EXHAUSTED, "network",
                 id="an_exhausted_retry_is_read_in_every_harness"),
    # s3568 (2026-10-27) painted this line between attempts, in `common`
    # like the timeout wording above it.
    pytest.param(API_WAIT, "network", id="the_api_wait_line_is_read_in_every_harness"),
    # s6183 (2026-11-06) painted this spinner row with no status code, so the
    # `API Error: <code>` entries do not read it (claunch-al4lg).
    pytest.param(API_RETRYING, "api_status",
                 id="the_api_error_retrying_line_is_read_in_every_harness"),
])
@pytest.mark.parametrize("harness", ["claude", "pi", "codex", "kimi", "agent"])
def test_a_line_in_common_is_read_by_every_harness(line, kind, harness):
    """One rule -- an entry in `common` reaches every harness -- over the five
    lines that were once asked one function each; the cases are the lines and
    the harnesses, and each case's id is the name of the function it came
    from."""
    found = session_fault.default().match(harness, line)
    assert found is not None, f"{harness}: the line matched nothing"
    assert found[0].name == kind


def test_the_api_error_retrying_line_is_recorded_whole():
    det, now = _detector("claude")
    scan(det, _Screen(API_RETRYING), now=now["t"])
    view = det.view()
    assert view["kind"] == "api_status"
    assert view["message"] == API_RETRYING


@pytest.mark.parametrize("rows, kind", [
    ((WEEKLY, API_RETRYING), "usage_limit"),
    ((API_RETRYING, WEEKLY), "usage_limit"),
    ((SAFEGUARDS, API_RETRYING), "policy_blocked"),
    ((API_RETRYING, SAFEGUARDS), "policy_blocked"),
])
def test_a_named_cause_beats_the_api_error_retrying_line(rows, kind):
    """The retrying line is `fallback`: it names no cause."""
    det, now = _detector("claude")
    scan(det, _Screen(*rows), now=now["t"])
    assert det.view()["kind"] == kind, f"{rows} read {det.view()['kind']}"


def test_the_overloaded_retry_wording_is_not_read_as_the_retrying_line():
    """`API Error: 529 Overloaded — retrying in 30s` keeps its own kind: the
    new entry needs the `·` right after `API error`."""
    found = session_fault.default().match(
        "claude", "API Error: 529 Overloaded — retrying in 30s (attempt 3/10)")
    assert found is not None and found[0].name == "overloaded"


PI_LOGIN = "Use /login to log into a provider via OAuth or API key. See: ..."



@pytest.mark.parametrize("harness, rows, kind", [
    ("claude", (WEEKLY, PI_TIMEOUT), "usage_limit"),
    ("claude", (PI_TIMEOUT, WEEKLY), "usage_limit"),
    ("claude", (SAFEGUARDS, PI_TIMEOUT), "policy_blocked"),
    ("claude", (PI_TIMEOUT, SAFEGUARDS), "policy_blocked"),
    ("claude", (LOGIN, PI_TIMEOUT), "auth"),
    ("claude", (PI_TIMEOUT, LOGIN), "auth"),
    ("claude", ("API Error: Request rejected (429)", PI_TIMEOUT), "rate_limit"),
    ("claude", (PI_TIMEOUT, "API Error: Request rejected (429)"), "rate_limit"),
    ("pi", (PI_LOGIN, PI_TIMEOUT), "auth"),
    ("pi", (PI_TIMEOUT, PI_LOGIN), "auth"),
])
def test_a_named_cause_survives_a_timeout_on_either_side(harness, rows, kind):
    """The timeout entries are `fallback`: they say the client gave up, not
    why. A screen that also holds a line naming the cause reads that cause
    whichever of the two sits lower. claunch-pczoc.2.1 held this by moving
    the wording above the timeouts, which only worked in one order; the
    marker makes it independent of where the line is listed or painted."""
    det, now = _detector(harness)
    scan(det, _Screen(*rows), now=now["t"])
    view = det.view()
    assert view["kind"] == kind, f"{harness}: {rows} read {view['kind']}"


def test_between_two_named_causes_the_lower_row_decides():
    """Neither line is a fallback, so position settles it: the row painted
    last is the line the session stopped on."""
    for rows, kind in (
        ((WEEKLY, SAFEGUARDS), "policy_blocked"),
        ((SAFEGUARDS, WEEKLY), "usage_limit"),
    ):
        det, now = _detector("claude")
        scan(det, _Screen(*rows), now=now["t"])
        assert det.view()["kind"] == kind, f"{rows} read {det.view()['kind']}"


def test_entries_starting_at_the_same_character_are_decided_by_catalogue_order():
    """Position cannot separate two readings of the same characters, so the
    list decides, and `common` is read before a harness's own list -- which
    is why a provider's quota sentence still beats a harness's own 429 for
    the same text."""
    catalog = session_fault.load(
        """
        version: 1
        kinds:
          usage_limit: {label: usage limit, action: wait, window: 86400, resolved_by: account}
          rate_limit: {label: rate limit, action: wait, window: 900, resolved_by: provider}
        common:
          - kind: usage_limit
            pattern: 'quota'
        harnesses:
          claude:
            - kind: rate_limit
              pattern: 'quota'
        """
    )
    det, now = _detector("claude", catalog=catalog)
    scan(det, _Screen("quota exceeded"), now=now["t"])
    assert det.view()["kind"] == "usage_limit"


def test_the_timeout_lines_are_in_common_so_every_harness_reads_them():
    """A harness added later gets them without a list of its own -- the bug
    this round fixed was a pattern that only `claude` had."""
    sources = " ".join(pattern.source for pattern in session_fault.default().common)
    assert "Retry failed after" in sources
    assert "Request timed out" in sources


@pytest.mark.parametrize("document", [
    {},
    {"version": 2, "kinds": {}},
    {"version": 1, "kinds": {}},
    {"version": 1, "kinds": {"auth": {"window": 1, "resolved_by": "account"}},
     "common": [{"kind": "nope", "pattern": "x"}]},
    {"version": 1, "kinds": {"auth": {"window": 1, "resolved_by": "account"}},
     "common": [{"kind": "auth", "pattern": "("}]},
    {"version": 1, "kinds": {"auth": {"label": "x", "resolved_by": "account"}}},
    {"version": 1, "kinds": {"auth": {"window": 1, "resolved_by": "account"}},
     "common": [{"kind": "auth", "pattern": "x", "fallback": "yes"}]},
    # A kind with no grade, and one with a grade nobody defined: the badge
    # cannot say what clears the stop, so the catalogue refuses to load.
    {"version": 1, "kinds": {"auth": {"window": 1}}},
    {"version": 1, "kinds": {"auth": {"window": 1, "resolved_by": "nobody"}}},
])
def test_a_broken_catalogue_is_refused(document):
    with pytest.raises(session_fault.CatalogError):
        session_fault.Catalog(document)


def test_the_message_a_missing_grade_fails_with_names_the_field():
    with pytest.raises(session_fault.CatalogError) as caught:
        session_fault.Catalog({"version": 1, "kinds": {"auth": {"window": 1}}})
    assert "resolved_by" in str(caught.value)


# ----------------------------------------------------------------- reset time

def test_an_absolute_reset_is_read_in_its_own_zone():
    now = datetime(2026, 10, 23, 12, tzinfo=ZoneInfo("UTC")).timestamp()
    deadline = session_fault.reset_deadline(WEEKLY, now=now)
    assert deadline == datetime(
        2026, 10, 26, 9, tzinfo=ZoneInfo("Asia/Seoul")
    ).timestamp()


def test_a_relative_reset_is_read():
    now = datetime(2026, 10, 23, 12, tzinfo=ZoneInfo("UTC")).timestamp()
    assert session_fault.reset_deadline("usage limit; resets in 3h", now=now) == now + 3 * 3600


def test_an_unreadable_reset_falls_back_to_the_window():
    assert session_fault.reset_deadline("resets Oct 26, 9am (Not/AZone)") is None
    assert session_fault.reset_deadline("resets when the window ends") is None


def test_the_hint_is_kept_as_written():
    assert session_fault.reset_hint(WEEKLY) == "Oct 26, 9am (Asia/Seoul)"


# -------------------------------------------------------------------- detector

def test_the_bottom_of_the_screen_is_what_is_read():
    det, now = _detector()
    scan(det, _Screen("older output", WEEKLY), now=now["t"])
    view = det.view()
    assert view["kind"] == "usage_limit"
    assert WEEKLY in view["message"]
    assert view["active"] is True
    assert view["reset"] == "Oct 26, 9am (Asia/Seoul)"


def test_a_message_wrapped_over_two_rows_still_matches():
    det, now = _detector()
    scan(det, _Screen(
        "API Error: Request rejected (429) · You've reached your weekly (7-day)",
        "usage limit. Your quota will reset when the current 7-day window ends.",
    ), now=now["t"])
    assert det.view()["kind"] == "usage_limit"


def test_a_login_failure_is_an_auth_fault():
    det, now = _detector()
    scan(det, _Screen(LOGIN), now=now["t"])
    assert det.view()["kind"] == "auth"


def test_pi_names_its_own_login():
    det, now = _detector("pi")
    scan(det, _Screen(
        "Use /login to log into a provider via OAuth or API key. See: ..."
    ), now=now["t"])
    assert det.view()["kind"] == "auth"
    assert det.view()["harness"] == "pi"


def test_a_diff_row_does_not_fault_the_session_that_wrote_it():
    det, now = _detector()
    scan(det, _Screen(
        "+    - `You've hit your weekly limit · resets Oct 26, 9am (Asia/Seoul)`",
        "  12 + API Error: 401 Invalid bearer token",
    ), now=now["t"])
    assert det.view() is None


def test_a_tool_call_header_that_quotes_a_message_is_not_a_fault():
    det, now = _detector()
    scan(det, _Screen(
        '⏺ Bash(rg -ao "You\'ve hit your weekly limit" ~/.claude-launcher)'
    ), now=now["t"])
    assert det.view() is None


# The bottom of s1736's pi terminal (captured 2026-10-25): the warning pi
# prints when the configured model id is unknown to the provider, an update
# notice drawn inside rules, and the retry loop that stopped the session.
PI_RULE = "─" * 140
PI_MODEL_WARNING = (
    'Warning: Model "deepseek/deepseek-v4.1-flash-ultrafast" not found for',
    'provider "claunch-profile". Using custom model id.',
)
PI_UPDATE_BOX = (
    PI_RULE,
    " Update Available",
    " New version 1.4.0 is available. Run pi update",
    " Changelog: https://pi.dev/changelog",
    PI_RULE,
)
PI_RETRY_ROW = "Error: Retry failed after 3 attempts: Request timed out."
PI_RETRY_SCREEN = (
    *PI_MODEL_WARNING,
    "",
    *PI_UPDATE_BOX,
    "",
    " continue",
    "",
    " Error: Request timed out.",
    "",
    " Error: Request timed out.",
    "",
    " Error: Request timed out.",
    "",
    " Error: Request timed out.",
    "",
    " Error: Retry failed after 3 attempts: Request timed out.",
    "",
    PI_RULE,
)


def test_the_pi_retry_screen_reads_the_line_that_stopped_it():
    """pi draws neither of the two claude screens; its stop is the exhausted
    retry line, which `common` reads for every harness."""
    det, now = _detector("pi")
    scan(det, _Screen(*PI_RETRY_SCREEN), now=now["t"])
    view = det.view(now=now["t"])
    assert view["kind"] == "network"
    assert view["resolved_by"] == "provider"


@pytest.mark.parametrize("rows", [PI_MODEL_WARNING, PI_UPDATE_BOX],
                         ids=["model-warning", "update-notice"])
def test_pi_notices_that_do_not_stop_the_session_are_not_faults(rows):
    """pi answers the unknown model with "Using custom model id." and carries
    on, and the update notice waits for nobody -- neither is a fault."""
    det, now = _detector("pi")
    scan(det, _Screen(*rows), now=now["t"])
    assert det.view() is None


def test_a_drawn_rule_is_not_part_of_the_recorded_message():
    """The message takes the rows under the matched one until its length
    limit, so the rule pi draws below the retry line used to be recorded as
    part of it (measured on s1736, 2026-10-25: 140 box-drawing characters
    after the sentence)."""
    det, now = _detector("pi")
    scan(det, _Screen(*PI_RETRY_SCREEN), now=now["t"])
    assert det.view(now=now["t"])["message"] == PI_RETRY_ROW


def test_the_fault_stays_within_its_window_and_then_expires():
    catalog = session_fault.load(
        "version: 1\n"
        "kinds:\n"
        "  usage_limit: {label: usage limit, action: wait, window: 60, resolved_by: account}\n"
        "common: []\n"
        "harnesses:\n"
        "  claude:\n"
        "    - kind: usage_limit\n"
        "      pattern: 'weekly limit'\n"
    )
    det, now = _detector(catalog=catalog)
    scan(det, _Screen("You've hit your weekly limit"), now=1000.0)
    assert det.view(now=1059.0)["active"] is True
    assert det.view(now=1061.0)["active"] is False
    # The expired record is kept: a person asking later still gets the text.
    assert det.view(now=1061.0)["message"].startswith("You've hit")


def test_a_repeated_message_keeps_its_first_sighting():
    det, now = _detector()
    scan(det, _Screen(WEEKLY), now=1000.0)
    first = det.view(now=1000.0)["since"]
    scan(det, _Screen(WEEKLY), now=1005.0)
    assert det.view(now=1005.0)["since"] == first
    assert det.view(now=1005.0)["last_seen"] != first


def test_a_later_different_fault_replaces_the_record():
    det, now = _detector()
    scan(det, _Screen(WEEKLY), now=1000.0)
    scan(det, _Screen(LOGIN), now=1005.0)
    assert det.view(now=1005.0)["kind"] == "auth"


def test_a_re_match_inside_the_window_does_not_push_the_window_out():
    """The window belongs to the run, not to the last scan (claunch-5ldt8)."""
    det, now = _detector()
    scan(det, _Screen(WEEKLY), now=1000.0)
    first = det.view(now=1000.0)
    scan(det, _Screen(WEEKLY), now=1500.0)
    later = det.view(now=1500.0)
    assert later["since"] == first["since"]
    assert later["until"] == first["until"]
    assert later["last_seen"] != first["last_seen"]


def test_a_scrolling_quote_keeps_the_run_it_started():
    """The s1812 case: the excerpt of the rows under the match changes every
    second while the same line scrolls, and a changed excerpt used to start a
    new record with a new window -- so an answered session stayed faulted."""
    det, now = _detector()
    scan(det, _Screen("shim died at 16:19 and Request timed out followed"), now=1000.0)
    first = det.view(now=1000.0)
    scan(det, _Screen("then Request timed out again at 16:41"), now=1010.0)
    later = det.view(now=1010.0)
    assert later["kind"] == "network"
    assert later["message"] != first["message"]
    assert later["since"] == first["since"]
    assert later["until"] == first["until"]
    assert later["strikes"] == 1


def test_a_re_match_inside_the_window_keeps_the_reset_it_was_measured_from():
    """One row's `resets:` and `until:` come from the same sighting.

    A screen that draws both a weekly and a five-hour limit line matches the
    same kind twice in a row, so re-reading the hint on a re-match put one
    observation's reset beside another observation's window (claunch-5ldt8
    review)."""
    det, now = _detector()
    scan(det, _Screen(WEEKLY), now=1000.0)
    first = det.view(now=1000.0)
    scan(det, 
        _Screen("You've hit your 5-hour limit · resets Oct 25, 2pm (Asia/Seoul)"),
        now=1060.0,
    )
    later = det.view(now=1060.0)
    assert later["kind"] == "usage_limit"
    assert later["reset"] == first["reset"]
    assert later["until"] == first["until"]
    assert later["since"] == first["since"]
    assert later["strikes"] == 1


def test_a_reset_that_has_already_passed_counts_one_run_not_one_per_scan():
    """A message can name a reset time that is already behind the clock.

    `reset_deadline` reads up to six hours back, so such a record starts with
    `until` behind `since`; `now < until` never held, every scan became a new
    run, and `strikes` counted scans instead of sightings -- one per second
    while the screen kept changing (claunch-5ldt8 review)."""
    start = datetime(2026, 10, 26, 3, tzinfo=ZoneInfo("UTC")).timestamp()
    det, _ = _detector()
    scan(det, _Screen("attempt 0 · " + WEEKLY), now=start)
    first = det.view(now=start)
    for step in range(1, 5):
        scan(det, _Screen("attempt %d · %s" % (step, WEEKLY)), now=start + step)
    view = det.view(now=start + 4)
    assert view["active"] is False
    assert view["strikes"] == 1
    assert view["since"] == first["since"]
    assert view["until"] == first["until"]


def test_a_stale_reset_does_not_hold_a_later_window_shut():
    """A record with no window must not veto the next sighting's window.

    Reading "this record has no window" from the previous record alone kept a
    session inactive after it had once drawn a reset time behind the clock: a
    later screen naming a future one was folded into the old, dead window
    (claunch-5ldt8 review)."""
    noon = datetime(2026, 10, 26, 12, tzinfo=ZoneInfo("Asia/Seoul")).timestamp()
    det, _ = _detector()
    scan(det, _Screen(WEEKLY), now=noon)                       # resets 9am, past
    stale = det.view(now=noon)
    assert stale["active"] is False
    scan(det, 
        _Screen("You've hit your 5-hour limit · resets Oct 26, 5pm (Asia/Seoul)"),
        now=noon + 300,
    )
    later = det.view(now=noon + 300)
    assert later["active"] is True
    assert later["until"] == datetime(
        2026, 10, 26, 8, tzinfo=ZoneInfo("UTC")
    ).isoformat()  # 5pm KST, the reset the new sighting names
    assert later["since"] != stale["since"]
    assert later["strikes"] == 1


def test_a_kind_that_comes_back_after_its_window_is_a_second_sighting():
    catalog = session_fault.load(
        "version: 1\n"
        "kinds:\n"
        "  usage_limit: {label: usage limit, action: wait, window: 60, resolved_by: account}\n"
        "common: []\n"
        "harnesses:\n"
        "  claude:\n"
        "    - kind: usage_limit\n"
        "      pattern: 'weekly limit'\n"
    )
    det, now = _detector(catalog=catalog)
    scan(det, _Screen("You've hit your weekly limit"), now=1000.0)
    first = det.view(now=1000.0)
    assert first["strikes"] == 1
    scan(det, _Screen("You've hit your weekly limit"), now=1070.0)
    later = det.view(now=1070.0)
    assert later["strikes"] == 2
    assert later["since"] != first["since"]
    assert later["active"] is True


# ------------------------------------------------------- repeat notice hold

def _rate_catalog(window=60):
    return session_fault.load(
        "version: 1\n"
        "kinds:\n"
        "  rate_limit: {label: rate limit, action: wait, window: %d, resolved_by: provider}\n"
        "common: []\n"
        "harnesses:\n"
        "  claude:\n"
        "    - kind: rate_limit\n"
        "      pattern: 'Request rejected \\(429\\)'\n" % window
    )


LINE_429 = "API Error: Request rejected (429)"


def test_the_s6252_quota_line_is_a_usage_limit_over_the_generic_429():
    """claunch-16j5v: the provider's quota sentence behind an opencode route
    read as a 15-minute rate limit and was re-nudged every 15 minutes."""
    found = session_fault.default().match(
        "claude", "API Error: Request rejected (429) · Go usage limit exceeded"
    )
    assert found and found[0].name == "usage_limit"


def test_a_first_sighting_holds_notices_for_its_window_only():
    det, _ = _detector(catalog=_rate_catalog())
    scan(det, _Screen(LINE_429), now=1000.0)
    view = det.view(now=1000.0)
    assert view["repeats"] == 1
    assert view["hold_until"] == view["until"]
    assert det.view(now=1061.0)["held"] is False


def test_a_fault_that_comes_straight_back_doubles_the_hold():
    """The notice typed when the hold ends meets the same stop: each such
    return holds twice as long as the one before."""
    det, _ = _detector(catalog=_rate_catalog())
    scan(det, _Screen(LINE_429), now=1000.0)  # until 1060, hold 1060
    scan(det, _Screen("re-nudge", LINE_429), now=1070.0)
    view = det.view(now=1070.0)
    assert view["repeats"] == 2
    assert view["until"] == session_fault._iso(1130.0)
    assert view["hold_until"] == session_fault._iso(1190.0)
    held = det.view(now=1150.0)
    assert held["active"] is False and held["held"] is True
    assert det.view(now=1190.0)["held"] is False
    scan(det, _Screen(LINE_429, "re-nudge"), now=1200.0)
    view = det.view(now=1200.0)
    assert view["repeats"] == 3
    assert view["hold_until"] == session_fault._iso(1200.0 + 240.0)


def test_the_repeat_hold_is_capped():
    window = 3 * 3600
    det, _ = _detector(catalog=_rate_catalog(window))
    now = 1000.0
    scan(det, _Screen(LINE_429), now=now)
    for step in range(4):
        hold_end = det._record["hold_until"]
        now = hold_end + 1.0
        scan(det, _Screen("try %d" % step, LINE_429), now=now)
    record = det._record
    assert record["repeats"] == 5
    assert record["hold_until"] - record["since"] == session_fault.NOTICE_HOLD_CAP


def test_a_return_far_after_the_hold_starts_the_chain_over():
    det, _ = _detector(catalog=_rate_catalog())
    scan(det, _Screen(LINE_429), now=1000.0)
    scan(det, _Screen("a", LINE_429), now=1070.0)  # repeats 2, hold to 1190
    scan(det, _Screen("b", LINE_429), now=1251.0)  # past 1190 + 60
    view = det.view(now=1251.0)
    assert view["repeats"] == 1
    assert view["strikes"] == 3
    assert view["hold_until"] == view["until"]


def test_a_stated_reset_is_its_own_hold():
    det, _ = _detector()
    scan(det, _Screen(WEEKLY), now=1000.0)
    view = det.view(now=1000.0)
    assert view["until_stated"] is True
    assert view["hold_until"] == view["until"]


def test_a_screen_that_moves_on_ends_the_hold():
    det, _ = _detector(catalog=_rate_catalog())
    scan(det, _Screen(LINE_429), now=1000.0)
    scan(det, _Screen("a", LINE_429), now=1070.0)
    assert det.view(now=1150.0)["held"] is True
    scan(det, _Screen(*RECOVERED_SCREEN), now=1150.0)
    view = det.view(now=1151.0)
    assert view["held"] is False and view["active"] is False
    assert view["cleared"]


class _FaultReading:
    def __init__(self, record=None, broken=False):
        self.record, self.broken = record, broken

    def fault(self):
        if self.broken:
            raise RuntimeError("dead record")
        return self.record


@pytest.mark.parametrize("session, held", [
    (_FaultReading({"active": True}), True),
    (_FaultReading({"active": False, "held": True}), True),
    (_FaultReading({"active": False, "held": False}), False),
    (_FaultReading(None), False),
    (_FaultReading(broken=True), False),
    (object(), False),
])
def test_holds_notices_reads_active_or_held(session, held):
    assert session_fault.holds_notices(session) is held


def test_a_different_kind_starts_the_count_over():
    det, now = _detector()
    scan(det, _Screen(WEEKLY), now=1000.0)
    scan(det, _Screen(LOGIN), now=1005.0)
    assert det.view(now=1005.0)["strikes"] == 1


def test_a_line_that_keeps_scrolling_holds_the_badge_one_window_at_a_time():
    """Half an hour of sightings, thirty seconds apart, each with a different
    excerpt: two fifteen-minute runs, not one record stretched over the half
    hour."""
    det, now = _detector()
    for step in range(0, 1800, 30):
        scan(det, _Screen("attempt %d: Request timed out" % step), now=1000.0 + step)
    view = det.view(now=1000.0 + 1800)
    assert view["strikes"] == 2
    assert view["active"] is False


# A screen that moved past the fault: the error line left the live region
# under freshly painted work rows (s6081/s6082, 2026-10-30 -- the sessions
# retried through their 429 and worked below it while the badge sat out its
# fifteen minutes).
RECOVERED_SCREEN = (
    "⏺ Search(pattern: session_fault)",
    "  found 12 files",
    "the label now clears when the message leaves the live region",
)


def test_a_message_that_scrolls_out_closes_the_run_early():
    """The scan runs only on a changed screen, and a stopped session has
    nothing that would push its fault line out of the tail -- so the message
    being gone from the live region means the stop is visibly over, and the
    badge comes down then instead of at the window's end (claunch-4ghrr)."""
    det, now = _detector()
    scan(det, _Screen("API Error: Request rejected (429) · rate limit"), now=1000.0)
    assert det.view(now=1000.0)["active"] is True
    scan(det, _Screen(*RECOVERED_SCREEN), now=1005.0)
    view = det.view(now=1005.0)
    assert view["active"] is False
    assert view["cleared"] == "1970-01-01T00:16:45+00:00"
    # The window the run was opened with stays on the record.
    assert view["until"] == "1970-01-01T00:31:40+00:00"


def test_a_blank_read_does_not_clear_the_record():
    """A tail of nothing (a momentarily blank redraw) is not evidence: the
    early close needs rows that could only have painted after the stop."""
    det, now = _detector()
    scan(det, _Screen(WEEKLY), now=1000.0)
    scan(det, _Screen(), now=1005.0)
    view = det.view(now=1005.0)
    assert view["active"] is True
    assert view["cleared"] == ""


def test_a_cleared_run_that_matches_again_is_a_new_sighting():
    """A run closed early is closed like one whose window ran out: the same
    kind coming back opens a new run and counts a strike."""
    det, now = _detector()
    scan(det, _Screen(WEEKLY), now=1000.0)
    scan(det, _Screen(*RECOVERED_SCREEN), now=1005.0)
    scan(det, _Screen(WEEKLY), now=1010.0)
    view = det.view(now=1010.0)
    assert view["strikes"] == 2
    assert view["active"] is True
    assert view["cleared"] == ""
    assert view["since"] == "1970-01-01T00:16:50+00:00"


def test_an_answered_prompt_clears_without_waiting_out_the_window():
    """awaiting_input: the prompt leaving the screen is the keystroke made
    visible, so the badge no longer sits out the fifteen minutes."""
    det, now = _detector()
    scan(det, _Screen(*AWAITING_PROMPT), now=1000.0)
    assert det.view(now=1000.0)["kind"] == "awaiting_input"
    scan(det, _Screen(*RECOVERED_SCREEN), now=1005.0)
    assert det.view(now=1005.0)["active"] is False


def test_an_expired_record_is_not_rewritten_by_a_later_clear_scan():
    """The early close marks runs that were still active; one that already
    expired keeps its plain expiry."""
    catalog = session_fault.load(
        "version: 1\n"
        "kinds:\n"
        "  usage_limit: {label: usage limit, action: wait, window: 60, resolved_by: account}\n"
        "common: []\n"
        "harnesses:\n"
        "  claude:\n"
        "    - kind: usage_limit\n"
        "      pattern: 'weekly limit'\n"
    )
    det, now = _detector(catalog=catalog)
    scan(det, _Screen("You've hit your weekly limit"), now=1000.0)
    scan(det, _Screen(*RECOVERED_SCREEN), now=1070.0)
    view = det.view(now=1070.0)
    assert view["active"] is False
    assert view["cleared"] == ""


def test_a_second_scan_inside_the_interval_is_throttled():
    det, now = _detector()
    assert scan(det, _Screen(WEEKLY), now=1000.0) is True
    assert scan(det, _Screen(WEEKLY), now=1000.5) is False
    assert scan(det, _Screen(WEEKLY), now=1001.1) is True


def test_a_harness_with_no_patterns_never_scans():
    catalog = session_fault.load(
        "version: 1\n"
        "kinds:\n"
        "  auth: {label: login, window: 10, resolved_by: account}\n"
        "common: []\n"
        "harnesses: {}\n"
    )
    det, now = _detector(catalog=catalog)
    assert scan(det, _Screen(LOGIN), now=1000.0) is True
    assert det.view() is None


# ------------------------------------------------- scan size and thread (0ephi.20)

def _spy_catalog(seen):
    """The catalogue the detector runs, with every window it matches kept."""
    catalog = session_fault.load(
        "version: 1\n"
        "kinds:\n"
        "  weekly: {label: 주간 한도, window: 900, resolved_by: account}\n"
        "common:\n"
        "  - kind: weekly\n"
        "    pattern: 'weekly limit'\n"
        "harnesses: {}\n"
    )
    original = catalog.match

    def match(harness, text):
        seen.append((text, threading.get_ident()))
        return original(harness, text)

    catalog.match = match
    return catalog


def test_a_scan_caps_each_row_and_keeps_every_row():
    seen = []
    det, now = _detector(catalog=_spy_catalog(seen))
    filler = "x" * (4 * session_fault.SCAN_ROW_CHARS)
    rows = [f"row {i} {filler}" for i in range(session_fault.SCAN_ROWS - 1)]
    rows.append("You've hit your weekly limit " + filler)

    assert scan(det, _Screen(*rows), now=1000.0) is True

    text = seen[0][0]
    # One cap per row, plus the join's single spaces: the widest window the
    # detector can hand the catalogue is 16 rows of SCAN_ROW_CHARS.
    assert len(text) <= session_fault.SCAN_ROWS * session_fault.SCAN_ROW_CHARS + session_fault.SCAN_ROWS - 1
    assert det.view(now=1000.0)["kind"] == "weekly"


def test_the_truncated_window_decides_exactly_as_the_verdict_did():
    """The cap changes what was read, not whether the sample counts as run."""
    seen = []
    det, now = _detector(catalog=_spy_catalog(seen))
    row = "You've hit your weekly limit " + "x" * (2 * session_fault.SCAN_ROW_CHARS)

    assert scan(det, _Screen(row), now=1000.0) is True
    assert scan(det, _Screen(row), now=1000.5) is False   # throttled, same verdict
    assert det.view(now=1000.5)["active"] is True


def test_a_cut_row_does_not_clear_the_run_when_the_message_sits_past_the_cap():
    """Completion criterion 3 (claunch-0ephi.20): a window the cap cut is not
    evidence that the fault left the screen. The match fails inside the kept
    part, the message sits beyond it -- the run must stay open and close by
    its own window, not early."""
    det, _now = _detector()
    assert scan(det, _Screen(WEEKLY), now=1000.0) is True
    assert det.view(now=1000.0)["active"] is True

    hidden = "x" * session_fault.SCAN_ROW_CHARS + WEEKLY
    rows = [hidden] + [f"row {i}" for i in range(session_fault.SCAN_ROWS - 1)]
    assert scan(det, _Screen(*rows), now=1005.0) is True

    view = det.view(now=1005.0)
    assert view["active"] is True
    assert view["cleared"] == ""


def test_a_one_character_cut_marks_the_window_truncated():
    """The join adds a space between rows; a one-character cut in a 16-row
    window would hide behind those spaces if the flag compared the joined
    text's length (claunch-0ephi.20 review)."""
    rows = ["x" * session_fault.SCAN_ROW_CHARS for _ in range(session_fault.SCAN_ROWS - 1)]
    rows.append("y" * (session_fault.SCAN_ROW_CHARS + 1))
    kept = [row[:session_fault.SCAN_ROW_CHARS] for row in rows]
    window = session_fault._Window(1000.0, kept, " ".join(kept), sum(map(len, rows)))

    assert len(window.text) > window.raw_chars - session_fault.SCAN_ROWS
    assert window.truncated is True


def test_the_catalogue_match_runs_off_the_event_loop_thread():
    seen = []
    det, _now = _detector(catalog=_spy_catalog(seen))

    async def run():
        loop_thread = threading.get_ident()
        assert await det.scan(_Screen("You've hit your weekly limit"), now=1000.0) is True
        return loop_thread

    loop_thread = asyncio.run(run())
    assert seen, "the catalogue was never run"
    assert seen[0][1] != loop_thread, "the match ran on the event loop thread"


def test_a_truncated_scan_is_logged_with_its_sizes(caplog):
    seen = []
    det, _now = _detector(catalog=_spy_catalog(seen))
    row = "You've hit your weekly limit " + "x" * (2 * session_fault.SCAN_ROW_CHARS)

    with caplog.at_level(logging.INFO, logger="claude_launcher.daemon.session_fault"):
        scan(det, _Screen(row), now=1000.0)

    line = "\n".join(r.getMessage() for r in caplog.records)
    assert "truncated=True" in line
    assert "raw_chars=" in line and "kept_chars=" in line
    assert "read_ms=" in line and "match_ms=" in line
    assert "match=weekly" in line


# -------------------------------------------------------------------- session

def _session(tmp_path, harness="claude"):
    return Session(
        SessionDef(name="sf", harness=harness, cwd=str(tmp_path)),
        idle_threshold=0.5,
        scrollback=200,
    )


def test_the_session_carries_the_fault_and_its_info_row(home, tmp_path):
    async def run():
        s = _session(tmp_path)
        # The scanner reads the bottom of the grid; scroll the message there.
        s.screen.feed_render(b"\r\n" * (s.screen.rows + 1) + (WEEKLY + "\r\n").encode())
        # The record's window and the view's "now" must come from the same
        # clock; the real clock would read a 1970 reset as long expired.
        s._fault._clock = lambda: 2000.0
        await s._fault.scan(s.screen, now=2000.0)
        fault = s.fault()
        assert fault["kind"] == "usage_limit"
        assert fault["active"] is True
        assert s.info()["fault"]["kind"] == "usage_limit"
        s._log.close()

    asyncio.run(run())


def test_the_grade_travels_with_the_fault_to_the_information_row(home, tmp_path):
    async def run():
        s = _session(tmp_path)
        s.screen.feed_render(
            b"\r\n" * (s.screen.rows + 1) + (AWAITING_CONTINUE + "\r\n").encode()
        )
        s._fault._clock = lambda: 2000.0
        await s._fault.scan(s.screen, now=2000.0)
        row = s.info()["fault"]
        assert row["kind"] == "awaiting_input"
        assert row["resolved_by"] == "input"
        s._log.close()

    asyncio.run(run())


def test_a_session_that_never_faulted_reports_none(home, tmp_path):
    async def run():
        s = _session(tmp_path)
        assert s.fault() is None
        assert s.info()["fault"] is None
        s._log.close()

    asyncio.run(run())


def test_a_dead_session_has_no_fault(home, tmp_path):
    dead = DeadSession(SessionDef(name="d", cwd=str(tmp_path)), exit_code=0)
    assert dead.fault() is None
    assert dead.info()["fault"] is None


# ------------------------------------------------- the fault a pause left
#
# A pause kills the process, so the reading off the screen dies with it. The
# fault-pause clock writes the fault into the session directory, and the
# dead record reads it back while that pause is still in force
# (claunch-9djny.1).

PAUSED_AT = "2026-10-30T06:31:07+00:00"
FAR = "2099-01-01T00:00:00+00:00"


def _pause_record(name, *, until=FAR, paused_at=PAUSED_AT):
    fault_pause.write_record(name, {
        "kind": "usage_limit",
        "label": "usage limit",
        "harness": "claude",
        "message": "You've hit your weekly limit · resets Nov 2, 9am (Asia/Seoul)",
        "reset": "Nov 2, 9am (Asia/Seoul)",
        "until": until,
        "until_stated": True,
    }, paused_at=paused_at)


def _paused_dead(name, tmp_path, *, paused_at=PAUSED_AT, **kw):
    return DeadSession(
        SessionDef(name=name, harness="claude", cwd=str(tmp_path)),
        exit_code=143,
        paused_at=paused_at,
        ended_by=kw.pop(
            "ended_by", actors.make(actors.DAEMON, reason=fault_pause.REASON)
        ),
        **kw,
    )


def test_a_paused_dead_session_reports_the_fault_it_was_paused_for(home, tmp_path):
    _pause_record("pz")
    dead = _paused_dead("pz", tmp_path)
    view = dead.fault()
    assert view is not None
    assert view["source"] == "pause-record"
    assert view["kind"] == "usage_limit" and view["active"] is True
    assert view["until"] == FAR
    assert view["message"].startswith("You've hit your weekly limit")
    # The rail reads /api/sessions, which is built from info().
    assert dead.info()["fault"]["source"] == "pause-record"


def test_a_resumed_or_archived_record_does_not_report_the_pause(home, tmp_path):
    """Unpause clears paused_at, so the fault goes with it; archiving files
    the record away and takes its pill down."""
    _pause_record("p1")
    _pause_record("p2")
    resumed = _paused_dead("p1", tmp_path, paused_at=None)
    archived = _paused_dead("p2", tmp_path, archived_at="2026-11-01T00:00:00+00:00")
    assert resumed.fault() is None
    assert archived.fault() is None


def test_the_record_of_another_pause_is_not_read(home, tmp_path):
    """A name reused by a later session carries its own stamp; the file left
    by the earlier pause must not answer for it."""
    _pause_record("p3", paused_at="2026-10-30T06:31:07+00:00")
    later = _paused_dead("p3", tmp_path, paused_at="2026-10-31T09:00:00+00:00")
    assert later.fault() is None


def test_a_pause_record_out_of_its_window_reads_inactive(home, tmp_path):
    _pause_record("old", until="2026-10-01T00:00:00+00:00")
    dead = _paused_dead("old", tmp_path)
    view = dead.fault()
    assert view is not None and view["active"] is False


# ------------------------------------------------------------------------ API

def test_the_rail_field_list_carries_fault():
    """A field left out of RAIL_FIELDS never reaches the dashboard."""
    assert "fault" in api.RAIL_FIELDS


@pytest.fixture
def mgr(home):
    return SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)


def _client(mgr, scenario):
    async def run():
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            return await scenario(client)
        finally:
            await client.close()

    return asyncio.run(run())


class _Faulted(DeadSession):
    """A session record that already holds a fault view.

    A real ``Session`` needs a running event loop and a PTY-less log; the
    route only asks each session for ``fault()``, so the record can answer
    it directly and the test stays about the route.
    """

    def __init__(self, name, cwd, harness="claude", view=None):
        super().__init__(SessionDef(name=name, harness=harness, cwd=str(cwd)), exit_code=0)
        self._view = view

    def fault(self):
        return self._view


def _fault_view(harness="claude", rows=(WEEKLY,)):
    det, _ = _detector(harness)
    scan(det, _Screen(*rows), now=1_000_000.0)
    return det.view(now=1_000_000.0)


def _faulted(mgr, name, tmp_path, harness="claude"):
    s = _Faulted(name, tmp_path, harness, _fault_view(harness))
    mgr._sessions[name] = s
    return s


def test_the_fleet_route_lists_active_faults(mgr, tmp_path):
    s = _faulted(mgr, "f1", tmp_path)
    mgr._sessions["quiet"] = DeadSession(
        SessionDef(name="quiet", cwd=str(tmp_path)), exit_code=0
    )

    async def scenario(client):
        body = await (await client.get("/api/session-faults", headers=BEARER)).json()
        one = await (await client.get(
            "/api/session-faults?session=f1", headers=BEARER)).json()
        none = await (await client.get(
            "/api/session-faults?session=quiet", headers=BEARER)).json()
        return body, one, none

    body, one, none = _client(mgr, scenario)
    assert body["count"] == 1
    assert body["faults"][0]["session"] == "f1"
    assert body["faults"][0]["kind"] == "usage_limit"
    assert one["count"] == 1
    assert none["count"] == 0


def test_the_fleet_route_lists_a_paused_sessions_fault(mgr, tmp_path):
    """The row the dashboard could not draw before claunch-9djny.1: a session
    the daemon stopped on a usage limit, whose screen reading died with the
    process. It comes back from the pause record through the same route."""
    _pause_record("pz")
    mgr._sessions["pz"] = _paused_dead("pz", tmp_path)

    async def scenario(client):
        active = await (await client.get("/api/session-faults", headers=BEARER)).json()
        every = await (await client.get(
            "/api/session-faults?active=all", headers=BEARER)).json()
        return active, every

    active, every = _client(mgr, scenario)
    assert active["count"] == 1
    row = active["faults"][0]
    assert row["session"] == "pz"
    assert row["kind"] == "usage_limit"
    assert row["source"] == "pause-record"
    assert row["active"] is True
    assert every["count"] == 1


def test_the_fleet_route_carries_the_grade(mgr, tmp_path):
    """The rail's tooltip and the MCP tool both read this field off the row;
    a route that dropped it would say what is wrong on every row and never
    who can clear it."""
    mgr._sessions["f2"] = _Faulted(
        "f2", tmp_path, "claude", _fault_view(rows=AWAITING_NOTICE)
    )

    async def scenario(client):
        return await (await client.get(
            "/api/session-faults?session=f2", headers=BEARER)).json()

    body = _client(mgr, scenario)
    assert body["count"] == 1
    assert body["faults"][0]["kind"] == "awaiting_input"
    assert body["faults"][0]["resolved_by"] == "input"


def test_the_route_filters_by_kind_and_expired(mgr, tmp_path):
    s = _faulted(mgr, "f1", tmp_path)
    # An expired record stays readable with active=false, not with the
    # default filter.
    s._view["active"] = False

    async def scenario(client):
        active = await (await client.get(
            "/api/session-faults", headers=BEARER)).json()
        all_rows = await (await client.get(
            "/api/session-faults?active=all", headers=BEARER)).json()
        auth = await (await client.get(
            "/api/session-faults?active=all&kind=auth", headers=BEARER)).json()
        return active, all_rows, auth

    active, all_rows, auth = _client(mgr, scenario)
    assert active["count"] == 0
    assert all_rows["count"] == 1 and all_rows["faults"][0]["active"] is False
    assert auth["count"] == 0


def test_until_says_whether_the_harness_stated_it():
    """A reset read off the screen is ``until_stated``; a window the kind
    guessed is not (claunch-ijot0: only a stated reset is told to a person)."""
    det, _ = _detector()
    scan(det, _Screen(WEEKLY), now=1000.0)
    assert det.view(now=1000.0)["until_stated"] is True
    det, _ = _detector()
    scan(det, _Screen("You've hit your weekly limit"), now=1000.0)
    assert det.view(now=1000.0)["until_stated"] is False


def test_the_http_status_400_line_is_api_status_and_keeps_the_code():
    """claunch-czj7t: "API Error: HTTP Status 400 – Bad Request" puts the code
    after the words "HTTP Status", which the plain `API Error: <code>` entry
    does not read."""
    det, now = _detector()
    scan(det, _Screen("API Error: HTTP Status 400 – Bad Request"), now=now["t"])
    view = det.view()
    assert view["kind"] == "api_status"
    assert view["code"] == "400"


def test_the_402_line_is_usage_limit_and_keeps_the_code():
    """claunch-czj7t.1: a bare "API Error: 402" is the provider refusing the
    request until the balance is restored, not a generic api_status."""
    det, now = _detector()
    scan(det, _Screen("API Error: 402 Payment Required"), now=now["t"])
    view = det.view()
    assert view["kind"] == "usage_limit"
    assert view["code"] == "402"
