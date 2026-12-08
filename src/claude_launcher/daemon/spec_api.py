"""Dashboard routes for work specs: check, plan and import (the Fleet page's
명세 import modal, which was the page ``#/spec``).

The same three verbs as ``claunch spec`` (:mod:`claude_launcher.cli_spec`),
over the same code: :mod:`claude_launcher.workspec` validates and plans,
:mod:`claude_launcher.workspec_import` executes. Every body carries the spec
as YAML text (``{"yaml": "..."}``) because the page holds what was pasted or
read from a file, not a path on the daemon's disk.

The board an import writes to is the spec's registered ``workspace``. The
CLI falls back to the current directory, which is the user's checkout; the
daemon's current directory is wherever the shell that started it stood and
it serves every project, so here a spec without a workspace takes one from
the body (``{"workspace": "<registered name>"}``, which the page asks for)
and an import with neither is refused before anything is written. check and
plan answer the directory the name resolves to, so the page can show where
the import will land before it is pressed.

check also answers what the page shows while the text is edited: the YAML
line of each error (``lines``, parallel to ``errors``; null where no line is
known) and, for a valid spec, the sessions and work it describes
(``preview``, :func:`claude_launcher.workspec.preview`). For a milestone
spec it also answers ``planner``: the spec's planner block, and the block the
board's milestone epic of the same name records, so the page can show where
they differ before an import is refused for it (claunch-nau1i). ``GET
/api/spec/template`` hands out :data:`claude_launcher.workspec.TEMPLATE`.

An import runs off the event loop: its board writes are ``claunch beads``
subprocesses and its mesh/session writes go back through this daemon's own
API (the executor's :class:`~claude_launcher.workspec_import.DaemonBackend`),
so the loop has to stay free to answer them.

Every import is a job (claunch-9rjap). A large spec takes minutes (229 issues
at ~1.5 s per board write), so ``POST /api/spec/import-jobs`` answers 202 with
the job at once, ``GET /api/spec/import-jobs/{id}?since=N`` reports the count,
the action running and the log rows from N on, and ``POST
/api/spec/import-jobs/{id}/cancel`` stops it before the next action (the one
running finishes; what ran is kept and a rerun continues; a cancelled job
files no Fleet proposal). ``POST /api/spec/import`` keeps its answer: it
starts the same job and waits for it, so a second import of a spec whose job
is still running is refused on both routes (409 ``already_running``). Jobs
live in this daemon's memory only: a restart forgets them, and the board
keeps what they wrote.
"""
from __future__ import annotations

import asyncio
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

from aiohttp import web

from .. import permissions, workspec, workspec_import
from . import workspace_gate


def _board(doc: dict) -> dict:
    """Where an import of ``doc`` writes: the resolved directory of its
    workspace, or why there is none (no name, or a name that does not
    resolve)."""
    if not doc.get("workspace"):
        return {"board_dir": "", "board_error":
                "this spec names no workspace: choose the registered "
                "workspace whose board the import writes to"}
    try:
        return {"board_dir": workspec_import.board_dir(doc), "board_error": ""}
    except workspec.SpecError as exc:
        return {"board_dir": "", "board_error": str(exc)}


def _registered() -> list:
    from .. import workspaces
    try:
        return [w.name for w in workspaces.list_all()]
    except Exception:  # an unreadable registry is an empty choice, not a 500
        return []


def _summary(doc: dict) -> dict:
    """What the page needs to offer the leader and workspace choices."""
    leader = doc.get("leader") or {}
    mesh = doc.get("mesh") or {}
    return {
        "name": doc.get("name"),
        "title": doc.get("title") or "",
        "mesh": workspec.mesh_name(doc),
        "mesh_mode": mesh.get("mode", "new"),
        "leader_mode": leader.get("mode", "ask"),
        "candidates": [str(c) for c in
                       (leader.get("shared") or {}).get("candidates") or []],
        "workspace": doc.get("workspace") or "",
        "agents": len(workspec._list(doc, "agents")),
        "issues": len(workspec._list(doc, "issues")),
        **_board(doc),
        "workspaces": _registered(),
    }


def _default_board(board_dir: str):
    from .. import milestone
    return milestone.CliBoard(board_dir)


def _epic_planner(board_dir: str, name: str, open_board: Callable) -> dict:
    """What the board's milestone epic of spec ``name`` records: its id, its
    planner block (None when there is no epic, a first import), and why the
    board could not be read. Read-only: ``claunch beads list`` and ``show``."""
    from .. import milestone
    out = {"epic": "", "board": None, "board_error": ""}
    ref = milestone.epic_ref(name)
    try:
        board = open_board(board_dir)
        rows = [r for r in board.list_label(f"spec:{name}")
                if r.get("external_ref") == ref]
        if len(rows) > 1:
            out["board_error"] = (f"{len(rows)} issues carry external ref {ref!r} "
                                  f"({', '.join(str(r['id']) for r in rows)})")
        elif rows:
            out["epic"] = str(rows[0]["id"])
            rec = workspec_import.recorded_planner(
                board.show(out["epic"]).get("description") or "")
            if isinstance(rec, dict):
                out["board"] = workspec.planner_record(rec)
            else:
                out["board_error"] = f"{out['epic']}: the epic records no readable planner block"
    except Exception as exc:  # the comparison is a hint; the import checks again
        out["board_error"] = str(exc) or type(exc).__name__
    return out


#: How long check reuses a board's epic reading (claunch-nau1i). The page
#: checks after every pause in typing, and the reading is two ``claunch
#: beads`` subprocesses (measured 1.4-1.8 s for list and 2.4 s for show on
#: this machine), so without reuse every check of a milestone spec waited
#: up to ~4 s for a value that does not change while the text is edited.
#: An import of the board drops its entries; a planner edit made elsewhere
#: (the 에픽 관리 pane) shows after at most this long.
PLANNER_TTL = 30.0


class EpicPlannerCache:
    """:func:`_epic_planner` readings by (board directory, spec name), each
    reused for ``ttl`` seconds. Thread-safe: check reads it off the loop."""

    def __init__(self, ttl: float = PLANNER_TTL,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl, self.clock = ttl, clock
        self._lock = threading.Lock()
        self._rows: Dict[tuple, tuple] = {}

    def get(self, board_dir: str, name: str, read: Callable[[], dict]) -> dict:
        key = (board_dir, name)
        with self._lock:
            hit = self._rows.get(key)
            if hit is not None and self.clock() - hit[0] < self.ttl:
                return dict(hit[1])
        value = read()
        with self._lock:
            self._rows[key] = (self.clock(), value)
        return dict(value)

    def drop(self, board_dir: str) -> None:
        with self._lock:
            for key in [k for k in self._rows if k[0] == board_dir]:
                del self._rows[key]


def planner_view(doc: dict, board_dir: str, open_board: Callable,
                 cache: Optional[EpicPlannerCache] = None) -> Optional[dict]:
    """The spec's planner block and the one the board's milestone epic
    records, for the preview (claunch-nau1i). None for a spec without
    ``planner``.

    ``board`` is None when there is no board to read (no workspace), or the
    board holds no epic for this spec (a first import); ``board_error`` says
    why the board could not be read. It never fails the check: the import
    compares the same two blocks itself and refuses a difference. With
    ``cache`` the board part is a reading at most ``cache.ttl`` old."""
    planner = doc.get("planner")
    if not isinstance(planner, dict):
        return None
    out = {"spec": workspec.planner_record(planner), "epic": "",
           "board": None, "board_error": ""}
    if not board_dir:
        return out
    name = str(doc.get("name") or "")
    read = lambda: _epic_planner(board_dir, name, open_board)  # noqa: E731
    out.update(cache.get(board_dir, name, read) if cache is not None else read())
    return out


def _default_backend(doc: dict, board: str, person: Optional[dict] = None) -> workspec_import.Backend:
    """The import's backend. A person's import (the page, not an agent)
    creates each child with the profile/model its spec names, as the Fleet
    page's launch does (:class:`fleet_api.FleetBackend`); an agent's goes
    through the HTTP spawn route and its policy."""
    from ..daemon_client import ensure_running
    if person is not None:
        from .fleet_api import FleetBackend
        return FleetBackend(ensure_running(auto_start=False), board, **person)
    return workspec_import.DaemonBackend(ensure_running(auto_start=False), board)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


#: Job states. ``cancelling`` is a running job whose cancel was asked: it
#: stops before the next action.
RUNNING, CANCELLING, DONE, FAILED, CANCELLED = (
    "running", "cancelling", "done", "failed", "cancelled")
ACTIVE = (RUNNING, CANCELLING)
#: Finished jobs kept for the page to read back; older ones are dropped.
KEEP_FINISHED = 20


class ImportJob:
    """One import in flight or finished. The executor's thread writes the
    progress fields under ``_lock``; the routes read them through
    :meth:`view`."""

    def __init__(self, spec: str, summary: dict, actor: str) -> None:
        self.id = "sij-" + secrets.token_hex(4)
        self.spec = spec
        self.summary = summary
        self.actor = actor
        self.state = RUNNING
        self.done = 0
        self.total = 0
        self.current = ""
        self.log: List[dict] = []
        self.error = ""
        #: The HTTP status ``POST /api/spec/import`` answers for this job.
        self.status: Optional[int] = None
        self.resumable = False
        #: Set only when the import filed one (a milestone spec).
        self.proposal: Optional[dict] = None
        self.has_proposal = False
        self.started_at = _now()
        self.finished_at = ""
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self.task: Optional[asyncio.Task] = None

    # -- written from the executor's thread ----------------------------- #

    def progress(self, done: int, total: int, current: Optional[dict],
                 log: List[dict]) -> None:
        with self._lock:
            self.done, self.total = done, total
            self.current = workspec_import.describe(current) if current else ""
            self.log = list(log)

    def cancelled(self) -> bool:
        return self._cancel.is_set()

    # -- written on the loop --------------------------------------------- #

    def cancel(self) -> None:
        self._cancel.set()
        with self._lock:
            if self.state == RUNNING:
                self.state = CANCELLING

    def finish(self, state: str, status: int, *, error: str = "",
               log: Optional[List[dict]] = None, resumable: bool = False) -> None:
        with self._lock:
            self.state = state
            self.status = status
            self.error = error
            if log is not None:
                self.log = list(log)
            self.resumable = resumable
            self.current = ""
            if state == DONE:
                self.done = self.total
            self.finished_at = _now()

    @property
    def active(self) -> bool:
        return self.state in ACTIVE

    def view(self, *, since: Optional[int] = None, with_log: bool = True) -> dict:
        with self._lock:
            out = {
                "id": self.id, "spec": self.spec, "summary": self.summary,
                "actor": self.actor, "state": self.state,
                "done": self.done, "total": self.total,
                "current": self.current, "log_count": len(self.log),
                "error": self.error, "status": self.status,
                "resumable": self.resumable,
                "started_at": self.started_at, "finished_at": self.finished_at,
            }
            if self.has_proposal:
                out["fleet_proposal"] = self.proposal
            if with_log:
                start = max(0, since or 0)
                out["log"] = self.log[start:]
                out["log_from"] = start
        return out

    def reply(self) -> web.Response:
        """The answer ``POST /api/spec/import`` gave before jobs existed."""
        if self.state == DONE:
            body = {"ok": True, "log": self.log, "spec": self.summary}
            if self.has_proposal:
                body["fleet_proposal"] = self.proposal
            return web.json_response(body)
        if self.status == 400:
            return web.json_response({"error": self.error}, status=400)
        body = {"error": self.error, "log": self.log,
                "resumable": self.resumable, "job": self.id}
        if self.state == CANCELLED:
            body["cancelled"] = True
        return web.json_response(body, status=self.status or 500)


class ImportJobs:
    """The daemon's import jobs, newest last. Touched on the loop only."""

    def __init__(self) -> None:
        self._jobs: Dict[str, ImportJob] = {}

    def get(self, job_id: str) -> Optional[ImportJob]:
        return self._jobs.get(job_id)

    def running(self, spec: str) -> Optional[ImportJob]:
        for job in self._jobs.values():
            if job.spec == spec and job.active:
                return job
        return None

    def add(self, job: ImportJob) -> None:
        self._jobs[job.id] = job
        finished = [j for j in self._jobs.values() if not j.active]
        for old in finished[:-KEEP_FINISHED] if len(finished) > KEEP_FINISHED else []:
            del self._jobs[old.id]

    def all(self) -> List[ImportJob]:
        return list(reversed(list(self._jobs.values())))


def install(app, backend: Optional[
        Callable[[dict, str], workspec_import.Backend]] = None,
            board: Optional[Callable[[str], object]] = None):
    """Add the routes. ``backend(doc, board_dir)`` builds the executor's
    backend for a spec (tests pass a fake; the default writes through
    ``claunch beads`` in ``board_dir`` and this daemon's API).
    ``board(board_dir)`` opens the board check reads the milestone epic's
    planner block from (default :class:`claude_launcher.milestone.CliBoard`)."""
    make_backend = backend or _default_backend
    open_board = board or _default_board
    epic_planners = EpicPlannerCache()
    # The approval card an unregistered workspace waits behind. Installed
    # here because the spec page is where that question is asked; a test that
    # passes its own gate can look one up on the app afterwards.
    workspace_gate.install(app)

    async def body_of(request) -> dict:
        try:
            body = await request.json()
        except (ValueError, UnicodeError):
            body = None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(
                text='{"error": "body must be a JSON object"}',
                content_type="application/json")
        return body

    def fail(status: int, error: str, **extra) -> web.Response:
        return web.json_response({"error": error, **extra}, status=status)

    def parse(body: dict):
        text = body.get("yaml")
        if not isinstance(text, str) or not text.strip():
            return None, fail(400, "'yaml' must be the spec's text")
        try:
            doc = workspec.load(text)
        except workspec.SpecError as exc:
            errs = [str(exc)]
            return None, fail(400, str(exc), errors=errs,
                              lines=workspec.locate(text, errs))
        errs = workspec.validate(doc)
        if errs:
            return None, fail(400, f"{len(errs)} problem(s) in the spec",
                              errors=errs, lines=workspec.locate(text, errs))
        chosen = body.get("workspace") or ""
        if not isinstance(chosen, str):
            return None, fail(400, "'workspace' must be a registered "
                                   "workspace name", workspace_error=True)
        if chosen:
            named = str(doc.get("workspace") or "")
            if named and named != chosen:
                return None, fail(
                    400, f"the spec names workspace {named!r}; the body's "
                         f"{chosen!r} would contradict it", workspace_error=True)
            # Every action takes it from here: the board, `file`
            # references and the spawned sessions' workspace.
            doc = {**doc, "workspace": chosen}
        return doc, None

    async def check(request):
        doc, bad = parse(await body_of(request))
        if bad:
            return bad
        summary = _summary(doc)
        planner = await asyncio.to_thread(
            planner_view, doc, summary["board_dir"], open_board, epic_planners)
        return web.json_response({"errors": [], "spec": summary,
                                  "preview": workspec.preview(doc),
                                  "planner": planner})

    def planned(doc: dict, body: dict):
        leader = body.get("leader") or ""
        if not isinstance(leader, str):
            return None, fail(400, "'leader' must be own or shared:<session>")
        try:
            return workspec.plan(doc, leader), None
        except workspec.SpecError as exc:
            # The leader choice is the importer's: say so as an answer the
            # page can show beside the choice, not as a broken spec.
            return None, fail(400, str(exc), leader_error=True)

    async def plan(request):
        from . import actors
        actor = actors.from_request(request)
        allowed, why = permissions.allows("spec.plan", actor)
        if not allowed:
            return fail(403, why, permission_error=True,
                        permission_action="spec.plan")
        body = await body_of(request)
        doc, bad = parse(body)
        if bad:
            return bad
        actions, bad = planned(doc, body)
        if bad:
            return bad
        return web.json_response({
            "spec": _summary(doc), "actions": actions,
            "lines": [workspec_import.describe(a) for a in actions],
        })

    jobs = ImportJobs()
    app["spec_import_jobs"] = jobs

    def import_denied(actor: dict) -> Optional[web.Response]:
        allowed, why = permissions.allows("spec.import", actor)
        if not allowed:
            return fail(403, why, permission_error=True,
                        permission_action="spec.import")
        return None

    async def start_job(request):
        """Check an import request and start its job.

        Returns ``(job, None)``, or ``(None, response)`` for every answer
        that is not a started job: the 4xx refusals, the 202 approval card of
        an unregistered workspace, and the 409 of a spec whose job is still
        running (the response carries that job, so the page can show it)."""
        from . import actors
        actor = actors.from_request(request)
        denied = import_denied(actor)
        if denied is not None:
            return None, denied
        body = await body_of(request)
        doc, bad = parse(body)
        if bad:
            return None, bad
        _, bad = planned(doc, body)
        if bad:
            return None, bad
        profile = body.get("profile") or ""
        if not isinstance(profile, str):
            return None, fail(400, "'profile' must be a profile name")
        board = _board(doc)
        if board["board_error"]:
            # An unregistered workspace is the one place the import stops
            # for a question rather than an error: the person is shown the
            # directory the server itself checked and can register it in one
            # click (§4). An agent never gets the card — it cannot decide
            # what a person is asked, so it is simply refused.
            approval = await _unknown_workspace(request, doc, actor)
            if approval is not None:
                return None, approval
            return None, fail(400, board["board_error"], workspace_error=True)

        name = str(doc.get("name") or "")
        busy = jobs.running(name)
        if busy is not None:
            # Two imports of one spec would race on the same board and mesh
            # (each finds the other's half-made items missing and writes
            # them again). The running one is answered, not replaced: the
            # text that started it may differ from this one.
            return None, fail(
                409, f"an import of spec {name!r} is already running "
                     f"(job {busy.id}); wait for it or cancel it",
                already_running=True, job=busy.view(with_log=False))

        person = None
        if backend is None and actor.get("kind") != actors.AGENT:
            person = {"app": request.app, "loop": asyncio.get_running_loop(),
                      "actor": actor}
        job = ImportJob(name, _summary(doc),
                        str(actor.get("name") or actor.get("kind") or ""))

        def work():
            built = (make_backend(doc, board["board_dir"], person) if person
                     else make_backend(doc, board["board_dir"]))
            return workspec_import.execute(
                doc, built,
                leader_choice=body.get("leader") or "",
                profile=profile, base_dir=board["board_dir"],
                progress=job.progress, cancelled=job.cancelled)

        async def drive():
            try:
                log = await asyncio.to_thread(work)
            except workspec.SpecError as exc:
                job.finish(FAILED, 400, error=str(exc))
                return
            except workspec_import.SpecCancelled as exc:
                job.finish(CANCELLED, 409, error=str(exc),
                           log=getattr(exc, "log", []), resumable=True)
                return
            except Exception as exc:  # stopped mid-way: what ran is kept
                # A refusal by the rerun checks wrote nothing, and the same
                # spec refuses again: not resumable.
                job.finish(FAILED, 409, error=str(exc),
                           log=getattr(exc, "log", []),
                           resumable=not isinstance(
                               exc, workspec_import.SpecRefused))
                return
            if job.cancelled():
                # Asked after the last action began: every action ran, but
                # the person said stop, so no proposal is filed. A rerun
                # finds everything and files it.
                job.finish(CANCELLED, 409, log=log, resumable=True,
                           error="import cancelled after its last action; "
                                 "no Fleet proposal was filed")
                return
            # A milestone spec's import ends with a Fleet proposal for its
            # epic (claunch-dwwyx): the person checks the worker count and
            # starts it. The CLI asks for the same through
            # /api/fleet/import-proposal.
            propose = request.app.get("fleet_import_proposal")
            if propose is not None and doc.get("planner"):
                session = str(actor.get("name") or "") \
                    if actor.get("kind") == actors.AGENT else ""
                try:
                    job.proposal = await asyncio.to_thread(
                        propose, doc, profile=profile, session=session)
                except Exception as exc:
                    job.finish(FAILED, 500, log=log,
                               error=f"the import ran; filing its Fleet "
                                     f"proposal failed: {exc}")
                    return
                job.has_proposal = True
            job.finish(DONE, 200, log=log)

        async def drive_board():
            # The import writes this board: a reading taken before or
            # during it no longer says what the epic records.
            epic_planners.drop(board["board_dir"])
            try:
                await drive()
            finally:
                epic_planners.drop(board["board_dir"])

        jobs.add(job)
        job.task = asyncio.ensure_future(drive_board())
        return job, None

    async def run_import(request):
        """The import as one request: the job, waited for. The answer is
        the one this route gave before jobs existed."""
        job, answer = await start_job(request)
        if answer is not None:
            return answer
        # A dropped connection must not cancel the job: shielded, it runs
        # on and the page can still find it.
        await asyncio.shield(job.task)
        return job.reply()

    async def job_start(request):
        job, answer = await start_job(request)
        if answer is not None:
            return answer
        return web.json_response({"ok": True, "job": job.view()}, status=202)

    def find(request) -> ImportJob:
        job = jobs.get(request.match_info["job"])
        if job is None:
            raise web.HTTPNotFound(
                text='{"error": "no such import job (a daemon restart '
                     'forgets them)"}', content_type="application/json")
        return job

    async def job_list(request):
        spec = request.query.get("spec") or ""
        state = request.query.get("state") or ""
        rows = [j.view(with_log=False) for j in jobs.all()
                if (not spec or j.spec == spec)
                and (not state or j.state == state
                     or (state == "active" and j.active))]
        return web.json_response({"jobs": rows})

    async def job_get(request):
        job = find(request)
        raw = request.query.get("since") or "0"
        try:
            since = int(raw)
        except ValueError:
            return fail(400, "'since' must be a log row number")
        return web.json_response({"job": job.view(since=since)})

    async def job_cancel(request):
        from . import actors
        denied = import_denied(actors.from_request(request))
        if denied is not None:
            return denied
        job = find(request)
        if not job.active:
            return fail(409, f"import job {job.id} already ended "
                             f"({job.state})", job=job.view(with_log=False))
        job.cancel()
        return web.json_response({"ok": True, "job": job.view(with_log=False)})

    async def _unknown_workspace(request, doc: dict, actor: dict):
        """The approval card for a ``workspace:`` this machine does not know.

        Returns a response when the import waits on a person, or None when
        this is not that case (the caller then reports the ordinary error).
        The three answers a person can give live on
        ``/api/workspace-requests`` (:mod:`workspace_gate`); this route only
        files the question.
        """
        import os
        name = str(doc.get("workspace") or "").strip()
        if not name:
            return None
        from .. import workspaces
        if workspaces.get(name) is not None:
            return None          # registered after all: the caller retries
        candidate = workspace_gate.candidate_path(doc) \
            or os.path.join(os.getcwd(), name)
        check = workspace_gate.check_candidate(candidate)
        if not check["ok"]:
            return fail(400, check["why"], workspace_error=True,
                        workspace_check=check)
        if actor.get("kind") == "agent":
            return fail(
                403,
                f"workspace {name!r} is not registered here. Registering one "
                f"is a person's decision — an agent's import of an unknown "
                f"workspace is refused without asking anyone to approve it. "
                f"Ask the user to run 'claunch workspace add {candidate} "
                f"--name {name}', or to import this spec from the dashboard.",
                workspace_error=True, workspace_check=check)
        gate = request.app.get("workspace_gate")
        if gate is None:
            return fail(400, f"workspace {name!r} is not registered and no "
                             "approval gate is available",
                        workspace_error=True, workspace_check=check)
        try:
            row = gate.submit(workspace=name, candidate=candidate,
                              actor=actor)
        except workspace_gate.GateError as exc:
            return fail(400, str(exc), workspace_error=True,
                        workspace_check=check)
        return web.json_response({
            "ok": False, "pending": True,
            "request": row,
            "error": (f"workspace {name!r} is not registered. Approve "
                      f"registering {candidate} (the server checked it: a "
                      "beads board is there) to continue the import, or "
                      "reject it — rejection writes nothing."),
            "workspace_error": True, "workspace_check": check,
        }, status=202)

    async def template(_request):
        return web.json_response({"yaml": workspec.TEMPLATE})

    app.router.add_get("/api/spec/template", template)
    app.router.add_post("/api/spec/check", check)
    app.router.add_post("/api/spec/plan", plan)
    app.router.add_post("/api/spec/import", run_import)
    app.router.add_post("/api/spec/import-jobs", job_start)
    app.router.add_get("/api/spec/import-jobs", job_list)
    app.router.add_get("/api/spec/import-jobs/{job}", job_get)
    app.router.add_post("/api/spec/import-jobs/{job}/cancel", job_cancel)
