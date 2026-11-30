"""Round reports: the HTML a session leaves behind when its round ends.

A cflow round's journal says what happened step by step, and a mesh message
says it to one reader once. Neither survives the terminal. A *report* is the
third thing: one local HTML file per round, written by the session that ran
it, indexed by the daemon under the session's name so the rail and the Beads
page can hand it back to a person long after the pane closed.

Three rules make that indexing possible without any registry to keep in sync:

* **One place.** ``<daemon dir>/reports/<session>/`` (:func:`dir_for`). It is
  outside every repository, so writing one never dirties a working tree, and
  outside ``sessions/<name>/``, so ``clear-sessions --logs`` does not take it.
* **One name.** ``<UTC stamp>-<issue>[--<name>].html`` (:func:`filename`),
  which is the whole record: :func:`parse` reads the time, the issue and the
  artifact name back off the name, so a directory listing *is* the index.
  Nothing else has to be written down.
* **One check.** :func:`is_report` decides whether a file counts, and it is
  deliberately not "the path exists" — an empty file at the right path would
  satisfy a workflow's verify while telling a reader nothing.

A round's write-up is one kind of page. The other kind is an *artifact*: any
page a session is asked to leave for a person (a design note, a comparison, a
measurement) at any point of a round, not only at its end. It goes through the
same three rules and carries a short purpose name in the filename
(``--<name>``). That name is what keeps the two kinds apart: a page *without*
one is the round report, which the wrapup gate (:func:`round_reports`) asks
for, and an artifact can neither satisfy that gate nor be overwritten by the
round report for the same issue.

Where a page is filed does not depend on the board. The issue in the name is a
label for the board's lookup (:func:`for_issue`); a session with no board, or
a page about no issue, is filed under :data:`NO_ISSUE` and found through the
session (:func:`listing`) and the machine-wide index (:func:`index`).

The module is deliberately free of daemon imports beyond :mod:`paths`, because
both sides use it: ``claunch report`` writes through it and the daemon reads
through it.
"""

from __future__ import annotations

import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from .daemon import paths

#: ``20260826T031200Z`` — sortable, filename-safe, and unambiguous about zone.
STAMP_FORMAT = "%Y%m%dT%H%M%SZ"

#: The name a report file must have to be indexed. Anything else in the
#: directory is ignored rather than guessed at.
FILENAME_RE = re.compile(
    r"^(\d{8}T\d{6}Z)-([A-Za-z0-9._-]+?)(?:--([a-z0-9]+(?:-[a-z0-9]+)*))?\.html$"
)

#: An artifact's purpose name: lower-case words joined by single hyphens. The
#: double hyphen is the separator from the issue half, so a name cannot hold
#: one and :func:`issue_slug` never leaves one behind.
NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
NAME_MAX = 48

#: Session names key the directory, so they must not be able to leave it.
SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

#: Stands in for the issue when a round genuinely has none. A report is still
#: worth having; the name just says the board was not the source.
NO_ISSUE = "no-issue"

#: A file smaller than this is a stub, not a report. Chosen well under any
#: real page and well over an empty ``<html></html>`` — the point is to catch
#: "the path exists" passing for "the round was written up".
MIN_BYTES = 400


class ReportError(Exception):
    """A report could not be located, named or saved."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def stamp(at: Optional[datetime] = None) -> str:
    """The filename's time half, in UTC."""
    at = at or utcnow()
    if at.tzinfo is not None:
        at = at.astimezone(timezone.utc)
    return at.strftime(STAMP_FORMAT)


def issue_slug(issue: Optional[str]) -> str:
    """The filename's issue half — the id if it is usable as one.

    Board ids (``claunch-j31``) already are. Anything else is squeezed into
    the same alphabet rather than rejected, so a report is never lost to a
    naming argument; an empty result becomes :data:`NO_ISSUE`.
    """
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", (issue or "").strip())
    # ``--`` separates the artifact name, so the issue half never carries one.
    slug = re.sub(r"-{2,}", "-", slug).strip("-._")
    return slug or NO_ISSUE


def check_name(name: Optional[str]) -> Optional[str]:
    """Return an artifact name as it is filed, or ``None`` for a round report.

    Unlike the issue, a bad name is refused rather than squeezed: the writer
    chooses it on the spot, so it is a typo to fix now, and a silently
    rewritten name would file the page under something nobody asked for.
    """
    if name is None or not name.strip():
        return None
    name = name.strip()
    if len(name) > NAME_MAX or not NAME_RE.match(name):
        raise ReportError(
            f"bad artifact name {name!r} (lower-case letters and digits in "
            f"words joined by single '-', max {NAME_MAX} chars, e.g. "
            "'design-note')"
        )
    return name


def filename(
    issue: Optional[str] = None,
    at: Optional[datetime] = None,
    name: Optional[str] = None,
) -> str:
    """``<UTC stamp>-<issue>.html``, or ``<UTC stamp>-<issue>--<name>.html``."""
    name = check_name(name)
    tail = f"--{name}" if name else ""
    return f"{stamp(at)}-{issue_slug(issue)}{tail}.html"


def parse(name: str) -> Optional[dict]:
    """Read a report filename back: ``{"at", "issue", "name"}``, or ``None``.

    ``None`` is "this file is not a report", which is how a stray note or a
    browser's ``.html`` save sitting in the directory stays out of the index.
    """
    m = FILENAME_RE.match(name)
    if not m:
        return None
    try:
        at = datetime.strptime(m.group(1), STAMP_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    issue = m.group(2)
    return {
        "at": at.isoformat().replace("+00:00", "Z"),
        "issue": None if issue == NO_ISSUE else issue,
        "name": m.group(3),
    }


def check_session(name: str) -> str:
    """Return ``name`` if it can key a report directory, else raise.

    The name arrives from a URL segment and from ``--session`` on the command
    line, and it becomes a path component — so it is validated here rather
    than trusted twice.
    """
    if not SESSION_RE.match(name or ""):
        raise ReportError(
            f"bad session name {name!r} (letters, digits, '-', '_', '.'; "
            "must start with a letter or digit, max 64 chars)"
        )
    return name


def dir_for(session: str, create: bool = False) -> Path:
    """One session's report directory."""
    path = paths.session_reports(check_session(session))
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def resolve(session: str, name: str) -> Path:
    """The path of one named report — for a route serving it.

    The name must match :data:`FILENAME_RE`, which admits no separators and no
    dots beyond the extension, so there is nothing left for a traversal to use.
    """
    if not FILENAME_RE.match(name or ""):
        raise ReportError(f"not a report filename: {name!r}")
    return dir_for(session) / name


def is_report(path: Path) -> bool:
    """Is this file a report a person could actually read?

    Three questions, and the last two are why this is not ``path.is_file()``:
    the name must be the indexed form, the file must carry an ``<html`` tag
    (a rendered page, not a stray text note), and it must be big enough to be
    a write-up rather than a placeholder left to satisfy a gate.
    """
    if not path.is_file() or not FILENAME_RE.match(path.name):
        return False
    try:
        if path.stat().st_size < MIN_BYTES:
            return False
        with path.open("rb") as fh:
            head = fh.read(4096).decode("utf-8", "replace").lower()
    except OSError:
        return False
    return "<html" in head


def entry(session: str, path: Path) -> dict:
    """One row of the index, as the API serves it.

    The session rides in the row even though :func:`listing` was asked for one
    session and knows it already: :func:`for_issue` returns rows from several
    at once, and a row that cannot say who wrote it is not usable there.
    """
    meta = parse(path.name) or {"at": None, "issue": None, "name": None}
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    return {
        "file": path.name,
        "session": session,
        "at": meta["at"],
        "issue": meta["issue"],
        "name": meta["name"],
        "size": size,
        "path": str(path),
        "url": f"/api/sessions/{session}/reports/{path.name}",
    }


def listing(session: str) -> List[dict]:
    """Every report a session has left, newest first.

    A bad session name or a missing directory is an empty list, not an error:
    the caller is drawing a panel, and "this session has no report yet" is a
    normal state that must not break the view around it.
    """
    try:
        base = dir_for(session)
    except ReportError:
        return []
    if not base.is_dir():
        return []
    files = [p for p in base.iterdir() if is_report(p)]
    files.sort(key=lambda p: p.name, reverse=True)
    return [entry(session, p) for p in files]


def round_reports(rows: List[dict]) -> List[dict]:
    """The rows that are round write-ups: the ones carrying no artifact name.

    The wrapup gate asks this question, and an artifact must not answer it: a
    design note filed mid-round says nothing about how the round ended.
    """
    return [r for r in rows if not r.get("name")]


def latest(session: str) -> Optional[dict]:
    rows = listing(session)
    return rows[0] if rows else None


def sessions_with_reports() -> List[str]:
    """Every session name that has a report directory, sorted.

    Reads directory names only. The daemon's session registry is *not* the
    source here on purpose: a report outlives the session that wrote it, and
    ``clear-sessions`` drops the record while leaving the directory — asking
    the registry would make exactly the reports that most need finding
    invisible.
    """
    try:
        root = paths.reports_root()
        if not root.is_dir():
            return []
        return sorted(
            d.name for d in root.iterdir()
            if d.is_dir() and SESSION_RE.match(d.name)
        )
    except OSError:
        return []


def for_issue(issue: str) -> List[dict]:
    """Every report written for one issue, across all sessions, newest first.

    :func:`listing` answers the session rail's question — "what did this
    session leave?". The board asks the other one: an issue is closed, and a
    person wants the write-up. By then the session that wrote it may be gone
    from every registry, so the issue is the only thing left to key on.

    No index has to be maintained for that, for the same reason as the rest of
    this module: the issue is *in the filename*. The scan reads directory and
    file names, and only opens a file (:func:`is_report`, which reads its
    head) for one whose name already matched — so the cost is one listdir per
    session plus a read per actual hit, never a read per file.

    An empty ``issue`` is an empty list rather than the ``no-issue`` reports:
    a caller with no id in hand is asking a question it has not formed, and
    handing back every unattributed round would read as an answer.
    """
    if not (issue or "").strip():
        return []
    slug = issue_slug(issue)
    rows: List[dict] = []
    for session in sessions_with_reports():
        base = paths.session_reports(session)
        try:
            names = list(base.iterdir())
        except OSError:
            continue
        for path in names:
            m = FILENAME_RE.match(path.name)
            if not m or issue_slug(m.group(2)) != slug:
                continue
            if not is_report(path):
                continue
            rows.append(entry(session, path))
    # The stamp leads the filename and sorts lexically, so name-descending is
    # newest-first; the session breaks ties between two rounds stamped in the
    # same second, which is only reachable when two sessions wrote at once.
    rows.sort(key=lambda r: (r["file"], r["session"]), reverse=True)
    return rows


def index() -> List[dict]:
    """Every report on this machine, newest first — the whole wall of them.

    The third question, after :func:`listing` ("what did this session leave?")
    and :func:`for_issue` ("what was written up for this issue?"): *what has
    been written at all*. It is the one with no key in hand, which is exactly
    the reader who has lost the thread — and it is answerable here for the
    same reason the other two are, because the filenames are the index.

    It asks the session registry no more than they do. That is not an
    oversight to be tidied later: most of what this returns was written by
    sessions the registry has already forgotten, and a listing that asked
    would be hiding its own majority. A caller that wants to say which of
    these sessions is still running annotates the rows afterwards.
    """
    rows: List[dict] = []
    for session in sessions_with_reports():
        rows.extend(listing(session))
    # Same order as :func:`for_issue`, and for the same reason: the stamp
    # leads the filename and sorts lexically, so name-descending is
    # newest-first, with the session breaking a same-second tie.
    rows.sort(key=lambda r: (r["file"], r["session"]), reverse=True)
    return rows


def names_in(session: str) -> List[str]:
    """Every correctly-named file in the directory, newest first.

    Wider than :func:`listing` on purpose — it does not ask whether the file
    is a *readable* report, only whether it holds one of the reserved names.
    :func:`target` needs exactly this: a stub half-written a minute ago is not
    a report, but its name is already taken by this round and handing out a
    second one would strand it.
    """
    try:
        base = dir_for(session)
    except ReportError:
        return []
    if not base.is_dir():
        return []
    names = [p.name for p in base.iterdir() if p.is_file() and FILENAME_RE.match(p.name)]
    return sorted(names, reverse=True)


def target(
    session: str,
    issue: Optional[str] = None,
    new: bool = False,
    at: Optional[datetime] = None,
    name: Optional[str] = None,
    since: Optional[datetime] = None,
) -> Path:
    """The path this round's report should be written to.

    Idempotent by default, and that is the point: an agent that asks twice —
    once to write the page and once after revising it — must get the same file
    both times, or a round ends up with two half-reports and a reader has to
    guess which is current. "The same" means same session and same issue; a
    round with a different issue is a different report, and a page with a
    different artifact ``name`` (or none: the round report) is a different
    page. ``new`` forces a fresh stamp for the case where keeping the earlier
    one is deliberate.

    ``since`` is where the round began (claunch-prvsz). Same session and same
    issue is not the same round: a session that takes the same issue up again
    in a later round — a later run, or a later round of one run — would
    otherwise get the earlier round's file back and write over it. With
    ``since``, only a file stamped at or after that moment counts as this
    round's; an older one is left alone and a fresh name is minted. The
    stamp has whole seconds, so ``since`` is compared at that resolution.

    The match is on the *name*, not on :func:`listing`, and the difference is
    the common case rather than a corner: the first draft an agent writes may
    well not pass :func:`is_report` yet (too short, still being filled in),
    and if asking again then minted a second name, revising a draft would
    quietly leave the stub behind for a reader to find.
    """
    name = check_name(name)
    base = dir_for(session, create=True)
    if not new:
        slug = issue_slug(issue)
        floor = stamp(since) if since is not None else None
        for existing in names_in(session):
            meta = parse(existing)
            if not meta or issue_slug(meta["issue"]) != slug or meta["name"] != name:
                continue
            if floor is not None and existing[: len(floor)] < floor:
                continue
            return base / existing
    return base / filename(issue, at, name)


def parse_since(value: Optional[str]) -> Optional[datetime]:
    """Read ``--since``: an ISO 8601 time, ``Z`` or an offset; naive is UTC."""
    if value is None or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        raise ReportError(
            f"bad --since {value!r}: give an ISO 8601 time, e.g. "
            "2026-11-23T17:52:33+00:00 (the round's start)"
        ) from None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at


def save(
    session: str,
    source: Path,
    issue: Optional[str] = None,
    new: bool = False,
    name: Optional[str] = None,
    since: Optional[datetime] = None,
) -> Path:
    """Copy an HTML file written elsewhere into the indexed location."""
    source = Path(source)
    if not source.is_file():
        raise ReportError(f"no such file: {source}")
    dest = target(session, issue, new=new, name=name, since=since)
    if source.resolve() == dest.resolve():
        return dest
    shutil.copyfile(source, dest)
    return dest


# -- the landing-status line (claunch-1uvx5.6) -------------------------------
#
# improv-worker-v2 writes the round report while the round waits for its
# landing, so the page is finished before the landing's outcome exists. The
# page carries one element marked with :data:`LANDING_ATTR` for that outcome,
# and the workflow fills it after the round closes with ``claunch report
# stamp`` -- only that element's text changes, the rest of the page is never
# rewritten. A page without the element gets the line inserted right after
# ``<body>``, so a page written by hand (or by an older prompt) still ends
# with a status line.

#: The attribute that marks the landing-status element.
LANDING_ATTR = "data-claunch-landing"

_LANDING_RE = re.compile(
    r"(?P<open><(?P<tag>[A-Za-z][A-Za-z0-9]*)\b[^>]*\b" + LANDING_ATTR + r"\b[^>]*>)"
    r"(?P<body>.*?)(?P<close></(?P=tag)\s*>)",
    re.S | re.I,
)
_BODY_RE = re.compile(r"<body\b[^>]*>", re.I)


def _escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def stamp_landing(path: Path, text: str) -> str:
    """Put ``text`` into the page's landing-status element.

    Returns ``"replaced"`` when the marked element was there and
    ``"inserted"`` when the line was added after ``<body>``. Raises
    :class:`ReportError` when the file is not a report under the report
    store, or when it has neither the element nor a ``<body>`` tag.
    """
    path = Path(path)
    try:
        root = paths.reports_root().resolve()
        real = path.resolve()
    except OSError as exc:
        raise ReportError(f"cannot resolve {path}: {exc}") from None
    if root not in real.parents:
        raise ReportError(f"{path} is not in the report store {root}")
    if not is_report(real):
        raise ReportError(f"{path} is not a readable report")
    text = " ".join(str(text or "").split())
    if not text:
        raise ReportError("no landing-status text to stamp")
    page = real.read_text(encoding="utf-8")
    safe = _escape(text)
    m = _LANDING_RE.search(page)
    if m:
        page = page[:m.start("body")] + safe + page[m.end("body"):]
        how = "replaced"
    else:
        b = _BODY_RE.search(page)
        if not b:
            raise ReportError(f"{path} has no {LANDING_ATTR} element and no <body> tag")
        line = f'\n<p {LANDING_ATTR}>{safe}</p>\n'
        page = page[:b.end()] + line + page[b.end():]
        how = "inserted"
    tmp = real.with_name(real.name + ".stamp.tmp")
    tmp.write_text(page, encoding="utf-8")
    tmp.replace(real)
    return how
