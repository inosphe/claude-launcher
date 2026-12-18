"""Routes of the remote terminal registry (claunch-supqt,
docs/remote-terminal.md sections 2 and 6).

Three kinds of caller:

* the remote PC's ``claunch terminal run`` -- ``/terminal/*``, with the
  terminal token (the two enrolment routes without it);
* a person -- the enrolment verdicts and the grant decisions. These are taken
  only from the dashboard: a request that authenticated with the login
  cookie and declares no actor (user decision d-approve-path). A bearer
  request -- the shared token every shell and session holds -- is refused
  403 ``dashboard_only`` whatever header it carries, so a session cannot
  grant itself a terminal by dropping ``CLAUNCH_SESSION`` from its shell;
  a cookie request that still declares a session or a workflow
  (``daemon/actors.py``) is refused 403 ``agent_refused``;
* a session -- asking for a terminal and running commands there. The session
  is the one the request's headers declare (``X-Claunch-Actor`` or
  ``X-Claunch-Session``); a body or query ``session`` only has to match it,
  and without a declaring header the request is refused 403.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from aiohttp import web

from . import actors, paths, terminal_hub
from .terminal_hub import DEFAULT_EXEC_WAIT, MAX_WAIT, TerminalError, TerminalHub

log = logging.getLogger(__name__)

BODY_MAX = 2 * 1024 * 1024
#: How often the grants are checked for an expiry nobody asked about.
EXPIRE_EVERY = 30.0


def root():
    return paths.daemon_dir() / "terminal"


def _error(exc: TerminalError) -> web.Response:
    return web.json_response({"error": exc.message, "code": exc.code}, status=exc.status)


async def _body(request) -> dict:
    if request.content_length and request.content_length > BODY_MAX:
        raise TerminalError(413, "too_large", f"the body is over {BODY_MAX} bytes")
    try:
        body = await request.clone(client_max_size=BODY_MAX).json()
    except web.HTTPRequestEntityTooLarge:
        raise TerminalError(413, "too_large", f"the body is over {BODY_MAX} bytes") from None
    except Exception:  # noqa: BLE001
        if not request.can_read_body:
            return {}
        raise TerminalError(400, "bad_request", "the body must be a JSON object") from None
    if not isinstance(body, dict):
        raise TerminalError(400, "bad_request", "the body must be a JSON object")
    return body


def session_alive(manager):
    """A session lives while it is in the manager and not exited; a held
    session is waiting, not gone (as ``vm_api.session_alive``)."""
    def alive(name: str) -> bool:
        try:
            sess = manager.get(name)
        except Exception:  # noqa: BLE001
            return False
        return (not sess.exited) or bool(getattr(sess, "held_at", None))
    return alive


def pool_lease(app):
    """Whether the pool worker named so holds an active lease. Read only."""
    def leased(name: str) -> bool:
        pool = app.get("worker_pool")
        if pool is None:
            return False
        ids = {wid for wid, rec in pool.workers.items()
               if rec.get("name") == name and rec.get("status") == "approved"}
        return any(lease.get("worker_id") in ids and lease.get("state") == "active"
                   for lease in pool.leases.values())
    return leased


def dashboard_refusal(request, what: str) -> Optional[TerminalError]:
    """Why a person's route refuses this request, or None (d-approve-path).

    Only the dashboard decides: the request authenticated with the login
    cookie (the auth middleware records it, ``actors.AUTH_VIA_KEY``) and
    names no session or workflow. A bearer request is refused even when it
    declares nothing -- the token is shared with every session's shell, and
    a shell that unsets ``CLAUNCH_SESSION`` sends no header at all."""
    if actors._auth_via(request) != actors.AUTH_COOKIE:
        return TerminalError(403, "dashboard_only",
                             f"{what} only from the dashboard: open the session's terminal "
                             "line or the notice card there")
    headers = getattr(request, "headers", None) or {}
    if headers.get(actors.SESSION_HEADER) or \
            actors.from_request(request).get("kind") in (actors.AGENT, actors.CFLOW):
        return TerminalError(403, "agent_refused", f"{what} by a person, not by a session")
    return None


def declared_session(request) -> Optional[str]:
    """The session a request's headers declare, or None.

    The body is not read here: a body ``session`` names whose request it is
    and must match, but cannot make a request that session's."""
    actor = actors.for_request(request, None)
    if actor.get("kind") != actors.AGENT:
        return None
    return actor.get("name") or None


def exit_hook(app):
    """End the ended session's \"until the session ends\" grants and withdraw
    its pending requests (d-grant-life: grants stay bound to the name, so a
    \"forever\" grant outlives the session)."""
    def hook(session) -> None:
        hub = app.get("terminal_hub")
        if hub is None:
            return
        name = getattr(getattr(session, "sdef", None), "name", None) or getattr(session, "name", None)
        try:
            if name:
                hub.session_ended(str(name))
            hub.expire()
        except Exception:  # noqa: BLE001 -- an exit hook never fails the exit
            log.exception("terminal hub: ending %s's grants failed", name)
    return hook


def install(app, router, *, hub: Optional[TerminalHub] = None, notify=None,
            alive=None) -> TerminalHub:
    """Create ``app["terminal_hub"]`` (unless given) and add the routes."""
    if hub is None:
        hub = TerminalHub(root(), notify=notify, session_alive=alive, pool_lease=pool_lease(app))
    app["terminal_hub"] = hub

    def remote(fn, *, auth: bool = True):
        async def handler(request):
            try:
                body = await _body(request)
                rec = hub.authenticate(request.headers.get("Authorization")) if auth else None
                out = await fn(request, rec, body)
            except TerminalError as exc:
                return _error(exc)
            if out is None:
                return web.Response(status=204)
            status, payload = out
            return web.json_response(payload, status=status)
        return handler

    def person(fn, what: str):
        async def handler(request):
            refusal = dashboard_refusal(request, what)
            if refusal is not None:
                return _error(refusal)
            try:
                body = await _body(request)
                status, payload = await fn(request, body)
            except TerminalError as exc:
                return _error(exc)
            return web.json_response(payload, status=status)
        return handler

    def session(fn):
        async def handler(request):
            try:
                body = await _body(request) if request.method == "POST" else {}
                named = str(body.get("session") or request.query.get("session") or "").strip()
                who = declared_session(request)
                if not who:
                    raise TerminalError(403, "session_only",
                                        "this route is a session's: send it from inside a managed "
                                        "session (the X-Claunch-Actor or X-Claunch-Session header "
                                        "names it; a body or query session alone does not)")
                if named and named != who:
                    raise TerminalError(403, "session_mismatch",
                                        f"the body names {named} but the request is {who}'s")
                status, payload = await fn(request, who, body)
            except TerminalError as exc:
                return _error(exc)
            return web.json_response(payload, status=status)
        return handler

    # ---- the remote PC ---------------------------------------------- #

    async def h_register(request, rec, body):
        return 202, hub.register(body)

    async def h_register_status(request, rec, body):
        return 200, hub.register_status(body)

    async def h_heartbeat(request, rec, body):
        return 200, hub.heartbeat(rec, body)

    async def h_poll(request, rec, body):
        try:
            wait = float(body.get("wait") or MAX_WAIT)
        except (TypeError, ValueError):
            raise TerminalError(400, "bad_request", "wait must be a number of seconds") from None
        job = await hub.claim(rec, wait)
        return None if job is None else (200, {"job": job})

    async def h_output(request, rec, body):
        return 200, hub.output(rec, request.match_info["job_id"], body)

    async def h_done(request, rec, body):
        return 200, hub.done(rec, request.match_info["job_id"], body)

    router.add_post("/terminal/register", remote(h_register, auth=False))
    router.add_post("/terminal/register/status", remote(h_register_status, auth=False))
    router.add_post("/terminal/heartbeat", remote(h_heartbeat))
    router.add_post("/terminal/poll", remote(h_poll))
    router.add_post("/terminal/job/{job_id}/output", remote(h_output))
    router.add_post("/terminal/job/{job_id}/done", remote(h_done))

    # ---- anyone ------------------------------------------------------- #

    async def h_list(request):
        return web.json_response(hub.list_view())

    async def h_session_view(request):
        return web.json_response(hub.session_view(request.match_info["name"]))

    router.add_get("/api/terminals", h_list)
    router.add_get("/api/sessions/{name}/terminal", h_session_view)

    # ---- a person ----------------------------------------------------- #

    def by(request) -> str:
        return actors.from_request(request).get("via") or "user"

    async def h_approve_terminal(request, body):
        return 200, {"terminal": hub.approve_terminal(request.match_info["tid"])}

    async def h_reject_terminal(request, body):
        return 200, {"terminal": hub.reject_terminal(request.match_info["tid"])}

    async def h_revoke_terminal(request, body):
        return 200, {"terminal": hub.revoke_terminal(request.match_info["tid"])}

    async def h_approve_request(request, body):
        expiry = str(body.get("expiry") or "")
        return 200, {"grant": hub.approve_request(request.match_info["rid"], expiry, by=by(request))}

    async def h_reject_request(request, body):
        return 200, {"request": hub.reject_request(request.match_info["rid"], by=by(request))}

    async def h_revoke_grant(request, body):
        return 200, {"grant": hub.revoke_grant(request.match_info["gid"], by=by(request))}

    async def h_extend_grant(request, body):
        return 200, {"grant": hub.extend_grant(request.match_info["gid"],
                                               str(body.get("expiry") or ""), by=by(request))}

    async def h_person_cancel(request, body):
        return 200, {"job": hub.cancel_job(request.match_info["jid"], None)}

    for verb, fn in (("approve", h_approve_terminal), ("reject", h_reject_terminal),
                     ("revoke", h_revoke_terminal)):
        router.add_post(f"/api/terminals/{{tid}}/{verb}",
                        person(fn, "a terminal is approved, rejected or revoked"))
    router.add_post("/api/terminal-requests/{rid}/approve",
                    person(h_approve_request, "terminal access is granted"))
    router.add_post("/api/terminal-requests/{rid}/reject",
                    person(h_reject_request, "terminal access is refused"))
    router.add_post("/api/terminal-grants/{gid}/revoke",
                    person(h_revoke_grant, "terminal access is revoked"))
    router.add_post("/api/terminal-grants/{gid}/extend",
                    person(h_extend_grant, "terminal access is extended"))
    router.add_post("/api/terminal-jobs/{jid}/stop",
                    person(h_person_cancel, "a person stops a terminal job"))

    async def h_audit(request, body):
        # Every session's commands (masked): the dashboard's page only. A
        # session reads its own jobs with /api/terminal-mine.
        try:
            limit = int(request.query.get("limit") or terminal_hub.AUDIT_LIST)
        except ValueError:
            raise TerminalError(400, "bad_request", "limit is a number") from None
        return 200, hub.audit_view(limit=limit,
                                   terminal=str(request.query.get("terminal") or ""),
                                   session=str(request.query.get("session") or ""))

    router.add_get("/api/terminal-audit",
                   person(h_audit, "the terminal command history is read"))

    # ---- a session ---------------------------------------------------- #

    async def h_request(request, who, body):
        out = hub.request_access(who, str(body.get("terminal") or ""), str(body.get("reason") or ""))
        return (200 if out["status"] == "granted" else 202), out

    async def h_withdraw(request, who, body):
        return 200, {"request": hub.withdraw_request(request.match_info["rid"], who)}

    async def h_exec(request, who, body):
        # The wait is read before the job exists: a bad value is refused with
        # nothing queued (sched re-review 3).
        try:
            wait = DEFAULT_EXEC_WAIT if body.get("wait") is None else float(body["wait"])
        except (TypeError, ValueError):
            raise TerminalError(400, "bad_request", "wait must be a number of seconds") from None
        job = hub.exec(who, request.match_info["tid"], body.get("command"),
                       cwd=body.get("cwd"), shell=body.get("shell"), timeout=body.get("timeout"))
        if wait > 0:
            job = await hub.wait_job(job["job_id"], wait)
        return 200, {"job": job}

    async def h_job(request, who, body):
        jid = request.match_info["jid"]
        job = hub.jobs.get(jid)
        if job is not None and job["session"] != who:
            raise TerminalError(403, "not_yours", "a session reads only its own jobs")
        try:
            offset = int(request.query.get("offset") or 0)
            wait = float(request.query.get("wait") or 0)
        except ValueError:
            raise TerminalError(400, "bad_request", "offset and wait are numbers") from None
        if wait > 0:
            view = await hub.wait_job(jid, wait, offset=offset,
                                      until_end=request.query.get("until") != "output")
        else:
            view = hub.job_view(jid, offset)
        return 200, {"job": view}

    async def h_cancel(request, who, body):
        return 200, {"job": hub.cancel_job(request.match_info["jid"], who)}

    async def h_mine(request, who, body):
        view = hub.list_view()
        view["session"] = who
        view["requests"] = [r for r in view["requests"] if r["session"] == who]
        view["grants"] = [g for g in view["grants"] if g["session"] == who]
        view["jobs"] = [hub.job_view(j["job_id"]) | {"output": None}
                        for j in sorted(hub.jobs.values(), key=lambda j: j.get("created", 0))
                        if j["session"] == who][-20:]
        return 200, view

    router.add_post("/api/terminal-requests", session(h_request))
    router.add_post("/api/terminal-requests/{rid}/withdraw", session(h_withdraw))
    router.add_post("/api/terminals/{tid}/exec", session(h_exec))
    router.add_get("/api/terminal-jobs/{jid}", session(h_job))
    router.add_post("/api/terminal-jobs/{jid}/cancel", session(h_cancel))
    router.add_get("/api/terminal-mine", session(h_mine))

    async def expiry_loop(app_) -> None:
        while True:
            await asyncio.sleep(EXPIRE_EVERY)
            try:
                hub.expire()
            except Exception:  # noqa: BLE001 -- the next tick tries again
                log.exception("terminal hub: expiry check failed")

    async def start(app_) -> None:
        app_["terminal_expiry_task"] = asyncio.ensure_future(expiry_loop(app_))

    async def stop(app_) -> None:
        task = app_.get("terminal_expiry_task")
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    if not app.frozen:
        app.on_startup.append(start)
        app.on_cleanup.append(stop)
    return hub
