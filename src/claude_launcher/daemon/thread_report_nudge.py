"""Turn-end nudge: a long report left only in the terminal (claunch-4bm7l).

A session in thread reporting mode (:mod:`daemon.thread_reporting`) is meant
to post its reports to threads, because the person is not watching the
terminal. Some sessions still end turns with a long report typed only there.
This clock reads each ended turn from the session's transcript and, when the
turn's final text is long and the turn wrote to no thread, types one short
nudge into the session.

What a turn is, read from the Claude Code transcript (JSONL) and not from the
screen -- its records are typed (``thinking``, ``text``, ``tool_use``):

- it starts at an input: a user record carrying text (a person's, or a
  daemon delivery). User records that carry only ``tool_result`` blocks are
  the agent's own loop and stay inside the turn;
- it ends at the assistant's ``end_turn``. A turn whose last assistant
  record stopped for anything else has not ended;
- sidechain records (sub-agents) are not the session's voice.

What counts as the report: only the ``text`` blocks after the turn's last
``tool_use``. The turn is *terminal-only* when that text is at least
``thread_report_nudge_min_chars`` characters and no ``tool_use`` of the turn
writes to a thread (:data:`THREAD_TOOLS`, also through the ``call``
dispatcher, :func:`cflow2.reply_schema.normalize_call`).

Skipped: a turn opened by input a person typed into the terminal (daemon
input starts with the ``[claunch delivered`` stamp; harness notices such as
a background task's, and a compaction summary, are not a person either), a
turn opened by this nudge, a
session whose mode is off, and a session whose transcript cannot be read this
way (every harness but claude). At most one nudge per turn, and at most one
per ``thread_report_nudge_interval`` seconds per session.

Known limits (the issue says so): the test is length, so a short report is
missed and a long explanation that is no report may be nudged.

Where the turn's end comes from: the daemon's busy -> idle edge, settled, as
:mod:`daemon.qa_nudge` does; the transcript then says whether that edge was a
finished turn. Every decision, the skipped ones included, is appended to
``<daemon dir>/thread_report_nudge.jsonl``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .. import store
from ..cflow2.reply_schema import normalize_call
from . import paths, thread_reporting
from .session import delivery_wake

log = logging.getLogger(__name__)

POLL = 3.0
#: Seconds a session must have read idle before its turn is read.
SETTLE = 5.0
#: Bytes read from the end of the transcript, then the widened read when the
#: turn's start lies before that window.
TAIL_BYTES = 1 << 20
TAIL_MAX = 8 << 20
JOURNAL_MAX = 2_000_000

STATUS_BUSY = "busy"
STATUS_IDLE = "idle"

CLAUDE_HARNESS = "claude"

#: Tools that write to a thread, by the name normalize_call gives them.
THREAD_TOOLS = frozenset({"thread_reply", "thread_open", "thread_work_report"})

#: The first line of a daemon delivery (daemon/session.py delivery_stamp).
STAMP = "[claunch delivered"
#: The nudge's header: the turn it opens is not judged again.
HEADER = "# claunch session: thread report nudge -- machine-generated"
#: Harness notices that open a turn without a person (background tasks and
#: the like). Matched at the start of the input text.
HARNESS_PREFIXES = ("<task-notification", "<system-reminder", "<local-command",
                    "<command-name", "<bash-notification")
_PASTED = re.compile(r"^\s*<pasted_content[^>]*>\s*")

DEFAULTS = {
    "enabled": store.DAEMON_DEFAULTS["thread_report_nudge"],
    "min_chars": store.DAEMON_DEFAULTS["thread_report_nudge_min_chars"],
    "interval": store.DAEMON_DEFAULTS["thread_report_nudge_interval"],
}


def nudge_text(name: str) -> str:
    return "\n".join([
        "---",
        HEADER,
        f"session: {name}",
        "This report is only in the terminal. Post it to a thread: thread_reply "
        "in the thread of its topic, thread_open when there is none, or "
        "thread_work_report for a list of several tasks. Do not repeat it here.",
        "---",
    ])


# --------------------------------------------------------------------------- #
# reading a turn
# --------------------------------------------------------------------------- #
@dataclass
class Turn:
    #: Why the turn is not judged, or None.
    reason: Optional[str] = None
    #: The uuid of the record that ended the turn: its identity.
    key: Optional[str] = None
    #: "person", "daemon", "nudge" or "harness".
    opened_by: str = ""
    report: str = ""
    wrote_thread: bool = False
    tools: List[str] = field(default_factory=list)


def _blocks(record: dict) -> List[dict]:
    content = (record.get("message") or {}).get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content or () if isinstance(b, dict)]


def _input_text(record: dict) -> str:
    """The text of a user record that opens a turn ("" for tool results)."""
    if record.get("type") != "user":
        return ""
    texts = [b.get("text") or "" for b in _blocks(record) if b.get("type") == "text"]
    return "\n".join(t for t in texts if t.strip())


def opened_by(text: str, record: Optional[dict] = None) -> str:
    """Who an input came from: ``nudge``, ``daemon``, ``harness`` or ``person``."""
    body = _PASTED.sub("", text, count=1).lstrip()
    if body.startswith(STAMP):
        return "nudge" if HEADER in body[:600] else "daemon"
    rec = record or {}
    # A compaction summary opens the turn after /compact or an automatic
    # compaction: the harness wrote it, no person did.
    if body.startswith(HARNESS_PREFIXES) or rec.get("isMeta") or rec.get("isCompactSummary"):
        return "harness"
    return "person"


def parse_lines(lines: Iterable[bytes]) -> List[dict]:
    out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("type") in ("user", "assistant"):
            out.append(rec)
    return out


def read_turn(records: Sequence[dict]) -> Turn:
    """The last turn of a transcript's records (oldest first)."""
    main = [r for r in records if not r.get("isSidechain")]
    start = None
    for i in range(len(main) - 1, -1, -1):
        if _input_text(main[i]).strip():
            start = i
            break
    if start is None:
        return Turn(reason="turn_start_not_found")
    turn = Turn(opened_by=opened_by(_input_text(main[start]), main[start]))
    last = None
    after_tool: List[str] = []
    for rec in main[start + 1:]:
        if rec.get("type") != "assistant":
            continue
        last = rec
        for b in _blocks(rec):
            kind = b.get("type")
            if kind == "tool_use":
                tool, _ = normalize_call(str(b.get("name") or ""), b.get("input"))
                turn.tools.append(tool)
                if tool in THREAD_TOOLS:
                    turn.wrote_thread = True
                after_tool = []
            elif kind == "text" and (b.get("text") or "").strip():
                after_tool.append(b["text"])
    if last is None:
        turn.reason = "no_assistant_reply"
        return turn
    if (last.get("message") or {}).get("stop_reason") != "end_turn":
        turn.reason = "not_ended"
        return turn
    turn.key = str(last.get("uuid") or "") or None
    turn.report = "\n".join(after_tool).strip()
    return turn


def read_tail(path: Path, size: int) -> Tuple[List[dict], bool]:
    """The records in the last ``size`` bytes, and whether that is the whole
    file. A cut first line is dropped."""
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        end = fh.tell()
        begin = max(0, end - size)
        fh.seek(begin)
        data = fh.read(end - begin)
    lines = data.split(b"\n")
    if begin:
        lines = lines[1:]
    return parse_lines(lines), begin == 0


def turn_of(path: Path) -> Turn:
    size = TAIL_BYTES
    while True:
        records, whole = read_tail(path, size)
        turn = read_turn(records)
        if turn.reason != "turn_start_not_found" or whole or size >= TAIL_MAX:
            return turn
        size *= 2


def judge(turn: Turn, min_chars: int) -> Optional[str]:
    """Why ``turn`` gets no nudge, or None when it gets one."""
    if turn.reason:
        return turn.reason
    if turn.opened_by == "person":
        return "person_input"
    if turn.opened_by == "nudge":
        return "nudge_turn"
    if turn.wrote_thread:
        return "wrote_thread"
    if len(turn.report) < min_chars:
        return "short"
    return None


# --------------------------------------------------------------------------- #
# configuration and journal
# --------------------------------------------------------------------------- #
def policy(cfg: Dict[str, Any]) -> Dict[str, Any]:
    def num(key: str, default: float) -> float:
        try:
            return float(cfg.get(key))
        except (TypeError, ValueError):
            return default
    enabled = cfg.get("thread_report_nudge", DEFAULTS["enabled"])
    return {
        "enabled": bool(enabled),
        "min_chars": max(1, int(num("thread_report_nudge_min_chars", DEFAULTS["min_chars"]))),
        "interval": max(0.0, num("thread_report_nudge_interval", DEFAULTS["interval"])),
    }


def journal_path():
    return paths.daemon_dir() / "thread_report_nudge.jsonl"


def journal(row: Dict[str, Any]) -> None:
    path = journal_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > JOURNAL_MAX:
            path.replace(path.with_name(path.name + ".1"))
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        log.debug("thread report nudge journal write failed", exc_info=True)


def transcript_path(sdef) -> Optional[Path]:
    """The Claude transcript of ``sdef``; None for another harness."""
    if str(getattr(sdef, "harness", None) or CLAUDE_HARNESS) != CLAUDE_HARNESS:
        return None
    from . import ctxsize

    path = ctxsize.transcript_of(sdef)
    return Path(path) if path else None


# --------------------------------------------------------------------------- #
# the clock
# --------------------------------------------------------------------------- #
@dataclass
class _Watch:
    busy_seen: bool = False
    pending: bool = False
    rebusy: bool = False
    judged: Optional[Tuple[str, str]] = None
    nudged_at: Optional[float] = None


class ThreadReportNudgeClock:
    """Watches live sessions' busy -> idle edge and reads the turn that ended
    (module docstring). In memory only: a restart starts every session
    unwatched."""

    def __init__(self, manager, *, poll: float = POLL, settle: float = SETTLE):
        self.manager = manager
        self.poll = poll
        self.settle = settle
        self._watch: Dict[str, _Watch] = {}
        self._task: Optional[asyncio.Task] = None
        self._jobs: set = set()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(
                self._run(), name="thread-report-nudge")

    async def shutdown(self) -> None:
        task, self._task = self._task, None
        tasks = [t for t in (task, *self._jobs) if t is not None]
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.poll)
                for name in self.scan():
                    job = asyncio.get_running_loop().create_task(self.check(name))
                    self._jobs.add(job)
                    job.add_done_callback(self._jobs.discard)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("thread report nudge tick failed")

    def scan(self) -> List[str]:
        """Sessions whose ended turn is due to be read. Status reads only."""
        try:
            cfg = store.daemon_config()
        except store.StoreError as exc:
            log.warning("thread report nudge: config unreadable, skipping: %s", exc)
            return []
        if not policy(cfg)["enabled"]:
            self._watch.clear()
            return []
        due: List[str] = []
        live = set()
        for session in self.manager.list():
            name = session.sdef.name
            try:
                status = session.status()
            except Exception:
                continue
            if status not in (STATUS_BUSY, STATUS_IDLE):
                continue
            live.add(name)
            w = self._watch.setdefault(name, _Watch())
            if status == STATUS_BUSY:
                if w.pending:
                    w.rebusy = True
                else:
                    w.busy_seen = True
                continue
            if not w.busy_seen or w.pending:
                continue
            idle_for = session.idle_since()
            if idle_for is None or idle_for < self.settle:
                continue
            w.pending = True
            due.append(name)
        for name in list(self._watch):
            if name not in live:
                del self._watch[name]
        return due

    async def check(self, name: str) -> Optional[str]:
        """Read one session's ended turn; ``"nudged"`` when a nudge was
        delivered, else the skip reason. Re-arms the watch."""
        w = self._watch.get(name)
        if w is None:
            return None
        try:
            return await self._check(name, w)
        finally:
            w.busy_seen, w.rebusy = w.rebusy, False
            w.pending = False

    async def _check(self, name: str, w: _Watch) -> Optional[str]:
        try:
            session = self.manager.get(name)
        except Exception:
            return None
        cfg = await asyncio.to_thread(store.daemon_config)
        pol = policy(cfg)
        row: Dict[str, Any] = {"at": time.time(), "session": name}

        def skip(reason: str) -> str:
            journal({**row, "skip": reason})
            return reason

        sdef = session.sdef
        if not await asyncio.to_thread(thread_reporting.is_on, name, sdef):
            return "mode_off"
        try:
            path = await asyncio.to_thread(transcript_path, sdef)
        except Exception:
            log.debug("thread report nudge: transcript of %r not found", name, exc_info=True)
            path = None
        if path is None:
            return skip("no_transcript")
        try:
            turn = await asyncio.to_thread(turn_of, path)
        except OSError:
            return skip("no_transcript")
        key = (str(path), turn.key or "")
        if turn.key and w.judged == key:
            return "already_judged"
        if turn.key:
            w.judged = key
        reason = judge(turn, pol["min_chars"])
        row.update({"chars": len(turn.report), "opened_by": turn.opened_by,
                    "turn": turn.key})
        if reason:
            return skip(reason)
        now = time.monotonic()
        if w.nudged_at is not None and now - w.nudged_at < pol["interval"]:
            return skip("interval")
        # A person or a message may have started the next turn meanwhile.
        if session.status() != STATUS_IDLE:
            return skip("no_longer_idle")
        try:
            with delivery_wake("notice"):
                delivered = bool(await session.deliver(nudge_text(name)))
        except Exception:
            log.exception("thread report nudge delivery to %r failed", name)
            delivered = False
        if delivered:
            w.nudged_at = now
            log.info("thread report nudge delivered to %r (%d chars)", name, len(turn.report))
        journal({**row, "delivered": delivered})
        return "nudged" if delivered else "not_delivered"


def install(app) -> None:
    """The clock, started and stopped with the app. Needs ``app["manager"]``."""
    clock = ThreadReportNudgeClock(app["manager"])
    app["thread_report_nudge_clock"] = clock

    async def _start(_app) -> None:
        clock.start()

    async def _stop(_app) -> None:
        await clock.shutdown()

    app.on_startup.append(_start)
    app.on_shutdown.append(_stop)
