"""Is this session's settle done, waiting, or does it need someone?

improv-worker-v2's settle (claunch-qau1c) used to wake the session every three
minutes, ten times, to re-read the board with a turn of its own -- 31 turns and
~27.5M input tokens in one day, most of them re-reading a board nothing had
changed. This probe is that reading, run by the daemon as the settle wait's
``probe`` every 60 seconds. The session gets a turn only when the probe says it
has something to do.

What it reads, the same sources settle-check's prompt names:

- the board: every issue that is not closed/tombstone and that this session
  created or holds (``claunch beads list --all --limit 0 --json``; ``doc``
  issues are not work and are not counted), and each one's comments;
- this run's collections (``prs``, ``pending_tests``) and its stack side run;
- the daemon: this session's children, kill requests, adopt requests, the
  sessions that hold the remaining issues, and the child runs' gates
  (``claunch cflow2 status -t <child> --json``).

Each remaining item gets a mover -- who can move it -- and a class:

    0  settled: nothing remains (exceptions below count as settled)
    1  another live session (or the daemon) moves it: wait
    3  nobody can, or a person's gate holds it: go to the end question,
       the output lists each item with its mover and the person's command
    4  this session has something to do: wake it
    2  could not tell: a source this needs could not be read

Exit codes, as a ``wait`` probe reads them, are the class of the whole
reading. When classes mix the order is 4 > 2 > 1 > 3 > 0: an action of this
session wakes it whatever else is left; an unreadable source wakes it rather
than letting a guess end the wait (``2`` is "cannot tell", never folded into
waiting or into nobody); anything still waiting on a live session keeps the
wait; only when nothing else is left does nobody/person end it.

A wake that changed nothing does not wake again: when the previous reading
of this run returned 4 and this reading's output is the same, the session
already had its turn on exactly this state and nothing moved -- the reading
is 3 and goes to the end question, with that said in its output. A 2 is
never lowered this way: a source that stayed unreadable is still unreadable,
and the session it wakes measures by hand and ends the repeat itself
(settle-check's ``stall`` or ``settled``). The last reading is kept in
``$CLAUNCH_SCRATCH/settle-ready/<run>.json``. The engine hands every wait
probe both ``CLAUNCH_SCRATCH`` and ``CFLOW2_RUN`` (``cflow2/runtime._value_env``);
when either is empty there is no record, the output says so, and the bound
is settle-check's ``stall`` and the loop's ``max``. A person or a session
running this by hand has no ``CFLOW2_RUN`` in its shell, so it records
nothing; ``--no-record`` keeps a hand run with ``--run`` from moving the
daemon's "previous" reading.

Output: one verdict line, then one line per item in Korean,
``- <id>: <주체> — <상태·명령>``. The workflow carries it into the end
question's brief.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote

from .. import hold_until

#: Nothing remains.
SETTLED = 0
#: Only items another live session (or the daemon) moves remain.
WAITING = 1
#: A source could not be read.
CANNOT_TELL = 2
#: Only items nobody moves, or a person's gate holds, remain.
NOBODY = 3
#: This session has something to do.
ACT = 4

#: Precedence when an item set mixes classes (highest first).
PRECEDENCE = (ACT, CANNOT_TELL, WAITING, NOBODY, SETTLED)

#: Mover labels (the four classes settle-check names, claunch-2wneb).
MOVER_SELF = "이 세션"
MOVER_OTHER = "살아 있는 다른 세션"
MOVER_PERSON = "사람의 게이트"
MOVER_NONE = "없음"
MOVER_UNKNOWN = "판정 불가"

_DONE_STATUSES = ("closed", "tombstone")
#: Run statuses of a child v2 run stopped on a person.
_PERSON_RUN_STATUSES = ("waiting_approval", "halted", "waiting_selection")
_PR_URL = re.compile(r"https?://\S+?/pull/(\d+)")
_PR_NUM = re.compile(r"#(\d+)\b")
_BATCH_OF = re.compile(r"\(batch of ([A-Za-z0-9._-]+)\)")
_SELF_IMPROVE = re.compile(r"^SELF-IMPROVE REGISTERED @ [^:]*:\s*(.+)$", re.S)
_HOLD_LIFTED = hold_until.LIFTED


class Item:
    """One remaining thing and who moves it."""

    def __init__(self, ident: str, code: int, mover: str, note: str):
        self.ident = ident
        self.code = code
        self.mover = mover
        self.note = note

    def line(self) -> str:
        return f"- {self.ident}: {self.mover} — {self.note}"

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Item({self.ident!r}, {self.code}, {self.mover!r})"


# --- pure classification ----------------------------------------------------


def remaining_issues(issues: Iterable[Dict[str, Any]], me: str) -> List[Dict[str, Any]]:
    """The board rows settle counts: open, this session's, not ``doc``."""
    out = []
    for i in issues:
        if not isinstance(i, dict):
            continue
        if i.get("status") in _DONE_STATUSES:
            continue
        if me not in (i.get("created_by"), i.get("assignee")):
            continue
        if i.get("issue_type") == "doc":
            continue
        out.append(i)
    return out


def _text(c: Dict[str, Any]) -> str:
    return str(c.get("text") or c.get("body") or "").strip()


def _by(c: Dict[str, Any]) -> str:
    return str(c.get("author") or "")


def _until_holds(comments: List[Dict[str, Any]]) -> List[hold_until.Hold]:
    """The ``HOLD-UNTIL`` markers no ``CLEARED: hold @ <tip>`` has released
    (claunch-wq4z6). ``startswith("HOLD:")`` does not match them, so the two
    hold readers below add them explicitly."""
    return [h for h in hold_until.unresolved(comments) if h.kind == hold_until.UNTIL]


def leader_hold(comments: List[Dict[str, Any]], me: str) -> bool:
    """A ``HOLD:`` or an unreleased ``HOLD-UNTIL`` written by someone other
    than this session, not lifted by a later comment."""
    held = False
    for c in comments:
        t = _text(c)
        if t.startswith("HOLD:") and _by(c) and _by(c) != me:
            held = True
        elif held and t.upper().startswith(_HOLD_LIFTED):
            held = False
    return held or any(h.author and h.author != me for h in _until_holds(comments))


def own_hold(comments: List[Dict[str, Any]], me: str) -> bool:
    """This session's own ``HOLD:``, or its own unreleased ``HOLD-UNTIL``."""
    return (any(_text(c).startswith("HOLD:") and _by(c) == me for c in comments)
            or any(h.author == me for h in _until_holds(comments)))


def _has(comments: List[Dict[str, Any]], prefix: str, me: Optional[str] = None) -> bool:
    return any(_text(c).startswith(prefix) and (me is None or _by(c) == me)
               for c in comments)


def pr_refs(comments: List[Dict[str, Any]], me: str) -> Tuple[List[str], Optional[str]]:
    """(PR numbers named in this session's ``PR SUBMITTED @`` markers, the
    main issue a ``(batch of <id>)`` marker points at)."""
    nums: List[str] = []
    batch = None
    for c in comments:
        t = _text(c)
        if not t.startswith("PR SUBMITTED @") or _by(c) != me:
            continue
        m = _BATCH_OF.search(t)
        if m:
            batch = m.group(1)
        nums += _PR_URL.findall(t) or _PR_NUM.findall(t)
    return nums, batch


def registered_self_improve(comments_by_issue: Dict[str, List[Dict[str, Any]]],
                            me: str) -> set:
    """Ids this session's ``SELF-IMPROVE REGISTERED @`` comments carry."""
    out: set = set()
    for comments in comments_by_issue.values():
        for c in comments or []:
            if _by(c) != me:
                continue
            m = _SELF_IMPROVE.match(_text(c))
            if m:
                out |= {x.strip() for x in re.split(r"[,\s]+", m.group(1)) if x.strip()}
    return out


#: A ``sessions`` value for a session the daemon has no record of.
MISSING: Dict[str, Any] = {"missing": True}


def _missing(info: Any) -> bool:
    return isinstance(info, dict) and info.get("missing") is True


def _alive(info: Optional[Dict[str, Any]]) -> Optional[bool]:
    """True live, False gone, None unknown. A session the daemon has no
    record of (:data:`MISSING`) is gone, the same as an exited one."""
    if _missing(info):
        return False
    if not isinstance(info, dict) or "status" not in info:
        return None
    status = str(info.get("status") or "")
    if info.get("held_at"):
        return True  # a held session's run is live (claunch-7vf2z)
    return not (status.startswith("exited") or info.get("exited_at"))


def classify_issue(issue: Dict[str, Any], comments: Optional[List[Dict[str, Any]]],
                   me: str, *, prs: List[Dict[str, Any]],
                   comments_by_issue: Dict[str, Optional[List[Dict[str, Any]]]],
                   self_improve: set, sessions: Dict[str, Optional[Dict[str, Any]]],
                   parent: Optional[str]) -> Optional[Item]:
    """One board row's item, or None when it counts as settled."""
    ident = str(issue.get("id") or "?")
    status = str(issue.get("status") or "")
    assignee = issue.get("assignee") or None
    labels = set(issue.get("labels") or [])
    if comments is None:
        return Item(ident, CANNOT_TELL, MOVER_UNKNOWN, "코멘트를 읽지 못했다")
    if leader_hold(comments, me):
        return None
    if "self-improve" in labels and not assignee and ident in self_improve:
        return None
    if status == "in_review" and assignee in (None, me):
        nums, batch = pr_refs(comments, me)
        if batch and not nums:
            main = comments_by_issue.get(batch)
            if main is None:
                return Item(ident, CANNOT_TELL, MOVER_UNKNOWN,
                            f"배치 주 이슈 {batch}의 코멘트를 읽지 못했다")
            nums, _ = pr_refs(main, me)
        run_prs = {str(p.get("number")) for p in prs if isinstance(p, dict)}
        if nums and run_prs & set(nums):
            return None
    if _has(comments, "TESTS PENDING @"):
        return Item(ident, WAITING, "데몬", "TESTS PENDING — 표적 실행의 green 기록과 착지를 기다린다")
    if assignee == me:
        if status == "in_progress" and own_hold(comments, me):
            if not _has(comments, "HOLD CONFIRM REQUESTED:", me):
                return Item(ident, ACT, MOVER_SELF,
                            "이 세션의 HOLD — 상위에게 HOLD 확인 ask를 보내고 "
                            "`HOLD CONFIRM REQUESTED:` 코멘트를 남긴다")
            live = _alive(sessions.get(parent)) if parent else False
            if live is None:
                return Item(ident, CANNOT_TELL, MOVER_UNKNOWN, f"상위 {parent}의 상태를 읽지 못했다")
            if live:
                return Item(ident, WAITING, MOVER_OTHER,
                            f"HOLD 확인을 상위 {parent}에게 요청했다 — 답을 기다린다")
            return Item(ident, NOBODY, MOVER_NONE,
                        f"HOLD 확인을 요청했으나 상위 {parent or '(없음)'}가 종료됐다 — "
                        f"사람이 `claunch beads comments add {ident} \"HOLD: ...\"` 또는 배정")
        if status in ("open", "in_ready"):
            return Item(ident, ACT, MOVER_SELF,
                        f"이 세션에 배정된 {status} 일감 — queue-recheck의 done 규칙"
                        "(unqueue, `UNQUEUED:`, 상위에게 pool ask)을 적용한다")
        if status == "in_review":
            return Item(ident, NOBODY, MOVER_PERSON,
                        "in_review이나 이 런의 prs에 실린 PR 마커가 없다 — "
                        "사람이 PR을 처분하고 이슈를 닫는다")
        return Item(ident, ACT, MOVER_SELF, f"이 세션이 쥔 {status or '?'} 일감")
    if assignee:
        live = _alive(sessions.get(assignee))
        if live is None:
            return Item(ident, CANNOT_TELL, MOVER_UNKNOWN, f"assignee {assignee}의 상태를 읽지 못했다")
        if live:
            return Item(ident, WAITING, MOVER_OTHER, f"assignee {assignee}(살아 있음)가 닫기를 기다린다")
        gone = ("데몬에 기록이 없다" if _missing(sessions.get(assignee)) else "종료됐다")
        return Item(ident, NOBODY, MOVER_NONE,
                    f"assignee {assignee}가 {gone} — 보드에 남아 다음 adoption이 이어받는다")
    if {"user", "verify"} <= labels:
        return Item(ident, NOBODY, MOVER_PERSON,
                    f"assignee 없음, 라벨 user·verify — 사용자가 확인한 뒤 `claunch beads close {ident}`")
    return Item(ident, NOBODY, MOVER_NONE,
                "assignee 없음 — pool에 open으로 남아 다음 adoption이 이어받는다")


def classify_child(child: Dict[str, Any], *, me: str,
                   kill_requests: Optional[List[Dict[str, Any]]],
                   adopt_requests: Optional[List[Dict[str, Any]]],
                   child_run: Optional[Dict[str, Any]], stack_live: Optional[bool]) -> Optional[Item]:
    """One live, non-reviewer, non-quick-fork child's item."""
    name = str(child.get("name") or "?")
    ident = f"자식 {name}"
    if kill_requests is None:
        return Item(ident, CANNOT_TELL, MOVER_UNKNOWN, "kill 요청 목록을 읽지 못했다")
    for r in kill_requests:
        if r.get("target") == name and r.get("session") == me:
            return Item(ident, NOBODY, MOVER_PERSON,
                        f"kill 요청 {r.get('id')} 미승인 — 대시보드의 kill 요청 카드에서 답한다")
    if isinstance(child_run, dict) and child_run.get("status") in _PERSON_RUN_STATUSES:
        active = ",".join(child_run.get("active") or []) or "?"
        reason = child_run.get("reason") or child_run.get("status")
        cmd = (f"`claunch cflow2 extend {active} -t {name}`" if reason == "loop_limit"
               else f"`claunch cflow2 status -t {name}`로 질문을 보고 대시보드나 "
                    f"`claunch cflow2 approve {active} -t {name}`로 답한다")
        return Item(ident, NOBODY, MOVER_PERSON, f"자식 런이 {active}({reason})에서 사람을 기다린다 — {cmd}")
    if stack_live is None:
        return Item(ident, CANNOT_TELL, MOVER_UNKNOWN, "stack side 런을 읽지 못했다")
    if stack_live:
        return Item(ident, ACT, MOVER_SELF, "stack side 런이 서 있다 — 착지 요청을 처리하거나 seal을 고른다")
    if adopt_requests is None:
        return Item(ident, CANNOT_TELL, MOVER_UNKNOWN, "adopt 요청 목록을 읽지 못했다")
    for r in adopt_requests:
        if r.get("target") == name:
            return Item(ident, NOBODY, MOVER_PERSON,
                        f"{r.get('session')}의 adopt 요청 {r.get('id')} 미승인 — 대시보드의 adopt 카드에서 답한다")
    return Item(ident, ACT, MOVER_SELF, "stack 없이 살아 있는 자식 — 리더에게 adopt(reparent) ask를 보낸다")


def classify(facts: Dict[str, Any]) -> Tuple[int, List[Item], List[str]]:
    """(exit code, items, notes) for one reading. ``facts`` keys are what
    :func:`gather` collects; a value of None means that source could not be
    read."""
    me = facts["session"]
    items: List[Item] = []
    notes: List[str] = []
    issues = facts.get("issues")
    if issues is None:
        items.append(Item("보드", CANNOT_TELL, MOVER_UNKNOWN, facts.get("issues_error") or "보드를 읽지 못했다"))
        issues = []
    prs = facts.get("prs")
    pending = facts.get("pending_tests")
    if prs is None or pending is None:
        items.append(Item("런", CANNOT_TELL, MOVER_UNKNOWN, "런의 collections를 읽지 못했다"))
    comments_by_issue = facts.get("comments") or {}
    self_improve = registered_self_improve(
        {k: v for k, v in comments_by_issue.items() if v}, me)
    for issue in remaining_issues(issues, me):
        item = classify_issue(
            issue, comments_by_issue.get(str(issue.get("id"))), me, prs=prs or [],
            comments_by_issue=comments_by_issue, self_improve=self_improve,
            sessions=facts.get("sessions") or {}, parent=facts.get("parent"))
        if item is not None:
            items.append(item)
    for p in pending or []:
        if isinstance(p, dict) and p.get("status") not in ("landed", "dropped", "skipped"):
            items.append(Item(f"pending_tests {p.get('branch')}", WAITING, "데몬",
                              f"표적 실행 {p.get('status') or '?'} — 판정을 기다린다"))
    children = facts.get("children")
    if children is None:
        items.append(Item("자식", CANNOT_TELL, MOVER_UNKNOWN, "자식 목록을 읽지 못했다"))
        children = []
    reviewers = facts.get("reviewers")
    live_children = [c for c in children if isinstance(c, dict)
                     and not c.get("quick_fork_of")
                     and (not str(c.get("status") or "").startswith("exited") or c.get("held"))]
    if live_children and reviewers is None:
        # A reviewer the daemon ends would read as a stack-less child and
        # wake the session: without the roles, no child is classified.
        items.append(Item("자식", CANNOT_TELL, MOVER_UNKNOWN, "자식의 메시 역할(리뷰어 여부)을 읽지 못했다"))
        live_children = []
    for c in live_children:
        if c.get("name") in (reviewers or ()):
            continue  # the daemon ends reviewers (claunch-5aysr)
        item = classify_child(c, me=me, kill_requests=facts.get("kill_requests"),
                              adopt_requests=facts.get("adopt_requests"),
                              child_run=(facts.get("child_runs") or {}).get(c.get("name")),
                              stack_live=facts.get("stack_live"))
        if item is not None:
            items.append(item)
    if not live_children and facts.get("stack_live"):
        items.append(Item("stack", ACT, MOVER_SELF, "stack side 런이 서 있다 — seal을 고른다"))
    codes = {i.code for i in items}
    code = next((c for c in PRECEDENCE if c in codes), SETTLED)
    return code, items, notes


_VERDICT = {
    SETTLED: "settled: 남은 항목 없음",
    WAITING: "waiting: 살아 있는 다른 세션(또는 데몬)이 옮길 항목만 남았다",
    NOBODY: "nobody: 옮길 주체가 없거나 사람의 게이트만 남았다 — 종료 질문으로",
    ACT: "act: 이 세션이 할 일이 있다",
    CANNOT_TELL: "cannot tell: 읽지 못한 원천이 있다",
}


def render(code: int, items: List[Item], notes: List[str]) -> str:
    lines = [_VERDICT[code]] + notes + [i.line() for i in items]
    return "\n".join(lines)


#: The line a reading carries when it has no record to compare with.
NO_RECORD = ("반복 억제 기록 없음(CLAUNCH_SCRATCH 또는 런 id가 비어 있다) — 이 출력이 직전 "
             "깨움과 같아도 다시 깨운다. 처리할 것이 없으면 settle-check에서 stall을 고른다")


def suppress_repeat(code: int, output: str, last: Optional[Dict[str, Any]]) -> Tuple[int, str]:
    """A wake on a state the session already woke on, with nothing moved
    since, becomes 3 (claunch-qau1c, parent review point 1). Only a 4: a 2
    stays a 2 (review m-0ed68f8a point 2)."""
    if code == ACT and isinstance(last, dict) \
            and last.get("code") == ACT and last.get("output") == output:
        note = ("직전 깨움과 같은 상태다 — 세션이 한 번 처리한 뒤에도 바뀐 것이 없어 "
                "다시 깨우지 않고 종료 질문으로 보낸다")
        head, _, rest = output.partition("\n")
        return NOBODY, "\n".join(x for x in (_VERDICT[NOBODY], note, head, rest) if x)
    return code, output


# --- gathering ----------------------------------------------------------------


def _run_json(argv: List[str], cwd: Optional[str] = None) -> Tuple[Any, str]:
    """A child's JSON answer, or ``(None, why not)``.

    The encoding is named (claunch-07ob8): without it ``text=True`` decodes with
    the platform's preferred encoding -- cp949 on this machine -- so a child
    answering UTF-8 (``claunch beads list --all --json`` does) kills the reader
    thread. ``p.stdout`` is then ``None``, and ``json.loads(None)`` raised
    TypeError, which ``except ValueError`` did not catch: the gate died with a
    traceback and exit 1, the same value as WAITING, so the settle probe read a
    crash as "still waiting" and burned its whole cap.

    ``errors`` stays strict on purpose. ``errors="replace"`` would turn the bad
    bytes into U+FFFD and let a *parsed but wrong* object through -- a verdict
    built on corrupted ids is worse than no verdict (claunch-gds6-...-ja5ih:
    "a verdict that disappears is safer than one that is red for the wrong
    reason"). Undecodable output is a read that failed, and the gate has a word
    for that: CANNOT_TELL."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=60, cwd=cwd,
                           encoding="utf-8")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)
    except UnicodeDecodeError as exc:
        # POSIX: communicate() decodes on the calling thread, so the error
        # surfaces here. Windows: a reader thread dies instead and p.stdout is
        # None (handled below). Both fold to the same failed read
        # (claunch-9n4lq).
        return None, f"stdout을 utf-8로 디코드하지 못했다: {exc}"
    if p.stdout is None:
        # The reader thread died decoding the child's output; its exception is
        # gone with it, so the reason has to be assembled here. The child's own
        # stderr and its exit code are the only traces left.
        why = p.stderr.strip().splitlines()[-1:][0] if p.stderr and p.stderr.strip() else ""
        head = "stdout을 utf-8로 디코드하지 못했다"
        if p.returncode != 0:
            head += f" (exit {p.returncode})"
        return None, f"{head}: {why}" if why else head
    if p.returncode != 0:
        return None, (p.stderr or p.stdout).strip()[:300] or f"exit {p.returncode}"
    try:
        return json.loads(p.stdout), ""
    except ValueError as exc:
        return None, f"not JSON: {exc}"
    except TypeError as exc:  # defence in depth: stdout is not None here
        return None, f"no text to parse: {exc}"


def _get(client, path: str) -> Any:
    try:
        return client.get(path)
    except Exception:  # noqa: BLE001 - every failure is "cannot tell"
        return None


def _no_record(exc: Exception) -> bool:
    """Did the daemon answer that it has no such session? It does so with 400
    ``no session named '<name>'`` (``manager.get``'s ManagerError through the
    API's error middleware); a 404 is read the same way. An unreachable
    daemon, a timeout, a 5xx or any other refusal is not an answer about the
    session (claunch-qau1c.1)."""
    status = getattr(exc, "status", None)
    return status == 404 or (status == 400 and "no session named" in str(exc))


def _get_session(client, name: str) -> Any:
    """The daemon's record of ``name``; :data:`MISSING` when the daemon says it
    has none, None when it could not be read."""
    try:
        return client.get(f"/api/sessions/{quote(name, safe='')}")
    except Exception as exc:  # noqa: BLE001 - everything else is "cannot tell"
        return dict(MISSING) if _no_record(exc) else None


#: Issues per ``beads show --include-comments`` call. One call per issue took
#: 1.0-1.5 s on the board this was measured on, so 40-60 remaining issues
#: reached the engine's 60 s probe limit; one call for 20 issues took 6.5 s
#: (claunch-qau1c.2).
COMMENTS_CHUNK = 50


def read_comments(ids: List[str], run_json: Callable[..., Tuple[Any, str]]
                  ) -> Dict[str, Optional[List[Dict[str, Any]]]]:
    """Each issue's comments, None where they could not be read.

    Read in chunks with ``beads show <ids> --json --include-comments``. A row
    with no ``comments`` key and a ``comment_count`` of 0 has none; a row the
    batch left out, or whose comments it did not carry, or a chunk whose call
    failed, is read on its own with ``beads comments <id> --json``."""
    out: Dict[str, Optional[List[Dict[str, Any]]]] = {}
    for at in range(0, len(ids), COMMENTS_CHUNK):
        chunk = ids[at:at + COMMENTS_CHUNK]
        got, _ = run_json(["claunch", "beads", "show", *chunk, "--json", "--include-comments"])
        for row in got if isinstance(got, list) else []:
            ident = str(row.get("id")) if isinstance(row, dict) else ""
            if ident not in chunk:
                continue
            if isinstance(row.get("comments"), list):
                out[ident] = row["comments"]
            elif row.get("comment_count") == 0:
                out[ident] = []
    for ident in ids:
        if ident not in out:
            got, _ = run_json(["claunch", "beads", "comments", ident, "--json"])
            out[ident] = got if isinstance(got, list) else None
    return out


def gather(session: str, scope: str, cwd: str, client=None,
           run_json: Callable[..., Tuple[Any, str]] = _run_json) -> Dict[str, Any]:
    """Every source :func:`classify` reads. A source that fails is None."""
    facts: Dict[str, Any] = {"session": session}
    board, err = run_json(["claunch", "beads", "list", "--all", "--limit", "0", "--json"])
    if isinstance(board, dict):
        board = board.get("issues")
    if isinstance(board, list):
        facts["issues"] = board
    else:
        facts["issues"], facts["issues_error"] = None, f"보드를 읽지 못했다: {err or 'unexpected shape'}"
    remaining = remaining_issues(facts["issues"] or [], session)
    comments = read_comments([str(i.get("id")) for i in remaining], run_json)
    # batch markers name a main issue that may not be ours to list
    mains = []
    for cs in list(comments.values()):
        _, batch = pr_refs(cs or [], session)
        if batch and batch not in comments and batch not in mains:
            mains.append(batch)
    comments.update(read_comments(mains, run_json))
    facts["comments"] = comments

    state = None
    try:
        from ..cflow2 import runtime, store

        main = store.main_scope(scope)
        state = store.RunStore(cwd, main).load_state()
        facts["stack_live"] = bool(runtime.side_info(cwd, main, "stack").get("live"))
    except Exception:  # noqa: BLE001
        facts["stack_live"] = None
    cols = (state or {}).get("collections") if isinstance(state, dict) else None
    if isinstance(cols, dict):
        facts["prs"] = list((cols.get("prs") or {}).get("items") or [])
        facts["pending_tests"] = list((cols.get("pending_tests") or {}).get("items") or [])
    else:
        facts["prs"] = facts["pending_tests"] = None
    mesh = (state or {}).get("mesh") if isinstance(state, dict) else None

    if client is None:
        try:
            from .. import daemon_client

            client = daemon_client.connect()
        except Exception:  # noqa: BLE001
            client = None
    if client is None:
        facts.update(children=None, kill_requests=None, adopt_requests=None,
                     sessions={}, reviewers=None)
        return facts
    me_rec = _get(client, f"/api/sessions/{quote(session, safe='')}")
    parent = me_rec.get("parent") if isinstance(me_rec, dict) else None
    facts["parent"] = parent
    kids = _get(client, f"/api/sessions/{quote(session, safe='')}/children")
    facts["children"] = kids.get("children") if isinstance(kids, dict) else None
    kr = _get(client, "/api/kill-requests")
    facts["kill_requests"] = kr.get("requests") if isinstance(kr, dict) else None
    ar = _get(client, "/api/adopt-requests")
    facts["adopt_requests"] = ar.get("requests") if isinstance(ar, dict) else None
    names = {i.get("assignee") for i in remaining if i.get("assignee") not in (None, "", session)}
    if parent:
        names.add(parent)
    facts["sessions"] = {n: _get_session(client, n) for n in names}
    live = [c for c in facts["children"] or [] if isinstance(c, dict)
            and not c.get("quick_fork_of")
            and (not str(c.get("status") or "").startswith("exited") or c.get("held"))]
    facts["reviewers"] = set()
    facts["child_runs"] = {}
    if live:
        if mesh:
            m = _get(client, f"/api/mesh/{quote(str(mesh), safe='')}/members")
            if isinstance(m, dict):
                facts["reviewers"] = {
                    r.get("session") for r in m.get("members") or []
                    if "reviewer" in ([r.get("role")] + list(r.get("roles") or []))}
            else:
                facts["reviewers"] = None
        for c in live:
            got, _ = run_json(["claunch", "cflow2", "status", "-t", str(c.get("name")), "--json"])
            if isinstance(got, dict):
                facts["child_runs"][c.get("name")] = got
    return facts


# --- the repeat record ----------------------------------------------------------


def _record_path(run: str) -> Optional[Path]:
    scratch = os.environ.get("CLAUNCH_SCRATCH")
    if not scratch or not run:
        return None
    return Path(scratch) / "settle-ready" / f"{re.sub(r'[^A-Za-z0-9._-]', '_', run)}.json"


def _load_last(path: Optional[Path]) -> Optional[Dict[str, Any]]:
    if path is None:
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _save_last(path: Optional[Path], code: int, output: str) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"code": code, "output": output}, ensure_ascii=False),
                        encoding="utf-8")
    except OSError:
        pass


def _emit(text: str, code: int, run: str = "") -> None:
    """Write the verdict so a console that cannot encode it does not turn the
    verdict into exit 1 (claunch-07ob8).

    Measured on this machine: the verdict carries an em dash (:111
    ``Item.render``) and the console is cp949, so ``print`` raised
    UnicodeEncodeError and the process exited 1 -- the value of WAITING, which
    the settle probe reads as "still waiting". A crash on the way *out* of the
    gate costs the same 1800 s cap as a crash on the way in.

    The exit code is the gate's verdict and is never changed here. What changes
    is only how that verdict is delivered: the console is switched to utf-8 for
    this process if it can be, then stderr is tried, and if no stream can carry
    the text an ASCII line says so -- losing the verdict is worse than losing
    its prose. The full text goes to the record directory when there is one."""
    for stream in (sys.stdout, sys.stderr):
        try:
            print(text, file=stream)
            return
        except UnicodeEncodeError:
            pass
        try:
            stream.reconfigure(encoding="utf-8")
            print(text, file=stream)
            return
        except (AttributeError, ValueError, OSError, UnicodeEncodeError):
            pass
    where = ""
    path = _record_path(run)
    if path is not None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            saved = path.with_suffix(".output.txt")
            saved.write_text(text, encoding="utf-8")
            where = f"; full text at {saved}"
        except OSError:
            where = "; full text not preserved"
    else:
        where = "; full text not preserved"
    line = f"verdict {code}: output encoding failed{where}"
    try:
        print(line, file=sys.stderr)
    except (UnicodeEncodeError, ValueError):
        pass


def main(argv: Optional[List[str]] = None, *, client=None,
         run_json: Callable[..., Tuple[Any, str]] = _run_json) -> int:
    ap = argparse.ArgumentParser(prog="settle_ready", description=__doc__.split("\n", 1)[0])
    ap.add_argument("--session", default=os.environ.get("CLAUNCH_SESSION", ""))
    ap.add_argument("--scope", default=os.environ.get("CFLOW2_SCOPE", ""))
    ap.add_argument("--run", default=os.environ.get("CFLOW2_RUN", ""))
    ap.add_argument("--cwd", default=os.getcwd())
    ap.add_argument("--no-record", action="store_true",
                    help="read only: neither read nor write the run's last reading")
    args = ap.parse_args(argv)
    if not args.session:
        print("cannot tell: no session (CLAUNCH_SESSION is unset)")
        return CANNOT_TELL
    facts = gather(args.session, args.scope or args.session, args.cwd, client=client,
                   run_json=run_json)
    code, items, notes = classify(facts)
    output = render(code, items, notes)
    if args.no_record:
        _emit(output, code, args.run)
        return code
    path = _record_path(args.run)
    final, shown = suppress_repeat(code, output, _load_last(path))
    _save_last(path, code, output)
    if path is None and final == ACT:
        shown = f"{shown}\n{NO_RECORD}"
    _emit(shown, final, args.run)
    return final


if __name__ == "__main__":
    sys.exit(main())
