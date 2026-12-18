"""Filesystem locations for daemon runtime state.

Everything machine-local the daemon needs (its address file, auth token, lock,
session definitions, per-session logs) lives under ``<launcher home>/daemon/``.
None of this belongs in ``~/.claude-launcher/.claunch.yaml`` — that file is synced between
machines and holds *settings*, while these are per-machine *runtime state*.

Named instances (tmux ``-L`` style): setting ``CLAUNCH_DAEMON=<name>`` (or
``claunch -L <name>``) selects a separate daemon *instance* whose entire
runtime state lives under ``<launcher home>/daemons/<name>/`` — its own
address file, token, singleton lock, sessions and meshes. Instances are fully
independent servers; the default (unnamed) instance keeps the classic
``daemon/`` directory, so existing setups are untouched.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional

from .. import config

#: Selects the daemon instance, tmux's ``-L socket-name`` analog. Empty/unset
#: means the default instance.
INSTANCE_ENV = "CLAUNCH_DAEMON"

#: Set by :mod:`instance_manifest` when an instance's manifest moved the
#: launcher home: the home it replaced, which is where every instance's state
#: directory (and manifest) lives.
INSTANCE_BASE_ENV = "CLAUNCH_INSTANCE_BASE"

_INSTANCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

#: The default (unnamed) instance's id wherever a daemon has to be named: the
#: ``@<daemon>`` of a cflow2 run slot (``s15@main``, claunch-9jmdz). Reserved,
#: so no named instance can take it. Every other place reads this constant.
DEFAULT_INSTANCE_ID = "main"

#: Names that look like the default daemon but are not its id. ``-L default``
#: used to create a separate named instance beside the real default one
#: (claunch-xliqf), so it is refused with a pointer to ``main`` instead.
_RESERVED_NAMES = ("default",)


def validate_instance(name: str) -> str:
    """Return ``name`` if it is a safe instance name, else raise ValueError.

    The name becomes a directory component, so anything that could traverse
    (separators, leading dots) or confuse tooling is rejected outright.
    """
    if not _INSTANCE_RE.match(name):
        raise ValueError(
            f"bad daemon instance name {name!r} (use letters, digits, '-', '_', "
            "'.'; must start with a letter or digit, max 64 chars)"
        )
    if name == DEFAULT_INSTANCE_ID:
        raise ValueError(
            f"bad daemon instance name {name!r}: it is the default daemon's id "
            f"(-L {DEFAULT_INSTANCE_ID} or no -L selects the default daemon; "
            f"no named instance can take its id)"
        )
    if name in _RESERVED_NAMES:
        raise ValueError(
            f"bad daemon instance name {name!r}: the default daemon's id is "
            f"{DEFAULT_INSTANCE_ID!r} (use -L {DEFAULT_INSTANCE_ID} or drop -L)"
        )
    return name


def select_instance(name: str) -> str:
    """The instance a ``-L``/``--name``/``CLAUNCH_DAEMON`` value selects:
    ``''`` (the default instance) for :data:`DEFAULT_INSTANCE_ID`, else the
    validated name. So ``claunch -L main run`` is ``claunch run``."""
    name = name.strip()
    if not name or name == DEFAULT_INSTANCE_ID:
        return ""
    return validate_instance(name)


def instance() -> str:
    """The active daemon instance name ('' = the default instance)."""
    return select_instance(os.environ.get(INSTANCE_ENV, ""))  # mcp-env: process-global daemon instance, one per process


def instance_id(name: Optional[str] = None) -> str:
    """The id of instance ``name`` (default: the active one):
    :data:`DEFAULT_INSTANCE_ID` for the default instance, else its name."""
    if name is None:
        name = instance()
    return name or DEFAULT_INSTANCE_ID


def base_home() -> Path:
    """The launcher home instances are anchored in.

    Normally :func:`config.launcher_home`. When an instance manifest gave the
    instance its own home (``home:`` in ``instance.yaml``), the home that was
    in effect before it -- so named instances' state and manifests stay in one
    place however many homes the instances use.
    """
    base = os.environ.get(INSTANCE_BASE_ENV, "").strip()  # mcp-env: process-global daemon instance, one per process
    return config.guard_home(Path(base)) if base else config.launcher_home()


def known_instances() -> list:
    """Every instance with runtime state on disk: ``''`` (the default) first
    when its directory exists, then named instances sorted.

    "Known" means a state directory exists — not that a server is running;
    callers who care probe each instance's ``daemon.json``/health themselves.
    """
    names = []
    if (base_home() / "daemon").is_dir():
        names.append("")
    root = base_home() / "daemons"
    if root.is_dir():
        names.extend(sorted(
            p.name for p in root.iterdir()
            if p.is_dir() and _INSTANCE_RE.match(p.name)
            and p.name != DEFAULT_INSTANCE_ID and p.name not in _RESERVED_NAMES
        ))
    return names


def daemon_dir() -> Path:
    """Root for this instance's runtime state (``~/.claude-launcher/daemon``,
    or ``~/.claude-launcher/daemons/<name>`` for a named instance)."""
    name = instance()
    if name:
        return base_home() / "daemons" / name
    return config.launcher_home() / "daemon"


def daemon_json() -> Path:
    """Address/identity file written by a running daemon (pid, host, port)."""
    return daemon_dir() / "daemon.json"


def token_file() -> Path:
    """The API auth token (created on first daemon start, ``0600``)."""
    return daemon_dir() / "token"


def lock_file() -> Path:
    """Singleton lock taken by the daemon process for its lifetime."""
    return daemon_dir() / "daemon.lock"


def log_file() -> Path:
    """The daemon's own log (also receives the detached process's stderr)."""
    return daemon_dir() / "daemon.log"


def ptyhost_dir() -> Path:
    """The PTY host's socket, token, pid and log (claunch-xnnct)."""
    return daemon_dir() / "ptyhost"


def cflow2_package_dir() -> Path:
    """The daemon's copy of the package's v2 workflows, taken at its start
    (``cflow2.layers.pin_package``, claunch-nzrdb)."""
    return daemon_dir() / "cflow2-package"


def sessions_json() -> Path:
    """Legacy JSON registry of session definitions.

    Superseded by :func:`sessions_db`; kept only so a daemon that predates the
    database can hand its records over on first start (see
    :meth:`db.SessionStore.migrate_from_json`). Nothing writes it any more.
    """
    return daemon_dir() / "sessions.json"


def sessions_db() -> Path:
    """SQLite registry of session definitions (for listing and restore).

    The durable replacement for :func:`sessions_json`: one row per session,
    each write a transaction, so a torn or empty file can no longer take the
    whole fleet with it (see :mod:`claude_launcher.daemon.db`)."""
    return daemon_dir() / "sessions.db"


def vm_presets_json() -> Path:
    """The VM presets (``daemon/vm_presets.py``): metadata of the stopped tart
    copies a new VM can be cloned from."""
    return daemon_dir() / "vm-presets.json"


def vm_json() -> Path:
    """The VM registry (``daemon/vmhub.py``): records, grants and slot state."""
    return daemon_dir() / "vms.json"


def briefings_json() -> Path:
    """The old fleet-wide briefing cache; read once to migrate it into
    per-session ``sessions/<name>/briefing.json`` files (daemon.briefing)."""
    return daemon_dir() / "briefings.json"


def briefing_faq_json() -> Path:
    """User-defined briefing questions for this daemon instance."""
    return daemon_dir() / "briefing-faq.json"


def shared_reads_dir() -> Path:
    """The prebuilt answers the daemon keeps between processes
    (daemon/shared_reads.py): one file per warmed key, rewritten by the
    builder after every build, discarded when a restart cannot use it."""
    return daemon_dir() / "shared-reads"


def rag_dir() -> Path:
    """Vector indexes behind semantic search (daemon/rag.py): one file per
    corpus, machine-local derived data that a reindex rebuilds from the
    board and the session registry."""
    return daemon_dir() / "rag"


def prompt_presets_json() -> Path:
    """User-defined session-footer prompt presets for this daemon instance."""
    return daemon_dir() / "prompt-presets.json"


def status_checks_json() -> Path:
    """User-defined Y/N status checks and per-session agent reports."""
    return daemon_dir() / "status-checks.json"


def session_progress_json() -> Path:
    """What each session last published about its progress (daemon/progress.py)."""
    return daemon_dir() / "session-progress.json"


def sessions_root() -> Path:
    """The directory every session's own directory lives under.

    A reader that has no session name in hand -- the report timer clock's
    ledger scan (daemon/agent_timers.py) is one -- walks this rather than
    repeating the ``sessions/<name>`` layout that :func:`session_dir` owns.
    """
    return daemon_dir() / "sessions"


def session_dir(name: str) -> Path:
    """Per-session directory holding its raw output log and metadata."""
    return sessions_root() / name


def sessions_trash_root() -> Path:
    """Where an archived session's directory is moved before it is deleted.

    Archive renames ``sessions/<name>`` here on the event loop (one rename on
    the same file system) and deletes the moved tree on a worker thread
    (claunch-4p0st.1.1.1). It sits beside :func:`sessions_root` rather than
    inside it, so the readers that walk that root do not take a moved tree
    for a session.
    """
    return daemon_dir() / "sessions-trash"


def session_log(name: str) -> Path:
    """Append-only raw PTY output log for a session."""
    return session_dir(name) / "output.log"


def session_scratch_dir(name: str) -> Path:
    """Where a session writes its own intermediate files.

    Git Bash's ``/tmp`` is not per session on this platform: it resolves to
    the one machine-wide Temp directory, which ``TMP`` and ``TEMP`` name too.
    Two sessions that choose the same file name there overwrite each other
    with no error and no warning, and the second reader takes the first
    writer's bytes for its own. That happened -- the measurement is on
    ``claunch-shared-tmp-clobber-xjn`` -- and what is lost is not the file but
    the evidence a verdict rests on: a judgement built on overwritten values
    is wrong in a way that still reads as reasonable.

    Redirecting ``/tmp`` is not available as a fix. Running with ``TMP`` and
    ``TEMP`` pointed elsewhere still leaves ``cygpath -w /tmp`` at the
    machine-wide path, because MSYS mounts it fixed. So the prevention is a
    directory that is per session by construction: ``harness.build_command``
    exports this path as ``CLAUNCH_SCRATCH`` and ``Session.__init__`` creates
    it, which gives it the same lifetime as the session's log -- ``manager``
    removes the whole session directory when the record is cleared.
    """
    return session_dir(name) / "scratch"


def simulations_dir() -> Path:
    """World-model simulations, one directory per simulation (sim/store.py)."""
    return daemon_dir() / "simulations"


def qa_db() -> Path:
    """Questions sessions put to the user, and the user's answers
    (qa/store.py, claunch-l8vyi)."""
    return daemon_dir() / "qa.sqlite3"


def run_cache_db() -> Path:
    """What the daemon worked out about cflow2 runs -- the run index's slots
    and the definition sweep's verdicts -- kept across restarts
    (daemon/run_cache.py, claunch-l2jh0.1)."""
    return daemon_dir() / "run-cache.sqlite3"


def plan_db() -> Path:
    """Each session's plan and the user's decisions on it (plan/store.py,
    claunch-7jzp8)."""
    return daemon_dir() / "plan.sqlite3"


def plan_aggregators() -> Path:
    """Which session aggregates each project's plans (daemon/plan_api.py,
    claunch-7jzp8.3)."""
    return daemon_dir() / "plan_aggregators.json"


def work_pins() -> Path:
    """Which sessions pinned which beads issues as their interest, for the
    work board (daemon/work_pins.py, claunch-7oy1d)."""
    return daemon_dir() / "work_pins.json"


def work_favorites() -> Path:
    """The person's favorite work-board rows and event cards
    (daemon/work_favorites.py, claunch-7oy1d)."""
    return daemon_dir() / "work_favorites.json"


def wrapup_db() -> Path:
    """Wrap-up drafts sessions file for the workspace glossary, category
    tree and knowledge records, until the user confirms them
    (wrapup/store.py, claunch-ar8jn)."""
    return daemon_dir() / "wrapup.sqlite3"


def threads_db() -> Path:
    """Sub-topic conversations between the user and each session
    (threads/store.py, claunch-doj98)."""
    return daemon_dir() / "threads.sqlite3"


def megathread_db() -> Path:
    """Clusters of session threads a user writes into once, and the routing
    log behind them (megathread/store.py, claunch-v5nhp)."""
    return daemon_dir() / "megathread.sqlite3"


def notice_sync_json() -> Path:
    """What the dashboard's browsers did with each notice, shared between
    them (daemon/notice_sync.py, claunch-mfzlv)."""
    return daemon_dir() / "notice-sync.json"


def mesh_root() -> Path:
    """Root for mesh state (definitions, message logs, delivery cursors)."""
    return daemon_dir() / "mesh"


def mesh_dir(name: str) -> Path:
    """Per-mesh directory: ``mesh.json``, ``log.jsonl``, ``cursors.json``."""
    return mesh_root() / name


def reports_root() -> Path:
    """Root for session round reports — HTML a session leaves behind.

    A sibling of ``sessions/``, deliberately *not* inside it: ``clear-sessions
    --logs`` rmtree's :func:`session_dir` (see ``manager.clear``), and a report
    is the one artefact of a round that must outlive the terminal it was
    written in. The session name is only the key, not a lifetime.
    """
    return daemon_dir() / "reports"


def session_reports(name: str) -> Path:
    """Where one session's reports live: ``<daemon dir>/reports/<name>``."""
    return reports_root() / name
