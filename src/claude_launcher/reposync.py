"""Keep one repository's master in step across machines through a shared remote.

Two daemons on two machines often hold clones of the same repository under
different workspace names and different remote names: this machine's
``github.ncsoft.com`` remote and another machine's ``origin`` can be the same
URL. Neither name means anything across machines, so the shared ground is the
remote's *address*. :func:`url_key` reduces a remote URL to ``host/owner/repo``
(lower-cased, no ``.git``, no credentials), and two clones are the same
repository on that key.

Each machine syncs its own half (claunch-dh73y, decision Q2): fetch the shared
remote, bring the local branch onto it, push. Nothing here writes to another
machine; the peer's state is only ever read (``/peer/repos``). Running the sync
on machine A, then B, then A again leaves all three refs equal.

How the local branch is brought onto the remote (decision Q3):

* work-unit branches land on master with ``--no-ff`` -- untouched here;
* master itself is kept on one line: fast-forward when only one side moved,
  ``git rebase --rebase-merges`` onto the remote when both did. The rebase
  keeps every ``--no-ff`` landing merge (a plain rebase would flatten them)
  and never creates a sync merge commit.

A rebase rewrites the SHAs of the unpushed commits, so :func:`execute` returns
what that costs: the old->new map (the board's ``merged <hash>`` proofs point at
old ones), and the local branches still built on the old commits, each with the
``git rebase --onto`` that would move it. Those branches belong to other
sessions; this module lists them and moves none.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .ghcli import parse_remote_url
from claude_launcher import request_context

#: Branch names tried, in order, when the caller does not name one.
DEFAULT_BRANCHES = ("master", "main")

#: The board export. Decision Q4: the repository should not track it (policy
#: b); when it is tracked anyway and is the only thing a rebase trips on, the
#: way out is the board's own three-way merge (policy a), never a hand edit.
BOARD_EXPORT = ".beads/issues.jsonl"

#: Seconds a git call that talks to a remote (fetch, push, ...) may take.
GIT_TIMEOUT = 300.0

#: Seconds a local-only git call may take. A local call still unanswered after
#: this long is stuck, not slow: a wedged index lock, a stalled filesystem, or
#: a helper that never returns. Holding the caller for the network budget made
#: two ``rev-parse`` calls look like a dead sync for ten minutes
#: (claunch-jfqhr: local_status and plan both timed out at 300 s).
LOCAL_TIMEOUT = 30.0

#: git subcommands that talk to a remote; everything else is local.
NETWORK_COMMANDS = frozenset({"clone", "fetch", "ls-remote", "pull", "push"})

#: Local subcommands that rewrite the working tree. They are not reads: a
#: budget that fires mid-update leaves the tree half-updated and an
#: ``index.lock`` behind, so they keep the long budget. The short budget is
#: for calls that only look (review of claunch-jfqhr: ``reset --keep`` and
#: ``merge --ff-only`` would otherwise have dropped to 30 s). ``worktree`` is
#: not listed here because its read-only half (``worktree list``) is common;
#: the two call sites that create or delete a worktree pass the long budget
#: themselves.
TREE_COMMANDS = frozenset({
    "am", "apply", "checkout", "cherry-pick", "merge", "rebase", "reset",
    "restore", "revert", "stash", "switch",
})

#: git options that consume the next argument, so the subcommand search skips it.
_VALUE_OPTIONS = frozenset({"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--exec-path"})

#: Processes the timeout note names before it summarises the rest as a count.
PROCESS_LIST_MAX = 5
#: Seconds the process listing itself may take. It runs while a git call has
#: already failed, so it must not become a second hang.
PROCESS_LIST_TIMEOUT = 5.0

#: Standard input of every child this module starts: never the caller's own.
#: The MCP server (``mcp_rpc.Server.serve``) blocks its main thread in a
#: synchronous read of its stdin pipe while tool calls run on worker threads.
#: On Windows a child that inherits that pipe does not exit until the read
#: completes -- that is, until the next JSON-RPC message arrives -- and that
#: held ``rev-parse --show-toplevel`` for 112-6147 s against a 30 s budget
#: (claunch-jtiaw; git, cmd.exe and python children all behave the same way,
#: and which call inside the child waits on the handle is not known). No git
#: call here reads standard input.
CHILD_STDIN = subprocess.DEVNULL

#: Characters of thread stacks a timeout diagnostic keeps.
DIAGNOSTIC_MAX_CHARS = 32_000


def _subcommand(args: Sequence[str]) -> str:
    """The git subcommand among ``args``, past ``-c key=value`` style options."""
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in _VALUE_OPTIONS:
            skip = True
        elif not arg.startswith("-"):
            return arg
    return ""


def timeout_for(args: Sequence[str]) -> float:
    """The budget one git invocation gets: :data:`GIT_TIMEOUT` when it talks to
    a remote (:data:`NETWORK_COMMANDS`) or rewrites the working tree
    (:data:`TREE_COMMANDS`), :data:`LOCAL_TIMEOUT` for a call that only reads."""
    command = _subcommand(args)
    if command in NETWORK_COMMANDS or command in TREE_COMMANDS:
        return GIT_TIMEOUT
    return LOCAL_TIMEOUT


def process_snapshot() -> str:
    """One line on the ``git`` processes alive right now, for a timeout report.

    A stuck git is rarely alone -- a second one holds the index lock, a parent
    one left a child behind, an old credential helper waits on a prompt -- so a
    timeout records what else was running at that moment. Bounded in length and
    never raising: it is called on the way out of an already failed call, and
    the listing itself is given :data:`PROCESS_LIST_TIMEOUT`.
    """
    caller = f"caller pid {os.getpid()}"
    try:
        if os.name == "nt":
            done = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq git.exe", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, timeout=PROCESS_LIST_TIMEOUT,
                stdin=CHILD_STDIN,
            )
            rows = [_csv_fields(line) for line in done.stdout.splitlines()
                    if line.startswith('"')]
            found = [f"pid {cols[1]} {cols[4]}" for cols in rows if len(cols) >= 5]
        else:
            done = subprocess.run(
                ["ps", "-eo", "pid=,etimes=,stat=,comm="],
                capture_output=True, text=True, timeout=PROCESS_LIST_TIMEOUT,
                stdin=CHILD_STDIN,
            )
            found = []
            for line in done.stdout.splitlines():
                cols = line.split()
                if len(cols) >= 4 and cols[3].startswith("git"):
                    found.append(f"pid {cols[0]} {cols[1]}s {cols[2]}")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"git processes: not listed ({exc}); {caller}"
    if not found:
        return f"git processes: none; {caller}"
    shown = "; ".join(found[:PROCESS_LIST_MAX])
    more = f"; +{len(found) - PROCESS_LIST_MAX} more" if len(found) > PROCESS_LIST_MAX else ""
    return f"git processes: {len(found)} ({shown}{more}); {caller}"


def _csv_fields(line: str) -> List[str]:
    """The quoted fields of one ``tasklist /FO CSV`` row."""
    return line.strip().strip('"').split('","')


def stdin_kind() -> str:
    """What this process's standard input is: ``pipe``, ``console``, ``file``,
    ``closed`` or ``other``. Never raises.

    Recorded with a timeout because the incident's condition is a caller whose
    stdin is a pipe another thread is reading (:data:`CHILD_STDIN`).
    """
    try:
        mode = os.fstat(0).st_mode
    except (OSError, ValueError):
        return "closed"
    if stat.S_ISFIFO(mode):
        return "pipe"
    if stat.S_ISCHR(mode):
        return "console"
    if stat.S_ISREG(mode):
        return "file"
    return "other"


def thread_stacks(caller: Optional[int] = None) -> str:
    """Every thread's stack in this process, the ``caller`` thread first and
    marked, cut to :data:`DIAGNOSTIC_MAX_CHARS`. Never raises.

    A child that does not exit is held by something in the calling process
    as often as by the child: the MCP server's main thread blocked in its
    stdin read was the evidence in claunch-jtiaw, and only a stack shows it.

    Threads whose stacks are the same text are written once, under the first
    of them, with the count of the others: a process that has run many thread
    pools carries dozens of idle workers with one identical stack, and written
    one by one they filled the cut and pushed the one thread that differed
    out of the text (claunch-i5bqz.5.1).
    """
    try:
        caller = threading.get_ident() if caller is None else caller
        names = {t.ident: t.name for t in threading.enumerate()}
        frames = sys._current_frames()
        order = sorted(frames, key=lambda ident: (ident != caller, ident))
        groups: dict = {}
        for ident in order:
            stack = "".join(traceback.format_stack(frames[ident]))
            # the caller is never folded into another thread's entry
            key = (ident == caller, stack)
            groups.setdefault(key, []).append(ident)
        parts = []
        for (is_caller, stack), idents in groups.items():
            first = idents[0]
            mark = " [caller]" if is_caller else ""
            more = f" and {len(idents) - 1} more with this stack" if len(idents) > 1 else ""
            parts.append(f"--- thread {names.get(first, '?')} ({first}){mark}{more}\n" + stack)
        text = "".join(parts)
    except Exception as exc:  # a diagnostic must not replace the error it explains
        return f"thread stacks not taken ({exc})"
    if len(text) > DIAGNOSTIC_MAX_CHARS:
        text = text[:DIAGNOSTIC_MAX_CHARS] + f"...({len(text) - DIAGNOSTIC_MAX_CHARS} chars cut)"
    return text


def timeout_diagnostic() -> str:
    """The multi-line evidence a git timeout leaves in ``mcp-server.log``
    beside its one-line message: the caller's stdin kind and every thread's
    stack at the moment the timeout is reported."""
    return (f"caller pid {os.getpid()}; stdin {stdin_kind()}; "
            f"child stdin {'devnull' if CHILD_STDIN == subprocess.DEVNULL else CHILD_STDIN}\n"
            + thread_stacks())


class SyncError(Exception):
    """A sync that cannot go on. The message says why, in one line.

    ``diagnostic`` optionally carries multi-line evidence (thread stacks) for
    the log; it is never part of the message the caller shows.
    """

    def __init__(self, message: str = "", diagnostic: Optional[str] = None):
        super().__init__(message)
        self.diagnostic = diagnostic


class RebaseConflict(SyncError):
    """The rebase stopped on conflicts and was aborted; nothing moved."""

    def __init__(self, files: Sequence[str]):
        self.files = list(files)
        only_board = self.files == [BOARD_EXPORT]
        hint = (
            f" -- only the board export conflicts: untrack {BOARD_EXPORT} "
            "(policy b) or merge the boards with 'claunch beads sync --merge' "
            "(policy a), then sync again"
            if only_board
            else ""
        )
        super().__init__(
            "rebase stopped on conflicts and was aborted, nothing moved: "
            + ", ".join(self.files)
            + hint
        )
        self.only_board = only_board


# --------------------------------------------------------------------------- #
# git
# --------------------------------------------------------------------------- #
def git(cwd: str, *args: str, check: bool = True,
        timeout: Optional[float] = None) -> str:
    """Run ``git -C cwd args`` and return stdout stripped.

    ``check`` raises :class:`SyncError` carrying git's stderr on a non-zero
    exit; without it the caller reads the empty string. ``timeout`` defaults to
    :func:`timeout_for`: the long budget only for a subcommand that talks to a
    remote, the short one for every local call.

    A call that runs past its budget raises :class:`SyncError` naming the
    command, the working directory and the elapsed time, with a snapshot of the
    git processes running at that moment (:func:`process_snapshot`): the
    timeout is the one point where what else was running is the evidence, and
    the MCP server writes this message to the session's ``mcp-server.log``.
    """
    limit = timeout if timeout is not None else timeout_for(args)
    env = request_context.environ()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    started = time.monotonic()
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=limit, env=env, stdin=CHILD_STDIN,
        )
    except subprocess.TimeoutExpired:
        elapsed = time.monotonic() - started
        raise SyncError(
            f"git {' '.join(args)} timed out after {elapsed:.1f}s "
            f"(limit {limit:.0f}s) in {cwd}; {process_snapshot()}",
            diagnostic=timeout_diagnostic(),
        ) from None
    except OSError as exc:
        raise SyncError(f"git could not run: {exc}") from None
    if proc.returncode != 0 and check:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise SyncError(f"git {' '.join(args)}: " + (detail[-1] if detail else f"exit {proc.returncode}"))
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _ok(cwd: str, *args: str, timeout: Optional[float] = None) -> bool:
    """Whether ``git -C cwd args`` exits 0. A call that cannot run or does not
    answer within its budget answers ``False``, the same as a refusal."""
    limit = timeout if timeout is not None else timeout_for(args)
    try:
        proc = subprocess.run(["git", "-C", cwd, *args], capture_output=True, timeout=limit,
                              stdin=CHILD_STDIN)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def toplevel(path: str) -> str:
    """The working tree root that holds ``path``."""
    out = git(path, "rev-parse", "--show-toplevel")
    if not out:
        raise SyncError(f"not a git repository: {path}")
    return out


# --------------------------------------------------------------------------- #
# remotes, by address
# --------------------------------------------------------------------------- #
def url_key(url: str) -> Optional[str]:
    """``host/owner/repo`` for a network remote URL; None for a local path.

    ``https://user:tok@GitHub.com/Org/Repo.git``, ``git@github.com:org/repo``
    and ``ssh://git@github.com/org/repo/`` all give ``github.com/org/repo``.
    The key never carries the userinfo, so it is safe to send to a peer.
    """
    host, path = parse_remote_url(url)
    if not host or not path:
        return None
    path = path.strip("/")
    if path.lower().endswith(".git"):
        path = path[:-4]
    return f"{host.lower()}/{path.lower()}"


def remotes(repo: str) -> Dict[str, str]:
    """Remote name -> fetch URL."""
    out = git(repo, "remote", "-v", check=False)
    found: Dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[2] == "(fetch)":
            found.setdefault(parts[0], parts[1])
    return found


def remote_keys(repo: str) -> Dict[str, str]:
    """URL key -> local remote name. Two names for one address keep the first
    in ``git remote`` order."""
    keyed: Dict[str, str] = {}
    for name, url in remotes(repo).items():
        key = url_key(url)
        if key and key not in keyed:
            keyed[key] = name
    return keyed


def common_remotes(local: Dict[str, str], peer_keys: Iterable[str]) -> List[Tuple[str, str]]:
    """``(key, local remote name)`` for every address the peer also has."""
    wanted = set(peer_keys)
    return [(key, name) for key, name in local.items() if key in wanted]


def is_ancestor(repo: str, older: str, newer: str) -> bool:
    """Whether ``older`` is an ancestor of (or equal to) ``newer``."""
    return _ok(repo, "merge-base", "--is-ancestor", older, newer)


def tip_chain(repo: str, tips: Dict[str, str]) -> Tuple[List[str], List[Tuple[str, str]]]:
    """Order remote names from the oldest tip to the newest, or name the
    pairs that cannot be put on one line.

    Two remotes can be brought level with one local branch only when their
    tips are ancestor-related: sync onto the newest tip and the others
    fast-forward to it (claunch-y3tuk). ``incompatible`` lists every pair that
    is not, so the caller refuses before anything runs. Names with the same
    tip are interchangeable and keep their input order.
    """
    names = list(tips)
    bad: List[Tuple[str, str]] = []
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if tips[a] == tips[b]:
                continue
            if not (is_ancestor(repo, tips[a], tips[b])
                    or is_ancestor(repo, tips[b], tips[a])):
                bad.append((a, b))
    if bad:
        return [], bad
    ordered = sorted(
        names,
        key=lambda n: sum(1 for m in names
                          if m != n and is_ancestor(repo, tips[m], tips[n])),
    )
    return ordered, []


#: git config key that remembers which remote this repository syncs through.
REMOTE_CONFIG = "claunch.reposync.remote"


def choose_remote(repo: str, explicit: Optional[str] = None,
                  peer_keys: Optional[Iterable[str]] = None) -> str:
    """The local remote name to sync through.

    In order: the name given; the one remote whose address a peer shares;
    the remembered choice (:data:`REMOTE_CONFIG`); the only remote there is.
    Anything else is ambiguous and raises with the candidates listed.
    """
    names = remotes(repo)
    if explicit:
        if explicit not in names:
            raise SyncError(f"no remote named {explicit!r} (have: {', '.join(names) or 'none'})")
        return explicit
    if peer_keys is not None:
        shared = common_remotes(remote_keys(repo), peer_keys)
        if len(shared) == 1:
            return shared[0][1]
        if len(shared) > 1:
            raise SyncError(
                "the peer shares more than one remote address with this repository: "
                + ", ".join(f"{name} ({key})" for key, name in shared)
                + " -- name one with --remote"
            )
    remembered = git(repo, "config", "--get", REMOTE_CONFIG, check=False)
    if remembered and remembered in names:
        return remembered
    if len(names) == 1:
        return next(iter(names))
    raise SyncError(
        "cannot tell which remote to sync through "
        f"(have: {', '.join(names) or 'none'}) -- name one with --remote"
    )


def default_branch(repo: str, remote: str) -> str:
    """``master`` or ``main``: the first of :data:`DEFAULT_BRANCHES` that both
    the local repository and the remote-tracking refs have."""
    for name in DEFAULT_BRANCHES:
        if _ok(repo, "rev-parse", "--verify", "-q", f"refs/heads/{name}") and _ok(
            repo, "rev-parse", "--verify", "-q", f"refs/remotes/{remote}/{name}"
        ):
            return name
    for name in DEFAULT_BRANCHES:
        if _ok(repo, "rev-parse", "--verify", "-q", f"refs/heads/{name}"):
            return name
    raise SyncError("no master or main branch -- name one with --branch")


# --------------------------------------------------------------------------- #
# describe (what a peer is told)
# --------------------------------------------------------------------------- #
def _counts(repo: str, left: str, right: str) -> Optional[Tuple[int, int]]:
    out = git(repo, "rev-list", "--left-right", "--count", f"{left}...{right}", check=False)
    parts = out.split()
    if len(parts) != 2:
        return None
    return int(parts[0]), int(parts[1])


def describe(repo: str) -> dict:
    """What this clone looks like, without touching the network.

    Remote addresses travel as keys only. Per default branch, the local tip
    and, per remote that has a tracking ref for it, how far the local branch
    is ahead/behind that ref *as last fetched* -- ``fetched`` says the ref can
    be stale, because describing must not fetch.
    """
    keyed = remote_keys(repo)
    by_name = {name: key for key, name in keyed.items()}
    branches: Dict[str, dict] = {}
    for name in DEFAULT_BRANCHES:
        sha = git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{name}", check=False)
        if not sha:
            continue
        tracking = []
        for remote, key in by_name.items():
            ref = f"refs/remotes/{remote}/{name}"
            rsha = git(repo, "rev-parse", "--verify", "-q", ref, check=False)
            if not rsha:
                continue
            counts = _counts(repo, f"refs/heads/{name}", ref)
            tracking.append({
                "remote": remote, "key": key, "sha": rsha,
                "ahead": counts[0] if counts else None,
                "behind": counts[1] if counts else None,
                "fetched": True,
            })
        branches[name] = {"sha": sha, "tracking": tracking}
    return {
        "remotes": [{"name": name, "key": key} for key, name in keyed.items()],
        "branches": branches,
    }


# --------------------------------------------------------------------------- #
# plan
# --------------------------------------------------------------------------- #
UP_TO_DATE = "up-to-date"
FAST_FORWARD = "ff"
PUSH = "push"
REBASE = "rebase"


@dataclass
class Plan:
    repo: str
    remote: str
    branch: str
    local: str
    upstream: str
    action: str
    ahead: int
    behind: int
    #: unpushed commits (``upstream..local``), oldest first
    unpushed: List[str] = field(default_factory=list)
    #: which of them are merge commits
    merges: List[str] = field(default_factory=list)
    #: the worktree that has ``branch`` checked out, if any
    checkout: Optional[str] = None
    #: local branches that contain an unpushed commit (a rebase strands them)
    affected: List[str] = field(default_factory=list)

    @property
    def pushes(self) -> bool:
        return self.action in (PUSH, REBASE)

    @property
    def moves_local(self) -> bool:
        return self.action in (FAST_FORWARD, REBASE)

    def to_dict(self) -> dict:
        return {
            "repo": self.repo, "remote": self.remote, "branch": self.branch,
            "local": self.local, "upstream": self.upstream, "action": self.action,
            "ahead": self.ahead, "behind": self.behind,
            "unpushed": self.unpushed, "merges": self.merges,
            "checkout": self.checkout, "affected": self.affected,
        }


def checkout_of(repo: str, branch: str) -> Optional[str]:
    """The worktree path that has ``refs/heads/<branch>`` checked out."""
    out = git(repo, "worktree", "list", "--porcelain", check=False)
    path = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line == f"branch refs/heads/{branch}" and path:
            # git prints C:/... on Windows; callers compare it with OS paths.
            return os.path.normpath(path)
    return None


def worktrees_by_branch(repo: str) -> Dict[str, str]:
    """Branch name -> worktree path, for every checked-out branch."""
    out = git(repo, "worktree", "list", "--porcelain", check=False)
    found: Dict[str, str] = {}
    path = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line.startswith("branch refs/heads/") and path:
            found[line[len("branch refs/heads/"):]] = path
    return found


def _refs(repo: str, *filters: str) -> List[str]:
    out = git(repo, "for-each-ref", *filters, "--format=%(refname:short)", "refs/heads/",
              check=False)
    return [name for name in out.splitlines() if name]


def stranded_branches(repo: str, upstream: str, local: str, *,
                      exclude: Iterable[str] = ()) -> List[str]:
    """Local branches a rebase of ``upstream..local`` leaves on old commits.

    A rebase rewrites every unpushed commit -- the ``--no-ff`` landings and,
    measured, the side commits under them too. Two kinds of branch hold them:

    * built on the master line: they contain its oldest unpushed first-parent
      commit (every later one descends from it), with or without commits of
      their own -- a branch a session cut a minute ago counts;
    * built on an unpushed side commit and not landed yet (``--no-merged``).
      A work branch whose tip is already in ``local`` has nothing to carry
      over and is left out.
    """
    skip = set(exclude)
    found = set()
    line = git(repo, "rev-list", "--first-parent", "--reverse", f"{upstream}..{local}",
               check=False).splitlines()[:1]
    for sha in line:
        found.update(_refs(repo, "--contains", sha))
    for sha in unpushed_roots(repo, upstream, local):
        found.update(_refs(repo, "--contains", sha, "--no-merged", local))
    return sorted(found - skip)


def unpushed_roots(repo: str, upstream: str, local: str) -> List[str]:
    """The unpushed commits none of whose parents are unpushed. Every unpushed
    commit descends from one of them, so ``--contains`` on these alone finds
    every branch that holds any unpushed commit."""
    out = git(repo, "rev-list", "--parents", f"{upstream}..{local}", check=False)
    rows = [line.split() for line in out.splitlines() if line]
    inside = {row[0] for row in rows}
    return [row[0] for row in rows if not any(parent in inside for parent in row[1:])]


def fetch(repo: str, remote: str) -> None:
    git(repo, "fetch", "--quiet", remote)


def plan(repo: str, remote: str, branch: Optional[str] = None, *, do_fetch: bool = True) -> Plan:
    """Fetch ``remote`` and decide what bringing ``branch`` onto it takes."""
    repo = toplevel(repo)
    if do_fetch:
        fetch(repo, remote)
    branch = branch or default_branch(repo, remote)
    local = git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False)
    if not local:
        raise SyncError(f"no local branch {branch!r}")
    upstream = git(repo, "rev-parse", "--verify", "-q", f"refs/remotes/{remote}/{branch}", check=False)
    if not upstream:
        raise SyncError(f"{remote} has no branch {branch!r} (fetched)")
    counts = _counts(repo, local, upstream)
    if counts is None:
        raise SyncError(f"cannot compare {branch} with {remote}/{branch}")
    ahead, behind = counts
    if ahead == 0 and behind == 0:
        action = UP_TO_DATE
    elif ahead == 0:
        action = FAST_FORWARD
    elif behind == 0:
        action = PUSH
    else:
        action = REBASE
    unpushed = git(repo, "rev-list", "--reverse", f"{upstream}..{local}", check=False).splitlines()
    merges = git(repo, "rev-list", "--merges", "--reverse", f"{upstream}..{local}", check=False).splitlines()
    result = Plan(
        repo=repo, remote=remote, branch=branch, local=local, upstream=upstream,
        action=action, ahead=ahead, behind=behind, unpushed=unpushed, merges=merges,
        checkout=checkout_of(repo, branch),
    )
    if action == REBASE:
        result.affected = stranded_branches(repo, upstream, local, exclude=[branch])
    return result


# --------------------------------------------------------------------------- #
# execute
# --------------------------------------------------------------------------- #
@dataclass
class Result:
    plan: Plan
    new: str
    pushed: bool
    #: old sha -> new sha for every unpushed commit the rebase rewrote
    rewritten: Dict[str, str] = field(default_factory=dict)
    #: one ``git rebase --onto`` per affected branch (not run)
    restack: List[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "plan": self.plan.to_dict(), "new": self.new, "pushed": self.pushed,
            "rewritten": self.rewritten, "restack": self.restack,
        }


def _identity(repo: str, rev_range: str) -> Dict[tuple, str]:
    """(author, author date, subject, is-merge) -> sha over a range. A rebase
    keeps the authorship of every commit it replays, merges included
    (``--rebase-merges`` recreates them with ``merge -C``)."""
    fmt = "%H%x1f%an%x1f%ae%x1f%ad%x1f%s%x1f%P"
    out = git(repo, "log", "--date=raw", f"--format={fmt}", rev_range, check=False)
    found: Dict[tuple, str] = {}
    for line in out.splitlines():
        sha, an, ae, ad, subject, parents = (line.split("\x1f") + [""] * 6)[:6]
        found.setdefault((an, ae, ad, subject, len(parents.split()) > 1), sha)
    return found


def rewritten_map(repo: str, upstream: str, old_tip: str, new_tip: str) -> Dict[str, str]:
    """old -> new for the unpushed commits a rebase replaced (unchanged ones
    are left out)."""
    old = _identity(repo, f"{upstream}..{old_tip}")
    new = _identity(repo, f"{upstream}..{new_tip}")
    return {sha: new[key] for key, sha in old.items() if key in new and new[key] != sha}


def _conflicts(worktree: str) -> List[str]:
    return git(worktree, "diff", "--name-only", "--diff-filter=U", check=False).splitlines()


def _rebased_tip(p: Plan, scratch: str) -> str:
    """Rebase the local tip onto the upstream in a throwaway detached worktree,
    so neither the checked-out tree nor any other session's tree is touched
    until the result is known to be whole.

    The worktree is a temporary checkout under the worktrees root
    (:func:`worktree.temp_path`, kind ``rs``), where its removal is allowed
    (claunch-t9ska.12); ``scratch`` is no longer where it goes."""
    from . import worktree as worktree_mod
    from . import worktree_remove

    root = worktree_mod.repo_root(p.repo) or Path(p.repo)
    where, _ = worktree_mod.temp_path(root, "rs")
    # through worktree.create (claunch-t9ska.3), git worktree add only: a
    # rebase reads nothing the create hook brings
    try:
        worktree_mod.create(Path(root), os.path.basename(where), path=Path(where),
                            start=p.local, detach=True, plain=True,
                            purpose=worktree_mod.PURPOSE_TEMP)
    except worktree_mod.WorktreeError as exc:
        raise SyncError(str(exc)) from None
    try:
        if not _ok(where, "rebase", "--rebase-merges", "--quiet", p.upstream):
            files = _conflicts(where) or ["(unknown -- see git status)"]
            git(where, "rebase", "--abort", check=False)
            raise RebaseConflict(files)
        return git(where, "rev-parse", "HEAD")
    finally:
        # the one removal (claunch-t9ska.4): a link inside goes as itself
        worktree_remove.remove(p.repo, where, explicit=True, force=True)
        if os.path.lexists(where):
            worktree_remove.delete_directory(where)
        git(p.repo, "worktree", "prune", check=False)


def _move_branch(p: Plan, new: str, *, old: Optional[str] = None) -> None:
    """Move ``refs/heads/<branch>`` from ``old`` (default ``p.local``) to ``new``.

    A checked-out branch moves with ``reset --keep``: the tree follows, local
    edits survive, and git refuses (moving nothing) when an edited file is one
    the move would change. An idle branch moves with a compare-and-swap
    ``update-ref`` so a concurrent writer is detected, not overwritten.
    """
    old = old or p.local
    if p.checkout:
        head = git(p.checkout, "rev-parse", "HEAD")
        if head != old:
            raise SyncError(f"{p.branch} moved under the sync ({head[:8]} != {old[:8]}) -- run it again")
        git(p.checkout, "reset", "--keep", new)
    else:
        git(p.repo, "update-ref", f"refs/heads/{p.branch}", new, old)


def _push(p: Plan, sha: str) -> None:
    from .local_sync import require_pr
    require_pr(p.repo, p.remote, p.branch, "push")
    # never forced: a rejected push means the remote moved after the fetch
    _lfs_objects(p.repo, p.remote, sha, p.branch)
    git(p.repo, "push", "--quiet", p.remote, f"{sha}:refs/heads/{p.branch}")


def _lfs_objects(repo: str, remote: str, sha: str, branch: str) -> None:
    """Upload ``sha``'s LFS objects before its ref is pushed (claunch-r1mxf):
    the pre-push hook skips objects of commits a tracking ref reaches, and may
    not be installed at all. Raises :class:`SyncError`."""
    from . import lfs_push
    try:
        lfs_push.ensure_objects(repo, remote, sha,
                                base_refs=(f"refs/remotes/{remote}/{branch}",
                                           f"refs/remotes/{remote}/HEAD"),
                                timeout=lfs_push.upload_timeout(GIT_TIMEOUT))
    except lfs_push.LfsPushError as exc:
        raise SyncError(str(exc)) from None


def execute(p: Plan, *, scratch: str) -> Result:
    """Carry out a plan. Raises :class:`SyncError` (or :class:`RebaseConflict`)
    with nothing moved when the work cannot be finished whole."""
    if p.action == UP_TO_DATE:
        return Result(plan=p, new=p.local, pushed=False)
    from .local_sync import require_pr
    require_pr(p.repo, p.remote, p.branch, "generic sync")
    if p.action == FAST_FORWARD:
        _move_branch(p, p.upstream)
        return Result(plan=p, new=p.upstream, pushed=False)
    if p.action == PUSH:
        _push(p, p.local)
        return Result(plan=p, new=p.local, pushed=True)
    new = _rebased_tip(p, scratch)
    rewritten = rewritten_map(p.repo, p.upstream, p.local, new)
    # the local move goes first because it is the step that can refuse on
    # its own (reset --keep over an edited file); a refused push then puts
    # the branch back, so a failure leaves the local branch where the plan
    # found it and a rerun plans from the same old commits
    _move_branch(p, new)
    try:
        _push(p, new)
    except SyncError as exc:
        try:
            _move_branch(p, p.local, old=new)
        except SyncError as back:
            raise SyncError(
                f"{exc}; and {p.branch} could not be put back to {p.local[:8]} "
                f"({back}) -- it is at the unpushed rebase {new[:8]}"
            ) from None
        raise
    trees = worktrees_by_branch(p.repo)
    restack = [
        {
            "branch": name,
            "worktree": trees.get(name),
            "command": f"git rebase --onto {new} {p.local} {name}",
        }
        for name in p.affected
    ]
    return Result(plan=p, new=new, pushed=True, rewritten=rewritten, restack=restack)


# --------------------------------------------------------------------------- #
# work branches, namespaced by machine
# --------------------------------------------------------------------------- #
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def machine_prefix(machine: str) -> str:
    """A ref-safe, lower-cased form of a machine (relay) name."""
    cleaned = _UNSAFE.sub("-", machine.strip()).strip("-.").lower()
    if not cleaned:
        raise SyncError("no machine name to namespace the branch with")
    return cleaned


def shared_ref(machine: str, branch: str) -> str:
    """Where ``branch`` of ``machine`` lives on the shared remote. Session
    names are minted per daemon, so two machines can both have ``s118-x``."""
    return f"{machine_prefix(machine)}/{branch}"


def publish_branch(repo: str, remote: str, branch: str, machine: str, *,
                   force_with_lease: bool = False) -> str:
    """Push local ``branch`` to ``<machine>/<branch>`` on the remote. A
    rewrite of a branch already published needs ``force_with_lease``; the
    namespace is this machine's own, so nobody else's work is at stake."""
    sha = git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False)
    if not sha:
        raise SyncError(f"no local branch {branch!r}")
    target = shared_ref(machine, branch)
    from .local_sync import require_pr
    require_pr(repo, remote, target, "publish")
    _lfs_objects(repo, remote, sha, target)
    args = ["push", "--quiet"]
    if force_with_lease:
        args.append(f"--force-with-lease=refs/heads/{target}")
    git(repo, *args, remote, f"{sha}:refs/heads/{target}")
    return target


def receive_branch(repo: str, remote: str, machine: str, branch: str) -> Tuple[str, str]:
    """Fetch ``<machine>/<branch>`` from the remote into the local branch of
    the same name, fast-forward only. Returns ``(local branch, sha)``."""
    target = shared_ref(machine, branch)
    from .local_sync import require_pr
    require_pr(repo, remote, target, "receive")
    # a tracking ref follows the remote even across its rewrites ("+"); the
    # fast-forward check below guards the local branch, which is the one
    # that can hold work
    git(repo, "fetch", "--quiet", remote, f"+refs/heads/{target}:refs/remotes/{remote}/{target}")
    sha = git(repo, "rev-parse", f"refs/remotes/{remote}/{target}")
    current = git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{target}", check=False)
    if current and not _ok(repo, "merge-base", "--is-ancestor", current, sha):
        raise SyncError(
            f"local {target} has commits the remote one does not -- not a fast-forward"
        )
    holder = checkout_of(repo, target)
    if holder:
        git(holder, "merge", "--ff-only", "--quiet", sha)
    elif current:
        git(repo, "update-ref", f"refs/heads/{target}", sha, current)
    else:
        git(repo, "branch", "--quiet", target, sha)
    return target, sha
