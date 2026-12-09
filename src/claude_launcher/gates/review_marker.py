"""Has this branch been through a review that still stands?

``improv-worker-v2``'s ``self-merge-prepare`` opens with this question as prose
(step 1): read the issue's comments, find the last ``REVIEWED: pass @ <tip>``,
and answer ``blocked`` when it is missing or has been undone by a later
``REVIEW SKIPPED`` or ``CHANGES REQUESTED @``. Prose is what the round that
filed ``claunch-mhydc`` could not measure: the guard never answered ``blocked``
there, and nothing distinguished "it was right not to" from "it does not
answer". This gate is the same rule as a machine check, so the step's ``ok``
report is refused when the marker is not there.

Three marker kinds are read, and the last one decides -- last across the
comments, and last within a comment (comment order plus line order is the
order the reviewer wrote them):

* ``REVIEWED: pass @ <tip>`` -- a review passed on that tip. The last marker
  being this one is the only shape that answers 0.
* ``CHANGES REQUESTED @ <tip>: <what>`` -- a reviewer asked for changes.
* ``REVIEW SKIPPED: <why>`` -- the round went on without review, which is what
  ``self-merge-prepare`` exists to refuse.

A later pass clears an earlier ``CHANGES REQUESTED`` because the markers are
read in order and only the last counts -- that is the re-review path this
workflow already documents ("나중의 ``REVIEWED: pass @ <tip2>``가 풀고").

Exit code 0 = the last marker is a pass, 1 = it is not (the guard blocks), 2 =
this could not be told. The three values follow ``landed_check``'s convention
for this workflow's gates, and 2 is never spelled as 1: a board this could not
read has not shown that the branch was reviewed *or* that it was not, and the
workflow acts on the difference (a 1 sends the round to a review, a 2 sends it
to a person).

Where the comments come from. ``--comments`` takes the list as JSON (``-`` for
stdin), which is how the tests give a board without a daemon. Otherwise the
gate asks the daemon for the issue named by ``--issue`` (default:
``data.claim.issue`` from the probe environment, ``CFLOW_DATA_CLAIM``), over
``GET /api/beads/<id>?cwd=`` -- the same route the Beads page reads, so the
gate and the page cannot disagree about which comments exist. It holds the
standard library plus :mod:`claude_launcher.daemon_client`, like every gate
here (``uv run --no-sync`` never populates a worktree's ``.venv``).

The tip is not compared by default. The marker names the tip the reviewer
saw, and the step runs this check *after* rebasing onto the target, so the
worktree's HEAD is by construction not that tip. ``--tip`` asks the question
anyway for a caller standing on the right tree; a pass whose tip is not an
ancestor of ``--tip`` answers 1.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from typing import Any, Dict, Iterable, List, Optional, Tuple

#: The last marker is a review pass.
PASS = 0
#: The last marker is not a pass (or there is none): the guard blocks.
BLOCKED = 1
#: The question could not be answered (no comment list, an unreadable answer).
CANNOT_TELL = 2

#: ``data.claim`` as a v2 verify is handed it (maps arrive as JSON text).
CLAIM_ENV = "CFLOW_DATA_CLAIM"

#: The issue route whose answer carries the comments.
ISSUE_PATH = "/api/beads/{issue}"

#: How long the daemon call may take. A gate sits on the way out of a step.
TIMEOUT = 30.0

#: The three markers. Each is anchored to the start of a line (leading
#: whitespace allowed): a marker is a *line the reviewer wrote*, which is the
#: shape the workflow itself tells reviewers to add (``claunch beads comments
#: add <id> "REVIEWED: pass @ <tip>"``). Without the anchor a comment that
#: merely mentions the marker in a sentence reads as one -- measured on this
#: very issue, where a progress note saying "`REVIEWED: pass` 를 파싱하는 코드가
#: 0건" made the gate answer 0 with no review on the board at all.
_MARK = r"^[ \t]*(?:[-*][ \t]+)?"
_PASS_RE = re.compile(_MARK + r"REVIEWED:\s*pass\b", re.M)
_CHANGES_RE = re.compile(_MARK + r"CHANGES\s+REQUESTED\b", re.M)
_SKIP_RE = re.compile(_MARK + r"REVIEW\s+SKIPPED\b", re.M)
_TIP_RE = re.compile(_MARK + r"REVIEWED:\s*pass\s*@\s*([0-9a-fA-F]{7,40})\b", re.M)


def markers(text: str) -> List[Tuple[int, str]]:
    """Every marker in one comment, as ``(offset, kind)`` in text order.

    A comment is a sequence of lines and may carry more than one marker: a
    reviewer can state a pass and then withdraw it, or quote the pass it is
    overruling. Each marker's offset is where its line starts, so sorting the
    list (and the comments around it) gives the order the review happened in
    -- which is what the markers are read as (claunch-mhydc.1).
    """
    found: List[Tuple[int, str]] = []
    for name, rx in (("pass", _PASS_RE), ("changes", _CHANGES_RE), ("skip", _SKIP_RE)):
        for m in rx.finditer(text):
            found.append((m.start(), name))
    found.sort()
    return found


def last_marker(text: str) -> Optional[Tuple[int, str]]:
    """``(offset, kind)`` of the marker this comment ends on, or None.

    The **last** marker answers, for the same reason the last comment does:
    the markers are a sequence of rulings, and a later one supersedes the
    earlier. Reading the first marker instead (as this did before
    claunch-mhydc.1) split the board's answer on a formatting choice -- one
    comment holding ``REVIEWED: pass @ <tip>`` above ``CHANGES REQUESTED @
    <tip>`` answered 0, while the same two lines as two comments answered 1.
    """
    found = markers(text)
    return found[-1] if found else None


def kind(text: str) -> Optional[str]:
    """Which marker this comment ends on: ``pass`` / ``changes`` / ``skip`` /
    None."""
    last = last_marker(text)
    return last[1] if last else None


def _tip_of(text: str, at: int = 0) -> str:
    """The tip named by the first pass marker at or after ``at``."""
    m = _TIP_RE.search(text, at)
    return m.group(1) if m else ""


def _text(item: Any) -> str:
    """The text of one comment. The board's rows carry ``text``; a caller
    hand-writing a list may give plain strings."""
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        return str(item.get("text") or item.get("body") or "")
    return ""


def judge(comments: Iterable[Any], tip: str = "",
          ancestor: Optional[Any] = None) -> Tuple[int, str]:
    """``(exit code, why)`` for one board's comments.

    ``ancestor(a, b)`` answers "is ``a`` an ancestor of (or equal to) ``b``";
    it is only asked when ``tip`` is given, and a caller that gives ``tip``
    must give this too (:func:`main` supplies the git one). Keeping it out of
    this function is what lets the three judged cases be measured with no
    repository at all.
    """
    rows = [_text(c) for c in comments]
    last: Optional[Tuple[str, str, int]] = None       # (kind, text, offset)
    for text in rows:
        found = last_marker(text)
        if found:
            last = (found[1], text, found[0])
    if last is None:
        return BLOCKED, (
            f"no review marker in the issue's {len(rows)} comment(s): the last "
            f"`REVIEWED: pass @ <tip>` is missing, so this branch has not been "
            f"reviewed")
    k, text, at = last
    if k == "changes":
        return BLOCKED, (
            f"the last review marker is `CHANGES REQUESTED` and no later "
            f"`REVIEWED: pass` follows it: {text.strip()[:200]}")
    if k == "skip":
        return BLOCKED, (
            f"the last review marker is `REVIEW SKIPPED` (the round went on "
            f"without review): {text.strip()[:200]}")
    marked = _tip_of(text, at)
    if tip:
        if not marked:
            return BLOCKED, (
                f"the last `REVIEWED: pass` names no tip, so it cannot be tied "
                f"to {tip}: {text.strip()[:200]}")
        try:
            ok = bool(ancestor and ancestor(marked, tip))
        except Exception as exc:  # noqa: BLE001 - an unreadable history is "cannot tell"
            return CANNOT_TELL, f"could not tell whether {marked} is under {tip}: {exc}"
        if not ok:
            return BLOCKED, (
                f"the last `REVIEWED: pass` is about {marked}, which is not an "
                f"ancestor of {tip} -- that review does not cover this tip")
    return PASS, (
        f"the last review marker is a pass at {marked or '(no tip named)'}")


def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    # Strict UTF-8, no ``errors="replace"`` (claunch-sw8kg): U+FFFD in a ref
    # or a path parses and then names something git never said. Output that
    # cannot be decoded comes back as a failed call (127, the code a missing
    # git gives) with the reason in stderr, so every caller's
    # ``returncode`` check reads it as "could not ask" -- never as an answer.
    argv = ["git", "-C", str(repo), *args]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              encoding="utf-8")
    except UnicodeDecodeError as exc:  # POSIX decodes in communicate()
        return subprocess.CompletedProcess(
            argv, 127, "", f"git output is not utf-8: {exc}")
    if proc.stdout is None or proc.stderr is None:  # Windows: reader died
        tail = (proc.stderr or "").strip().splitlines()[-1:] or [""]
        return subprocess.CompletedProcess(
            argv, 127, "",
            f"git output is not utf-8 (exit {proc.returncode}): {tail[0]}")
    return proc


def ancestor_runner(repo: str):
    """``ancestor(a, b)`` answered by git in ``repo``. ``(a is an ancestor of,
    or equal to, b)``."""
    def ancestor(a: str, b: str) -> bool:
        proc = _git(repo, "merge-base", "--is-ancestor", a, b)
        if proc.returncode in (0, 1):
            return proc.returncode == 0
        raise LookupError(proc.stderr.strip() or f"git exited {proc.returncode}")
    return ancestor


def claim_issue_from_env() -> str:
    """``data.claim.issue`` from :data:`CLAIM_ENV` (empty when absent)."""
    raw = (os.environ.get(CLAIM_ENV) or "").strip()
    if not raw or raw == "null":
        return ""
    try:
        claim = json.loads(raw)
    except ValueError:
        return ""
    if not isinstance(claim, dict):
        return claim if isinstance(claim, str) else ""
    return str(claim.get("issue") or "").strip()


def comments_from_daemon(issue: str, cwd: str,
                         timeout: float = TIMEOUT) -> Tuple[Optional[List[Any]], str]:
    """``(comments, why there are none)``. A None list is never an empty one:
    it says the board was not read, which the caller reports as ``2``."""
    from urllib.parse import quote

    from .. import daemon_client

    client = daemon_client.connect()
    if client is None:
        return None, "the daemon is not reachable, so the issue's comments were not read"
    path = ISSUE_PATH.format(issue=quote(issue, safe="")) + f"?cwd={quote(cwd, safe='')}"
    try:
        doc = client.get(path, timeout=timeout)
    except daemon_client.DaemonClientError as exc:
        if getattr(exc, "status", None) == 404:
            return None, (f"{issue!r} is not on the board this daemon serves for {cwd} "
                          f"-- nothing to read the review marker from")
        if getattr(exc, "timed_out", False):
            # NOT the same fact as "unreachable", and the sentence a gate
            # prints is what its reader acts on. "The daemon is not there"
            # sends someone to start one; this sends them to look at the
            # board's serve, which is where the delay actually is
            # (claunch-v9bpb.3: 120.9s on a live daemon).
            return None, (
                f"the board API is SLOW, not unreachable: the daemon did not "
                f"answer {path} inside {timeout:g}s, and it is up — check the "
                f"board's bd serve (Settings ▸ Beads bd serve) before reading "
                f"this as a dead daemon ({exc})")
        return None, f"the daemon did not answer ({exc})"
    if not isinstance(doc, dict):
        return None, "the daemon's answer was not an object"
    issue_doc = doc.get("issue")
    if not isinstance(issue_doc, dict):
        return None, "the daemon's answer carried no issue"
    comments = issue_doc.get("comments")
    if not isinstance(comments, list):
        return None, "the issue's comments were unreadable"
    return comments, ""


def _parse_comments_arg(raw: str) -> Tuple[Optional[List[Any]], str]:
    text = raw if raw != "-" else sys.stdin.read()
    try:
        doc = json.loads(text)
    except ValueError as exc:
        return None, f"--comments is not JSON: {exc}"
    if isinstance(doc, dict) and isinstance(doc.get("comments"), list):
        doc = doc["comments"]
    if not isinstance(doc, list):
        return None, "--comments must be a JSON list of comment strings or objects"
    return doc, ""


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Does this issue's board carry a review pass that still stands?")
    parser.add_argument("--issue", default=None,
                        help="the issue whose comments are read (default: "
                             f"data.claim.issue from {CLAIM_ENV})")
    parser.add_argument("--comments", default=None, metavar="JSON",
                        help="the comment list as JSON, '-' for stdin; without "
                             "it the daemon is asked for --issue")
    parser.add_argument("--repo", default=None,
                        help="the checkout --tip is resolved in (default: the "
                             "working directory)")
    parser.add_argument("--cwd", default=None,
                        help="which board the daemon is asked about (default: "
                             "the working directory)")
    parser.add_argument("--tip", default=None,
                        help="require the pass marker's tip to be an ancestor of "
                             "this commit (default: the tip is not checked -- "
                             "the step runs this after a rebase)")
    parser.add_argument("--timeout", type=float, default=TIMEOUT,
                        help=f"how long the daemon call may take (default {TIMEOUT:g}s)")
    args = parser.parse_args(argv)

    if args.comments is not None:
        comments, why = _parse_comments_arg(args.comments)
    else:
        issue = (args.issue or claim_issue_from_env()).strip()
        if not issue:
            comments, why = None, (
                f"no issue named: pass --issue, or run this where {CLAIM_ENV} "
                f"carries data.claim")
        else:
            comments, why = comments_from_daemon(
                issue, args.cwd or os.getcwd(), args.timeout)
    if comments is None:
        print(f"cannot tell: {why}", file=sys.stderr)
        return CANNOT_TELL

    tip = (args.tip or "").strip()
    code, reason = judge(comments, tip, ancestor_runner(args.repo or os.getcwd()) if tip else None)
    stream = sys.stdout if code == PASS else sys.stderr
    if code == PASS:
        print(f"reviewed: {reason}", file=stream)
    elif code == BLOCKED:
        print(f"blocked: {reason}", file=stream)
    else:
        print(f"cannot tell: {reason}", file=stream)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
