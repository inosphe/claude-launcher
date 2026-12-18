"""Drive the dashboard in a browser from a desk controller (claunch-h2fou).

A key on a desk controller (the Ulanzi Deck plugin in ``tools/ulanzi/``) asks
the dashboard to open a session, step through the sessions it opened lately,
or open one of a session's panes. The controller cannot reach the page: the
page is a browser tab and serves nothing. The daemon already holds one control
socket per tab (:func:`.api.h_control_ws`), so it carries the request there.

Pages, client to server, on the control socket:

- ``{"type":"ui_hello","client_id":...,"label":...}``: this tab belongs to
  the browser ``client_id`` (kept in the page's localStorage, so every tab of
  one browser shares it) and the person calls that browser ``label``. A page
  that never says hello is not a target: an older page cannot act on a
  command, and a socket declared by a session is not a person's screen.
- ``{"type":"ui_state","focused":bool,"session":...,"prev":...,"next":...,
  "panes":[...]}``: what the tab shows now. ``focused`` orders the tabs of a
  browser and the browsers of a daemon; the rest is shown on the keys.

Server to client: ``{"type":"ui_command","id":N,"action":...,"args":{...}}``.
The daemon does not interpret ``action``: the page does, so a new action
needs no daemon change.

HTTP:

- ``GET /api/ui/clients``: the browsers with a tab open now, local first.
- ``POST /api/ui/command`` ``{"target": "auto" | <client_id>, "action": ...,
  "args": {...}}``: hand the command to one tab. ``auto`` picks a *local*
  browser only (below) and answers ``delivered: false`` when there is none,
  so a remote screen is never changed by a key nobody aimed at it.

A command changes no stored state: it is delivered to a page or not, and
nothing is written down. The registry is runtime-only, like
:mod:`.connections`.

Local. A tab is local when the page was loaded from a loopback address on
this machine: the socket's peer, its ``Host`` and its ``Origin`` are all
loopback, and it is not a P2P bridge. The peer alone cannot tell: a page
reached through a relay arrives from the relay uplink, which dials this
daemon's loopback port (:mod:`.relay_uplink`); its ``Origin`` is the relay's.
"""
from __future__ import annotations

import itertools
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from aiohttp import web

from . import actors

log = logging.getLogger(__name__)

APP_KEY = "ui_remote"
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_ACTION_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
#: Upper bounds on what a page or a controller may put in a frame.
MAX_LABEL = 80
MAX_NAME = 200
MAX_PANES = 16
MAX_ARGS_BYTES = 4096
_ids = itertools.count(1)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _host_name(value: str) -> str:
    """The host part of a ``Host`` header or an origin, lower-cased."""
    if not value:
        return ""
    netloc = urlsplit(value).netloc if "://" in value else value
    try:
        name = urlsplit("//" + netloc).hostname or ""
    except ValueError:
        return ""
    return name.lower()


def is_local(request: Any, p2p_bridge: bool = False) -> bool:
    """Whether the page behind ``request`` was loaded on this machine."""
    if p2p_bridge:
        return False
    peer = (getattr(request, "remote", "") or "").lower()
    if peer.startswith("::ffff:"):
        peer = peer[len("::ffff:"):]
    if peer not in _LOOPBACK:
        return False
    if _host_name(getattr(request, "host", "") or "") not in _LOOPBACK:
        return False
    origin = request.headers.get("Origin", "")
    return not origin or _host_name(origin) in _LOOPBACK


def _text(value: Any, limit: int) -> str:
    return value[:limit] if isinstance(value, str) else ""


class Tab:
    """One control socket that said hello."""

    def __init__(self, carrier: Any, client_id: str, label: str, local: bool,
                 origin: str, user_agent: str) -> None:
        self.carrier = carrier
        self.client_id = client_id
        self.label = label
        self.local = local
        self.origin = origin
        self.user_agent = user_agent
        self.opened = time.monotonic()
        self.opened_at = _now_iso()
        self.focused = False
        self.focus_mono = 0.0
        self.focus_at = ""
        self.session = ""
        self.prev = ""
        self.next = ""
        self.panes: List[str] = []

    def rank(self) -> Tuple[int, float, float]:
        """Sort key, larger first: focused now, then focused last, then newest."""
        return (1 if self.focused else 0, self.focus_mono, self.opened)


class Registry:
    """The tabs of one daemon that a controller may drive."""

    def __init__(self) -> None:
        self.tabs: Dict[Any, Tab] = {}

    # the control socket -------------------------------------------------- #
    def hello(self, carrier: Any, request: Any, frame: dict, local: bool) -> bool:
        client_id = frame.get("client_id")
        if not isinstance(client_id, str) or not _ID_RE.match(client_id):
            return False
        label = _text(frame.get("label"), MAX_LABEL).strip() or client_id[:8]
        held = self.tabs.get(carrier)
        tab = Tab(carrier, client_id, label, local,
                  _text(request.headers.get("Origin", ""), MAX_NAME),
                  _text(request.headers.get("User-Agent", ""), MAX_NAME))
        if held is not None:
            # A second hello renames the tab; it keeps what it reported.
            for name in ("focused", "focus_mono", "focus_at", "session",
                         "prev", "next", "panes", "opened", "opened_at"):
                setattr(tab, name, getattr(held, name))
        self.tabs[carrier] = tab
        return True

    def state(self, carrier: Any, frame: dict) -> bool:
        tab = self.tabs.get(carrier)
        if tab is None:
            return False
        if "focused" in frame:
            focused = bool(frame.get("focused"))
            if focused:
                tab.focus_mono = time.monotonic()
                tab.focus_at = _now_iso()
            tab.focused = focused
        for name in ("session", "prev", "next"):
            if name in frame:
                setattr(tab, name, _text(frame.get(name), MAX_NAME))
        if isinstance(frame.get("panes"), list):
            tab.panes = [p[:32] for p in frame["panes"][:MAX_PANES]
                         if isinstance(p, str) and p]
        return True

    def gone(self, carrier: Any) -> None:
        self.tabs.pop(carrier, None)

    # readers -------------------------------------------------------------- #
    def _ordered(self, tabs) -> List[Tab]:
        return sorted(tabs, key=Tab.rank, reverse=True)

    def pick(self, target: str) -> Tuple[Optional[Tab], str]:
        """The tab a command for ``target`` goes to, or None and why."""
        if target == "auto":
            local = [t for t in self.tabs.values() if t.local]
            if not local:
                return None, "no local browser has the dashboard open"
            return self._ordered(local)[0], ""
        mine = [t for t in self.tabs.values() if t.client_id == target]
        if not mine:
            return None, f"browser {target!r} has no tab open"
        return self._ordered(mine)[0], ""

    def clients(self) -> List[dict]:
        """One row per browser, local first, then the most recently focused."""
        groups: Dict[str, List[Tab]] = {}
        for tab in self.tabs.values():
            groups.setdefault(tab.client_id, []).append(tab)
        rows = []
        for client_id, tabs in groups.items():
            ordered = self._ordered(tabs)
            top = ordered[0]
            rows.append({
                "client_id": client_id,
                "label": top.label,
                "local": any(t.local for t in tabs),
                "origin": top.origin,
                "user_agent": top.user_agent,
                "tabs": len(tabs),
                "focused": any(t.focused for t in tabs),
                "last_focus_at": max((t.focus_at for t in tabs), default=""),
                "session": top.session,
                "prev": top.prev,
                "next": top.next,
                "panes": list(top.panes),
                "_rank": (1 if any(t.local for t in tabs) else 0,) + top.rank(),
            })
        rows.sort(key=lambda r: r["_rank"], reverse=True)
        for row in rows:
            del row["_rank"]
        return rows

    # the command ---------------------------------------------------------- #
    async def command(self, target: str, action: str, args: dict) -> dict:
        tab, why = self.pick(target)
        if tab is None:
            return {"delivered": False, "reason": why, "client_id": None}
        frame = {"type": "ui_command", "id": next(_ids), "action": action, "args": args}
        try:
            await tab.carrier.send_soon(json.dumps(frame))
        except Exception as exc:  # noqa: BLE001 -- a socket closing under us
            log.debug("ui command not sent", exc_info=True)
            return {"delivered": False, "reason": f"send failed: {exc!r}",
                    "client_id": tab.client_id}
        return {"delivered": True, "reason": "", "client_id": tab.client_id,
                "label": tab.label, "local": tab.local, "id": frame["id"]}


def registry(app: Any) -> Registry:
    reg = app.get(APP_KEY) if hasattr(app, "get") else None
    if reg is None:
        reg = Registry()
        app[APP_KEY] = reg
    return reg


def _error(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


def parse_command(body: Any) -> Tuple[Optional[dict], Optional[str]]:
    """``(target, action, args)`` from a command body, or an error message."""
    if not isinstance(body, dict):
        return None, "body must be a JSON object"
    target = body.get("target", "auto")
    if not isinstance(target, str) or not (target == "auto" or _ID_RE.match(target)):
        return None, "target must be 'auto' or a client_id"
    action = body.get("action")
    if not isinstance(action, str) or not _ACTION_RE.match(action):
        return None, "action must match [a-z][a-z0-9_]{0,31}"
    args = body.get("args", {})
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return None, "args must be a JSON object"
    if len(json.dumps(args)) > MAX_ARGS_BYTES:
        return None, f"args larger than {MAX_ARGS_BYTES} bytes"
    return {"target": target, "action": action, "args": args}, None


def install(app: web.Application) -> Registry:
    reg = registry(app)

    async def h_clients(request: web.Request) -> web.Response:
        rows = reg.clients()
        auto, _ = reg.pick("auto")
        return web.json_response({
            "clients": rows,
            "auto": auto.client_id if auto is not None else None,
        })

    async def h_command(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except (ValueError, UnicodeDecodeError):
            return _error(400, "body must be JSON")
        # Moving a person's screen is the person's act: a session's own
        # request is refused, the same token notwithstanding.
        actor = actors.for_request(request, body if isinstance(body, dict) else None)
        if actors.name_of(actor) != actors.USER:
            return _error(403, "only the person may drive the dashboard")
        parsed, err = parse_command(body)
        if err:
            return _error(400, err)
        result = await reg.command(parsed["target"], parsed["action"], parsed["args"])
        return web.json_response(result)

    app.router.add_get("/api/ui/clients", h_clients)
    app.router.add_post("/api/ui/command", h_command)
    return reg
