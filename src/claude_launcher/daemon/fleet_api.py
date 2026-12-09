"""Dashboard routes for fleet presets (``#/fleet``): list, save, delete,
check, expand and launch; and the epic manager (``/api/fleet/epics``),
whose 「에픽 삭제」 removes a spec's issues from the board
(``/api/fleet/epics/<spec>/delete-preview`` and ``/delete``,
:mod:`claude_launcher.spec_delete`).

A preset (:mod:`claude_launcher.fleet`) is a reusable tree of agent groups.
A launch expands it into a work spec and imports that spec with the same
executor the 명세 import modal and ``claunch spec import`` use
(:mod:`claude_launcher.workspec_import`), so what the Fleet page previews is
what the import plans.

``POST /api/fleet/expand`` and ``/launch`` take ``{"preset": <name>}`` or
``{"yaml": <preset text>}`` (the editor's unsaved text) plus ``launch``
(see :func:`claude_launcher.fleet.expand`). The daemon fills in what the
page cannot know: whether the named mesh exists (attach instead of create)
and what each group's ``tier`` resolves to today (``model_tiers``).

Launch is a person's action. Its children are created with the profile and
model the person picked for each member (:func:`api.spawn_child_as_person`),
which the spawn policy refuses an agent unless ``spawn.allow_profile`` is
set. So the route asks the ``permissions`` table (``fleet.launch``), whose
default refuses an agent: an agent that wants a fleet writes a work spec and
asks the person to import it. The other entry points of the same kind —
``spec.import``, ``spec.plan``, ``workspace.register`` — are decided in the
same table (:mod:`claude_launcher.permissions`), so one axis is not answered
in two places.

What an agent may do is *propose* a launch (``/api/fleet/proposals``,
:mod:`.fleet_proposals`, claunch-9t953): the preset and launch body are held
to the same checks a launch is, and the proposal waits -- with no deadline --
until a person opens it as the prefilled launch form and launches it (the
``proposal`` field of ``/launch``) or declines it.

A preset's own declaration (claunch-85vet, :mod:`claude_launcher.fleet_preflight`):
``POST /api/fleet/inputs`` answers the candidates of its choice inputs on the
chosen workspace's board, ``POST /api/fleet/preflight`` its checks for a
launch body. ``/launch`` runs the same checks again and refuses (400,
``preflight_error``) when one fails. Every launch that gets that far is
recorded (:mod:`.fleet_launches`, ``GET /api/fleet/launches``).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Callable, Optional

import yaml
from aiohttp import web

from .. import (fleet, fleet_preflight, milestone, permissions, spec_delete, workspec,
               workspec_import)
from . import (actors, fleet_launches, fleet_proposals, fleet_status, milestone_queue, paths,
               spawn_delegation)

log_ = logging.getLogger(__name__)


def dump(doc: dict) -> str:
    """A preset as the daemon writes it: key order kept, unicode as is."""
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, width=100)


def _tiers(tier_id: str):
    from . import model_tiers
    try:
        got = model_tiers.resolve(tier_id)
    except Exception:  # an unreadable tier table resolves nothing
        return None
    if not got:
        return None
    profile, _harness, model = got
    return profile, ("" if model == model_tiers.DEFAULT_MODEL else model)


def _tier_ids() -> list:
    from . import model_tiers
    try:
        block = model_tiers.load()
    except Exception:
        return []
    return [t.get("id") for t in (block or {}).get("tiers") or [] if isinstance(t, dict)]


class FleetBackend(workspec_import.DaemonBackend):
    """The spec executor's backend for a person's launch: a child is created
    in-process with the member's own profile and model
    (:func:`api.spawn_child_as_person`); everything else -- the board, the
    mesh, the top-level root -- goes the :class:`DaemonBackend` way."""

    def __init__(self, client, board_cwd: str, *, app, loop, actor: dict) -> None:
        super().__init__(client, board_cwd)
        self.app, self.loop, self.actor = app, loop, actor

    def spawn(self, parent, body):
        if parent is None:
            return super().spawn(parent, body)
        from . import api
        fut = asyncio.run_coroutine_threadsafe(
            api.spawn_child_as_person(self.app, parent, body, actor=self.actor),
            self.loop)
        status, payload = fut.result()
        if status >= 400:
            raise workspec_import.SpecImportError(
                f"spawn under {parent} refused ({status}): "
                f"{payload.get('error') or payload}")
        return str((payload.get("session") or {}).get("name") or payload.get("name"))


def _default_backend(doc: dict, board: str, *, app, loop, actor) -> workspec_import.Backend:
    from ..daemon_client import ensure_running
    return FleetBackend(ensure_running(auto_start=False), board,
                        app=app, loop=loop, actor=actor)


def started_sessions(log) -> list:
    """The sessions a launch's import log says it created or reused."""
    return [str(r.get("detail")) for r in log or []
            if isinstance(r, dict) and r.get("do") == "spawn" and r.get("detail")]


#: Session statuses that mean a scheduler is no longer running.
GONE = ("exited", "unknown", "")


def _default_board(board_dir: str):
    return milestone.CliBoard(board_dir)


class DaemonDoorBoard:
    """A board for :mod:`claude_launcher.spec_delete` inside the daemon:
    reads go to ``reads`` (the epic manager's ``claunch beads`` board),
    ``delete`` to the daemon's own :meth:`daemon.beads.Board.br` -- the one
    door the board call policy opens ``delete`` at (``BOARD_CALL_ALLOWED``'s
    ``doors``; ``claunch beads delete`` from a shell is refused). ``run`` is
    called from a worker thread, so the coroutine is handed to ``loop``."""

    def __init__(self, reads, beads, root: str, loop) -> None:
        self.reads, self.beads, self.root, self.loop = reads, beads, root, loop

    def run(self, args):
        if not args or args[0] != "delete":
            return self.reads.run(args)
        if self.beads is None:
            raise milestone.MilestoneError("the daemon's board is not available here")
        from pathlib import Path
        from ..cli_beads import BeadsError
        from .beads import BeadsUnavailable
        fut = asyncio.run_coroutine_threadsafe(
            self.beads.br(Path(self.root), list(args)), self.loop)
        try:
            return fut.result()
        except (BeadsError, BeadsUnavailable) as exc:
            raise milestone.MilestoneError(f"claunch beads delete failed: {exc}") from exc


def install(app, backend: Optional[Callable[..., workspec_import.Backend]] = None,
            proposals: Optional[fleet_proposals.FleetProposals] = None,
            board: Optional[Callable[[str], object]] = None,
            http_probe: Optional[fleet_preflight.HttpProbe] = None,
            planner_probe: Optional[fleet_preflight.PlannerProbe] = None,
            queue: Optional[milestone_queue.MilestoneQueue] = None,
            queue_timer: bool = True):
    """Add the routes. ``backend(doc, board_dir, app=, loop=, actor=)``
    builds the executor's backend (tests pass a fake). ``proposals`` is the
    proposal store (default: one in memory, without a terminal to tell); its
    thread mirror is wired here when it has none. ``board(board_dir)`` is the
    board a preset's candidates and checks read (default: ``claunch beads``
    there), ``http_probe(url)`` the ``http`` check's request,
    ``planner_probe(planner)`` the ``planner`` check's (claunch-571cs). ``queue`` is
    the milestone queue (default: one in memory); ``queue_timer`` False keeps
    the daemon's periodic look at it off (tests call
    ``app["milestone_queue_tick"]`` themselves)."""
    make_backend = backend or _default_backend
    make_board = board or _default_board
    if proposals is None:
        proposals = fleet_proposals.FleetProposals()
    if proposals.on_change is None:
        proposals.on_change = fleet_proposals.ThreadMirror(lambda: app.get("threads"))
    app["fleet_proposals"] = proposals

    def fail(status: int, error: str, **extra) -> web.Response:
        return web.json_response({"error": error, **extra}, status=status)

    async def body_of(request) -> dict:
        try:
            body = await request.json()
        except (ValueError, UnicodeError):
            body = None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text='{"error": "body must be a JSON object"}',
                                     content_type="application/json")
        return body

    def meshes(request) -> set:
        mm = request.app.get("mesh")
        try:
            return {m.name for m in mm.list()} if mm is not None else set()
        except Exception:
            return set()

    def text_of(body: dict) -> str:
        """The preset text a body carries: ``yaml``, or the editor's
        structured ``doc`` dumped the one way the daemon writes presets."""
        if isinstance(body.get("doc"), dict):
            return dump(body["doc"])
        text = body.get("yaml")
        return text if isinstance(text, str) else ""

    def preset_of(body: dict):
        """(doc, error response) for the body's preset: a saved name, or
        the editor's text or document."""
        text = text_of(body)
        try:
            if text.strip():
                doc = fleet.load(text)
            else:
                doc, _ = fleet.get_preset(str(body.get("preset") or ""))
        except fleet.FleetError as exc:
            return None, fail(400, str(exc), errors=[str(exc)])
        errs = fleet.validate(doc)
        if errs:
            return None, fail(400, f"{len(errs)} problem(s) in the preset", errors=errs)
        return doc, None

    def expanded(request, body: dict):
        doc, bad = preset_of(body)
        if bad:
            return None, None, bad
        launch = body.get("launch") or {}
        if not isinstance(launch, dict):
            return None, None, fail(400, "'launch' must be an object")
        errs = fleet.check_launch(doc, launch)
        if errs:
            return None, None, fail(400, "; ".join(errs), launch_error=True,
                                    errors=errs)
        mesh =str(launch.get("mesh") or "").strip()
        launch = {**launch, "mesh_exists": bool(mesh) and mesh in meshes(request)}
        try:
            out = fleet.expand(doc, launch, tiers=_tiers)
        except fleet.FleetError as exc:
            return None, None, fail(400, str(exc), launch_error=True)
        return doc, out, None

    def board_of(workspace: str):
        """(board, board_dir, error) for a registered workspace's board."""
        if not workspace:
            return None, "", "choose the registered workspace the board and sessions use"
        try:
            where = workspec_import.board_dir({"workspace": workspace})
        except workspec.SpecError as exc:
            return None, "", str(exc)
        return make_board(where), where, ""

    def run_preflight(doc: dict, launch: dict) -> dict:
        """The preset's checks for ``launch``: ``{checks, ok, board_dir,
        board_error}``. No declared check: ok with no rows."""
        if not doc.get("preflight"):
            return {"checks": [], "ok": True, "board_dir": "", "board_error": ""}
        b, where, err = board_of(str(launch.get("workspace") or "").strip())
        if b is None:
            rows = [{"id": c.get("id"), "label": c.get("label") or c.get("id"),
                     "check": c.get("check"), "severity": "error", "ok": False, "detail": err}
                    for c in doc.get("preflight") or []]
        else:
            rows = fleet_preflight.preflight(doc, launch, b, http=http_probe,
                                             planner_check=planner_probe, base_dir=where)
        # A failed warning row is shown and does not stop the launch
        # (claunch-2qae0); ``ok`` is "nothing blocks".
        return {"checks": rows, "ok": not fleet_preflight.blocking(rows),
                "board_dir": where, "board_error": err}

    async def inputs(request):
        """The candidates of the preset's choice inputs on ``workspace``'s
        board: ``{inputs: [<launch_inputs row> + candidates, error], ...}``."""
        body = await body_of(request)
        doc, bad = preset_of(body)
        if bad:
            return bad
        workspace = str(body.get("workspace") or "").strip()
        rows = [r for r in fleet.launch_inputs(doc) if r.get("input")]
        b, where, err = board_of(workspace) if any(r.get("candidates") for r in rows) \
            else (None, "", "")
        got = await asyncio.to_thread(fleet_preflight.candidates, doc, b) if b is not None else {}
        for r in rows:
            if r.get("candidates"):
                one = got.get(r["input"]) or {"candidates": [], "error": err}
                r["choices"] = [{k: v for k, v in c.items() if k != "planner"}
                                for c in one["candidates"]]
                r["error"] = one["error"]
        return web.json_response({"inputs": rows, "workspace": workspace,
                                  "board_dir": where, "board_error": err})

    async def preflight(request):
        body = await body_of(request)
        doc, bad = preset_of(body)
        if bad:
            return bad
        launch = body.get("launch") or {}
        if not isinstance(launch, dict):
            return fail(400, "'launch' must be an object")
        return web.json_response(await asyncio.to_thread(run_preflight, doc, launch))

    async def launches(request):
        try:
            limit = int(request.query.get("limit") or 50)
        except ValueError:
            limit = 50
        return web.json_response({"launches": await asyncio.to_thread(
            fleet_launches.list_records, limit)})

    def keep(**rec) -> Optional[dict]:
        try:
            return fleet_launches.record(**rec)
        except OSError:   # the record is a log; a full disk does not undo a launch
            return None

    def delegate(spec: dict, out: dict, board: str, log, kept: Optional[dict],
                 actor: dict, who: str) -> list:
        """Record ``out["delegations"]`` for the launch's root session. The
        root is the session the import made under ``<mesh>-<root handle>``;
        a root the log does not show started holds nothing."""
        rows = out.get("delegations") or []
        if not rows:
            return []
        started = started_sessions(log)
        keeps_board = workspec_import.worktree_keeps_board(spec, board)
        made = []
        for d in rows:
            holder = f"{workspec.mesh_name(spec)}-{d['holder_handle']}"
            if holder not in started:
                continue
            group = {**d, "worktree": spawn_delegation.worktree_template(spec["name"],
                                                                           keeps_board)}
            try:
                made.append(spawn_delegation.record(
                    launch=(kept or {}).get("id") or "", holder=holder, group=group,
                    by=who, by_actor=actor))
            except OSError as exc:
                log_.warning("fleet: delegation for %s not recorded: %s", holder, exc)
        return made

    async def list_presets(_request):
        rows = await asyncio.to_thread(fleet.list_presets)
        for row in rows:
            if not row["errors"]:
                d = fleet.load(row["yaml"])
                row["groups"] = fleet.groups(d)
                row["shape"] = fleet.shape(d)
                row["inputs"] = fleet.launch_inputs(d)
        return web.json_response({
            "presets": rows, "default": fleet.DEFAULT_NAME,
            "kinds": list(fleet.KINDS), "issue_modes": list(fleet.ISSUE_MODES),
            "holders": [k for k in workspec.HOLDERS if k != "leader"],
            "max_count": fleet.MAX_COUNT, "max_agents": fleet.MAX_AGENTS,
            "tiers": _tier_ids(), "dir": str(fleet.presets_dir()),
        })

    async def check(request):
        """The editor's live check: 400 only for text that does not parse;
        otherwise the parsed ``doc``, its canonical ``yaml`` and the
        ``errors`` (empty: also the ``groups`` and the members ``shape``
        starts for ``params``)."""
        body = await body_of(request)
        text = text_of(body)
        try:
            doc = fleet.load(text) if text.strip() else \
                fleet.get_preset(str(body.get("preset") or ""))[0]
        except fleet.FleetError as exc:
            return fail(400, str(exc), errors=[str(exc)])
        out = {"doc": doc, "yaml": dump(doc), "errors": fleet.validate(doc)}
        if not out["errors"]:
            try:
                out["groups"] = fleet.groups(doc)
                out["shape"] = fleet.shape(doc, body.get("params") or {})
            except fleet.FleetError as exc:
                out["errors"] = [str(exc)]
        return web.json_response(out)

    async def save(request):
        body = await body_of(request)
        text = text_of(body)
        if not text.strip():
            return fail(400, "'yaml' (or 'doc') must be the preset")
        name = request.match_info["name"]
        try:
            doc = fleet.load(text)
            if doc.get("name") != name:
                return fail(400, f"the preset is named {doc.get('name')!r}, the "
                                 f"address {name!r}", errors=["name: must match the address"])
            row = await asyncio.to_thread(fleet.save_preset, text)
        except fleet.FleetError as exc:
            msg = str(exc)
            errs = [ln[2:] for ln in msg.splitlines() if ln.startswith("- ")] or [msg]
            return fail(400, msg, errors=errs)
        return web.json_response({"ok": True, "preset": row})

    async def delete(request):
        try:
            await asyncio.to_thread(fleet.delete_preset, request.match_info["name"])
        except fleet.FleetError as exc:
            return fail(404, str(exc))
        return web.json_response({"ok": True})

    async def expand(request):
        body = await body_of(request)
        _doc, out, bad = expanded(request, body)
        if bad:
            return bad
        spec = out["spec"]
        try:
            actions = workspec.plan(spec)
        except workspec.SpecError as exc:
            return fail(400, str(exc), launch_error=True)
        board = {"board_dir": "", "board_error": ""}
        if spec.get("workspace"):
            try:
                board["board_dir"] = workspec_import.board_dir(spec)
            except workspec.SpecError as exc:
                board["board_error"] = str(exc)
        else:
            board["board_error"] = "choose the registered workspace the board and sessions use"
        return web.json_response({
            "yaml": out["yaml"], "agents": out["agents"], "name": out["name"],
            "prefix": out["prefix"], "mesh": workspec.mesh_name(spec),
            "mesh_mode": spec["mesh"]["mode"], "preview": workspec.preview(spec),
            "lines": [workspec_import.describe(a) for a in actions], **board,
            "delegations": out.get("delegations") or [],
        })

    async def launch(request):
        actor = actors.from_request(request)
        allowed, why = permissions.allows("fleet.launch", actor)
        if not allowed:
            return fail(403, why + ". A fleet launch creates children on the "
                                 "profiles the person picked; write a work "
                                 "spec and ask the user to import it",
                        permission_error=True,
                        permission_action="fleet.launch")
        body = await body_of(request)
        rid = str(body.get("proposal") or "").strip()
        if rid:
            row = proposals.get(rid)
            if row is None:
                return fail(404, f"no fleet proposal {rid}")
            if str(body.get("preset") or "") != row.get("preset") or text_of(body).strip():
                return fail(400, f"fleet proposal {rid} is for the saved preset "
                                 f"{row.get('preset')!r}; launch it by that name")
        _doc, out, bad = expanded(request, body)
        if bad:
            return bad
        spec = out["spec"]
        if not spec.get("workspace"):
            return fail(400, "choose the registered workspace the board and sessions use",
                        workspace_error=True)
        try:
            board = workspec_import.board_dir(spec)
        except workspec.SpecError as exc:
            return fail(400, str(exc), workspace_error=True)
        loop = asyncio.get_running_loop()
        launch_body = body.get("launch") or {}
        default_profile = str(launch_body.get("default_profile") or "")
        who = actors.label(actor)
        record = {"preset": _doc.get("name") or str(body.get("preset") or ""),
                  "launch": launch_body, "name": out["name"],
                  "mesh": workspec.mesh_name(spec), "workspace": str(spec.get("workspace") or ""),
                  "board": board, "by": who, "proposal": rid}
        checked = await asyncio.to_thread(run_preflight, _doc, launch_body)
        if not checked["ok"]:
            # Held to the same checks the form showed: a red one is a refusal,
            # before anything is made (claunch-85vet).
            keep(**record, sessions=[], ok=False, preflight=checked["checks"],
                 error="preflight failed: " + ", ".join(
                     str(r["id"]) for r in fleet_preflight.blocking(checked["checks"])))
            return fail(400, "preflight failed: " + "; ".join(
                f"{r['label']}: {r['detail']}" for r in fleet_preflight.blocking(checked["checks"])),
                preflight_error=True, preflight=checked["checks"])
        if rid:
            # Held before anything is made: a second Launch on the same
            # proposal (the card and the thread, two tabs) is a 409 here.
            try:
                proposals.begin_launch(rid)
            except fleet_proposals.ProposalRefused as exc:
                return refused(exc)

        def work():
            return workspec_import.execute(
                spec, make_backend(spec, board, app=request.app, loop=loop, actor=actor),
                profile=default_profile, base_dir=board)

        try:
            log = await asyncio.to_thread(work)
        except Exception as exc:
            keep(**record, sessions=started_sessions(getattr(exc, "log", [])), ok=False,
                 error=str(exc), preflight=checked["checks"] or None)
            if rid:
                partial = started_sessions(getattr(exc, "log", []))
                if partial:   # sessions exist: the proposal was acted on
                    proposals.finish_launch(rid, launch=launch_body, decided_by=who, result={
                        "sessions": partial, "mesh": workspec.mesh_name(spec),
                        "name": out["name"], "error": str(exc)})
                else:
                    proposals.fail_launch(rid, str(exc))
            if isinstance(exc, workspec.SpecError):
                return fail(400, str(exc))
            # Stopped mid-way: what ran is kept. A refusal by the rerun
            # checks wrote nothing and refuses again for the same spec: not
            # resumable (as on the Spec page).
            return fail(409, str(exc), log=getattr(exc, "log", []),
                        resumable=not isinstance(exc, workspec_import.SpecRefused),
                        yaml=out["yaml"], name=out["name"], prefix=out["prefix"])
        reply = {"ok": True, "log": log, "yaml": out["yaml"],
                 "name": out["name"], "prefix": out["prefix"],
                 "mesh": workspec.mesh_name(spec)}
        kept = keep(**record, sessions=started_sessions(log), ok=True,
                    preflight=checked["checks"] or None)
        # The spawn delegations the launch carried (claunch-rlta1): written
        # once the root exists, against the launch record.
        reply["delegations"] = delegate(spec, out, board, log, kept, actor, who)
        if rid:
            reply["proposal"] = proposals.finish_launch(
                rid, launch=launch_body, decided_by=who, result={
                    "sessions": started_sessions(log), "mesh": reply["mesh"],
                    "name": out["name"]})
        return web.json_response(reply)

    # ------------------------------------------------------------ proposals
    def proposal_check(doc: dict, launch: dict):
        """(launch, resolved, error, extra) for a proposal whose shape
        already passed (claunch-ijzb9): its choice inputs are checked against
        the workspace board's candidates -- an epic id given for a spec name
        is resolved to that name -- and the preset's checks run as the launch
        would run them. ``error`` is ``""`` when it can start; ``extra`` the
        fields its refusal carries."""
        launch = fleet.normalize_inputs(doc, launch)
        if any(it.get("candidates") for it in fleet.declared_inputs(doc)):
            b, _where, err = board_of(str(launch.get("workspace") or "").strip())
            if b is None:
                return launch, [], f"cannot check the choice inputs: {err}", \
                    {"launch_error": True, "errors": [err]}
            launch, resolved, errs = fleet_preflight.resolve_choices(doc, launch, b)
            if errs:
                return launch, resolved, "; ".join(errs), {"launch_error": True, "errors": errs}
        else:
            resolved = []
        checked = run_preflight(doc, launch)
        if not checked["ok"]:
            red = fleet_preflight.blocking(checked["checks"])
            return launch, resolved, "preflight failed: " + "; ".join(
                f"{c['label']}: {c['detail']}" for c in red), \
                {"preflight_error": True, "preflight": checked["checks"]}
        return launch, resolved, "", {}

    def proposal_ready(doc: dict, launch: dict):
        """:func:`proposal_check` as (launch, resolved, error response): a
        proposal that would be refused at the start button is refused here,
        to the agent that made it."""
        launch, resolved, err, extra = proposal_check(doc, launch)
        return launch, resolved, (fail(400, err, **extra) if err else None)

    def live_milestones(epic_name: Optional[str] = None) -> list:
        """The recorded milestone launches (newest first) whose root session
        is still alive -- for ``epic_name`` only when it is given."""
        lookup = fleet_status._default_lookup(app)
        try:
            doc = fleet.get_preset(fleet.MILESTONE_NAME)[0]
        except fleet.FleetError:
            return []
        out = []
        for rec in fleet_launches.list_records(fleet_launches.MAX_LIST):
            if rec.get("preset") != fleet.MILESTONE_NAME or not rec.get("ok"):
                continue
            given = fleet.normalize_inputs(doc, {"inputs": dict(rec.get("inputs") or {})})
            epic = str(given["inputs"].get(fleet.planner_source(doc)) or "")
            if epic_name is not None and epic != epic_name:
                continue
            root = next(iter(rec.get("sessions") or []), "")
            info = lookup(root) if root else None
            if info and str(info.get("status") or "") not in GONE:
                out.append({"launch": rec.get("id"), "root": root, "mesh": rec.get("mesh"),
                            "status": info.get("status"), "epic": epic})
        return out

    def running_for(epic_name: str) -> Optional[dict]:
        """The latest recorded milestone launch for ``epic_name`` whose root
        session is still alive, or None."""
        live = live_milestones(epic_name)
        return {k: v for k, v in live[0].items() if k != "epic"} if live else None

    def import_proposal(doc: dict, *, profile: str = "", session: str = "") -> Optional[dict]:
        """After a spec import (claunch-dwwyx, requirement 4): for a
        milestone spec, file one Fleet proposal for its epic so the person
        only checks the worker count and starts it. Answers ``None`` for a
        spec that is not a milestone spec, else ``{status, why, ...}`` with
        status ``filed`` (``proposal``), ``skipped`` (a pending proposal for
        the epic, a live scheduler over it -- ``running`` names it -- a
        closed epic, no open scope) or ``refused`` (it could not start;
        ``why`` is the reason). Nothing here raises: the import stands."""
        if not doc.get("planner"):
            return None
        name = str(doc.get("name") or "")
        workspace = str(doc.get("workspace") or "").strip()
        try:
            preset = fleet.get_preset(fleet.MILESTONE_NAME)[0]
            b, _where, err = board_of(workspace)
            if b is None:
                return {"status": "refused", "why": err}
            epic = milestone.find_epic(b, name)
            if epic.get("status") == "closed":
                return {"status": "skipped", "epic": epic["id"],
                        "why": f"에픽 {epic['id']} 이 닫혀 있다"}
            st = milestone.state(b, name, prereq=milestone.PREREQ_NOT_READ)
            open_scopes = st["scopes"] - len(st["closed"])
            if open_scopes <= 0:
                return {"status": "skipped", "epic": epic["id"],
                        "why": f"에픽 {epic['id']} 에 열린 범위 이슈가 없다"}
            for row in proposals.list():
                if row.get("status") not in fleet_proposals.OPEN \
                        or row.get("preset") != fleet.MILESTONE_NAME:
                    continue
                given = fleet.normalize_inputs(preset, row.get("launch") or {})
                if str((given.get("inputs") or {}).get("epic") or "") == name:
                    return {"status": "skipped", "epic": epic["id"], "proposal": row,
                            "why": f"이 에픽의 제안 {row['id']} 이 이미 대기 중이다"}
            live = running_for(name)
            if live:
                return {"status": "skipped", "epic": epic["id"], "running": live,
                        "why": f"이 에픽의 스케줄러 {live['root']} 가 이미 실행 중이다"
                               f"(실행 기록 {live['launch']}, Fleet 현황 탭)"}
            launch = {"workspace": workspace, "inputs": {"epic": name}}
            if doc.get("project"):
                launch["project"] = str(doc["project"])
            if profile:
                launch["default_profile"] = profile
            errs = fleet.check_launch(preset, launch)
            if errs:
                return {"status": "refused", "epic": epic["id"], "why": "; ".join(errs)}
            launch, _resolved, why, extra = proposal_check(preset, launch)
            if why:
                return {"status": "refused", "epic": epic["id"], "why": why,
                        **({"preflight": extra["preflight"]} if "preflight" in extra else {})}
            row = proposals.submit(
                session=session or fleet_proposals.SPEC_IMPORT, preset=fleet.MILESTONE_NAME,
                launch=launch, supersede=False,
                reason=f"명세 {name} 를 import 했다 — 에픽 {epic['id']}, 열린 범위 "
                       f"{open_scopes}개. 워커 수와 프로필을 확인하고 실행한다.")
            return {"status": "filed", "epic": epic["id"], "proposal": row,
                    "why": f"Fleet 실행 제안 {row['id']} 을 올렸다"}
        except fleet_proposals.ProposalRefused as exc:
            return {"status": "refused", "why": exc.message}
        except (fleet.FleetError, milestone.MilestoneError, OSError) as exc:
            return {"status": "refused", "why": str(exc)}

    app["fleet_import_proposal"] = import_proposal

    # ------------------------------------------------ the milestone queue
    # (claunch-ptgkg, daemon/milestone_queue.py): uploaded milestone specs
    # wait here; a row's turn imports it and files its proposal.
    if queue is None:
        queue = milestone_queue.MilestoneQueue()
    app["milestone_queue"] = queue

    def queue_outside() -> str:
        """A live milestone the queue did not start, which the head waits
        for. A finished row's scheduler (still landing, freezing) does not
        hold the next turn."""
        mine = {r["name"] for r in queue.list() if r["status"] == milestone_queue.DONE}
        for live in live_milestones():
            if live["epic"] not in mine:
                return (f"마일스톤 {live['epic'] or '?'} 의 스케줄러 {live['root']} 가 실행 중이다"
                        f"(실행 기록 {live['launch']}) — 끝나면 다음 차례가 시작된다")
        return ""

    def queue_finished(row: dict):
        """(finished?, why) for the running row: its milestone is done, or
        its proposal was declined or withdrawn (then ``why`` says so)."""
        rid = row.get("proposal") or ""
        rec = proposals.get(rid) if rid else None
        if rec is not None and rec.get("status") in (fleet_proposals.DECLINED,
                                                     fleet_proposals.WITHDRAWN):
            return True, f"실행 제안 {rid} 이 {rec['status']} 되었다 — 마일스톤은 시작되지 않았다"
        b, _where, err = board_of(row.get("workspace") or "")
        if b is None:
            return False, err
        st = milestone.state(b, row["name"], prereq=milestone.PREREQ_NOT_READ)
        if st.get("next") == "done":
            check = milestone.closed_unapproved(b, row["name"])
            if check:   # closing the check approves nothing (claunch-f92qg)
                return False, (f"{row['name']}: 승인 기록 없음 — 확인 chore {check} 가 반영(CONFIRM "
                               f"LANDED) 없이 닫혔다(승인이 없거나 승인한 HEAD 가 병합되지 않았다). "
                               f"{milestone.APPROVE_WHERE}")
            return True, ""
        closed = len(st.get("closed") or [])
        return False, f"{row['name']} 진행 중 — 범위 {closed}/{st.get('scopes', 0)} 닫힘, next {st.get('next')}"

    def queue_start(row: dict, loop) -> dict:
        """Import the row's spec (the 명세 import executor) and file its Fleet
        proposal. The import is the daemon's, so the actor says so."""
        doc, errs = milestone_queue.parse(row.get("yaml") or "", row.get("workspace") or "")
        if doc is None:
            return {"ok": False, "error": "; ".join(errs)}
        try:
            where = workspec_import.board_dir(doc)
        except workspec.SpecError as exc:
            return {"ok": False, "error": str(exc)}
        actor = actors.make(actors.DAEMON, "milestone-queue")
        built = make_backend(doc, where, app=app, loop=loop, actor=actor)
        try:
            workspec_import.execute(doc, built, leader_choice="",
                                    profile=row.get("profile") or "", base_dir=where)
        except Exception as exc:  # a refused or stopped import: the row fails
            return {"ok": False, "error": f"import: {exc}"}
        out = import_proposal(doc, profile=row.get("profile") or "", session="") or {}
        status = out.get("status")
        if status == "refused":
            return {"ok": False, "epic": out.get("epic", ""),
                    "error": f"실행 제안을 올리지 못했다: {out.get('why')}"}
        prop = out.get("proposal") or {}
        return {"ok": True, "epic": out.get("epic", ""), "proposal": prop.get("id", ""),
                "note": "" if status == "filed" else str(out.get("why") or "")}

    queue_lock = asyncio.Lock()

    async def queue_tick() -> dict:
        loop = asyncio.get_running_loop()
        async with queue_lock:
            return await asyncio.to_thread(
                queue.tick, start=lambda row: queue_start(row, loop),
                finished=queue_finished, outside=queue_outside)

    app["milestone_queue_tick"] = queue_tick

    def queue_view(extra: Optional[dict] = None) -> web.Response:
        return web.json_response({"rows": queue.list(), "wait": queue.wait, **(extra or {})})

    def queue_refused(exc: milestone_queue.QueueRefused) -> web.Response:
        return fail(exc.status, exc.message, **exc.extra)

    def person_only(request, what: str):
        actor = actors.from_request(request)
        allowed, why = permissions.allows("spec.import", actor)
        if not allowed:
            return fail(403, f"{what}: {why}", permission_error=True,
                        permission_action="spec.import")
        return None

    async def queue_list(_request):
        return queue_view()

    # ------------------------------------------------ the epic manager
    # The Fleet page's 「에픽 관리」 (claunch-ej2vw): the open milestone epics
    # of a workspace's board, their planner values changed the way
    # ``claunch milestone planner --set`` changes them (milestone.set_planner,
    # PLANNER CHANGED comment and all), and an epic closed. Writes are a
    # person's, decided by the same ``spec.import`` row as the queue.

    def epics_view(workspace: str):
        """(response body, error response) for ``workspace``'s open epics."""
        b, where, err = board_of(workspace)
        if b is None:
            return None, fail(400, err, workspace_error=True)
        return (b, {"workspace": workspace, "board_dir": where,
                    "editable": list(milestone.PLANNER_EDITABLE)}), None

    async def epics_list(request):
        got, bad = epics_view(str(request.query.get("workspace") or "").strip())
        if bad:
            return bad
        b, out = got
        try:
            out["epics"] = await asyncio.to_thread(fleet_preflight.epic_rows, b)
        except (milestone.MilestoneError, OSError) as exc:
            return fail(502, str(exc), board_error=True)
        return web.json_response(out)

    async def epic_planner(request):
        bad = person_only(request, "changing an epic's planner values")
        if bad:
            return bad
        body = await body_of(request)
        got, bad = epics_view(str(body.get("workspace") or "").strip())
        if bad:
            return bad
        b, _out = got
        changes = body.get("set")
        if not isinstance(changes, dict) or not changes:
            return fail(400, "'set' must be an object of planner key -> value")
        who = actors.label(actors.from_request(request))
        try:
            out = await asyncio.to_thread(milestone.set_planner, b, request.match_info["spec"],
                                          {str(k): str(v) for k, v in changes.items()}, by=who)
        except milestone.MilestoneError as exc:
            return fail(400, str(exc))
        return web.json_response({"ok": True, **out})

    async def epic_close(request):
        bad = person_only(request, "closing a milestone epic")
        if bad:
            return bad
        body = await body_of(request)
        got, bad = epics_view(str(body.get("workspace") or "").strip())
        if bad:
            return bad
        b, _out = got
        name = request.match_info["spec"]
        live = running_for(name)
        if live:
            return fail(409, f"명세 {name} 의 스케줄러 {live['root']} 가 실행 중이다"
                             f"(실행 기록 {live['launch']}) — 스케줄러를 끝낸 뒤 닫는다", running=live)
        who = actors.label(actors.from_request(request))
        reason = str(body.get("reason") or "").strip()

        def close() -> str:
            epic = milestone.find_epic(b, name)
            if epic.get("status") == "closed":
                raise milestone.MilestoneError(f"{epic['id']} is already closed")
            b.close(epic["id"], f"closed on the Fleet page by {who}"
                    + (f": {reason}" if reason else ""))
            return epic["id"]
        try:
            iid = await asyncio.to_thread(close)
        except milestone.MilestoneError as exc:
            return fail(400, str(exc))
        return web.json_response({"ok": True, "epic": iid})

    # 「에픽 삭제」 (claunch-0h6d4, spec_delete.py): every issue whose
    # external_ref starts with spec:<name>: leaves the board, so the same
    # spec name imports again. A preview first; the deletion needs the spec
    # name typed back, is refused on the preview's reasons and on the Fleet
    # state below, and writes its record before bd deletes anything.

    def session_alive(name: str) -> bool:
        info = fleet_status._default_lookup(app)(name)
        return bool(info) and str(info.get("status") or "") not in GONE

    def fleet_state_of(name: str) -> dict:
        """What the Fleet holds for spec ``name``: its open milestone
        proposals, its queue rows, its live scheduler, and ``blocking`` --
        the reasons the deletion waits (a live scheduler, a proposal being
        launched, an import in flight)."""
        props = []
        try:
            preset = fleet.get_preset(fleet.MILESTONE_NAME)[0]
        except fleet.FleetError:
            preset = None
        for row in proposals.list():
            if row.get("status") not in fleet_proposals.OPEN \
                    or row.get("preset") != fleet.MILESTONE_NAME or preset is None:
                continue
            given = fleet.normalize_inputs(preset, row.get("launch") or {})
            if str((given.get("inputs") or {}).get("epic") or "") == name:
                props.append({"id": row["id"], "status": row["status"]})
        rows = [{"id": r["id"], "status": r["status"]} for r in queue.list()
                if r.get("name") == name and r.get("status") in milestone_queue.ACTIVE]
        live = running_for(name)
        blocking = []
        if live:
            blocking.append(f"명세 {name} 의 스케줄러 {live['root']} 가 실행 중이다"
                            f"(실행 기록 {live['launch']}) — 스케줄러를 끝낸 뒤 삭제한다")
        for p in props:
            if p["status"] == fleet_proposals.LAUNCHING:
                blocking.append(f"실행 제안 {p['id']} 이 실행되는 중이다")
        starting = queue.starting(name)
        if starting:
            blocking.append(f"마일스톤 대기열 {starting['id']} 이 이 명세를 import 하는 중이다")
        return {"proposals": props, "queue": rows, "running": live, "blocking": blocking}

    async def epic_delete_preview(request):
        body = await body_of(request)
        got, bad = epics_view(str(body.get("workspace") or "").strip())
        if bad:
            return bad
        b, out = got
        b = DaemonDoorBoard(b, app.get("beads"), out["board_dir"], asyncio.get_running_loop())
        name = request.match_info["spec"]
        try:
            plan = await asyncio.to_thread(
                spec_delete.preview, b, name, alive=session_alive,
                allow_outside=bool(body.get("allow_outside")))
        except spec_delete.SpecDeleteError as exc:
            return fail(400, str(exc))
        except (milestone.MilestoneError, OSError) as exc:
            return fail(502, str(exc), board_error=True)
        state = fleet_state_of(name)
        plan["fleet"] = state
        plan["ok"] = plan["ok"] and not state["blocking"]
        return web.json_response({**out, "preview": plan})

    async def epic_delete(request):
        bad = person_only(request, "deleting a spec's issues from the board")
        if bad:
            return bad
        body = await body_of(request)
        workspace = str(body.get("workspace") or "").strip()
        got, bad = epics_view(workspace)
        if bad:
            return bad
        b, out = got
        b = DaemonDoorBoard(b, app.get("beads"), out["board_dir"], asyncio.get_running_loop())
        name = request.match_info["spec"]
        state = fleet_state_of(name)
        if state["blocking"]:
            return fail(409, "; ".join(state["blocking"]), fleet=state)
        who = actors.label(actors.from_request(request))
        record = spec_delete.record_path(paths.daemon_dir(), workspace, name)
        try:
            result = await asyncio.to_thread(
                spec_delete.execute, b, name, confirm=str(body.get("confirm") or ""),
                record=record, alive=session_alive,
                allow_outside=bool(body.get("allow_outside")), by=who,
                board_dir=out["board_dir"])
        except spec_delete.SpecDeleteError as exc:
            return fail(400, str(exc), **({"preview": exc.preview} if exc.preview else {}))
        except (milestone.MilestoneError, OSError) as exc:
            return fail(502, str(exc), board_error=True)
        why = f"에픽 {result['epic'] or name} 의 이슈가 보드에서 삭제되었다({who})"
        declined = []
        for p in state["proposals"]:
            try:
                declined.append(proposals.decline(p["id"], decided_by=who, reason=why)["id"])
            except fleet_proposals.ProposalRefused:
                pass
        ended = [r["id"] for r in queue.end_deleted(name, why)]
        result.pop("preview", None)
        return web.json_response({"ok": not result["remaining"], **result,
                                  "fleet": {"declined": declined, "queue_ended": ended}})

    async def queue_enqueue(request):
        bad = person_only(request, "queueing a milestone spec imports it later")
        if bad:
            return bad
        body = await body_of(request)
        text = body.get("yaml")
        doc, errs = milestone_queue.parse(text, str(body.get("workspace") or ""))
        if doc is None:
            lines = workspec.locate(text, errs) if isinstance(text, str) else []
            return fail(400, errs[0] if len(errs) == 1 else f"{len(errs)} problem(s) in the spec",
                        errors=errs, lines=lines)
        live = running_for(str(doc.get("name") or ""))
        if live:
            return fail(409, f"명세 {doc['name']} 의 스케줄러 {live['root']} 가 이미 실행 중이다"
                             f"(실행 기록 {live['launch']})", running=live)
        try:
            row = queue.enqueue(text=text, doc=doc, by=str(actors.from_request(request).get("name") or "web"),
                                profile=str(body.get("profile") or ""),
                                filename=str(body.get("filename") or ""))
        except milestone_queue.QueueRefused as exc:
            return queue_refused(exc)
        moved = await queue_tick()
        now = next((r for r in queue.list() if r["id"] == row["id"]), row)
        return queue_view({"ok": True, "row": now, "tick": moved})

    async def queue_move(request):
        bad = person_only(request, "reordering the milestone queue")
        if bad:
            return bad
        body = await body_of(request)
        try:
            queue.move(request.match_info["rid"], body.get("to"))
        except milestone_queue.QueueRefused as exc:
            return queue_refused(exc)
        return queue_view({"ok": True})

    async def queue_remove(request):
        bad = person_only(request, "removing a milestone from the queue")
        if bad:
            return bad
        try:
            row = queue.remove(request.match_info["rid"])
        except milestone_queue.QueueRefused as exc:
            return queue_refused(exc)
        return queue_view({"ok": True, "removed": row})

    async def queue_next(request):
        """「다음 시작」: end the running row by hand and give the next its turn."""
        bad = person_only(request, "starting the next milestone")
        if bad:
            return bad
        ended = queue.advance(by=str(actors.from_request(request).get("name") or "web"))
        moved = await queue_tick()
        return queue_view({"ok": True, "ended": ended, "tick": moved})

    async def queue_loop(app_):
        while True:
            await asyncio.sleep(milestone_queue.TICK_SECONDS)
            try:
                await queue_tick()
            except Exception:
                milestone_queue.log.exception("milestone queue tick failed")

    async def queue_started(app_):
        if queue_timer:
            app_["milestone_queue_task"] = asyncio.ensure_future(queue_loop(app_))

    async def queue_stopped(app_):
        task = app_.get("milestone_queue_task")
        if task is not None:
            task.cancel()

    app.on_startup.append(queue_started)
    app.on_shutdown.append(queue_stopped)

    async def post_import_proposal(request):
        """``POST /api/fleet/import-proposal`` -- the CLI's ``claunch spec
        import`` asks for the same proposal the 명세 import modal's import files in
        process: ``{name, workspace, project?, profile?}``."""
        actor = actors.from_request(request)
        body = await body_of(request)
        doc = {"name": str(body.get("name") or ""), "planner": True,
               "workspace": str(body.get("workspace") or ""),
               "project": str(body.get("project") or "")}
        if not doc["name"]:
            return fail(400, "'name' (the milestone spec's) is required")
        session = str(actor.get("name") or "") if actor.get("kind") == actors.AGENT else ""
        out = await asyncio.to_thread(import_proposal, doc,
                                      profile=str(body.get("profile") or ""), session=session)
        return web.json_response({"ok": True, "fleet_proposal": out})

    def refused(exc: fleet_proposals.ProposalRefused) -> web.Response:
        return fail(exc.status, exc.message, **exc.extra)

    async def propose(request):
        """An agent's proposal: checked as a launch would be, then filed."""
        actor = actors.from_request(request)
        body = await body_of(request)
        session = str(body.get("session") or "").strip()
        if actor.get("kind") == actors.AGENT:
            session = session or str(actor.get("name") or "")
            if actor.get("name") and session != actor["name"]:
                return fail(403, f"{actor['name']} may file a proposal only as itself")
        if not session:
            return fail(400, "'session' (the proposing session) is required")
        name = str(body.get("preset") or "").strip()
        if not name:
            return fail(400, "'preset' is required: the name of a saved or built-in preset")
        if text_of(body).strip():
            return fail(400, "a proposal names a saved preset; save the preset first")
        if not str(body.get("reason") or "").strip():
            return fail(400, "'reason' is required: the person decides on it")
        doc, out, bad = expanded(request, {"preset": name, "launch": body.get("launch") or {}})
        if bad:
            return bad
        launch = {k: v for k, v in (body.get("launch") or {}).items() if k != "mesh_exists"}
        launch, resolved, bad = await asyncio.to_thread(proposal_ready, doc, launch)
        if bad is not None:
            return bad
        try:
            row = proposals.submit(session=session, preset=name, launch=launch,
                                   reason=str(body.get("reason") or ""))
        except fleet_proposals.ProposalRefused as exc:
            return refused(exc)
        return web.json_response({"ok": True, "proposal": proposals.get(row["id"]),
                                  "agents": len(out["agents"]), "name": out["name"],
                                  "resolved": resolved})

    async def list_proposals(request):
        rows = proposals.list()
        status = request.query.get("status")
        if status:
            rows = [r for r in rows if r.get("status") == status]
        return web.json_response({"proposals": rows})

    async def get_proposal(request):
        row = proposals.get(request.match_info["rid"])
        if row is None:
            return fail(404, "no fleet proposal with that id")
        return web.json_response({"proposal": row})

    async def decline(request):
        actor = actors.from_request(request)
        if actor.get("kind") == actors.AGENT:
            return fail(403, "declining a fleet proposal is the person's answer; "
                             "the proposer withdraws its own with /withdraw")
        try:
            body = await request.json()
        except (ValueError, UnicodeError):
            body = {}
        try:
            row = proposals.decline(request.match_info["rid"], decided_by="web",
                                    reason=str((body or {}).get("reason") or ""))
        except fleet_proposals.ProposalRefused as exc:
            return refused(exc)
        return web.json_response({"ok": True, "proposal": row})

    async def withdraw(request):
        actor = actors.from_request(request)
        body = await body_of(request)
        session = str(body.get("session") or actor.get("name") or "").strip()
        if actor.get("kind") == actors.AGENT and actor.get("name") and session != actor["name"]:
            return fail(403, f"{actor['name']} may withdraw only its own proposals")
        try:
            row = proposals.withdraw(request.match_info["rid"], session=session)
        except fleet_proposals.ProposalRefused as exc:
            return refused(exc)
        return web.json_response({"ok": True, "proposal": row})

    app.router.add_get("/api/fleet/presets", list_presets)
    app.router.add_put("/api/fleet/presets/{name}", save)
    app.router.add_delete("/api/fleet/presets/{name}", delete)
    app.router.add_post("/api/fleet/check", check)
    app.router.add_post("/api/fleet/expand", expand)
    app.router.add_post("/api/fleet/launch", launch)
    app.router.add_post("/api/fleet/inputs", inputs)
    app.router.add_post("/api/fleet/preflight", preflight)
    app.router.add_get("/api/fleet/launches", launches)
    app.router.add_get("/api/fleet/proposals", list_proposals)
    app.router.add_post("/api/fleet/proposals", propose)
    app.router.add_get("/api/fleet/proposals/{rid}", get_proposal)
    app.router.add_post("/api/fleet/import-proposal", post_import_proposal)
    app.router.add_post("/api/fleet/proposals/{rid}/decline", decline)
    app.router.add_post("/api/fleet/proposals/{rid}/withdraw", withdraw)
    # The milestone queue (claunch-ptgkg).
    app.router.add_get("/api/fleet/epics", epics_list)
    app.router.add_post("/api/fleet/epics/{spec}/planner", epic_planner)
    app.router.add_post("/api/fleet/epics/{spec}/close", epic_close)
    app.router.add_post("/api/fleet/epics/{spec}/delete-preview", epic_delete_preview)
    app.router.add_post("/api/fleet/epics/{spec}/delete", epic_delete)
    app.router.add_get("/api/fleet/milestone-queue", queue_list)
    app.router.add_post("/api/fleet/milestone-queue", queue_enqueue)
    app.router.add_post("/api/fleet/milestone-queue/next", queue_next)
    app.router.add_post("/api/fleet/milestone-queue/{rid}/move", queue_move)
    app.router.add_delete("/api/fleet/milestone-queue/{rid}", queue_remove)
    # The status view of a recorded launch and its actions (claunch-n5fvj).
    fleet_status.install(app, board=make_board)
