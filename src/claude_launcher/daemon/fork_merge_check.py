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

Nothing here reads or writes on its own. Every press asks again: the
second press ends the copy at once, so an answer read at the first press may
be stale by then. The answer carries the HEAD it read (``head``) for the
same reason.

G1 (claunch-fnu6g.6) adds the disposition. The press pins the range
``<forked_head>..<HEAD>`` onto the pending request, and the daemon applies
that range when the copy completes (or when the second press kills it): a
forced merge into the origin's branch, an archive-and-leave, or nothing at
all with a message to the target. The forced merge is plumbing
(``merge-tree --write-tree`` + ``commit-tree`` + ``update-ref``) so it never
touches a checkout it does not own, and it runs only under the five guards
below. An archive is a commit object built with a temporary index -- never
``git stash``, which would rewrite the shared checkout's index and is not
recoverable as a named ref.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from typing import Dict, List, Optional, Tuple

from ..session_commits import SESSION_TRAILER
from . import paths

#: Seconds per git call. The check sits on a press, so a slow repository
#: costs a slow popup and never a hung one.
TIMEOUT = 10

#: The three dispatches a merge press may choose for the copy's commits.
MERGE = "merge"
MESSAGE = "message"
DISCARD = "discard"
DISPATCHES = (MERGE, MESSAGE, DISCARD)

#: "Nothing to dispatch": the press had uncommitted changes but no commits
#: its origin's branch lacks, so it only archived the working tree and went
#: on. Kept apart from the three so the daemon never records a merge nobody
#: asked for.
NONE = "none"
ACTIONS = DISPATCHES + (NONE,)

#: Where an archive lands. `refs/claunch/discarded/<session>/<time>`, made
#: and never collected here: the retention period is a person's decision
#: (followup f-ref-retention).
DISCARDED_NS = "refs/claunch/discarded"

#: The identity the archive's commit object is written with. The daemon
#: process may have no git identity at all (the delayed sweep hit the same
#: wall, claunch-bgya6), and an archive that fails on identity is one the
#: person was told they had.
_IDENTITY = {
    "GIT_AUTHOR_NAME": "claunch daemon",
    "GIT_AUTHOR_EMAIL": "daemon@claunch.invalid",
    "GIT_COMMITTER_NAME": "claunch daemon",
    "GIT_COMMITTER_EMAIL": "daemon@claunch.invalid",
}

#: How many commits / changed paths the answer lists by name. The counts are
#: always whole.
SAMPLE = 10

#: The reason a fork without a record gives, shown as is in the popup.
NO_RECORD = "fork 시점 기록 없음, 검사 생략"


class ArchiveError(Exception):
    """An archive (``refs/claunch/discarded/``) that git could not build.
    Raised instead of returning a half-made ref: the person was told the
    work is preserved, so a silent failure is worse than the refusal."""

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


def _run(cwd: str, *args: str, env: Optional[Dict[str, str]] = None
         ) -> Tuple[int, str, str]:
    """``(code, stdout, stderr)`` of one git call; ``(-1, "", reason)`` when
    it could not run at all. The archive and the merge need the nonzero exit
    codes (a conflict is 1), which :func:`_git` flattens away."""
    full = dict(os.environ)
    full.update(env or {})
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, *args], capture_output=True, text=True,
            timeout=TIMEOUT, env=full,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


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
    """The checkout's uncommitted changes, as paths.

    Read with ``-z`` (s7435-y NOTE): the line-oriented form cuts the status
    letters by column, and a rename's ``old -> new`` would be sampled as one
    string that is not a path. In ``-z`` a rename is two NUL-separated
    fields, and the second (the source) is skipped."""
    out = _git(cwd, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if out is None:
        return None
    fields = out.split("\0")
    paths: List[str] = []
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if len(entry) < 4:
            continue
        status = entry[:2]
        if "R" in status or "C" in status:
            i += 1  # the rename/copy source is its own field
        paths.append(entry[3:])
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
    # The origin's branch at fork time still exists and still lacks anything
    # the copy committed (claunch-fnu6g.6): the range a forced merge would
    # take, independent of the recorded commit's continuity -- a copy that
    # rebased still has commits its origin's branch does not.
    unmerged = _unmerged(cwd, forked_branch, name)
    findings = bool(
        fork_commits or other_commits or not continuous or branch_changed
        or dirty["count"] or (unmerged or {}).get("count")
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
        "unmerged": unmerged,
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


# --------------------------------------------------------------------------
# G1: the disposition (claunch-fnu6g.6)
#
# The press pins ``<forked_head>..<HEAD>`` onto the handoff request and picks
# one of three dispatches for the commits the origin's branch lacks. The
# daemon applies the pinned range when the copy completes, or right before
# the second press kills it; nothing the copy commits after the press is
# touched, and the merged block says so.

def _stamp() -> str:
    """A ref-safe timestamp (``:`` is not allowed in a ref name)."""
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def _unmerged(cwd: str, branch: Optional[str], name: str
              ) -> Optional[Dict[str, object]]:
    """The commits ``HEAD`` holds that ``branch`` (the origin's branch at
    fork time) does not, split the way ``check`` splits the fork range. None
    when the branch or the checkout cannot be read -- "unknown", never 0."""
    if not cwd or not branch:
        return None
    split = _commits(cwd, branch, name)
    if split is None:
        return None
    mine, other = split
    return {
        "base": branch,
        "fork_commits": _counted(mine),
        "other_commits": _counted(other),
        "count": len(mine) + len(other),
    }


def base_branch(cwd: str) -> str:
    """The repository's base branch: ``origin/HEAD``'s target, ``master``
    when the remote has no symbolic HEAD (the same fallback the gates use)."""
    ref = (_git(cwd, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
           or "").strip()
    return ref.split("/", 1)[1] if "/" in ref else "master"


def _worktree_branches(cwd: str) -> Dict[str, str]:
    """``branch -> checkout path`` for every worktree of the repository."""
    out = _git(cwd, "worktree", "list", "--porcelain") or ""
    found: Dict[str, str] = {}
    path = ""
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):].strip()
        elif line.startswith("branch refs/heads/"):
            found[line[len("branch refs/heads/"):].strip()] = path
    return found


def guard_facts(sdef) -> Dict[str, object]:
    """What the five guards need that git alone can answer, from the copy's
    checkout. ``None`` marks a fact that could not be read -- the guards
    treat that as disabled, never as passed."""
    cwd = str(getattr(sdef, "cwd", "") or "")
    forked_branch = getattr(sdef, "forked_branch", None)
    facts: Dict[str, object] = {
        "forked_branch": forked_branch,
        "base_branch": base_branch(cwd) if cwd else "master",
        "main_checkout": None,
        "checked_out_elsewhere": None,
        "dirty_count": None,
    }
    if not cwd:
        return facts
    top = (_git(cwd, "rev-parse", "--show-toplevel") or "").strip()
    if top:
        from . import tree_access
        facts["main_checkout"] = not tree_access.is_linked_worktree(cwd)
        if forked_branch:
            elsewhere = _worktree_branches(cwd).get(forked_branch)
            if elsewhere and os.path.normcase(os.path.abspath(elsewhere)) != \
                    os.path.normcase(os.path.abspath(top)):
                facts["checked_out_elsewhere"] = elsewhere
    dirty = _dirty(cwd)
    facts["dirty_count"] = dirty["count"] if dirty is not None else None
    return facts


def guards(*, facts: Dict[str, object], landing: Optional[bool],
           target_status: Optional[str]) -> Dict[str, object]:
    """The force-merge guard, as ``{"allowed": bool, "reasons": {key: why}}``.

    Five conditions, each disabled when it fails *or cannot be measured*:
    the origin's branch is the base branch (a forced merge would land on
    master, outside the landing queue), the checkout is the main checkout or
    the branch is checked out in another worktree (moving its ref would
    stale that checkout), the target is landing, the tree has uncommitted
    changes, and the target is not idle. ``landing``/``target_status`` are
    None when the caller could not read them; that is disabled, not passed.
    """
    reasons: Dict[str, str] = {}
    branch = facts.get("forked_branch")
    base = facts.get("base_branch") or "master"
    if not branch:
        reasons["branch"] = "fork 시점 원본 브랜치 기록 없음"
    elif branch == base:
        reasons["base_branch"] = (
            f"원본 브랜치 {branch!r}가 저장소 base 브랜치다 — master 직접 머지 금지")
    if facts.get("main_checkout") is None:
        reasons["checkout"] = "원본 트리 종류를 판정할 수 없음"
    elif facts.get("main_checkout"):
        reasons["checkout"] = "원본 트리가 main checkout이다 — 링크 워크트리에서만 강제 merge"
    elif facts.get("checked_out_elsewhere"):
        reasons["checkout"] = (
            f"브랜치 {branch!r}가 다른 워크트리({facts['checked_out_elsewhere']})에 "
            "체크아웃돼 있다 — ref를 움직이면 그 체크아웃이 낡는다")
    if landing is None:
        reasons["landing"] = "착지 요청 여부를 판정할 수 없음"
    elif landing:
        reasons["landing"] = "원본 세션이 착지 요청 중이다"
    dirty = facts.get("dirty_count")
    if dirty is None:
        reasons["dirty"] = "원본 트리의 미커밋 변경 여부를 판정할 수 없음"
    elif dirty:
        reasons["dirty"] = f"원본 트리에 커밋되지 않은 변경 {dirty}개"
    if target_status is None:
        reasons["status"] = "원본 세션 상태를 판정할 수 없음"
    elif target_status != "idle":
        reasons["status"] = f"원본 세션이 idle이 아니다({target_status})"
    return {"allowed": not reasons, "reasons": reasons}


def archive(cwd: str, session: str, *, scratch_dir: Optional[str] = None,
            message: str = "") -> Dict[str, object]:
    """Snapshot the checkout's working tree onto ``refs/claunch/discarded/``.

    The commit is built with a throwaway index under the daemon's own
    session scratch, the tree is the working tree (tracked and untracked),
    and its single parent is ``HEAD`` -- so the ref recovers what the copy
    was about to lose without moving ``HEAD``, the index or the checkout.
    ``read-tree HEAD`` comes first because ``add -A`` alone would drop a
    tracked-but-ignored file the worktree still has. ``git stash`` is not
    used: it rewrites the shared checkout's state and leaves nothing a
    person can name. Raises :class:`ArchiveError` when git cannot answer.
    """
    head = (_git(cwd, "rev-parse", "--verify", "HEAD^{commit}") or "").strip()
    if not head:
        raise ArchiveError(f"{cwd or '(작업 디렉터리 없음)'}에서 HEAD를 읽지 못함")
    base = scratch_dir or str(paths.session_scratch_dir(session))
    os.makedirs(base, exist_ok=True)
    fd, index = tempfile.mkstemp(prefix="claunch-discarded-", dir=base)
    os.close(fd)
    env = dict(_IDENTITY)
    env["GIT_INDEX_FILE"] = index
    try:
        code, _, err = _run(cwd, "read-tree", "HEAD", env=env)
        if code != 0:
            raise ArchiveError(f"read-tree 실패: {err.strip() or code}")
        code, _, err = _run(cwd, "add", "-A", env=env)
        if code != 0:
            raise ArchiveError(f"add -A 실패: {err.strip() or code}")
        code, tree, err = _run(cwd, "write-tree", env=env)
        if code != 0 or not tree.strip():
            raise ArchiveError(f"write-tree 실패: {err.strip() or code}")
        tree = tree.strip()
        stamp = _stamp()
        ref = f"{DISCARDED_NS}/{session}/{stamp}"
        text = message or f"claunch: discarded worktree of {session} at {stamp}"
        code, commit, err = _run(
            cwd, "commit-tree", tree, "-p", head, "-m", text, env=env)
        if code != 0 or not commit.strip():
            raise ArchiveError(f"commit-tree 실패: {err.strip() or code}")
        commit = commit.strip()
        code, _, err = _run(cwd, "update-ref", ref, commit, env=env)
        if code != 0:
            raise ArchiveError(f"update-ref 실패: {err.strip() or code}")
        return {"ref": ref, "commit": commit, "tree": tree, "parent": head}
    finally:
        try:
            os.unlink(index)
        except OSError:
            pass


def _conflict_paths(stdout: str) -> List[str]:
    """The conflicted paths ``merge-tree --write-tree -z`` prints after the
    result tree. The first NUL-separated field is the tree OID."""
    fields = [f for f in stdout.split("\0") if f]
    return fields[1:] if fields else []


def dry_merge(cwd: str, *, branch: str, tip: str) -> Dict[str, object]:
    """Whether merging ``tip`` into ``branch`` would conflict. A read: the
    tree ``merge-tree`` writes goes to the object database and no ref, index
    or worktree moves, so the dialog can keep a conflicting merge out of the
    options before the person presses anything."""
    code, out, err = _run(cwd, "merge-tree", "--write-tree", "--name-only",
                          "--no-messages", "-z", branch, tip)
    if code == 1:
        return {"ok": False, "conflict": _conflict_paths(out), "reason": "병합 충돌"}
    if code != 0:
        return {"ok": False, "conflict": [],
                "reason": f"merge-tree 실패: {err.strip() or code}"}
    return {"ok": True, "conflict": []}


def merge_pinned(cwd: str, *, branch: str, tip: str, session: str
                 ) -> Dict[str, object]:
    """Merge ``tip`` into ``branch`` without a checkout (the plumbing the
    review settled on): ``merge-tree --write-tree`` computes the tree, a
    ``commit-tree`` with both parents makes the merge commit, and a
    compare-and-swap ``update-ref`` moves the branch only if it has not
    moved since. A conflict writes a tree to the object database but touches
    no ref, index or worktree; the caller aborts by doing nothing.
    """
    code, out, err = _run(cwd, "merge-tree", "--write-tree", "--name-only",
                          "--no-messages", "-z", branch, tip)
    if code == 1:
        return {"ok": False, "conflict": _conflict_paths(out),
                "reason": "병합 충돌"}
    if code != 0:
        return {"ok": False, "conflict": [],
                "reason": f"merge-tree 실패: {err.strip() or code}"}
    tree = (out.split("\0", 1)[0] if "\0" in out else out.split("\n", 1)[0]).strip()
    if not tree:
        return {"ok": False, "conflict": [], "reason": "merge-tree가 트리를 내지 않음"}
    old = (_git(cwd, "rev-parse", "--verify", f"refs/heads/{branch}") or "").strip()
    if not old:
        return {"ok": False, "conflict": [], "reason": f"브랜치 {branch!r}를 찾지 못함"}
    env = dict(_IDENTITY)
    code, commit, err = _run(
        cwd, "commit-tree", tree, "-p", branch, "-p", tip,
        "-m", f"Merge {tip[:12]} into {branch} (claunch quick-fork {session})",
        env=env,
    )
    if code != 0 or not commit.strip():
        return {"ok": False, "conflict": [],
                "reason": f"commit-tree 실패: {err.strip() or code}"}
    commit = commit.strip()
    code, _, err = _run(cwd, "update-ref", f"refs/heads/{branch}", commit, old)
    if code != 0:
        return {"ok": False, "conflict": [],
                "reason": f"update-ref 실패(브랜치가 움직였을 수 있음): {err.strip() or code}"}
    return {"ok": True, "commit": commit, "tree": tree, "before": old}


def switch_back(cwd: str, branch: str) -> Dict[str, object]:
    """Return the shared checkout to ``branch`` after the copy's work was
    applied or left. Only from a clean tree, and never when a different
    worktree holds the branch -- the guards already refuse those, this is
    the last line."""
    current = (_git(cwd, "symbolic-ref", "--quiet", "--short", "HEAD") or "").strip()
    if not branch or current == branch:
        return {"switched": False, "reason": ""}
    dirty = _dirty(cwd) or {"count": 0}
    if dirty.get("count"):
        return {"switched": False, "reason": f"미커밋 변경 {dirty['count']}개"}
    code, _, err = _run(cwd, "switch", "--quiet", branch)
    if code != 0:
        return {"switched": False, "reason": err.strip() or f"exit {code}"}
    return {"switched": True, "reason": ""}


def later_commits(cwd: str, tip: str, name: str) -> Dict[str, object]:
    """The commits the copy made after the press pinned ``tip``: left in
    place, counted for the merged block."""
    if not tip:
        return {"count": 0, "sample": []}
    split = _commits(cwd, tip, name)
    if split is None:
        return {"count": 0, "sample": []}
    mine, other = split
    return _counted(mine + other)


def pin(sdef) -> Dict[str, object]:
    """The range a press pins: the fork point as base, HEAD as tip, and the
    branch the disposition moves.

    ``branch`` is the origin's branch as the fork recorded it, because that
    is what a forced merge lands on and what the shared checkout is returned
    to. The checkout's own branch now is only the fallback for a fork with no
    record: a copy that switched the checkout to a branch of its own leaves
    the origin's branch behind, and merging into that copy branch would put
    the work back where it already is."""
    cwd = str(getattr(sdef, "cwd", "") or "")
    current, head = fork_point(cwd)
    return {
        "base": getattr(sdef, "forked_head", None),
        "tip": head,
        "branch": getattr(sdef, "forked_branch", None) or current,
        "at": _stamp(),
    }


def prepare(sdef, asked: Dict[str, object], *, scratch_dir: Optional[str] = None
            ) -> Dict[str, object]:
    """The pending payload for one press: the pinned range, the chosen
    dispatch, and -- when the press asked for it -- the archive commit taken
    now, so what is preserved is what the person was shown."""
    if not isinstance(asked, dict):
        raise ValueError("premerge must be an object")
    action = str(asked.get("action") or "").strip()
    if action not in ACTIONS:
        raise ValueError(
            f"premerge.action must be one of {', '.join(ACTIONS)}, not {action!r}")
    cwd = str(getattr(sdef, "cwd", "") or "")
    payload = pin(sdef)
    payload["action"] = action
    payload["archive"] = None
    if asked.get("archive"):
        payload["archive"] = archive(
            cwd, str(getattr(sdef, "name", "") or ""), scratch_dir=scratch_dir)
    return payload


def _tree_snapshot(cwd: str) -> Dict[str, str]:
    try:
        from ..cflow2 import tree_guard
        return tree_guard.snapshot(cwd)
    except Exception:
        return {}


def _record_daemon_write(cwd: str, session: str, what: str,
                         before: Dict[str, str]) -> None:
    """Tell the tree record this change was the daemon's, so the D exit guard
    reports it as a daemon write rather than a violation of the session's
    node. Best effort: a record that cannot be written must not undo a merge
    that already happened."""
    try:
        from . import tree_access
        after = _tree_snapshot(cwd)
        if before and after:
            tree_access.note_daemon_write(
                cwd, session=session, what=what, before=before, after=after)
    except Exception:
        pass


def apply_pending(cwd: str, session: str, pending: Dict[str, object], *,
                  target: str = "", block: Optional[Dict[str, str]] = None
                  ) -> Dict[str, object]:
    """Apply the pinned disposition at completion or at the kill press.

    ``block`` is the guards' reasons measured now; a non-empty block skips a
    forced merge (the kill and the completion still go on) and says why. A
    merge conflict changes nothing and comes back ``ok`` false with the
    paths, for the caller to refuse the completion and send the person back
    to the dialog. Returns the lines the merged block carries.
    """
    action = str(pending.get("action") or "")
    branch = str(pending.get("branch") or "")
    tip = str(pending.get("tip") or "")
    out: Dict[str, object] = {"ok": True, "action": action, "lines": [],
                              "merge": None, "archive": None, "conflict": [],
                              "checkout": ""}
    lines: List[str] = out["lines"]  # type: ignore[assignment]
    pinned_archive = pending.get("archive") or {}
    if pinned_archive.get("ref"):
        lines.append(f"누를 때 보관한 미반영 변경: {pinned_archive['ref']}")
    if action == NONE:
        return out
    d_before = _tree_snapshot(cwd) if action in (MERGE, DISCARD) else {}
    if action == MESSAGE:
        lines.append(
            f"커밋은 원본 브랜치에 머지하지 않음: {target or '대상'}에 브랜치 {branch}와 "
            f"범위 {str(pending.get('base') or '')[:12]}..{tip[:12]}를 메시지로 알림")
        return out
    if action == DISCARD:
        try:
            out["archive"] = archive(cwd, session)
            lines.append(f"커밋 버리기: 보관 ref {out['archive']['ref']} (원본 브랜치에 머지하지 않음)")
        except ArchiveError as exc:
            out["ok"] = False
            lines.append(f"커밋 버리기 보관 실패: {exc} — 아무것도 바꾸지 않음")
            return out
        # The checkout is returned by the caller once the copy's process has
        # ended: switching HEAD under a session that is still in its turn is
        # the change the D guard exists to catch.
        out["checkout"] = branch
        _record_daemon_write(cwd, session, "discard", d_before)
        return out
    if action != MERGE:
        out["ok"] = False
        lines.append(f"알 수 없는 처분 {action!r}: 아무것도 하지 않음")
        return out
    if block:
        why = "; ".join(f"{k}: {v}" for k, v in block.items())
        lines.append(f"강제 merge 하지 않음(실행 직전 재판정): {why}")
        return out
    merged = merge_pinned(cwd, branch=branch, tip=tip, session=session)
    out["merge"] = merged
    if not merged.get("ok"):
        out["ok"] = False
        if merged.get("conflict"):
            out["conflict"] = merged["conflict"]
            lines.append(
                "강제 merge 실패(충돌): " + ", ".join(merged["conflict"][:SAMPLE])
                + " — 아무것도 바꾸지 않고 다이얼로그로 돌아감")
        else:
            lines.append(f"강제 merge 실패: {merged.get('reason')}")
        return out
    lines.append(
        f"강제 merge: {branch} ← {tip[:12]} (머지 커밋 {str(merged.get('commit'))[:12]})")
    out["checkout"] = branch
    _record_daemon_write(cwd, session, f"forced-merge {tip[:12]} into {branch}", d_before)
    return out


def self_merge_reading(sdef, *, target: str = "", scratch_dir: Optional[str] = None
                       ) -> Dict[str, object]:
    """The safe default for a merge nobody pressed (self-merge): keep a
    recoverable archive of the working tree, never force a merge, and tell
    the target what it did not take."""
    cwd = str(getattr(sdef, "cwd", "") or "")
    name = str(getattr(sdef, "name", "") or "")
    out: Dict[str, object] = {"archive": None, "lines": []}
    dirty = _dirty(cwd) or {"count": 0}
    if dirty.get("count"):
        try:
            out["archive"] = archive(cwd, name, scratch_dir=scratch_dir)
            out["lines"].append(
                f"미반영 변경 {dirty['count']}개를 보관함: {out['archive']['ref']}")
        except ArchiveError as exc:
            out["lines"].append(f"미반영 변경 보관 실패: {exc}")
    unmerged = _unmerged(cwd, getattr(sdef, "forked_branch", None), name)
    if unmerged and unmerged.get("count"):
        out["lines"].append(
            f"원본 브랜치에 없는 커밋 {unmerged['count']}개는 머지하지 않음 — "
            f"{target or '대상'}이 직접 확인해야 함")
    return out
