"""Session faults: what a harness says when the account, not the work, stops it.

A *session fault* is a message a harness paints when it cannot go on for a
reason the agent cannot fix by working differently -- an exhausted usage
plan, a rejected login, an API status error, a network outage, a policy
refusal. It is not a task failure (a failing test, a tool error): it is the
harness standing still until a person acts.

The catalogue is data (:data:`CATALOG_RESOURCE`, ``session_faults.yaml``)
keyed by harness and by fault kind, because the messages are collected as
they are seen on live terminals. Adding one is a YAML entry plus a
``sample`` line; :class:`Catalog` compiles them and :class:`Detector`
matches them.

Where the reading comes from
----------------------------
The *bottom of the rendered screen*, not the raw output stream. A message
that stops a session stays where a person would look for it, while a phrase
in the conversation (a commit subject, this module's own documentation)
scrolls away. Two row shapes are skipped before matching: diff rows (a
document that quotes a message must not fault the session that wrote it)
and harness tool-call headers (``⏺ Bash(...)`` lines, where the command
itself may quote one). This is a heuristic, and the doc says so: a false
positive expires when its kind's window does.

The lifetime is a kind's ``window`` unless the message names a reset time
("resets Oct 26, 9am (Asia/Seoul)"), which is parsed with :mod:`zoneinfo`
and becomes the deadline. A fault is *active* until that deadline, with one
early exit. The scan only runs on a changed screen, and a stopped session
paints nothing that could push its fault line out of the live region -- so
when the message is gone from the bottom rows while the screen kept moving,
the stop is over as far as anyone watching can tell, and the run closes
early (``cleared``) instead of sitting out the window. That was the gap the
window could not cover (claunch-4ghrr, 2026-10-30: sessions s6081/s6082
retried through their 429 within minutes and worked visibly below the error
line, but the badge stayed for the rest of the fifteen minutes).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib import resources
from typing import Dict, List, Optional, Tuple
from typing import Pattern as Regex
from zoneinfo import ZoneInfo

#: The packaged catalogue. The file, not this module, is where messages are
#: added; see its header comment.
CATALOG_RESOURCE = "session_faults.yaml"

#: How many rows up from the bottom of the screen are read as the live
#: region. A fault message is painted as the last thing before the terminal
#: goes quiet, so it sits inside this window when it is scanned; 16 rows
#: covers a wrapped quota sentence plus the turn summary under it.
SCAN_ROWS = 16

#: The shortest gap between two scans of one session. The session samples
#: its screen every 0.4s for idle detection; running the catalogue on every
#: sample would spend time on a screen that cannot have changed. One second
#: still catches a message that is up for two or three samples.
SCAN_INTERVAL = 1.0

#: The longest a repeating sender holds its notice for one fault run that
#: keeps coming back (claunch-16j5v). A repeat doubles the hold from the
#: kind's window (15 minutes for a rate limit: 30, 60, 120 ...), and this
#: caps it, so a session whose stop truly ended without its screen changing
#: is told again within the cap.
NOTICE_HOLD_CAP = 6 * 3600.0

#: Most characters kept from one screen row before the catalogue is run over
#: it. The rows are materialized from the grid and joined, so one very wide
#: row (or one that arrived with a megabyte of text on it) made the scan
#: unbounded -- 5.222s of event-loop stall on boot a3468b137, whose cause
#: was never reproduced against 65 KB of text (claunch-0ephi.20). The cap is
#: per row, not on the joined text: keeping every row keeps both the
#: ``_message_from`` row offsets and the "same window" fallback rule intact,
#: so a truncated window decides exactly like the untruncated one would.
SCAN_ROW_CHARS = 2000

#: A scan whose read (grid rows, on the loop) or whose match (on a worker
#: thread) takes at least this long is logged with its text size, so the
#: next stall can be attributed instead of guessed at. Below it the log
#: would only cost what the instrumentation is meant to measure.
SCAN_SLOW_MS = 50.0

#: The daemon log; the session module logs under its package name and the
#: daemon's handler picks that up the same way.
log = logging.getLogger(__name__)

#: A row is skipped when it is a diff line: ``+ text``, ``- text``, or the
#: line-numbered form a tool result uses (``  12 + text``). Writing a
#: document that quotes a fault message must not fault the writer.
_DIFF_ROW = re.compile(r"^\s*(?:\d+\s+)?[+-](?:\s|$)")

#: A row is skipped when it is a harness tool-call header: ``⏺ Bash(rg ...)``.
#: The command line can quote a message (searching for one, as the session
#: that built this module did) without the harness being in a fault.
_TOOL_ROW = re.compile(r"^\s*[⏺●]\s*[A-Za-z_][\w.-]*\(")

#: A row is skipped when it is drawn decoration: a horizontal rule under a
#: box or a notice. It carries no words, and the message kept for the tooltip
#: takes the rows under the matched one until its length limit -- so a rule
#: below the last line of a fault ended up inside the recorded message
#: (pi, s1736, 2026-10-25: ``Error: Retry failed after 3 attempts: Request
#: timed out.`` followed by 140 ``─``).
_RULE_ROW = re.compile(r"^[\s─━═\-=_*~]{3,}$")

#: The absolute form of a reset time: "resets Oct 26, 9am (Asia/Seoul)".
_RESET_ABSOLUTE = re.compile(
    r"resets?\s+(?:at\s+|on\s+)?"
    r"(?P<month>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+"
    r"(?P<day>\d{1,2}),?\s+"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>[ap]m)?\s*"
    r"\((?P<tz>[^)]+)\)",
    re.IGNORECASE,
)

#: The relative form: "resets in 3h".
_RESET_RELATIVE = re.compile(
    r"resets?\s+in\s+(?P<count>\d+)\s*(?P<unit>[mhd])\b", re.IGNORECASE
)

#: The HTTP status in "API Error: 412 ...". Reported beside the kind so a
#: status that has no pattern of its own is still visible, and a kind that
#: stands for one code (412 -> account_suspended) says which it was.
_STATUS_CODE = re.compile(r"API Error:\s*(?:HTTP Status\s*)?(\d{3})\b", re.IGNORECASE)

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

_UNIT_SECONDS = {"m": 60.0, "h": 3600.0, "d": 86400.0}

#: What unblocks a stop, which is the axis a person triages by. The kind is
#: the diagnosis (an exhausted plan, a 529, a prompt); this says who or what
#: clears it: ``input`` -- someone presses a key on that terminal;
#: ``account`` -- someone fixes the plan, the payment or the login;
#: ``provider`` -- the provider's state recovers, or time passes;
#: ``policy`` -- the session changes how it asks.
#:
#: A prompt that waits for a keystroke is not an account or service fault,
#: and reading it as one loses the difference between "nothing here can
#: move until a person looks" and "waiting will fix it" (claunch-pczoc.3).
RESOLVED_BY = ("input", "account", "provider", "policy")


def is_active(session) -> bool:
    """Whether ``session`` is stopped by an active fault right now.

    The one reading the daemon's repeating senders share (the cflow v2
    re-nudge, the session reminder, the stall ping): a harness in a fault
    answers every typed notice with the same fault line, so they hold their
    notice until the fault's window ends (claunch-ijot0). Anything without a
    ``fault()`` reading (a test double, a dead record) is not faulted, and a
    reading that raises does not silence a sender.
    """
    record = _reading(session)
    return bool(record and record.get("active"))


def holds_notices(session) -> bool:
    """Whether the daemon's repeating senders hold their notice for ``session``.

    True while its fault is active (:func:`is_active`), and also past the
    window while the run is ``held``: a fault that came straight back after
    its last hold ended -- the notice typed at that moment met the same stop
    -- is held twice as long each time, up to :data:`NOTICE_HOLD_CAP`
    (claunch-16j5v: s6252 under a usage limit read as a 15-minute rate limit
    was re-nudged into the same 429 every 15 minutes). A screen that moves on
    past the fault line ends the hold early, as it ends the window.
    """
    record = _reading(session)
    return bool(record and (record.get("active") or record.get("held")))


def _reading(session) -> Optional[dict]:
    """``session.fault()``, or None when there is none or it raises."""
    reader = getattr(session, "fault", None)
    if not callable(reader):
        return None
    try:
        return reader()
    except Exception:  # noqa: BLE001 -- a broken reading must not silence it
        return None


class CatalogError(Exception):
    """The catalogue document is not usable; its message names the entry."""


@dataclass(frozen=True)
class Kind:
    """One class of fault: how it reads, what a person can do, how long it lasts.

    ``resolved_by`` is the coarse grade of that action (see
    :data:`RESOLVED_BY`): it says who or what clears the stop, so a reader
    can tell a prompt waiting for a keystroke apart from an exhausted plan
    without reading the message.
    """

    name: str
    label: str
    action: str
    window: float
    resolved_by: str


@dataclass(frozen=True)
class Pattern:
    """One message pattern.

    ``fallback`` marks a reading that names no cause -- a bare status code,
    or the client saying it gave up. It decides only when nothing else in the
    scanned window matched; see :meth:`Catalog.match`. Catalogue order is the
    tie-break between two entries that start at the same character.
    """

    kind: str
    regex: Regex
    source: str
    sample: str = ""
    fallback: bool = False


class Catalog:
    """A parsed ``session_faults.yaml``: kinds, common patterns, per-harness ones."""

    def __init__(self, document: dict) -> None:
        if not isinstance(document, dict):
            raise CatalogError("session faults: the document must be a mapping")
        version = document.get("version")
        if version != 1:
            raise CatalogError(f"session faults: unsupported version {version!r}")
        self.kinds: Dict[str, Kind] = {}
        raw_kinds = document.get("kinds")
        if not isinstance(raw_kinds, dict) or not raw_kinds:
            raise CatalogError("session faults: 'kinds' must be a non-empty mapping")
        for name, row in raw_kinds.items():
            if not isinstance(row, dict):
                raise CatalogError(f"session faults: kind {name!r} must be a mapping")
            try:
                window = float(row.get("window"))
            except (TypeError, ValueError):
                raise CatalogError(f"session faults: kind {name!r} needs a numeric window")
            if window <= 0:
                raise CatalogError(f"session faults: kind {name!r} window must be positive")
            resolved_by = str(row.get("resolved_by") or "").strip()
            if resolved_by not in RESOLVED_BY:
                raise CatalogError(
                    f"session faults: kind {name!r} needs 'resolved_by', one of "
                    + ", ".join(RESOLVED_BY)
                )
            self.kinds[str(name)] = Kind(
                name=str(name),
                label=str(row.get("label") or name),
                action=str(row.get("action") or ""),
                window=window,
                resolved_by=resolved_by,
            )
        self.common = self._patterns(document.get("common"), "common")
        raw_harnesses = document.get("harnesses") or {}
        if not isinstance(raw_harnesses, dict):
            raise CatalogError("session faults: 'harnesses' must be a mapping")
        self.harnesses: Dict[str, Tuple[Pattern, ...]] = {}
        for harness, rows in raw_harnesses.items():
            self.harnesses[str(harness)] = self._patterns(rows, f"harness {harness!r}")

    def _patterns(self, rows, where: str) -> Tuple[Pattern, ...]:
        if rows is None:
            return ()
        if not isinstance(rows, list):
            raise CatalogError(f"session faults: {where} must be a list of patterns")
        out: List[Pattern] = []
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise CatalogError(f"session faults: {where}[{index}] must be a mapping")
            kind = str(row.get("kind") or "")
            if kind not in self.kinds:
                raise CatalogError(
                    f"session faults: {where}[{index}] names unknown kind {kind!r}"
                )
            source = str(row.get("pattern") or "").strip()
            if not source:
                raise CatalogError(f"session faults: {where}[{index}] has no pattern")
            try:
                compiled = re.compile(source, re.IGNORECASE)
            except re.error as exc:
                raise CatalogError(
                    f"session faults: {where}[{index}] does not compile: {exc}"
                ) from exc
            fallback = row.get("fallback", False)
            if not isinstance(fallback, bool):
                raise CatalogError(
                    f"session faults: {where}[{index}] 'fallback' must be true or false"
                )
            out.append(Pattern(
                kind=kind,
                regex=compiled,
                source=source,
                sample=str(row.get("sample") or "").strip(),
                fallback=fallback,
            ))
        return tuple(out)

    def patterns_for(self, harness: str) -> Tuple[Pattern, ...]:
        """The patterns read for one harness: common first, then its own.

        The order breaks a tie -- two entries matching at the same character.
        Which entry decides is otherwise settled by :meth:`match`, so putting
        a message in ``common`` does not by itself outrank the harness's own
        wording painted beside it.
        """
        return self.common + self.harnesses.get(harness, ())

    def match(self, harness: str, text: str) -> Optional[Tuple[Kind, Pattern, re.Match]]:
        """The match that decides, with its kind.

        ``text`` is the scanned window with its rows joined top to bottom, so
        a match starting later is a row painted later -- the line the session
        stopped on. A pattern that matches more than once counts at its last
        hit. An entry marked ``fallback`` (a bare status code, or the client
        saying it gave up) only decides when no other entry matched in the
        same window, wherever the two sit; catalogue order breaks a tie
        between two entries starting at the same character.
        """
        best: Optional[Tuple[Tuple[bool, int], Kind, Pattern, re.Match]] = None
        for pattern in self.patterns_for(harness):
            deepest = None
            for found in pattern.regex.finditer(text):
                deepest = found
            if deepest is None:
                continue
            rank = (not pattern.fallback, deepest.start())
            if best is None or rank > best[0]:
                best = (rank, self.kinds[pattern.kind], pattern, deepest)
        if best is None:
            return None
        return best[1], best[2], best[3]


def load(text: str) -> Catalog:
    """Parse a catalogue document. Tests and the packaged file both come here."""
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - PyYAML is a hard dependency
        raise CatalogError(f"session faults: PyYAML is unavailable: {exc}") from exc
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise CatalogError(f"session faults: the YAML does not parse: {exc}") from exc
    return Catalog(document)


_default: Optional[Catalog] = None


def default() -> Catalog:
    """The packaged catalogue, parsed once per process."""
    global _default
    if _default is None:
        text = resources.files("claude_launcher").joinpath(CATALOG_RESOURCE).read_text(
            encoding="utf-8"
        )
        _default = load(text)
    return _default


# --------------------------------------------------------------------------- #
# reset times
# --------------------------------------------------------------------------- #
def reset_hint(text: str) -> str:
    """The human-readable reset phrase, as the harness wrote it ("" if none)."""
    found = _RESET_ABSOLUTE.search(text)
    if found:
        return re.sub(r"^resets?\s+", "", found.group(0), flags=re.IGNORECASE).strip()
    found = _RESET_RELATIVE.search(text)
    return found.group(0) if found else ""


def reset_deadline(text: str, now: Optional[float] = None) -> Optional[float]:
    """Epoch seconds the message names as its reset, or ``None``.

    Absolute times carry their zone ("resets Oct 26, 9am (Asia/Seoul)"), so
    they are parsed with :mod:`zoneinfo`. A date that already passed by more
    than six hours is read as next year's. An unknown zone, a missing minute
    or an impossible date answers ``None`` and the kind's window is used
    instead -- a message that cannot be read must not make a session fault
    for longer than its window.
    """
    now = time.time() if now is None else now
    found = _RESET_ABSOLUTE.search(text)
    if found:
        try:
            zone = ZoneInfo(found.group("tz").strip())
        except Exception:  # noqa: BLE001 - an unknown zone is a fallback, not a crash
            return None
        hour = int(found.group("hour")) % 12
        if (found.group("ampm") or "").lower() == "pm":
            hour += 12
        minute = int(found.group("minute") or 0)
        month = _MONTHS[found.group("month")[:3].lower()]
        day = int(found.group("day"))
        year = datetime.fromtimestamp(now, zone).year
        for candidate_year in (year, year + 1):
            try:
                candidate = datetime(
                    candidate_year, month, day, hour, minute, tzinfo=zone
                )
            except ValueError:
                return None
            stamp = candidate.timestamp()
            if stamp > now - 6 * 3600:
                return stamp
        return None
    found = _RESET_RELATIVE.search(text)
    if found:
        return now + int(found.group("count")) * _UNIT_SECONDS[found.group("unit").lower()]
    return None


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# the detector
# --------------------------------------------------------------------------- #
def _clean_row(row: str) -> bool:
    """Whether a screen row may be read as harness message text."""
    if not row.strip():
        return False
    if _DIFF_ROW.match(row) or _TOOL_ROW.match(row) or _RULE_ROW.match(row):
        return False
    return True


def _message_from(text: str, rows: List[str], start: int, limit: int = 400) -> str:
    """The matched row (and what follows it) as one readable line.

    The match itself may be the middle of the sentence -- a pattern for
    "weekly limit" starts there -- so the message kept for the tooltip and
    the API begins at the row that contains the match rather than at the
    pattern's first character. It is cut at ``limit`` characters; a wrapped
    quota sentence is the case this exists for.
    """
    begin = 0
    position = 0
    for row in rows:
        if position + len(row) >= start:
            begin = position
            break
        position += len(row) + 1
    return " ".join(text[begin: begin + limit].split())


@dataclass(frozen=True)
class _Window:
    """One scan's live region: the rows read and the text they join into.

    ``raw_chars`` is what the rows held before :data:`SCAN_ROW_CHARS` cut
    them, so a truncated window is visible in the log and not just in the
    absence of a match.
    """

    now: float
    rows: List[str]
    text: str
    raw_chars: int

    @property
    def truncated(self) -> bool:
        # Compare the rows kept against what they held, not ``len(text)``:
        # the join puts a space between rows, and one cut character in a
        # 16-row window hides behind those spaces (claunch-0ephi.20 review).
        return sum(len(row) for row in self.rows) < self.raw_chars


def _log_scan(harness: str, window: "_Window", found, read_ms: float,
              match_ms: float) -> None:
    """Write one scan's size and cost, when it is worth a line in the log.

    A normal scan is a few milliseconds over a couple of kilobytes; logging
    every one of them would cost what it measures. A slow read or match, or
    a window the cap had to cut, is the case the next stall is attributed
    from (claunch-0ephi.20) -- so those go to the log, truncated ones even
    when fast, because they change what the scan could have seen.
    """
    if read_ms < SCAN_SLOW_MS and match_ms < SCAN_SLOW_MS and not window.truncated:
        return
    log.info(
        "fault scan harness=%s rows=%d raw_chars=%d kept_chars=%d "
        "truncated=%s match=%s read_ms=%.1f match_ms=%.1f",
        harness, len(window.rows), window.raw_chars, len(window.text),
        window.truncated, found[0].name if found else "-", read_ms, match_ms,
    )


class Detector:
    """One session's fault reading, computed from its rendered screen.

    :meth:`scan` is called from the session's sample loop. It reads only the
    bottom ``SCAN_ROWS`` rows, at most once per :data:`SCAN_INTERVAL`, and
    keeps the last match as this session's fault until the kind's window (or
    the message's own reset time) runs out -- or until a changed screen no
    longer shows the message, which closes the run early. Seeing the same
    kind again inside that window does not extend it; seeing it after the
    run ended (window out or cleared) opens a new run and counts a strike.
    """

    def __init__(
        self,
        harness: str,
        catalog: Optional[Catalog] = None,
        clock=time.time,
    ) -> None:
        self.harness = harness
        self._catalog = catalog if catalog is not None else default()
        self._clock = clock
        self._record: Optional[dict] = None
        self._last_scan = 0.0

    @property
    def catalog(self) -> Catalog:
        return self._catalog

    async def scan(self, screen, now: Optional[float] = None) -> bool:
        """Read the bottom of ``screen``; False when this call was throttled.

        The caller keeps its "screen unchanged" fingerprint only when this
        answers True, so a scan skipped by :data:`SCAN_INTERVAL` is retried
        on the next sample instead of waiting for the next screen change.

        Reading the grid and recording the outcome stay on the caller's
        thread (the screen's ``tail_lines`` takes the grid lock, and
        ``_record`` is this detector's own state); only
        :meth:`Catalog.match` -- the 28 catalogue patterns over the window
        -- runs on a worker thread. That is the part whose cost is driven by
        the text and which was found on the loop's stack when it stalled
        (claunch-0ephi.20).
        """
        started = time.perf_counter()
        window = self._window(screen, now)
        read_ms = (time.perf_counter() - started) * 1000.0
        if window is None:
            return False
        if not window.rows:
            return True
        match_started = time.perf_counter()
        found = await asyncio.to_thread(
            self._catalog.match, self.harness, window.text)
        match_ms = (time.perf_counter() - match_started) * 1000.0
        _log_scan(self.harness, window, found, read_ms, match_ms)
        self._settle(window, found)
        return True

    def _window(self, screen, now: Optional[float] = None) -> Optional["_Window"]:
        """The rows and text one scan runs over; None when throttled.

        Returns a window with no rows when there is nothing to scan (no
        patterns for this harness, or a live region of blank rows): the scan
        still counts as run, exactly as it did before the rows were split
        out of :meth:`scan`.
        """
        if not self._catalog.patterns_for(self.harness):
            return _Window(0.0, [], "", 0)
        now = self._clock() if now is None else now
        if now - self._last_scan < SCAN_INTERVAL:
            return None
        self._last_scan = now
        raw = [row for row in screen.tail_lines(SCAN_ROWS) if _clean_row(row)]
        rows = [row[:SCAN_ROW_CHARS] for row in raw]
        return _Window(now, rows, " ".join(rows), sum(len(row) for row in raw))

    def _settle(self, window: "_Window", found) -> None:
        """Record (or clear) the outcome of one scan -- on the caller's thread."""
        now, rows, text = window.now, window.rows, window.text
        if found is None:
            if window.truncated:
                # The cap cut part of the region away, so the miss may be
                # the cap's rather than the screen's -- a truncated window
                # cannot testify that the message left. Let the run close
                # by its own window (or hold) instead (claunch-0ephi.20
                # review, completion criterion 3).
                return
            # No fault in the live region. This scan only ran because the
            # screen changed, so a record whose message is gone while rows
            # kept painting underneath it names a stop that is visibly over:
            # a still-stopped session has nothing that would push the fault
            # line out of the tail. Close the run early rather than sitting
            # out the window (claunch-4ghrr). An empty read never reaches
            # here, so a momentarily blank redraw cannot clear a record.
            # The same holds for a notice hold that outlasts the window.
            previous = self._record
            if (
                previous is not None
                and previous.get("cleared") is None
                and now < max(previous["until"], previous.get("hold_until", 0.0))
            ):
                previous["cleared"] = now
            return
        kind, _pattern, match = found
        message = _message_from(text, rows, match.start())
        status = _STATUS_CODE.search(text)
        hint = reset_hint(text)
        deadline = reset_deadline(text, now)
        previous = self._record
        same_kind = previous is not None and previous["kind"] == kind.name
        # A run is one continuous sighting of one kind: it starts at the
        # first match and ends when its window does. A re-match inside that
        # window updates what was seen -- the message, the last sighting --
        # and leaves the window where it was. Pushing ``until`` out on every
        # scan is what kept a fault on the rail after the session had moved
        # on: the message kept for the tooltip is an excerpt of the rows
        # under the match, so a paragraph scrolling through the scanned rows
        # changed it every second, and a changed message started a new
        # record with a fresh window (s1812, 2026-10-25: the session quoted
        # "Request timed out" in its own analysis and the badge stayed 15
        # minutes past the last real sighting, again and again).
        #
        # ``reset`` is the text the window was measured from, so it belongs
        # to the run exactly as ``since`` and ``until`` do. Re-reading it on
        # a re-match let one row show two observations at once -- a screen
        # drawing both a weekly and a five-hour limit line keeps the same
        # kind, so the tooltip said "resets: Oct 25, 2pm" beside a window
        # that ended Oct 26 09:00.
        #
        # A message can also name a reset time that has already passed, and
        # then ``until`` is behind ``since`` from the first scan: ``now <
        # until`` never holds, every scan would be a new run, and ``strikes``
        # would count scans rather than sightings (1 per second while the
        # screen keeps changing). Such a record has no window to end, so a
        # sighting like it is folded into the record instead.
        #
        # Both sides of that comparison have to be about the same observation.
        # Reading it from the previous record alone held the window shut for
        # good: a session that once drew a stale reset stayed inactive when a
        # later screen named a future one (claunch-5ldt8 review).
        #
        # A run closed early (``cleared``) is closed exactly like one whose
        # window ran out: a later match of the same kind is a new sighting,
        # not a continuation.
        previous_expired = (
            previous is not None and previous["until"] <= previous["since"]
        )
        this_expired = deadline is not None and deadline <= now
        previous_cleared = previous is not None and previous.get("cleared") is not None
        running = same_kind and not previous_cleared and (
            now < previous["until"] or (previous_expired and this_expired)
        )
        if running:
            since = previous["since"]
            until = previous["until"]
            reset = previous.get("reset", "")
            strikes = previous.get("strikes", 1)
            stated = previous.get("until_stated", False)
            repeats = previous.get("repeats", 1)
            hold_until = previous.get("hold_until", until)
        else:
            since = now
            until = deadline if deadline is not None else now + kind.window
            # Whether ``until`` is the harness's own reset time read off the
            # screen, or this kind's window guessed from the first sighting
            # (claunch-ijot0: only a stated reset is told to a person).
            stated = deadline is not None
            reset = hint
            if not same_kind:
                # A different kind opens its own first run.
                strikes = 1
            elif previous_expired:
                # The run being replaced never had a window, so nothing closed
                # and this is not a second sighting of it.
                strikes = previous.get("strikes", 1)
            else:
                # Coming back after the run closed -- its window ran out, or
                # the message scrolled out and the run was cleared -- is a
                # second sighting.
                strikes = previous.get("strikes", 0) + 1
            # A repeat is a sighting that follows the previous run's hold
            # within one window: the senders' first notice after the hold
            # met the same stop. ``strikes`` counts every return, however far
            # apart; ``repeats`` counts this chain only, so a limit hit again
            # a day later starts from the kind's own window.
            chained = (
                same_kind and not previous_expired
                and now <= max(previous["until"], previous.get("hold_until", 0.0))
                + kind.window
            )
            repeats = previous.get("repeats", 1) + 1 if chained else 1
            if stated:
                # The harness said when it ends; that is the hold.
                hold_until = until
            else:
                hold = min(kind.window * 2 ** (repeats - 1), NOTICE_HOLD_CAP)
                hold_until = max(until, since + hold)
        self._record = {
            "harness": self.harness,
            "kind": kind.name,
            "label": kind.label,
            "action": kind.action,
            "resolved_by": kind.resolved_by,
            "message": message,
            "code": status.group(1) if status else "",
            "reset": reset,
            "since": since,
            "last_seen": now,
            "until": until,
            "until_stated": stated,
            "strikes": strikes,
            "repeats": repeats,
            "hold_until": hold_until,
            "cleared": None,
        }

    def view(self, now: Optional[float] = None) -> Optional[dict]:
        """The last fault with its ``active`` flag (``None`` when never faulted)."""
        if self._record is None:
            return None
        now = self._clock() if now is None else now
        record = self._record
        return {
            "harness": record["harness"],
            "kind": record["kind"],
            "label": record["label"],
            "action": record["action"],
            "resolved_by": record.get("resolved_by", ""),
            "message": record["message"],
            "code": record.get("code", ""),
            "reset": record["reset"],
            "since": _iso(record["since"]),
            "last_seen": _iso(record["last_seen"]),
            "until": _iso(record["until"]),
            "until_stated": bool(record.get("until_stated", False)),
            "cleared": _iso(record["cleared"]) if record.get("cleared") else "",
            "strikes": record.get("strikes", 1),
            "repeats": record.get("repeats", 1),
            "hold_until": _iso(record.get("hold_until", record["until"])),
            "active": now < record["until"] and record.get("cleared") is None,
            # Past the window, the repeating senders still hold their notice
            # (:func:`holds_notices`); the rail does not show it.
            "held": (
                now >= record["until"]
                and now < record.get("hold_until", record["until"])
                and record.get("cleared") is None
            ),
            "source": "screen",
        }

    def forget(self) -> None:
        """Drop the record (a session redefined onto another harness, tests)."""
        self._record = None
