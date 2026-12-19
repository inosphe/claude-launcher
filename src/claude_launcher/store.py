"""The launcher's single source of truth: ``~/.claude-launcher/.claunch.yaml``, read live.

Every launcher-managed setting lives here in one YAML file the launcher reads at
each launch — each profile's ``env``/``parent``/``provider``, the default
``template`` env, and provider definitions plus the active selection. Profile
*existence* is still the directory on disk (Claude Code needs a real
``CLAUDE_CONFIG_DIR``); this file only holds the config attached to a profile.

Login tokens are deliberately **not** here: they are secrets, kept per-profile
and per-machine (see :mod:`credentials`).

Schema::

    version: 1
    template:
      env: {KEY: VALUE, ...}
    provider: <name>            # global default provider (optional)
    providers:
      <name>:
        service: <name>        # optional; authentication/usage service identity
        env: {KEY: VALUE, ...}
        harness: <name>        # optional; default harness for profiles on it
        allowed_harnesses: [claude, ...]  # optional; missing = unrestricted
    profiles:
      <name>:
        parent: <other>         # optional
        harness: <name>         # optional; inherited, else the provider's, else claude
        provider: <name>        # optional; Claude Code only
        allowed_harnesses: [claude, pi]  # optional; inherited by intersection
        env: {KEY: VALUE, ...}
    shared:                     # applied to every profile; see :mod:`plugins`
      marketplaces: [<source>, ...]
      plugins: [<plugin@marketplace>, ...]
      settings: {<settings.json key>: <value>, ...}
    briefing:                  # legacy FAQ source; imported by the daemon
      faq: [{id: <id>, question: <text>, answer: <optional reference>, enabled: true}, ...]
    llm:                        # the session briefing's summariser; see daemon/briefing.py
      preset: <preset name>     # the saved backend the call uses; empty = the fields below
      presets:                  # saved backends, switchable from the Settings card
        - id: <preset name>     # lowercase letters, digits, hyphens; up to 20
          profile: <profile name>  # this preset's backend, as the fields below describe
          model: <model id>
          endpoint: https://host/v1/chat/completions
          api_key: <key>
      profile: <profile name>   # the backend to call: its provider's endpoints.openai + key
      model: <model id>         # sent to that backend; empty = the profile's models.default
      endpoint: https://host/v1/chat/completions  # instead of a profile: typed in directly
      api_key: <key>            # with endpoint, the direct form; saving a profile removes both
      max_tokens: 4096          # bounds the whole completion, reasoning included
      params: {<extra chat/completions field>: <value>, ...}
    rag:                        # semantic search over the board and the fleet; see daemon/rag.py
      source: custom            # custom = base_url + api_key below; profile = the profile's backend
      profile: <profile name>   # with source: profile, its provider's endpoints.openai + key
      base_url: https://host/v1  # OpenAI-compatible base: /embeddings and /rerank hang off it
      api_key: <key>            # empty = the feature is off (or CLAUNCH_RAG_API_KEY)
      embedding_model: <model id>
      rerank_model: <model id>  # optional; empty = vector ranking only
      preset: <preset id>       # names one row of presets below; empty = the fields above
      presets:                  # saved connections, switchable without retyping
        - id: <preset id>       # lowercase letters, digits, hyphens
          source: custom        # this preset's connection, same shape as the block's
          base_url: https://host/v1
          api_key: <key>
          embedding_model: <model id>
          rerank_model: <model id>
          model_key: <identity>  # store identity; empty = derived from embedding_model.
                                 # share one key across presets that reach the same
                                 # real model via different providers or name aliases
      verify_tls: true          # false for a self-signed or mis-chained certificate
      dimensions: 0             # 0 = the model's own width; a smaller value truncates (Matryoshka)
      rate_limit: 120           # embedding requests per 5 minutes; 0 = unlimited
    tls_skip_verify_hosts:      # https host:port whose certificate and hostname are NOT
      - <host>:<port>           # verified (self-signed servers); empty by default. See :mod:`tls`
    workspaces:                 # machine-local; see :mod:`workspaces`
      <name>: <absolute path>
    projects:                   # the tier above meshes/sessions; see :mod:`projects`
      <name>:
        default_workspace: <workspace name>   # optional
        default_mesh: <mesh name> | null      # optional; absent = never set

The on-disk file is first created from a bootstrap *template* (``template.yaml``,
see :mod:`template`); after that this file is authoritative and is read live —
nothing else stores these settings, so there is no separate "export" step.
"""

from __future__ import annotations

import asyncio
import copy
import datetime
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
import uuid

import yaml
from urllib.parse import urlsplit

from . import atomic, config

log = logging.getLogger(__name__)

#: Schema version this build writes. 1: providers carry a Claude ``env``;
#: 2: providers carry the harness-neutral spec (see ``migrate_config``).
#: Version-1 documents are still read; a newer one is refused.
VERSION = 2

#: libyaml's parser when the wheel ships it — an order of magnitude faster than
#: the pure-Python scanner on this file — and the pure one otherwise. Both are
#: the *safe* loader: no tags, no object construction.
_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

#: The last document parsed, beside the exact text it was parsed from. See
#: :func:`load` — the text is compared, not the mtime, so no filesystem's
#: timestamp granularity can serve a stale document.
_parsed: Optional[Tuple[str, dict]] = None

#: How long :func:`load` may serve ``_parsed`` without re-opening the file, and
#: the path/timestamp of the read that is still within that window (``None``
#: forces a fresh read). Board ``claunch-snhl`` measured this process's own
#: repeated opens -- not one external holder -- as a driver of the Windows
#: os.replace conflict in :mod:`atomic`: a daemon request handler that walks
#: profile/harness lineage calls :func:`load` many times over a few
#: milliseconds to answer one poll, and each call reopened the file. 100ms is
#: well under the daemon's fastest poll interval (2s, see :func:`save`) and
#: short enough that a person watching a CLI command cannot perceive the
#: delay -- long enough to collapse a burst like that into one open.
_DISK_TTL = 0.1
_disk_read_at: Optional[float] = None
_disk_read_path: Optional[Path] = None

#: Guards the three cache globals above, and counts the saves this process
#: has landed. A :func:`load` notes the count before it touches the file and
#: writes its result into the cache only if no :func:`save` landed in between:
#: a read that began before a save may have seen the file before it, and
#: caching that read after the save would hand this process's next calls
#: (for ``_DISK_TTL``) a document without what it just wrote -- a test that
#: declared a harness and then created a session with it was refused
#: ``unknown harness`` that way (claunch-1p7gg). The file I/O stays outside
#: the lock; only the cache bookkeeping is inside it.
_cache_lock = threading.Lock()
_saves = 0

#: How many times ``_parsed`` was replaced, and the merged ``daemon`` block
#: cached beside the generation it was built from (claunch-03imh). The window
#: scheduler reads :func:`daemon_config` inside its per-entry loops and each
#: call used to deep-copy the whole 11 KB document through :func:`load`; after
#: the 2026-11-30 restart those copies were the most-sampled loop frame
#: (21.6% of stall samples). The generation rises only where ``_parsed``
#: itself is swapped -- a save, or a read that saw different text -- so a
#: cached merge can never outlive the document it was made from.
_daemon_generation = 0
_daemon_cached: Optional[Tuple[int, dict]] = None

#: The read that is still inside its ``_DISK_TTL`` window, as one tuple:
#: ``(read at, path, _parsed, _daemon_generation)``. A reader takes it with a
#: single global read and never touches ``_cache_lock`` on that path
#: (claunch-0ephi). The daemon is a free-threaded build with some twenty
#: worker threads calling :func:`load` in loops; when every one of those
#: calls took the lock (and copied the document while holding it) the event
#: loop thread queued behind them on each of its own reads -- 65% of the
#: loop's stall samples after the 2026-11-30 17:36 restart were the two
#: ``with _cache_lock`` lines of :func:`load` and :func:`daemon_config`.
#: Writers still replace it under the lock, together with the globals above.
_fresh: Optional[Tuple[float, Path, Optional[Tuple[str, dict]], int]] = None

#: The generation :func:`_current` reports for a document it could not cache
#: (a save landed while it was reading). No cached merge carries it.
_UNCACHED = -1


#: Leaf types a YAML document shares safely between copies: nothing can change
#: them in place.
_IMMUTABLE = (str, int, float, bool, type(None), bytes, datetime.date)


def _copy_doc(value):
    """A deep copy of a parsed YAML document, for what :func:`load` hands out.

    The document is dicts and lists over immutable scalars, which is what this
    walks; anything else the safe loader can produce (a ``!!set``, the tuples of
    an ``!!omap``) goes through ``copy.deepcopy`` as before. ``copy.deepcopy``
    on the whole document was a quarter of a millisecond per :func:`load` --
    its memo bookkeeping, not the copying -- and the daemon's session list calls
    :func:`load` several times per row, hundreds of rows per poll, in a worker
    holding the GIL while the event loop waits (claunch-2t37a). This is about
    four times cheaper and hands out the same thing.
    """
    kind = type(value)
    if kind is dict:
        return {key: _copy_doc(item) for key, item in value.items()}
    if kind is list:
        return [_copy_doc(item) for item in value]
    if isinstance(value, _IMMUTABLE):
        return value
    return copy.deepcopy(value)


class StoreError(Exception):
    """Raised for an unreadable or malformed config file."""


class TransientStoreError(StoreError):
    """:func:`save` could not land: a Windows sharing conflict outlasted the
    retry budget in :mod:`atomic` (``winerror`` 5 or 32 -- see its docstring).

    Not a broken config: the previous document on disk is untouched
    (``atomic.replace`` never got past the rename), and measurement on this
    machine (150+ concurrent sessions, board ``claunch-qd9q``) found the
    conflict is not one holder that lets go -- retrying inside the same
    process call did not clear it even after 20s/200 attempts. So this is
    the caller's cue to stop retrying *here* and let the next command try
    again, not to wait longer or treat the run as broken.
    """


#: The last :func:`path` answer and the inputs it was computed from
#: (claunch-ig7tu). ``config.sync_file()`` normalises the home and runs both
#: real-home guards on every call -- 17 us, and :func:`load` and
#: :func:`daemon_config` call it on every read, cache hit or not. Its inputs
#: are the two environment variables below, ``config.launcher_home`` and
#: ``config._DEFAULT_HOME``; a CLI process and the test suite change the
#: variables mid-process, so the answer is reused only while all four match.
#: A guard refusal raises before anything is stored, so it raises again.
_path_memo: Optional[Tuple[tuple, Path]] = None


def path() -> Path:
    """The config file backing the store (``~/.claude-launcher/.claunch.yaml`` by default)."""
    global _path_memo
    key = (
        os.environ.get(config.LAUNCHER_HOME_ENV),  # mcp-env: process-global launcher configuration, one value per process
        os.environ.get(config.TEST_REAL_HOMES_ENV),  # mcp-env: process-global launcher configuration, one value per process
        config.launcher_home,
        config._DEFAULT_HOME,
    )
    hit = _path_memo
    if hit is not None and hit[0] == key:
        return hit[1]
    p = config.sync_file()
    _path_memo = (key, p)
    return p


def load() -> dict:
    """Return the live config document (an empty default if the file is absent).

    Reads the file fresh on every call **outside** the ``_DISK_TTL`` window
    described above, so every command and every daemon poll still sees state
    at most 100ms old. Within that window a repeat call is served from
    ``_parsed`` without touching the filesystem at all -- one process's own
    burst of calls no longer reopens the file once per call. What a fresh
    read does not do twice is *parse* it: the text is compared with the last
    one parsed and the document is copied out of that parse when they match.
    The parse was the cost -- 27ms of pure-Python YAML for this file. The
    copy keeps callers free to mutate what they are handed (``update`` does).

    The copy is made outside any lock, and a read inside the window takes no
    lock at all (claunch-66o5n, then :data:`_fresh`). Held
    inside it, the copy serialized every reader on one lock: with 16 or more
    threads waiting, one 0.06 ms copy cost 7.8 ms at 32 threads and 15.5 ms at
    48 on this machine's free-threaded build, and ``/api/profiles`` -- which
    calls this 175 times per request -- went from 0.2 s to 2.6-6 s under that
    load. A parse result is only ever replaced whole (``_parsed`` is rebound
    by :func:`save` and :func:`_remember`), never changed in place, so reading
    it after the lock has been released is safe.

    A *missing* file is fine (a fresh install). A file that is present but
    unparseable raises :class:`StoreError` rather than being silently treated as
    empty — this is now the only state file, so a transient parse error must not
    let the next write clobber it.
    """
    doc, _generation = _current()
    return _copy_doc(doc) if doc is not None else {"version": VERSION}


def section(key: str):
    """A copy of one top-level block of the live document (``None`` if absent).

    For a reader that wants ``workspaces`` or ``harnesses`` and nothing else:
    :func:`load` copies the whole document to hand out one block of it, and
    the callers that do this sit inside per-session loops.
    """
    doc, _generation = _current()
    return _copy_doc(doc.get(key)) if doc is not None else None


def cached() -> Optional[dict]:
    """The document the cache already holds, without touching the file.

    **For a caller on the daemon's event loop** (claunch-67um8): :func:`load`
    opens and reads the settings file, and doing that on the loop stalls every
    request the daemon is serving. This hands out the last parse any thread
    made and never reads, so it may be older than :data:`_DISK_TTL` — the
    caller must be one that can live with a stale parse. The RAG queue's
    producers are, because everything they decide from it is a "queue this
    now" hint: a caller of :func:`cached` that needs the file's current bytes
    has to be off the loop, and on this daemon that is not yet everywhere
    (``RagService`` still calls :func:`load` from the loop at boot; that is
    claunch-k655s, not a property of this function).

    ``None`` means this answer is **unknown**, not "off": no thread has read
    the file in this process yet, or the parse on hand belongs to a different
    settings file. Callers fold ``None`` into their own "cannot tell" branch,
    so a caller that must not act on a guess keeps its ordinary path.

    The path check is :func:`_current`'s (``snap[1] == p``): without it a
    process whose launcher home changed would hand a loop-side caller the
    previous home's document. A test process changes home once per test, so
    the stale parse would outlive the home it was read from
    (claunch-tcbh5 review).
    """
    snap = _fresh
    if snap is None:
        return None
    hit = snap[2]
    if hit is None:
        return None
    if snap[1] != path():
        return None
    return _copy_doc(hit[1])


def _on_loop_thread() -> bool:
    """Whether the caller is the thread of the RUNNING asyncio event loop.

    ``asyncio.get_running_loop()`` is the public way to ask and it is what
    :func:`cached`'s callers key on; it raises rather than answering ``None``
    when there is no loop, so callers outside one get ``False`` and keep the
    ordinary reading path.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _current() -> Tuple[Optional[dict], int]:
    """The parsed document as the cache holds it, and its generation.

    The document is the cache's own object: **read it, never change it, and do
    not hand it out** -- :func:`load` and :func:`section` copy what they
    return. ``None`` stands for a missing file. The generation is
    ``_daemon_generation`` as of this document, or ``_UNCACHED`` when the read
    was not cached. Freshness is :func:`load`'s documented rule: served from
    memory inside ``_DISK_TTL`` of the last read, re-read from disk past it.
    """
    p = path()
    now = time.monotonic()
    snap = _fresh
    if (
        snap is not None
        and _disk_read_at is not None
        and snap[1] == p
        and now - snap[0] < _DISK_TTL
    ):
        hit = snap[2]
        return (hit[1] if hit is not None else None), snap[3]
    with _cache_lock:
        saves = _saves
        hit = _parsed
    if not p.is_file():
        return None, _remember(saves, None, now, p)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise StoreError(f"cannot read config file {p}: {exc}") from exc
    if hit is not None and hit[0] == text:
        return hit[1], _remember(saves, hit, now, p)
    data = parse_text(text, p)
    return data, _remember(saves, (text, data), now, p)


def _remember(saves: int, parsed: Optional[Tuple[str, dict]], at: float, p: Path) -> int:
    """Cache what a read found, unless a :func:`save` landed since it began.

    ``saves`` is ``_saves`` as that read found it. A save in between has already
    cached the document it wrote, which is at least as new as anything this read
    can have seen, so the read is returned to its caller and not cached.
    Returns the generation ``parsed`` is cached under, ``_UNCACHED`` if it was
    not cached.
    """
    global _parsed, _disk_read_at, _disk_read_path, _daemon_generation, _fresh
    with _cache_lock:
        if _saves != saves:
            return _UNCACHED
        # Only a real swap invalidates the merged daemon block: a fresh read
        # of unchanged text hands back the same ``_parsed`` it found.
        if parsed is not _parsed:
            _daemon_generation += 1
        _parsed = parsed
        _disk_read_at = at
        _disk_read_path = p
        _fresh = (at, p, parsed, _daemon_generation)
        return _daemon_generation


def parse_text(text: str, p: Path) -> dict:
    """Parse config file text with the checks :func:`load` applies.

    ``p`` names the file in the error messages only. Split out so a caller
    holding a candidate document (``/api/config/doc``, see :mod:`config_doc`)
    can refuse it with the same rules before it is written.
    """
    try:
        data = yaml.load(text, Loader=_LOADER)
    except yaml.YAMLError as exc:
        raise StoreError(f"cannot read config file {p}: {exc}") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise StoreError(f"config file {p} must be a mapping at the top level")
    try:
        found = int(data.get("version") or VERSION)
    except (TypeError, ValueError):
        found = VERSION
    if found > VERSION:
        raise StoreError(
            f"config file {p} is schema version {found}; this claunch reads "
            f"up to {VERSION} -- upgrade claunch"
        )
    data.setdefault("version", VERSION)
    return data


def dump_text(doc: dict) -> str:
    """The text :func:`save` writes for ``doc``."""
    return yaml.safe_dump(
        doc, sort_keys=True, allow_unicode=True, default_flow_style=False
    )


def save(doc: dict) -> None:
    """Persist ``doc`` as the config file (stable key order, like the old export).

    Written to a temporary file beside it and renamed into place, because this
    file has concurrent readers. :func:`load` reads it fresh on every call
    (subject to its own ``_DISK_TTL`` window) and the daemon calls it on
    **every** ``/api/sessions`` poll (two seconds, per open browser tab, to
    answer whether the briefing summariser is configured -- see
    ``daemon.api.h_sessions_list``). The plain ``write_text`` this replaced
    truncated the file before writing it, so a reader landing inside that
    window saw an empty or half-written document. Empty is the dangerous
    one: it parses cleanly and simply has no ``llm`` block, so a configuration
    that was never wrong reported itself absent for that poll and the web UI's
    briefing controls went inert until the next one.

    On success this also seeds :func:`load`'s cache with exactly the document
    just written, so this same process's next call reads it back without
    reopening the file *and* without waiting out the TTL window -- a caller
    that just wrote a value must never read its own stale cache. A failed
    write (below) leaves the cache untouched, since nothing changed on disk.

    ``os.replace`` is atomic on POSIX and on Windows, so a reader sees either
    the whole old document or the whole new one -- never a state between them.
    The temporary carries this process's pid so two writers cannot land on the
    same scratch name, and it is cleaned up if the rename never happens.

    A Windows sharing conflict that outlasts :mod:`atomic`'s retry budget
    raises :class:`TransientStoreError` (a :class:`StoreError`, chained to
    the original ``OSError``) rather than letting that ``OSError`` escape --
    ``cli.main`` already knows to report any ``StoreError`` as ``error: ...``
    and exit 1 instead of an unhandled traceback, and this one is worded so
    the caller reads it as "run the command again", not "something is
    broken". Every other failure (a read-only file, a wrong ACL) is still
    raised as the bare ``OSError`` it always was.
    """
    global _parsed, _disk_read_at, _disk_read_path, _saves, _daemon_generation, _fresh
    doc.setdefault("version", VERSION)
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    text = dump_text(doc)
    with atomic.scratch(p) as tmp:
        tmp.write_text(text, encoding="utf-8")
        try:
            atomic.replace(tmp, p)
        except OSError as exc:
            if getattr(exc, "winerror", None) not in atomic.TRANSIENT:
                raise
            raise TransientStoreError(
                f"config file {p} is temporarily locked by another process "
                f"and could not be updated ({exc}); this is not a broken "
                "config -- run the command again"
            ) from exc
    parsed = (text, _copy_doc(doc))
    with _cache_lock:
        _saves += 1
        _parsed = parsed
        _daemon_generation += 1
        _disk_read_at = time.monotonic()
        _disk_read_path = p
        _fresh = (_disk_read_at, p, parsed, _daemon_generation)


def update(mutator: Callable[[dict], None]) -> dict:
    """Load, apply ``mutator(doc)`` in place, then save. Returns the saved doc."""
    doc = load()
    mutator(doc)
    save(doc)
    return doc


# --------------------------------------------------------------------------- #
# profiles section
# --------------------------------------------------------------------------- #
def profiles(doc: Optional[dict] = None) -> Dict[str, dict]:
    """The ``profiles`` mapping (read-only view; ``{}`` if absent)."""
    doc = load() if doc is None else doc
    section = doc.get("profiles")
    if not isinstance(section, dict):
        return {}
    return {str(k): v for k, v in section.items() if isinstance(v, dict)}


def profile_entry(name: str, doc: Optional[dict] = None) -> dict:
    """A single profile's config entry (``{}`` if it has none)."""
    return profiles(doc).get(name, {})


def _writable_entry(doc: dict, name: str) -> dict:
    section = doc.get("profiles")
    if not isinstance(section, dict):
        section = {}
        doc["profiles"] = section
    entry = section.get(name)
    if not isinstance(entry, dict):
        entry = {}
        section[name] = entry
    return entry


def set_profile_field(name: str, key: str, value) -> None:
    """Set (or, when ``value`` is ``None``/empty, clear) one field on a profile."""

    def _mutate(doc: dict) -> None:
        entry = _writable_entry(doc, name)
        if value in (None, "", {}):
            entry.pop(key, None)
        else:
            entry[key] = value

    update(_mutate)


def ensure_profile(name: str) -> None:
    """Register ``name`` in the store (empty entry) so it is a known profile.

    Existence is still the directory on disk, but the store's ``profiles`` map is
    the authoritative *list* of profiles the launcher manages — so a profile with
    no config yet still gets an entry (and is never mistaken for an orphan dir).
    """

    def _mutate(doc: dict) -> None:
        section = doc.get("profiles")
        if not isinstance(section, dict):
            section = {}
            doc["profiles"] = section
        section.setdefault(name, {})

    update(_mutate)


def remove_profile(name: str) -> None:
    """Drop a profile's config entry entirely (used by ``remove``)."""

    def _mutate(doc: dict) -> None:
        section = doc.get("profiles")
        if isinstance(section, dict):
            section.pop(name, None)

    update(_mutate)


# --------------------------------------------------------------------------- #
# daemon / harnesses sections
# --------------------------------------------------------------------------- #
#: Defaults for the ``daemon`` config block. ``host`` stays loopback unless the
#: user opts into LAN exposure; auth is mandatory either way.
DAEMON_DEFAULTS = {
    "host": "127.0.0.1",
    "port": 8378,
    "idle_threshold": 2.0,
    "scrollback_lines": 5000,
    # Active terminal viewers get normal process priority and unpaced screen
    # rendering. Sessions without a focused viewer use below-normal Windows
    # process priority and render one screen slice per this interval.
    # These settings are read when the daemon starts.
    "focused_session_scheduling": True,
    "background_render_delay": 0.05,
    # Ceiling on the *sum* of rendering done for sessions nobody is attached
    # to, in KiB per second (a token bucket shared by all of them). Attached
    # sessions are not subject to it. pyte manages ~660 KiB/s on this class
    # of machine; thirty unattended pi sessions asked for more than that.
    # 0 switches background rendering off: output of unattended sessions is
    # parked as a bounded tail and rendered when a viewer attaches. (Before
    # 2026-11-26 a 0 was clamped to 1 B/s, i.e. "almost stopped".)
    # background_render_delay and this one apply live when saved from the
    # Settings page (PUT /api/background-render-setting); a hand-edited
    # config is read at daemon start.
    "background_render_budget_kib": 256,
    "restore": True,
    # A cflow responder lookup's roster cache (cflow/responders.py,
    # claunch-9ou8p) is NOT here: it is ``responders.ROSTER_CACHE_TTL``, a
    # module constant. Nothing a person can see changes with that number, so a
    # Settings card could not explain it, and this repo's rule is that a
    # setting missing from Settings does not exist (parent decision, 2026-11-30).
    # Seconds of event-loop lateness at or above which the daemon writes a
    # "event loop stalled" line to daemon.log (daemon/loop_lag.py,
    # claunch-9gm02). 0 turns it off. Read when the daemon starts.
    "loop_lag_log_s": 1.0,
    # While such a stall lasts, read the loop thread's stack from a side
    # thread and write the most frequent stacks to daemon.log when it ends
    # ("event loop stall stacks", daemon/loop_lag.py StallSampler,
    # claunch-1o4bz). Off with loop_lag_log_s 0. Read when the daemon starts.
    "loop_lag_sample": True,
    # Seconds above which an HTTP request gets one "slow request" line in
    # daemon.log: method, path with query key names only, status, start time,
    # duration and its loop/worker split (daemon/slow_requests.py,
    # claunch-lrt95.4). Repeats of one route fold into a summary line per
    # minute. 0 turns it off. Applied live by the Settings card.
    "slow_request_log_s": 1.0,
    # Whether each periodic pass's cost is recorded (daemon/periodic_stats.py,
    # claunch-egz42): an entry and an exit timestamp per pass, summarized over
    # ten minutes at GET /api/periodic-tasks. On by default; the Settings card
    # and PUT /api/periodic-tasks-setting turn it off live, without a restart.
    "periodic_stats": True,
    # Whether the daemon logs which of its structures hold the heap
    # (daemon/heap_census.py, claunch-lrt95.5): one 'heap census:' line every
    # ten minutes from a thread of its own. On by default; the Settings card
    # and PUT /api/heap-census-setting turn it off live, without a restart.
    "heap_census": True,
    # Seconds between the machine samples behind the rail header's CPU / MEM
    # / IO badge and the System performance page; each sample is also a line
    # of <daemon dir>/logs/sysperf.log, rotated at 2 MB x 5 (daemon/sysperf.py,
    # claunch-zuk0b). 0 turns the collector off. Read when the daemon starts.
    "sysperf_interval_s": 5.0,
    # Seconds between the daemon's one in-memory reading of the profile
    # registry and its borrow verdicts (daemon/profile_facts.py,
    # claunch-89eom). The session detail panel polls a session every two
    # seconds and the borrow picker reads once per panel; both used to read
    # ~/.claude-launcher/.claunch.yaml and re-validate every lender per request. 0 keeps the
    # first answer and rebuilds only when a config write invalidates it.
    # Read when the daemon starts.
    "profile_facts_s": 5.0,

    # Board backup (claunch-v9bpb): a shared-server board is pushed to its own
    # git repo's refs/dolt/data, one way, backup only. `quiet_s` is how long
    # the board must be untouched after its LAST write before the push;
    # `daily_s` is the safety-net push for a board that saw no writes.
    #
    # **OFF by default, and that is a deployment fact rather than caution.**
    # claunch is an editable install: merging to master and restarting the
    # daemon IS the deploy (measured once already -- an editable-install merge
    # took every `claunch beads` command down at once). A backup that starts
    # pushing on a machine whose boards have no registered remote yet would
    # act on boards nobody chose to back up. The person turns this on and
    # registers the remotes; until then every sweep finds nothing to do.
    "backup_enabled": False,
    "backup_quiet_s": 600.0,
    "backup_daily_s": 86400.0,
    "backup_interval_s": 30.0,
    # Killed sessions archived by the daemon on its own (daemon/auto_archive.py,
    # claunch-wz6a5): every auto_archive_interval_s seconds, archive at most
    # auto_archive_batch records that are killed (not paused/held/failed)
    # and ended at least auto_archive_killed_days days ago, oldest first, so
    # an old backlog drains a batch per tick. Days or batch 0 turns it off.
    # Read LIVE on every tick, no restart needed.
    # Every profile's subscription usage read by the daemon once per fifteen
    # minutes, each (profile, provider) on its own timer, each read one line
    # of <daemon dir>/usage-history/<key>.jsonl kept forever
    # (daemon/usage_clock.py, claunch-f5w4x.3). false stops the reads; a
    # page's Refresh still reads. Read LIVE on every tick.
    "usage_refresh": True,
    "auto_archive_killed_days": 7.0,
    "auto_archive_interval_s": 600.0,
    "auto_archive_batch": 20,
    # pytest basetemps the daemon reclaims while sessions are still running
    # (daemon/basetemp_reaper.py, claunch-ssroc). A live session's sweep
    # generations other than its newest go once their directory was last
    # written this many hours ago; a directory whose name belongs to no
    # session of this instance goes after this many days. Both are read LIVE
    # on every pass; 0 turns that branch off.
    "basetemp_sweep_hours": 6.0,
    "basetemp_orphan_days": 7.0,
    # Bytes one file uploaded from the web UI may weigh (daemon/uploads.py,
    # claunch-5gpcf): a create form's or a thread message's attachment, or a
    # file sent from the session line. Streamed to disk, so this bounds disk
    # use, not memory. Read on every upload.
    "upload_max_bytes": 2 * 1024 ** 3,
    # Run session PTYs in a separate PTY host process (claunch-xnnct, stage
    # 1: POSIX only; a daemon exit still ends its sessions). Read at start.
    "pty_host": False,
    # How long the await_daemon_restart MCP tool waits for a restart when its
    # call names no timeout, in seconds (daemon/restart_wait.py,
    # claunch-2ybw3.4). 30 to 86400; anything else reads as 1800. Read on
    # every call.
    "restart_wait_timeout": 1800.0,
    # How long an agent-requested daemon restart may wait on the web UI's
    # approval before it counts as approved and goes out (see
    # daemon/restart_gate.py). Seconds. Read when the daemon constructs its
    # gate, i.e. at daemon start, like 'shell' below.
    "restart_approval_timeout": 300.0,
    # How far ahead a restart hold (``claunch daemon restart-hold --until``,
    # daemon/restart_hold.py, claunch-uvm1o) may reach, in minutes: from now,
    # and from the first hold of a series that holds keep extending. Read on
    # every hold and every judgement; 1 to 1440, anything else reads as 120.
    "restart_hold_max": 120.0,
    # How long a leader's request to move a child session's cflow run waits
    # on the web UI's approval before it counts as approved and the move is
    # applied (see daemon/goto_gate.py). Seconds; same start-time wiring as
    # the restart gate's timeout above.
    "goto_approval_timeout": 300.0,
    # How long a Workspaces sync agent's merge pause lasts before it filed an
    # approval card, counted from the run's last report and renewed by each
    # one (daemon/reposync_pause.py, claunch-z6da6). Seconds. After the card
    # the pause lasts until the card's deadline plus 10 minutes instead. The
    # 1800 is an assumption to be replaced by measured checks times. Read LIVE
    # on every admit check.
    "reposync_pause_precard_s": 1800.0,
    # Seconds a finished answer of a route every dashboard polls (the session
    # list, the board queues) is served again to the next reader, instead of
    # each open tab running it anew -- daemon/shared_reads.py, claunch-jkvpv.
    # A write the daemon accepts that changes the answer drops it at once;
    # this bounds only changes made outside the daemon. 0 turns it off.
    # Read when the daemon starts.
    "shared_read_max_age": 4.0,
    # The cflow reminder clock's machine defaults: whether runs get their
    # current step's instructions re-typed into the driving session, and
    # after how many seconds without progress. Per-run overrides live in run
    # state (engine.set_reminder). Read LIVE by the daemon on every clock
    # tick — unlike the keys above, editing these needs no restart.
    "cflow_reminder": True,
    "cflow_reminder_interval": 600.0,
    # Session-level role recovery is scheduled independently from cflow.  A
    # role-bearing session with no run still receives a short stance-id check,
    # while a cflow reminder that arrives first satisfies the same debt in the
    # combined Session reminder.
    "role_reminder": True,
    "role_reminder_interval": 600.0,
    # The prompt pack source: a session's packs named by text id only, and a
    # notice when the copy a pack follows changes or disappears
    # (session_reminder.scan_packs). The record refresh runs even when off.
    "prompt_pack_reminder": True,
    "prompt_pack_reminder_interval": 600.0,
    # The session reminder's reduced body (daemon/reminder_cadence.py,
    # claunch-2ybw3.2): restate only the sections that changed since the
    # last reminder, and every ``full_every``-th one, the first after a
    # compaction and one for a session no compaction signal watches in
    # full. Off keeps the full body every time. Its interval backoff lives
    # in ``notice_delivery`` (claunch-2ybw3.1). Read LIVE.
    "session_reminder_reduce": False,
    "session_reminder_full_every": 8,
    # The ``flow_*`` replies of a cflow v2 run (cflow2/reply_delta.py,
    # claunch-2ybw3.8): send only what changed since the reply before it --
    # a result/data key, a task instance, a collection item the driver
    # already got is named, not repeated. The first reply of a run in an
    # MCP process, the first after a compaction verdict (``compaction``
    # below, consumer ``flow:<run>``), one for a session no signal watches,
    # an explicit ``full``, and every ``flow_reply_full_every``-th one go
    # out whole. Off keeps every reply whole (brief). Read LIVE.
    "flow_reply_reduce": False,
    "flow_reply_full_every": 8,
    # The cflow v2 MCP reply schema (claunch-kj99i.1, cflow2/reply_schema.py):
    # "v2" (default) is the existing next+brief reply; "v3" wraps the reply in
    # the versioned envelope with the per-tool section registry, summary
    # default, sections=[...] lookup and as_of/changed_since_reference. Read
    # LIVE on every flow_* call; the default switch is a separate decision.
    "flow_reply_schema": "v2",
    # The thread MCP tools (threads_mcp.policy, claunch-2ybw3.16): how many
    # read messages a default thread_read shows before the first unread one,
    # a guest's first read (newest N) and later reads (at most N unread),
    # thread_list's excerpt length, and whether an answer is brief when the
    # call does not pass ``full``. Read LIVE on every tool call.
    "thread_read_context": 5,
    "thread_guest_tail": 10,
    "thread_guest_unread": 50,
    "thread_list_excerpt": 160,
    "thread_reply_brief": True,
    # Rows ``claunch sessions`` asks for when ``--limit`` is not given
    # (cli_sessions, claunch-pxir7.2; key claunch-2ybw3.16). 0 = no limit.
    # Read on every call.
    "sessions_default_limit": 50,
    # The session-wide compaction estimate (daemon/compaction_state.py):
    # which signals count -- the SessionStart hook (``compact``/``clear``),
    # the harness's pty notice, a context-size drop of ``ctx_drop`` or more
    # read at most every ``ctx_cooltime`` seconds. A file's ``compaction``
    # block replaces this one whole; missing keys fall back to these values.
    # The size is read only while a reminder rule above is on or
    # ``measure`` is set; ``measure`` alone reads it for the detection-rate
    # record (``/api/compaction``) and changes no reminder.
    "compaction": {
        "hook": True,
        "pty": True,
        "ctxsize": True,
        "ctx_drop": 0.3,
        "ctx_cooltime": 300.0,
        "measure": False,
    },
    "score_goal_default": False,
    # The run event clock's machine switch: whether an overseer session (the
    # driver's spawn parent, else its mesh leader) is told when a run it
    # oversees hits a human gate, finishes a recurring round, or loses its
    # driver to a crash (told once, at the exit, to the live parent only).
    # Read LIVE like the reminder keys.
    "cflow_events": True,
    # Gate-closed lines for every child (claunch-xznwr): the cflow watch board
    # keeps a close-only subscription row from each parent to each live or
    # held child, in the parent's loops.json, so a child's gate that closes --
    # answered, picked, or cancelled by a timeout -- is told to the parent once
    # and survives a daemon restart. Off: only explicit subscribe rows remain.
    # Read LIVE on every watch tick.
    "cflow_child_gate_close": True,
    # Kill-on-end: when the same clock sees a finished ONE-SHOT run (status
    # done, no recur, no pending next start), the daemon records a final
    # "session ended" block into the driving session's own transcript (durably
    # append+flush — the WAL) and then, after an idle wait of at most
    # cflow_kill_on_end_grace seconds, terminates the session and returns its
    # slot. Recurring workflows are never touched; a session whose record
    # carries keep_alive is recorded but left running; a record that could not
    # be made durable means no kill. Read LIVE like the keys above.
    "cflow_kill_on_end": True,
    "cflow_kill_on_end_grace": 120.0,
    # The stall ping clock: whether a session that has STOPPED at a step that
    # is its own to move — no gate, no selection, no delegated answer holding
    # it — is pinged after this many seconds, and with what text. The reminder
    # above deliberately never lands here (it types only into a *working*
    # session), so this is the one clock that opens a fresh turn in a session
    # that has gone quiet. OFF by default for exactly that reason: a run may
    # be idle at an actionable step because its workflow parks there waiting
    # for a human to hand it a goal, and pinging a fleet of those burns tokens
    # to tell agents something they already know. Read LIVE like the keys
    # above — a config edit or the web UI's PUT applies within one tick.
    "cflow_ping": False,
    "cflow_ping_interval": 900.0,
    # English like every other block the daemon types into a session; the
    # point of the setting is that an operator replaces it with their own.
    "cflow_ping_message": (
        "This run has not moved in a long time and nothing is holding it. "
        "Pick it back up, or say what you are waiting for."
    ),
    # The symbol the dashboard's per-model cost estimates are written in.
    # The table itself (daemon.model_prices) has no default and is edited on
    # the Settings page; this key exists so the symbol answers to
    # ``claunch daemon config model_price_currency`` like the other live
    # machine settings.
    "model_price_currency": "$",
    # Whether the OpenGateway reading estimates cost from the price table
    # (usage.py ``_opengateway_cost``, claunch-smlcx.4.1). That gateway has
    # no usage API a data-plane key can read, so the only cost figure this
    # machine can produce is "tokens it forwarded x daemon.model_prices" --
    # an estimate, given on the reading's own line and marked as one. Off
    # (false) puts the line back to the bare token counts. Read on every
    # reading, no restart needed.
    "opengateway_price_fallback": True,
    # Turn-end QA nudges (daemon/qa_nudge.py, claunch-165w6): when a session
    # goes busy -> idle and its last reply asked the user something in plain
    # text instead of through qa_ask, Jev (daemon/jev.py) classifies the
    # follow-up and the daemon types a nudge to use the QA pane. OFF by
    # default: switched on, the turn's final assistant text (at most
    # qa_nudge_max_chars characters) is sent to the Jev endpoint. An answer
    # under qa_nudge_min_confidence counts as "none"; after a nudge the
    # session is not nudged again until a person types into it and
    # qa_nudge_cooldown seconds have passed. The key is never a config value:
    # it is the 0600 file the settings page writes (<daemon dir>/jev.key) or
    # the environment variable jev_api_key_env names. Read LIVE every tick.
    # Automatic nudges from a session's shell (daemon/shell_nudge.py,
    # claunch-2v5cp): input typed into, or output from, the session's cli
    # pane shell types a [claunch nudge] block into that session's terminal.
    # At most one per shell_activity_nudge_cooldown seconds; events inside
    # the cooldown are held and sent as one nudge when it ends. Output before
    # a shell's first input (its prompt) does not count. Read live.
    "shell_activity_nudge": True,
    "shell_activity_nudge_cooldown": 15.0,
    "qa_nudge": False,
    # Thread reporting mode's nudge (daemon/thread_report_nudge.py,
    # claunch-4bm7l): a session with the thread-reporting prompt pack whose
    # ended turn left a report of at least ..._min_chars characters only in
    # the terminal (no thread_reply/thread_open/thread_work_report in the
    # turn) gets one nudge, at most one per ..._interval seconds. Read live.
    "thread_report_nudge": True,
    "thread_report_nudge_min_chars": 400,
    "thread_report_nudge_interval": 600.0,
    "qa_nudge_min_confidence": 0.6,
    "qa_nudge_cooldown": 300.0,
    "qa_nudge_max_chars": 8000,
    "jev_model": "jev-latest",
    # A feature may pin its own model (daemon/jev.model_for): an empty value
    # falls back to jev_model. Mega threads pin jev-latest explicitly so a
    # future global move does not drag routing along unmeasured
    # (claunch-v5nhp).
    "jev_model_qa_nudge": "",
    "jev_model_megathread": "jev-latest",
    "jev_base_url": "https://api.typesafe.ai",
    "jev_api_key_env": "TYPESAFE_API_KEY",
    # Mega threads (daemon/megathread_route.py, claunch-v5nhp): one Jev call
    # per member per user message. The budget is a rolling spend ceiling in
    # input tokens over the last 24 hours -- 10M tokens is about $0.42 at
    # $0.042/MTok, roughly 330 routings among ten members a day, so normal
    # use never reaches it and a runaway loop does. A routing whose projected
    # cost would cross it is refused before any call is made.
    # megathread_max_chars caps each member's state prompt.
    # megathread_threshold_ratio: how many times likelier "mine" than
    # "not_mine" must be for a member to take the message alone (9 = 90/10).
    # The router compares ln(p_mine) - ln(p_not_mine) against ln(ratio).
    "megathread_threshold_ratio": 9.0,
    "megathread_jev_budget_tokens": 10_000_000,
    # The create form's topic preview (daemon/megathread_route.draft) spends
    # Jev on its own ceiling: it is a convenience the user may run and abandon
    # repeatedly, and charging that to the routing budget would let a few
    # previews stop real messages from reaching anyone. Measured over the same
    # rolling 24h window, over the `draft` rows of the same ledger.
    "megathread_draft_budget_tokens": 2_000_000,
    "megathread_max_chars": 12_000,
    "megathread_concurrency": 8,
    # The measurement window (daemon/window.py): how many test runs of each
    # class may hold the window at once. "sweep" (a full suite) is exclusive
    # against everything regardless of this number; "targeted" (a
    # nodeid-selected run) has no count cap: the worker budget below and
    # window_targeted_per_session bound it (claunch-xavjh.5, user-direct
    # 2026-11-22). Interim values set by the
    # operator 2026-08-29 (board claunch-8y5j); the measured revision belongs
    # to claunch-bl0e. Deliberately not CPU-derived — this suite's cost axes
    # are process spawn and PTY/daemon waits, not cores (claunch-95fa, s159:
    # 32 cores at 15% under 22 pytest processes). Read LIVE on every acquire.
    # A targeted cap (5, then 3 from 2026-09-28, claunch-8kald) stood here
    # until claunch-xavjh.5 removed it: with lanes and the worker budget it
    # only queued runs the budget had room for. ``window_targeted_cap`` is
    # the knob that bounds them by count again (claunch-eec8a); 0 -- the
    # default -- keeps the post-xavjh.5 behaviour.
    "window_sweep_cap": 1,
    "window_targeted_cap": 0,
    # The heavy lane (claunch-hco3e, user decision d-heavy): how many heavy
    # non-pytest runs (UBT, gen_dts, headless, PIE, GTest -- ``claunch window
    # run --class heavy -- <command>``) may hold at once. A heavy grant spends
    # no pytest worker budget and neither blocks nor waits on sweep/targeted.
    "window_heavy_cap": 1,
    # A running session with no progress signal (no output, no window job,
    # no declared wait) for this many seconds reads ``stalled`` in its
    # state summary (daemon/session_state.py) and its parent is told once.
    # A warning only -- nothing is stopped (claunch-hco3e, d-threshold: 15 min).
    "session_stall_after": 900,
    # What one grant may spend, and what the machine may spend in total
    # (claunch-8kald). A grant's xdist width is the smallest of its class
    # ceiling, the requester's own ask and what is left of the budget; the
    # budget counts granted workers across every holder, so eight targeted
    # runs cannot each take four. ``window_targeted_per_session`` keeps one
    # session to one targeted run at a time (subagents share the session).
    # 0 disables the budget / the per-session limit.
    "window_sweep_width": 8,
    "window_targeted_width": 4,
    "window_worker_budget": 12,
    "window_targeted_per_session": 1,
    # One window per machine (claunch-afmzw): every daemon instance under the
    # same base home shares <base home>/daemon/window.json under a file lock,
    # so a named instance's runs spend the same budget. "instance" keeps a
    # window per instance (the behaviour before). Read at daemon start.
    "window_scope": "machine",
    # window_adaptive / window_adaptive_floor (AIMD on the budget,
    # claunch-afmzw) were removed by claunch-xavjh.6: the budget is the
    # configured one.
    # Worker lanes (claunch-xavjh): lane A (targeted only) and lane B (sweep
    # only) of the worker budget; the rest is lane C for either. A sweep runs
    # beside at most lane A's targeted load and starts at
    # window_sweep_min_width once that many are free in B+C. Both lanes 0
    # restore the exclusive sweep. A request waiting window_aging_seconds
    # ranks one priority higher (0 = off).
    "window_lane_targeted": 4,
    "window_lane_sweep": 4,
    "window_sweep_min_width": 4,
    "window_aging_seconds": 600,
    # The longest one acquire may queue (daemon/window.py MAX_WAIT): a longer
    # client wait is cut to this. 1800 until claunch-wz0zd, when the first
    # waiter expired behind 36-48 min holders; values <= 0 read as 5400.
    "window_max_wait": 5400.0,
    # Test load outside the window (2026-11-17, daemon/window_unwindowed.py):
    # every window_unwindowed_scan seconds (0 = off) a thread walks /proc for
    # this uid's test runners whose environment has CLAUNCH_SESSION and no
    # window grant. With window_charge_unwindowed each such session costs the
    # worker budget min(its workers, window_targeted_width) while it runs.
    "window_unwindowed_scan": 30,
    "window_charge_unwindowed": True,
    # Remote borrowing (claunch-ohsyx, daemon/window_borrow.py): a person on
    # another machine's Window page may run a test waiting in this window.
    # window_borrow off refuses both lending and borrowing. The borrower
    # beats every window_borrow_heartbeat seconds; a borrow without a beat
    # for window_borrow_timeout seconds is revoked and waits here again.
    "window_borrow": True,
    "window_borrow_heartbeat": 15,
    "window_borrow_timeout": 60,
    # The test worker pool (claunch-i5bqz.1, daemon/worker_pool.py,
    # docs/test-worker-pool.md). pool_enabled off answers every /pool/*
    # request 503 pool_disabled. A worker beats every pool_heartbeat seconds
    # (also the reaper's pass); a lease with neither a beat nor a progress
    # report for pool_lease_timeout seconds is reclaimed and its job queued
    # again; a worker without a beat for pool_worker_timeout seconds shows
    # offline.
    "pool_enabled": True,
    "pool_heartbeat": 15,
    "pool_lease_timeout": 60,
    # How long one lease may run in all, from its start (claunch-i5bqz.48).
    # Different from pool_lease_timeout: that one reclaims a lease whose worker
    # is silent; this one ends a lease whose worker is alive and keeps beating.
    # The daemon puts it in the job (``lease_limit``); the worker kills the
    # lease's processes past it, reports ``timeout`` and gives its budget back.
    "pool_lease_limit": 10800,
    "pool_worker_timeout": 60,
    # A lease whose worker still beats but reports no phase and no output for
    # this long is reclaimed and its job goes back on the queue
    # (claunch-i5bqz.23): pool_stall_timeout_testing while the worker is in its
    # testing phase (a sweep's length; the longest local sweep of a week was
    # 1698 s at p99), pool_stall_timeout in every other phase.
    "pool_stall_timeout": 1800,
    "pool_stall_timeout_testing": 7200,
    # The checkout phase's own stall limit (claunch-efwmg): the value it had
    # under pool_stall_timeout until the leases' checkout_seconds give a
    # measured one. pool_checkout_repeat: slots one lease may see fail with
    # the same error before the worker gives it back checkout-failed; the
    # request then runs here and that worker takes no request of the same
    # workspace and commit for pool_checkout_fail_cooldown seconds.
    "pool_stall_timeout_checkout": 1800,
    "pool_checkout_repeat": 2,
    "pool_checkout_fail_cooldown": 3600,
    # The pool's scheduler (claunch-i5bqz.4, daemon/pool_scheduler.py,
    # docs/test-worker-pool.md section 10). pool_schedule off lends nothing
    # to the pool. A request goes to the first slot of pool_dispatch_order
    # (local and worker ids; empty = local, then the workers in registration
    # order) with room for it, without waiting (claunch-i5bqz.24). A job no
    # worker takes within pool_claim_timeout seconds goes back to its place;
    # after pool_max_attempts give-backs the request runs here. Only when a
    # worker is to run a request, its measuring commit (HEAD of a clean tree,
    # else a snapshot the client made, claunch-i5bqz.19) is pushed to
    # its remote (pool_remotes) under refs/claunch/pool/<job id> within pool_push_timeout
    # seconds, and the ref is deleted when the job ends; a ref nothing accounts
    # for is deleted after pool_ref_grace seconds, checked every pool_ref_sweep
    # seconds. A snapshot with untracked files goes to a worker only while
    # pool_snapshot_untracked is on. pool_push_protected names the branches a
    # baseline may be measured on when the remote has no HEAD.
    # pool_require_platform ({os?, wsl?, python?}, empty = any) narrows the
    # workers a job may go to.
    "pool_schedule": True,
    "pool_dispatch_order": [],
    "pool_max_attempts": 2,
    # Seconds a baseline waits after an attempt that ended without a result
    # before it is offered again (claunch-i5bqz.23).
    "pool_baseline_retry_interval": 300,
    "pool_claim_timeout": 120,
    # The remote each workspace's measuring commits go to (claunch-r1u0c):
    # {<workspace name>: <remote name>, "*": <the rest>}; a workspace with no
    # entry and no "*" pushes to 'origin'. The key is the name 'claunch
    # workspace list' shows -- the one a worker's log names in "targeted job
    # <id> of <workspace>" -- and the value a remote name of that workspace's
    # checkouts ('git remote -v' there), not a URL. A key that is no
    # workspace's name is logged as a warning once. The worker fetches from its
    # own clone's remote; the lease carries the pushed URL so a worker whose
    # remote is another repository says both in its release. It replaces
    # pool_push_remote, whose value migrate_pool_remotes moves to "*".
    "pool_remotes": {},
    "pool_push_protected": ["master", "main"],
    "pool_push_timeout": 60,
    "pool_ref_grace": 900,
    "pool_ref_sweep": 300,
    "pool_snapshot_untracked": True,
    "pool_require_platform": {},
    # A test worker's output kept on the daemon (claunch-i5bqz.26,
    # daemon/pool_logs.py): each lease phase stream keeps its newest
    # pool_log_lease_bytes (testing) or pool_log_phase_bytes (the other
    # phases), each worker's own log its newest pool_log_worker_bytes; a log
    # older than pool_log_keep_days days, or the oldest past
    # pool_log_total_bytes in all, is removed (never a running lease's).
    "pool_log_lease_bytes": 2 * 1024 * 1024,
    "pool_log_phase_bytes": 256 * 1024,
    "pool_log_worker_bytes": 1024 * 1024,
    "pool_log_keep_days": 7,
    "pool_log_total_bytes": 256 * 1024 * 1024,
    # Window guard (daemon/window_guard.py): a managed claude session's Bash call
    # that starts a non-pytest test runner (npm test, node --test, playwright,
    # vitest, cargo/go test ...) outside `claunch window run` is refused with the
    # wrapped command. Read LIVE by the hook, and only for the calls whose text
    # holds a runner word, so an edit applies to the next such call. Off = allow.
    "window_guard": True,
    # Kill guard (daemon/kill_guard.py): a managed claude session's pkill/killall
    # is denied once with the processes it matches (a dry run) and allowed when
    # repeated within 10 minutes; a match on the daemon, the PTY host or a session
    # harness is always denied. Read LIVE by the hook. Off = allow.
    "kill_guard": True,
    # Test runners refuse to start without a window grant (window_enforce.py):
    # new sessions get a node preload in NODE_OPTIONS and a pytest guard in
    # PYTEST_PLUGINS. false = new sessions do not get them.
    "window_enforce": True,
    # The resume nudge's machine switch: after a daemon restart, whether the
    # sessions that were mid-turn when it went down are told to carry on.
    # Restored sessions come back alive but idle — nothing is driving them —
    # and this is what re-starts them. Read LIVE, like the keys above, but
    # only ever at restore, so an edit applies to the next restart.
    "resume_nudge": True,
    # The dashboard CLI tab's raw shell: the command (a string or an argv
    # list) and the directory it starts in. None = the platform's default
    # shell (COMSPEC / $SHELL) in the daemon's own working directory. Read
    # when the daemon constructs its shell, i.e. at daemon start.
    "shell": None,
    "shell_cwd": None,
    # The board (beads) hooks on a session's life — see daemon/beads.py. All
    # read LIVE. beads_auto_issue: a session created with a task gets an
    # issue minted and assigned to it (one it names as `issue: <id>` is
    # adopted instead). beads_winddown: a kill of a session holding active
    # issues first types a wind-down block into it and waits for that turn
    # (at most beads_winddown_grace seconds) before terminating; 0 or false
    # kills at once, as before. The exit sweep (in_progress -> open with a
    # comment) is not a setting: a board that says a gone session is still
    # working on something is wrong, whatever the operator's preferences.
    "beads_auto_issue": True,
    "beads_winddown": True,
    "beads_winddown_grace": 120.0,
    # How Claude Code reaches the claunch MCP server (claunch-2tt2r.2): "http"
    # connects to the daemon's /mcp with no `claunch mcp` process per session,
    # "stdio" spawns `claunch mcp` as before. Read at each claude spawn
    # (daemon/mcp_transport.py rewrites the session's claunch entry), so a
    # change moves new sessions and leaves running ones on what they started
    # with; setting "stdio" back is the rollback.
    "mcp_transport": "http",
    # The Fleet status view's planner links (claunch-n5fvj): a planner
    # server address (a milestone's ``planner.server``, e.g.
    # http://127.0.0.1:8888) -> the public address a person opens it at
    # (a relay URL, e.g. https://relay.example/t/gds6). Read LIVE. A server
    # with no entry gets no link -- the page says the public address is not
    # set rather than hand out a loopback address. No credentials here.
    # An entry's value is one address (a string) or several -- a LAN address
    # and relays -- as a list of {name, url} (claunch-qssy1): a gds6 page
    # link card offers each, and a single link (a frame link) uses the first.
    "fleet_planner_public": {},
    # gds6 page link cards (claunch-qssy1): the clock that reads each open
    # card's status from gds6 and tells the poster and the waiting worker
    # once it is answered or gone. Interval and give-up are seconds, bounded
    # by daemon/link_card_clock (15..3600 and 1 h..30 days).
    "link_card_clock": True,
    "link_card_interval": 60,
    "link_card_give_up": 604800,
    # The marker of the one-time `claunch-default` allow_boards backfill
    # (claunch-6hhbz.2). The backfill is gone with the board it added
    # (claunch-58gv7); the key stays so files that carry it keep meaning what
    # they meant, and nothing reads it now. A marker, NOT a setting: the
    # value written when the migration ran. The
    # default is the EMPTY STRING, never None: a YAML ``null`` reads back as
    # None, and a check comparing against ``str(None)`` would disagree with a
    # file that holds a bare ``null`` -- re-running would re-enable a board an
    # operator had turned off. Any non-empty value means "already ran".
    "beads_allow_migrated": "",
    # How long a browser login to the web UI lasts (daemon/api.py
    # ``h_auth_session``): days as a number, and 0 or less means the login
    # never expires (a browser-session cookie, which is what the daemon
    # always did). The cookie carries the same lifetime as Max-Age, and the
    # daemon enforces it on every request, so a daemon that outlives a week
    # stops honouring a login it handed out a week ago. Read LIVE at each
    # login and each request -- the Settings page edits it.
    "web_login_lifetime_days": 0.0,
    # Thread pools behind asyncio.to_thread (daemon/pools.py, claunch-d18v8):
    # the loop's default executor takes work a request is waiting on, a second
    # pool takes clocks, sweeps and scans. 0 derives the size from the core
    # count (cores + 4 up to 32, and a quarter of the cores from 2 to 8).
    # Read once at daemon start.
    "thread_pool_interactive": 0,
    "thread_pool_background": 0,
    # GIL switch interval (s) of a daemon that runs with the GIL on; 0 keeps
    # Python's 0.005 (daemon/pools.py GIL_SWITCH_INTERVAL, claunch-6oxg6).
    "gil_switch_interval": 0.001,
    # (delegate_profile / delegate_model lived here until claunch-cvife.1:
    # the delegated child's profile is now the improv-worker-v2/delegate
    # routing slot, top-level routing_slots: -- daemon/routing_slots.py moves
    # a stored value there once.)
    # Post-merge sweeps (delayed_sweep, claunch-yfkt2). Background sweeps are
    # grouped: delayed_sweep_batch_size merges (0 = every merge alone) or the
    # oldest queued merge having waited delayed_sweep_batch_settle seconds.
    # The daemon Clock delivers each verdict to the owning leader once and
    # wakes a held owner; no child session watches the batch (claunch-4s5l6).
    "delayed_sweep_batch_size": 5,
    "delayed_sweep_batch_settle": 300.0,
    # Whether the daemon Clock releases a failed or stuck batch tip's covered
    # merges to be swept one by one. Off by default: the leader runs
    # 'claunch delayed-sweep unbatch --job <tip>' when narrowing needs it.
    "delayed_sweep_auto_unbatch": False,
    # Bounds on the waiting queue (claunch-flg0f.2). A sweep is worth running
    # for the tip it verifies; a queue that never drains is a list of merges
    # that will not be swept. delayed_sweep_queue_max keeps the newest N
    # waiting background jobs per repository and delayed_sweep_max_age drops
    # one that has waited longer; both cancel with a reason, and 0 turns the
    # bound off.
    "delayed_sweep_queue_max": 20,
    "delayed_sweep_max_age": 86400.0,
    # Merge train, shadow mode (daemon/merge_train.py, claunch-ary2g.1.2): the
    # daemon measures the leader runs' landing rows as trains of
    # merge_train_length with tools/preview_land.py --train and records the
    # verdicts only. merge_train_target is the ref a train is based on.
    # The length is 1 (operator's decision, 2026-11-30): every prefix costs the
    # whole selection, so a longer train spends the tool's hour before its
    # later prefixes are measured and returns no verdict for any of them. A
    # repository whose measurement is cheap can still raise it.
    "merge_train_shadow": True,
    "merge_train_length": 1,
    "merge_train_target": "master",
    # merge_train_timeout is the tool's bound, merge_train_window_wait the
    # queue bound for its window grant (kept apart so raising one does not
    # lengthen the other), and merge_train_workers the grant's pytest width.
    # claunch-cg39l: a checkout whose measurement runs past the tool's hour is
    # cut with exit 2 and its train restarted, which starves every other
    # repository behind the one-train-at-a-time rule -- these two let an
    # operator raise the bounds without a code change. The defaults are the
    # constants' values.
    "merge_train_timeout": 3600.0,
    "merge_train_window_wait": 3600.0,
    "merge_train_workers": 1,
    # claunch-pe24z: how many trains may measure at once. One repository still
    # holds one train; this bounds the machine's load, so the default keeps the
    # one-at-a-time behaviour and every receipt records the count it ran under.
    "merge_train_concurrent": 1,
    # The landing audit on the daemon's clock (daemon/landing_audit_clock.py,
    # claunch-te1s5): the leader's standby rotation used to be the only reader
    # that compared its landing queue with the forge, so the comparison stopped
    # while no rotation ran. This clock runs it every
    # landing_audit_interval seconds and writes what the report says to write.
    # landing_audit_enqueue gates the row insertions only (default off: a row
    # is a landing request a leader acts on); settling a merged row is not
    # gated -- the queue's own access names the daemon for set.landed.
    # landing_audit_clock=false turns the whole pass off; base is the ref rows
    # are judged against.
    "landing_audit_clock": True,
    "landing_audit_enqueue": False,
    "landing_audit_interval": 300.0,
    "landing_audit_base": "master",
    # The leader checkout's git activity on the daemon's clock
    # (daemon/git_activity_clock.py, claunch-llc2m): every
    # git_activity_interval seconds the reflogs of each improv-leader-v2
    # session's checkout are read and checkout/merge/pull/push/rebase/reset
    # entries are posted to that session's thread titled "git 활동 기록".
    # git_activity_clock=false turns the pass off.
    "git_activity_clock": True,
    "git_activity_interval": 30.0,
    # HOLD-UNTIL release on the daemon's clock (daemon/hold_until_clock.py,
    # claunch-wq4z6): every hold_until_interval seconds it writes
    # `CLEARED: hold @ <tip>` for a HOLD-UNTIL whose prerequisite closed as
    # `merged <hash>` and tells the marker author. hold_until_clock=false
    # turns the pass off. A plain `HOLD:` is never released.
    "hold_until_clock": True,
    "hold_until_interval": 60.0,
    # Memory admission limit (daemon/memory_guard.py, claunch-eqhdk): at or
    # above this share (percent) of physical memory in use the daemon starts
    # no new session, restore or sweep (a sweep also stops at the guard's
    # 90% kill limit). Read on every check; set on the Settings page
    # (PUT /api/memory-admit-setting), 50-100.
    "memory_admit_pct": 90.0,
    # Session memory watch (daemon/session_memory.py): every session's process
    # tree (its harness, the harness's descendants and, on Linux, the rest of
    # its memory scope) is measured once a second. A tree over
    # session_memory_limit_mb loses its largest process other than the
    # harness; at session_memory_system_pct of physical memory in use the
    # largest tree does. session_memory_watch false measures without acting.
    # session_memory_hard_limit_mb (0 = off) is the operating system's own
    # limit on the whole tree, set when the session starts
    # (daemon/memory_limit.py: a systemd user scope on Linux, a job object on
    # Windows, none on macOS). All four are read on every pass; the hard
    # limit applies to sessions started after a change. Settings page:
    # GET/PUT /api/session-memory-setting.
    "session_memory_watch": True,
    "session_memory_limit_mb": 8192,
    "session_memory_system_pct": 90.0,
    "session_memory_hard_limit_mb": 16384,
    # World-model simulations (sim/store.py, claunch-efnbt): the pi profiles
    # a new simulation's interpreter (B) and judge (C) run on, and the model
    # of each (one its profile offers; the judge's belongs to the
    # interpreter's profile when the judge has none), until its own settings
    # pick others. Set on the Settings page (PUT /api/sims/defaults). Empty
    # means "choose in the simulation" / "the profile's default model".
    "simulation_interpreter_profile": "",
    "simulation_interpreter_model": "",
    "simulation_judge_profile": "",
    "simulation_judge_model": "",
    # Idle hold (daemon/hold.py, claunch-5l35i): a running session that has
    # been quiet this many minutes -- no screen change, no keystroke, no
    # viewer, nothing queued for it -- has its program ended and its record
    # filed as "hold"; attaching to it (the web terminal or `claunch
    # attach`), a mesh message or a cflow notice brings it back with its
    # conversation. 0 turns the automatic hold off (the manual one stays).
    # keep_alive sessions and those that would come back blank are never
    # held.
    "hold_idle_minutes": 60.0,
    # Idle routing shim stop (routing.reconcile, claunch-k0cs6.2): a routing
    # shim the config wants but no session or process is using, and that has
    # carried no request for this many minutes, is retired (routing.retire's
    # ?when=idle -- in-flight requests and streams are never cut). The next
    # launch or /api/routing/ensure starts it again on demand. 0 turns the
    # idle stop off. Read live on every reconcile pass.
    "routing_shim_idle_minutes": 10.0,
    # Idle stop for the daemon's ``bd serve`` children (daemon/bd_serve.py,
    # claunch-k0cs6.1): a board's serve this daemon owns that no local graph
    # read and no peer relay call has used for this many minutes is stopped
    # and its record and address dropped; the next read starts it again
    # (``ServeManager.ensure``). 0 turns the idle stop off. Read on every
    # pass.
    "bd_serve_idle_minutes": 10.0,
    # Fault pause (daemon/fault_pause.py, claunch-ijot0): an idle session
    # whose harness painted a usage limit (session fault kind usage_limit,
    # active until its reset) is paused by the daemon, so typed notices stop
    # reaching it and a leader's "leader stopped" card comes down. A session
    # resumed by a person before the reset is not paused again for the same
    # limit. Read live on every pass.
    "fault_auto_pause": True,
    # Resume grace (daemon/fault_pause.py, claunch-x9agn): seconds after a
    # session is brought back (respawn, wake, resume out of a pause, hold or
    # kill) or restarted on another key or borrowed profile during which the
    # fault pause and the automatic key switch leave it alone, so a limit
    # line still painted from before the resume does not pause it again at
    # once. Drawn on the session's timer line. 0 turns it off. Read live.
    "fault_resume_grace": 30.0,
    # Overload continue (daemon/overload_continue.py, claunch-qot08): an idle
    # session the provider answered with 529 Overloaded is typed
    # "<N>th continue (<reason>)" on an exponential backoff: the n-th message
    # waits initial * factor**(n-1) seconds, capped at ``cap``. ``max``
    # messages per run (0 = no limit). Read live on every pass.
    "overload_continue": True,
    "overload_continue_initial": 30.0,
    "overload_continue_factor": 2.0,
    "overload_continue_cap": 1800.0,
    "overload_continue_max": 20,
    # Seconds without an overloaded reading after which the count starts over
    # (the session got a response; the next 529 is a new episode).
    "overload_continue_reset": 60.0,
    # Retry of the daemon's own OpenAI-protocol calls (daemon/llm_retry.py,
    # claunch-ldru5; briefing and observer): up to ``llm_retries`` retries on
    # 429, 5xx, 529 or a connection error, waiting initial * 2**(n-1) seconds
    # (capped; a longer Retry-After wins). 0 turns the retry off. Read live.
    "llm_retries": 5,
    "llm_retry_initial": 2.0,
    "llm_retry_cap": 30.0,
    # Automatic key switch (daemon/key_switch.py, claunch-d2t79): a session
    # whose own definition asks for it (``SessionDef.auto_key_switch``) and
    # that hit a usage limit is restarted on another usable key of its
    # profile's pool before the fault pause would take it. This is how many
    # times one session may be switched for the *same* fault — the counter is
    # per (session, fault reset) and lives in the session directory, so it
    # survives a daemon restart. 0 turns the switch off fleet-wide without
    # touching each session's own answer. A session that runs out falls back
    # to the pause exactly as before. Read live on every pass.
    "fault_key_switch_retries": 1,
    # Staggered restore (daemon/restore_queue.py, claunch-0j6gb.2): at a
    # daemon start, the sessions to bring back are not all launched at once.
    # Each one that would come back with its conversation is filed
    # "delayed" (a hold the restore queue owns) and relaunched in priority
    # order -- leaders, then the ones that were working, then parents, then
    # the most recently active -- one at a time: each waits until the
    # previous one's harness is ready (its screen settled or a turn running,
    # at most 180 s), then this many seconds more. Using one first
    # (attaching, a mesh message, a checks request, typing to it) relaunches
    # it at once. 0 restores everything up front, before listening, as
    # before.
    "restore_stagger_seconds": 1.0,
    # A merge/handoff completion (daemon/handoff.py) waits this long for the
    # target to take the report before it gives up and KEEPS the source —
    # the target's keyboard may be busy, and the report is the only thing of
    # the source that survives, so a timeout is "try again", never "end it
    # anyway". 0 waits without limit.
    "handoff_deliver_timeout": 120.0,
    # The deep_think MCP tool (daemon/deep_think.py): a session asks itself a
    # question and a quick-fork of it answers asynchronously. deep_think_max
    # caps how many such forks one session has running at once;
    # deep_think_timeout is the default seconds a question may run before the
    # asking session is asked to extend or cancel it (a call may name its
    # own); deep_think_grace is how long each rung of that ladder waits for
    # an answer before the next (ask the fork for what it has, then end it).
    # Read LIVE.
    "deep_think_max": 3,
    "deep_think_timeout": 1800.0,
    "deep_think_grace": 300.0,
    # The root every session's test outputs are written under — pytest
    # basetemps (<session>c<stamp>, <session>w, <session>-<gist>) and the
    # general per-session test directory each session is handed as
    # $CLAUNCH_TEST_DIR (<root>/<session>, for browser profiles, playwright
    # reports and other non-pytest artifacts). Empty keeps the built-in
    # per-platform root (C:/t on Windows, <launcher home>/basetemp on
    # POSIX, claude_launcher.pytest_basetemp); a relative value is anchored
    # at the launcher home. The exit reaper reaps a session's whole subtree
    # under this root when the session ends. Read LIVE on every root call.
    "test_output_dir": "",
    # A session's own test run (``claunch window run``,
    # ``tools/changed_tests.py``) checks its work tree against the last setup
    # and prepares it when it changed -- ``.claunch/pool.yaml``'s setup, else
    # the lockfile rule, as a pool worker does -- before it asks for the
    # window (claude_launcher/tree_setup.py, claunch-fdb2r). Off by default
    # until it has been measured. Read by every run, so a change applies to
    # the next one.
    "window_setup": False,
    # A detached window run (``claunch window run --detach``, claunch-0wuyj)
    # outlives a daemon restart, so the calls it makes to the daemon --
    # asking for the window, reporting its result, releasing the grant --
    # are repeated for up to this many seconds when no daemon answers. The
    # CLI that asks for the detached run waits as long for a daemon to take
    # the request. A restart measured on 2026-12-17 left no daemon for
    # about 45 s. Read when a detached run is started.
    "window_detach_retry": 180,
    # Base URL of a prompter server (daemon/prompter.py) whose prompt
    # snippets the web UI lists beside the footer's prompt presets. None =
    # off. Read LIVE on every request, so the settings page's PUT applies
    # without a restart.
    "prompter_url": None,
    # Pages reached through a relay try to move their control socket onto a
    # WebRTC DataChannel straight to this daemon (claunch-mhzt4), falling
    # back to the relay when it does not connect. Needs aiortc
    # (``claude-launcher[p2p]``); without it these do nothing. p2p_stun is
    # what both ends ask for their public address (the browser too, so a
    # server the page's network cannot reach costs it a gather timeout);
    # p2p_probe_stun is what the daemon measures its NAT's port rule
    # against (two or more servers); p2p_predict is how many predicted ports
    # to offer (0 = none). Read at daemon start.
    "p2p_enabled": True,
    "p2p_stun": ["stun:stun.cloudflare.com:3478"],
    "p2p_probe_stun": [
        "stun:stun.cloudflare.com:3478",
        "stun:stun.l.google.com:19302",
        "stun:global.stun.twilio.com:3478",
    ],
    "p2p_predict": 16,
    # Whether a linked peer daemon's operator may type the session line into
    # this daemon's mesh members from their remote-shadow view
    # (daemon/shadow.py). Viewing -- the card and the output-only terminal --
    # is not switchable: it is what sharing a mesh with that daemon means.
    # A thread block from a peer is framed by this daemon and is switched by
    # shadow_threads below, not by this key (claunch-e3j7m).
    # Read LIVE on every request.
    "shadow_input": True,
    # Whether that operator may read those members' transcripts -- the
    # conversation on disk, paged (daemon/transcript_view.py). Switchable
    # where the terminal is not, because it carries more than the terminal
    # ever showed: the whole history, thinking blocks the TUI folds away,
    # and tool results the screen cut short. Read LIVE on every request.
    "shadow_transcript": True,
    # Whether those members' threads cross daemons (daemon/shadow_threads.py,
    # claunch-zh0l8): that operator reads and answers them, and a session of
    # another daemon is a guest of a thread here (or ours of one there). Read
    # LIVE on every request.
    "shadow_threads": True,
    # The cflow v2 clock (daemon/cflow2_clock.py): wait probes, delegation
    # budgets, spec.monitors, and serving session delegations. Off = v2
    # delegations fall back to the next executor (no heartbeat is written)
    # and waits/monitors move only when the agent calls flow_status. Read at
    # daemon start. cflow2_poll is its tick in seconds (read at start).
    "cflow2_clock": True,
    "cflow2_poll": 10.0,
    # The v2 clock's re-nudge (daemon/cflow2_clock.py, claunch-slia4.1,
    # claunch-3sen5): seconds a run that still waits on its driver (an
    # unreported task, an agent choose nobody picked) waits before it is sent
    # ONE more "the run moved -- waiting on you" notice. A choose has no wait
    # to fire, so without this the run is silent from its entry until a
    # restart's resume nudge. The notice is owed once per wait, not once per
    # interval: a different wait (another task or choose) earns its own single
    # nudge. 0 or less disables the re-nudge. Read live by the clock on every
    # pass.
    "cflow2_renudge_interval": 600.0,
    # The v2 clock's child-stalled notice (daemon/cflow2_clock.py,
    # claunch-tb1ux): when a run's driver has sat idle at the same wait for
    # ``cflow2_child_stall_after`` seconds (counted from when it went idle
    # there; a busy turn starts it over), its parent session is told once per
    # wait. A scope issue labelled decision-wait or hold is not reported.
    # ``cflow2_child_stall: false`` or an interval of 0 turns it off. Read
    # live by the clock on every pass.
    "cflow2_child_stall": True,
    "cflow2_child_stall_after": 1200.0,
    # The delivery strategy per daemon notice kind (claunch-2ybw3.1):
    # ``{enabled, kinds: {<kind>: {mode, ...}}, attach_max_delay}``, validated
    # and read at each delivery by ``daemon.delivery_strategy.notice_config``.
    # Every default is ``immediate``. Edited with ``claunch daemon
    # notice-delivery`` (nested, so ``daemon config`` does not set it).
    "notice_delivery": {
        "enabled": True,
        "kinds": {"default": {"mode": "immediate"}},
        "attach_max_delay": 3000.0,
    },
    # A cflow v2 ``fork`` delegation (a quick-fork of the run's driver per
    # group member, claunch-dm09i): the tokens that must be left before the
    # driver's auto-compact for the copy to start. Below it, or when the
    # number cannot be read, the member runs in the driver itself (the node's
    # next executor). Read live by the clock on every pass.
    "cflow2_fork_min_context": 100000,
    # The fork pool ``quick_fork:<session>`` (3 running fork-mode calls per
    # driver session, docs/cflow-v2.md 2.17.1): the seconds a fork-mode call
    # (an ``invoke`` or a task's ``fork_calls``) waits for a free place before
    # it runs inline at its call site. A call's own ``queue_max`` may only
    # shorten it. Read live by the clock on every pass.
    "cflow2_fork_queue_max": 600.0,
    # How long a fork-mode call (an ``invoke`` or a task's ``fork_calls``) may
    # stand on a live quick-fork copy before the daemon stops the copy and
    # runs the callee inline (claunch-i4fne). The clock then journals the
    # wait and the reason. 0 or less disables the cap. Read live by the clock
    # on every pass; the code that reads it needs a daemon restart.
    "cflow2_fork_callee_max": 1800.0,
    # claunch reposync (claunch-dh73y): "ask" -- a sync that pushes to the
    # shared remote waits for a person (a y/N prompt at the user's own
    # terminal, the web UI's approval card for an agent session); "auto" --
    # it goes ahead. Read live by the CLI on every sync.
    "reposync_push": "ask",
    # Which workflow the session pickers (the dashboard's new-session form,
    # the CLI wizard) auto-select when a role is picked, per role: a
    # workflow name, "v2:<name>" for the v2 one of a name both formats
    # declare, or "-" to auto-select nothing. A role absent here falls back
    # to the workflows' own ``default_role`` (worker -> improv-worker). An
    # override the picked directory does not declare, or the role's filter
    # refuses, also falls back. Only the auto-pick: a parent's pair
    # (default_child_cflow) still decides a child's run. Read LIVE on every
    # workflow listing; the Settings page writes it (PUT /api/role-workflows).
    "role_workflows": {},
    # WSL only (claude_launcher/wsl_reg_stub.py): start each new session in a
    # private user + mount namespace where /mnt/c/Windows/System32/reg.exe is
    # a stub that exits 1. Claude Code runs reg.exe on every launch to look
    # for a registry policy, and WSL 2.7.11's wslhost.exe sometimes leaves a
    # thread spinning at 100% after such a call. Costs: sudo does not work in
    # those sessions, and a registry-deployed Claude Code policy is not read.
    # On by default: off WSL it does nothing. Read LIVE at each spawn
    # (running sessions keep how they started); the Settings page writes it
    # (PUT /api/wsl-reg-stub).
    "wsl_hide_reg_exe": True,
    # The web debug page's browser (daemon/webdebug.py, claunch-o8pb7.2.1):
    # the three knobs that used to be environment-only, so changing one
    # meant editing the daemon's environment and restarting it.
    #   webdebug_max_windows -- windows alive at once; opening one more
    #     closes the oldest. Read LIVE when a window is opened.
    #   webdebug_no_sandbox -- start the browser with --no-sandbox. Read at
    #     browser start, i.e. the next window opened after the idle stop (or
    #     after a daemon restart).
    #   webdebug_insecure_tls -- the DEFAULT for a newly opened window: that
    #     window accepts any certificate, through
    #     Security.setIgnoreCertificateErrors on its own page, so a
    #     self-signed site is opened without disarming certificate checks for
    #     every other window. A window may override the default (the page's
    #     top bar has the per-window switch). Read LIVE when a window opens.
    # The environment variables of the same meanings still win over these
    # (CLAUNCH_WEBDEBUG_MAX_WINDOWS / _NO_SANDBOX / _INSECURE_TLS), and the
    # last one is a browser flag covering every window: it is the operator's
    # old daemon-wide switch and no window can narrow it.
    # The Settings page reads and writes the three (GET/PUT
    # /api/webdebug-setting).
    "webdebug_max_windows": 1,
    "webdebug_no_sandbox": False,
    "webdebug_insecure_tls": False,
    # The VM registry (daemon/vmhub.py, vm-setup-8s6). Read when the daemon
    # starts, except vm_human_idle, which is read each time the user is
    # checked for having let go, and vm_enabled, which is read on every VM
    # request.
    #   vm_enabled -- the VM feature is on. Off by default: tart VMs need an
    #     Apple Silicon Mac with tart installed, which most hosts are not. While
    #     it is off the VM routes answer vm_disabled and the hub's background
    #     work (recovery, hand-back, settle) does not run. The user turns it on
    #     in the dashboard's VM tab (POST /api/vm-enabled) or with
    #     `claunch daemon config vm_enabled true`; no restart is needed.
    #   vm_slot_limit -- macOS VMs that may run at once (Apple's limit is 2).
    #   vm_stop_wait -- seconds a guest shutdown may take before the VM is
    #     left "stopping" for the user to decide on a forced stop.
    #   vm_human_idle -- seconds without input before the screen goes back to
    #     the session that was driving.
    #   vm_graphics -- keep the tart run window (the user drives through it
    #     until the browser screen takes input).
    #   vm_softnet -- start guests with tart's softnet network (a random
    #     private /29 per boot) and block the private ranges in
    #     vm_softnet_block, so that the guest cannot reach the host's own ports
    #     or the LAN (d-005). With the block on, the guest's DNS must be a
    #     public one (docs/vm-hub.md); the control channel is tart exec.
    #   vm_share_roots -- host folders a VM may share into its guest
    #     (``tart run --dir``; daemon/vm_share.py). A list of absolute paths,
    #     read at each share and each start. Empty: nothing can be shared. A
    #     share must lie in or under one of them, and never touches ~/.ssh,
    #     ~/Library, the daemon's state and the other places that file lists.
    "vm_enabled": False,
    "vm_slot_limit": 2,
    "vm_stop_wait": 120,
    "vm_human_idle": 15,
    "vm_graphics": True,
    "vm_softnet": True,
    "vm_softnet_block": "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16",
    "vm_share_roots": [],
}

#: The ``role_workflows`` value that auto-selects no workflow for a role.
ROLE_WORKFLOW_NONE = "-"


def role_workflows(doc: Optional[dict] = None) -> Dict[str, str]:
    """``daemon.role_workflows`` cleaned: lower-cased role -> non-empty
    workflow value. A malformed block reads as empty rather than raising --
    it only steers a picker's default, and a picker that broke over it
    would cost more than the default it was meant to change."""
    block = daemon_config(doc).get("role_workflows")
    if not isinstance(block, dict):
        return {}
    out: Dict[str, str] = {}
    for role, value in block.items():
        role = str(role or "").strip().lower()
        value = str(value or "").strip() if isinstance(value, str) else ""
        if role and value:
            out[role] = value
    return out


def set_role_workflow(role: str, workflow: Optional[str]) -> None:
    """Set (or clear, when ``workflow`` is empty/None) one role's override."""
    role = str(role or "").strip().lower()
    workflow = str(workflow or "").strip()

    def _mutate(doc: dict) -> None:
        block = doc.get("daemon")
        if not isinstance(block, dict):
            block = {}
            doc["daemon"] = block
        rows = block.get("role_workflows")
        rows = dict(rows) if isinstance(rows, dict) else {}
        if workflow:
            rows[role] = workflow
        else:
            rows.pop(role, None)
        if rows:
            block["role_workflows"] = rows
        else:
            block.pop("role_workflows", None)
            if not block:
                doc.pop("daemon", None)

    update(_mutate)


def daemon_config(doc: Optional[dict] = None) -> dict:
    """The effective ``daemon`` settings (defaults merged under the file's).

    The merge is cached per :func:`load` document generation and handed out as
    a copy (claunch-03imh): the window scheduler reads this block inside its
    per-entry loops, and the whole-document copy :func:`load` makes on every
    call was the most-sampled frame of the daemon's loop stalls after the
    2026-11-30 restart (21.6% of stall samples). A save, or a read that saw
    different text, replaces ``_parsed`` and with it this cache's key -- a
    change lands on the very next call, exactly as before. The freshness
    check below is :func:`load`'s own 100ms window: a cache hit never skips a
    read the old code would have made.
    """
    global _daemon_cached
    if doc is not None:
        return _merge_daemon(doc)
    # No lock on this path: the document and its generation arrive as one
    # tuple, and the cached merge names the generation it was built from.
    base, generation = _current()
    cached = _daemon_cached
    if cached is not None and cached[0] == generation:
        return _copy_doc(cached[1])
    merged = _merge_daemon(base if base is not None else {})
    if generation != _UNCACHED:
        # The cached merge is its own copy: the caller gets ``merged`` and
        # may change it, and that must not reach the next reader. It is filed
        # under the generation of the document it was read from, not the
        # current one -- a save between the read and this line must not leave
        # an old merge under the new generation.
        _daemon_cached = (generation, _copy_doc(merged))
    return merged


def _merge_daemon(base: dict) -> dict:
    """``DAEMON_DEFAULTS`` with ``base``'s ``daemon`` block on top, as a new
    dict that shares nothing mutable with ``base``."""
    block = base.get("daemon")
    merged = dict(DAEMON_DEFAULTS)
    if isinstance(block, dict):
        merged.update(block)
    return _copy_doc(merged)


#: The relay entry key naming the boards that relay may be handed
#: (claunch-6hhbz.2 step 1). A list of board NAMES.
#:
#: ABSENT MEANS NONE, and that is the contract: before this key existed the
#: only thing deciding what went out was whether a board had a
#: ``beads.boards`` override, and widening that answer without a gate would
#: have put every workspace board on every connected machine in one commit.
#: An old config file has no such key, so an upgrade changes nothing.
ALLOW_BOARDS_KEY = "allow_boards"

#: The relay entry key naming the boards that relay may WRITE to
#: (claunch-0rz8h). A list of board NAMES, a SUBSET of ``allow_boards``.
#:
#: The read gate and the write gate are separate keys because the two costs
#: are separate: handing out a board for reading costs a query, and handing it
#: out for writing lets another machine change the tracked record of what was
#: done. An operator who wants one without the other should not have to give
#: up both.
#:
#: THE SUBSET RULE IS AN INVARIANT, NOT A CONVENTION. ``allow_writes`` is
#: intersected with ``allow_boards`` on every read and enforced on every
#: write, so "write without read" is unreachable rather than merely
#: discouraged -- a state nobody can observe cannot be relied on by accident.
#: The reason is not aesthetic: a write needs the board route to resolve, and
#: the route is what the read gate gates. A write permission on a board that
#: cannot be read would be a permission to act on something the holder is not
#: allowed to look at.
#:
#: ABSENT MEANS NONE, like ``allow_boards``, and an upgrade changes nothing.
ALLOW_WRITES_KEY = "allow_writes"


def _normalize_allow_boards(raw) -> List[str]:
    """The board names a relay may hand out, stripped of anything unusable.

    Same narrowing ``beads_db._remote_section`` applies to ``beads.remote``: a
    non-string is DROPPED rather than stringified, because ``str(123)`` would
    turn a typo into a board called ``"123"`` and a caller would then be
    refused for a name nobody meant. An empty result means the relay hands
    out nothing, which is the default.
    """
    if not isinstance(raw, (list, tuple)):
        return []
    seen: List[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if name and name not in seen:
            seen.append(name)
    return seen


def _normalize_relay(entry: dict, index: int) -> dict:
    """One relay entry with its local handle (``id``) filled in.

    ``id`` is how the CLI and the API address this relay among the others. It
    is NOT the backend name the relay directory sees (``name``): two relays may
    legitimately register this daemon under the same name, so the name cannot
    identify a config row. An entry that does not carry one gets ``relay1``,
    ``relay2`` ... by position.

    ``allow_boards`` is normalized to a list of board names WHEN PRESENT, so
    every reader sees one shape and the narrowing rule lives in one place. An
    entry that does not carry the key is left without it: an absent key and
    ``[]`` mean the same thing to every reader (``store.allow_boards`` and
    ``store.allowed_boards`` answer ``[]`` for both), and injecting the empty
    key here would write it into the file on the next relay save — a shape
    change for a key the operator never set (D5).
    """
    out = dict(entry)
    ident = str(out.get("id") or "").strip()
    out["id"] = ident or f"relay{index + 1}"
    if ALLOW_BOARDS_KEY in out:
        out[ALLOW_BOARDS_KEY] = _normalize_allow_boards(
            out.get(ALLOW_BOARDS_KEY)
        )
    if ALLOW_WRITES_KEY in out:
        # Intersected HERE as well as at the call sites: a file edited by hand
        # can carry a name the read list does not, and every reader of a
        # normalized row should see the same, already-consistent answer.
        out[ALLOW_WRITES_KEY] = [
            n for n in _normalize_allow_boards(out.get(ALLOW_WRITES_KEY))
            if n in (out.get(ALLOW_BOARDS_KEY) or [])
        ]
    return out


def relays_config(doc: Optional[dict] = None) -> List[dict]:
    """Every configured relay uplink, in config order.

    Two shapes are read. ``daemon.relays`` is a LIST of blocks and is the one
    to write for more than one relay; ``daemon.relay`` is the original single
    block and is still honoured so an existing config keeps working untouched.
    When both are present the list wins and the single block is ignored — one
    file must not describe the same daemon's uplinks two ways.

    Recognized keys per entry: ``url`` (relay ws/wss address), ``token``
    (backend registration token), ``name`` (directory label; defaults to
    hostname), ``verify_tls``, and ``id`` (local handle, see
    :func:`_normalize_relay`).
    """
    doc = load() if doc is None else doc
    daemon = daemon_config(doc)
    rows = daemon.get("relays")
    if isinstance(rows, list):
        return [
            _normalize_relay(row, i)
            for i, row in enumerate(r for r in rows if isinstance(r, dict))
        ]
    block = daemon.get("relay")
    if isinstance(block, dict) and block:
        return [_normalize_relay(block, 0)]
    return []


def relay_config(doc: Optional[dict] = None) -> dict:
    """The FIRST configured relay uplink (empty dict if none).

    Kept for callers that only ever meant "the relay": with a single-relay
    config it answers exactly what it always did. Code that must see every
    uplink uses :func:`relays_config`.
    """
    rows = relays_config(doc)
    return rows[0] if rows else {}


def _daemon_block(doc: dict) -> dict:
    block = doc.get("daemon")
    if not isinstance(block, dict):
        block = {}
        doc["daemon"] = block
    return block


def _uses_relay_list(doc: dict) -> bool:
    return isinstance(_daemon_block(doc).get("relays"), list)


def _migrate_to_relay_list(daemon: dict) -> List[dict]:
    """Move a legacy ``daemon.relay`` block into ``daemon.relays``.

    Called only when a write actually needs the list shape, so a
    single-relay config file is never rewritten just for being read.
    """
    rows = daemon.get("relays")
    if not isinstance(rows, list):
        rows = []
        legacy = daemon.pop("relay", None)
        if isinstance(legacy, dict) and legacy:
            rows.append(legacy)
        daemon["relays"] = rows
    return rows


def _find_relay(rows: List[dict], relay: str) -> Optional[dict]:
    """The entry addressed by ``relay`` — its ``id``, else its position."""
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        ident = str(row.get("id") or "").strip() or f"relay{i + 1}"
        if ident == relay:
            return row
    return None


def set_relay_field(key: str, value, *, relay: Optional[str] = None) -> None:
    """Set (or clear, when ``value`` is ``None``) one relay uplink setting.

    Without ``relay`` this addresses the first (or only) uplink and keeps the
    file in whatever shape it already has: a config that never had more than
    one relay stays a plain ``daemon.relay`` block. Naming a ``relay`` handle
    switches the file to the ``daemon.relays`` list, migrating the legacy
    block into it first, because that is the only shape that can hold a second
    entry.
    """

    def _mutate(doc: dict) -> None:
        daemon = _daemon_block(doc)
        if relay is None and not isinstance(daemon.get("relays"), list):
            _set_legacy_relay_field(doc, daemon, key, value)
            return
        rows = _migrate_to_relay_list(daemon)
        target = _find_relay(rows, relay) if relay is not None else (
            rows[0] if rows else None
        )
        if target is None:
            if value is None:
                return
            target = {"id": relay} if relay is not None else {}
            rows.append(target)
        if value is None:
            target.pop(key, None)
            # An entry left with nothing but its handle is not a relay.
            if not [k for k in target if k != "id"]:
                rows.remove(target)
            if not rows:
                daemon.pop("relays", None)
        else:
            target[key] = value

    update(_mutate)


def _set_legacy_relay_field(doc: dict, daemon: dict, key: str, value) -> None:
    block = daemon.get("relay")
    if not isinstance(block, dict):
        if value is None:
            return
        block = {}
        daemon["relay"] = block
    if value is None:
        block.pop(key, None)
        if not block:
            daemon.pop("relay", None)
    else:
        block[key] = value


def add_relay(relay: str, **fields) -> None:
    """Append a relay uplink under the local handle ``relay``.

    Raises ``ValueError`` when the handle is already taken — silently merging
    into an existing entry would let a typo point two commands at one uplink.
    """
    ident = str(relay or "").strip()
    if not ident:
        raise ValueError("a relay handle is required")

    def _mutate(doc: dict) -> None:
        rows = _migrate_to_relay_list(_daemon_block(doc))
        if _find_relay(rows, ident) is not None:
            raise ValueError(f"relay {ident!r} already exists")
        entry = {"id": ident}
        entry.update({k: v for k, v in fields.items() if v is not None})
        rows.append(entry)

    update(_mutate)


def remove_relay(relay: str) -> bool:
    """Drop the relay uplink addressed by ``relay``; False if there was none."""
    removed = False

    def _mutate(doc: dict) -> None:
        nonlocal removed
        daemon = _daemon_block(doc)
        # Look before migrating: a handle that is not there must leave the
        # file exactly as it was, legacy single block included.
        if _find_relay(relays_config(doc), relay) is None:
            return
        rows = _migrate_to_relay_list(daemon)
        target = _find_relay(rows, relay)
        if target is None:
            return
        rows.remove(target)
        removed = True
        if not rows:
            daemon.pop("relays", None)

    update(_mutate)
    return removed


def _relay_rows_raw(doc: dict) -> List[dict]:
    """The relay row dicts of ``doc`` as the FILE holds them.

    No copy, no normalization and — the point — no migration: a caller that
    only wants to change one key of one row must not silently turn a legacy
    ``daemon.relay`` block into ``daemon.relays: [...]``, because that is a
    storage-shape change the operator never asked for (claunch-6hhbz.2 D5).
    """
    daemon = doc.get("daemon")
    if not isinstance(daemon, dict):
        return []
    rows = daemon.get("relays")
    if isinstance(rows, list):
        return [r for r in rows if isinstance(r, dict)]
    legacy = daemon.get("relay")
    if isinstance(legacy, dict) and legacy:
        return [legacy]
    return []


def _find_relay_raw(doc: dict, relay: str) -> Optional[dict]:
    """The raw row ``relay`` addresses, by ``id`` else by position."""
    for i, row in enumerate(_relay_rows_raw(doc)):
        ident = str(row.get("id") or "").strip() or f"relay{i + 1}"
        if ident == relay:
            return row
    return None


def allow_boards(relay: str, doc: Optional[dict] = None) -> List[str]:
    """The boards relay row ``relay`` may hand out; ``[]`` when it may not.

    The gate's read side. An unknown handle and a row with no
    ``allow_boards`` answer the same empty list on purpose: "this relay is not
    configured to hand out boards" is one state, and a caller has nothing
    different to do with the two.
    """
    ident = str(relay or "").strip()
    if not ident:
        return []
    from . import beads_db

    for row in relays_config(doc):
        if row["id"] == ident:
            # A hand-edited file can name a local-only board even though
            # `set_allow_boards` refuses it, so the READ filters too — the
            # same rule `allowed_boards` and `allow_writes` apply.
            return [n for n in (row.get(ALLOW_BOARDS_KEY) or [])
                    if n not in beads_db.LOCAL_ONLY_BOARDS]
    return []


TLS_SKIP_VERIFY_KEY = "tls_skip_verify_hosts"


def tls_skip_verify_hosts(doc: Optional[dict] = None) -> List[str]:
    """The ``host:port`` entries (lowercased) the user listed under
    ``tls_skip_verify_hosts``: https requests to exactly these addresses skip
    certificate and hostname verification (claunch-nuxyf). Empty by default.
    An entry without an explicit port, or not a string, is dropped -- the
    list names addresses, never bare hosts."""
    doc = load() if doc is None else doc
    raw = doc.get(TLS_SKIP_VERIFY_KEY) if isinstance(doc, dict) else None
    out: List[str] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, str):
            continue
        entry = item.strip().lower()
        host, sep, port = entry.rpartition(":")
        if not sep or not host or not port.isdigit():
            continue
        if entry not in out:
            out.append(entry)
    return out


def allowed_boards(doc: Optional[dict] = None) -> List[str]:
    """Every board ANY configured relay may hand out, in config order.

    This is what the inbound board route consults. The relay a peer call
    arrived on cannot be told from the request: a relay bridge delivers plain
    HTTP to this daemon's own port and carries no uplink identity
    (``peer_client.build_request`` writes none, and the relay ingress does not
    add one), so the per-relay choice cannot be enforced per call yet. The
    UNION keeps the gate's contract intact — a board goes out only if some
    row names it, so an operator who turns every row off closes the route —
    and it is deliberately the narrow answer rather than "everything".

    When an inbound request does learn its relay, ``beads_relay.routes`` takes
    the handle and this function stops being the only answer.
    """
    from . import beads_db

    seen: List[str] = []
    for row in relays_config(doc):
        for name in row.get(ALLOW_BOARDS_KEY) or []:
            # A hand-edited file can name a local-only board even though the
            # writer refuses it. The READ is where the invariant has to hold
            # then, for the same reason `allow_writes` intersects on read:
            # the file is not the only shape this setting comes in.
            if name in beads_db.LOCAL_ONLY_BOARDS:
                continue
            if name not in seen:
                seen.append(name)
    return seen


def set_allow_boards(relay: str, boards) -> List[str]:
    """Set which boards relay row ``relay`` may hand out; returns the stored
    list.

    Writes ONE key through :func:`update`, so ``token``, ``url``,
    ``verify_tls`` and the row's ``id`` survive the round trip — replacing the
    whole row (what a "save the relay settings" form would do) is how a
    secret gets dropped by a screen that never showed it.

    An empty ``boards`` REMOVES the key instead of storing ``[]``: an absent
    key and an empty list mean the same thing by the contract above, and
    writing the empty form keeps a config file that never used this feature
    from growing a line for it.

    A board REMOVED from the read list is removed from this row's
    ``allow_writes`` too (claunch-0rz8h). Leaving it behind would not grant
    anything -- every reader intersects the two -- but it would leave a name
    in the file that the operator believes they turned off, and re-adding the
    board later would silently restore write access nobody re-decided.
    """
    ident = str(relay or "").strip()
    if not ident:
        raise ValueError("a relay handle is required")
    names = _normalize_allow_boards(list(boards or []))
    # A LOCAL-ONLY board is refused here rather than dropped quietly: the
    # caller asked for something that must never happen, and a save that
    # reported success while leaving the board out is a save the operator
    # will believe (claunch-k4trz item 4, user decision th-dbcc2b).
    from . import beads_db

    local_only = [n for n in names if n in beads_db.LOCAL_ONLY_BOARDS]
    if local_only:
        raise ValueError(
            f"{', '.join(repr(n) for n in local_only)} is local only and may "
            f"never be handed to another machine: it is not a board a relay "
            f"can name, in 'allow_boards' or 'allow_writes'")

    def _mutate(doc: dict) -> None:
        target = _find_relay_raw(doc, ident)
        if target is None:
            # Refused rather than created: an allow list on a relay that does
            # not exist would be silently inert, and the caller would read a
            # successful save as "the gate is set".
            raise ValueError(f"relay {ident!r} is not configured")
        if names:
            target[ALLOW_BOARDS_KEY] = list(names)
        else:
            target.pop(ALLOW_BOARDS_KEY, None)
        _prune_writes(target, names)

    update(_mutate)
    return names


def allow_writes(relay: str, doc: Optional[dict] = None) -> List[str]:
    """The boards relay row ``relay`` may WRITE to; ``[]`` when it may not.

    Intersected with :func:`allow_boards` on every read, so the subset rule
    holds even for a config file edited by hand or written by a version that
    did not enforce it. See :data:`ALLOW_WRITES_KEY` for why the two are
    separate keys and why one must imply the other.
    """
    ident = str(relay or "").strip()
    if not ident:
        return []
    from . import beads_db

    readable = allow_boards(ident, doc)
    for row in relays_config(doc):
        if row["id"] == ident:
            return [n for n in (row.get(ALLOW_WRITES_KEY) or [])
                    if n in readable and n not in beads_db.LOCAL_ONLY_BOARDS]
    return []


def allowed_writes(doc: Optional[dict] = None) -> List[str]:
    """Every board ANY configured relay may write to. The inbound union.

    The write twin of :func:`allowed_boards`, and the same shape on purpose:
    an inbound peer call cannot name the relay it arrived on, so the union
    across rows decides. A row that names nothing contributes nothing, so the
    key being unset keeps every board closed for writing.
    """
    from . import beads_db

    seen: List[str] = []
    for row in relays_config(doc):
        for name in row.get(ALLOW_WRITES_KEY) or []:
            # The FIFTH place the local-only filter belongs, and the one that
            # was missed: an inbound call cannot name its relay, so this union
            # is what the write route actually consults. Without this line a
            # hand-edited row naming the inbox board hands an inbound peer a
            # writable route to it while all four per-relay readers refuse
            # (claunch-k4trz, found in review).
            if name in beads_db.LOCAL_ONLY_BOARDS:
                continue
            if name not in seen and name in (row.get(ALLOW_BOARDS_KEY) or []):
                seen.append(name)
    return seen


def set_allow_writes(relay: str, boards) -> List[str]:
    """Set which boards relay row ``relay`` may write to; returns the stored
    list.

    REFUSES a board the same row does not also hand out for reading, with the
    names in the message. Silently dropping it would make a save look like it
    worked while the checkbox stayed off on the next render -- and the
    operator would have no way to tell that from a save that failed.
    """
    ident = str(relay or "").strip()
    if not ident:
        raise ValueError("a relay handle is required")
    names = _normalize_allow_boards(list(boards or []))
    readable = allow_boards(ident)

    def _mutate(doc: dict) -> None:
        target = _find_relay_raw(doc, ident)
        if target is None:
            raise ValueError(f"relay {ident!r} is not configured")
        current = [n for n in (target.get(ALLOW_BOARDS_KEY) or [])]
        unreadable = [n for n in names if n not in current]
        if unreadable:
            raise ValueError(
                f"relay {ident!r} does not hand out "
                f"{', '.join(sorted(unreadable))} for reading, so it cannot "
                f"be given write access to it -- a board is writable only "
                f"while it is readable (tick it under allow_boards first)"
            )
        if names:
            target[ALLOW_WRITES_KEY] = list(names)
        else:
            target.pop(ALLOW_WRITES_KEY, None)

    update(_mutate)
    return [n for n in names if n in readable]


def _prune_writes(row: dict, readable: List[str]) -> None:
    """Drop this row's ``allow_writes`` entries that are no longer readable."""
    writes = row.get(ALLOW_WRITES_KEY)
    if not isinstance(writes, list):
        return
    kept = [n for n in writes if n in readable]
    if kept:
        row[ALLOW_WRITES_KEY] = kept
    else:
        row.pop(ALLOW_WRITES_KEY, None)


def drop_board_settings(board: str) -> None:
    """Forget every per-board setting for ``board``, across all three places.

    Called when a workspace is removed (claunch-6hhbz.2's defect 3). The
    directory is going away from the registry, so its override
    (``beads.boards``), its remote declaration (``beads.remote``) and its
    entries in every relay's ``allow_boards`` are all stale — and the third is
    the dangerous one: re-registering the same name later would put it back on
    the wire with nobody re-deciding that.
    """
    name = str(board or "").strip()
    if not name:
        return

    def _mutate(doc: dict) -> None:
        block = doc.get("beads")
        if isinstance(block, dict):
            for key in ("boards", "remote"):
                rows = block.get(key)
                if isinstance(rows, dict):
                    rows.pop(name, None)
                    if not rows:
                        block.pop(key, None)
            if not block:
                doc.pop("beads", None)
        daemon = doc.get("daemon")
        if not isinstance(daemon, dict):
            return
        # Both shapes: a file still on the legacy single block has the same
        # key, and looking only at the list would leave it behind.
        candidates = []
        rows = daemon.get("relays")
        if isinstance(rows, list):
            candidates.extend(r for r in rows if isinstance(r, dict))
        legacy = daemon.get("relay")
        if isinstance(legacy, dict):
            candidates.append(legacy)
        for row in candidates:
            names = row.get(ALLOW_BOARDS_KEY)
            if isinstance(names, list):
                kept = [n for n in names if n != name]
                if kept:
                    row[ALLOW_BOARDS_KEY] = kept
                else:
                    row.pop(ALLOW_BOARDS_KEY, None)
            # The write list dies with the read list, for the same reason: the
            # directory is leaving the registry, and a stale name in either key
            # would come back on the wire if the same name were re-registered
            # (see ALLOW_WRITES_KEY on the subset rule).
            writes = row.get(ALLOW_WRITES_KEY)
            if isinstance(writes, list):
                kept_writes = [n for n in writes if n != name]
                if kept_writes:
                    row[ALLOW_WRITES_KEY] = kept_writes
                else:
                    row.pop(ALLOW_WRITES_KEY, None)

    update(_mutate)


def migrate_inbox_allow() -> dict:
    """Move the relay allow entry ``claunch-default`` to ``claunch``.

    Runs once per relay that could be moved, and is RETRIED while a relay
    could not be: see the marker rule at the end.

    claunch-k4trz item 4 splits ``claunch-default`` into a repository-external
    ``inbox`` board. Today's exposure came from ``claunch-default`` being on
    the relays' allow lists (it is the board that had a ``beads.boards``
    override), and that board's ISSUES stay on ``claunch``. So the entry that
    kept today's exposure has to name ``claunch`` — otherwise the split would
    silently stop handing out a board that used to go out, which is a cut
    nobody asked for.

    ``inbox`` is never added by this or anything else: it is in
    :data:`beads_db.LOCAL_ONLY_BOARDS`, and :func:`set_allow_boards` refuses
    it.

    A relay with no editable row (an environment-only uplink) has nowhere to
    write the key. It is SKIPPED and RECORDED, for the same reason the
    backfill before it records its skips: the operator has to be told which
    relay is silently out of the change.

    Returns ``{"ran", "marker", "moved": [...], "skipped": [...]}``. ``ran``
    is False when the marker was already there, so a second run changes
    nothing — an entry an operator removed afterwards must stay removed.
    """
    from . import beads_db

    marker = datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    result = {"ran": False, "marker": marker, "moved": [], "skipped": []}
    doc = load()
    daemon = daemon_config(doc)
    if str(daemon.get("beads_inbox_allow_migrated") or "").strip():
        return result

    result["ran"] = True
    raw_rows = _relay_rows_raw(doc)
    writable = set()
    for i, row in enumerate(raw_rows):
        ident = str(row.get("id") or "").strip() or f"relay{i + 1}"
        writable.add(ident)

    for row in relays_config(doc):
        ident = row["id"]
        existing = list(row.get(ALLOW_BOARDS_KEY) or [])
        if beads_db.RETIRED_DEFAULT_BOARD not in existing:
            # Nothing to move. A relay that never handed the old board out
            # does NOT gain the new one: the split is not a widening.
            continue
        if ident not in writable:
            result["skipped"].append({"relay": ident, "reason": "no_row"})
            log.info(
                "beads allow_boards inbox migration: skipping relay %r — "
                "reason no_row: it is declared by the environment and has no "
                "config row holding 'allow_boards'", ident)
            continue
        updated = [n for n in existing if n != beads_db.RETIRED_DEFAULT_BOARD]
        if DEFAULT_BOARD_TARGET not in updated:
            updated.append(DEFAULT_BOARD_TARGET)
        set_allow_boards(ident, updated)
        result["moved"].append(ident)

    # THE MARKER IS NOT STAMPED WHEN ANYTHING WAS SKIPPED. A skipped relay is
    # one whose row the operator may still add; stamping "already ran" would
    # make the next boot skip it for ever, and the only record would be a log
    # line from the boot that was never read. The `moved` entries are already
    # written and are idempotent, so a later run re-does them harmlessly.
    if not result["skipped"]:
        set_daemon_field("beads_inbox_allow_migrated", marker)
    if result["moved"]:
        log.info(
            "beads allow_boards inbox migration: %s now hand out %r instead "
            "of %r (the old name is an alias for a transition period)",
            ", ".join(result["moved"]), DEFAULT_BOARD_TARGET,
            beads_db.RETIRED_DEFAULT_BOARD)
    return result


#: The board the ``claunch-default`` allow entry moves to (claunch-k4trz
#: item 4): today's issues stay on the repository board, so that is what a
#: relay must be able to ask for.
DEFAULT_BOARD_TARGET = "claunch"


#: the daemon key ``pool_remotes`` replaced (claunch-r1u0c)
LEGACY_POOL_PUSH_REMOTE = "pool_push_remote"


def migrate_pool_remotes() -> dict:
    """Move ``daemon.pool_push_remote`` into ``daemon.pool_remotes["*"]`` and
    drop the old key (claunch-r1u0c). A ``"*"`` already in ``pool_remotes``
    is kept: the old value is then dropped unused. A value that is no
    non-empty text is dropped too (it never named a remote the scheduler
    used). Runs at every daemon start and changes nothing once the old key is
    gone. Returns ``{"ran", "old", "moved", "kept"}``: ``ran`` False when there
    was no old key; ``moved`` when the old value became ``"*"``; ``kept`` the
    ``"*"`` that won over it."""
    result = {"ran": False, "old": None, "moved": False, "kept": None}
    block = load().get("daemon")
    if not isinstance(block, dict) or LEGACY_POOL_PUSH_REMOTE not in block:
        return result  # nothing to move: the file is not rewritten

    def _mutate(doc: dict) -> None:
        block = doc.get("daemon")
        if not isinstance(block, dict) or LEGACY_POOL_PUSH_REMOTE not in block:
            return
        result["ran"] = True
        old = block.pop(LEGACY_POOL_PUSH_REMOTE)
        result["old"] = old
        remotes = block.get("pool_remotes")
        remotes = dict(remotes) if isinstance(remotes, dict) else {}
        if "*" in remotes:
            result["kept"] = remotes["*"]
        elif isinstance(old, str) and old.strip():
            remotes["*"] = old.strip()
            result["moved"] = True
        if remotes:
            block["pool_remotes"] = remotes
        if not block:
            doc.pop("daemon", None)

    update(_mutate)
    return result


def set_daemon_field(key: str, value) -> None:
    """Set (or clear, when ``value`` is ``None``) one ``daemon`` setting."""

    def _mutate(doc: dict) -> None:
        block = doc.get("daemon")
        if not isinstance(block, dict):
            block = {}
            doc["daemon"] = block
        if value is None:
            block.pop(key, None)
            if not block:
                doc.pop("daemon", None)
        else:
            block[key] = value

    update(_mutate)


# --------------------------------------------------------------------------- #
# briefing FAQ
# --------------------------------------------------------------------------- #
def briefing_faq(doc: Optional[dict] = None) -> List[dict]:
    """Return legacy global FAQ entries for one-time daemon import."""
    doc = load() if doc is None else doc
    block = doc.get("briefing")
    rows = block.get("faq") if isinstance(block, dict) else None
    # Accept the original single-entry shape while reading so upgrading the
    # setting does not discard an FAQ that was already configured.
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        return []
    out = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        question = str(row.get("question") or "").strip()
        answer = str(row.get("answer") or "").strip()
        if question:
            out.append({
                "id": str(row.get("id") or f"faq-{index + 1}"),
                "question": question,
                "answer": answer,
                "enabled": row.get("enabled", True) is not False,
            })
    return out


def set_briefing_faq(rows: List[dict]) -> List[dict]:
    """Replace the briefing FAQ after validating its persisted shape."""
    clean = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        question = str(row.get("question") or "").strip()
        answer = str(row.get("answer") or "").strip()
        if not question:
            continue
        clean.append({
            "id": str(row.get("id") or uuid.uuid4()),
            "question": question,
            "answer": answer,
            "enabled": row.get("enabled", True) is not False,
        })

    def _mutate(doc: dict) -> None:
        block = doc.get("briefing")
        if not isinstance(block, dict):
            block = {}
            doc["briefing"] = block
        if clean:
            block["faq"] = clean
        else:
            block.pop("faq", None)
            if not block:
                doc.pop("briefing", None)

    update(_mutate)
    return clean


# --------------------------------------------------------------------------- #
# rag — the embedding/reranker endpoint behind semantic search
# --------------------------------------------------------------------------- #
#: Defaults for the top-level ``rag`` block. ``dimensions`` 0 keeps the model's
#: own width; ``batch`` is how many texts one embeddings call carries (the
#: endpoint measured at ~1000 tokens/s, so a batch of 16 board issues is a
#: 10-15 s request); ``candidates`` is how many vector hits feed the reranker
#: and ``rerank_top`` how many of those it is asked to score (about 0.2-0.35 s
#: per document on the measured endpoint, so this bounds a search's latency).
#: ``watch_interval`` is how often (seconds) the daemon stats each known
#: board's ``.beads/beads.db`` / ``issues.jsonl`` for a write it did not make
#: itself (``claunch beads …`` runs ``br`` directly); 0 turns that watcher off.
RAG_DEFAULTS = {
    "source": "custom",
    "profile": "",
    "base_url": "",
    "api_key": "",
    "embedding_model": "",
    "rerank_model": "",
    "verify_tls": True,
    "root_serving": False,
    #: Whether the unified corpus asks each board's ``bd show`` for the issue
    #: comments, so a comment becomes a search passage of its own
    #: (claunch-cfvwg.5, user decision d-enable = on). ``bd`` omits comments
    #: unless ``--include-comments`` is given. On by default; turning it off
    #: restores the pre-switch corpus without a code change. The corpus reads
    #: it on every pass; no other ``bd show`` caller does.
    "index_comments": True,
    "dimensions": 0,
    "timeout": 120.0,
    "batch": 16,
    "candidates": 40,
    "rerank_top": 12,
    "watch_interval": 30.0,
    #: Embedding requests a sliding window of five minutes may carry (0 =
    #: unlimited). Document backfills are the burst this bounds -- a full
    #: first index is hundreds of calls -- while interactive query
    #: embeddings are metered but never delayed by it.
    "rate_limit": 120,
    #: The preset id the block points at, or "" for the block's own
    #: connection (the pre-preset behavior).
    "preset": "",
    #: Derived, never read from the file: the identity key the vector
    #: stores are kept under (see :func:`rag_model_key_slug`).
    "model_key": "",
    #: Derived, never read from the file: the collection a preset points at.
    #: A preset names one with its own ``db`` field; without one this is the
    #: preset's ``model_key``, which is the pre-``db`` behavior. Keeping the
    #: two apart lets a preset be renamed, or its model swapped, without
    #: moving its vectors (claunch-fhs7f.1).
    "db": "",
    #: Derived, never read from the file: why ``source: profile`` resolved
    #: to no endpoint (empty when it did, or when the source is ``custom``).
    "profile_error": "",
    #: Derived, never read from the file: the provider whose request-header
    #: rules (``session_header``, ``anthropic_auth_header``) this call follows.
    #: Set for ``source: profile`` only — a typed endpoint belongs to no
    #: provider entry, so no rule applies to it.
    "provider": "",
}


#: Which keys belong to one connection path rather than to the feature as a
#: whole. ``source`` at the block root picks the row in force; each row keeps
#: its own endpoint and models, so switching the radio button does not
#: overwrite the other path's model names (claunch-pxxn4). ``embedding_model``
#: and ``rerank_model`` appear in both rows on purpose: that pair is the thing
#: the two paths most often disagree about (a local oMLX model id and a
#: provider's model id are different strings).
RAG_SOURCE_FIELDS = {
    "custom": ("base_url", "api_key", "embedding_model", "rerank_model"),
    "profile": ("profile", "embedding_model", "rerank_model"),
}


#: A rag preset's name. Lowercase alphanumerics and hyphens, short enough
#: for a select -- the same shape :data:`claude_launcher.daemon.briefing.PRESET_ID_RE`
#: uses for the briefing backend presets.
RAG_PRESET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")

#: Most presets one block may hold. A picker, not a collection.
RAG_MAX_PRESETS = 20

#: The fields a rag preset carries. Block-level knobs (``verify_tls``,
#: ``dimensions``, ``timeout``, ``batch``, ``candidates``, ``rerank_top``,
#: ``watch_interval``, ``rate_limit``) stay on the block: switching a preset
#: changes which backend answers, and must not quietly change how a call is
#: made or how fast backfills may run. ``model_key`` is the identity the
#: vector stores are kept under; empty means "derive it from
#: ``embedding_model``" -- set it explicitly when two presets reach the same
#: real model through different providers or name aliases and should share
#: one store (claunch-7m5v8). ``db`` names the collection directly and wins
#: over ``model_key`` when set: a preset can then change model or be renamed
#: and still read the vectors it already has (claunch-fhs7f.1).
RAG_PRESET_FIELDS = (
    "source", "profile", "base_url", "api_key",
    "embedding_model", "rerank_model", "model_key", "db",
)

#: A model key stays short enough for a directory name.
RAG_MODEL_KEY_MAX = 48


def rag_model_key_slug(name: str) -> str:
    """The store-identity slug for a model name.

    Model ids arrive as free text (``qwen/qwen3-embedding-8b``, ``bge-m3``,
    ``jina-embeddings-v4 (prod)``); the vector store's directory needs one
    stable, filename-safe form. Lowercase, every run of other characters a
    hyphen, trimmed and capped. Returns ``""`` when nothing usable remains.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")
    return slug[:RAG_MODEL_KEY_MAX]


def clean_rag_preset(raw: object) -> Optional[dict]:
    """One saved preset as a well-shaped dict, or ``None`` when unusable.

    A preset with no id, an id that is not a preset name, or not one of the
    known fields at all is dropped: a corrupt entry must cost its own row,
    not the picker. Values are stripped strings, and an absent one is
    simply absent. ``source`` is ``"profile"`` only when it says so.
    ``root_serving`` is the one boolean: true only when the stored row
    says exactly that (claunch-rag-preset-always-hn5bc.1). ``db`` is stored
    as a store slug, the same shape :func:`rag_model_key_slug` gives a
    model name, because it becomes a directory name (claunch-fhs7f.1).

    ``renamed_from`` is a **save-time hint, not a stored field**: the card
    sets a preset's id and puts the old one here, and the caller uses it to
    carry the saved secret over. Callers must drop it before writing the row
    back -- a stored ``renamed_from`` would claim the row was just renamed.
    """
    if not isinstance(raw, dict):
        return None
    preset_id = str(raw.get("id") or "").strip()
    if not RAG_PRESET_ID_RE.match(preset_id):
        return None
    out: dict = {"id": preset_id}
    renamed_from = str(raw.get("renamed_from") or "").strip()
    if renamed_from and renamed_from != preset_id and RAG_PRESET_ID_RE.match(renamed_from):
        out["renamed_from"] = renamed_from
    if raw.get("root_serving") is True:
        out["root_serving"] = True
    for field in RAG_PRESET_FIELDS:
        value = str(raw.get(field) or "").strip()
        if not value:
            continue
        if field == "source":
            # case-insensitive, and anything that is not "profile" reads as
            # the custom connection anyway -- keep only what is meaningful
            if value.lower() == "profile":
                out[field] = "profile"
            continue
        if field == "db":
            # A directory name: refuse anything that slugs to nothing rather
            # than keeping a value the path builder cannot use.
            slug = rag_model_key_slug(value)
            if slug:
                out[field] = slug
            continue
        out[field] = value
    return out


def _rag_preset_rows(raw_list: object) -> List[dict]:
    """Clean presets in stored order, duplicates dropped after the first.

    The picker addresses a preset by its id, so a second row with the same
    id would be unreachable and the active pointer ambiguous.
    """
    if not isinstance(raw_list, list):
        return []
    out: List[dict] = []
    seen = set()
    for raw in raw_list:
        preset = clean_rag_preset(raw)
        if preset is None or preset["id"] in seen:
            continue
        seen.add(preset["id"])
        out.append(preset)
    return out


def rag_presets(doc: Optional[dict] = None) -> List[dict]:
    """Every saved ``rag`` preset, in stored order, cleaned."""
    doc = load() if doc is None else doc
    block = doc.get("rag")
    if not isinstance(block, dict):
        return []
    return _rag_preset_rows(block.get("presets"))


def rag_active_preset(doc: Optional[dict] = None) -> str:
    """The preset id the block points at, or ``""`` for the block's own rows.

    A pointer that names no saved preset resolves to ``""`` rather than
    failing: the row it named was deleted or hand-renamed, and the reader's
    job is to show the fallback plainly beside the fields it fell back to.
    """
    doc = load() if doc is None else doc
    block = doc.get("rag")
    if not isinstance(block, dict):
        return ""
    wanted = str(block.get("preset") or "").strip()
    if not wanted:
        return ""
    return wanted if any(p["id"] == wanted for p in rag_presets(doc)) else ""


def rag_migrate_legacy_preset(doc: dict) -> Optional[dict]:
    """The preset pointer every card session resolves to, creating it if needed.

    The card is preset-only (claunch-rag-preset-always-hn5bc): there is no
    "direct rows" mode left to fall back to, so a block whose pointer resolves
    to nothing is migrated on the spot. Three cases, all of them idempotent —
    a block with a resolving pointer is returned unchanged:

    · Pointer empty, legacy rows carry a usable connection — wrap them into a
      new preset named after the embedding model (``qwen3-embedding-8b``) and
      point at it. This is the promised backfill of the pre-preset settings;
      an id that is taken gets a ``-2`` suffix rather than clobbering.
    · Pointer empty, presets exist but the rows carry nothing — point at the
      first preset. With no direct mode left, a dangling pointer would leave
      the card with nothing editable, and the first row is the visible,
      predictable choice.
    · Nothing configured anywhere — leave the block alone; the card offers
      the empty fields as a draft for the first preset.

    Returns a new document when the migration wrote something, else ``None``.
    The caller persists it (``public_settings`` does, on its read).
    """
    block = doc.get("rag")
    if not isinstance(block, dict):
        return None
    if rag_active_preset(doc):
        return None
    rows = rag_source_rows(block)
    presets = _rag_preset_rows(block.get("presets"))
    source = "profile" if block.get("source") == "profile" else "custom"
    row = rows[source]
    legacy_model = str(row.get("embedding_model") or "").strip()
    legacy_connected = bool(legacy_model) and bool(
        row.get("profile") if source == "profile" else row.get("base_url")
    )
    out = dict(doc)
    out_block = dict(block)
    if legacy_connected:
        base = rag_model_key_slug(legacy_model) or "preset"
        taken = {p["id"] for p in presets}
        preset_id = base
        n = 2
        while preset_id in taken:
            preset_id = f"{base}-{n}"
            n += 1
        preset: dict = {"id": preset_id, "source": source, "embedding_model": legacy_model}
        for key in ("profile", "base_url", "api_key", "rerank_model"):
            value = str(row.get(key) or "").strip()
            if value:
                preset[key] = value
        # The /v1 opt-out travels with the connection it describes: a
        # hand-set legacy root_serving flag must land on the minted preset,
        # or the preset branch would read a row without it and the
        # correction would quietly break the endpoint again
        # (claunch-rag-preset-always-hn5bc.1).
        if block.get("root_serving") is True and source == "custom":
            preset["root_serving"] = True
        out_block["presets"] = presets + [preset]
        out_block["preset"] = preset_id
    elif presets:
        out_block["preset"] = presets[0]["id"]
    else:
        return None
    out["rag"] = out_block
    return out


def rag_normalize_base_url(url: str, root_serving: bool = False) -> str:
    """The address embedding and rerank calls actually use.

    The OpenAI-compatible root is the ``/v1`` root — ``/embeddings`` and
    ``/rerank`` hang off it — but readers type the bare host as often as the
    versioned root, and a bare host answers the protocol paths with 404
    (measured live: oMLX with ``https://host`` set, selftest failing with
    404 on ``/embeddings``, claunch-rag-preset-always-hn5bc). Appending
    ``/v1`` when the path does not already end in a version segment turns
    both spellings into one call. The stored value keeps what the reader
    typed; this shapes only the request target.

    A root-serving endpoint — TEI (Text Embeddings Inference) spells
    ``/embeddings`` at the host root, so ``<host>/v1/embeddings`` does not
    exist — opts out explicitly with ``root_serving`` (the preset row's
    flag, or the legacy block's). The flag is the escape spelling the /v1
    correction would otherwise leave no way to say
    (claunch-rag-preset-always-hn5bc.1): set, the bare host is the call
    target with nothing appended.
    """
    url = str(url or "").strip()
    if not url:
        return ""
    trimmed = url.rstrip("/")
    if root_serving:
        return trimmed
    path = urlsplit(trimmed).path or ""
    if re.search(r"/v\d+$", path):
        return trimmed
    return f"{trimmed}/v1"


def rag_source_rows(block: dict) -> Dict[str, dict]:
    """Both connection paths as the file holds them, every field present.

    A block written before the paths were stored apart keeps one set of values
    for both — that is what it meant then, and reading it that way is the
    migration: the first save writes ``sources`` and from then on each row is
    its own. ``sources`` being present but a row missing is not the legacy
    case: it means that path has nothing stored yet, and its fields read empty
    rather than borrowing the other path's values.
    """
    block = block if isinstance(block, dict) else {}
    stored = block.get("sources")
    if not isinstance(stored, dict):
        return {
            source: {key: block.get(key, "") for key in keys}
            for source, keys in RAG_SOURCE_FIELDS.items()
        }
    rows = {}
    for source, keys in RAG_SOURCE_FIELDS.items():
        row = stored.get(source)
        row = row if isinstance(row, dict) else {}
        rows[source] = {key: row.get(key, "") for key in keys}
    return rows


def rag_config(doc: Optional[dict] = None) -> dict:
    """The effective ``rag`` settings (missing keys filled with defaults).

    Shape-tolerant like :func:`daemon_config`: the file is hand-edited, so a
    missing or malformed block is the disabled default, not an error. The
    api key may come from ``CLAUNCH_RAG_API_KEY`` instead of the file, the
    same arrangement the relay token has, so a synced config need not carry
    it. It never leaves this dict except as an ``Authorization`` header.

    ``source`` picks which row of ``sources`` is in force. ``custom`` reads the
    typed endpoint (a local server entered directly). ``profile`` reads the
    named profile's backend instead -- its provider's ``endpoints.openai`` and
    the key that reaches it (:func:`rag_profile_backend`). Both rows keep
    their own ``embedding_model``/``rerank_model``, and the row not in force
    is left untouched on save, so switching back is one choice rather than
    retyping model ids (claunch-pxxn4). A block written before the rows were
    stored apart has one set of values for both and reads that way
    (:func:`rag_source_rows`); a block written before ``source`` existed has
    none and reads as ``custom``. A profile that cannot be resolved is the
    not-configured case, with the reason in ``profile_error``.
    ``CLAUNCH_RAG_API_KEY`` is a key for the typed endpoint and so applies to
    ``custom`` only.

    ``preset`` names one row of ``presets``: a saved connection (endpoint,
    key, models) under an id, switchable without retyping. While it names a
    saved preset, that preset's fields are the connection in force and
    ``source``/``sources`` are kept only as the fallback for an empty or
    dangling pointer. Each preset may carry a ``model_key`` -- the identity
    the vector stores are kept under. Two presets that reach the same real
    model through different providers or name aliases share one store by
    sharing one ``model_key``, so switching between them costs no
    re-embedding; a preset without one derives the key from its
    ``embedding_model`` (claunch-7m5v8). ``model_key`` is derived, never read
    from the file.

    ``rate_limit`` caps the embedding requests a five-minute window may
    carry (0 = unlimited); it paces document backfills, never query
    embeddings.

    ``provider`` is the derived provider name behind a ``profile`` source
    (empty for ``custom``), so the caller can apply that provider's request
    header rules. It is derived like ``profile_error`` and never read from
    the file.
    """
    import os

    doc = load() if doc is None else doc
    block = doc.get("rag")
    if not isinstance(block, dict):
        block = {}
    out = dict(RAG_DEFAULTS)
    # The active preset, when the block points at one that exists, owns the
    # whole connection: its ``source`` says where the endpoint and key come
    # from and its fields replace the legacy source/sources rows. A pointer
    # that names nothing (deleted, hand-renamed) is the pre-preset behavior
    # with ``preset`` read back as "", so the fallback is visible beside the
    # fields it fell back to (the same rule briefing's active_preset uses).
    preset_row = None
    wanted = str(block.get("preset") or "").strip()
    if wanted:
        for candidate in _rag_preset_rows(block.get("presets")):
            if candidate["id"] == wanted:
                preset_row = candidate
                break
    out["preset"] = preset_row["id"] if preset_row is not None else ""
    if preset_row is not None:
        out["source"] = "profile" if preset_row.get("source") == "profile" else "custom"
        for key in ("profile", "base_url", "api_key", "embedding_model", "rerank_model"):
            out[key] = str(preset_row.get(key) or "").strip()
        given = str(preset_row.get("model_key") or "").strip()
        out["model_key"] = rag_model_key_slug(given or out["embedding_model"])
        # The collection this preset reads and writes. ``db`` on the row wins;
        # otherwise it is the model identity, which is what every preset
        # written before ``db`` existed meant (claunch-fhs7f.1).
        out["db"] = rag_model_key_slug(str(preset_row.get("db") or "")) or out["model_key"]
    else:
        out["source"] = "profile" if block.get("source") == "profile" else "custom"
        rows = rag_source_rows(block)
        for key in ("profile", "base_url", "api_key", "embedding_model", "rerank_model"):
            source = "profile" if key == "profile" else out["source"]
            out[key] = str(rows[source].get(key) or "").strip()
        out["model_key"] = ""
        out["db"] = ""
    out["profile_error"] = ""
    # The /v1 correction's opt-out (claunch-rag-preset-always-hn5bc.1): a
    # root-serving endpoint (TEI) says so on the preset row in force, or on
    # the legacy block when no preset resolves.
    out["root_serving"] = (
        preset_row.get("root_serving") is True
        if preset_row is not None
        else block.get("root_serving") is True
    )
    if out["source"] == "profile":
        out["base_url"], out["api_key"], out["provider"] = "", "", ""
        if not out["profile"]:
            out["profile_error"] = "no profile selected"
        else:
            try:
                out["base_url"], out["api_key"], out["provider"] = rag_profile_backend(
                    out["profile"], doc
                )
            except ValueError as exc:
                out["profile_error"] = str(exc)
    else:
        env_key = os.environ.get("CLAUNCH_RAG_API_KEY")  # mcp-env: process-global launcher configuration, one value per process
        if env_key:
            out["api_key"] = env_key.strip()
        # Call shape, not stored shape: a bare-host address gets its /v1
        # root here so both spellings reach the same protocol paths, unless
        # the row opted out as root-serving.
        out["base_url"] = rag_normalize_base_url(out["base_url"], out["root_serving"])
    out["verify_tls"] = block.get("verify_tls", True) is not False
    # The comment switch reads the same way: only an explicit ``false`` turns
    # it off, so a hand-written "no" or a typo is the default (on) rather
    # than a silent opt-out that would empty the comment corpus.
    out["index_comments"] = block.get("index_comments", True) is not False
    for key in ("dimensions", "batch", "candidates", "rerank_top"):
        try:
            value = int(block.get(key) if block.get(key) is not None else RAG_DEFAULTS[key])
        except (TypeError, ValueError):
            value = RAG_DEFAULTS[key]
        out[key] = max(0, value) if key == "dimensions" else max(1, value)
    try:
        out["timeout"] = float(block.get("timeout") or RAG_DEFAULTS["timeout"])
    except (TypeError, ValueError):
        out["timeout"] = RAG_DEFAULTS["timeout"]
    # 0 is a real answer here (watcher off), so only a missing or malformed
    # value falls back to the default.
    try:
        raw = block.get("watch_interval")
        out["watch_interval"] = max(
            0.0, float(RAG_DEFAULTS["watch_interval"] if raw is None else raw)
        )
    except (TypeError, ValueError):
        out["watch_interval"] = RAG_DEFAULTS["watch_interval"]
    # 0 means "no cap": a private endpoint may be able to take a full
    # backfill as fast as the daemon can send it.
    try:
        raw = block.get("rate_limit")
        out["rate_limit"] = max(
            0, int(RAG_DEFAULTS["rate_limit"] if raw is None else raw)
        )
    except (TypeError, ValueError):
        out["rate_limit"] = RAG_DEFAULTS["rate_limit"]
    return out


def rag_profile_backend(
    name: str, doc: Optional[dict] = None
) -> Tuple[str, str, str]:
    """``(base_url, api_key, provider)`` for semantic search through profile ``name``.

    The same resolution the Observer and the session briefing perform: the
    profile's provider records the OpenAI-compatible endpoint, and the key is
    the launcher-managed token first, the provider's ``api_key`` second. The
    base URL is the ``/v1`` root (a Chat Completions URL recorded there is cut
    back to it) because ``/embeddings`` and ``/rerank`` hang off it. Raises
    ``ValueError`` with a message that names no secret.

    ``provider`` is the effective provider name, reported so the call can
    follow the request-header rules that provider declares
    (:func:`routing.apply_session_header`, :func:`routing.apply_anthropic_auth`)
    the way a harness behind the shim does — the daemon's own embedding calls
    reach the same upstream with no shim in their path.
    """
    from . import lineage, profile as profile_mod, provider_spec, providers

    doc = load() if doc is None else doc
    try:
        prof = profile_mod.require_selector(name)
        spec = providers.spec_for(prof, doc=doc)
        base = provider_spec.openai_urls(spec.endpoint("openai") or "").base_url
    except (profile_mod.ProfileError, providers.ProviderError, provider_spec.SpecError) as exc:
        raise ValueError(str(exc)) from exc
    if not base:
        raise ValueError(
            f"profile {prof.name!r} has no OpenAI-compatible endpoint "
            f"(set providers.<provider>.endpoints.openai)"
        )
    return (
        base,
        str(lineage.stored_auth_token(prof) or spec.api_key or ""),
        providers.resolve_name(prof, doc),
    )


def rag_configured(cfg: dict) -> bool:
    """Whether search is on: base_url, embedding_model and api_key all present."""
    return bool(cfg.get("base_url") and cfg.get("embedding_model") and cfg.get("api_key"))


def harnesses(doc: Optional[dict] = None) -> Dict[str, dict]:
    """User-defined harnesses (``claude`` is built-in and need not be listed)."""
    doc = load() if doc is None else doc
    section = doc.get("harnesses")
    if not isinstance(section, dict):
        return {}
    return {str(k): v for k, v in section.items() if isinstance(v, dict)}


# --------------------------------------------------------------------------- #
# template section
# --------------------------------------------------------------------------- #
def template_block(doc: Optional[dict] = None) -> dict:
    """The whole live ``template`` block (``{}`` if absent)."""
    doc = load() if doc is None else doc
    tmpl = doc.get("template")
    return dict(tmpl) if isinstance(tmpl, dict) else {}


def template_env(doc: Optional[dict] = None) -> Dict[str, str]:
    """The template's common env, applied under every profile (``template.env``).

    A key written with no value has nothing below it to clear and is left out.
    """
    doc = load() if doc is None else doc
    tmpl = doc.get("template")
    block = tmpl.get("env") if isinstance(tmpl, dict) else None
    if not isinstance(block, dict):
        return {}
    return {str(k): str(v) for k, v in block.items() if v is not None}


def set_template_env(env: Dict[str, str]) -> None:
    def _mutate(doc: dict) -> None:
        tmpl = doc.get("template")
        if not isinstance(tmpl, dict):
            tmpl = {}
            doc["template"] = tmpl
        tmpl["env"] = {str(k): str(v) for k, v in env.items()}

    update(_mutate)


# --------------------------------------------------------------------------- #
# shared section
# --------------------------------------------------------------------------- #
#: The ``shared`` block: harness-global state that a profile keeps in its own
#: ``CLAUDE_CONFIG_DIR`` and therefore holds one copy of per profile. Declared
#: once here, converged onto every profile by :mod:`plugins`.
SHARED_KEYS = ("marketplaces", "plugins", "settings")

#: ``settings.json`` keys claunch converges unless the file says otherwise.
#:
#: ``permissions.defaultMode`` is here because a profile *is* the file Claude
#: Code reads it from (``$CLAUDE_CONFIG_DIR/settings.json`` is user scope, the
#: only scope where ``auto`` and ``bypassPermissions`` take effect at all), and
#: because the alternative default is expensive in exactly the place this
#: project runs: a profile with no value asks before *every* tool call, so an
#: agent session spends its round answering prompts. ``seed`` copies the
#: global ``settings.json`` at creation time, which gives a new profile
#: whatever that file happens to say and nothing at all when there is none --
#: profiles created before the value was set, or seeded from a different
#: source, stay on the asking default with nothing reporting it.
#:
#: ``auto`` is the mode this project's own sessions run in: a classifier
#: approves what it can and defers the rest, rather than ``bypassPermissions``
#: (no prompts at all, but refused outright in sessions where Claude Code
#: declines the mode). A profile that should keep asking declares
#: ``"default"``; ``claunch shared --unset permissions.defaultMode`` returns it
#: to this.
SHARED_SETTINGS_DEFAULTS: Dict[str, object] = {
    "permissions.defaultMode": "auto",
}


def shared(doc: Optional[dict] = None) -> dict:
    """The ``shared`` block (``{}`` if absent or malformed)."""
    doc = load() if doc is None else doc
    section = doc.get("shared")
    return section if isinstance(section, dict) else {}


def _shared_list(key: str, doc: Optional[dict]) -> List[str]:
    block = shared(doc).get(key)
    if not isinstance(block, list):
        return []
    return [str(item) for item in block if str(item).strip()]


def shared_marketplaces(doc: Optional[dict] = None) -> List[str]:
    """Marketplace sources every profile should know (URL, path or ``owner/repo``)."""
    return _shared_list("marketplaces", doc)


def shared_plugins(doc: Optional[dict] = None) -> List[str]:
    """Plugin ids (``plugin@marketplace``) every profile should have installed."""
    return _shared_list("plugins", doc)


def shared_settings(doc: Optional[dict] = None) -> Dict[str, object]:
    """The ``settings.json`` keys the FILE declares (e.g. ``outputStyle``).

    This is the declaration as written, not the effective set: a key claunch
    ships a default for but nobody declared is absent here (see
    :func:`effective_shared_settings`). The distinction matters because this
    mapping is what ``claunch shared`` writes back — materializing a default
    into the user's file as a side effect of an unrelated edit would record a
    decision they did not make.
    """
    block = shared(doc).get("settings")
    return {str(k): v for k, v in block.items()} if isinstance(block, dict) else {}


def effective_shared_settings(doc: Optional[dict] = None) -> Dict[str, object]:
    """``settings.json`` keys every Claude Code profile should carry.

    :data:`SHARED_SETTINGS_DEFAULTS` merged under the file's declaration, the
    same shape as :func:`daemon_config`. This is what convergence reads: a
    declared key replaces the default (including with a value that switches
    the feature off), and ``claunch shared --unset`` returns the key to it.
    """
    return {**SHARED_SETTINGS_DEFAULTS, **shared_settings(doc)}


def profile_settings(name: str, doc: Optional[dict] = None) -> Dict[str, object]:
    """Native settings declared for this profile only, without parent inheritance."""
    block = profile_entry(name, doc).get("settings")
    return dict(block) if isinstance(block, dict) else {}


def effective_profile_settings(name: str, doc: Optional[dict] = None) -> Dict[str, object]:
    """Profile declarations take precedence over shared and packaged defaults."""
    doc = load() if doc is None else doc
    return {**effective_shared_settings(doc), **profile_settings(name, doc)}


def set_profile_setting(name: str, key: str, value) -> None:
    """Set one native setting; None removes the override and restores sharing."""
    def _mutate(doc: dict) -> None:
        entry = _writable_entry(doc, name)
        values = profile_settings(name, doc)
        if value is None:
            values.pop(key, None)
        else:
            values[key] = value
        if values:
            entry["settings"] = values
        else:
            entry.pop("settings", None)

    update(_mutate)


def set_shared_field(key: str, value) -> None:
    """Set (or, when ``value`` is empty, clear) one key of the ``shared`` block."""
    if key not in SHARED_KEYS:
        raise StoreError(f"unknown shared key {key!r} (known: {', '.join(SHARED_KEYS)})")

    def _mutate(doc: dict) -> None:
        section = doc.get("shared")
        if not isinstance(section, dict):
            section = {}
            doc["shared"] = section
        if value in (None, "", [], {}):
            section.pop(key, None)
        else:
            section[key] = value
        if not section:
            doc.pop("shared", None)

    update(_mutate)
