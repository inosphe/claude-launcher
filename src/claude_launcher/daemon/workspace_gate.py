"""The approval a spec import waits behind when its ``workspace:`` is unknown.

A work spec names a workspace, and the import writes a whole board there:
issues, dependencies, comments, and sessions spawned with that directory as
their cwd. When the name is one this machine has registered, that is enough —
the person vouched for that directory when they registered it. When the name
is *not* registered, nothing has vouched for it, and the spec alone is not a
voucher: a spec is a document that arrives from somewhere else (gds6 exports
one), so its ``workspace:`` and ``workspace_path:`` are written by whoever
wrote the document.

So the server checks the directory itself, and a person decides:

1. **Check, never trust the document.** ``workspace_path`` in the YAML, or —
   when the spec has none — the name itself, is only a *candidate*. What the
   card shows is the answer to two questions the server asked the filesystem:
   is the directory there, and does it hold a beads board. A spec that says
   "board here" is not evidence; this module looks.
2. **No board, no card.** A candidate that is missing, or is a directory with
   no beads board under it, is refused before a card is written. The person
   is never asked to approve a path that could not be an import's board.
3. **The click checks again.** The path may move, or the board inside it may
   go away, between the card being drawn and the button being pressed. The
   approval re-runs the same check and refuses if it no longer passes — the
   card's promise is about the directory as it was, and the write must be
   about it as it is.
4. **An agent cannot ask.** A card is a question to a person; an agent that
   could file one would be choosing what the person is shown. An agent's
   import of an unknown workspace fails outright, with the command that
   registers one and the note that the person may do it here instead.
5. **Rejection writes nothing.** Not the registration, not the board, not a
   session. The refusal says so, so a person knows the click was safe.

The card lives as long as the question does: it is written to
``<daemon dir>/workspace-requests.json`` so a daemon restart during the
decision does not lose it, and an unanswered request expires rather than
approving itself — the import is the person's call, so silence is a no.

Once approved, the import continues: the directory is registered under the
spec's name (:func:`claude_launcher.workspaces.add`) and the caller re-runs
its import exactly as if the name had been known from the start.
"""

from __future__ import annotations

import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .. import atomic, workspaces
from . import paths

log = logging.getLogger("claude_launcher.daemon.workspace_gate")

#: How long an unanswered request stays pending. Unlike the spawn gate, an
#: expiry here is a *no*: nothing is registered and nothing is written. A
#: person who is away should not come back to a directory they never
#: approved having been written into.
GATE_TIMEOUT = 900.0

#: How much one Extend adds, as many times as pressed.
EXTENSION = 900.0

#: The beads directory and export a board is recognised by (beads_db spells
#: these too; kept here so the gate does not import the whole board layer).
BEADS_DIR = ".beads"
BOARD_FILES = ("beads.db", "issues.jsonl")

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"
EXPIRED = "expired"


class GateError(Exception):
    """The request cannot be filed: the request itself is unusable."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(moment: datetime) -> str:
    # Milliseconds, not whole seconds: a deadline is the request time plus
    # the caller's timeout, and truncating both to seconds dropped up to a
    # second of it (claunch-wkju9).
    return moment.isoformat(timespec="milliseconds")


def state_path() -> Path:
    return paths.daemon_dir() / "workspace-requests.json"


def has_board(directory: str) -> bool:
    """Whether ``directory`` holds a beads board.

    A board is ``<dir>/.beads/`` with a database or an export in it. Both are
    accepted because either alone is a board the CLI can open: the database is
    the board, and the export rebuilds it (``claunch beads`` does that on
    demand).
    """
    beads = Path(directory) / BEADS_DIR
    if not beads.is_dir():
        return False
    return any((beads / name).is_file() for name in BOARD_FILES)


def check_candidate(directory: str) -> Dict[str, object]:
    """The server's own reading of a candidate directory.

    ``{"path", "exists", "dir", "board", "ok", "why"}`` — the keys the card
    shows and the approval re-checks. ``ok`` is the whole verdict; ``why`` is
    written to be read by whoever is looking at a refused candidate.
    """
    text = str(directory or "").strip()
    out: Dict[str, object] = {
        "path": text, "exists": False, "dir": False, "board": False,
        "ok": False, "why": "",
    }
    if not text:
        out["why"] = "the spec names no workspace and no workspace_path"
        return out
    path = Path(text)
    out["exists"] = path.exists()
    out["dir"] = path.is_dir()
    if not out["dir"]:
        out["why"] = (
            f"{text} is not a directory" if out["exists"]
            else f"no such directory: {text}")
        return out
    out["board"] = has_board(text)
    if not out["board"]:
        out["why"] = f"{text} has no beads board ({BEADS_DIR}/)"
        return out
    out["ok"] = True
    return out


def candidate_path(doc: dict) -> str:
    """The directory to check for an unregistered ``workspace:``.

    The spec's ``workspace_path`` when it has one, else empty — the caller
    decides whether the name itself is worth trying. Never a value the
    document merely asserts is a board: :func:`check_candidate` looks.
    """
    value = doc.get("workspace_path")
    return str(value).strip() if isinstance(value, str) else ""


class WorkspaceGate:
    """Pending approvals, one card at a time like the restart gate."""

    def __init__(self, app, timeout: float = GATE_TIMEOUT) -> None:
        self.app = app
        self.timeout = timeout
        self._state: Dict[str, dict] = {}
        self._load()

    # -- persistence ------------------------------------------------------ #

    def _load(self) -> None:
        path = state_path()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for rid, row in raw.items():
            if isinstance(row, dict) and row.get("status") == PENDING:
                self._state[str(rid)] = row

    def _save(self) -> None:
        path = state_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with atomic.scratch(path) as tmp:
                tmp.write_text(json.dumps(self._state, ensure_ascii=False,
                                          indent=2), encoding="utf-8")
                atomic.replace(tmp, path)
        except OSError:
            log.warning("could not persist workspace requests", exc_info=True)

    # -- questions -------------------------------------------------------- #

    def submit(self, *, workspace: str, candidate: str,
               actor: Optional[dict] = None) -> dict:
        """File a request for ``workspace`` at ``candidate``.

        Raises :class:`GateError` when the candidate fails the server's own
        check — a card is only drawn for a directory that could be a board.
        An agent never reaches here: its caller refuses before filing.
        """
        check = check_candidate(candidate)
        if not check["ok"]:
            raise GateError(str(check["why"]))
        rid = "wr-" + secrets.token_hex(6)
        moment = _now()
        row = {
            "id": rid,
            "workspace": str(workspace),
            "candidate": str(candidate),
            "check": check,
            "actor": actor or {},
            "status": PENDING,
            "created_at": _stamp(moment),
            "deadline": _stamp(moment + timedelta(seconds=self.timeout)),
            "decided_by": "",
            "decided_at": "",
        }
        self._state[rid] = row
        self._save()
        return row

    def get(self, rid: Optional[str] = None) -> Optional[dict]:
        if rid is None:
            pending = [r for r in self._state.values() if r["status"] == PENDING]
            return pending[-1] if pending else None
        row = self._state.get(rid)
        if row is None or row["status"] != PENDING:
            return None
        if self._expired(row):
            self._settle(rid, EXPIRED)
            return None
        return row

    def _expired(self, row: dict) -> bool:
        try:
            deadline = datetime.fromisoformat(row["deadline"])
        except (KeyError, ValueError):
            return False
        return _now() >= deadline

    def extend(self, rid: str) -> Optional[dict]:
        row = self.get(rid)
        if row is None:
            return None
        try:
            deadline = datetime.fromisoformat(row["deadline"])
        except ValueError:
            deadline = _now()
        row["deadline"] = _stamp(deadline + timedelta(seconds=EXTENSION))
        self._save()
        return row

    def approve(self, rid: str, *, decided_by: str = "web") -> dict:
        """Approve and register — re-checking the directory first.

        The re-check is the whole point: the card promised a board when it
        was drawn, and the write happens now. A directory that moved, or
        whose board went away, is refused and the request settles as
        ``rejected`` so the caller is told the import did not run.
        """
        row = self.get(rid)
        if row is None:
            raise GateError("no such pending request")
        check = check_candidate(str(row["candidate"]))
        if not check["ok"]:
            row["status"] = REJECTED
            row["check"] = check
            row["decided_by"] = decided_by
            row["decided_at"] = _stamp(_now())
            row["reason"] = (
                f"the directory no longer passes the check: {check['why']}")
            self._save()
            return row
        try:
            found = workspaces.add(str(row["candidate"]),
                                   name=str(row["workspace"]))
        except workspaces.WorkspaceError as exc:
            row["status"] = REJECTED
            row["decided_by"] = decided_by
            row["decided_at"] = _stamp(_now())
            row["reason"] = f"registration failed: {exc}"
            self._save()
            return row
        row["status"] = APPROVED
        row["decided_by"] = decided_by
        row["decided_at"] = _stamp(_now())
        row["registered"] = {"name": found.name, "path": found.path}
        self._save()
        return row

    def reject(self, rid: str, *, decided_by: str = "web") -> dict:
        row = self.get(rid)
        if row is None:
            raise GateError("no such pending request")
        return self._settle(rid, REJECTED, decided_by=decided_by)

    def _settle(self, rid: str, status: str, *,
                decided_by: str = "daemon") -> dict:
        row = self._state[rid]
        row["status"] = status
        row["decided_by"] = decided_by
        row["decided_at"] = _stamp(_now())
        self._save()
        return row

    def pending(self) -> List[dict]:
        return [r for r in self._state.values() if r["status"] == PENDING]

    def clear(self) -> None:
        self._state.clear()
        self._save()


def install(app, gate: Optional[WorkspaceGate] = None):
    """Add the routes the card and the CLI poll use."""
    from aiohttp import web

    gate = gate or WorkspaceGate(app)
    app["workspace_gate"] = gate

    def fail(status: int, error: str, **extra) -> web.Response:
        return web.json_response({"error": error, **extra}, status=status)

    async def list_pending(_request):
        return web.json_response({"requests": gate.pending()})

    async def get_one(request):
        row = gate.get(request.match_info["rid"])
        if row is None:
            return fail(404, "no such pending request")
        return web.json_response({"request": row})

    async def settle(request):
        rid = request.match_info["rid"]
        verb = request.match_info["verb"]
        try:
            if verb == "approve":
                row = gate.approve(rid)
            elif verb == "reject":
                row = gate.reject(rid)
            elif verb == "extend":
                row = gate.extend(rid)
                if row is None:
                    return fail(404, "no such pending request")
            else:
                return fail(400, f"unknown answer {verb!r}")
        except GateError as exc:
            return fail(404, str(exc))
        return web.json_response({"request": row})

    app.router.add_get("/api/workspace-requests", list_pending)
    app.router.add_get("/api/workspace-requests/{rid}", get_one)
    app.router.add_post("/api/workspace-requests/{rid}/{verb}", settle)


def register_hook(app) -> None:
    """Callback the daemon calls once its loop is up, if it wants the
    requests re-armed after a restart. Nothing to arm here (expiry is read
    lazily), so this is a no-op kept for symmetry with the other gates."""


def decided(rid: str, app) -> Optional[dict]:
    """How ``rid`` was settled, for a poller that holds no reference to the
    gate object (the CLI reaches it through ``app``)."""
    gate = app.get("workspace_gate") if hasattr(app, "get") else None
    if gate is None:
        return None
    row = gate._state.get(rid)  # noqa: SLF001 -- a settled row is not "pending"
    return row if row and row.get("status") != PENDING else None
