"""What one read of the session list holds: filters, page and parent marks
(claunch-pxir7.2).

``GET /api/sessions`` answered every session it filtered in, built in full:
82MB and four seconds for a fleet of five thousand records, read by agents
that wanted fifty rows. This module decides WHICH sessions a read answers,
before any row is assembled, so the assembly runs on the page alone.

The order of the steps is the contract (issue claunch-pxir7.2, DESIGN AMEND 8):

1. ``state``, ``project``, ``kind``, ``mesh`` and ``q`` (a name search) give
   the set **S**. They read the definition and the category alone.
2. S's names decide each row's parent marks: ``parent_not_listed`` (the
   parent's name) and ``parent_state`` (why it is not in S: see
   :data:`PARENT_STATES`). A mark says the parent is outside the *scope* the
   read asked for.
3. ``cwd`` and ``parent`` narrow S to **C**. They come after step 2 on
   purpose: a parent in another directory is in scope, and none of the
   reasons in :data:`PARENT_STATES` is true of it.
4. With ``limit``, C is sorted by :func:`page_key` and cut after the cursor
   into the page **P**. Without it P is C in the order the manager lists.
5. ``parent_off_page``: the parent is in S (so in scope) but not in P --
   another page, or another directory.

``total`` is the size of C (state filter included); ``counts`` are the
categories of the set the state filter did not narrow (every other filter
applied), so ``counts.archived`` on a ``state=current`` read is how many
archived rows that read left out. The two are on different bases on purpose
and the docs say so. A caller that already holds that census -- the route,
which reads the state name lists instead of walking the registry when no
other filter is named (claunch-tyuio) -- passes it in rather than having the
same filter applied twice.

``?cwd=`` is a display filter. An exited row's ``work_cwd`` comes from the
row the list keeps for it, or the recorded locations alone (no git), so a
session whose move only a branch inference finds can be missing from it --
never decide a worktree is unused from a ``?cwd=`` answer.
"""

from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

#: Why a row's parent is not in the scope the read asked for, in the order
#: they are tried: the record is gone (or its removal left ``orphan_of``),
#: the parent is archived, exited (on a read that leaves exited rows out),
#: filed under another project, or only the mesh/name filter left it out.
PARENT_STATES = ("removed", "archived", "exited", "other-project", "filtered")

#: The rows a ``fields=`` preset answers with, beside ``name``. Only named
#: presets: a free projection would hand every client its own response shape
#: to keep stable. ``worktree`` is what ``claunch worktree`` files a checkout
#: by (cli_worktree._Record, worktree_inventory joins on ``cwd``).
#:
#: ``occupancy`` is what an occupancy judgement reads (cflow/checkout.py
#: ``inspect``/``occupant``, workspace_check's occupancy axis): where each
#: session stands and whether it is alive. The location record and
#: ``quick_fork_of`` are on it because workspace_check judges standing from
#: records, not from ``work_cwd``, and short-circuits a quick-fork to ``ro``
#: without asking the daemon (claunch-fnu6g F). ``timeline`` was the timeline
#: collector's session document; that collector left with the timeline
#: (claunch-29dda) and the preset has no in-tree reader;
#: ``picker`` is the spawn wizard's session list (wizard.py
#: ``DaemonSources.sessions``) -- a parent's full definition is read with
#: ``GET /api/sessions/{name}``. Added for claunch-pxir7.4.
#:
#: ``all`` is accepted but is not a preset: it is the escape hatch that asks
#: for the full row, i.e. the answer this route gave before the default became
#: a projection (claunch-w8pwm). Every other value must be a preset.
FIELD_PRESETS: Dict[str, Tuple[str, ...]] = {
    "worktree": (
        "name", "cwd", "status", "created_at", "archived_at", "held_at",
        "delayed_at", "failed_at", "paused_at", "exit_code",
    ),
    "occupancy": (
        "name", "cwd", "work_cwd", "work_cwd_error", "location", "quick_fork_of",
        "status", "exited_at", "parent",
    ),
    "timeline": (
        "name", "status", "cwd", "project", "issue", "parent", "role",
        "created_at", "exited_at", "archived_at", "held_at", "delayed_at",
        "failed_at", "paused_at", "exit_code", "last_activity_at",
        "last_output_at", "last_input_at", "task_line", "branch", "harness",
    ),
    "picker": (
        "name", "status", "role", "profile", "harness", "cwd", "archived_at",
        "conversation_id",
    ),
}

#: Preset keys a session's ``info()`` does not carry: the route reads them
#: the way the full row does (``work_cwd``/``work_cwd_error`` from the
#: session's checkout, ``branch`` from the directory it works in), and only
#: for a preset that names them. ``task_line`` is :func:`task_line` of the
#: row's ``task``: the timeline shows that line alone, and the whole task
#: was 36MB of a 38.6MB timeline answer over 4,995 sessions (claunch-pxir7.4).
DERIVED_FIELDS = frozenset({"work_cwd", "work_cwd_error", "branch", "task_line"})

#: How much of the task's first line ``task_line`` keeps.
TASK_LINE_CHARS = 200


def task_line(task: Any) -> str:
    """The first line of ``task`` (after leading blank space), at most
    :data:`TASK_LINE_CHARS` characters; ``""`` for none. The same cut as
    ``timeline.collect.first_line(task, 200)``."""
    lines = str(task or "").strip().splitlines()
    return (lines[0] if lines else "")[:TASK_LINE_CHARS]


class QueryError(ValueError):
    """A list query the route refuses (400)."""


@dataclass(frozen=True)
class Query:
    limit: Optional[int] = None
    cursor: Optional[Tuple[int, str, str]] = None
    mesh: str = ""
    q: str = ""
    parent: str = ""
    cwd: str = ""
    fields: str = ""

    @classmethod
    def parse(cls, query: Mapping[str, str]) -> "Query":
        raw_limit = str(query.get("limit") or "").strip()
        limit: Optional[int] = None
        if raw_limit:
            try:
                limit = int(raw_limit)
            except ValueError:
                raise QueryError(f"invalid limit: {raw_limit!r}") from None
            if limit < 0:
                raise QueryError(f"invalid limit: {raw_limit!r}")
        raw_cursor = str(query.get("cursor") or "").strip()
        cursor = decode_cursor(raw_cursor) if raw_cursor else None
        if cursor is not None and limit is None:
            # Without a limit the rows come in the manager's order, which is
            # not the order a cursor marks a place in.
            raise QueryError("cursor needs limit")
        fields = str(query.get("fields") or "").strip()
        if fields and fields != "all" and fields not in FIELD_PRESETS:
            raise QueryError(
                f"unknown fields preset {fields!r} (known: all, {', '.join(sorted(FIELD_PRESETS))})")
        return cls(
            limit=limit, cursor=cursor,
            mesh=str(query.get("mesh") or "").strip(),
            q=str(query.get("q") or "").strip(),
            parent=str(query.get("parent") or "").strip(),
            cwd=str(query.get("cwd") or "").strip(),
            fields=fields,
        )


def name_matches(name: str, q: str) -> bool:
    """``?q=``: a case-blind substring of the session's name."""
    return not q or q.casefold() in (name or "").casefold()


# --------------------------------------------------------------------------- #
# order and cursor
# --------------------------------------------------------------------------- #
def _name(session: Any) -> str:
    return str(getattr(getattr(session, "sdef", None), "name", "") or "")


def page_key(session: Any) -> Tuple[int, str, str]:
    """The place of ``session`` in a paged read: ``(exited, when, name)``.

    Live rows first, then the newest output first (``last_output_at``, or
    ``created_at`` for a row that never printed), then the name. Both stamps
    are fixed-width UTC ISO strings, so comparing them compares the times.
    The cursor carries this same triple; :func:`after` is the one comparison.
    """
    when = getattr(session, "last_output_at", None) or getattr(session, "created_at", None) or ""
    return (1 if getattr(session, "exited", False) else 0, str(when), _name(session))


def precedes(a: Tuple[int, str, str], b: Tuple[int, str, str]) -> bool:
    """Whether key ``a`` comes before key ``b``: exited ascending, time
    descending, name ascending."""
    if a[0] != b[0]:
        return a[0] < b[0]
    if a[1] != b[1]:
        return a[1] > b[1]
    return a[2] < b[2]


def sort_for_page(sessions: Iterable[Any]) -> List[Any]:
    rows = sorted(sessions, key=lambda s: page_key(s)[2])
    rows.sort(key=lambda s: page_key(s)[1], reverse=True)
    rows.sort(key=lambda s: page_key(s)[0])
    return rows


def encode_cursor(key: Tuple[int, str, str]) -> str:
    raw = json.dumps(list(key), separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(text: str) -> Tuple[int, str, str]:
    try:
        pad = "=" * (-len(text) % 4)
        value = json.loads(base64.urlsafe_b64decode(text + pad).decode("utf-8"))
        exited, when, name = value
        if not isinstance(exited, int) or not isinstance(when, str) or not isinstance(name, str):
            raise TypeError
    except (ValueError, TypeError, UnicodeDecodeError):
        raise QueryError(f"invalid cursor: {text!r}") from None
    return (exited, when, name)


# --------------------------------------------------------------------------- #
# the plan of one read
# --------------------------------------------------------------------------- #
@dataclass
class Plan:
    page: List[Any]
    marks: Dict[str, dict] = field(default_factory=dict)
    total: int = 0
    counts: Dict[str, int] = field(default_factory=dict)
    next_cursor: Optional[str] = None


def _norm(path: str) -> str:
    return os.path.normcase(os.path.realpath(path)) if path else ""


def parent_state(record: Any, *, in_state: Callable[[Any], bool],
                 in_project: Callable[[Any], bool]) -> str:
    """Why a parent whose record is ``record`` is outside S (see
    :data:`PARENT_STATES`); ``record`` is None when it is gone."""
    if record is None:
        return "removed"
    if not in_state(record):
        if getattr(record, "archived_at", None):
            return "archived"
        if getattr(record, "exited", False):
            return "exited"
        # A state filter that leaves a live parent out (``state=hold``):
        # none of the named reasons, the filter did it.
        return "filtered"
    if not in_project(record):
        return "other-project"
    return "filtered"


def plan(
    *,
    every: Mapping[str, Any],
    pool: Sequence[Any],
    in_state: Callable[[Any], bool],
    in_project: Callable[[Any], bool],
    category: Callable[[Any], str],
    query: Query,
    work_cwd: Callable[[Any], Optional[str]],
    counts: Optional[Dict[str, int]] = None,
) -> Plan:
    """Decide the page of one read (module docstring, steps 1-5).

    ``every`` is every session by name; ``pool`` the sessions that passed
    project/kind/mesh/q (S before the state filter), in the manager's order;
    ``in_state`` the read's state filter; ``in_project`` its project filter;
    ``category`` the session's partition; ``work_cwd`` where a session works
    when that is not its ``cwd`` (asked only on a ``?cwd=`` read).

    ``counts`` is the partition's own census, passed by a caller whose pool
    is already cut to one state and whose other filters are empty
    (claunch-tyuio: the rail poll reads the live records' name list instead
    of assembling the registry). Without it the census is taken here, over
    the pool -- which is only right while the pool is the whole filtered
    registry.
    """
    scope = [s for s in pool if in_state(s)]
    names = {_name(s) for s in scope}
    marks: Dict[str, dict] = {}
    for s in scope:
        sdef = s.sdef
        parent = str(getattr(sdef, "parent", "") or "")
        orphan_of = str(getattr(sdef, "orphan_of", "") or "")
        name = _name(s)
        if orphan_of:
            marks[name] = {"parent_not_listed": orphan_of, "parent_state": "removed"}
            continue
        if not parent or parent == name or parent in names:
            continue
        marks[name] = {
            "parent_not_listed": parent,
            "parent_state": parent_state(
                every.get(parent), in_state=in_state, in_project=in_project),
        }

    def narrowed(rows: Iterable[Any]) -> List[Any]:
        out = list(rows)
        if query.parent:
            out = [s for s in out if str(getattr(s.sdef, "parent", "") or "") == query.parent]
        if query.cwd:
            want = _norm(query.cwd)
            kept = []
            for s in out:
                if _norm(str(getattr(s.sdef, "cwd", "") or "")) == want:
                    kept.append(s)
                    continue
                moved = work_cwd(s)
                if moved and _norm(moved) == want:
                    kept.append(s)
            out = kept
        return out

    # The counts are of the pool with every filter but the state one; the
    # rows of that set that pass the state filter are C.
    unstated = narrowed(pool)
    census: Dict[str, int] = dict(counts or {})
    if counts is None:
        for s in unstated:
            cat = category(s)
            census[cat] = census.get(cat, 0) + 1
    census["current"] = sum(n for cat, n in census.items() if cat != "archived")
    chosen = [s for s in unstated if in_state(s)]
    result = Plan(page=chosen, marks=marks, total=len(chosen), counts=census)
    if query.limit is not None:
        ordered = sort_for_page(chosen)
        if query.cursor is not None:
            ordered = [s for s in ordered if precedes(query.cursor, page_key(s))]
        result.page = ordered[: query.limit]
        if query.limit and len(ordered) > query.limit:
            result.next_cursor = encode_cursor(page_key(result.page[-1]))
    page_names = {_name(s) for s in result.page}
    for s in result.page:
        parent = str(getattr(s.sdef, "parent", "") or "")
        if (parent and parent != _name(s) and parent in names and parent not in page_names
                and parent != query.parent):
            marks.setdefault(_name(s), {})["parent_off_page"] = True
    return result
