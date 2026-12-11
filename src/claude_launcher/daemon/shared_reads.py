"""One answer per read, however many dashboards ask for it (claunch-jkvpv).

Every open dashboard polls the same few paths every five seconds, and every
poll used to run its route from scratch: two control sockets meant the queues
view and the session list were built twice per tick, four meant four times.
Measured on the live daemon before this module: of the 120 event-loop samples
under the control socket's reads, ``h_beads_queues`` held about 53 and
``h_sessions_list`` about 21.

A route wrapped with :func:`shared` answers from one place instead:

- **Joined.** A read that arrives while the same read is being computed waits
  for that computation instead of starting another.
- **Reused.** A finished answer younger than ``max_age`` seconds is served
  again, as the bytes the route wrote -- encoding is paid once as well.
- **Invalidated.** A write this daemon accepted that changes what the route
  shows drops its stored answers at once (:data:`INVALIDATES`), so what a
  person just did on the page shows on the next poll. Changes made outside
  this daemon (an agent's ``br`` call, a transcript growing, a run's state
  committed by its own session) have no event here and are bounded by
  ``max_age`` alone -- that bound is the documented staleness.
- **Prebuilt** (claunch-0ephi.10). A route whose build is expensive can name
  precompute specs (:class:`Prebuild`); a daemon-owned builder thread then
  builds those exact path+query keys ahead of the poll and publishes the
  bytes into this same store. A request for one of them reads the stored
  bytes and never runs the route, so the event loop never pays the build.
  The builder is the only place that builds them, and it is woken by
  :meth:`SharedReads.wrote` when a write lands.
- **Variants** (claunch-qs9ii). A prebuilt route may also declare key
  families the builder does *not* warm but the request path serves for
  :data:`VARIANT_MAX_AGE` -- the rail's ``?project=`` poll -- including
  through a write inside that window. The builder pays nothing for them; the
  cost is that such a view can lag a session change by the window.

What may be wrapped: a route whose answer depends on its path, its query and
the daemon's own state, and on nothing about who is asking. The answer is
handed to every caller of the same key; a route that read the credential,
the peer or a cookie would leak one caller's answer to another.

``max_age`` 0 turns all of it off: every read runs the route, as before. That
is :func:`daemon.api.build_app`'s default, so an app built without the
daemon's configuration (every test) behaves as it always did.

- **Persisted** (claunch-3gb17). A prebuilt answer is also written to disk,
  and the next process serves it while it rebuilds its first one. A restart
  used to mean the first request waited the whole cold build (255 s measured
  on this daemon); the persisted bytes are served from the moment the
  builder starts until the first fresh build lands, under the same
  :data:`HARD_STALE` ceiling, and a file older than that -- or one this
  process cannot read -- is discarded and the build runs as before.

Freshness for a prebuilt route is decided by the builder's liveness, not by
an age: while the builder thread is alive and has published, its stored bytes
are served however old they are (:data:`HARD_STALE` is the hard ceiling for a
wedged builder). The builder's own cadence is what bounds staleness -- one
refresh per build, backing off while the fleet is quiet. That is why
``max_age`` no longer has to be longer than the build, which was the bug this
closes: a 4 s ``max_age`` against an 8 s build meant every poll rebuilt.

The cadence follows the readers (claunch-0ephi.14). A write wakes the builder
for one build, and a read of a key it warms brings the next build forward to
within :data:`MIN_GAP` and restarts its backoff, so an open dashboard is
followed at the poll cadence; a read of a key it does not warm is the request
path's own and does not count. The builder never schedules a build of its own
while someone is reading: it waits for the next read to pull it forward, so a
prebuilt answer is served at most as old as the gap between the read being
served and the previous read of that same key -- 5 s for the rail on the
2026-12-02 boot, one poll interval -- not "never older than the next poll":
after a silence the first read that ends it is served the bytes the last build
published, which can be as old as that silence (up to :data:`MAX_IDLE`) until
its own read pulls a fresh build. A name nothing has
warmed-key-read for :data:`READER_IDLE` seconds is held at :data:`MAX_IDLE`
whatever its bytes do -- a live rail's bytes change with every session's
activity, so "the same bytes twice" alone never backed it off.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import functools
import hashlib
import json
import logging
import os
import statistics
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, FrozenSet, Optional, Sequence, Tuple

from aiohttp import web
from multidict import CIMultiDict, MultiDict

LOG = logging.getLogger(__name__)

#: How long a finished answer is served again, in seconds -- the daemon
#: setting ``shared_read_max_age``. Under the dashboard's five-second poll, so
#: one tab sees an answer at most one poll older than it would have.
DEFAULT_MAX_AGE = 4.0

#: The hard ceiling a prebuilt answer may be served while its builder thread
#: is alive but has stopped publishing, in seconds. 300 s: the longest build
#: observed on this daemon was 255 s (the first cold session list after a
#: restart), and a builder that has published nothing for five minutes is
#: wedged -- falling back to a request-path build is then the right answer.
HARD_STALE = 300.0

#: How long a stored ``beads-queues`` answer is served (claunch-udhfx). Its
#: prebuild cycle is longer than the default expiry: measured 2026-11-30, the
#: builder rebuilt every 7.25 s while a stored answer was served for 4 s, so
#: most polls found it expired and rebuilt on the request path (1.8-2.2 s
#: each -- the fallbacks the stall sampler kept catching). 10 s covers one
#: cycle at 1.4x, so the poll (every 5 s) takes the stored answer on most
#: reads while a lane's busy/idle mark is at most 10 s old. Agreed with qf1's
#: measurement in thread th-720e46, 2026-11-30.
QUEUES_MAX_AGE = 10.0

#: Per-name staleness bound. A name here overrides ``max_age`` for both the
#: ordinary reuse check and the fallback ceiling a prebuilt answer may reach;
#: every name not listed keeps the daemon's global ``max_age`` (4 s). The
#: session list's build has been measured at 8.1 s and 21.2 s on the live
#: daemon (2026-11-29 11:47Z), so its fallback ceiling is the hard ceiling
#: above rather than the poll's four seconds. ``beads-queues`` is bounded by
#: its own prebuild cycle (:data:`QUEUES_MAX_AGE`). A name with **no prebuild
#: target** has no warmed keys, so its value is the plain ceiling its
#: request-path answers are served under (``threads-rail``: 1.5 s, its
#: handlers run in milliseconds and the rail should not lag a thread write).
PER_NAME_MAX_AGE: Dict[str, float] = {"sessions": HARD_STALE,
                                      "threads-rail": 1.5,
                                      "beads-queues": QUEUES_MAX_AGE}

#: How long the request path serves a *variant* key of a prebuilt name (see
#: :class:`Variant`), in seconds. A variant is the dashboard's own poll plus a
#: filter the builder does not warm -- the session rail with ``?project=``,
#: which a cross-repository dashboard polls every few seconds (claunch-qs9ii).
#: Measured 2026-12-03 on the live daemon: at the base 4 s ceiling and a 5 s
#: poll every poll rebuilt it (453-617 ms against the warmed key's 4.9 ms),
#: and a session write moved the generation so a stored answer was refused
#: even inside the ceiling. 12 s covers two polls and keeps the view at most
#: 12 s behind a session change.
VARIANT_MAX_AGE = 12.0

#: The shortest gap, in seconds, between the starts of two builds of the same
#: precompute target -- ``max(MIN_GAP, last build seconds + MIN_GAP)``.
MIN_GAP = 1.0

#: The longest idle backoff, in seconds. When two consecutive builds produce
#: the same bytes (a quiet fleet) the gap doubles up to this; a write or a
#: change in the bytes drops it back to :data:`MIN_GAP`.
MAX_IDLE = 30.0

#: How long, in seconds, after the last read of a name the builder stops
#: treating the target as watched. A dashboard that is open reads every few
#: seconds; once nothing has read the name for this long the builder holds
#: its gap at :data:`MAX_IDLE` until a read pulls the next build forward
#: (claunch-0ephi.14). Before this, a quiet target rebuilt every
#: :data:`MIN_GAP` because the rail's bytes change with every session's
#: activity and the "same bytes" backoff never fired (prebuild_skipped 0 of
#: 808 builds on the 2026-12-02 boot).
READER_IDLE = 60.0

#: Build-time samples kept per target for ``build_seconds_median``.
BUILD_SAMPLES = 20

#: Answers kept at once (one per path + query). The wrapped routes are
#: read in a handful of query forms; the bound only matters to a client that
#: makes up queries.
KEEP = 32

#: The schema tag of a persisted answer (claunch-3gb17). A file written under
#: another tag -- an older daemon, a newer one after a shape change -- is
#: discarded rather than reinterpreted; the build then runs as before.
DISK_SCHEMA = 1

#: The largest answer written to disk, in bytes. The warmed answers are
#: dashboard reads; anything near this bound is not one of them.
DISK_MAX_BYTES = 8 * 1024 * 1024

#: How far into the future a persisted ``built_at`` may read before the file
#: is treated as unreadable, in seconds -- two hosts' wall clocks disagree
#: slightly and a small lead is not a reason to throw an answer away.
DISK_CLOCK_SKEW = 60.0

#: The bytes of an answer that says "not the whole fleet yet" (claunch-fa83c.2).
#: A persisted answer carrying them is dropped on restore instead of served: it
#: was built by a boot that was still restoring, and this process may be ready
#: -- a reader that froze its cache on that flag would keep the freeze for the
#: file's whole HARD_STALE life. Spelled as the encoded member in both
#: separators ``json.dumps`` can produce (the wire writes ``": "``, a compact
#: encoder ``":"``), not as the word, so a row whose text happens to say
#: "partial" cannot match.
_PARTIAL_MARKERS = (b'"partial": true', b'"partial":true')

#: Methods that do not change anything, and so never invalidate.
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

#: How this reading was made, on the response (claunch-11lz6). A reader that
#: waited 2.7 s for ``GET /api/sessions`` with no query -- the key the builder
#: does not warm -- could not tell that wait from the network; the header says
#: which path the answer took:
#:
#: * ``served``  -- a finished answer was reused (the builder's latest, or the
#:   store's, within the name's ceiling). ``hits`` counts this.
#: * ``computed`` -- this request built the answer on the request path.
#:   ``computes`` counts this.
#: * ``joined``  -- a build another request started arrived first and this one
#:   waited for it. The build is that request's ``computed``, so counting it
#:   here too would make the header disagree with ``computes``; ``joins``
#:   counts this.
#:
#: The value describes *this* reading, so it is set when the response is
#: handed over and never stored with the bytes: a stored ``computed`` would
#: be replayed as the provenance of every later reuse of the same body.
PROVENANCE_HEADER = "X-Claunch-Shared-Read"

#: Reads whose answer carries a collection ``ETag``: the hash of the answer's
#: own bytes, computed when the answer is built and kept with it (claunch-4kysk,
#: docs on the issue). The hash is the version a poller sends back as
#: ``If-None-Match`` to be told "unchanged" with a 304; an answer rebuilt from
#: an unchanged state hashes the same, so the version survives a restart and
#: needs no change counter. Only reads whose bytes are deterministic belong
#: here -- an answer carrying a build time or a latency reading hashes
#: differently on every build, and its 304 would never be served.
ETAG_READS = frozenset({"sessions"})

# The session writes that come with typing and resizing: one per keystroke or
# drag, and none of them changes a row of the session list. Written as
# suffixes: a whole "/keys" route string in a module reads, to
# tests/test_delivery_contract.py, as a sender posting to the raw passthrough.
_TYPING = frozenset(
    "/api/sessions/{name}/" + suffix
    for suffix in ("keys", "resize", "paste-image", "line-sync")
)

# The session writes that change which lanes the queues view has, or whose
# sessions they belong to.
_SESSION_LIFECYCLE = frozenset({
    "/api/sessions",
    "/api/sessions/kill",
    "/api/sessions/pause",
    "/api/sessions/resume",
    "/api/sessions/respawn",
    "/api/sessions/archive",
    "/api/sessions/{name}",
    "/api/sessions/{name}/kill",
    "/api/sessions/{name}/pause",
    "/api/sessions/{name}/archive",
    "/api/sessions/{name}/respawn",
    "/api/sessions/{name}/children",
    "/api/sessions/{name}/children/{child}/kill",
    "/api/sessions/{name}/parent",
    "/api/sessions/{name}/detach",
    "/api/sessions/{name}/handoff",
    "/api/sessions/{name}/quick-fork",
    "/api/sessions/{name}/beads",
})


@dataclass(frozen=True)
class Invalidation:
    """Which accepted writes drop a route's stored answers.

    Matched against the write's route template (``/api/sessions/{name}/kill``,
    not the concrete path), so the rule names routes the way the router
    registers them -- see the test that checks every name here is one.
    """

    prefixes: Tuple[str, ...] = ()
    exact: FrozenSet[str] = frozenset()
    excluded: FrozenSet[str] = frozenset()

    def matches(self, template: str) -> bool:
        if template in self.excluded:
            return False
        if template in self.exact:
            return True
        return any(template == p or template.startswith(p + "/") for p in self.prefixes)


#: Route name -> the writes that invalidate it. Writes not named here (mesh
#: messages, the measurement window, peer traffic, ``/api/batch`` -- the
#: page's read fallback, which is a POST) leave stored answers alone; the
#: live count that set this list is on claunch-jkvpv (DESIGN AMENDMENT).
INVALIDATES: Dict[str, Invalidation] = {
    "sessions": Invalidation(prefixes=("/api/sessions",), excluded=_TYPING),
    "beads-queues": Invalidation(
        prefixes=("/api/beads", "/api/cflow", "/api/cflow2"),
        exact=_SESSION_LIFECYCLE,
        excluded=frozenset({"/api/cflow/definition/validate"}),
    ),
    # The profile listing reads config and probes every harness. Measured on
    # the live daemon: 36.5% of the event loop's samples over fifteen seconds
    # were under it, and a thread pane waiting on the same loop took seconds
    # to open (claunch-8utpv). The page's own writes to what it shows go
    # through these routes; an edit of the config file outside this daemon
    # is bounded by ``max_age``.
    "profiles": Invalidation(
        prefixes=("/api/profiles", "/api/harnesses", "/api/install"),
    ),
    # The dashboard's thread rail (claunch-628aj). Everything it draws is a
    # thread row or a message: opening, closing, renaming, tuning or muting a
    # thread, writing to one, inviting or removing a guest, and answering a
    # gate posted in one all land on ``/api/threads``. The nudge cards it
    # carries come from the nudge clock's own writes, which never pass through
    # this middleware -- :func:`daemon.ask_nudge.install` drops the rail
    # directly after a tick that stamped something, so a nudge shows on the
    # next poll instead of at ``max_age``.
    "threads-rail": Invalidation(prefixes=("/api/threads",)),
}


@dataclass(frozen=True)
class Prebuild:
    """One path+query a builder thread keeps warm.

    ``name`` is the route's :data:`INVALIDATES` entry; the key is built the
    same way :meth:`SharedReads.key` builds one, so the prebuilt answer and
    the request's lookup are the same key.
    """

    name: str
    path: str
    query: Tuple[Tuple[str, str], ...] = ()

    def key(self) -> tuple:
        return (self.name, self.path, tuple(sorted(self.query)))


@dataclass(frozen=True)
class Variant:
    """A key family the request path builds, served with a longer window.

    A :class:`Prebuild` names one exact key the builder thread keeps warm. A
    variant names keys the builder does *not* warm -- they carry a parameter
    the caller chooses (the session rail's ``?project=``, claunch-qs9ii) --
    and gives the request path's stored answers a window longer than the base
    ``max_age``. ``query`` is the part of the query every variant key must
    match; ``variable`` names the parameters that may vary beside it (repeatable,
    any value). A key with any other parameter is not this variant, so
    ``?view=rail&state=all`` keeps the base ceiling (the review's finding,
    claunch-0ephi.10).

    Inside its window a variant's stored answer is served through a write,
    as a warmed key's is: a write bumps the generation, and the warmed key's
    exemption is the model this follows. The cost is bounded staleness --
    at most ``max_age`` seconds behind a session change -- and that is the
    trade the issue chose over precomputing one build per project.
    """

    path: str
    query: Tuple[Tuple[str, str], ...] = ()
    variable: Tuple[str, ...] = ()
    max_age: float = VARIANT_MAX_AGE

    def matches(self, key: tuple) -> bool:
        """Whether ``key`` (a :meth:`SharedReads.key` value) is this variant."""
        _name, path, pairs = key
        if path != self.path:
            return False
        present = set(pairs)
        if not all(pair in present for pair in self.query):
            return False
        base = {name for name, _value in self.query}
        return all(name in base or name in self.variable for name, _value in pairs)


#: How long the request path serves a :class:`Window` key, in seconds, by
#: default -- the session rail's ended page (claunch-8atql).
WINDOW_MAX_AGE = 30.0


@dataclass(frozen=True)
class Window(Variant):
    """A key family the request path builds, served longer while what it
    depends on has not moved (claunch-8atql).

    Matched like a :class:`Variant` (``query`` must be present, ``variable``
    may vary). Unlike a variant, a write still drops it: its stored answer is
    reused only while the name's generation is the one it was built under.
    The ended page carries no commit chips (``/rail-commits`` reads those),
    so the generation -- a write, or a session changing state, which
    ``changed`` counts (claunch-2zzjl) -- is everything its rows depend on.

    The ended page was rebuilt 6.6 times a minute at the base 4 s ceiling
    (5.1 CPU-s/min, 2026-12-03 20:24-20:54), while the rows it lists change
    only when a session ends or is archived.
    """

    max_age: float = WINDOW_MAX_AGE


@dataclass(frozen=True)
class PrebuildTarget:
    """A route handler and the keys the builder keeps warm for it.

    ``handler`` is the route handler *inside* the :func:`shared` wrapper --
    the builder calls it directly, so it never re-enters the read path.
    ``variants`` are key families the builder does not warm but the request
    path serves with a longer window (:class:`Variant`).
    """

    name: str
    handler: Callable
    specs: Tuple[Prebuild, ...] = ()
    variants: Tuple[Variant, ...] = ()
    windows: Tuple[Window, ...] = ()


@dataclass
class _Stored:
    generation: int
    done_at: float
    status: int
    headers: Tuple[Tuple[str, str], ...]
    body: bytes
    compress: bool
    #: What the route put on its response object beside the body (a
    #: StreamResponse is a mapping), handed to every reader with the bytes:
    #: the session rail's per-row texts, which a reader cuts its own answer
    #: from (api.h_sessions_list). Read-only by the readers.
    extra: dict = field(default_factory=dict)


@dataclass
class _Counters:
    computes: int = 0
    hits: int = 0
    joins: int = 0
    invalidations: int = 0
    prebuilds: int = 0
    prebuild_skipped: int = 0
    fallbacks: int = 0
    restored: int = 0
    by: collections.Counter = field(default_factory=collections.Counter)
    build_seconds: collections.deque = field(
        default_factory=lambda: collections.deque(maxlen=BUILD_SAMPLES))
    #: When a reader last asked for this name, by ``SharedReads.clock``. The
    #: builder reads it to tell a watched target (a dashboard is polling it)
    #: from an idle one, and only an idle target over :data:`READER_IDLE` is
    #: held at :data:`MAX_IDLE` (claunch-0ephi.14).
    last_hit: Optional[float] = None


@dataclass
class _TargetState:
    """The builder's bookkeeping for one precompute target."""

    target: PrebuildTarget
    next_at: float = 0.0
    interval: float = MIN_GAP
    last_publish: Optional[float] = None
    #: Set by :meth:`SharedReads.wrote`: the next build must not back off.
    woken: bool = False
    warned_slow: bool = False
    #: Wall-clock time the persisted answer now served was built at, by the
    #: earlier process. ``None`` once a build of this process has replaced it.
    restored_built_at: Optional[float] = None
    #: The keys this builder itself keeps warm. Only these may be served
    #: regardless of generation while it is alive, and only a miss on one of
    #: them is a builder fallback: any other key of the same name is written
    #: and rebuilt by the request path alone (claunch-0ephi.10, the review's
    #: finding -- an archive or active view would otherwise stay stale).
    spec_keys: frozenset = frozenset()

    def __post_init__(self) -> None:
        self.spec_keys = frozenset(spec.key() for spec in self.target.specs)

    def variant_max_age(self, key: tuple) -> Optional[float]:
        """The window this key's stored answer is served for, or ``None``.

        ``None`` for every key that is not a declared variant: those keep the
        base ``max_age`` and a write drops them.
        """
        for variant in self.target.variants:
            if variant.matches(key):
                return variant.max_age
        return None

    def window_for(self, key: tuple) -> Optional["Window"]:
        """The :class:`Window` this key belongs to, or ``None``."""
        for window in self.target.windows:
            if window.matches(key):
                return window
        return None


class SharedReads:
    """The stored answers, the reads in flight, and their counters."""

    def __init__(self, max_age: float = 0.0, *, keep: int = KEEP,
                 clock: Callable[[], float] = time.monotonic,
                 rules: Optional[Dict[str, Invalidation]] = None,
                 overrides: Optional[Dict[str, float]] = None,
                 prebuild: Sequence[PrebuildTarget] = (),
                 disk_dir: Optional[Path] = None) -> None:
        self.max_age = max(0.0, float(max_age or 0.0))
        #: Where published answers are kept between processes, or ``None``
        #: for a store that lives only this process's lifetime (every test
        #: that does not ask for the daemon's directory).
        self.disk_dir = Path(disk_dir) if disk_dir is not None else None
        self.keep = keep
        self.clock = clock
        self.rules = INVALIDATES if rules is None else rules
        self.overrides = dict(PER_NAME_MAX_AGE if overrides is None else overrides)
        self.prebuild_targets = tuple(prebuild)
        self.started_at = clock()
        # Everything below is touched by the event loop and, for prebuilt
        # names, by the builder thread; the lock is what makes that safe on a
        # no-GIL interpreter. It is never held across an ``await``.
        self._lock = threading.RLock()
        self._stored: "collections.OrderedDict[tuple, _Stored]" = collections.OrderedDict()
        self._flight: Dict[tuple, Tuple[int, asyncio.Future]] = {}
        self._generation: Dict[str, int] = collections.defaultdict(int)
        self._counters: Dict[str, _Counters] = collections.defaultdict(_Counters)
        self._builder_states: Dict[str, _TargetState] = {
            target.name: _TargetState(target=target) for target in self.prebuild_targets
        }
        self._builder: Optional["_Builder"] = None
        self._app = None
        #: The daemon's event loop, recorded when the builder starts. The
        #: builder thread hands work that must run there (a route's branch
        #: read) back through it rather than touching its own loop.
        self.daemon_loop: Optional[asyncio.AbstractEventLoop] = None

    @property
    def enabled(self) -> bool:
        return self.max_age > 0

    def max_age_for(self, name: str) -> float:
        """The reuse ceiling for ``name``'s answers.

        When the builder has a state for ``name`` this is the fallback window
        of the keys it warms (the builder is gone or stuck). A key of the same
        name the builder does not warm keeps the base ``max_age`` -- it is the
        request path's alone (claunch-0ephi.10, the review's finding). A name
        with no builder at all has no warmed keys, so the override is its plain
        ceiling (``threads-rail``, claunch-628aj).
        """
        return float(self.overrides.get(name, self.max_age))

    def _prebuilt(self, name: str) -> bool:
        return name in self._builder_states

    @staticmethod
    def key(name: str, request: web.Request) -> tuple:
        # Sorted, so ``?a=1&b=2`` and ``?b=2&a=1`` are one read.
        return (name, request.path, tuple(sorted(request.query.items())))

    def _generation_of(self, name: str) -> int:
        with self._lock:
            return self._generation.get(name, 0)

    # -- builder lifecycle ----------------------------------------------

    def start_builder(self, app) -> None:
        """Build the precompute keys in a background thread (the warmup).

        Called by the daemon after the fleet is restored, so the first build
        already sees every session. Tests call it explicitly; an app that
        never calls it behaves exactly as before this feature.

        It does not take the previous process's answers: the boot does that
        before the socket accepts (``restore()``, claunch-x8dqu), so a poll
        that lands between the bind and this thread's first pass is answered
        from the file instead of running the whole build itself.
        """
        if not self.enabled or self._builder is not None or not self._builder_states:
            return
        self._app = app
        try:
            self.daemon_loop = asyncio.get_running_loop()
        except RuntimeError:
            # A caller with no loop running has nothing to schedule on; the
            # builder still builds, it only cannot start a branch read.
            self.daemon_loop = None
        self._builder = _Builder(self)
        self._builder.start()

    def stop_builder(self) -> None:
        builder = self._builder
        if builder is None:
            return
        builder.stop()
        builder.join(timeout=10.0)
        self._builder = None

    def builder_alive(self) -> bool:
        builder = self._builder
        return builder is not None and builder.is_alive()

    def _served_by_builder(self, name: str, key: tuple) -> Optional[_Stored]:
        """The stored bytes a live builder owns for ``key``, or ``None``.

        Served regardless of the store's generation, for the keys the builder
        itself keeps warm: a write that invalidated such an answer is what
        wakes the builder, and the previous bytes stay readable until the new
        build lands -- the loop must never wait for a build (claunch-0ephi.10,
        the review's rule 3a). Any other key of the same name (an archive or
        active rail view) is built and stored by the request path and rebuilt
        by nobody, so it is left to the normal read path, which honours the
        generation and the base ``max_age``.
        """
        if not self._prebuilt(name) or not self.builder_alive():
            return None
        with self._lock:
            state = self._builder_states.get(name)
            if state is None or state.last_publish is None:
                return None
            if key not in state.spec_keys:
                return None
            if self.clock() - state.last_publish > HARD_STALE:
                return None
            stored = self._stored.get(key)
            if stored is None:
                return None
            self._stored.move_to_end(key)
            return stored

    def stored_etag(self, key: tuple) -> Optional[str]:
        """The ``ETag`` the answer held for ``key`` carries, or ``None``.

        Read without rebuilding and without the generation check the read
        path applies: the caller is a write that has just happened and wants
        the collection version to report beside the rows it changed
        (claunch-zfxol, :func:`collection_version`). The answer in hand may be
        the state from just before that write -- see :func:`collection_version`
        for why that is still the right value to hand out.
        """
        with self._lock:
            stored = self._stored.get(key)
        if stored is None:
            return None
        for header, value in stored.headers:
            if header.lower() == "etag":
                return value
        return None

    def publish(self, name: str, key: tuple, response) -> Optional[_Stored]:
        """Store a builder's answer, unless a write landed while it built.

        The answer is captured with the same rule the request path uses
        (:data:`ETAG_READS`), because a published answer is served instead
        of the route's own: without the ``ETag`` here, every warmed answer a
        dashboard receives would come without its collection version, and a
        poller's ``If-None-Match`` could never match (claunch-j5agx review --
        measured on the live daemon as ``served`` with no ``ETag``).
        :meth:`stored_etag` reads that header back for the mutation
        envelope, so it is the same value in both directions.
        """
        done_at = self.clock()
        generation = self._generation_of(name)
        stored = _capture(response, generation, done_at,
                          etag=name in ETAG_READS)
        if stored.status != 200:
            return None
        with self._lock:
            if self._generation.get(name, 0) != generation:
                return None
            self._stored[key] = stored
            self._stored.move_to_end(key)
            while len(self._stored) > self.keep:
                self._stored.popitem(last=False)
            self._counters[name].prebuilds += 1
            state = self._builder_states.get(name)
            if state is not None:
                state.last_publish = done_at
                state.restored_built_at = None
        self._persist(key, stored)
        return stored

    # -- what survives the process (claunch-3gb17) ----------------------

    def _disk_path(self, key: tuple) -> Path:
        """The file one key's answer is kept in, stable across processes."""
        blob = json.dumps([key[0], key[1], [list(pair) for pair in key[2]]],
                          ensure_ascii=False, sort_keys=True)
        return self.disk_dir / (hashlib.sha1(blob.encode("utf-8")).hexdigest() + ".json")

    def _persist(self, key: tuple, stored: _Stored) -> None:
        """Write one warmed answer, so a restart need not rebuild it blind.

        Only the keys the builder itself warms are written: they are the ones
        this store is allowed to serve regardless of generation. A failure
        here is not the daemon's -- the in-memory answer is already stored
        and the build path does not depend on the file.
        """
        if self.disk_dir is None or not self._prebuilt(key[0]):
            return
        state = self._builder_states.get(key[0])
        if state is None or key not in state.spec_keys:
            return
        if len(stored.body) > DISK_MAX_BYTES:
            return
        record = {
            "schema": DISK_SCHEMA,
            "name": key[0],
            "path": key[1],
            "query": [list(pair) for pair in key[2]],
            "built_at": time.time(),
            "status": stored.status,
            "headers": [list(pair) for pair in stored.headers],
            "compress": stored.compress,
            "extra": stored.extra,
            "body": base64.b64encode(stored.body).decode("ascii"),
        }
        try:
            payload = json.dumps(record, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            # An answer this module cannot write down is still served from
            # memory; the next process simply builds it again.
            LOG.debug("shared-reads: answer for %r is not persistable", key)
            return
        target = self._disk_path(key)
        tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        try:
            self.disk_dir.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(payload)
            os.replace(tmp, target)
        except OSError:
            LOG.debug("shared-reads: could not persist %r", key, exc_info=True)

    def restore(self) -> int:
        """Serve what the previous process wrote, until this one rebuilds.

        Returns how many answers were taken. A file this process cannot read,
        a schema it does not know, a key the target no longer warms, or bytes
        older than :data:`HARD_STALE` are discarded -- each of them leaves the
        answer to the build, which is what ran before this feature.
        """
        if self.disk_dir is None or not self.enabled:
            return 0
        try:
            files = sorted(self.disk_dir.glob("*.json"))
        except OSError:
            return 0
        now_wall = time.time()
        now = self.clock()
        restored = 0
        for path in files:
            record = self._read_record(path)
            if record is None:
                self._discard(path)
                continue
            name = record["name"]
            state = self._builder_states.get(name)
            if state is None or record["key"] not in state.spec_keys:
                self._discard(path)
                continue
            age = now_wall - record["built_at"]
            if age > HARD_STALE or age < -DISK_CLOCK_SKEW:
                self._discard(path)
                continue
            stored = record["stored"]
            if any(marker in stored.body for marker in _PARTIAL_MARKERS):
                # An answer that said "this is not the whole fleet yet"
                # (``partial``, claunch-fa83c.2). It was built by a boot that
                # was still restoring; this process may be ready, and a
                # reader that froze its cache on that flag would keep the
                # freeze for the file's whole HARD_STALE life. Dropped here,
                # not served: the first build writes a whole answer.
                LOG.info("shared-reads: %s not restored from %s -- the answer "
                         "was partial", record["key"][0], path.name)
                self._discard(path)
                continue
            with self._lock:
                if record["key"] in self._stored:
                    # Something in this process already answered this key;
                    # a file cannot be fresher than that. Said out loud
                    # because this branch used to skip without a trace: a
                    # key that came back from the file and one that was
                    # skipped here both left ``restored`` flat (claunch-x8dqu).
                    LOG.info("shared-reads: %s not restored from %s -- this "
                             "process already answered it", record["key"][0],
                             path.name)
                    continue
                self._stored[record["key"]] = stored
                self._stored.move_to_end(record["key"])
                state.last_publish = now
                state.restored_built_at = record["built_at"]
                self._counters[name].restored += 1
            restored += 1
        if restored:
            LOG.info("shared-reads: restored %d answers from %s",
                     restored, self.disk_dir)
        return restored

    def _read_record(self, path: Path) -> Optional[dict]:
        """One persisted answer as a record, or ``None`` if it is unusable."""
        try:
            record = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(record, dict) or record.get("schema") != DISK_SCHEMA:
            return None
        name = record.get("name")
        if not isinstance(name, str) or name not in self._builder_states:
            return None
        query = record.get("query")
        if not isinstance(query, list):
            return None
        try:
            key = (name, record.get("path"), tuple(tuple(pair) for pair in query))
            built_at = float(record.get("built_at"))
            body = base64.b64decode(record.get("body") or "", validate=True)
            headers = tuple((str(k), str(v)) for k, v in record.get("headers") or ())
            extra = record.get("extra") or {}
            status = int(record.get("status") or 200)
        except (TypeError, ValueError):
            return None
        if status != 200 or len(body) > DISK_MAX_BYTES or not isinstance(extra, dict):
            return None
        stored = _Stored(generation=self._generation_of(name), done_at=self.clock(),
                         status=status, headers=headers, body=body,
                         compress=bool(record.get("compress")), extra=dict(extra))
        return {"name": name, "key": key, "built_at": built_at, "stored": stored}

    @staticmethod
    def _discard(path: Path) -> None:
        """Drop a file this process will not use; the next build rewrites it."""
        try:
            path.unlink()
        except OSError:
            pass

    async def _build_one(self, target: PrebuildTarget, spec: Prebuild) -> Optional[bytes]:
        request = _PrebuildRequest(self._app, spec.path, spec.query)
        response = await target.handler(request)
        stored = self.publish(spec.name, spec.key(), response)
        return None if stored is None else stored.body

    def _run_target(self, state: _TargetState, loop) -> None:
        """One build of every key of ``state``'s target, then the next gap."""
        started = time.monotonic()
        ok = True
        for spec in state.target.specs:
            if not self.builder_alive():
                ok = False
                break
            try:
                body = loop.run_until_complete(self._build_one(state.target, spec))
            except Exception:  # noqa: BLE001 -- one failed build is not the daemon's
                LOG.exception("shared-reads: prebuild %s %s failed",
                              state.target.name, spec.path)
                body = None
            if body is None:
                ok = False
                break
        elapsed = time.monotonic() - started
        name = state.target.name
        now = self.clock()
        with self._lock:
            counters = self._counters[name]
            counters.build_seconds.append(round(elapsed, 3))
            idle = counters.last_hit is None or now - counters.last_hit > READER_IDLE
            if ok:
                if state.woken:
                    # A write woke this build: it is the one that brings the
                    # store forward for whoever reads next. It is never
                    # stretched for being idle, but it schedules no successor
                    # of its own either -- ``elapsed + MIN_GAP`` built once
                    # more for bytes nothing had changed since, once per
                    # write (claunch-0ephi.14.1). The next write wakes it and
                    # the next read pulls it forward, so it settles below
                    # like any other build.
                    state.interval = MIN_GAP
                if idle:
                    # Nobody has read a warmed key of this name within
                    # READER_IDLE: hold the gap at MAX_IDLE. "The same bytes
                    # twice" is not the signal here -- a live rail's bytes
                    # change with every session's activity, so on the
                    # 2026-12-02 boot that branch never fired (prebuild_skipped
                    # 0 of 808 builds) and the target was rebuilt every MIN_GAP
                    # for no reader (claunch-0ephi.14). A read pulls next_at
                    # forward, and a write wakes the builder.
                    state.interval = MAX_IDLE
                    wait = max(MIN_GAP, elapsed + MIN_GAP, MAX_IDLE)
                    counters.prebuild_skipped += 1
                else:
                    # Somebody is reading: the next build is the one their
                    # next read asks for, so the builder schedules none of its
                    # own and waits out the longest gap. Building on its own
                    # at MIN_GAP while a dashboard polled every five seconds
                    # produced 4.8 builds per read (measured with the same app
                    # on both trees), and each build is what this issue is
                    # about. The reader's next poll pulls ``next_at`` to
                    # within MIN_GAP, so the answer it gets is at most one
                    # read interval old -- the bound the module docstring
                    # states.
                    state.interval = MAX_IDLE
                    wait = max(MIN_GAP, elapsed + MIN_GAP, MAX_IDLE)
                state.woken = False
                state.next_at = now + wait
            else:
                state.next_at = now + max(MIN_GAP, elapsed + MIN_GAP)
            median = statistics.median(counters.build_seconds) if counters.build_seconds else 0.0
            if median > 60.0 and not state.warned_slow:
                state.warned_slow = True
                LOG.warning(
                    "shared-reads: prebuild %s takes %.1fs median -- per-row "
                    "work dominates the build", name, median)
            elif median <= 60.0:
                state.warned_slow = False

    # -- the read path --------------------------------------------------

    async def read(self, name: str, request: web.Request, handler) -> web.StreamResponse:
        key = self.key(name, request)
        counters = self._counters[name]
        state = self._builder_states.get(name)
        # A read is the builder's second signal, beside a write: the next
        # build is due within MIN_GAP and the backoff starts over, so a
        # dashboard that just opened is followed at the same cadence as one
        # that never stopped polling. ``min`` of ``next_at`` never delays a
        # build, only brings an idle one forward.
        #
        # Only a read of a key the builder warms is that signal. A key it
        # does not warm (``state=ended``, ``fields=timeline``) is served by
        # the request path alone and never by a precompute, so counting it
        # as a reader kept the builder awake for an answer nobody would take
        # from it (the review's finding, claunch-0ephi.14).
        warmed = state is not None and key in state.spec_keys
        if warmed:
            now = self.clock()
            with self._lock:
                counters.last_hit = now
                state.interval = MIN_GAP
                state.next_at = min(state.next_at, now + MIN_GAP)
        served = self._served_by_builder(name, key)
        if served is not None:
            with self._lock:
                counters.hits += 1
            return _with_provenance(_rebuild(served), "served")
        generation = self._generation_of(name)
        # The per-name ceiling means two different things, and which one
        # applies is decided by whether the builder has a state for the name.
        #   -- No builder for this name: every key of it is the request path's
        #      own, so the override is a plain ceiling (``threads-rail``: the
        #      rail is served from the request path alone, claunch-628aj).
        #   -- A builder exists: the override is the fallback window of the
        #      keys it warms. A key it does not warm (``state=all``/
        #      ``active``/...) is the request path's alone and keeps the base
        #      max_age -- otherwise one write would leave it stale for
        #      HARD_STALE (the review's finding, claunch-0ephi.10).
        # Reading the override only in the warmed branch left a name without a
        # builder at the base max_age while ``stats()`` reported the override
        # (claunch-628aj review: 1.5 s held for 4 s).
        #
        # A variant key (the rail with ``?project=``) is the request path's
        # own too, but its answers are the dashboard's poll with a filter on
        # it, so they get their own window instead of the base one -- and
        # inside that window a write does not drop them, as it does not drop
        # a warmed key's (claunch-qs9ii). Any other unwarmed key keeps both
        # rules as they were.
        variant_age = (
            state.variant_max_age(key) if state is not None and not warmed else None)
        # A window key (the rail's ended page) gets a longer ceiling but keeps
        # the generation rule (claunch-8atql).
        window = (state.window_for(key)
                  if state is not None and not warmed and variant_age is None else None)
        if state is None or warmed:
            age = self.max_age_for(name)
        elif variant_age is not None:
            age = variant_age
        elif window is not None:
            age = window.max_age
        else:
            age = self.max_age
        with self._lock:
            stored = self._stored.get(key)
            if stored is not None:
                self._stored.move_to_end(key)
        same_version = stored is not None and (
            stored.generation == generation or variant_age is not None)
        if (same_version and self.clock() - stored.done_at <= age):
            with self._lock:
                counters.hits += 1
            return _with_provenance(_rebuild(stored), "served")
        if warmed:
            # A key the builder keeps warm was not served: no builder yet,
            # the thread ended, or it has published nothing for HARD_STALE.
            # The request path is the fallback, and this counter is how a
            # reader sees it running. Another key of the name is not one.
            with self._lock:
                counters.fallbacks += 1
        flight = self._flight.get(key)
        if flight is not None and flight[0] == generation:
            with self._lock:
                counters.joins += 1
            # Not this request's build: the one it waited for was counted as
            # that reader's ``computed``. The header says so (``joined``), so
            # it never reads as more builds than ``computes`` counted.
            provenance = "joined"
        else:
            with self._lock:
                counters.computes += 1
            # A task of its own, so the reader that started it going away
            # (a closed tab, a cancelled read) does not cancel it for the
            # others waiting on it.
            task = asyncio.ensure_future(
                self._compute(name, key, generation, request, handler))
            # Retrieved here as well, so a failure nobody is left waiting for
            # is not reported as never retrieved.
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
            flight = (generation, task)
            self._flight[key] = flight
            provenance = "computed"
        stored = await asyncio.shield(flight[1])
        return _with_provenance(_rebuild(stored), provenance)

    async def _compute(self, name, key, generation, request, handler) -> _Stored:
        try:
            response = await handler(request)
            stored = _capture(response, generation, self.clock(),
                              etag=name in ETAG_READS)
        finally:
            current = self._flight.get(key)
            if current is not None and current[0] == generation:
                del self._flight[key]
        # Kept only when nothing it depends on was written while it was being
        # built, and only a success: an error is handed to the reads that
        # waited on it and asked for again by the next one.
        if stored.status == 200 and self._generation_of(name) == generation:
            with self._lock:
                if self._generation.get(name, 0) == generation:
                    self._stored[key] = stored
                    self._stored.move_to_end(key)
                    while len(self._stored) > self.keep:
                        self._stored.popitem(last=False)
        return stored

    def wrote(self, method: str, template: Optional[str], status: int) -> None:
        """An accepted request: drop the answers it may have changed."""
        if method in READ_METHODS or not template or status >= 400:
            return
        for name, rule in self.rules.items():
            if rule.matches(template):
                self._bump(name, template)

    def changed(self, name: str, why: str = "internal") -> None:
        """Something ``name`` answers from changed inside the daemon, with no
        HTTP write to say so: drop its answers as an accepted write would, and
        wake its builder (claunch-2zzjl).

        The session rail's builder was woken only by writes, so a session that
        ended on its own (process exit, a kill the daemon made) stayed
        ``running`` on the rail until the builder's idle backoff ran out --
        up to :data:`MAX_IDLE` plus a build. ``why`` is counted in
        ``stats()['by']`` beside the write routes.
        """
        if name in self.rules:
            self._bump(name, why)

    def _bump(self, name: str, why: str) -> None:
        """Move ``name``'s generation and wake or drop what depends on it."""
        with self._lock:
            self._generation[name] = self._generation.get(name, 0) + 1
            counters = self._counters[name]
            counters.invalidations += 1
            counters.by[why] += 1
            if self._prebuilt(name):
                # A prebuilt answer is not dropped: the next read serves
                # the previous bytes while the builder rebuilds. Only the
                # generation moves, which is what wakes the builder and
                # keeps a build started before this write out of the store.
                state = self._builder_states.get(name)
                if state is not None:
                    state.woken = True
                    state.interval = MIN_GAP
                    state.next_at = min(state.next_at, self.clock() + MIN_GAP)
            else:
                for key in [k for k in self._stored if k[0] == name]:
                    del self._stored[key]

    def stats(self) -> dict:
        now = self.clock()
        routes = {}
        with self._lock:
            names = sorted(set(self.rules) | set(self._counters) | set(self._builder_states))
            for name in names:
                c = self._counters[name]
                kept = [s for k, s in self._stored.items() if k[0] == name]
                state = self._builder_states.get(name)
                samples = list(c.build_seconds)
                routes[name] = {
                    "computes": c.computes,
                    "hits": c.hits,
                    "joins": c.joins,
                    "invalidations": c.invalidations,
                    "invalidated_by": dict(c.by.most_common()),
                    "stored": len(kept),
                    "stored_bytes": sum(len(s.body) for s in kept),
                    "oldest_age_s": round(max((now - s.done_at for s in kept), default=0.0), 3),
                    # The name's ceiling: the warmed keys' fallback window, or
                    # the plain ceiling of a name with no builder (the same
                    # value ``read`` picks, whatever the key).
                    "max_age": self.max_age_for(name),
                    "prebuilt": state is not None,
                    "builder_alive": bool(state is not None and self.builder_alive()),
                    "prebuilds": c.prebuilds,
                    "prebuild_skipped": c.prebuild_skipped,
                    "fallbacks": c.fallbacks,
                    "restored": c.restored,
                    "restored_built_at": (
                        None if state is None else state.restored_built_at),
                    "publish_age_s": (
                        None if state is None or state.last_publish is None
                        else round(now - state.last_publish, 3)),
                    # How long since anything asked for this name, which is
                    # what holds the builder at MAX_IDLE past READER_IDLE
                    # (claunch-0ephi.14); ``None`` until the first read.
                    "last_hit_age_s": (
                        None if c.last_hit is None else round(now - c.last_hit, 3)),
                    "build_seconds_last": samples[-1] if samples else None,
                    "build_seconds_median": (
                        round(statistics.median(samples), 3) if samples else None),
                    "prebuild_interval_s": (
                        round(state.interval, 3) if state is not None else None),
                }
        return {
            "max_age": self.max_age,
            "enabled": self.enabled,
            "since_s": round(now - self.started_at, 3),
            "overrides": dict(self.overrides),
            "routes": routes,
        }


class _PrebuildRequest:
    """The little of ``web.Request`` a prebuilt route may read.

    A real request is tied to a connection and a writer; the builder needs
    only the app, the path and the query. A route that reads anything else
    (the credential, the peer, headers) may not be prebuilt -- the same rule
    :mod:`daemon.shared_reads` already states for what may be shared.
    """

    __slots__ = ("app", "method", "path", "query", "headers", "match_info", "rel_url",
                 "prebuild")

    def __init__(self, app, path: str, query: Sequence[Tuple[str, str]] = ()) -> None:
        self.app = app
        self.method = "GET"
        self.path = path
        self.query = MultiDict(query)
        self.headers = CIMultiDict()
        self.match_info = {}
        self.rel_url = path
        self.prebuild = True

    def get(self, key, default=None):
        return default


class _Builder(threading.Thread):
    """The daemon's one precompute thread.

    It has an event loop of its own so a route's ``await``s run somewhere
    that is not the daemon's loop; on a no-GIL interpreter it runs beside
    that loop for real. A route the builder calls must not touch the main
    loop's state: see :class:`_PrebuildRequest` and the ``prebuild`` guard in
    ``api._sessions_list``.
    """

    def __init__(self, owner: SharedReads) -> None:
        super().__init__(name="shared-reads-builder", daemon=True)
        self.owner = owner
        self._stop = threading.Event()
        self.loop: Optional[asyncio.AbstractEventLoop] = None

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:  # pragma: no cover - exercised through the daemon/tests
        loop = asyncio.new_event_loop()
        self.loop = loop
        asyncio.set_event_loop(loop)
        try:
            while not self._stop.is_set():
                now = time.monotonic()
                states = [s for s in self.owner._builder_states.values() if s.target.specs]
                due = [s for s in states if s.next_at <= now]
                if not due:
                    upcoming = min((s.next_at for s in states), default=now + MIN_GAP)
                    self._stop.wait(min(MIN_GAP, max(0.05, upcoming - now)))
                    continue
                for state in due:
                    if self._stop.is_set():
                        break
                    self.owner._run_target(state, loop)
        finally:
            try:
                loop.close()
            except Exception:  # noqa: BLE001 - a closing loop is best effort
                pass


def _capture(response, generation: int, done_at: float, *, etag: bool = False) -> _Stored:
    body = getattr(response, "body", None)
    if body is None:
        body = b""
    elif not isinstance(body, (bytes, bytearray)):
        body = bytes(body)
    headers = tuple(
        (k, v) for k, v in getattr(response, "headers", {}).items()
        if k.lower() not in ("content-length", "etag")
    )
    if etag and getattr(response, "status", 200) == 200 and body:
        # The version is the answer's own bytes (claunch-4kysk): a rebuild of
        # an unchanged state hashes the same, a changed one does not, and
        # nothing has to count change points. Computed here, once per build.
        headers = headers + (("ETag", '"%s"' % hashlib.blake2b(body, digest_size=16).hexdigest()),)
    return _Stored(
        generation=generation, done_at=done_at,
        status=getattr(response, "status", 200), headers=headers, body=bytes(body),
        compress=bool(getattr(response, "compression", False)),
        extra=dict(response) if hasattr(response, "keys") else {},
    )


def _rebuild(stored: _Stored) -> web.Response:
    # A response object answers one request, so every reader gets its own,
    # made from the same bytes.
    resp = web.Response(body=stored.body, status=stored.status, headers=list(stored.headers))
    if stored.compress:
        resp.enable_compression()
    resp.update(stored.extra)
    return resp


def _with_provenance(resp: web.Response, provenance: str) -> web.Response:
    """Say how this reading was made, on the response handed to this reader.

    Set here, after the answer was taken from the store, and never inside
    :func:`_capture` -- a ``computed`` stored beside the bytes would be
    replayed as the provenance of every later reuse of that body
    (claunch-11lz6). A route that cuts a smaller body of its own from this one
    (``api.h_sessions_list``'s delta, its 304) builds a response of its own and
    sets no provenance on it: the header describes the body it arrived with.
    """
    resp.headers[PROVENANCE_HEADER] = provenance
    return resp


def shared(name: str):
    """Serve the wrapped route through the app's :class:`SharedReads`.

    ``name`` is the route's entry in :data:`INVALIDATES`. Without a
    ``shared_reads`` on the app, or with it off, the route runs as written.
    """

    def wrap(handler):
        @functools.wraps(handler)
        async def wrapped(request: web.Request):
            # A route called straight, with a request that has no app (the
            # profile route's own tests do this), runs as written too.
            app = getattr(request, "app", None)
            reads = app.get("shared_reads") if app is not None else None
            if reads is None or not reads.enabled:
                return await handler(request)
            return await reads.read(name, request, handler)

        wrapped.shared_read = name
        return wrapped

    return wrap


async def collection_version(reads, app, handler, name: str, path: str,
                             query: Sequence[Tuple[str, str]] = ()) -> Optional[str]:
    """The version a mutation reports for one collection (claunch-zfxol).

    ``changed.<collection>.version`` has to be the ``ETag`` the collection's
    own GET would answer with -- the same bytes, hashed once when that answer
    is built (:data:`ETAG_READS`). Any other value (a counter, a hash of the
    mutation's payload) would give a client a version its next
    ``If-None-Match`` poll could never match, so the 304 would never be
    served and the cache would quietly stop working.

    The answer the store already holds for ``key`` carries that ``ETag``, so
    reporting it costs no build. It may be the state from just before this
    write, and that is safe: the next poll either serves those same bytes
    (304, and the client keeps the rows it just applied) or rebuilds and
    sends the change in its body. A store holding nothing for the key -- a
    cold daemon, or a key the builder has not reached yet -- builds once
    through the normal read path, because there is nothing else to read the
    version from; that build is this caller's and is stored like any other.

    ``None`` when shared reads are off: such a daemon's GET answers carry no
    ``ETag`` at all (its 304 path is off too), so a mutation has no version
    to report and the caller leaves the key out.
    """
    if reads is None or not reads.enabled:
        return None
    key = (name, path, tuple(sorted(query)))
    etag = reads.stored_etag(key)
    if etag is not None:
        return etag
    request = _PrebuildRequest(app, path, query)
    response = await reads.read(name, request, handler)
    return response.headers.get("ETag")


def route_template(request: web.Request) -> Optional[str]:
    """The registered template of the route that served ``request``."""
    try:
        resource = request.match_info.route.resource
    except AttributeError:
        return None
    return getattr(resource, "canonical", None) if resource is not None else None


def build_middleware():
    """Tell the app's :class:`SharedReads` about every write it accepted."""

    @web.middleware
    async def shared_reads_middleware(request: web.Request, handler):
        response = await handler(request)
        reads = request.app.get("shared_reads")
        if reads is not None and request.method not in READ_METHODS:
            reads.wrote(request.method, route_template(request),
                        getattr(response, "status", 200))
        return response

    return shared_reads_middleware
