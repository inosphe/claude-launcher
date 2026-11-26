"""What changed in the checkout a quick-fork shares with its origin, read
before the merge press goes through (claunch-fnu6g.5, plan G0).

A quick-fork stands in its origin's directory (``spawn.check`` refuses
``fork`` with ``worktree``), so whatever it committed, and any branch it
switched to, is in the origin's checkout the moment the copy ends. The merge
press is the last point a person looks at the copy, so the daemon reads the
checkout there and the web UI shows what it found before it goes on.

Two halves:

* :func:`fork_point` reads where the checkout stands, at fork time. The
  quick-fork route writes the answer onto the copy's record
  (``SessionDef.forked_branch`` / ``forked_head``).
* :func:`check` compares the checkout now against that record: commits in
  ``<forked_head>..HEAD`` split by the ``Claunch-Session`` trailer (the
  copy's own and everyone else's), whether the recorded commit is still in
  the history, whether the branch changed, and uncommitted changes. The
  uncommitted changes cannot be attributed: origin and copy write the same
  tree, so the answer says how many there are and nothing about whose.

Nothing here writes. Every press asks again: the second press ends the copy
at once, so an answer read at the first press may be stale by then. The
answer carries the HEAD it read (``head``) for the same reason.
"""

from __future__ import annotations

import subprocess
from typing import Dict, List, Optional, Tuple

from ..session_commits import SESSION_TRAILER

#: Seconds per git call. The check sits on a press, so a slow repository
#: costs a slow popup and never a hung one.
TIMEOUT = 10

#: How many commits / changed paths the answer lists by name. The counts are
#: always whole.
SAMPLE = 10

#: The reason a fork without a record gives, shown as is in the popup.
NO_RECORD = "fork 시점 기록 없음, 검사 생략"

_RS = "\x1e"
_FS = "\x1f"


def _git(cwd: str, *args: str) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, *args], capture_output=True, text=True,
            timeout=TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def fork_point(cwd: str) -> Tuple[Optional[str], Optional[str]]:
    """``(branch, head)`` of the checkout at ``cwd`` now.

    ``branch`` is ``None`` for a detached HEAD; both are ``None`` when
    ``cwd`` is not a git checkout (or git did not answer), which leaves the
    fork without a record."""
    if not cwd:
        return None, None
    head = (_git(cwd, "rev-parse", "--verify", "HEAD") or "").strip()
    if not head:
        return None, None
    branch = (_git(cwd, "symbolic-ref", "--quiet", "--short", "HEAD") or "").strip()
    return (branch or None), head


def _first_line(value: str) -> str:
    for line in value.splitlines():
        if line.strip():
            return line.strip()
    return ""


def _commits(cwd: str, base: str, fork: str) -> Optional[Tuple[List[dict], List[dict]]]:
    out = _git(
        cwd, "log", f"{base}..HEAD",
        f"--format=%H{_FS}%h{_FS}%s{_FS}%(trailers:key={SESSION_TRAILER},valueonly){_RS}",
    )
    if out is None:
        return None
    mine: List[dict] = []
    other: List[dict] = []
    for record in out.split(_RS):
        record = record.strip("\n")
        if not record:
            continue
        fields = record.split(_FS)
        if len(fields) < 4:
            continue
        sha, short, subject, stamped = fields[:4]
        session = _first_line(stamped)
        row = {"sha": sha, "short": short, "subject": subject}
        if session:
            row["session"] = session
        # Exact, as in session_commits: s19 does not own s191's commits.
        (mine if session == fork else other).append(row)
    return mine, other


def _dirty(cwd: str) -> Optional[Dict[str, object]]:
    out = _git(cwd, "status", "--porcelain", "--untracked-files=all")
    if out is None:
        return None
    paths = [line[3:] for line in out.splitlines() if len(line) > 3]
    return {"count": len(paths), "sample": paths[:SAMPLE]}


def _counted(rows: List[dict]) -> Dict[str, object]:
    return {"count": len(rows), "sample": rows[:SAMPLE]}


def check(sdef) -> Dict[str, object]:
    """The pre-merge reading for the quick-fork ``sdef`` (a SessionDef).

    ``checked`` is false when there is nothing to compare against -- the
    fork has no record, or its directory is not a checkout git can read --
    and ``reason`` says which. ``findings`` is true when any of the
    comparisons found something a person should see before merging: the
    copy's commits, other commits in the range, a history that no longer
    contains the recorded commit, a changed branch, uncommitted changes.
    """
    name = str(getattr(sdef, "name", "") or "")
    cwd = str(getattr(sdef, "cwd", "") or "")
    forked_head = getattr(sdef, "forked_head", None)
    forked_branch = getattr(sdef, "forked_branch", None)
    out: Dict[str, object] = {
        "session": name,
        "cwd": cwd,
        "forked_branch": forked_branch,
        "forked_head": forked_head,
    }
    if not forked_head:
        return {**out, "checked": False, "reason": NO_RECORD, "findings": False}
    branch, head = fork_point(cwd)
    if not head:
        return {
            **out, "checked": False, "findings": False,
            "reason": f"{cwd or '(작업 디렉터리 없음)'}에서 git 상태를 읽지 못함, 검사 생략",
        }
    continuous = _git(cwd, "merge-base", "--is-ancestor", forked_head, "HEAD") is not None
    fork_commits: List[dict] = []
    other_commits: List[dict] = []
    if continuous:
        split = _commits(cwd, forked_head, name)
        if split is not None:
            fork_commits, other_commits = split
    dirty = _dirty(cwd) or {"count": 0, "sample": []}
    branch_changed = branch != forked_branch
    findings = bool(
        fork_commits or other_commits or not continuous or branch_changed
        or dirty["count"]
    )
    return {
        **out,
        "checked": True,
        "reason": "",
        "branch": branch,
        "head": head,
        "branch_changed": branch_changed,
        "continuous": continuous,
        "fork_commits": _counted(fork_commits),
        "other_commits": _counted(other_commits),
        "dirty": dirty,
        "findings": findings,
    }


def summary_lines(result: Dict[str, object]) -> List[str]:
    """The reading as short Korean lines: the popup's body and the line a
    self-merge adds to the merge block. Facts only -- the uncommitted
    changes are not attributed to anyone."""
    if not result.get("checked"):
        return [str(result.get("reason") or NO_RECORD)]
    lines: List[str] = []
    fb = result.get("forked_branch") or "(detached)"
    if not result.get("continuous"):
        lines.append(
            f"기록 시점과 이어지지 않음: fork 시점 커밋 {str(result.get('forked_head'))[:12]}이 "
            f"지금 HEAD {str(result.get('head'))[:12]}의 조상이 아님(reset·rebase)"
        )
    if result.get("branch_changed"):
        lines.append(f"원본 트리 브랜치 변경: {fb} → {result.get('branch') or '(detached)'}")
    fc = result.get("fork_commits") or {}
    if fc.get("count"):
        lines.append(f"복사본({result.get('session')})이 만든 커밋 {fc['count']}개: " + ", ".join(
            f"{c['short']} {c['subject']}" for c in fc.get("sample") or []))
    oc = result.get("other_commits") or {}
    if oc.get("count"):
        lines.append(f"fork 뒤 기타 커밋 {oc['count']}개(원본 세션·사람 등): " + ", ".join(
            f"{c['short']} {c['subject']}" for c in oc.get("sample") or []))
    dirty = result.get("dirty") or {}
    if dirty.get("count"):
        lines.append(
            f"원본 트리에 커밋되지 않은 변경 {dirty['count']}개(작성자 구분 불가): "
            + ", ".join(dirty.get("sample") or [])
        )
    if not lines:
        lines.append("fork 뒤 변경 없음")
    return lines
