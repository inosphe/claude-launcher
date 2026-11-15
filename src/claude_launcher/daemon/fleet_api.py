"""Dashboard routes for fleet presets (``#/fleet``): list, save, delete,
check, expand and launch.

A preset (:mod:`claude_launcher.fleet`) is a reusable tree of agent groups.
A launch expands it into a work spec and imports that spec with the same
executor ``#/spec`` and ``claunch spec import`` use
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
from typing import Callable, Optional

import yaml
from aiohttp import web

from .. import fleet, fleet_preflight, milestone, permissions, workspec, workspec_import
from . import actors, fleet_launches, fleet_proposals, fleet_status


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


def _default_board(board_dir: str):
    return milestone.CliBoard(board_dir)


def install(app, backend: Optional[Callable[..., workspec_import.Backend]] = None,
            proposals: Optional[fleet_proposals.FleetProposals] = None,
            board: Optional[Callable[[str], object]] = None,
            http_probe: Optional[fleet_preflight.HttpProbe] = None):
    """Add the routes. ``backend(doc, board_dir, app=, loop=, actor=)``
    builds the executor's backend (tests pass a fake). ``proposals`` is the
    proposal store (default: one in memory, without a terminal to tell); its
    thread mirror is wired here when it has none. ``board(board_dir)`` is the
    board a preset's candidates and checks read (default: ``claunch beads``
    there), ``http_probe(url)`` the ``http`` check's request."""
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
                     "check": c.get("check"), "ok": False, "detail": err}
                    for c in doc.get("preflight") or []]
        else:
            rows = fleet_preflight.preflight(doc, launch, b, http=http_probe, base_dir=where)
        return {"checks": rows, "ok": all(r["ok"] for r in rows),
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

    def keep(**rec) -> None:
        try:
            fleet_launches.record(**rec)
        except OSError:   # the record is a log; a full disk does not undo a launch
            pass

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
                     str(r["id"]) for r in checked["checks"] if not r["ok"]))
            return fail(400, "preflight failed: " + "; ".join(
                f"{r['label']}: {r['detail']}" for r in checked["checks"] if not r["ok"]),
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
        keep(**record, sessions=started_sessions(log), ok=True,
             preflight=checked["checks"] or None)
        if rid:
            reply["proposal"] = proposals.finish_launch(
                rid, launch=launch_body, decided_by=who, result={
                    "sessions": started_sessions(log), "mesh": reply["mesh"],
                    "name": out["name"]})
        return web.json_response(reply)

    # ------------------------------------------------------------ proposals
    def proposal_ready(doc: dict, launch: dict):
        """(launch, resolved, error response) for a proposal whose shape
        already passed (claunch-ijzb9): its choice inputs are checked against
        the workspace board's candidates -- an epic id given for a spec name
        is resolved to that name -- and the preset's checks run as the launch
        would run them. A proposal that would be refused at the start button
        is refused here, to the agent that made it."""
        if any(it.get("candidates") for it in fleet.declared_inputs(doc)):
            b, _where, err = board_of(str(launch.get("workspace") or "").strip())
            if b is None:
                return launch, [], fail(400, f"cannot check the choice inputs: {err}",
                                        launch_error=True, errors=[err])
            launch, resolved, errs = fleet_preflight.resolve_choices(doc, launch, b)
            if errs:
                return launch, resolved, fail(400, "; ".join(errs), launch_error=True,
                                              errors=errs)
        else:
            resolved = []
        checked = run_preflight(doc, launch)
        if not checked["ok"]:
            red = [c for c in checked["checks"] if not c["ok"]]
            return launch, resolved, fail(
                400, "preflight failed: " + "; ".join(
                    f"{c['label']}: {c['detail']}" for c in red),
                preflight_error=True, preflight=checked["checks"])
        return launch, resolved, None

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
    app.router.add_post("/api/fleet/proposals/{rid}/decline", decline)
    app.router.add_post("/api/fleet/proposals/{rid}/withdraw", withdraw)
    # The status view of a recorded launch and its actions (claunch-n5fvj).
    fleet_status.install(app, board=make_board)
