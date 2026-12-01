"""The decision timeline inside the daemon (claunch-al7b9.3).

Routes, all under the dashboard's ``/api/`` gate (login cookie or Bearer):

=====================================  ===================================
``GET  /api/timeline/view``            the projection the page draws
                                       (``shape=waits|path``: one caller's
                                       fields, projection.SHAPES)
``GET  /api/timeline/version``         ledger version + static hash
``GET  /api/timeline/event/{key}``     one ledger event, whole
``GET  /api/timeline/session/{name}``  one session's recent events
``GET  /api/timeline/session/{name}/context``  opening task + briefing
``GET  /api/timeline/thread/{tid}``    a thread, read through the daemon
``GET  /api/timeline/commands``        the command log
``POST /api/timeline/cmd/{name}``      one allow-listed command
=====================================  ===================================

The page itself is ``GET /timeline/`` (static, like ``/``); its assets are
``web/static/timeline/*`` under the existing ``/static`` route. The
dashboard's ``#/timeline`` page frames it.

The collectors run only while someone looks: the first ``/api/timeline/*``
request starts them, and :data:`IDLE_STOP` seconds without one stops them.
A daemon nobody watches the timeline of does no timeline polling.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Optional

from aiohttp import web

from . import collect, commands
from .client import DaemonClient, DaemonError
from .ledger import Ledger
from .projection import SHAPES, build_view, build_waits, shape_view

log = logging.getLogger(__name__)

STATIC = Path(__file__).resolve().parent.parent / "web" / "static" / "timeline"

#: Seconds without a timeline request after which the collectors stop.
IDLE_STOP = 600.0

#: Seconds a session's opening task + briefing is kept before it is re-read.
CONTEXT_TTL = 120.0

APP_KEY = "timeline"


def ledger_path() -> Path:
    from ..daemon import paths
    d = paths.daemon_dir() / "timeline"
    d.mkdir(parents=True, exist_ok=True)
    return d / "ledger.sqlite3"


def static_hash() -> str:
    h = hashlib.sha1()
    if STATIC.is_dir():
        for p in sorted(STATIC.rglob("*")):
            if p.is_file():
                h.update(p.name.encode())
                h.update(str(p.stat().st_mtime_ns).encode())
    return h.hexdigest()[:12]


def opening_task(text: str) -> str:
    """Best-effort task from a recorded opening: what follows the last block.

    Only a fallback: a prompt pack's block is ``---``/header/``---`` and then
    its body with no closing marker, so when a pack is the last block the
    result starts with that body.
    """
    head = text.rfind("\n# claunch")
    if text.startswith("# claunch") and head < 0:
        head = 0
    if head < 0:
        return text.strip()
    close = text.find("\n---\n", head)
    return text[close + 5:].strip() if close >= 0 else ""


class TimelineService:
    def __init__(self, token: str, *, client: Optional[DaemonClient] = None,
                 ledger: Optional[Ledger] = None) -> None:
        self.client = client or DaemonClient(token)
        self._ledger = ledger
        self._collector: Optional[collect.Collector] = None
        self._task: Optional[asyncio.Task] = None
        self._watch: Optional[asyncio.Task] = None
        self._stopping = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self.last_request = 0.0
        self.boot = hashlib.sha1(str(time.time()).encode()).hexdigest()[:8]
        self._context: dict = {}

    # -- lifecycle -------------------------------------------------------
    @property
    def ledger(self) -> Ledger:
        if self._ledger is None:
            self._ledger = Ledger(ledger_path())
        return self._ledger

    @property
    def collector(self) -> collect.Collector:
        if self._collector is None:
            self._collector = collect.Collector(self.client, self.ledger)
        return self._collector

    @property
    def running(self) -> bool:
        # while a stop is in flight the collectors are still counted as
        # running: ``touch`` must not start a new collector on a client that
        # ``stop_collectors`` is about to close (claunch-lrq3r.1).
        if self._stopping:
            return True
        return self._task is not None and not self._task.done()

    def touch(self) -> None:
        """A request came in: start the collectors if they are not running."""
        self.last_request = time.monotonic()
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        if not self.running:
            log.info("timeline: collectors started")
            self._task = asyncio.create_task(self.collector.run())
        if self._watch is None or self._watch.done():
            self._watch = asyncio.create_task(self._idle_watch())

    def kick(self) -> None:
        """Re-read the sources now instead of at the end of the cycle.

        A page that sent a command gets this from ``h_cmd``. A caller outside
        the timeline pages has no handle on the collector: the dashboard's
        thread panel marks a thread read, and the collector is what turns that
        into a closed decision (th-e526d4), so that read asks for the pass
        through here. The gate registry calls it too, and it may do so from
        the thread that ran the sync, so the event is handed to the loop
        (claunch-0ephi.11)."""
        col = self._collector
        if col is None:
            return
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(col.kick.set)
                return
            except RuntimeError:  # the loop closed between the checks
                pass
        col.kick.set()

    async def _idle_watch(self) -> None:
        while self.running:
            await asyncio.sleep(min(60.0, IDLE_STOP))
            if time.monotonic() - self.last_request >= IDLE_STOP:
                await self.stop_collectors()
                log.info("timeline: collectors stopped (no request for %.0fs)", IDLE_STOP)
                return

    async def stop_collectors(self) -> None:
        """Cancel the collector task and close the client as one step.

        ``running`` stays true until the client is closed: otherwise a reader
        can see ``running`` false and the client still open, and a timeline
        request landing in between would start a new collector on a client
        this method then closes (claunch-lrq3r.1).
        """
        self._stopping = True
        try:
            task, self._task = self._task, None
            if task is not None:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            await self.client.close()
        finally:
            self._stopping = False

    async def shutdown(self) -> None:
        if self._watch is not None:
            self._watch.cancel()
        await self.stop_collectors()
        # The writer thread and the read connection outlive one collector
        # run, so they are closed with the service (claunch-0ephi.11).
        if self._ledger is not None:
            self._ledger.close()

    def collect_status(self) -> dict:
        return self._collector.status if self._collector else {}

    # -- handlers ----------------------------------------------------------
    async def h_view(self, request: web.Request) -> web.Response:
        q = request.query
        hours = _num(q.get("hours"), 24.0, 0.5, 24 * 14)
        active = _num(q.get("active"), 24.0, 0.0, 24 * 365)
        focus = q.get("focus", "1") != "0"
        # session: lanes are sessions in spawn order, bands are category nodes
        # (the page's default since th-b8af04); pm/cat keep the issue tree.
        group = q.get("group") if q.get("group") in ("session", "pm", "cat") else "session"
        meta = {"relay": {}, "dashboard": "../", "static": static_hash(), "boot": self.boot}
        # shape: one caller's fields only (projection.SHAPES); none is the
        # whole view the timeline page draws
        shape = q.get("shape")
        if shape is not None and shape not in SHAPES:
            return web.json_response({"error": f"unknown shape {shape!r}",
                                      "shapes": sorted(SHAPES)}, status=400)

        def view() -> dict:
            if shape == "waits":  # the open decisions alone: no range read
                return shape_view(build_waits(self.ledger, hours, focus, active), shape)
            data = build_view(self.ledger, hours, self.collect_status(), meta, focus, active, group)
            return shape_view(data, shape) if shape else data

        data = await asyncio.to_thread(view)
        resp = web.Response(text=json.dumps(data, ensure_ascii=False),
                            content_type="application/json")
        resp.enable_compression()
        return resp

    async def h_version(self, request: web.Request) -> web.Response:
        return web.json_response({"version": self.ledger.version, "static": static_hash(),
                                  "boot": self.boot})

    async def h_event(self, request: web.Request) -> web.Response:
        row = self.ledger.event(request.match_info["key"])
        if row is None:
            return web.json_response({"error": "no such event"}, status=404)
        d = dict(row)
        d["payload"] = json.loads(d["payload"] or "{}")
        return web.json_response(d)

    async def h_session(self, request: web.Request) -> web.Response:
        """The latest events of one session (newest last) for the detail panel."""
        name = request.match_info["name"]
        led = self.ledger
        rows = led.session_events(name)
        return web.json_response({"session": name, "events": [dict(r) for r in reversed(rows)],
                                  "doc": led.refs("sessions").get(name)})

    async def h_context(self, request: web.Request) -> web.Response:
        """Opening task and the daemon's cached briefing of one session.

        The daemon's record of the task first: the recorded opening is a
        fallback because a prompt pack's body has no closing marker, so the
        text after the last block can start with that pack's body.
        ``cached=1`` makes the daemon return its saved briefing and compose
        one only when none exists.
        """
        name = request.match_info["name"]
        now = time.monotonic()
        hit = self._context.get(name)
        if hit and now - hit[0] < CONTEXT_TTL:
            return web.json_response(hit[1])
        c = self.client
        out = {"session": name, "task": "", "task_source": "", "briefing": None,
               "briefing_error": ""}
        try:
            doc = await c.get(f"/api/sessions/{name}")
            out["task"] = (doc.get("task") or "").strip()
            out["task_source"] = "session.task" if out["task"] else ""
            out["opening_at"] = doc.get("created_at")
        except DaemonError as exc:
            out["task_error"] = str(exc)
        if not out["task"]:
            try:
                op = await c.get(f"/api/sessions/{name}/opening")
                out["task"] = opening_task(op.get("text") or "")
                out["task_source"] = "opening" if out["task"] else ""
                out["opening_at"] = op.get("recorded_at")
            except DaemonError as exc:
                out["task_error"] = str(exc)
        try:
            b = await c.get(f"/api/sessions/{name}/briefing", cached="1")
            out["briefing"] = b.get("briefing")
            out["briefing_at"] = b.get("generated_at")
        except DaemonError as exc:
            out["briefing_error"] = str(exc)
        self._context[name] = (now, out)
        return web.json_response(out)

    async def h_thread(self, request: web.Request) -> web.Response:
        # read as the user: the daemon moves no read position for that reader
        # (threads/store.py read); ``after`` pages a thread past its first 500
        after = request.query.get("after")
        try:
            return web.json_response(
                await self.client.get(f"/api/threads/{request.match_info['tid']}",
                                      after=after if after and after.isdigit() else None))
        except DaemonError as exc:
            return web.json_response({"error": str(exc)}, status=exc.status or 502)

    async def h_cmd(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"ok": False, "error": "body must be JSON"}, status=400)
        try:
            out = await commands.run(self.client.acting_as(request_actor(request)),
                                     self.ledger, name, body if isinstance(body, dict) else {})
        except commands.CommandError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=exc.status)
        if self._collector is not None:
            self.kick()  # read-your-writes: re-read the sources now
        return web.json_response(out, status=200 if out["ok"] else 502)

    async def h_commands(self, request: web.Request) -> web.Response:
        return web.json_response({"commands": self.ledger.commands(100)})


def request_actor(request: web.Request) -> str:
    """Who sent a timeline command, as the daemon's actor header spells it:
    the request's own declaration when it made one, else the dashboard user."""
    from ..daemon import actors
    declared = actors.parse_header(request.headers.get(actors.HEADER))
    if declared is not None:
        return actors.header_value(declared["kind"], declared.get("name"))
    return actors.USER


def _num(raw, default: float, lo: float, hi: float) -> float:
    try:
        v = float(raw) if raw is not None else default
    except ValueError:
        v = default
    return max(lo, min(hi, v))


async def h_page(request: web.Request) -> web.StreamResponse:
    if not request.path.endswith("/"):
        raise web.HTTPFound(request.path + "/")
    index = STATIC / "index.html"
    if not index.is_file():
        return web.Response(status=404, text="timeline page assets missing")
    return web.FileResponse(index, headers={"Cache-Control": "no-cache"})


def install(app: web.Application, token: str) -> TimelineService:
    """Register the timeline's routes on the daemon app."""
    svc = TimelineService(token)
    app[APP_KEY] = svc

    def touched(handler):
        async def wrapper(request: web.Request):
            svc.touch()
            return await handler(request)
        wrapper.__name__ = handler.__name__
        return wrapper

    r = app.router
    r.add_get("/timeline", h_page)
    r.add_get("/timeline/", h_page)
    r.add_get("/api/timeline/view", touched(svc.h_view))
    r.add_get("/api/timeline/version", touched(svc.h_version))
    r.add_get("/api/timeline/event/{key}", touched(svc.h_event))
    r.add_get("/api/timeline/session/{name}", touched(svc.h_session))
    r.add_get("/api/timeline/session/{name}/context", touched(svc.h_context))
    r.add_get("/api/timeline/thread/{tid}", touched(svc.h_thread))
    r.add_get("/api/timeline/commands", touched(svc.h_commands))
    r.add_post("/api/timeline/cmd/{name}", touched(svc.h_cmd))

    async def on_shutdown(application: web.Application) -> None:
        await svc.shutdown()

    app.on_shutdown.append(on_shutdown)
    return svc
