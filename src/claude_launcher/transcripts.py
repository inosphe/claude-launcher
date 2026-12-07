"""Where claude keeps a conversation on disk, and how to carry one to a new cwd.

Claude Code stores transcripts **per working directory**: a conversation lives
at ``<CLAUDE_CONFIG_DIR>/projects/<slug>/<conversation-id>.jsonl``, where
``<slug>`` is the absolute working directory with every character outside
``[A-Za-z0-9]`` replaced by ``-`` (``F:\\works\\x`` -> ``F--works-x``). Resume
looks the conversation up under the slug of the directory it is resumed *in* —
which is why a session relaunched somewhere else finds nothing, and why moving
the one file is the whole trick: the jsonl itself carries no cwd check, so a
conversation whose file stands under the new directory's slug resumes there and
appends there, same id and all. (Verified against claude 2.1.237.)

This module is that trick, spelled carefully: compute the slug the same way
claude does, find the file even if our spelling of the *old* cwd disagrees with
claude's (search by conversation id — it is a uuid, unique across the config
dir), and move it. It knows nothing about sessions; the daemon's
:meth:`SessionManager.migrate` is the caller that ties it to one.
"""

from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from typing import Dict, NamedTuple, Optional, Tuple

from . import atomic

#: Everything a slug keeps; the rest becomes ``-``. This is claude's own rule,
#: read off the directories it makes — change it only against evidence.
_SLUG_RE = re.compile(r"[^A-Za-z0-9]")


def project_slug(cwd: str) -> str:
    """The directory name claude files ``cwd``'s conversations under."""
    return _SLUG_RE.sub("-", os.path.abspath(cwd))


def project_dir(config_dir: Path, cwd: str) -> Path:
    """Where conversations held in ``cwd`` live, for this config dir."""
    return Path(config_dir) / "projects" / project_slug(cwd)


def find(
    config_dir: Path, conversation_id: str, *, max_age: float = 0.0
) -> Optional[Path]:
    """The transcript of ``conversation_id``, wherever it is filed.

    A fallback for when the expected slug and claude's disagree (a path
    claude normalized differently than :func:`project_slug` predicts). The id
    is a uuid, so one match is the match; scanning tens of project dirs for
    one filename is cheap enough to be the safety net.

    An empty file is not a match. Claude creates the jsonl and writes the
    first turn into it, so a zero-byte one is a conversation caught mid-birth
    or a write that failed; ``--resume`` of it fails the same way ``--resume``
    of a missing file does. Callers ask this to find out whether there is
    something to reopen, and "a name with nothing behind it" is not.

    ``max_age`` > 0 answers from :func:`_index`, revalidated at most that
    many seconds ago, for a caller that resolves many sessions at once and
    already holds a miss that long. Scanning per session was the cost there:
    587 project dirs, 6.4 ms a lookup, and one persist on the event loop asked
    it for every live session without a transcript -- a 2.79 s stall
    (claunch-lrt95.18). The answer is the scan's, picked by the same rule.
    """
    root = Path(config_dir) / "projects"
    name = f"{conversation_id}.jsonl"
    if max_age > 0:
        for dirname in _index(root, max_age).get(name, ()):
            candidate = root / dirname / name
            if _has_content(candidate):
                return candidate
        return None
    if not root.is_dir():
        return None
    try:
        for child in root.iterdir():
            candidate = child / name
            if _has_content(candidate):
                return candidate
    except OSError:
        return None
    return None


#: A directory whose mtime is this close to the moment it was listed is
#: listed again next time: an entry made later within the same mtime tick
#: would leave the mtime as it was (the "racy" case git's index has too).
_RACY_SECONDS = 2.0


class _Listing(NamedTuple):
    #: ``st_mtime_ns`` taken *before* the listing, or ``None`` to list again.
    mtime: Optional[int]
    #: In the order the directory listing yielded them.
    names: Tuple[str, ...]


class _Index(NamedTuple):
    checked: float
    #: The project dirs, in the order :func:`find`'s scan walks them (the
    #: root's own listing), so both pick the same file when one name is
    #: filed twice.
    root: _Listing
    dirs: Dict[str, _Listing]
    #: file name -> the project dirs holding it, in the root's order.
    by_name: Dict[str, Tuple[str, ...]]


#: str(projects root) -> its index. One per config dir: two profiles never
#: answer from each other's reading.
_indexes: Dict[str, _Index] = {}
_index_lock = threading.Lock()


def _list(path: str, old: Optional[_Listing], dirs_only: bool) -> Optional[_Listing]:
    """``path``'s entry names, re-read only when its mtime moved; ``None``
    when it is not a readable directory."""
    try:
        mtime = os.stat(path).st_mtime_ns
    except OSError:
        return None
    if old is not None and old.mtime is not None and old.mtime == mtime:
        return old
    try:
        with os.scandir(path) as entries:
            names = tuple(
                e.name for e in entries
                if not dirs_only or e.is_dir()
            )
    except OSError:
        return None
    if time.time_ns() - mtime < _RACY_SECONDS * 1e9:
        mtime = None
    return _Listing(mtime, names)


def _index(root: Path, max_age: float) -> Dict[str, Tuple[str, ...]]:
    """Every file name under ``root``'s project dirs, one level deep as
    :func:`find` looks, revalidated at most ``max_age`` seconds ago.

    Revalidating stats the root and each project dir and lists only those
    whose mtime moved (an entry made or removed directly inside), so a pass
    costs one stat per project dir instead of one per session. Built under a
    lock and replaced whole, so a reader never sees half of a refresh.
    """
    key = str(root)
    with _index_lock:
        old = _indexes.get(key)
        now = time.monotonic()
        if old is not None and now - old.checked < max_age:
            return old.by_name
        root_listing = _list(key, old.root if old else None, dirs_only=True)
        if root_listing is None:
            _indexes.pop(key, None)
            return {}
        order = root_listing.names
        dirs: Dict[str, _Listing] = {}
        changed = old is None or order != old.root.names
        for dirname in order:
            before = old.dirs.get(dirname) if old else None
            listing = _list(os.path.join(key, dirname), before, dirs_only=False)
            if listing is None:
                changed = True
                continue
            changed = changed or listing is not before
            dirs[dirname] = listing
        if changed:
            by_name: Dict[str, Tuple[str, ...]] = {}
            for dirname in order:
                listing = dirs.get(dirname)
                for name in listing.names if listing else ():
                    by_name[name] = by_name.get(name, ()) + (dirname,)
        else:
            by_name = old.by_name
        _indexes[key] = _Index(now, root_listing, dirs, by_name)
        return by_name


def forget() -> None:
    """Drop the project-dir indexes. For tests, and for a caller that moved
    a transcript and needs the next indexed lookup to see it at once."""
    with _index_lock:
        _indexes.clear()


def _has_content(path: Path) -> bool:
    """Whether ``path`` is a file with at least one byte in it.

    The size is asked, and nothing beyond it. A readability probe would fail
    on a file another process holds and a file this process could in fact
    read a moment later, and a wrong "not resumable" is the expensive error
    here -- it takes the fork off the form with a reason that is not true,
    while a wrong "resumable" costs one child that exits loudly with claude's
    own "No conversation found with session ID" (the trade :func:`exists` and
    :func:`claude_launcher.spawn._on_disk` both spell out). Zero bytes is the
    one case that needs no probe to be sure of.
    """
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def locate(
    config_dir: Path, conversation_id: str, cwd: str, *, deep: bool = True,
    max_age: float = 0.0,
) -> Optional[Path]:
    """Where ``conversation_id``'s transcript is, or ``None``.

    The strict address (:func:`project_dir` of ``cwd``) answers first, and
    with ``deep`` on the whole config dir is then searched by id
    (:func:`find`). Both steps go through :func:`_has_content`, so an empty
    jsonl at the strict address does not shadow a written one filed under a
    slug spelled differently.

    ``deep`` is off for callers that resolve many sessions at once: the id
    scan reads every project directory, which one lookup pays gladly and a
    fleet-wide sweep cannot. With it off, a conversation filed under an
    unexpected slug reads as absent to that caller.
    ``max_age`` is passed to :func:`find`: a fleet-wide caller that can take
    an answer that old gets the id search from the project-dir index.

    This is the one place the question "is that conversation on disk" is
    answered for claude. :func:`exists` is this with the path thrown away,
    and :func:`claude_launcher.daemon.briefing.locate_transcript` is this
    with codex's own locator joined onto it. Neither spells the rule again
    (claunch-fork-family-recheck-amnqg.1).
    """
    direct = project_dir(config_dir, cwd) / f"{conversation_id}.jsonl"
    if _has_content(direct):
        return direct
    return find(config_dir, conversation_id, max_age=max_age) if deep else None


def exists(config_dir: Path, conversation_id: str, cwd: str) -> bool:
    """Whether ``conversation_id`` has a transcript on disk at all.

    The question a *restore* has to ask before it runs ``--resume <id>``: a
    conversation claude never wrote is not resumable, and asking for one is
    fatal -- claude prints "No conversation found with session ID" and exits.
    A session created seconds before a daemon restart is exactly that case;
    its first turn had not landed yet, so there is no jsonl to reopen.

    Deliberately *generous*: the strict address (:func:`project_dir` of
    ``cwd``) decides it, and when that misses the whole config dir is
    searched by id (:func:`find`). The two answers fail in opposite
    directions and only one of them is cheap. Saying "resumable" when claude
    disagrees costs a failed restore -- what already happens today. Saying
    "not resumable" about a conversation that *does* exist would send the
    caller off to start a fresh one at that id, and a scrollback is not worth
    gambling on a slug spelling. So a match anywhere is a yes.

    Generous about *where*, not about *whether*: an empty jsonl is no more
    resumable than a missing one, and :func:`_has_content` is what draws that
    line. The check stops at the byte count on purpose -- see that function
    for why a corrupt or locked transcript is still answered yes.

    Both halves live in :func:`locate`, which the daemon's briefing reads
    too. Only the shape differs: a restore wants a yes or no, a reader wants
    the path.
    """
    return locate(config_dir, conversation_id, cwd) is not None


def relocate(
    config_dir: Path, conversation_id: str, old_cwd: str, new_cwd: str
) -> Optional[Path]:
    """Move one conversation's transcript from ``old_cwd``'s slug to
    ``new_cwd``'s, returning where it now is — or ``None`` when there is no
    transcript to move (a session that never wrote one; resuming it was
    already broken, and moving nothing does not break it further).

    A *move*, not a copy: a copy left behind is the same conversation growing
    two divergent histories, one per directory, and whichever the user finds
    later reads as the session having lost work. The destination is replaced
    if something already sits there — the file being moved is the live
    conversation, so anything at its new address is stale by definition.
    """
    src = project_dir(config_dir, old_cwd) / f"{conversation_id}.jsonl"
    if not src.is_file():
        src = find(config_dir, conversation_id)
        if src is None:
            return None
    dest = project_dir(config_dir, new_cwd) / src.name
    if src == dest:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    atomic.replace(src, dest)
    return dest
