"""Thread reporting mode: what the session reminder adds for it (claunch-4bm7l).

The mode is 1:1 with the ``thread-reporting`` prompt pack. Whether a session
has it is :func:`session_packs.thread_reporting` -- the opening's packs, the
packs held after a send, and the off marks a drop leaves, all in the records
:mod:`daemon.session_packs` keeps. Nothing here stores a flag of its own.

While the mode is on, every delivered session reminder carries a
``Thread reporting`` section (:func:`section`): the pack's ``{#reminder}``
section -- the workspace's copy of the pack when it has that section, else
the shipped one -- followed by the open threads the session wrote in most
recently. The section never makes a reminder due by itself; it rides the
deliveries the other sources cause, as the person's temporary instructions
do. The other packs keep the id-only lines of the Prompt packs section.

The second half of the mode, the nudge for a report left only in the
terminal, is :mod:`daemon.thread_report_nudge`.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable, List, Optional

from .. import prompt_packs
from . import session_packs

log = logging.getLogger(__name__)

PACK = session_packs.THREAD_REPORTING
#: The pack section the reminder restates.
REMINDER_SECTION = "reminder"
#: How many recently written threads the section lists.
RECENT_LIMIT = 5


def is_on(name: str, sdef) -> bool:
    try:
        return bool(session_packs.thread_reporting(name, sdef).get("on"))
    except Exception:  # noqa: BLE001 - an unreadable record is "not on"
        log.warning("thread reporting state unreadable for %r", name, exc_info=True)
        return False


def reminder_text(workspace: Optional[Path]) -> str:
    """The ``{#reminder}`` section of the pack: the workspace's copy first,
    the shipped copy when the workspace's has no such section."""
    tried = []
    try:
        tried.append(prompt_packs.pack_copy(workspace, PACK))
    except prompt_packs.PackError:
        pass
    if not tried or tried[0].source != prompt_packs.PACKAGE:
        try:
            tried.append(prompt_packs.pack_copy(None, PACK))
        except prompt_packs.PackError:
            pass
    for pack in tried:
        try:
            found = prompt_packs.sections(pack).get(REMINDER_SECTION)
        except prompt_packs.PackError:
            continue
        if found is not None:
            lines = found.text.splitlines()
            # The heading names the section in the pack; the reminder's own
            # "## Thread reporting" heading stands in for it.
            body = lines[1:] if lines and lines[0].lstrip().startswith("#") else lines
            return "\n".join(body).strip()
    return ""


def thread_lines(threads: List[dict]) -> List[str]:
    out = []
    for t in threads:
        topic = (t.get("topic") or t.get("title") or "").strip().replace("\n", " ")
        where = ", as guest" if t.get("guest") else ""
        out.append(f"- {t.get('id')}  {topic}  (last write {t.get('at')}{where})")
    return out


def section(name: str, sdef, *, workspace: Optional[Path],
            recent: Callable[[str], List[dict]]) -> List[str]:
    """The Thread reporting section's lines, or ``[]`` when the mode is off.

    ``recent(name)`` returns the session's recent open threads
    (:meth:`threads.store.ThreadStore.recent_writes`).
    """
    if not is_on(name, sdef):
        return []
    lines = [line for line in reminder_text(workspace).splitlines()]
    try:
        threads = list(recent(name) or ())[:RECENT_LIMIT]
    except Exception:  # noqa: BLE001 - decoration never sinks a reminder
        log.warning("recent threads unreadable for %r", name, exc_info=True)
        threads = []
    if threads:
        lines += ["", f"threads you wrote in most recently (open, newest first, at most "
                      f"{RECENT_LIMIT}):", *thread_lines(threads)]
    else:
        lines += ["", "you have written in no open thread yet."]
    return lines
