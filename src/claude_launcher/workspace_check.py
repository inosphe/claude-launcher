"""Is this session standing in the repository its round's work belongs to?

A worker round decides its goal in ``intake`` and cuts its branch in
``branch-setup``. Nothing between the two asks *where* the branch is about to
be cut, and the answer is not always the right one: this machine has six
registered workspaces and dozens of linked worktrees under one of them, a
session's working directory is fixed by whoever spawned it, and a round whose
issue lives in one repository can be driven from another without anything
saying so. What it costs is not the branch -- that is cheap to throw away --
but the round: the work lands in a tree nobody was reviewing, and the mismatch
is usually noticed at the integration request, several steps too late.

So this is the measurement behind ``improv-worker``'s ``workspace-check``
gate. The exit code is the verdict and the gate is placed before the branch is
cut, so a wrong location is answered by a person rather than by a merge.

    claunch workspace check
    claunch workspace check --issue claunch-abcde
    claunch workspace check --session s704 --cwd .

Exit codes, in the shape the other gate tools use:

    0  every axis that could be measured agrees -- this is the right place
    1  at least one measurable axis disagrees -- the location is wrong
    2  nothing could be measured (no daemon, no issue, not a repository)

One and two are kept apart for the reason ``keepalive_check.py`` keeps them
apart: "I looked and it is false" and "I could not look" are fixed by
different actions. Both stop the gate, and the workflow sends both to the same
human approval, but the person reading the output needs to know which one they
are answering.

Three axes, measured independently and reported separately. A round is not
required to have all three -- an issueless round has no board record to
compare against, and a round with no daemon has no session record -- so each
axis reports "not measurable" rather than a verdict, and the exit code is 2
only when *none* of them produced one.

1. **The board's repository.** The issue names a workspace in its description
   frontmatter and carries the path of the board that minted it
   (``source_repo_path``). Either one is the repository the round belongs to,
   and the directory this tool runs in has to be inside it. The board path
   counts only when it is a directory on this machine: the board is shared
   between machines, and another machine's checkout path is no evidence about
   this one, so such an issue leaves the axis unmeasured rather than failed.
   When the issue names neither -- which is every issue this machine's
   embedded board mints, since ``br`` records no ``source_repo_path`` here --
   the database path the board answers with stands in for them: an embedded
   board lives at ``<repo>/.beads/``, and that prefix is the repository when
   it is the root of one (claunch-iv1ad). It fills the gap only when both
   declared sources are empty: an issue that contradicts itself is still a
   thing for a person, not something a second source may settle.

2. **The session's registered directory.** The daemon records the directory a
   session was spawned in. The work may legitimately move *within* that
   repository -- ``branch-setup`` creates a worktree and moves there -- so the
   comparison is between repositories, not between directories. A session that
   has wandered into another checkout fails here even when it has no issue at
   all, which is why this axis is worth having beside the first.

3. **Occupancy of a linked worktree.** Two live sessions in one linked worktree
   share a working tree and a checked-out branch: the second one's
   ``git switch -c`` moves the first one's files under it. The main checkout is
   deliberately excluded -- sessions share it all the time, and
   ``branch-setup`` resolves that case itself by cutting a worktree. So is the
   checking session's own reviewer child: ``reviewer-ensure`` spawns it with
   no worktree of its own, it reads and does not write, and it lives until the
   run ends -- counted, it failed every round after the first
   (claunch-kg3oe.1.1).

Everything here reaches the daemon through :mod:`claude_launcher.daemon_client`
and git through ``subprocess``. Nothing else is imported, and that is a
constraint rather than an accident: a gate runs under ``uv run --no-sync``,
which never populates a worktree's ``.venv``, so ``yaml`` is not importable and
neither is anything that imports it. That rules out the three helpers this
file would otherwise have used -- ``cli_beads.repo_root``,
``beads_meta.workspace_of`` and ``workspaces.get`` all reach ``store``, which
imports ``yaml`` at module level. The daemon has already done that resolution
on its side: ``GET /api/beads/<id>`` answers with the issue row, the workspace
name it declares, whether that name is registered, and the registered
workspaces themselves. Asking the daemon is therefore not a workaround, it is
the shorter path -- see ``tests/test_gates_run_this_checkout.py`` for the rule
this obeys and the three shipped gates that broke before it existed.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import quote, urlencode

from . import daemon_client

#: Windows long-path prefix. ``br`` records ``source_repo_path`` through it
#: (measured: ``\\?\F:\works\claude-launcher``), and the same directory read
#: through git or the daemon has no prefix, so the two never compare equal
#: until it is taken off.
LONG_PATH_PREFIX = "\\\\?\\"

#: A reviewer child no longer needs a name here: it stands in the worktree
#: with ``ro`` access (tree_access.default_access, claunch-fnu6g B), and the
#: occupancy axis counts writers only -- the role exception this module used
#: to carry is that rule now (claunch-fnu6g F).


def _norm(path: str) -> str:
    """A path in the one spelling two sources can be compared in.

    ``normcase`` is what makes this correct on Windows and a no-op elsewhere;
    ``realpath`` collapses the junction and drive-substitution that a worktree
    path can carry. A path that cannot be resolved is returned normalised
    anyway rather than raising -- a comparison against a directory that no
    longer exists is a real answer, and an exception here would be reported as
    "could not measure".
    """
    if not path:
        return ""
    if path.startswith(LONG_PATH_PREFIX):
        path = path[len(LONG_PATH_PREFIX):]
    try:
        return os.path.normcase(os.path.realpath(path))
    except OSError:
        return os.path.normcase(path)


def _local_dir(path: str) -> str:
    """``path`` normalised when it names a directory on this machine, else ``""``.

    ``source_repo_path`` is written by whichever machine's ``br`` minted the
    issue, and one board is shared between machines: on this board 1351 of
    3087 rows carry ``\\\\?\\F:\\works\\claude-launcher``, a Windows checkout,
    and are read here on Linux (claunch-workspace-check-issue-axis-fails-on-foreign-sour-tgvri). Stripped of its prefix
    that string is not absolute on POSIX, so :func:`_norm`'s ``realpath``
    glues it onto the working directory and the result can never equal any
    repository -- the axis failed every round on those issues. A path that is
    not an existing directory here says nothing about where this machine's
    copy of the repository is, so it is not a candidate. That includes a local
    checkout that has since been deleted: from this side the two cannot be
    told apart, and "cannot measure" is the answer that holds for both.
    """
    if not path:
        return ""
    bare = path[len(LONG_PATH_PREFIX):] if path.startswith(LONG_PATH_PREFIX) else path
    if not os.path.isabs(bare) or not os.path.isdir(bare):
        return ""
    return _norm(bare)


def _board_repo(db: str) -> str:
    """The repository an embedded board's database sits in, or ``""``.

    ``GET /api/beads/<id>`` answers with ``db``, the database file behind the
    board that minted the issue. This machine's embedded board keeps it at
    ``<repo>/.beads/…``, so the directory above the ``.beads`` ancestor is the
    candidate repository -- but only when it is the root of one. A nested
    board (``<repo>/sub/.beads``) and a board a person pointed somewhere else
    both have a ``.beads`` above them and no repository, and calling that
    prefix a repository would hand the axis a wrong answer it reports as ok.
    A shared-server board has no path here at all and answers ``""``, which
    leaves the axis unmeasured exactly as before (claunch-iv1ad).
    """
    if not db:
        return ""
    bare = db[len(LONG_PATH_PREFIX):] if db.startswith(LONG_PATH_PREFIX) else db
    if not os.path.isabs(bare):
        return ""
    candidate = Path(bare)
    while candidate != candidate.parent:
        if candidate.name == ".beads":
            root = candidate.parent
            if not root.is_dir():
                return ""
            here = _norm(str(root))
            return here if repo_of(str(root)) == here else ""
        candidate = candidate.parent
    return ""


def _oneline(exc: Exception, limit: int = 160) -> str:
    """An exception as one short line.

    The daemon relays ``br``'s own failure text, which is a JSON object over
    eight lines. An axis is a line in a gate's output and a line in the
    approval a person reads; eight lines of a nested error body inside one of
    them buries the other two axes.
    """
    text = " ".join(str(exc).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _git(cwd: str, *args: str) -> str:
    """One git answer, or ``""`` when git cannot answer it."""
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, *args],
            capture_output=True, text=True, check=False, encoding="utf-8",
            errors="replace",
        )
    except OSError:
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def repo_of(path: str) -> str:
    """The repository that owns ``path``, normalised, or ``""``.

    ``--git-common-dir`` is the one git answer that is the same from the main
    checkout and from every worktree cut from it, which is exactly the property
    this comparison needs -- ``cli_beads.repo_root`` picks it for the same
    reason, about the same question.
    """
    common = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        return ""
    return _norm(str(Path(common).parent))


def is_linked_worktree(path: str) -> bool:
    """Whether ``path`` sits in a linked worktree rather than the main checkout."""
    git_dir = _git(path, "rev-parse", "--path-format=absolute", "--git-dir")
    common = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not git_dir or not common:
        return False
    return _norm(git_dir) != _norm(common)


class Axis:
    """One comparison, its verdict, and the line a person reads.

    ``ok`` is True, False, or None for "not measurable" -- the same three
    values a cflow checklist item carries, and for the same reason: a check
    that could not run has not said "no", and collapsing the two loses the
    only information that tells a reader what to do next.
    """

    def __init__(self, name: str, ok, detail: str) -> None:
        self.name = name
        self.ok = ok
        self.detail = detail

    def line(self) -> str:
        mark = {True: "ok  ", False: "FAIL", None: "?   "}[self.ok]
        return f"  [{mark}] {self.name}: {self.detail}"


def issue_axis(client, issue_id: str, here_repo: str, board_cwd: str = "", expected_db: str = ""):
    """Axis 1 -- the repository the issue's board and workspace name point at.

    Two sources, and they are asked for together because ``GET
    /api/beads/<id>`` answers with both: the workspace the description
    declares (resolved against the registered workspaces on the daemon's side)
    and the path of the board that minted the issue. They normally agree. When
    they do not, this axis does not pick a winner: an issue whose own record
    contradicts itself is a thing for a person to look at, so it reports "not
    measurable" with both values printed.

    When a board directory is supplied, ask the daemon for that board only.
    Issue identifiers are not unique across boards.
    """
    if not issue_id:
        return Axis("issue", None, "no issue id -- this round has no board record to compare against")
    # The id is not always a board id. ``--from-run`` reads
    # ``data.claim.issue`` verbatim, and a round that put a description there
    # killed the probe: ``urllib`` raises ``http.client.InvalidURL`` for a path
    # holding a space or a control character, and that is not a
    # ``DaemonClientError``, so the axis could not fold it into "cannot tell"
    # (claunch-1wjgd). Encoding the path segment keeps the failure where it
    # belongs -- the daemon answers "no such issue" and the axis reports it as
    # unmeasurable. This is also what the rest of the client code does with a
    # path segment (cli_shell, cli_mesh, cli_data_apply, search_mcp). The
    # alternative -- rejecting ids that do not match the board's id shape
    # before asking -- would fold a valid but unusual id into "unmeasurable"
    # without needing to, so encoding is chosen instead.
    try:
        path = f"/api/beads/{quote(issue_id, safe='')}"
        if board_cwd:
            path += "?" + urlencode({"cwd": os.path.abspath(board_cwd), "strict": "1"})
        payload = client.get(path)
    except daemon_client.DaemonClientError as exc:
        return Axis("issue", None, f"cannot read {issue_id}: {_oneline(exc)}")
    if not isinstance(payload, dict):
        return Axis("issue", None, f"cannot read {issue_id}: the daemon answered {type(payload).__name__}")
    if expected_db and (not payload.get("db") or _norm(str(payload["db"])) != _norm(expected_db)):
        return Axis("issue", None, f"cannot read {issue_id}: the board database changed")

    wanted = {}
    name = str(payload.get("workspace") or "")
    if name and payload.get("workspace_known"):
        for row in payload.get("workspaces") or []:
            if isinstance(row, dict) and row.get("name") == name and row.get("path"):
                wanted[f"workspace {name!r}"] = _norm(str(row["path"]))
    issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else {}
    board = str((issue or {}).get("source_repo_path") or "")
    elsewhere = ""
    if board:
        local = _local_dir(board)
        if local:
            wanted["the board that minted it"] = local
        else:
            elsewhere = board

    if not wanted and elsewhere:
        return Axis(
            "issue",
            None,
            f"{issue_id} was minted by a board at {elsewhere}, which is not a directory "
            f"on this machine (another machine's checkout) -- nothing here to compare against",
        )
    if not wanted:
        derived = _board_repo(str(payload.get("db") or ""))
        if derived:
            wanted["derived from the board database"] = derived
    if not wanted:
        return Axis(
            "issue",
            None,
            f"{issue_id} names no workspace this machine has registered and no "
            f"source repository -- nothing to compare against",
        )
    if len(set(wanted.values())) > 1:
        pairs = "; ".join(f"{k} -> {v}" for k, v in wanted.items())
        return Axis("issue", None, f"{issue_id} contradicts itself ({pairs}) -- a person has to read it")

    want = next(iter(wanted.values()))
    where = ", ".join(wanted)
    if not here_repo:
        return Axis("issue", None, f"{issue_id} belongs to {want} ({where}), but this directory is in no repository")
    if here_repo == want:
        return Axis("issue", True, f"{issue_id} belongs to {want} ({where}), and that is this repository")
    return Axis(
        "issue",
        False,
        f"{issue_id} belongs to {want} ({where}), but this directory is in {here_repo}",
    )


def session_axis(client, session: str, here_repo: str):
    """Axis 2 -- the repository the daemon spawned this session into.

    Repositories, not directories: ``branch-setup`` moves a session into a
    worktree it cuts itself, and on a second round the session is standing
    there rather than where it was spawned. That move is the workflow working
    as written, so comparing directories would fail every round after the
    first. Leaving the repository is the thing this axis is for.
    """
    if not session:
        return Axis("session", None, "no session name -- pass --session or run this inside the session")
    try:
        # The name is caller input (``--session``, ``$CLAUNCH_SESSION``) and
        # this axis, ``_access_of`` and the two reads in ``main`` all build a
        # path from it. A space or a control character used to raise
        # ``http.client.InvalidURL`` inside ``urllib`` before the request left
        # -- not a ``DaemonClientError``, so it escaped the gate instead of
        # being folded into "cannot tell" (claunch-1wjgd.1). Encoding keeps the
        # failure where it belongs: the daemon answers "no such session" and
        # the axis reports it as unmeasurable. Rejecting names that do not look
        # like session names is the alternative the issue axis already ruled
        # out (claunch-1wjgd): it would fold a valid-but-unusual name into
        # "unmeasurable" without asking.
        info = client.get(f"/api/sessions/{quote(session, safe='')}")
    except daemon_client.DaemonClientError as exc:
        return Axis("session", None, f"cannot read the record for {session!r}: {_oneline(exc)}")
    registered = str((info or {}).get("cwd") or "") if isinstance(info, dict) else ""
    if not registered:
        return Axis("session", None, f"the record for {session!r} carries no working directory")
    want = repo_of(registered)
    if not want:
        return Axis("session", None, f"{session} is registered in {_norm(registered)}, which is in no repository")
    if not here_repo:
        return Axis("session", None, f"{session} was spawned into {want}, but this directory is in no repository")
    if here_repo == want:
        return Axis("session", True, f"{session} was spawned into {want}, and that is this repository")
    return Axis("session", False, f"{session} was spawned into {want}, but this directory is in {here_repo}")



#: The session list the occupancy axis reads: the ``occupancy`` field preset
#: (daemon/session_listing.py), with ``state=current`` named (claunch-0ephi.9).
#: An archived record carries neither a location nor a live process, so it can
#: never be an occupant; an exited record that is not archived still carries
#: its location and stays in. ``?cwd=`` stays off -- it filters on the display
#: value, and who stands here is decided from the location records
#: (claunch-fnu6g F).
ROSTER_PATH = "/api/sessions?fields=occupancy&state=current"
#: Every linked-worktree ownership record and the deploy backfill's report
#: (claunch-fnu6g A). The axis reads the record of the worktree it stands in:
#: who owns it and who holds a co-writer grant.
TREES_PATH = "/api/trees"
#: A session's effective ro/rw -- the same answer the cflow2 start check
#: reads (claunch-fnu6g B), so the write judgement has one rule
#: (``tree_access.resolve_access``) and this tool does not restate it.
ACCESS_PATH = "/api/sessions/{name}/access"


def occupancy_axis(client, session: str, here: str, *, strict_unknown: bool = False):
    """Axis 3 -- does another *writable* session stand in this linked worktree?

    Only linked worktrees. Sessions share the main checkout routinely and
    ``branch-setup`` is written for exactly that case (it cuts a worktree when
    the checkout is shared), so flagging it here would stop every round that
    the workflow already handles.

    The judgement is made from records, never from ``work_cwd``
    (claunch-fnu6g F): a session stands here when its *location record*
    (``SessionDef.location``, written by spawn/branch-setup/migrate/backfill)
    names this worktree, and it is a second writer only when the daemon's
    access answer calls it ``rw``. ``work_cwd`` is the transcript's last
    directory and an inference over branch prefixes; it only ever warns on the
    dashboard and is not read here.

    Three outcomes, and the first is the one this change exists for:

    * no tree record -- ``ok`` with a line that says the occupancy was **not
      judged** ("no ownership record"). A silent pass would not tell a reader
      apart from a judged one, and the record is what a later incident reads.
    * a record and at least one other ``rw`` session -- ``FAIL``. The line
      names the owner, and when a writer is neither the owner nor a co-writer
      it says how a person lets it in (override = co-writer grant from the
      workspace gate) or hands the tree over (take over, people only).
    * a record and only ``ro`` sessions (a reviewer child, somebody's idle
      quick-fork) -- ``ok``, naming them: a reviewer reads and does not write,
      and the role exception this axis used to carry is now just this rule
      (claunch-fnu6g B). Every standing session is asked for its access answer,
      quick-forks included: the daemon answers ``ro`` for one by default, but a
      person who set it ``rw`` in the dashboard must count as a writer, because
      the start check reads the same answer (``resolve_access`` puts the
      explicit value first).

    ``strict_unknown`` is kept for the callers that pass it (``cli_workspace``
    pins it before a write): a session whose only location evidence is a broken
    ``work_cwd`` answers None ("cannot place"), and a recordless tree with a
    writer standing in it answers None too -- that caller refuses unless the
    answer is ``True``, and "a writer stands here but no record names an owner"
    is not a confirmed clearance.
    """
    if not is_linked_worktree(here):
        return Axis("occupancy", None,
                    "this is the main checkout, not a linked worktree -- branch-setup handles sharing")
    try:
        # The ``occupancy`` preset carries every key read below (name, status,
        # location, quick_fork_of). No ``?cwd=`` filter: that is a display
        # filter, and who stands here is decided from the records below.
        payload = client.get(ROSTER_PATH)
    except daemon_client.DaemonClientError as exc:
        return Axis("occupancy", None, f"cannot list sessions: {_oneline(exc)}")
    rows = payload.get("sessions") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return Axis("occupancy", None, "the daemon's session list is not a list")
    mine = _norm(here)
    standing = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("name") == session or row.get("status") == "exited":
            continue
        loc = row.get("location")
        path = str(loc.get("path") or "") if isinstance(loc, dict) else ""
        if path and _norm(path) == mine:
            standing.append(row)
        elif strict_unknown and not path and row.get("work_cwd_error"):
            # A caller that pins the answer before a write (cli_workspace)
            # treats "cannot place this session" as no verdict, not as "clear":
            # its only location evidence is broken, so the records do not
            # place it anywhere.
            return Axis("occupancy", None,
                        f"cannot place {row.get('name') or '?'}: its saved work location "
                        f"is invalid ({row.get('work_cwd_error')})")
    record, problem = _tree_record(client, mine)
    if problem:
        return Axis("occupancy", None, f"cannot read the tree records: {problem}")
    writers, readers = [], []
    for row in standing:
        name = str(row.get("name") or "?")
        writes, why = _access_of(client, name)
        if writes is None:
            return Axis("occupancy", None, f"cannot read the access record of {name}: {why}")
        fork = row.get("quick_fork_of")
        if fork:
            # ``quick_fork_of`` is a label here, never a verdict (claunch-fnu6g
            # F). The daemon answers ``ro`` for a quick-fork by default
            # (tree_access.default_access), so claunch-vzqck's idle fork stays
            # a reader -- but a person who set it ``rw`` in the dashboard is a
            # writer, and ``resolve_access`` puts that explicit value first.
            # The answer asked for is the one the start check reads.
            why = f"quick-fork of {fork}; {why}"
        (writers if writes else readers).append((name, why))
    if record is None:
        detail = "no ownership record for this worktree -- occupancy was not judged"
        if writers:
            names = ", ".join(n for n, _ in writers)
            if strict_unknown:
                return Axis("occupancy", None,
                            f"no ownership record for this worktree while {names} with write "
                            "access stands here -- occupancy could not be confirmed; a person "
                            "confirms which session owns this tree (the record then names it) or "
                            "hands the tree over (take over, people only), and the decision is "
                            "written on the issue")
            detail += f" (rw session(s) standing here: {names})"
        return Axis("occupancy", True, detail)
    owner = str(record.get("owner") or "")
    co_writers = [str(w.get("session")) for w in record.get("co_writers") or []
                  if isinstance(w, dict)]
    if writers:
        names = ", ".join(n for n, _ in writers)
        detail = (f"{len(writers)} other live session(s) with write access stand in this worktree "
                  f"({names}) -- one working tree, one checked-out branch, two writers; "
                  f"the record's owner is {owner or '(none)'}")
        outsiders = [n for n, _ in writers if n != owner and n not in co_writers]
        if outsiders:
            detail += (f"; {', '.join(outsiders)} is neither the owner nor a co-writer -- "
                       "a person lets it in with override (a co-writer grant from the workspace "
                       "gate) or take over the tree (owner hand-over, people only)")
        return Axis("occupancy", False, detail)
    if readers:
        names = ", ".join(f"{n} ({w})" for n, w in readers)
        return Axis("occupancy", True,
                    f"only read-only session(s) stand in this linked worktree ({names}) -- "
                    "they read and do not write")
    return Axis("occupancy", True,
                f"no other live session stands in this linked worktree "
                f"(record owner {owner or '(none)'})")


def _tree_record(client, mine: str):
    """``(record, problem)`` for the worktree at ``mine``; ``(None, "")`` when
    no record exists (the main checkout, or a tree the records do not name)."""
    try:
        doc = client.get(TREES_PATH)
    except daemon_client.DaemonClientError as exc:
        return None, _oneline(exc)
    trees = doc.get("trees") if isinstance(doc, dict) else None
    if not isinstance(trees, list):
        return None, "the daemon's tree records are not a list"
    for rec in trees:
        if isinstance(rec, dict) and _norm(str(rec.get("path") or "")) == mine:
            return rec, ""
    return None, ""


def _access_of(client, name: str):
    """``(writes, reason)`` for a session: True for ``rw``, False for ``ro``,
    ``(None, why)`` when the daemon could not answer.

    The reason carries the answer's ``source``: ``explicit`` is a person's
    value and ``default`` is a rule (``quick-fork_of``, a role, a location
    record), so a reader can tell "a person let this one write" from "nothing
    named it, so it reads". That distinction is what keeps claunch-vzqck
    whole -- a quick-fork with no explicit record still answers ``ro`` from
    ``default_access`` -- while an explicit ``rw`` is honoured.
    """
    try:
        # Same encoding as ``session_axis``: the name goes into a path segment
        # here too, and an unencoded space raised ``InvalidURL`` past this
        # function's ``DaemonClientError`` catch (claunch-1wjgd.1).
        info = client.get(ACCESS_PATH.format(name=quote(name, safe="")))
    except daemon_client.DaemonClientError as exc:
        return None, _oneline(exc)
    if not isinstance(info, dict):
        return None, "the daemon's access answer is not an object"
    access = str(info.get("access") or "")
    reason = str(info.get("reason") or "")
    source = str(info.get("source") or "")
    if access in ("ro", "rw"):
        why = reason or source or "the daemon answered"
        if source and source not in why:
            why = f"{why} ({source})"
        return access == "rw", why
    return None, f"unknown access {access!r}"


def add_arguments(ap: argparse.ArgumentParser) -> None:
    """Shared options for the installed CLI and the checkout gate."""
    ap.add_argument("--session", default=os.environ.get("CLAUNCH_SESSION", ""),
                    help="the session to check (default: $CLAUNCH_SESSION)")
    issue = ap.add_mutually_exclusive_group()
    issue.add_argument("--issue", default="",
                       help="the round's issue id (default: the one on the session's record)")
    issue.add_argument("--no-issue", action="store_true",
                       help="this round has no issue, even if the session record names one")
    ap.add_argument("--cwd", default="",
                    help="the directory to judge (default: the working directory)")
    ap.add_argument("--board-cwd", default="",
                    help="resolve the issue on this directory's board only")
    ap.add_argument("--from-run", action="store_true",
                    help="take the arguments a v2 probe cannot spell from the run's "
                         f"data: --cwd/--board-cwd from {RUN_MOVE_ENV} (worktree, "
                         f"board_cwd; null worktree = the working directory) and the "
                         f"issue from {RUN_CLAIM_ENV} (issue; null = --no-issue). "
                         "Arguments given explicitly win (claunch-1uvx5.5)")


#: The run data a v2 probe carries (``runtime.verify_env``): the session's
#: work location and the round's claim. ``--from-run`` reads them so the
#: engine can run the check itself instead of an agent copying the values
#: into a command (improv-worker-v2 ``workspace-check``, claunch-1uvx5.5).
RUN_MOVE_ENV = "CFLOW_DATA_WORKSPACE_MOVE"
RUN_CLAIM_ENV = "CFLOW_DATA_CLAIM"


def apply_run_data(args: argparse.Namespace,
                   env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Fill ``args`` from the run data for ``--from-run``. Returns why it
    cannot (an unreadable value), or None. A value that is absent reads as
    "no work location recorded" / "no issue" -- the same reading the
    workflow's prompt gave the agent."""
    env = os.environ if env is None else env

    def load(name: str) -> Any:
        text = (env.get(name) or "").strip()
        if not text:
            return {}
        try:
            return json.loads(text)
        except ValueError:
            raise ValueError(f"{name} is not JSON")

    try:
        move, claim = load(RUN_MOVE_ENV), load(RUN_CLAIM_ENV)
    except ValueError as exc:
        return str(exc)
    if not isinstance(move, dict) or not isinstance(claim, dict):
        return f"{RUN_MOVE_ENV} / {RUN_CLAIM_ENV} must be objects"
    worktree = str(move.get("worktree") or "")
    if worktree and not args.cwd:
        args.cwd = worktree
        if not args.board_cwd:
            args.board_cwd = str(move.get("board_cwd") or "")
    if not args.issue and not args.no_issue:
        issue = str(claim.get("issue") or "")
        if issue:
            args.issue = issue
        else:
            args.no_issue = True
    return None


def check(args: argparse.Namespace) -> int:
    """Measure the location without starting or modifying the daemon."""
    if getattr(args, "from_run", False):
        why = apply_run_data(args)
        if why:
            print(f"cannot tell: --from-run: {why}")
            return 2
    here = os.path.abspath(args.cwd or os.getcwd())
    here_repo = repo_of(here)
    board_cwd = getattr(args, "board_cwd", "")
    if board_cwd and not os.path.isdir(board_cwd):
        print(f"cannot tell: board directory does not exist: {board_cwd}")
        return 2

    # connect(), not ensure_running(): a check must not start a daemon.
    client = daemon_client.connect()
    if client is None:
        print(f"standing in: {_norm(here)}")
        print("  [?   ] all axes: the daemon is not reachable, so neither the issue nor "
              "the session record can be read")
        print("cannot tell: nothing could be measured. Start the daemon and run this again.")
        return 2

    issue_id = args.issue
    if not issue_id and args.session and not getattr(args, "no_issue", False):
        try:
            # ``--session`` is caller input; encoding keeps an unusable value
            # from raising ``InvalidURL`` past the gate (claunch-1wjgd.1).
            info = client.get(f"/api/sessions/{quote(args.session, safe='')}")
            if isinstance(info, dict):
                issue_id = str(info.get("issue") or "")
        except daemon_client.DaemonClientError:
            issue_id = ""

    # The daemon exposes an explicitly selected worktree only after checking
    # the saved record against Git. The authorization is scoped to its issue
    # and board; a later, unrelated issue still receives the ordinary verdict.
    approved = False
    expected_db = ""
    if args.session and args.session == os.environ.get("CLAUNCH_SESSION"):
        try:
            # Encoded like the read above -- both take an environment value
            # (claunch-1wjgd.1).
            info = client.get(f"/api/sessions/{quote(args.session, safe='')}")
        except daemon_client.DaemonClientError:
            info = None
        if isinstance(info, dict) and info.get("work_cwd_error"):
            print(f"cannot tell: saved work location is invalid: {info['work_cwd_error']}")
            return 2
        if isinstance(info, dict) and board_cwd:
            selected = str(info.get("work_cwd") or "")
            selected_board = str(info.get("work_board_cwd") or "")
            if selected_board and _norm(selected_board) == _norm(board_cwd):
                expected_db = str(info.get("work_board_db") or "")
            approved = ("work_cwd_issue" in info and selected and selected_board and
                        str(info["work_cwd_issue"] or "") == issue_id and
                        _norm(selected) == _norm(here) and _norm(selected_board) == _norm(board_cwd))
    axes = [
        issue_axis(client, issue_id, here_repo, board_cwd, expected_db),
        session_axis(client, args.session, here_repo),
        occupancy_axis(client, args.session, here, strict_unknown=bool(approved)),
    ]
    if approved:
        axes = [Axis(a.name, True, a.detail + " (user selected this work location for this issue)")
                if a.name in ("issue", "session") and a.ok is False else a for a in axes]

    print(f"standing in: {_norm(here)}")
    print(f"repository:  {here_repo or '(none -- git does not claim this directory)'}")
    for axis in axes:
        print(axis.line())

    failed = [a for a in axes if a.ok is False]
    if failed:
        print(
            "MISMATCH: this is not the place this round's work belongs to "
            f"({', '.join(a.name for a in failed)}). Cutting a branch here puts the "
            "work in a tree nobody is reviewing."
        )
        return 1
    if board_cwd and issue_id and axes[0].ok is None:
        print("cannot tell: the issue could not be checked on the specified board")
        return 2
    if approved and axes[2].ok is None:
        print("cannot tell: occupancy of the selected worktree could not be checked")
        return 2
    if not any(a.ok is True for a in axes):
        print(
            "cannot tell: no axis produced a verdict. The location is unjudged, "
            "which is not the same as judged correct."
        )
        return 2
    print("MATCH: every axis that could be measured says this is the right place.")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_arguments(ap)
    return check(ap.parse_args(argv[1:]))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
