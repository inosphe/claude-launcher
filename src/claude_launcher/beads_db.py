"""Which database a board is: one per workspace, named.

``claunch beads`` used to answer "where is the board" with one rule — the
repository root of the caller's directory, and ``<root>/.beads/beads.db``
under it. That rule has no way to say anything else, so three things were
true at once: a registered workspace that is not its own git repository
(``design-projection`` inside ``gds5``) had no board of its own, a workspace
with no ``.beads/`` at all had no board and its sessions were told so, and
every issue the dashboard filed went to the daemon's own directory because
that is what the create form defaults to. The fleet ended up with one board
holding every workspace's work.

So the board is now chosen by **workspace**, and a workspace's database is a
setting:

``<workspace path>/.beads/beads.db``
    The default, and the same file the old rule resolved — a workspace that
    is a git checkout keeps the board it already had, with its
    ``issues.jsonl`` tracked beside it.

``beads.boards.<name>`` in ``~/.claude-launcher/.claunch.yaml``
    An override, and it names the **database file itself** rather than a
    directory. A directory would have to be guessed at (``.beads/`` under it?
    which name inside?) and the guess would be silent; a path that must end
    in ``.db`` and must have an existing parent directory is checked before
    it is stored (:func:`check_path`).

:data:`RETIRED_DEFAULT_BOARD` (``claunch-default``) was once the board of a
directory that belongs to no registered workspace, pinned at daemon startup.
It is retired (claunch-58gv7): a directory no workspace and no checkout
claims has no board, and the repository-external board is
:data:`INBOX_BOARD`, reached by name. The name survives only so the startup
migration (:func:`retire_default_pin`) and the relay allow migration
(:func:`claude_launcher.store.migrate_inbox_allow`) can find what older
builds wrote under it.

The registry is machine-local for the same reason ``workspaces`` is: the
values are absolute paths, which mean nothing on another machine. It is
therefore deliberately absent from
:data:`claude_launcher.sync.DEFAULT_SECTIONS`.

This module is path arithmetic and one config section. It never runs ``br``
and never creates a database: :mod:`claude_launcher.cli_beads` resolves a
directory to a :class:`BoardRef` (:func:`claude_launcher.cli_beads.resolve`)
and composes the ``br`` commands, including the ``init`` that brings a
workspace's first board into being.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from . import store, workspaces

#: The retired reserved board name (claunch-58gv7). Nothing resolves to it
#: and nothing lists it; it is spelled here for the code that has to find
#: what an older build stored under it: :func:`retire_default_pin`, the relay
#: allow migration, and the serve reaper (an address record an older daemon
#: wrote under this alias).
RETIRED_DEFAULT_BOARD = "claunch-default"

#: The board that is LOCAL ONLY: it exists to hold the machine's own notes and
#: must never be handed to another machine (claunch-k4trz item 4, user
#: decision th-dbcc2b). Enforced by refusing to list it in any relay's
#: ``allow_boards``/``allow_writes`` (:func:`claude_launcher.store.
#: set_allow_boards`), not by a rule in a screen: a gate that depends on a
#: screen is a gate somebody will not see.
INBOX_BOARD = "inbox"

#: Every board name that may never appear in a relay allow list.
LOCAL_ONLY_BOARDS = (INBOX_BOARD,)


def boards_home() -> Path:
    """The directory launcher-owned, repository-external boards live under:
    ``<home>/boards``.

    Outside any checkout on purpose. Such a board must not be committed, must
    not be found by a ``bd`` that walks up from a repository, and must not be
    swept by anything that reads one.
    """
    from . import config

    return config.launcher_home() / "boards"


def inbox_root() -> Path:
    """The root of :data:`INBOX_BOARD`: ``<home>/boards/inbox``."""
    return boards_home() / INBOX_BOARD


#: The directory ``br init`` lays a board out in, and the database's name
#: inside it. Spelled here as well as in :mod:`claude_launcher.cli_beads`
#: because this module composes the default path and that one composes the
#: commands; :mod:`claude_launcher.cli_beads` reads these two names from here
#: so there is still one source for each.
BEADS_DIR = ".beads"
DB_NAME = "beads.db"

#: What ``bd`` (Dolt) puts in ``.beads/`` where ``br`` put ``beads.db``: a
#: DIRECTORY, not a file. ``bd where --json`` reports it as ``database_path``
#: (measured on 1.3.4 against a scratch board:
#: ``<root>/.beads/embeddeddolt``).
#:
#: Both have to be recognised. ``bd`` reads an old ``beads.db`` with
#: ``--db <path>`` and refuses it WITHOUT one (``historical SQLite workspace
#: detected; explicit migration is required``), so a checkout can hold either
#: during the migration claunch-nw6b1 describes. A board test that knew only
#: one of the two shapes would answer "there is no board here" for the other
#: -- and the code that reads that answer CREATES a board, so the failure
#: would not be "no board", it would be a second one.
DOLT_DIR_NAME = "embeddeddolt"

#: The one suffix a board database may carry. Checked rather than appended:
#: appending would turn a mistyped directory into a new empty board named
#: after the typo, which is the mistake the check exists to prevent.
SUFFIX = ".db"

#: Where the overrides live in ``~/.claude-launcher/.claunch.yaml``.
SECTION = "beads"
BOARDS_KEY = "boards"
#: board -> the relay machine that hosts it, under the same section.
#:
#: A board is either LOCAL (this daemon runs ``br`` against it) or REMOTE (a
#: linked daemon hosts it and this one reaches it through ``/peer/beads``).
#: The registry above says WHERE a board's database is; this one says WHOSE
#: it is, and it is the only thing that turns a board remote — a board with
#: no entry here is local, because that is what every board was before this
#: setting existed (claunch-mfovj).
REMOTE_KEY = "remote"
#: board -> the loopback URL of a ``bd serve`` answering for it, under the
#: same section (claunch-nw6b1, decision A'). An entry makes the daemon read
#: that LOCAL board's edges through the server's bulk reads instead of one
#: ``br dep list`` per issue; no entry keeps the ``br`` path.
#:
#: WHO WRITES IT: ``daemon.bd_serve.ServeManager``, for the address it has
#: actually dialled, and :func:`set_bd_serve` for the operator's toggle
#: (claunch-wjty1). The address is therefore not a value anybody types: it is
#: the one thing a ``bd serve`` cannot report about itself, which is why the
#: server records it in ``<board>/.beads/bd-serve.addr`` and this key mirrors
#: the record for the readers that never see that file.
BD_SERVE_KEY = "bd_serve"


class BoardPathError(Exception):
    """An override that cannot be stored — not absolute, not a ``.db`` name,
    a directory, or a parent directory that is not there."""


@dataclass(frozen=True)
class BoardRef:
    """One board: what it is called, which file it is, and where ``br`` runs.

    ``root`` is the directory ``br`` is invoked in and the one a rebuild from
    a tracked ``issues.jsonl`` reads (``<root>/.beads/issues.jsonl``). For the
    default layout it is the workspace itself; for an override it is derived
    from the database's own location (:func:`root_of_db`), so a board moved
    elsewhere inside its repository still rebuilds from that repository's
    JSONL and a board moved outside one stands alone.
    """

    name: str
    db: str
    root: str
    #: The registered workspace this board belongs to, or ``""`` for
    #: :data:`INBOX_BOARD` and for a plain repository board.
    workspace: str = ""
    #: The path came from ``beads.boards`` rather than from the default rule.
    configured: bool = False

    @property
    def db_path(self) -> Path:
        return Path(self.db)

    @property
    def root_path(self) -> Path:
        return Path(self.root)

    def exists(self) -> bool:
        """Whether this board is there -- asked of the mode's own record,
        not of a file layout.

        **The layout is not the answer.** bd has made three shapes on this
        machine and they do not share a marker (all measured 2026-11-20):

        * br era: a ``beads.db`` FILE;
        * embedded Dolt: an ``embeddeddolt`` DIRECTORY
          (:data:`DOLT_DIR_NAME`), no ``beads.db`` file;
        * a ``--server --server-port N`` board: a ``beads.db`` DIRECTORY
          plus ``dolt-server.port``, no ``embeddeddolt``;
        * a SHARED-SERVER board -- the migration's actual target -- has
          NONE of those: ``.beads/`` holds only ``README.md``,
          ``config.yaml``, ``hooks/`` and ``metadata.json``, because the
          database lives on the machine's server and not in this directory.

        A predicate written against layouts keeps missing one; the fourth
        was missed by the fix to the third, in the same session. So the
        question is asked of the CANON instead: ``metadata.json``'s
        ``dolt_mode`` and ``config.yaml``'s ``dolt.shared-server`` -- the
        same two files :func:`beads_service.write_board_mode` writes and
        :func:`beads_service.board_board_mode` reads. A board is there when
        that answer is anything but embedded, or when one of the two
        layouts that keep their data here exists.

        **The empty husk still reads as absent.** A refused ``bd init``
        leaves an empty ``beads.db`` DIRECTORY; the canon says embedded and
        no layout marker is present, so this stays False and the retry is
        not refused as "already there".
        """
        db = Path(self.db)
        if db.is_file() or self.dolt_dir().is_dir():
            return True
        if db.is_dir() and self.server_marker().exists():
            return True
        # The canon: a board whose database lives on a server has no local
        # layout to look at.
        from . import beads_service

        return beads_service.board_board_mode(db.parent) != (
            beads_service.BOARD_EMBEDDED)

    def server_marker(self) -> Path:
        """Where bd records a server-mode board's port.

        ``<beads dir>/dolt-server.port``. Written by bd when a board reads
        through a Dolt server; its presence is what makes the ``beads.db``
        DIRECTORY a board rather than an empty husk. A refused ``bd init``
        leaves precisely that empty directory, and the difference between
        the two is this file.
        """
        return Path(self.db).parent / "dolt-server.port"

    def dolt_dir(self) -> Path:
        """Where ``bd`` keeps this board's Dolt database, whether or not it
        is there. ````<beads dir>/embeddeddolt``, derived from whichever path
        this board's ``db`` names."""
        return Path(self.db).parent / DOLT_DIR_NAME

    def to_dict(self) -> dict:
        return {
            "board": self.name,
            "db": self.db,
            "root": self.root,
            "workspace": self.workspace,
            "configured": self.configured,
            "exists": self.exists(),
        }


# --------------------------------------------------------------------------- #
# the registry
# --------------------------------------------------------------------------- #
def _section(doc: Optional[dict] = None) -> Dict[str, str]:
    doc = store.load() if doc is None else doc
    block = doc.get(SECTION)
    if not isinstance(block, dict):
        return {}
    boards = block.get(BOARDS_KEY)
    if not isinstance(boards, dict):
        return {}
    return {
        str(k): str(v)
        for k, v in boards.items()
        if isinstance(v, (str, os.PathLike)) and str(v).strip()
    }


def all_configured(doc: Optional[dict] = None) -> Dict[str, str]:
    """Every override, board name -> database path."""
    return dict(_section(doc))


def configured(name: str, doc: Optional[dict] = None) -> Optional[str]:
    """The database explicitly set for board ``name``, or ``None``."""
    return _section(doc).get(str(name or "").strip()) or None


def _remote_section(doc: Optional[dict] = None) -> Dict[str, str]:
    doc = store.load() if doc is None else doc
    block = doc.get(SECTION)
    if not isinstance(block, dict):
        return {}
    rows = block.get(REMOTE_KEY)
    if not isinstance(rows, dict):
        return {}
    return {
        str(k): str(v)
        for k, v in rows.items()
        if isinstance(v, str) and v.strip()
    }


def all_remote(doc: Optional[dict] = None) -> Dict[str, str]:
    """Every board this daemon reaches through a peer, board name -> machine."""
    return dict(_remote_section(doc))


def bd_serve_all(doc: Optional[dict] = None) -> Dict[str, str]:
    """Every ``beads.bd_serve`` entry: board name -> stored address.

    The whole map rather than one name, for the one caller that has to MIGRATE
    the section (``daemon.bd_serve.bootstrap``). An absent section is an empty
    map, the same "absence means what it meant before" rule
    :func:`bd_serve_url` follows.
    """
    doc = store.load() if doc is None else doc
    block = doc.get(SECTION)
    rows = block.get(BD_SERVE_KEY) if isinstance(block, dict) else None
    if not isinstance(rows, dict):
        return {}
    return {
        str(k): str(v).strip()
        for k, v in rows.items()
        if isinstance(v, str) and str(v).strip()
    }


def bd_serve_url(name: str, doc: Optional[dict] = None) -> Optional[str]:
    """The ``bd serve`` URL configured for LOCAL board ``name``, or ``None``.

    ``None`` is the default and keeps that board on the ``br`` path -- the
    same "absence means what it meant before" rule as :func:`remote_host`.
    The value is not checked here; the reader refuses a non-loopback URL.
    """
    doc = store.load() if doc is None else doc
    block = doc.get(SECTION)
    rows = block.get(BD_SERVE_KEY) if isinstance(block, dict) else None
    if not isinstance(rows, dict):
        return None
    url = rows.get(str(name or "").strip())
    return url.strip() if isinstance(url, str) and url.strip() else None


def set_bd_serve(name: str, url: str) -> str:
    """Point LOCAL board ``name`` at a ``bd serve`` URL; returns what was stored.

    The write side of :func:`bd_serve_url`, and the reason that key can now
    name a real server: until this existed nothing in claunch wrote it, so the
    read always answered ``None`` and every board stayed on the ``bd`` path
    (``beads_db.BD_SERVE_KEY``'s own note said so).

    An empty ``url`` drops the entry, which puts the board back on the ``bd``
    path — the same shape :func:`set_remote` and :func:`clear_db` have, so a
    caller can turn the feature off with the setter it turned it on with.

    The value is NOT normalised beyond stripping: it is one string, and
    ``beads.bd_serve`` has no list to reconcile with another list. (The relay
    gate's ``allow_boards`` does need that, and
    ``store._normalize_allow_boards`` owns it; sharing that helper here would
    make two different settings answer to one rule.)
    """
    board = str(name or "").strip()
    if not board:
        raise BoardPathError("a board needs a name")
    address = str(url or "").strip()

    def _mutate(doc: dict) -> None:
        block = doc.get(SECTION)
        if not isinstance(block, dict):
            if not address:
                return
            block = {}
            doc[SECTION] = block
        rows = block.get(BD_SERVE_KEY)
        if not isinstance(rows, dict):
            if not address:
                return
            rows = {}
            block[BD_SERVE_KEY] = rows
        if address:
            rows[board] = address
        else:
            rows.pop(board, None)
            if not rows:
                block.pop(BD_SERVE_KEY, None)
        if not block:
            doc.pop(SECTION, None)

    store.update(_mutate)
    return address


def clear_bd_serve(name: str) -> bool:
    """Drop board ``name``'s ``bd serve`` address; ``True`` if one was there."""
    board = str(name or "").strip()
    removed = bd_serve_url(board) is not None
    set_bd_serve(board, "")
    return removed


def remote_host(name: str, doc: Optional[dict] = None) -> Optional[str]:
    """The relay machine hosting board ``name``, or ``None`` when it is local.

    ``None`` is the default and means LOCAL: a board with no entry in this
    registry is one this daemon runs ``br`` against, which is every board
    that existed before remote access did. An entry naming a machine is what
    makes a board remote — the machine is a relay backend name, the same one
    ``claunch mesh`` and ``/peer/*`` address.
    """
    return _remote_section(doc).get(str(name or "").strip()) or None


def remote_shadow(name: str, root, doc: Optional[dict] = None, *,
                  machine: Optional[str] = None) -> Optional[str]:
    """The machine ``beads.remote`` sends board ``name`` to, when ``root``
    also holds a board of its own (``.beads``); ``None`` otherwise.

    That pair is two databases under one name: everything that follows the
    setting (the daemon, and the command line since claunch-o6vb1) uses the
    other machine's copy, and the local one is left behind (claunch-h4w6m).
    Stats one directory. ``machine`` is the setting when the caller has
    already read it (the daemon's board reads it through its own reader)."""
    machine = machine if machine is not None else remote_host(name, doc)
    if not machine or root is None or not (Path(root) / BEADS_DIR).is_dir():
        return None
    return machine


def remote_shadow_text(name: str, root, machine: str) -> str:
    """The warning :func:`remote_shadow` earns, said the same way by the
    daemon and the command line. The setting is the operator's to change."""
    return (f"board {name!r} has a local board at {root}, but beads.remote sends its "
            f"reads and writes to {machine} -- the daemon and `claunch beads` use that "
            f"machine's copy, and the local one is not used; they are separate "
            f"databases (claunch-h4w6m). Remove the beads.remote entry or move the "
            f"local board's issues to {machine} to make them one.")


def set_remote(name: str, machine: str) -> str:
    """Declare board ``name`` as hosted by ``machine``; returns the machine.

    An empty ``machine`` drops the entry, which makes the board local again —
    the same shape :func:`clear_db` has for the database override.
    """
    board = str(name or "").strip()
    if not board:
        raise BoardPathError("a board needs a name")
    host = str(machine or "").strip()

    def _mutate(doc: dict) -> None:
        block = doc.get(SECTION)
        if not isinstance(block, dict):
            if not host:
                return
            block = {}
            doc[SECTION] = block
        rows = block.get(REMOTE_KEY)
        if not isinstance(rows, dict):
            if not host:
                return
            rows = {}
            block[REMOTE_KEY] = rows
        if host:
            rows[board] = host
        else:
            rows.pop(board, None)
            if not rows:
                block.pop(REMOTE_KEY, None)
        if not block:
            doc.pop(SECTION, None)

    store.update(_mutate)
    return host


def check_path(raw: str) -> str:
    """``raw`` as an absolute path to a ``.db`` file, or :class:`BoardPathError`.

    Four things are refused, and each one is a mistake that would otherwise
    surface as an empty board in an unexpected place: a relative path
    (resolved against whichever process read it), a name that does not end in
    ``.db`` (a directory typed where a file was asked for), a path that is
    itself a directory, and a parent directory that does not exist (``br
    init`` would fail, and the failure would arrive at the next board read
    rather than here).
    """
    text = str(raw or "").strip().strip('"')
    if not text:
        raise BoardPathError("a board needs a path to its .db file")
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        raise BoardPathError(
            f"{text!r} is not an absolute path — name the .db file in full, "
            "for example D:\\boards\\gds6.db"
        )
    if candidate.suffix.lower() != SUFFIX:
        raise BoardPathError(
            f"{text!r} does not end in '{SUFFIX}' — this setting names the "
            f"database file itself, not the directory holding it (under that "
            f"directory it would be {candidate / BEADS_DIR / DB_NAME})"
        )
    if candidate.is_dir():
        raise BoardPathError(f"{candidate} is a directory, not a database file")
    parent = candidate.parent
    if not parent.is_dir():
        raise BoardPathError(
            f"no such directory: {parent} — create it first, or point the "
            "board at a .db file under a directory that exists"
        )
    try:
        return os.path.abspath(str(candidate))
    except OSError as exc:  # a path the OS will not normalise
        raise BoardPathError(f"unusable path {text!r}: {exc}") from exc


def set_db(name: str, raw: str) -> str:
    """Point board ``name`` at ``raw``; returns the path that was stored."""
    board = str(name or "").strip()
    if not board:
        raise BoardPathError("a board needs a name")
    path = check_path(raw)

    def _mutate(doc: dict) -> None:
        block = doc.get(SECTION)
        if not isinstance(block, dict):
            block = {}
            doc[SECTION] = block
        boards = block.get(BOARDS_KEY)
        if not isinstance(boards, dict):
            boards = {}
            block[BOARDS_KEY] = boards
        boards[board] = path

    store.update(_mutate)
    return path


def clear_db(name: str) -> bool:
    """Drop board ``name``'s override so it falls back to the default rule.

    The database file is not touched — this removes the registry entry only,
    the same contract ``claunch workspace rm`` has with the directory.
    """
    board = str(name or "").strip()
    removed = board in _section()

    def _mutate(doc: dict) -> None:
        block = doc.get(SECTION)
        if not isinstance(block, dict):
            return
        boards = block.get(BOARDS_KEY)
        if isinstance(boards, dict):
            boards.pop(board, None)
            if not boards:
                block.pop(BOARDS_KEY, None)
        if not block:
            doc.pop(SECTION, None)

    store.update(_mutate)
    return removed


# --------------------------------------------------------------------------- #
# path arithmetic
# --------------------------------------------------------------------------- #
def default_db_for(root: Path) -> Path:
    """The database a directory holds under the layout ``br init`` writes."""
    return Path(root) / BEADS_DIR / DB_NAME


def root_of_db(db: Path) -> Path:
    """The directory ``br`` should run in for a database at ``db``.

    A database inside a ``.beads/`` directory belongs to the checkout above
    it, which is what lets a board moved within its repository still rebuild
    from that repository's tracked JSONL. Anywhere else the database stands
    alone and its own directory is the root.
    """
    parent = Path(db).parent
    return parent.parent if parent.name == BEADS_DIR else parent


def workspace_ref(ws: workspaces.Workspace, doc: Optional[dict] = None) -> BoardRef:
    """The board belonging to a registered workspace."""
    raw = configured(ws.name, doc)
    if raw:
        db = Path(raw)
        return BoardRef(
            name=ws.name, db=str(db), root=str(root_of_db(db)),
            workspace=ws.name, configured=True,
        )
    return BoardRef(
        name=ws.name, db=str(default_db_for(Path(ws.path))), root=str(ws.path),
        workspace=ws.name, configured=False,
    )


def plain_ref(root: Path) -> BoardRef:
    """The board of a repository that is not a registered workspace.

    Named after its directory, because that is the only name it has. It keeps
    the old rule exactly, which is what stops a checkout that already holds a
    board from having its issues filed somewhere else.
    """
    root = Path(root)
    return BoardRef(
        name=root.name or str(root), db=str(default_db_for(root)),
        root=str(root), workspace="", configured=False,
    )


def inbox_ref(doc: Optional[dict] = None) -> Optional[BoardRef]:
    """The repository-external :data:`INBOX_BOARD` board, or ``None``.

    ``None`` until the board has been PINNED (``beads.boards.inbox``), which
    is deliberate: the board does not exist on a machine that never made one,
    and listing a board whose directory was never created would offer an
    "set it up" button for something nobody asked for. The pin is written by
    whoever creates the board — a person, or the setup route.
    """
    raw = configured(INBOX_BOARD, doc)
    if not raw:
        return None
    db = Path(raw)
    return BoardRef(
        name=INBOX_BOARD, db=str(db), root=str(root_of_db(db)),
        workspace="", configured=True,
    )


def retire_default_pin() -> dict:
    """Drop the pin an older build wrote for :data:`RETIRED_DEFAULT_BOARD`.

    Older daemons pinned ``beads.boards.claunch-default`` on every start
    (``ensure_default``), and the serve manager wrote
    ``beads.bd_serve.claunch-default`` beside it. Nothing reads either key
    now, but a pin pointing at a workspace's database is the same store under
    a second name, and that alias is what left an unrecorded ``bd serve``
    behind (claunch-i852j / claunch-sh7sv). The settings routes cannot remove
    it -- they find a board by its listing row, and the retired name has
    none -- so the removal is this one startup pass (user approval th-a81164
    m-1bb849ea).

    The pin is removed only when it names the SAME database as a registered
    workspace's board (:func:`same_path`): then the issues on it are that
    board's and nothing is lost. A pin naming any other path is a board
    nobody else lists, so it is KEPT with its serve key and a warning, for a
    person to decide. A serve key with no pin is dropped: it names a board
    that does not exist.

    Returns ``{"ran", "removed": [keys], "kept": {key: value}, "matched"}``.
    ``ran`` is False when neither key is there, so later boots change
    nothing.
    """
    import logging

    log = logging.getLogger(__name__)
    name = RETIRED_DEFAULT_BOARD
    doc = store.load()
    pin = configured(name, doc)
    serve = bd_serve_all(doc).get(name)
    result = {"ran": False, "removed": [], "kept": {}, "matched": None}
    if not pin and not serve:
        return result
    result["ran"] = True
    if pin:
        for ws in workspaces.list_all(doc):
            if same_path(workspace_ref(ws, doc).db, pin):
                result["matched"] = ws.name
                break
        if result["matched"] is None:
            result["kept"][f"{BOARDS_KEY}.{name}"] = pin
            if serve:
                result["kept"][f"{BD_SERVE_KEY}.{name}"] = serve
            log.warning(
                "beads: kept the retired %r pin %s -- it names no registered "
                "workspace's board, so removing it could orphan a board; "
                "remove it by hand once its issues have a home", name, pin)
            return result

    def _mutate(doc: dict) -> None:
        block = doc.get(SECTION)
        if not isinstance(block, dict):
            return
        for key in (BOARDS_KEY, BD_SERVE_KEY):
            rows = block.get(key)
            if isinstance(rows, dict) and name in rows:
                rows.pop(name, None)
                result["removed"].append(f"{key}.{name}")
                if not rows:
                    block.pop(key, None)
        if not block:
            doc.pop(SECTION, None)

    store.update(_mutate)
    if result["removed"]:
        log.info("beads: removed the retired %r keys %s (pin matched board %r)",
                 name, ", ".join(result["removed"]), result["matched"])
    return result


def ref_for_root(
    root: Optional[Path], doc: Optional[dict] = None
) -> Optional[BoardRef]:
    """The board whose ``root`` is this directory.

    The inverse of the resolution in :func:`claude_launcher.cli_beads.resolve`,
    for the callers that already hold a root and need the database under it.
    The two must agree, so the rules are applied in the same order: a
    registered workspace at exactly this path owns it, then the plain
    repository rule.
    """
    if root is None:
        return None
    root = Path(root)
    doc = store.load() if doc is None else doc
    for ws in workspaces.list_all(doc):
        if same_path(ws.path, str(root)):
            return workspace_ref(ws, doc)
    return plain_ref(root)


def db_for_root(root: Path, doc: Optional[dict] = None) -> Path:
    """The database file a root's board is kept in."""
    ref = ref_for_root(root, doc)
    return ref.db_path if ref is not None else default_db_for(Path(root))


def same_path(a: str, b: str) -> bool:
    """Whether two paths name the same file on this platform."""
    try:
        return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(
            os.path.abspath(str(b))
        )
    except (OSError, ValueError):
        return os.path.normcase(str(a)) == os.path.normcase(str(b))


def within(child: str, parent: str) -> bool:
    """Whether ``child`` is ``parent`` or a directory under it.

    Case-insensitive on Windows, like :func:`same_path`, and false when
    either path cannot be made absolute.
    """
    try:
        c = Path(os.path.normcase(os.path.abspath(str(child))))
        p = Path(os.path.normcase(os.path.abspath(str(parent))))
    except (OSError, ValueError):
        return False
    return c == p or p in c.parents


def prefix_for(name: str) -> str:
    """An issue prefix for a board being created for the first time.

    The board's own name, reduced to the alphabet ``br`` accepts for a
    prefix. The name is what the operator already calls this workspace, so
    the ids it mints read as belonging to it.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")
    return slug or "issue"


# --------------------------------------------------------------------------- #
# what the settings page reads
# --------------------------------------------------------------------------- #
def listing(fallback_root: Optional[Path] = None) -> List[dict]:
    """Every board the operator can point somewhere: one per registered
    workspace, plus :data:`INBOX_BOARD` once it is pinned, plus every REMOTE
    declaration.

    Each row carries the effective database, whether it came from a setting
    or from the default rule, whether the file is there, and the default the
    row would fall back to — so the page can offer "reset" without
    recomputing the rule in JavaScript. ``shared_with`` names the other
    boards resolving to the same file, which is always a mistake: two names
    on one store are two serves on one ``.beads`` (claunch-i852j).

    ``fallback_root`` is accepted and unused. It used to draw the retired
    default board's row while that board was unpinned (claunch-58gv7); the
    callers still hand over the root fixed at startup, and the parameter
    stays so they do not have to change in the same step.

    ``transport`` is ``"local"`` or ``"remote"`` and ``host`` names the
    machine for a remote row (``beads.remote.<board>``). A remote board is a
    row here even when its name is not a registered workspace: the fleet view
    already draws it (:func:`daemon.beads.Board._group_by_root`), and a board
    that shows up on one surface and not on the settings page is the defect
    this listing exists to close (claunch-6hhbz.2). Its files are on ANOTHER
    machine, so ``exists``/``path_exists`` are never probed here — they answer
    ``False`` for a fact this daemon cannot see, and ``host`` is what the view
    says instead.
    """
    doc = store.load()
    rows: List[dict] = []
    remote = _remote_section(doc)
    for ws in workspaces.list_all(doc):
        ref = workspace_ref(ws, doc)
        rows.append({
            **ref.to_dict(),
            "kind": "workspace",
            "path": ws.path,
            "path_exists": ws.exists(),
            "default_db": str(default_db_for(Path(ws.path))),
            "suggestions": suggestions(Path(ws.path)),
        })
    # The repository-external `inbox` board (claunch-k4trz item 4). Listed so
    # it can be set up and served like any other, and marked local-only so no
    # screen offers to hand it to another machine. It has no workspace: its
    # root is under the launcher home, which belongs to no checkout.
    inbox = inbox_ref(doc)
    if inbox is not None:
        rows.append({
            **inbox.to_dict(),
            "kind": "inbox",
            "path": inbox.root,
            "path_exists": Path(inbox.root).is_dir(),
            "default_db": str(default_db_for(Path(inbox.root))),
            "suggestions": [],
            "local_only": True,
        })

    # Remote declarations with no row of their own. A name that IS a
    # workspace is already listed above and only needs its transport, which
    # the loop below fills in.
    known = {row["board"] for row in rows}
    for name, machine in sorted(remote.items()):
        if name in known:
            continue
        rows.append({
            "board": name, "db": "", "root": "", "workspace": name,
            "configured": False, "exists": False, "kind": "workspace",
            "path": "", "path_exists": False, "default_db": "",
            "suggestions": [], "unresolved": True,
        })

    for row in rows:
        machine = remote.get(row["board"])
        row["transport"] = "remote" if machine else "local"
        row["host"] = machine or ""
        if machine:
            # A remote board's configuration belongs to its host; this daemon
            # neither writes it nor can see its files.
            row["exists"] = False
            row["path_exists"] = False

    by_db: Dict[str, List[str]] = {}
    for row in rows:
        if row["db"]:
            by_db.setdefault(os.path.normcase(row["db"]), []).append(row["board"])
    for row in rows:
        peers = by_db.get(os.path.normcase(row["db"]), []) if row["db"] else []
        row["shared_with"] = [p for p in peers if p != row["board"]]
    return rows


def suggestions(root: Path) -> List[str]:
    """The ``.db`` files already sitting where this board would be.

    Offered to the settings field as completions, so the common case — a
    board that exists under another name, or in a directory beside the
    default one — is picked from a list rather than typed out.
    """
    found: List[str] = []
    for directory in (Path(root) / BEADS_DIR, Path(root)):
        try:
            if not directory.is_dir():
                continue
            for entry in sorted(directory.iterdir()):
                if entry.is_file() and entry.suffix.lower() == SUFFIX:
                    found.append(str(entry))
        except OSError:
            continue
    return found[:20]
