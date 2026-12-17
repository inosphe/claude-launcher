"""Keep a waiting session's prompt cache warm (claunch-uz50d).

A model provider keeps the prompt of a conversation in a server-side cache
for a fixed time after each request (the TTL: 5 minutes on an API key,
1 hour on a Claude subscription). A session that sits idle past the TTL pays
the whole prompt again as a cache write on its next turn. Two situations make
a session wait on purpose:

* the measurement window (``daemon/window.py``): the session queues for, or
  runs, a windowed test. While it holds or waits for the window and the
  session's ``window_keepwarm`` setting is on, this clock keeps the cache warm
  for at most :data:`WINDOW_MAX` seconds counted from the episode's start
  (the user's safeguard, thread th-8661f7 m-26d65165);
* a keep timer the user started from the dashboard (30 m / 1 h / 2 h / 3 h,
  extendable): ``SessionDef.keepwarm_until``.

While either is active and the session is idle, the clock types a short
message (the *ping*) one interval after the last model activity. The interval
follows the TTL (:func:`ping_interval`). A session whose last model activity
is already older than its TTL has, by estimate, lost its cache (a daemon
restart long ago, for instance): pinging it would only pay a full cache
write, so keep-warm stops for it until the next model activity (the
emergency stop).

A session whose current process started after its last recorded model
activity (a daemon restart's restore, a respawn, a held wake) has not sent a
model request from that process yet. That first request may carry a different
prompt prefix than the cache holds (the tools list can differ while MCP
servers settle, claunch-j0ixf.1), so a ping there would itself pay a full
cache write. Keep-warm holds the ping until the transcript records a model
activity newer than the process start (:func:`session_process_started`), then
resumes the normal schedule. A process adopted from a surviving PTY host kept
its prefix and is not held.

The TTL is read per session (:func:`resolve_ttl`): ``CLAUNCH_KEEPWARM_TTL``
(``5m``/``1h``; ``auto`` or unset defers) in the session's settings env, then
the ephemeral cache fields of the session's own transcript, then
``CLAUDE_CODE_PROMPT_CACHE_TTL``, else 5 minutes ("unrecorded counts as 5m",
which also covers providers whose transcripts carry no cache fields).

The default of ``window_keepwarm`` comes from ``CLAUNCH_WINDOW_KEEPWARM`` in
the template/profile env, the same layering s1441 used for
``CLAUNCH_MCP_SURFACE`` (frozen into the session's settings snapshot at its
first launch); an explicit per-session value set from the dashboard wins.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

from .. import store

log = logging.getLogger(__name__)

#: Settings env: the default of ``window_keepwarm`` (1/true/on/yes = on).
WINDOW_ENV = "CLAUNCH_WINDOW_KEEPWARM"
#: Settings env: force the TTL keep-warm assumes (``5m``, ``1h``, ``auto``).
TTL_ENV = "CLAUNCH_KEEPWARM_TTL"
#: The harness's own TTL variable (providers.PROMPT_CACHE_TTL_ENV).
HARNESS_TTL_ENV = "CLAUDE_CODE_PROMPT_CACHE_TTL"

TTL_SECONDS = {"5m": 300.0, "1h": 3600.0}
#: Unrecorded TTL counts as 5 minutes (user decision m-b5faf2fc).
DEFAULT_TTL = "5m"
#: The window guarantee: at most this long from the episode's start
#: (``daemon.keepwarm_window_max`` overrides it).
WINDOW_MAX = 7200.0
#: The keep timer lengths the dashboard offers, in minutes.
TIMER_CHOICES = (30, 60, 120, 180)
#: A timer cannot be pushed further out than this from now.
TIMER_MAX = 6 * 3600.0
#: How often the clock looks.
POLL = 15.0
#: How much of a transcript's end is read for the last activity and TTL.
TAIL_BYTES = 512 * 1024

_TRUE = {"1", "true", "on", "yes"}
_FALSE = {"0", "false", "off", "no"}

PING_TEXT = (
    "[claunch keep-warm] Prompt-cache keep-alive ping, typed by the daemon "
    "while this session waits. Reply with one word (ok) and change nothing; "
    "do not start new work because of it. A foreground command blocks this "
    "ping, so run a long windowed test with run_in_background."
)


# --------------------------------------------------------------------------- #
# settings
# --------------------------------------------------------------------------- #
def _setting(sdef, key: str) -> Tuple[Optional[str], str]:
    """``(value, source)`` of a settings env ``key`` for ``sdef``.

    The session's own env wins; then the settings snapshot frozen at its first
    launch (template/profile env, with the snapshot's own source names).
    """
    raw = (getattr(sdef, "env", None) or {}).get(key)
    if raw is not None and str(raw).strip():
        return str(raw).strip(), "session"
    snapshot = getattr(sdef, "settings_snapshot", None)
    if isinstance(snapshot, dict):
        env = snapshot.get("env") or {}
        raw = env.get(key) if isinstance(env, dict) else None
        if raw is not None and str(raw).strip():
            sources = snapshot.get("sources") or {}
            source = sources.get(key) if isinstance(sources, dict) else None
            return str(raw).strip(), str(source or "profile")
    return None, "default"


def parse_flag(value) -> Optional[bool]:
    """``value`` as on/off, or None when it is neither."""
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    return None


def env_window_default(env) -> Optional[bool]:
    """The ``CLAUNCH_WINDOW_KEEPWARM`` answer in one env mapping."""
    return parse_flag((env or {}).get(WINDOW_ENV))


def window_setting(sdef) -> Tuple[bool, str]:
    """``(on, source)`` of a session's window keep-warm."""
    explicit = getattr(sdef, "window_keepwarm", None)
    if explicit is not None:
        return bool(explicit), "session"
    raw, source = _setting(sdef, WINDOW_ENV)
    flag = parse_flag(raw)
    if flag is not None:
        return flag, source
    return False, "default"


def resolve_ttl(sdef, transcript_ttl: Optional[str]) -> Tuple[str, str]:
    """``(ttl, source)``: ``"5m"`` or ``"1h"`` and where it came from."""
    raw, source = _setting(sdef, TTL_ENV)
    if raw and raw.lower() in TTL_SECONDS:
        return raw.lower(), f"{TTL_ENV} ({source})"
    if transcript_ttl in TTL_SECONDS:
        return str(transcript_ttl), "transcript"
    raw, source = _setting(sdef, HARNESS_TTL_ENV)
    if raw and raw.lower() in TTL_SECONDS:
        return raw.lower(), f"{HARNESS_TTL_ENV} ({source})"
    # TODO(claunch-uz50d.2): codex, agy and other harnesses keep their own
    # cache terms; until each is investigated they count as 5 minutes, like
    # an unrecorded claude transcript.
    return DEFAULT_TTL, "unrecorded (counts as 5m)"


def ping_interval(ttl_seconds: float) -> float:
    """Seconds after the last activity a ping is due: 270 s for 5 m, 57 m for 1 h."""
    return ttl_seconds - max(30.0, ttl_seconds * 0.05)


def window_max() -> float:
    try:
        value = float(store.daemon_config().get("keepwarm_window_max", WINDOW_MAX))
    except (TypeError, ValueError):
        return WINDOW_MAX
    return value if value > 0 else WINDOW_MAX


# --------------------------------------------------------------------------- #
# transcript
# --------------------------------------------------------------------------- #
def _stamp(value) -> Optional[float]:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _entry_ttl(entry: dict) -> Optional[str]:
    message = entry.get("message")
    usage = message.get("usage") if isinstance(message, dict) else None
    creation = usage.get("cache_creation") if isinstance(usage, dict) else None
    if not isinstance(creation, dict):
        return None
    try:
        hour = int(creation.get("ephemeral_1h_input_tokens") or 0)
        five = int(creation.get("ephemeral_5m_input_tokens") or 0)
    except (TypeError, ValueError):
        return None
    if hour > 0:
        return "1h"
    if five > 0:
        return "5m"
    return None


def read_claude_tail(blob: bytes) -> Tuple[Optional[float], Optional[str]]:
    """``(last_activity, ttl)`` from the end of a claude transcript.

    ``last_activity`` is the timestamp of the last assistant entry (the moment
    the provider last answered, which is when the cache was last refreshed);
    ``ttl`` is the newest cache write's ephemeral class, or None when the tail
    records none (providers without the fields).
    """
    last: Optional[float] = None
    ttl: Optional[str] = None
    for line in reversed(blob.splitlines()):
        line = line.strip()
        if not line.startswith(b"{"):
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("type") != "assistant":
            continue
        if last is None:
            last = _stamp(entry.get("timestamp"))
        if ttl is None:
            ttl = _entry_ttl(entry)
        if last is not None and ttl is not None:
            break
    return last, ttl


class TranscriptReader:
    """Cached ``(last_activity, ttl)`` per transcript path.

    A file is re-read only when its size or mtime moved. A TTL once seen is
    kept for the path even when a later tail no longer shows a cache write.
    """

    def __init__(self) -> None:
        self._seen: Dict[str, Tuple[Tuple[int, int], Optional[float], Optional[str]]] = {}

    def read(self, path: Optional[Path], *, claude: bool = True) -> Tuple[Optional[float], Optional[str]]:
        if path is None:
            return None, None
        key = str(path)
        try:
            st = os.stat(path)
        except OSError:
            return None, None
        ident = (st.st_size, st.st_mtime_ns)
        hit = self._seen.get(key)
        if hit is not None and hit[0] == ident:
            return hit[1], hit[2]
        if not claude:
            # TODO(claunch-uz50d.2): read the harness's own record; the
            # file's mtime stands for its last activity meanwhile.
            last, ttl = st.st_mtime, None
        else:
            try:
                with open(path, "rb") as fh:
                    fh.seek(max(0, st.st_size - TAIL_BYTES))
                    blob = fh.read()
            except OSError:
                return None, None
            last, ttl = read_claude_tail(blob)
        if ttl is None and hit is not None:
            ttl = hit[2]
        if last is None and hit is not None:
            last = hit[1]
        self._seen[key] = (ident, last, ttl)
        return last, ttl

    def forget(self, keep) -> None:
        for key in list(self._seen):
            if key not in keep:
                del self._seen[key]


# --------------------------------------------------------------------------- #
# the decision
# --------------------------------------------------------------------------- #
def session_process_started(session) -> Optional[float]:
    """Wall-clock epoch when ``session``'s current process started, or None.

    ``Session._started_mono`` is the monotonic mark set at spawn (and reset
    by a respawn or a restore); it is turned into wall-clock time here so it
    can be compared with the transcript's assistant timestamps. A session
    with no such mark (test doubles) answers None.
    """
    started = getattr(session, "_started_mono", None)
    if started is None:
        return None
    return time.time() - (time.monotonic() - started)


def evaluate(
    *,
    now: float,
    window_on: bool,
    episode_start: Optional[float],
    window_limit: float,
    timer_until: Optional[float],
    last_activity: Optional[float],
    last_ping: Optional[float],
    armed_at: Optional[float],
    ttl: str,
    idle: bool,
    process_started: Optional[float] = None,
) -> dict:
    """What keep-warm does for one session now. A pure function.

    ``state`` is one of ``off`` (nothing asks for keep-warm), ``on`` (a ping
    is sent when due), ``stopped`` (the emergency stop: the cache is
    estimated gone). ``due`` says a ping should go now. ``deferred`` marks a
    session whose current process (``process_started``) has not recorded a
    model activity yet: the state is ``on`` and ``due`` stays False until one
    lands.
    """
    ttl_s = TTL_SECONDS.get(ttl, TTL_SECONDS[DEFAULT_TTL])
    interval = ping_interval(ttl_s)
    window_active = bool(window_on and episode_start is not None
                         and now - episode_start < window_limit)
    window_until = (episode_start + window_limit
                    if window_on and episode_start is not None else None)
    timer_active = bool(timer_until is not None and now < timer_until)
    modes = [m for m, on in (("window", window_active), ("timer", timer_active)) if on]
    anchors = [t for t in (last_activity, last_ping) if t is not None]
    anchor = max(anchors) if anchors else armed_at
    age = (now - last_activity) if last_activity is not None else None
    view = {
        "ttl": ttl,
        "ttl_seconds": ttl_s,
        "interval": interval,
        "last_activity": last_activity,
        "last_ping": last_ping,
        "process_started": process_started,
        "age": age,
        # The cache-expiry risk the session list colours: age over TTL.
        "risk": round(age / ttl_s, 3) if age is not None else None,
        "window_on": bool(window_on),
        "window_active": window_active,
        "window_until": window_until,
        "window_expired": bool(window_on and episode_start is not None and not window_active),
        "timer_until": timer_until,
        "timer_active": timer_active,
        "modes": modes,
        "next_ping_at": None,
        "due": False,
        "deferred": False,
    }
    if not modes:
        view["state"] = "off"
        return view
    if last_activity is not None and anchor is not None and now - anchor > ttl_s:
        view["state"] = "stopped"
        view["reason"] = "cache estimated expired: last model activity is older than the TTL"
        return view
    if (last_activity is not None and last_ping is not None
            and last_ping > last_activity and now - last_ping >= interval
            and now - last_activity > ttl_s):
        # The last ping was delivered a whole interval ago and no model
        # activity followed it: the input did not start a turn, so the cache
        # was not refreshed. Counting that ping as activity would keep
        # re-arming the anchor and the emergency stop would never fire.
        view["state"] = "stopped"
        view["reason"] = "cache estimated expired: the last ping got no model activity"
        return view
    view["state"] = "on"
    if process_started is not None and (last_activity is None
                                        or last_activity <= process_started):
        # The current process has not sent a model request yet: its first
        # prompt may differ from the cached one, so a ping now would pay the
        # full cache write. Hold until the transcript records a model activity
        # newer than the process start (claunch-j0ixf.1).
        view["deferred"] = True
        view["reason"] = ("new process has no model activity yet: ping held "
                          "until its first turn")
        return view
    if anchor is not None:
        view["next_ping_at"] = anchor + interval
        view["due"] = bool(idle and now >= anchor + interval)
    return view


COMPACT_TEXT = "/compact"


def compact_decision(
    view: dict,
    *,
    rng: Optional[Tuple[int, int]],
    tokens: Optional[int],
    idle: bool,
    last_compact: Optional[float],
    now: float,
) -> Optional[str]:
    """Why ``/compact`` should be typed into this session now, or ``None``.

    A pure function over the keep-warm ``view`` (claunch-iod34). The session
    must have a compaction range (auto compact on), a context at or past the
    range's ``min``, and sit idle with its cache still warm but due to expire
    — the point a keep-warm ping would go. While keep-warm keeps the cache
    warm (a mode is active) the ping goes instead: compacting then would throw
    away the cache keep-warm is paying to hold. A session typed ``/compact``
    once is left alone until model activity follows it.
    """
    if rng is None or tokens is None or not idle:
        return None
    if tokens < rng[0]:
        return None
    if view.get("modes"):
        return None
    last = view.get("last_activity")
    age = view.get("age")
    if last is None or age is None:
        return None
    ttl_s = float(view.get("ttl_seconds") or TTL_SECONDS[DEFAULT_TTL])
    if age >= ttl_s:
        return None  # already cold: compacting now pays the full prefill
    if age < ping_interval(ttl_s):
        return None
    if last_compact is not None and last_compact >= last:
        return None
    return (f"context {tokens} >= range min {rng[0]}, idle {int(age)}s of "
            f"a {int(ttl_s)}s cache")


# --------------------------------------------------------------------------- #
# the clock
# --------------------------------------------------------------------------- #
def _locate(sdef):
    from .ctxsize import transcript_of

    try:
        return transcript_of(sdef)
    except Exception:
        return None


class KeepWarmClock:
    """Send keep-warm pings to idle sessions whose cache should stay warm.

    ``views()`` serves the last computed state of every live session to the
    API (session rows, the ``/window`` view).
    """

    def __init__(
        self,
        manager,
        window,
        *,
        poll: float = POLL,
        locate: Callable = _locate,
    ) -> None:
        self.manager = manager
        self.window = window
        self.poll = poll
        self.locate = locate
        self.reader = TranscriptReader()
        self._armed: Dict[str, float] = {}
        self._pinged: Dict[str, float] = {}
        # When the clock last typed /compact into each session (claunch-iod34).
        self._compacted: Dict[str, float] = {}
        self._views: Dict[str, dict] = {}
        # The last tick's transcript reads, {name: (last_activity, ttl)}, so a
        # settings write can re-evaluate one session without touching disk.
        self._reads: Dict[str, tuple] = {}
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def shutdown(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    def view(self, name: str) -> Optional[dict]:
        return self._views.get(name)

    def views(self) -> Dict[str, dict]:
        return dict(self._views)

    async def _run(self) -> None:
        from . import pools

        while True:
            try:
                await asyncio.sleep(self.poll)
                await self.tick(reader=lambda fn, *a: pools.background(fn, *a))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("keep-warm clock tick failed")

    def _episodes(self) -> Dict[str, float]:
        if self.window is None:
            return {}
        try:
            return self.window.session_episodes()
        except Exception:
            log.exception("keep-warm: reading the window failed")
            return {}

    def _read_all(self, targets):
        out = {}
        for name, path, claude in targets:
            out[name] = self.reader.read(path, claude=claude)
        self.reader.forget({str(p) for _, p, _ in targets if p is not None})
        return out

    async def tick(self, now: Optional[float] = None, *, reader=None) -> list:
        """One look at every live session; returns the names pinged."""
        from .harness import CLAUDE_HARNESS

        sessions = [s for s in self.manager.list()
                    if not getattr(s, "exited", False)]
        episodes = self._episodes()
        targets = []
        for session in sessions:
            sdef = session.sdef
            claude = str(getattr(sdef, "harness", None) or CLAUDE_HARNESS) == CLAUDE_HARNESS
            targets.append((sdef.name, self.locate(sdef), claude))
        if reader is None:
            reads = self._read_all(targets)
        else:
            reads = await reader(self._read_all, targets)
        stamp = time.time() if now is None else now
        limit = window_max()
        self._reads = dict(reads)
        views: Dict[str, dict] = {}
        due = []
        compact = []
        for session in sessions:
            name = session.sdef.name
            view = self._evaluate_one(session, stamp, episodes, limit, arm=True)
            views[name] = view
            if view["due"]:
                due.append(session)
                continue
            why = self._compact_reason(session, view, stamp)
            if why:
                view["compact_due"] = why
                compact.append(session)
        self._views = views
        for book in (self._armed, self._pinged, self._compacted):
            for name in list(book):
                if name not in views:
                    del book[name]
        sent = []
        for session in due:
            if await self._ping(session, stamp):
                sent.append(session.sdef.name)
        for session in compact:
            if await self._compact(session, stamp):
                sent.append(session.sdef.name)
        return sent

    def _compact_reason(self, session, view: dict, stamp: float) -> Optional[str]:
        """Why the range wants ``/compact`` in this idle session now."""
        from . import ctxsize

        sdef = session.sdef
        try:
            rng = ctxsize.compact_range_of(sdef)
            if rng is None:
                return None
            reading = ctxsize.for_session(sdef) or {}
            idle = session.status() == "idle" and not getattr(session, "held_at", None)
        except Exception:
            log.exception("keep-warm: reading %r for the compaction range failed", sdef.name)
            return None
        view["compact_range"] = list(rng)
        return compact_decision(
            view,
            rng=rng,
            tokens=reading.get("tokens"),
            idle=idle,
            last_compact=self._compacted.get(sdef.name),
            now=stamp,
        )

    async def _compact(self, session, stamp: float) -> bool:
        from .session import delivery_wake

        name = session.sdef.name
        # Look again right before typing: a turn may have started since the
        # tick read the status, and /compact must not land in one.
        try:
            if session.status() != "idle":
                return False
        except Exception:
            return False
        # deliver_command, never deliver: deliver puts its time stamp and any
        # held notices in front of the text (or holds the text itself), and
        # a slash command runs only as the first thing on the line.
        command = getattr(session, "deliver_command", None)
        if command is None:
            return False
        try:
            with delivery_wake("notice"):
                delivered = await command(COMPACT_TEXT)
        except Exception:
            log.exception("compaction-range /compact to %r failed", name)
            return False
        if delivered:
            self._compacted[name] = stamp
            view = self._views.get(name)
            if view is not None:
                view["last_compact"] = stamp
            log.info("compaction range: /compact delivered to %r", name)
        return bool(delivered)

    def _evaluate_one(self, session, stamp, episodes, limit, *, arm: bool) -> dict:
        sdef = session.sdef
        name = sdef.name
        last, seen_ttl = self._reads.get(name, (None, None))
        ttl, ttl_source = resolve_ttl(sdef, seen_ttl)
        window_on, window_source = window_setting(sdef)
        timer_until = getattr(sdef, "keepwarm_until", None)
        try:
            idle = session.status() == "idle"
        except Exception:
            idle = False
        held = bool(getattr(session, "held_at", None))
        armed = self._armed.get(name)
        # A process adopted from a surviving PTY host kept its prompt prefix
        # across a daemon restart, so it is not held like a new process. The
        # mark is on the session instance: ``manager.adopted`` keeps the name
        # for the daemon's lifetime, so a later respawn under the same name
        # must not inherit the exception (claunch-j0ixf.1).
        adopted = bool(getattr(session, "adopted_process", False))
        process_started = None if adopted else session_process_started(session)
        view = evaluate(
            now=stamp,
            window_on=window_on,
            episode_start=episodes.get(name),
            window_limit=limit,
            timer_until=timer_until,
            last_activity=last,
            last_ping=self._pinged.get(name),
            armed_at=armed if armed is not None else (stamp if arm else None),
            ttl=ttl,
            idle=idle and not held,
            process_started=process_started,
        )
        if arm:
            if view["modes"]:
                if armed is None:
                    self._armed[name] = stamp
            else:
                self._armed.pop(name, None)
        view["ttl_source"] = ttl_source
        view["window_source"] = window_source
        view["window_limit"] = limit
        return view

    def refresh(self, session, now: Optional[float] = None) -> dict:
        """Re-evaluate one session after its settings changed, from the last
        tick's reads (no transcript read, no ping). The next tick arms it."""
        stamp = time.time() if now is None else now
        view = self._evaluate_one(session, stamp, self._episodes(), window_max(), arm=False)
        view["due"] = False
        self._views[session.sdef.name] = view
        return view

    async def _ping(self, session, stamp: float) -> bool:
        from .session import delivery_wake

        name = session.sdef.name
        try:
            with delivery_wake("notice"):
                delivered = await session.deliver(PING_TEXT)
        except Exception:
            log.exception("keep-warm ping to %r failed", name)
            return False
        if delivered:
            self._pinged[name] = stamp
            view = self._views.get(name)
            if view is not None:
                view["last_ping"] = stamp
                view["due"] = False
                view["next_ping_at"] = stamp + view["interval"]
            log.info("keep-warm ping delivered to %r", name)
        return bool(delivered)
