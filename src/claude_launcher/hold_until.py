"""The landing-order hold marker ``HOLD-UNTIL`` and what releases it.

A hold that waits for another issue to land used to be written as ``HOLD:``
prose, so nothing but the memory of a parent session ever lifted it
(claunch-wq4z6). ``HOLD-UNTIL`` is the same hold in a form a machine reads::

    HOLD-UNTIL: <prerequisite issue> merged @ <tip> -- <reason>

``<tip>`` is the held branch's tip. The release is the existing
``CLEARED: hold @ <tip> -- <what was resolved>`` line (claunch-az237.36),
matched on the same tip. Who may write it: the session that wrote the marker
(the same rule a plain ``HOLD:`` follows), or the daemon, which writes it when
the prerequisite closes as ``merged <hash>``. The daemon is recognised by the
comment's ``author`` field, :data:`DAEMON_AUTHOR`, never by text in the body --
a body tail anyone can type would let any session forge a release.

Markers are read at the head of a comment only (claunch-mhgd3.1: a word that
appears inside a comment's prose must not read as a marker). ``HOLD-UNTIL:``
does not start with ``HOLD:`` -- the colon sits after ``UNTIL`` -- so the code
that matches ``startswith("HOLD:")`` keeps its meaning, and the places that
must treat the two alike call into this module.

Pure: no I/O. The daemon clock, the settle gate and the web list read the
same functions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional

#: The ``author`` of a comment the daemon wrote. Not a session name: the
#: SESSION ENDED sweep signs with the exited session's name and the dashboard
#: signs ``dashboard``, so neither identifies a release of this kind.
DAEMON_AUTHOR = "claunch-daemon"

#: ``HOLD-UNTIL: <issue> merged @ <tip> [-- <reason>]`` (an em dash, en dash or
#: hyphens separate the reason).
_UNTIL = re.compile(
    r"^HOLD-UNTIL:\s*(?P<prereq>[A-Za-z0-9][A-Za-z0-9._-]*)\s+merged\s*@\s*"
    r"(?P<tip>[0-9A-Za-z][0-9A-Za-z._/-]*)"
    r"(?:\s*(?:—|–|--+|-)\s*(?P<reason>.*))?\s*$",
    re.S,
)
#: ``CLEARED: hold @ <tip> [-- ...]``.
_CLEARED = re.compile(r"^CLEARED:\s*hold\s*@\s*(?P<tip>[0-9A-Za-z][0-9A-Za-z._/-]*)", re.I)
#: A plain hold: ``HOLD:`` or ``HOLD @ <tip>:`` (the tip form the settle
#: confirmation reads).
_PLAIN = re.compile(r"^HOLD(?:\s*@\s*(?P<tip>[0-9A-Za-z][0-9A-Za-z._/-]*))?:")
#: ``merged <hash>`` at the head of an issue's close reason.
_MERGED = re.compile(r"^merged\s+(?P<hash>[0-9a-fA-F]{7,40})\b")

#: A later comment starting with one of these lifts a plain ``HOLD:`` whoever
#: wrote it (the settle gate and milestone.py read the same words); the list
#: lives here so the gate and the web list cannot drift apart.
LIFTED = ("HOLD RELEASED", "UNHOLD", "HOLD LIFTED")

#: Hold kinds.
UNTIL = "hold-until"
PLAIN = "hold"


@dataclass(frozen=True)
class Hold:
    """One hold marker found in an issue's comments."""

    kind: str                 # UNTIL or PLAIN
    author: str
    at: str                   # the comment's created_at, as the board wrote it
    index: int                # the comment's position in the list read
    tip: str = ""             # the tip the hold names ("" for a tip-less HOLD:)
    prereq: str = ""          # the prerequisite issue (UNTIL only)
    reason: str = ""


def _text(comment: Dict[str, Any]) -> str:
    return str(comment.get("text") or comment.get("body") or "").strip()


def _author(comment: Dict[str, Any]) -> str:
    return str(comment.get("author") or "")


def parse_hold_until(text: str) -> Optional[Dict[str, str]]:
    """``{prereq, tip, reason}`` for a ``HOLD-UNTIL:`` line, else None."""
    m = _UNTIL.match((text or "").strip())
    if not m:
        return None
    return {"prereq": m.group("prereq"), "tip": m.group("tip"),
            "reason": (m.group("reason") or "").strip()}


def parse_cleared(text: str) -> Optional[str]:
    """The tip a ``CLEARED: hold @ <tip>`` line names, else None."""
    m = _CLEARED.match((text or "").strip())
    return m.group("tip") if m else None


def merged_hash(close_reason: Any) -> str:
    """The hash of a ``merged <hash>`` close reason, "" for any other."""
    m = _MERGED.match(str(close_reason or "").strip())
    return m.group("hash") if m else ""


def holds(comments: Iterable[Dict[str, Any]]) -> List[Hold]:
    """Every hold marker in ``comments``, oldest first (the board's order)."""
    out: List[Hold] = []
    for i, c in enumerate(comments or []):
        if not isinstance(c, dict):
            continue
        t = _text(c)
        until = parse_hold_until(t)
        if until is not None:
            out.append(Hold(UNTIL, _author(c), str(c.get("created_at") or ""), i,
                            tip=until["tip"], prereq=until["prereq"],
                            reason=until["reason"]))
            continue
        m = _PLAIN.match(t)
        if m:
            out.append(Hold(PLAIN, _author(c), str(c.get("created_at") or ""), i,
                            tip=m.group("tip") or "", reason=t[m.end():].strip()))
    return out


def releases(hold: Hold, comments: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The comment that releases ``hold``, else None.

    A ``CLEARED: hold @ <tip>`` after the marker, written by the marker's own
    author or -- for ``HOLD-UNTIL`` only -- by the daemon (``DAEMON_AUTHOR``).
    A plain hold is also lifted by a later ``HOLD RELEASED`` / ``UNHOLD`` /
    ``HOLD LIFTED`` comment of any author (:data:`LIFTED`, what the settle
    gate reads). ``HOLD-UNTIL`` and ``HOLD @ <tip>:`` need the same tip; a tip-less
    ``HOLD:`` takes a CLEARED of any tip from its author (claunch-az237.36).
    A release by any other author is ignored, and so is one older than the
    marker."""
    for c in comments[hold.index + 1:]:
        if not isinstance(c, dict):
            continue
        if hold.kind == PLAIN and _text(c).upper().startswith(LIFTED):
            return c
        tip = parse_cleared(_text(c))
        if tip is None:
            continue
        who = _author(c)
        allowed = who == hold.author or (hold.kind == UNTIL and who == DAEMON_AUTHOR)
        if not allowed:
            continue
        if hold.tip and tip != hold.tip:
            continue
        return c
    return None


def unresolved(comments: List[Dict[str, Any]]) -> List[Hold]:
    """The holds in ``comments`` nothing has released yet."""
    comments = list(comments or [])
    return [h for h in holds(comments) if releases(h, comments) is None]


def daemon_release_text(hold: Hold, prereq_hash: str) -> str:
    """The body of the release the daemon writes for a ``HOLD-UNTIL``."""
    return (f"CLEARED: hold @ {hold.tip} — {hold.prereq} merged {prereq_hash} "
            f"(daemon)")
