"""The session-name counter: the next number the auto-assignment hands out.

Session names used to be chosen by scanning for the lowest free ``sN``, and the
two costs of that scan are one cost. A session directory left behind by a
creation attempt that failed held its number forever, so the numbers a fleet
had spent ran far ahead of the sessions it had (2026-10-27: 5,807 directories,
2,388 daemon records, 3,824 of the directories empty). Deleting such a
directory then made its number available again, so the next session could be
named *lower* than a session created before it — and a recycled name makes two
histories share one output log, one report directory and one worktree name.

This module keeps the number in one small file instead, ``{"next": N}``,
beside the state it names. The counter only moves forward: assigning gives out
``N`` and stores ``N + 1``, and nothing here ever walks it back. Deleting a
directory therefore frees no number.

A session created by a **spawn** is named after its parent instead of from the
root sequence (claunch-yz8ns): ``<parent>-a`` for a root's children, then
``<parent>-1`` for theirs, and so on (``s12`` -> ``s12-a`` -> ``s12-a-1`` ->
``s12-a-1-1``). The shape is chosen by the parent's depth, not by how many
children it already has: the second level counts in letters and every level
below it in numbers, as the user asked. Those suffixes need a counter of their
own for the reason above — an index recomputed from the directories would go
backwards after ``clear-sessions --logs`` and hand one name to two sessions.
So the same file carries a per-parent ``children`` table,
``{"next": N, "children": {"s12": 2}}``. Both tables only move forward, and a
file written before this table existed reads as one with no children yet.

Two rules the callers keep, because each is about ordering or intent this
module cannot see (:meth:`SessionManager.settle_name`,
:meth:`SessionManager._reserve`):

* **A name is only proposed until the request cannot be refused.** Computing
  the next name touches nothing (:func:`next_name`); reserving it
  (:func:`claim`) makes the directory and moves the counter. The two are split
  because a caller must name a *worktree* before the rest of its request is
  validated, and a name spent on a request that validation then refuses leaves
  an empty directory — the exact litter this module exists to stop. The price
  of the split is that a candidate can lose a race and the worktree ends up
  named for a number the session did not get; that is a misnamed directory, not
  a broken naming invariant.
* **A name a person chose does not move the counter**, whether or not it looks
  like a number — ``s1305-rev``, ``job-7`` and a hand-typed ``s9000`` alike. The
  scan steps over a name that is taken, so a person's ``s9000`` costs the
  sequence nothing.

A missing or unreadable file is not an error: :func:`read` rebuilds the next
number from what is in use — both the session directories and the daemon's
records, since each survives a different kind of clear (see :func:`recover`) —
and :func:`log_source` says it did.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, Iterator, Tuple

from .. import atomic
from . import paths

log = logging.getLogger(__name__)

#: Serialises read-decide-write inside this process. The file is the record
#: across processes; this only keeps two threads of one daemon from both
#: reading ``5`` and both writing ``6``.
_lock = threading.Lock()

#: The root sequence's key. Kept to one number so the file stays something a
#: person can read, correct by hand and diff.
NEXT = "next"

#: The per-parent table of child suffixes: ``{parent_name: next_index}``.
#: Absent — which is every file written before claunch-yz8ns — reads as an
#: empty table, so an existing counter keeps working untouched.
CHILDREN = "children"

#: What a name in the root sequence looks like.
NUMBER_RE = re.compile(r"^s(\d+)$")

#: The longest suffix the auto shape is trusted to have spelled, per level, when
#: recovering a count from the directories: two letters (``a``..``zz``) at the
#: root's children, two digits below. This is a bound on what counts as a
#: machine-written name, not on what :func:`child_suffix` may produce — see
#: :func:`_children_on_disk` for why the two must not be the same number.
_DISK_LETTER_LIMIT = 2
_DISK_NUMBER_LIMIT = 2


def child_suffix(index: int, depth: int) -> str:
    """The ``index``-th (0-based) suffix a child of ``depth``'s parent carries.

    ``depth`` is the PARENT's depth, root = 0: a root's children count in
    letters (``a``, ``b``, ... ``z``, ``aa``, ``ab``) and everything below them
    in numbers (``1``, ``2``, ...). The user's rule names both levels that way
    (claunch-yz8ns): ``s1234-a`` then ``s1234-a-1``.
    """
    if index < 0:
        raise ValueError(f"child index is not a count: {index!r}")
    if depth > 0:
        return str(index + 1)
    return _letters(index)


def _letters(index: int) -> str:
    """Bidirectional base-26 (``a``..``z``, ``aa``, ``ab``, …) for ``index``."""
    out = ""
    n = index + 1
    while n > 0:
        n, rest = divmod(n - 1, 26)
        out = chr(ord("a") + rest) + out
    return out


def child_base(parent: str) -> str:
    """The name ``parent``'s children extend: the parent's own name.

    A session created by a *person* is outside the child table: ``s1305-rev``
    is somebody's own name, and its children are named like any other
    session's — ``s1305-rev-a``, whose own children are
    ``s1305-rev-a-1``. That is the same rule, read off the name instead of the
    table, because the table is keyed by the parent exactly as it was given.
    """
    return str(parent or "")


def child_names(parent: str) -> Tuple[str, int]:
    """``(base, index)``: where ``parent``'s children start and how far they got.

    ``index`` comes from the file's ``children`` table when it has the entry,
    and otherwise from the directories on disk — the table is only written
    once a child is actually reserved, so a fresh parent has no entry and its
    first child is the first free suffix. Reading the disk here is what keeps
    a home whose counter file predates this table from restarting at ``a``
    over children that already exist.
    """
    base = child_base(parent)
    document, _ = _read_document()
    counted = _child_entry(document, base)
    if counted is not None:
        return base, counted
    return base, _children_on_disk(base)


def _child_entry(document: dict, base: str) -> int:
    """``base``'s next index from the table, or ``None`` when it has no entry."""
    table = document.get(CHILDREN)
    if not isinstance(table, dict):
        return None
    value = table.get(base)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _children_on_disk(base: str) -> int:
    """How many suffixes the directories under ``base`` already spell out.

    ``base-a-1`` counts for ``base`` even though the ``-1`` was ``base-a``'s
    child: the levels are named a level at a time, and the only question here
    is where the *next* one goes. ``base-a`` and ``base-a-1`` both mean
    ``base`` has seen index 0, so the answer is one past the highest index any
    existing directory reached — which is a strict superset of what the
    per-level count would give, and never hands out a name somebody has.

    Only a *short* suffix counts, and that bound is load-bearing: a person's
    ``s29-urgentmsg`` would otherwise decode as a base-26 letter index in the
    hundreds, and the next child of ``s29`` would be named far past ``z`` for
    no reason anyone could see. A head longer than the auto shape produces *in
    practice* is a name somebody typed, and it says nothing about this counter.

    The bound lives HERE and not in the decoders (claunch-yz8ns rework): the
    decoders are also what :func:`claim_child` uses to read back a name
    :func:`child_suffix` just made, and a shared bound made that read fail at
    index 702 (``aaa``) and index 99 (``100``) — the generator and its inverse
    disagreeing, which is an unbounded loop in :func:`allocate_child`. This one
    caller is a scan of somebody else's namespace, so this one caller is where
    "is that a name a machine wrote?" belongs.

    The scan is answered from :func:`_root_index` -- one table per sessions
    root, rebuilt only when that root's directory changed -- instead of being
    walked again for every question (claunch-lrt95.16: the walk ran an
    ``is_dir`` per entry on the daemon's loop, 10,577 of them, and held it for
    6.6 s). Every root's table holds every base at once, so the answer is the
    same one the walk gave, for any ``base``.
    """
    highest = -1
    for root in _roots():
        held = _root_index(root).get(base)
        if held is not None and held > highest:
            highest = held
    return highest + 1


def _disk_index(head: str) -> "int|None":
    """``head`` as a suffix index when it is short enough to be a machine's.

    The bound :func:`_children_on_disk` explains, kept to one place so the
    table and any reading of it apply the same one.
    """
    index = None
    if len(head) <= _DISK_LETTER_LIMIT:
        index = _letter_index(head)
    if index is None and len(head) <= _DISK_NUMBER_LIMIT:
        index = _number_index(head)
    return index


def _highest_by_base(names: Iterable[str]) -> dict:
    """``{base: highest suffix index}`` over ``names``, for every base at once.

    A base is any prefix of a name that ends where a ``-`` begins -- exactly
    the names :func:`_children_on_disk` would match with ``base + "-"`` -- and
    its head is the segment after that ``-``. ``s12-a-1`` therefore counts for
    ``s12`` (head ``a``) and for ``s12-a`` (head ``1``).
    """
    out: dict = {}
    for name in names:
        parts = name.split("-")
        for i in range(1, len(parts)):
            head = parts[i]
            if not head:
                continue
            index = _disk_index(head)
            if index is None:
                continue
            base = "-".join(parts[:i])
            if out.get(base, -1) < index:
                out[base] = index
    return out


#: How close to "now" a root's mtime may be and still be trusted as the key of
#: its table. A directory's mtime has a granularity (coarse on some
#: filesystems), so an entry made in the same tick as the scan, after it, would
#: leave the mtime unchanged and the table short. A table whose mtime is this
#: recent is used once and rebuilt on the next question.
_RACY_NS = 2_000_000_000

#: ``{root: (mtime_ns, table)}``; ``mtime_ns`` is ``None`` for a table that
#: must be rebuilt on its next read (see :data:`_RACY_NS`).
_indexes: dict = {}
_indexes_lock = threading.Lock()


def _root_index(root: Path) -> dict:
    """``root``'s ``{base: highest index}`` table, rebuilt when ``root`` changed.

    Whether it changed is one ``stat`` of the root: adding or removing an
    entry moves a directory's mtime, whoever does it -- this daemon, another
    instance, the CLI, a person's ``mkdir``. The table is only ever used to
    *propose* a name; the reservation is still the ``mkdir`` in
    :func:`claim_child`, which refuses a name that exists however the table
    came to miss it.
    """
    key = str(root)
    try:
        mtime = os.stat(root).st_mtime_ns
    except OSError:
        with _indexes_lock:
            _indexes.pop(key, None)
        return {}
    with _indexes_lock:
        held = _indexes.get(key)
    if held is not None and held[0] == mtime:
        return held[1]
    scanned_at = time.time_ns()
    table = _highest_by_base(_scan(root))
    trusted = mtime if scanned_at - mtime > _RACY_NS else None
    with _indexes_lock:
        _indexes[key] = (trusted, table)
    return table


def warm() -> None:
    """Build every root's table now, so the first question finds it built.

    The daemon calls this off its loop at boot. A question that comes first
    builds the table itself, on whatever thread asked.
    """
    try:
        for root in _roots():
            _root_index(root)
    except Exception:  # noqa: BLE001 - a warm-up that fails costs one rebuild later
        log.warning("session-name index warm-up failed", exc_info=True)


def _letter_index(text: str) -> "int|None":
    """``text`` as a root-child suffix index, or ``None`` when it is not one.

    ``a``..``z`` then ``aa``, ``ab``, … — bijective base-26, the inverse of
    :func:`_letters`. **No length bound here**, and that is deliberate
    (claunch-yz8ns rework, found by s6551-rev): this function is asked two
    different questions — "what index does this name spell?" (:func:`claim_child`,
    which is the only place a name :func:`child_suffix` wrote is read back) and
    "is this short enough to be a name the counter produced rather than one a
    person typed?" (:func:`_children_on_disk`). A length bound answers the
    second and breaks the first: :func:`_letters`
    makes ``aaa`` at index 702, so a bound of two makes the decoder refuse a
    name its own generator produces, and :func:`claim_child` then answers
    ``False`` for a name :func:`next_child_name` keeps proposing — an
    unbounded loop. The bound belongs at the scan, which is the only caller
    that needs it.
    """
    if not text or not text.isascii() or not text.isalpha() or not text.islower():
        return None
    n = 0
    for ch in text:
        n = n * 26 + (ord(ch) - ord("a") + 1)
    return n - 1


def _number_index(text: str) -> "int|None":
    """``text`` as a below-root suffix index, or ``None`` when it is not one.

    ``1`` is index 0 and so on — the inverse of ``child_suffix``'s below-root
    shape. No length bound, for the reason :func:`_letter_index` gives: the
    bound would reject ``100`` — the suffix :func:`child_suffix` makes at index
    99 — and leave :func:`claim_child` unable to reserve what the generator
    proposed. :func:`_children_on_disk` applies its own bound instead.
    """
    if not text.isdigit():
        return None
    return int(text) - 1


def _suffix_index(text: str, depth: int) -> "int|None":
    """``text`` as a child suffix index for a parent of ``depth``, or ``None``.

    ``depth`` is the PARENT's depth, exactly as :func:`child_suffix` reads it,
    so the decoder asks the generator's own question: a root's children are
    letters and everything below them is numbers. Reading either shape at
    either level would let ``s0-1`` and ``s0-a`` name the same index, and would
    make :func:`claim_child` accept a suffix :func:`child_suffix` never writes.
    """
    if depth > 0:
        return _number_index(text)
    return _letter_index(text)


def _read_document() -> Tuple[object, str]:
    """``(document, source)``: the parsed file, or ``({}, reason)`` when there
    is none to read. The whole document, because :func:`child_names` needs the
    ``children`` table and :func:`read` needs ``next`` from the same bytes."""
    path = file()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, "recovered: no counter file"
    except (OSError, UnicodeError) as exc:
        return {}, f"recovered: unreadable ({exc})"
    try:
        document = json.loads(raw)
    except (ValueError, TypeError) as exc:
        return {}, f"recovered: unusable document ({exc})"
    if not isinstance(document, dict):
        return {}, f"recovered: unusable document ({type(document).__name__})"
    return document, "file"


def file() -> Path:
    """The counter's file: one per launcher home, shared by its instances.

    Anchored on :func:`paths.base_home` rather than :func:`paths.daemon_dir`,
    as the issue asked. Two instances counting from zero on one machine would
    otherwise hand out two different ``s12``s, and the number is what a person
    reads in a listing and what a report directory and a worktree are keyed by.
    """
    return paths.base_home() / "daemon" / "session-seq.json"


def numbers(names: Iterable[str]) -> Iterator[int]:
    """The sequence numbers among ``names``, in order, skipping the rest."""
    for name in names:
        match = NUMBER_RE.match(name or "")
        if match:
            yield int(match.group(1))


def recover(records: Iterable[str] = ()) -> int:
    """The next number the disk says is free: the highest in use, + 1.

    ``records`` is the daemon's own registry, when the caller has one. Both
    sources are needed and neither covers the other: a clear without ``--logs``
    drops the record and keeps the directory, while ``--logs`` takes the
    directory and leaves the record's name in the store until the next prune.
    Either one alone would let a recovery hand out a name the other still
    holds.

    A home with no sessions is ``0``, which is where a fresh one starts.
    """
    return max(numbers(itertools.chain(dirs(), records)), default=-1) + 1


def _roots() -> "list[Path]":
    """Every sessions root under this launcher home, across instances, once each.

    The default instance's root, the named instances' roots
    (``daemons/<name>/sessions`` -- real instances, since the counter file is
    one per launcher home and shared by them, claunch-62wxc), and whatever the
    active instance resolves to -- which is a third place only when an
    instance manifest gave this process a home of its own.
    """
    root = paths.base_home()
    found = [root / "daemon" / "sessions", paths.sessions_root()]
    instances = root / "daemons"
    if instances.is_dir():
        found.extend(sorted(instances.glob("*/sessions")))
    seen = set()
    out = []
    for sessions in found:
        key = str(sessions)
        if key in seen:
            continue
        seen.add(key)
        out.append(sessions)
    return out


def _scan(sessions: Path) -> "list[str]":
    """The directory names directly under ``sessions``; none when it is unreadable.

    ``os.scandir`` answers "is it a directory?" from the entry's type, which
    the listing already carries, so this costs no ``stat`` per entry (it falls
    back to one only for a symlink or a filesystem that reports no type).
    """
    try:
        with os.scandir(sessions) as entries:
            return [entry.name for entry in entries if entry.is_dir()]
    except OSError:
        return []


def dirs() -> Iterator[str]:
    """Every session directory name under this launcher home, across instances."""
    for sessions in _roots():
        yield from _scan(sessions)


def read(
    fallback: Callable[[], int] = recover,
) -> Tuple[int, str]:
    """``(next, source)``: the number to hand out, and where it came from.

    ``source`` is ``"file"`` when the counter was read, else a
    ``"recovered: ..."`` string naming what was wrong with it. ``fallback``
    answers the recovered number; a caller that has the daemon's registry in
    hand passes :func:`recover` with its names, so a record whose directory is
    gone is still counted.
    """
    path = file()
    document, source = _read_document()
    if source != "file":
        return max(0, fallback()), source
    try:
        value = document[NEXT]
    except (TypeError, KeyError) as exc:
        return max(0, fallback()), f"recovered: unusable document ({exc})"
    # ``bool`` is an ``int`` here and a negative count is not a count: both are
    # a document this code did not write, so they read as damage rather than
    # as a number to hand out.
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return max(0, fallback()), f"recovered: unusable {NEXT} ({value!r})"
    return value, "file"


def _write_document(next_number: "int|None", child: "Tuple[str,int]|None") -> int:
    """Merge one allocation into the file and answer the new ``next``.

    Both tables are written from a read of the file that just happened, so the
    key this call does not touch (``children`` for a root allocation, ``next``
    for a child one) keeps whatever another writer put there. ``max`` on both
    sides is what makes the merge safe when two daemons advance the same table:
    nothing here ever walks a count back.
    """
    path = file()
    document, _ = _read_document()
    if not isinstance(document, dict):
        document = {}
    stored = document.get(NEXT)
    current = stored if isinstance(stored, int) and not isinstance(stored, bool) else 0
    nxt = current if next_number is None else max(current, next_number + 1)
    document[NEXT] = nxt

    if child is not None:
        base, index = child
        table = document.get(CHILDREN)
        if not isinstance(table, dict):
            table = {}
        held = table.get(base)
        previous = held if isinstance(held, int) and not isinstance(held, bool) else 0
        table[base] = max(previous, index + 1)
        document[CHILDREN] = table

    path.parent.mkdir(parents=True, exist_ok=True)
    with atomic.scratch(path) as tmp:
        # ``write_text``, not ``write_bytes``: ``tests/test_delivery_contract``
        # scans the source for raw PTY writers by *call name*, and
        # ``write_bytes`` is on that list. A counter file has nothing to do
        # with message delivery; renaming the write keeps the contract strict
        # instead of adding this module to its allowlist (as
        # ``sim/runtime.py`` and ``daemon/api.py`` already do).
        #
        # ``newline="\\n"`` keeps the file byte-identical on every platform.
        # The module docstring promises something a person can correct by hand
        # and diff, and a Windows ``\\r\\n`` would show as a whole-file diff
        # against a line someone fixed there.
        tmp.write_text(json.dumps(document, ensure_ascii=False, sort_keys=True) + "\n",
                       encoding="utf-8", newline="\n")
        atomic.replace(tmp, path)
    return nxt


def commit(number: int) -> int:
    """Record that a root ``number`` has been handed out; answer the new ``next``.

    Stores ``max(current, number + 1)``, so the counter never moves backwards
    even when something else advanced it first. Callers reach this *after* the
    session directory exists (see the module docstring): a failure to write
    spends nothing, because the next recovery reads the directory.

    The ``children`` table is carried over untouched: a root allocation says
    nothing about any parent's next suffix.
    """
    current, source = read(lambda: 0)
    log_source(source, number)
    return _write_document(number, None)


def commit_child(base: str, index: int) -> int:
    """Record that ``index`` of ``base``'s children has been handed out.

    Same shape as :func:`commit` and for the same reason: only forward, and
    only after the directory that reserves the name exists.
    """
    return _write_document(None, (base, index))


def next_name(
    taken: Callable[[str], bool] = lambda name: False,
    records: Iterable[str] = (),
) -> str:
    """The root name the next allocation would take, **without taking it**.

    No directory is made and the counter does not move. Callers use this where
    they must name something after the session before knowing the request will
    be accepted — the worktree cut for it is the reason this exists — so that a
    request that is then refused costs nothing.

    What it returns is a *candidate*: another creator can take it before the
    caller reserves it. :func:`claim` is what refuses such a name, so a caller
    must treat this as a proposal and not as a reservation.
    """
    number, _ = read(lambda: recover(records))
    # No warning here: this is a peek, and a caller that is refused spends
    # nothing. :func:`commit` reports recovery, because that is where a number
    # is actually handed out of a rebuilt value.
    while taken(f"s{number}") or paths.session_dir(f"s{number}").is_dir():
        number += 1
    return f"s{number}"


def next_child_name(
    parent: str,
    depth: int,
    taken: Callable[[str], bool] = lambda name: False,
) -> str:
    """The child name ``parent`` would next hand out, **without taking it**.

    A proposal, exactly like :func:`next_name` — nothing is written, and
    :func:`claim_child` is what makes it real. ``depth`` is ``parent``'s own
    depth (root = 0), because the suffix's shape comes from the level and not
    from how many siblings came before (see :func:`child_suffix`).
    """
    base, index = child_names(parent)
    while True:
        name = f"{base}-{child_suffix(index, depth)}"
        if not taken(name) and not paths.session_dir(name).is_dir():
            return name
        index += 1


def claim(
    name: str,
    taken: Callable[[str], bool] = lambda name: False,
) -> bool:
    """Reserve a root ``name``: make its directory and move the counter.

    ``False`` means the name is not available — either this process's registry
    holds it (``taken``) or its directory already exists, which is how a name
    taken a moment ago by a request in another process shows up. A caller then
    asks :func:`next_name` again.

    The directory is created **before** the counter moves: the directory is the
    reservation (``mkdir`` refusing is what refuses the loser of a race), and a
    crash between the two leaves a directory holding the name — which the next
    scan steps over — rather than a counter that skipped a number for a session
    that never existed.
    """
    match = NUMBER_RE.match(name or "")
    if not match or taken(name):
        return False
    try:
        with _lock:
            paths.session_dir(name).mkdir(parents=True, exist_ok=False)
            commit(int(match.group(1)))
    except FileExistsError:
        return False
    return True


def claim_child(
    name: str,
    base: str,
    depth: int,
    taken: Callable[[str], bool] = lambda name: False,
) -> bool:
    """Reserve a child ``name`` of ``base``.

    The child counterpart of :func:`claim`, and the same ordering: the
    directory is made first and is the reservation, the counter moves only
    after it exists. The index to record is read back off ``name`` against
    ``base`` and ``depth`` — the suffix only has to be decoded, which is what
    keeps the reservation in one place instead of trusting a caller to pass a
    pair that agrees with the name.

    ``depth`` must be the one :func:`child_suffix` was called with, because it
    decides which shape the suffix has (:func:`_suffix_index`). Decoding both
    shapes regardless — what this did before the rework — also accepted names
    the generator never writes, but that was not the failure; the failure was
    the length bound the decoders used to carry, which made ``-100`` and
    ``-aaa`` unreadable and left :func:`allocate_child` proposing them forever
    (claunch-yz8ns, reported by s6551-rev).
    """
    if not name or not name.startswith(base + "-") or taken(name):
        return False
    suffix = name[len(base) + 1:]
    index = _suffix_index(suffix, depth)
    if index is None:
        return False
    try:
        with _lock:
            paths.session_dir(name).mkdir(parents=True, exist_ok=False)
            commit_child(base, index)
    except FileExistsError:
        return False
    return True


def allocate(
    taken: Callable[[str], bool] = lambda name: False,
    records: Iterable[str] = (),
) -> str:
    """Hand out the next root ``sN`` and reserve it; answer its name.

    :func:`next_name` plus :func:`claim`, retried when the candidate turns out
    to be taken. Callers that can still refuse the request afterwards should
    not use this — see :func:`next_name` for why.
    """
    while True:
        name = next_name(taken, records)
        if claim(name, taken):
            return name


def allocate_child(
    parent: str,
    depth: int,
    taken: Callable[[str], bool] = lambda name: False,
) -> str:
    """Hand out ``parent``'s next child name and reserve it; answer its name.

    :func:`next_child_name` plus :func:`claim_child`, retried when the
    candidate turns out to be taken — the same pair, for the same reason.
    """
    base, _ = child_names(parent)
    while True:
        name = next_child_name(parent, depth, taken)
        if claim_child(name, base, depth, taken):
            return name


def log_source(source: str, number: int) -> None:
    """Say where an allocation's number came from, when it did not come from
    the file. A warning, because a counter that keeps being rebuilt is one
    somebody should look at and a silent repair hides that."""
    if source != "file":
        log.warning(
            "session counter %s %s; continuing from s%d",
            file(), source, number,
        )
