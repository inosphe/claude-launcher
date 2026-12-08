"""Reconcile a leader's landing queue with the open pull requests on the forge.

2026-11-28: three landing requests never reached the leader's queue and their
pull requests sat for three hours. Nothing reported it -- the batch window only
opens when the queue has rows, and an empty queue means the preflight never
runs. This module is the check that looks from the other side: it reads the
``landing`` collection rows of every cflow2 run under a checkout and compares
their ``pr_number`` values with the pull requests ``gh`` says are open, in both
directions.

What it reports (``docs/cflow-v2.md`` 2.7 for the collection contract):

* ``row_missing`` -- an open pull request no landing row names;
* ``row_stale_closed`` -- a landing row whose pull request is not open. The
  label is ``merged`` / ``closed`` / ``unknown``: ``gh pr list --state open``
  only says the PR is absent from that list, so the stale rows are asked one
  at a time (``gh pr view <n> --json state,mergedAt``) to separate a merged
  landing (cleanup) from a pull request closed unmerged (a signal the leader
  must see);
* ``row_stale_base`` -- a landing row whose recorded ``base`` and its pull
  request's ``baseRefName`` disagree. A row base equal to the PR base is
  normal for a stacked PR (the PR bases on the parent branch), so when the two
  agree but differ from the ``--base`` argument the row is listed under
  ``row_base_info`` for information and does not make the audit a finding; a
  row that recorded no base is listed there too with ``row_base`` set to
  ``unknown``.

Rows whose collection status has settled (``landed`` / ``rejected``,
``landing-queue.status.settled``) are listed under ``rows_settled`` and are
not judged stale: the collection keeps them until the run's lifecycle drops
them (``drop: settled``), so calling a finished landing a "closed PR" would
report it on every run. ``row_missing_complete`` is false when a scope's rows
could not be read, so a reader knows a non-empty ``row_missing`` may be missing
the unread scope's side.

Nothing here decides a landing. The exit code is 0 on every path -- this is a
report, not a gate -- and anything the report could not measure is carried in
``cannot_tell`` (``{"gh": ..., "rows": {<scope>: ...}}``) rather than being
folded into an empty list that reads as "clean". ``status`` is one of
``clean`` / ``findings`` / ``cannot_tell``.

The ``mergeable`` / ``mergeStateStatus`` fields are never requested: this
repository has measured them returning ``UNKNOWN`` often enough that a verdict
built on them would move on its own. Only ``state``, ``headRefOid`` and
``baseRefName`` are read.

Every ``gh`` call names its repository with ``-R <host>/<owner>/<repo>``
(:func:`forge_repo`), read from the checkout's landing remote
(``claunch.pr.remote``, else its only GitHub remote). Without it ``gh`` asks
its default host, which for a checkout landing on a GitHub Enterprise host is
another forge: every ``gh pr view`` failed, every stale row stayed
``unknown`` and no landed row settled (claunch-rw7hy). A remote that cannot be
read is ``cannot_tell`` -- the audit does not fall back to ``github.com``.

The readers are arguments of :func:`audit` so the tests can feed a forge and a
set of run slots without a network or a daemon.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

#: The executable, resolved on ``PATH``.
GH = "gh"

#: Fields ``gh pr list`` is asked for. ``mergeable`` and ``mergeStateStatus``
#: are deliberately absent (see the module docstring). ``headRefOid`` is the
#: tip a landing row must carry -- a train stacks by tip and a row without one
#: lands nothing -- so the list that becomes rows can be written without a
#: second forge call per PR.
OPEN_FIELDS = "number,headRefName,headRefOid,baseRefName"

#: Fields ``gh pr view`` is asked for on a row whose PR is not open.
VIEW_FIELDS = "state,mergedAt"

#: Seconds one ``gh`` call may take. A forge that is down must not hold a
#: report that is meant to run every window.
OPEN_TIMEOUT = 120.0
VIEW_TIMEOUT = 30.0

#: How many open PRs to ask for. The forge caps at 100 by default; a landing
#: audit that silently missed the 101st open PR would reproduce the very blind
#: spot it exists to close.
OPEN_LIMIT = 1000

#: ``status`` values.
CLEAN = "clean"
FINDINGS = "findings"
CANNOT_TELL = "cannot_tell"

#: Labels of a row whose pull request is not open.
MERGED = "merged"
CLOSED = "closed"
UNKNOWN = "unknown"

#: Landing statuses whose row has already settled (``improv-common.yaml``
#: ``landing-queue.status.settled``). The collection keeps them until the run
#: finishes and its lifecycle drops them (``drop: settled``), so they are not
#: stale: a ``landed`` row's PR is merged and a ``rejected`` row's landing was
#: declined. They are listed under ``rows_settled`` for information and are
#: left out of ``row_stale_closed`` so a finished landing is not reported as a
#: closed PR forever.
SETTLED = ("landed", "rejected")

RowsOf = Callable[[str], Tuple[List[Dict[str, Any]], Dict[str, str]]]
PrsOf = Callable[..., Tuple[Optional[Dict[int, Dict[str, Any]]], Optional[str]]]
ViewOf = Callable[..., Tuple[Optional[str], Optional[str]]]


# --------------------------------------------------------------------------- #
# the landing rows
# --------------------------------------------------------------------------- #
def _row(scope: str, state: Dict[str, Any], item: Dict[str, Any]) -> Dict[str, Any]:
    number = item.get("pr_number")
    try:
        number = int(number) if number is not None else None
    except (TypeError, ValueError):
        number = None
    return {
        "scope": scope,
        "workflow": state.get("workflow"),
        "issue": item.get("issue"),
        "branch": item.get("branch"),
        "tip": item.get("tip"),
        "status": item.get("status"),
        "pr_number": number,
        "pr_url": item.get("pr_url"),
        "base": item.get("base"),
    }


def landing_rows(repo: str) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
    """``(rows, unreadable)`` from the landing collection of every cflow2 run
    in ``repo``. ``unreadable`` maps a scope to why its state could not be
    read; a scope that fails is left out of ``rows`` and does not stop the
    others (a run being migrated must not blind the whole check).

    The slot layout and the ``collections.landing.items`` shape are the
    contract :mod:`claude_launcher.cflow2.store` and
    :mod:`claude_launcher.daemon.merge_status` already read; this function only
    reuses it (``list_scopes`` + ``RunStore.load_state``).
    """
    from .cflow2 import store as store2

    try:
        scopes = store2.list_scopes(repo)
    except Exception as exc:  # noqa: BLE001 -- reported, not raised
        return [], {"*": f"cannot list cflow2 runs: {type(exc).__name__}: {exc}"}
    if not scopes:
        return [], {}

    rows: List[Dict[str, Any]] = []
    unreadable: Dict[str, str] = {}
    for scope in scopes:
        try:
            st = store2.RunStore(repo, scope)
            if not st.exists():
                continue
            state = st.load_state()
        except Exception as exc:  # noqa: BLE001 -- one bad scope, not the audit
            unreadable[scope] = f"{type(exc).__name__}: {exc}"
            continue
        items = ((state.get("collections") or {}).get("landing") or {}).get("items") or []
        for item in items:
            if isinstance(item, dict):
                rows.append(_row(scope, state, item))
    return rows, unreadable


# --------------------------------------------------------------------------- #
# the forge
# --------------------------------------------------------------------------- #
def forge_repo(repo: str) -> Tuple[Optional[str], Optional[str]]:
    """``("<host>/<owner>/<repo>", None)`` -- the ``-R`` value of the checkout's
    landing remote -- or ``(None, reason)``.

    The landing remote is the one ``claunch.pr.remote`` names (the remote the
    PR flow opens pull requests on, ``ghcli.repository_hosts``); without that
    key, the checkout's only remote on a host. Several hosted remotes and no
    key, a key naming a missing remote, or no hosted remote at all is a reason:
    guessing would ask another forge, which is the failure this exists for."""
    from . import ghcli

    try:
        rows = ghcli.repository_hosts(repo)
    except Exception as exc:  # noqa: BLE001 -- a reason, never a raise
        return None, f"landing remote unreadable: {type(exc).__name__}: {exc}"
    usable = [r for r in rows if r.get("host") and r.get("slug")]
    errors = [r["error"] for r in rows if r.get("error")]
    if errors:
        return None, f"landing remote unreadable: {errors[0]}"
    if not usable:
        return None, f"landing remote unreadable: {repo} has no remote on a GitHub host"
    if len(usable) > 1:
        names = ", ".join(f"{r['remote']} ({r['host']})" for r in usable)
        return None, (f"landing remote unreadable: several GitHub remotes ({names}) "
                      f"and {ghcli.REMOTE_KEY} is not set")
    row = usable[0]
    return f"{row['host']}/{row['slug']}", None


def _forge(repo: str, forge: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    return (forge, None) if forge else forge_repo(repo)


def _run(
    argv: List[str], cwd: str, runner: Optional[Callable[..., Any]], timeout: float
) -> Tuple[Optional[Any], Optional[str]]:
    """Run one ``gh`` command. A missing binary, a hang and a non-zero exit are
    all ``(None, reason)`` -- the caller records them in ``cannot_tell``."""
    run = runner or subprocess.run
    try:
        proc = run(argv, cwd=cwd, capture_output=True, text=True,
                   encoding="utf-8", errors="replace", timeout=timeout)
    except FileNotFoundError as exc:
        return None, f"gh not found: {exc}"
    except subprocess.TimeoutExpired:
        return None, f"gh timed out after {timeout:g}s: {' '.join(argv)}"
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "").strip()
        return None, f"gh exited {proc.returncode}: {message[:500] or '(' + ' '.join(argv) + ')'}"
    return proc, None


def open_pull_requests(
    repo: str, *, runner: Optional[Callable[..., Any]] = None, timeout: float = OPEN_TIMEOUT,
    forge: Optional[str] = None,
) -> Tuple[Optional[Dict[int, Dict[str, Any]]], Optional[str]]:
    """``({number: {number, headRefName, headRefOid, baseRefName}}, None)`` for
    the open pull requests, or ``(None, reason)`` when ``gh`` could not be
    read. ``forge`` is the ``-R`` value; None reads it from ``repo``."""
    forge, error = _forge(repo, forge)
    if error:
        return None, error
    argv = [GH, "pr", "list", "-R", forge, "--state", "open", "--json", OPEN_FIELDS,
            "--limit", str(OPEN_LIMIT)]
    proc, error = _run(argv, repo, runner, timeout)
    if error:
        return None, error
    try:
        data = json.loads(proc.stdout or "[]")
    except ValueError as exc:
        return None, f"gh printed invalid JSON: {exc}"
    if not isinstance(data, list):
        return None, f"gh printed {type(data).__name__}, not a list"
    out: Dict[int, Dict[str, Any]] = {}
    for pr in data:
        if not isinstance(pr, dict):
            continue
        try:
            number = int(pr.get("number"))
        except (TypeError, ValueError):
            continue
        out[number] = {
            "number": number,
            "headRefName": pr.get("headRefName"),
            "headRefOid": pr.get("headRefOid"),
            "baseRefName": pr.get("baseRefName"),
        }
    return out, None


def pr_state(
    repo: str, number: int, *, runner: Optional[Callable[..., Any]] = None,
    timeout: float = VIEW_TIMEOUT, forge: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """``(label, None)`` where label is ``merged`` / ``closed`` / ``unknown``,
    or ``(None, reason)`` when ``gh pr view`` failed. A failure labels only
    that row ``unknown``; it never fails the audit. ``forge`` is the ``-R``
    value; None reads it from ``repo``."""
    forge, error = _forge(repo, forge)
    if error:
        return None, error
    argv = [GH, "pr", "view", str(number), "-R", forge, "--json", VIEW_FIELDS]
    proc, error = _run(argv, repo, runner, timeout)
    if error:
        return None, error
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        return None, f"gh printed invalid JSON: {exc}"
    if not isinstance(data, dict):
        return None, f"gh printed {type(data).__name__}, not an object"
    state = str(data.get("state") or "").upper()
    if state == "MERGED" or data.get("mergedAt"):
        return MERGED, None
    if state == "CLOSED":
        return CLOSED, None
    return UNKNOWN, None


# --------------------------------------------------------------------------- #
# the comparison (pure)
# --------------------------------------------------------------------------- #
def _sort_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(rows, key=lambda r: (str(r.get("scope") or ""),
                                       r.get("pr_number") if r.get("pr_number") is not None else -1,
                                       str(r.get("issue") or "")))


def compare(
    open_prs: Dict[int, Dict[str, Any]],
    rows: List[Dict[str, Any]],
    base: str = "master",
) -> Dict[str, List[Dict[str, Any]]]:
    """The three lists plus the informational one, from already-read inputs.

    Rows are keyed by ``(scope, pr_number)``: the same PR can sit in a main
    run's landing and in that session's stack side run, and collapsing the two
    would let one scope's stale row hide the other's live one. Only the
    ``row_missing`` direction asks "does *any* row name this number", since a
    missing registration is a fact about the PR, not about a scope.
    """
    referenced = {r["pr_number"] for r in rows if r.get("pr_number") is not None}
    row_missing = [dict(open_prs[n]) for n in sorted(open_prs) if n not in referenced]

    stale_closed: List[Dict[str, Any]] = []
    stale_base: List[Dict[str, Any]] = []
    base_info: List[Dict[str, Any]] = []
    rows_settled: List[Dict[str, Any]] = []
    for row in _sort_rows(rows):
        if str(row.get("status") or "") in SETTLED:
            rows_settled.append(dict(row))
            continue
        number = row.get("pr_number")
        if number is None:
            continue
        pr = open_prs.get(number)
        if pr is None:
            entry = dict(row)
            entry["label"] = UNKNOWN
            stale_closed.append(entry)
            continue
        row_base = row.get("base")
        pr_base = pr.get("baseRefName")
        if not pr_base:
            continue
        if row_base and row_base != pr_base:
            stale_base.append({**row, "pr_base": pr_base, "expected_base": base})
        elif pr_base != base:
            # The row and the PR agree; only the --base argument differs. That
            # is a stacked PR's normal shape, so it is information, not a
            # finding.
            base_info.append({**row, "row_base": row_base or UNKNOWN,
                              "pr_base": pr_base, "expected_base": base})
        elif row_base is None:
            # No base on the row to compare; the three values are still shown
            # so a reader can tell "not recorded" from "recorded as master".
            base_info.append({**row, "row_base": UNKNOWN, "pr_base": pr_base,
                              "expected_base": base})
    return {"row_missing": row_missing, "row_stale_closed": stale_closed,
            "row_stale_base": stale_base, "row_base_info": base_info,
            "rows_settled": rows_settled}


def rows_without_pr(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Landing rows for a local (no-PR) landing. They cannot be compared with
    the forge and are reported on their own, never as clean or stale."""
    return _sort_rows([dict(r) for r in rows if r.get("pr_number") is None])


# --------------------------------------------------------------------------- #
# the audit
# --------------------------------------------------------------------------- #
def _empty() -> Dict[str, List[Dict[str, Any]]]:
    return {"row_missing": [], "row_stale_closed": [], "row_stale_base": [],
            "row_base_info": [], "rows_settled": []}


def audit(
    repo: str,
    *,
    base: str = "master",
    runner: Optional[Callable[..., Any]] = None,
    rows_of: Optional[RowsOf] = None,
    prs_of: Optional[PrsOf] = None,
    view_of: Optional[ViewOf] = None,
) -> Dict[str, Any]:
    """Build the report for ``repo``. Never raises for a forge or run failure;
    every unmeasured fact lands in ``cannot_tell``."""
    rows_of = rows_of or landing_rows
    prs_of = prs_of or open_pull_requests
    view_of = view_of or pr_state

    rows, row_errors = rows_of(repo)
    open_prs, gh_error = prs_of(repo, runner=runner)

    cannot: Dict[str, Any] = {}
    if gh_error:
        cannot["gh"] = gh_error
    if row_errors:
        cannot["rows"] = dict(row_errors)
    # A scope whose rows could not be read is a scope whose open PRs cannot be
    # matched to rows, so ``row_missing`` is not a complete list in that case.
    # A failed ``gh pr view`` on an already-stale row does not affect it.
    row_missing_complete = not gh_error and not row_errors
    if open_prs is None:
        report: Dict[str, Any] = {
            "repo": _abs(repo), "base": base, "status": CANNOT_TELL,
            "lands": len(rows), "row_missing_complete": row_missing_complete,
            "rows_without_pr": rows_without_pr(rows),
            **_empty(), "cannot_tell": cannot,
        }
        return report

    lists = compare(open_prs, rows, base)
    # Ask the forge about each stale row exactly once; a failure labels that
    # row ``unknown`` and adds to cannot_tell without failing the rest.
    view_errors: Dict[str, str] = {}
    for entry in lists["row_stale_closed"]:
        label, error = view_of(repo, entry["pr_number"], runner=runner)
        entry["label"] = label or UNKNOWN
        if error:
            view_errors[f"{entry.get('scope') or '?'}#{entry['pr_number']}"] = error
    if view_errors:
        cannot.setdefault("rows", {}).update(view_errors)

    if any(lists[k] for k in ("row_missing", "row_stale_closed", "row_stale_base")):
        status = FINDINGS
    elif cannot:
        status = CANNOT_TELL
    else:
        status = CLEAN
    return {
        "repo": _abs(repo),
        "base": base,
        "status": status,
        "open_prs": len(open_prs),
        "lands": len(rows),
        "row_missing_complete": row_missing_complete,
        **lists,
        "rows_without_pr": rows_without_pr(rows),
        "cannot_tell": cannot,
    }


def _abs(repo: str) -> str:
    try:
        return str(Path(repo).resolve())
    except (OSError, ValueError):
        return str(repo)


# --------------------------------------------------------------------------- #
# the command
# --------------------------------------------------------------------------- #
def git_root(cwd: Optional[str] = None) -> Optional[str]:
    """The checkout ``cwd`` stands in, else None. ``--repo`` defaults to this
    so the command can be run from inside the leader's checkout."""
    try:
        proc = subprocess.run(["git", "-C", cwd or os.getcwd(), "rev-parse",
                               "--show-toplevel"], capture_output=True, text=True,
                              timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def main(argv: Optional[List[str]] = None) -> int:
    """Print one JSON report and return 0 -- always. Any failure becomes a
    ``cannot_tell`` entry, because a report that fails its caller teaches the
    caller to stop running it."""
    parser = argparse.ArgumentParser(
        description="Compare a leader's landing queue with the open pull requests.")
    parser.add_argument("--repo", default=None,
                        help="the leader's checkout (default: this git root)")
    parser.add_argument("--base", default="master",
                        help="the integration base a row should land on (default: master)")
    parser.add_argument("--json", action="store_true",
                        help="accepted for symmetry; the output is always JSON")
    args = parser.parse_args(argv)

    repo = args.repo or git_root() or os.getcwd()
    try:
        report = audit(repo, base=args.base)
    except Exception as exc:  # noqa: BLE001 -- report, exit 0
        report = {
            "repo": _abs(repo), "base": args.base, "status": CANNOT_TELL,
            "lands": 0, **_empty(), "rows_without_pr": [],
            "cannot_tell": {"audit": f"{type(exc).__name__}: {exc}"},
        }
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
