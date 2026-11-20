"""The daemon's HTTP surface: REST API, auth, and the static web UI.

Auth model: every ``/api/*`` call (except ``/api/health``) needs either the
Bearer token (CLI, scripts) or the HttpOnly cookie minted by
``POST /api/auth/session`` (browser — the SPA asks the user to paste the token
once). Tokens never travel in URLs, so they cannot leak into access logs or
browser history.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import math
import os
import re
import secrets
import socket
import sys
import time
from datetime import datetime, timezone
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import quote, urlsplit

from aiohttp import WSMsgType, web

from .. import __version__, borrowing, harness_policy, harnesses as harness_registry
from .. import (
    pi_provider,
    config_doc,
    credentials,
    lineage,
    metering,
    profile as profile_mod,
    profile_keys,
    provider_install,
    provider_spec,
    providers,
    quickjob,
    reports as reports_mod,
    runner,
    translators,
    usage,
    profile_usage,
    usage_history,
)
from .. import auto_compact as auto_compact_mod
from .. import config as config_mod
from .. import install
from .. import install_plan
from .. import commit_detail, session_commits
from .. import beads_db, beads_meta
from .. import ghcli, prflow, projects, reposync, reposync_flow, spawn as spawn_mod, store, workspaces
from .. import workspace_usage
from .. import model_prices as model_prices_mod
from .. import plugins, prompt_packs, settings
from .. import worktree as worktree_mod
from .. import wsl_reg_stub
from . import actors, beads as beads_mod, channel, clipboard, connections, delivery_strategy
from . import p2p
from . import ledger_push
from . import opening_contexts, opening_images
from . import uploads
from . import handoff as handoff_mod
from . import loop_lag as loop_lag_mod
from . import pools
from . import line_sync
from . import notice as notice_mod
from . import rag as rag_mod
from . import llm_usage
from . import shared_reads, spawn_events, wallclock
from . import worktree_inventory
from . import work_checkout
from . import vscode as vscode_mod
from . import cflow2_approve, cflow2_web
from . import cflow2_definition
from . import agent_timers
from . import restart_wait
from . import rail_superseded, session_timers, session_prs, session_procs
from . import pr_actions, pr_stamps
from ..cflow2 import expr as cflow2_expr, frontend as cflow2_frontend
from ..cflow2 import inputs as cflow2_inputs, ir as cflow2_ir, runtime as cflow2_runtime, store as cflow2_store
from ..cflow2 import layers as cflow2_layers
from . import (
    briefing, cflow_clock, clipty, compaction_state, ctxsize, loops, model_tiers, onboard,
    prompt_presets, prompter, rebrief, session_input, session_packs, status_checks,
)
from . import paths
from . import daemon_prompt
from . import storage as storage_mod
from . import profile_facts
from . import sessionstats, statsboard, statscompare, statsworker
from . import tokenusage
from . import exited_rows
from . import transcript_view
from . import chat_stream
from . import window as window_mod
from .. import cli_beads
from ..cli_beads import BeadsError
from ..cflow import editor as cflow_editor, engine as cflow_engine, state as cflow_state
from ..cflow.engine import CflowError
from ..cflow.model import WorkflowError
from ..cflow.state import LockBusy, StateError
from ..profile import ProfileError
from . import goto_gate
from . import mesh_roles
from . import reposync_gate
from . import resume_gate
from . import kill_gate
from . import broadcast_gate
from . import flow_nudge
from . import spawn_gate
from . import reposync_agent, reposync_pause
from . import host_code, profiling, restart_gate
from . import restart_notice
from .harness import PI_HARNESS, HarnessError, SessionDef, carries_opening, check_kind
from . import score_goal
from .manager import MAX_NOTE, ManagerError, SessionManager
from . import mesh as mesh_mod
from .mesh import MeshBusy, MeshConflict, MeshError, MeshManager
from .session import STATUS_IDLE, KeyboardHeld, SessionGone
from . import session as session_mod
from . import gate_registry
from . import ws as ws_mod
from . import shadow as shadow_mod
from . import session_opening
from . import login_sessions

#: Prefix of the login cookie. The full name carries a digest of this
#: daemon's token (``cookie_name``): browsers scope cookies by host, not by
#: port, so two daemons on one machine (``:8378`` and a named instance on
#: ``:8379``) under one fixed name overwrote each other's login on every
#: request, and the page fell back to the paste-the-token prompt
#: (claunch-id6sp).
COOKIE_PREFIX = "claunch_session"


def cookie_name(token: str) -> str:
    """The login cookie's name for the daemon that holds ``token``.

    Stable across restarts of one daemon (the token file outlives them) and
    different between daemons, whose tokens are minted independently. A
    rotated token renames the cookie, which costs nothing: the old cookie's
    session died with the rotation anyway.
    """
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]
    return f"{COOKIE_PREFIX}_{digest}"


def login_policy() -> dict:
    """How long a login lasts right now (``daemon.web_login_lifetime_days``).

    ``days`` 0 means a login never expires; ``max_age`` is the cookie's
    ``Max-Age`` in seconds, or ``None`` for the browser-session cookie the
    daemon has always sent. The login screen and the Settings card read the
    same answer from ``/api/health``, which needs no credential -- a browser
    that is about to log in has none.
    """
    return login_sessions.policy()

_STATIC_DIR = Path(__file__).resolve().parent.parent / "web" / "static"


def static_fingerprint(root: Optional[Path] = None) -> str:
    """A short digest of the dashboard's own files (claunch-ijzb9): every
    file's path, size and mtime under ``web/static``, taken once when the
    daemon comes up and published by ``/api/health`` and the control
    socket's ``init`` as ``assets``.

    HTTP caching is not where a page goes stale -- ``revalidate_middleware``
    makes every load revalidate. A tab left open across a restart is: it
    re-reads the new daemon's data through ``boot()`` but keeps drawing it
    with the scripts it loaded from the old one (``fleet-page.js`` drew a
    proposal's inputs empty that way). The page keeps the value it first
    read and, when a later answer carries a different one, says a reload is
    needed. An empty string means the directory could not be read."""
    root = root or _STATIC_DIR
    h = hashlib.sha1()
    try:
        for p in sorted(root.rglob("*")):
            if p.is_file():
                st = p.stat()
                h.update(f"{p.relative_to(root).as_posix()}\0{st.st_size}\0"
                         f"{st.st_mtime_ns}\n".encode("utf-8"))
    except OSError:
        return ""
    return h.hexdigest()[:16]


#: Bodies at least this long are gzip-compressed when the client accepts it.
#: Below it the deflate costs more than the bytes it saves on a local socket.
JSON_GZIP_MIN = 16 * 1024


def _dumps(payload) -> str:
    """``json.dumps`` for the wire: UTF-8 text rather than ``\\uXXXX`` escapes.

    The default escapes every non-ASCII character as six bytes, and a session
    list whose tasks are written in Korean was a fifth larger for it -- on a
    two-second poll. A payload that cannot be encoded (a lone surrogate off a
    filename) is sent escaped instead of costing the caller the response.
    """
    text = json.dumps(payload, ensure_ascii=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = json.dumps(payload)
    return text


def json_response(payload, *, status: int = 200, headers=None) -> web.Response:
    """The JSON reply every handler sends: compact on the wire, cheap on the loop.

    Compression only when the body is worth it and the client asked for it
    (``enable_compression`` without ``force`` reads Accept-Encoding when the
    response starts). aiohttp deflates anything past its sync chunk size in
    its zlib executor, so a megabyte of session list is squeezed off the loop
    that pumps every terminal, not on it.
    """
    return json_text_response(_dumps(payload), status=status, headers=headers)


def json_text_response(text: str, *, status: int = 200, headers=None) -> web.Response:
    """:func:`json_response` for a body that is already JSON text."""
    resp = web.Response(
        text=text, status=status, headers=headers, content_type="application/json",
    )
    if len(text) >= JSON_GZIP_MIN:
        resp.enable_compression()
    return resp


class JSONText(str):
    """A route's JSON body, carried as the text the route wrote.

    A batched read used to parse each route's body back into objects, only
    for the batch to encode them again around it: two passes over every
    payload on the loop that pumps the terminals, for bytes that were
    already right (claunch-xrrn0 -- JSON was 14.8% of the daemon's leaves,
    and the control socket's reads alone 11.1% of the loop). A value of this
    type is spliced into the reply as written; see :func:`_with_answers`.
    """


def _utf16_len(text: str) -> int:
    """``text``'s length as JavaScript counts it (UTF-16 code units)."""
    if text.isascii():
        return len(text)
    return len(text.encode("utf-16-le")) // 2


def _with_answers(head: dict, answers: dict, *, spans: bool = False) -> str:
    """``head`` as JSON text with an ``answers`` member spliced in last.

    The reply of a batch and of a control-socket read: everything but the
    answers is small and encoded here; a :class:`JSONText` answer is the
    route's own text, anything else (a read with no body, a test's stub) is
    encoded. Joined once, so each answer is copied once: a rail is a
    megabyte, and every intermediate string would be another.

    ``spans`` adds a ``spans`` member after the answers: path -> [start, end)
    of that answer's text within this reply, in UTF-16 code units, which is
    how the page's ``String.slice`` counts. The page parses the reply once
    and still has each answer's own text to keep, without encoding the
    parsed answer back to text (claunch-4thlk.4) -- which is what it keeps
    for the next conditional read (claunch-4thlk.2).
    """
    text = _dumps(head)
    parts = [text[:-1], ", " if head else "", '"answers": {']
    at = sum(_utf16_len(p) for p in parts)
    where: dict = {}
    for i, (key, value) in enumerate(answers.items()):
        lead = (", " if i else "") + _dumps(key) + ": "
        body = value if isinstance(value, JSONText) else _dumps(value)
        parts += [lead, body]
        at += _utf16_len(lead)
        end = at + _utf16_len(body)
        where[key] = [at, end]
        at = end
    if spans:
        parts.append('}, "spans": ' + _dumps(where) + "}")
    else:
        parts.append("}}")
    return "".join(parts)


def json_error(status: int, message: str) -> web.Response:
    return json_response({"error": message}, status=status)


log = logging.getLogger("claunch.daemon.api")


def _token_eq(supplied: str, expected: str) -> bool:
    # compare_digest rejects non-ASCII *strings* with a TypeError (a pasted
    # wrong token must yield 401, not a 500) — compare bytes instead.
    return secrets.compare_digest(
        supplied.encode("utf-8"), expected.encode("utf-8")
    )


@web.middleware
async def revalidate_middleware(request: web.Request, handler):
    """Make the dashboard's own assets revalidate, and release the
    connection each one was served on.

    Two things, because the page's assets cause two separate problems and
    both are settled in the same place -- the response that carries them.

    *Revalidation.* ``index.html`` names ``static/app.js`` with no version,
    and aiohttp's static handler sends no ``Cache-Control``, so browsers
    fall back to *heuristic* freshness (a fraction of the file's age) and
    serve a stale bundle without ever asking us. A daemon that has already
    been upgraded then keeps rendering the old UI, which reads as "the fix
    did not ship". ``no-cache`` does not mean "do not store": the ETag and
    Last-Modified the static handler already sends turn each load into a
    conditional GET that answers 304 in a couple of hundred bytes.

    *Compression.* ``app.js`` is a 2.9 MB single bundle served over relays
    as well as localhost, and the relay path pays the full weight on every
    cold load. Files under ``/static/`` that are text (script, stylesheet,
    svg, json) are gzip-encoded when the client says it accepts gzip; a
    revalidating load still answers 304 untouched, so the CPU is paid once
    per cold load, not per poll.

    *Release.* A browser keeps a connection in its pool after the answer
    arrives -- Firefox for 115 seconds by default -- and counts it against
    a per-server ceiling of six. This page asks for twelve assets on a
    load, so the load alone fills that pool, and for the next two minutes a
    terminal's WebSocket upgrade waits in the browser's own connection
    queue without ever being sent. Measured: at 10:02:56 six firefox
    connections opened for ``app.js``, ``observer.js``, ``search-anything
    .js``, ``diagram-viewport.js``, ``session-tabs.js`` and one ``/api/
    batch``; from 10:03:02 to 10:03:34 the page reported twenty terminal
    sockets it could not open (claunch-6j09). Closing the connection with
    the response returns the slot when the asset is delivered rather than
    two minutes later. It costs one TCP handshake per asset, which over
    127.0.0.1 is not a cost worth keeping the pool for.

    Both apply to the page and its assets only. ``/api/`` is left alone: it
    is where the reads live, and they are on a socket of their own.
    """
    response = await handler(request)
    path = request.path
    if path == "/" or path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "no-cache")
        if _wants_gzip(request, response):
            response.enable_compression(web.ContentCoding.gzip)
        response.force_close()
    return response


#: Extensions worth gzip-encoding under ``/static/`` — text-shaped assets
#: only. Fonts and raster images are already compressed; running them
#: through gzip again spends CPU on bytes that only get bigger. The check
#: is by path, not response Content-Type: at middleware time the static
#: handler's FileResponse has not been prepared, so its Content-Type is
#: still the octet-stream placeholder.
_GZIP_SUFFIXES = frozenset(
    {".js", ".mjs", ".css", ".html", ".htm", ".svg", ".json", ".map",
     ".xml", ".txt", ".webmanifest"}
)


def _wants_gzip(request: web.Request, response: web.StreamResponse) -> bool:
    """Whether this static answer should be gzip-encoded.

    A conditional GET that will answer 304 carries no body, but aiohttp
    stamps the enabled coding on the 304's headers all the same — and a 304
    that promises a gzip body its empty payload cannot deliver makes the
    next unconditional GET mis-decode. So a request revalidating a cached
    copy skips compression: the 304 needs nothing, and a changed file's 200
    is the rare, self-healing case (the next load holds the fresh copy and
    revalidates normally).
    """
    if request.method not in ("GET", "HEAD"):
        return False
    if response.status != 200:
        return False
    if request.headers.get("If-None-Match") or request.headers.get("If-Modified-Since"):
        return False
    if request.path != "/" and Path(request.path).suffix.lower() not in _GZIP_SUFFIXES:
        return False
    accepted = request.headers.get("Accept-Encoding", "").lower()
    return any(e.strip().split(";")[0].strip() == "gzip" for e in accepted.split(","))


#: A refused cflow v2 operation or an unreadable v2 definition/run: a 400
#: with the message, like the v1 engine's errors.
_CFLOW2_ERRORS = (
    cflow2_runtime.FlowError, cflow2_store.StoreError, cflow2_frontend.FrontendError,
    cflow2_ir.IRError, cflow2_expr.ExprError,
)


@web.middleware
async def error_middleware(request: web.Request, handler):
    try:
        return await handler(request)
    except MeshBusy as exc:
        # Backpressure, not a bad request: the send was well-formed and the
        # recipients exist — they are simply too far behind to take it. 429
        # with Retry-After is the one status a caller can act on without
        # reading prose, and the entries let a dashboard mark the rows.
        # Ahead of the MeshError arm below, which would otherwise swallow it
        # (MeshBusy is a MeshError) and report a retryable condition as 400.
        resp = json_response(
            {
                "error": str(exc),
                "deferred": exc.entries,
                "retry_after": exc.retry_after,
            },
            status=429,
        )
        if exc.retry_after:
            resp.headers["Retry-After"] = str(int(exc.retry_after))
        return resp
    except (SessionGone, MeshConflict, LockBusy, KeyboardHeld, restart_gate.GateBusy,
            goto_gate.GateBusy, resume_gate.GateBusy) as exc:
        # LockBusy is transient by construction (the other writer is mid-
        # transition), so it gets a retryable status, not a flat 400.
        # KeyboardHeld is transient in the same way, and for the most human
        # reason there is: somebody is typing there and the keys were not
        # sent. Both want the caller to come back, not to give up. GateBusy
        # is the same shape: one restart gate, and a second asker must wait
        # for the first request to be settled before it may ask.
        return json_error(409, str(exc))
    except (
        ManagerError,
        HarnessError,
        ProfileError,
        CflowError,
        WorkflowError,
        StateError,
        MeshError,
        BeadsError,
        cflow2_web.ChoiceError,
    ) as exc:
        if isinstance(exc, cflow2_web.InputsInvalid):
            # per-field errors for the start form (docs/cflow-v2.md 2.6)
            return json_response({"error": str(exc), "errors": exc.errors}, status=400)
        return json_error(400, str(exc))
    except _CFLOW2_ERRORS as exc:
        return json_error(400, str(exc))
    except web.HTTPException:
        raise


@web.middleware
async def record_middleware(request: web.Request, handler):
    """Write down that a request arrived, and on which connection.

    Outermost, so it sees the refusals the auth middleware makes as well as
    the requests that get through. aiohttp's access log is off on this
    daemon (``AppRunner(access_log=None)``) and turning it on would put every
    poll of every open page in the log; this keeps a bounded window in memory
    instead, which is what ``/api/connections`` needs and what the log cannot
    give (claunch-restart-disconnect-banner-12p2).
    """
    status = 0
    try:
        response = await handler(request)
        status = getattr(response, "status", 0)
        return response
    except web.HTTPException as exc:
        status = exc.status
        raise
    finally:
        try:
            connections.install(request.app).request(request, status)
        except Exception:  # noqa: BLE001 -- diagnosis must not fail a request
            log.debug("could not record a request", exc_info=True)


#: Sec-Fetch-Site values a cookie-authenticated request may carry: the
#: dashboard's own fetches (same-origin) and what the user typed or
#: bookmarked (none).
_OWN_FETCH_SITES = frozenset({"same-origin", "none"})

#: Sec-Fetch-Dest values of a request whose response the browser draws and the
#: **initiating page never gets to read**: a document navigation (a report
#: opened in its own tab, a download), and the media a document or a page embeds
#: (``<img>``, a frame). See ``_shown_not_fetched``.
_SHOWN_DESTS = frozenset({"document", "image", "frame", "iframe"})


def _shown_not_fetched(request: web.Request) -> bool:
    """Whether the browser shows this response and hands no byte of it to a page.

    A cross-site page cannot read what it makes the browser **display**: a
    navigation replaces the top-level document (or fills a frame the page
    cannot read back), and a ``no-cors`` subresource is opaque to its
    script -- an image taints the canvas it is drawn into. So the login
    cookie riding on such a GET reaches only the person looking at the page,
    which is what the cookie is for. What the gate exists to stop stays
    stopped: a write, a WebSocket, and every fetch whose response the page
    could read if the daemon let it (``Sec-Fetch-Dest: empty``, ``script``).

    This is the same reading as the ``/vscode/`` branch below -- ask only
    what can change something -- applied to what the browser *renders*.
    It is what makes a report or an opening image open at all when the
    reader reached it from another origin: a relay tunnel puts the dashboard
    under one origin and a pasted link can be followed from anywhere, and
    either way the browser labels the request cross-site (claunch-17ewk).

    Sec-Fetch-Dest is sent by every browser that sends Sec-Fetch-Site, so a
    request without it falls through to the gate rather than past it.
    """
    if request.method not in ("GET", "HEAD"):
        return False
    if (request.headers.get("Sec-Fetch-Mode") or "").lower() == "cors":
        return False
    return (request.headers.get("Sec-Fetch-Dest") or "").lower() in _SHOWN_DESTS


def _initiator_hint(request: web.Request) -> str:
    """The headers that name where a refused request came from, for the log.

    ``Sec-Fetch-Site`` alone says "another page", not which one. Neither the
    refusal record (daemon/connections.py) nor this line kept the two values
    that would answer it, so a report page refused at 2026-11-13 23:58 left
    its initiator unknown (claunch-17ewk). Written only when present.
    """
    parts = []
    dest = request.headers.get("Sec-Fetch-Dest")
    if dest:
        parts.append(f"dest={dest}")
    referer = request.headers.get("Referer")
    if referer:
        parts.append(f"referer={referer}")
    return ("; " + "; ".join(parts)) if parts else ""


def _foreign_origin(request: web.Request) -> Optional[str]:
    """Why a cookie-carrying request came from a page other than the dashboard, or None.

    The login cookie is SameSite=Strict, but a cookie's site ignores the port:
    every port of the dashboard's host is the same site, so a page served on
    one of them gets the cookie attached to a POST or a WebSocket it opens to
    the daemon. CORS hides the response, not the effect, and a WebSocket is not
    covered by CORS at all (claunch-dsb28; the web debug page framed arbitrary
    pages that way until claunch-o8pb7.2 moved them into the daemon's own
    browser). The browser says
    where a request came from: Sec-Fetch-Site in every current browser,
    Origin where that is missing. Both are computed against the URL the
    browser is on, so a relay in front of the daemon does not change them.
    """
    site = request.headers.get("Sec-Fetch-Site")
    if site is not None:
        return None if site in _OWN_FETCH_SITES else f"Sec-Fetch-Site: {site}"
    origin = request.headers.get("Origin")
    if not origin:
        return None
    if urlsplit(origin).netloc.lower() != request.host.lower():
        return f"Origin: {origin}"
    return None


def build_auth_middleware(token: str, cookie_sessions):
    cookie_key = cookie_name(token)

    @web.middleware
    async def auth_middleware(request: web.Request, handler):
        path = request.path
        # /vscode/ is a proxy into code-server, which runs with no auth of its
        # own (daemon/vscode.py): this gate is the only one in front of it.
        gated = path.startswith("/api/") or path.startswith("/vscode/")
        if not gated or path == "/api/health" or path == "/api/auth/session":
            return await handler(request)
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and _token_eq(auth[7:], token):
            request[actors.AUTH_VIA_KEY] = actors.AUTH_BEARER
            return await handler(request)
        cookie = request.cookies.get(cookie_key)
        if cookie and cookie in cookie_sessions:
            # ``in`` is the lifetime check too (daemon/login_sessions.py): a
            # cookie older than daemon.web_login_lifetime_days answers False
            # here and drops into the refusal below like one this daemon
            # never minted.
            # The browser attached the cookie; whether the dashboard sent the
            # request is a separate question. Under /vscode/ only what can
            # change something is asked: the editor's webviews load their
            # resources from sandboxed frames, which count as another site.
            # Under /api/ the same question is asked of the browser's own
            # description: a request the browser shows rather than hands to a
            # page (a report in its tab, an image) leaks nothing to the
            # initiating page and is let through (claunch-17ewk, see
            # ``_shown_not_fetched``).
            checked = (path.startswith("/api/") and not _shown_not_fetched(request)) or (
                request.method not in ("GET", "HEAD", "OPTIONS")
                or request.headers.get("Upgrade", "").lower() == "websocket"
            )
            foreign = _foreign_origin(request) if checked else None
            if foreign:
                try:
                    connections.install(request.app).refused(request, "foreign origin")
                    log.info("refused %s %s: cookie from another page (%s%s)",
                             request.method, path, foreign, _initiator_hint(request))
                except Exception:  # noqa: BLE001 -- diagnosis must not fail a request
                    log.debug("could not record a refusal", exc_info=True)
                return json_error(403, "cross-origin request refused: the login cookie "
                                       "only works for the dashboard's own pages")
            # How it authenticated is the one thing that tells the dashboard
            # from a shell: actors.from_request reads it (claunch-o6xws).
            request[actors.AUTH_VIA_KEY] = actors.AUTH_COOKIE
            return await handler(request)
        # Write the refusal down. Nothing else does: the access log is off,
        # and a refused upgrade never reaches a handler, so a terminal that
        # could not authenticate left no trace at all while the page showed
        # "disconnected" (claunch-restart-disconnect-banner-12p2). The reason
        # separates a request that brought no credential from one whose
        # cookie this daemon has never heard of, which is what a restart
        # leaves behind.
        reason = "stale cookie" if cookie else "no credential"
        try:
            connections.install(request.app).refused(request, reason)
            log.info(
                "refused %s %s: %s (upgrade=%s peer=%s)",
                request.method, request.path, reason,
                request.headers.get("Upgrade", "").lower() == "websocket",
                request.remote,
            )
        except Exception:  # noqa: BLE001 -- diagnosis must not fail a request
            log.debug("could not record a refusal", exc_info=True)
        if path.startswith("/vscode/"):
            # An editor tab is a page, not a fetch: say where to log in.
            return web.Response(
                status=401, content_type="text/html",
                text="<!doctype html><meta charset=utf-8><title>VS Code</title>"
                "<p style='font:15px system-ui;margin:2em'>Log in to the claunch "
                "dashboard first, then open VS Code from it again.</p>",
            )
        return json_error(401, "authentication required")

    return auth_middleware


def _relay_unconfigured() -> dict:
    from .relay_uplink import unconfigured_state

    return unconfigured_state()


class _Unset:
    """A keyword default that means "nobody said", distinct from ``None``.

    ``beads_board_root`` needs that: ``None`` is a real answer — the daemon
    stands outside any repository, so there is no root for the default board
    row — while omitting the argument must still compute one. An object()
    sentinel would do the same job, but this one prints as itself in a
    signature and in a test failure.
    """

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "<unset>"


_UNSET = _Unset()


def board_root_default() -> Optional[Path]:
    """The root the board list draws ``claunch-default`` from, or ``None``.

    ``None`` is an answer, not a failure: it is what
    :func:`claude_launcher.cli_beads.repo_root` says for a directory no git
    repository and no registered workspace claims, and
    :func:`claude_launcher.beads_db.default_ref` then draws no row — there
    is nowhere for that board to be. ``build_app`` calls this once and stores
    the answer in ``app["beads_board_root"]``; nothing on a request path calls
    it again (claunch-6d3ih).

    The directory is the daemon's own: ``__main__`` moves there
    (``daemon_client.daemon_cwd()``) before the app is built, so this reads
    the same value a request-time ``os.getcwd()`` used to. A directory
    removed from under the process makes ``os.getcwd()`` raise, and that is
    answered as ``None`` rather than left to fail startup — a board list with
    no fallback root is a page that offers no Create button, while an
    exception here is a daemon that does not boot.
    """
    try:
        here = os.getcwd()
    except OSError:  # the directory was removed under the process
        return None
    return cli_beads.repo_root(here)


def build_app(
    manager: SessionManager,
    token: str,
    *,
    started_at: float,
    mesh: MeshManager | None = None,
    relay_state=None,
    shell: "clipty.ShellPty | None" = None,
    beads: "beads_mod.Board | None" = None,
    beads_board_root=_UNSET,
    rag: "rag_mod.RagService | None" = None,
    window: "window_mod.WindowManager | None" = None,
    gate_timeout: float = restart_gate.GATE_TIMEOUT,
    goto_timeout: float = goto_gate.GATE_TIMEOUT,
    shared_read_max_age: float = 0.0,
    threads_store=None,
) -> web.Application:
    cookie_sessions = login_sessions.LoginSessions()
    # Identifies this daemon *process*, and is handed out by /api/health (which
    # needs no auth), /api/daemon and every terminal socket's init frame. A
    # value a client has not seen before means the daemon it was talking to is
    # gone: its login cookie died with it (they live in memory, above), the pids
    # it published belong to the previous incarnation, and any socket still held
    # open is bound to nothing. Uptime could be read the same way, but only by
    # subtraction and only if the client kept the previous reading; an id says
    # it outright, and says it identically on all three surfaces.
    boot_id = secrets.token_hex(8)
    app = web.Application(
        middlewares=[
            revalidate_middleware,
            error_middleware,
            record_middleware,
            build_auth_middleware(token, cookie_sessions),
            # Inside auth, so only a write that was let in drops a shared
            # answer (claunch-jkvpv).
            shared_reads.build_middleware(),
        ]
    )
    app["manager"] = manager
    # What this boot has left to do (claunch-9akgh). ``_serve`` overwrites
    # it with the restoring phase before it binds the port; an app built
    # without a boot -- tests, embedders -- is ready by definition.
    app["boot"] = {"phase": "ready", "done": 0, "total": 0}
    # One answer per read for the routes every open dashboard polls; off
    # (0) unless the daemon's configuration turns it on -- see
    # daemon/shared_reads.py.
    app["shared_reads"] = shared_reads.SharedReads(shared_read_max_age)
    app["mesh"] = mesh if mesh is not None else MeshManager(manager)
    from . import mesh_chat, observer, operators_v2
    observer.install(app)
    mesh_chat.install(app)
    operators_v2.install(app, create=_create_session, gates=_operator_gates,
                         work=lambda sessions: _operator_work(app, sessions))
    from . import local_sync_api
    local_sync_api.install(app)
    clipboard.install(app)
    vscode_mod.install(app)
    app["relay_state"] = relay_state if relay_state is not None else _relay_unconfigured
    app["token"] = token
    app["cookie_sessions"] = cookie_sessions
    app["cookie_name"] = cookie_name(token)
    app["started_at"] = started_at
    # The same moment as a wall clock, which is what "when did this daemon
    # come up" means to a person. ``started_at`` is monotonic — it can only
    # ever become a duration; /api/health hands this out so the restart
    # notice can name the restart's own time, not just when the page
    # happened to notice it. Same stamp daemon.json writes.
    app["started_wall"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    app["boot_id"] = boot_id
    # Which dashboard files this daemon serves (claunch-ijzb9): an open page
    # compares it with the value it loaded under to see its scripts are old.
    app["assets"] = static_fingerprint()
    app["shutdown_event"] = asyncio.Event()
    #: Whether the shutdown now in progress should spawn a successor. Read by
    #: ``__main__`` after the loop drains — the handler only marks intent.
    app["restart_requested"] = False
    #: How the shutdown now in progress treats the PTY host and its sessions
    #: (claunch-xnnct.1): "keep" leaves them running for the successor to
    #: adopt, "full" and "stop" end them and the host. Read by ``__main__``
    #: at teardown. "stop" until a request says otherwise -- a shutdown
    #: nobody named (a signal) ends everything, as without a host.
    app["restart_mode"] = "stop"
    #: Whether the successor this shutdown spawns runs under py-spy
    #: (claunch-1owdq). Set by the web UI's profiling buttons, on the
    #: immediate door and on the gate's approval; ``__main__`` reads it into
    #: its spawn plan. Off unless a person asked for it.
    app["restart_profiling"] = False
    #: The approval gate the agent path waits behind; see restart_gate.
    app["restart_gate"] = restart_gate.RestartGate(app, timeout=gate_timeout)
    #: The approval gate a leader's child-run goto waits behind; see
    #: goto_gate. Its nudge is the cflow action handlers' own helper, so the
    #: settled move reaches the child driver the same way a human's goto does.
    #: The approval gate a session's repository sync waits behind; see
    #: reposync_gate. Unanswered expires as a refusal.
    app["reposync_gate"] = reposync_gate.ReposyncGate()
    #: The approval gate an agent's request to resume an exited session
    #: waits behind; see resume_gate. An agent's request has no deadline;
    #: the daemon's own reviewer recycle carries one (claunch-4hpjw), whose
    #: timers are armed here at startup. Kept on disk.
    app["resume_gate"] = resume_gate.ResumeGate(
        manager=manager,
        path=resume_gate.path(),
        notify=functools.partial(_deliver_to_session, manager),
    )
    app.on_startup.append(app["resume_gate"].start)
    app.on_shutdown.append(app["resume_gate"].cancel)
    #: The approval gate an agent's kill of another session waits behind
    #: (claunch-5aysr); see kill_gate. No deadline, kept on disk.
    app["kill_gate"] = kill_gate.KillGate(
        manager=manager,
        path=kill_gate.path(),
        notify=functools.partial(_deliver_to_session, manager),
        end=functools.partial(_kill_gate_end, app),
    )
    #: The approval gate an agent's send to five or more sessions waits
    #: behind (claunch-gaz90); see broadcast_gate. Five minutes, unanswered
    #: means not sent; kept on disk.
    app["broadcast_gate"] = broadcast_gate.BroadcastGate(
        path=broadcast_gate.path(),
        notify=functools.partial(_deliver_to_session, manager),
        send=functools.partial(_broadcast_gate_send, app),
    )
    app["mesh"].broadcast_gate = app["broadcast_gate"]

    async def _arm_broadcast_gate(_app: web.Application) -> None:
        _app["broadcast_gate"].start()

    app.on_startup.append(_arm_broadcast_gate)
    #: A driver's request that its person act on its cflow run
    #: (claunch-g08xz); see flow_nudge. In memory, settled from the run files.
    app["flow_nudge"] = flow_nudge.NudgeBoard(alive=functools.partial(_nudge_alive, manager))
    #: The approval gate an operator's request for a session waits behind
    #: (claunch-iw5i8.15); see spawn_gate. Five minutes, unanswered counts
    #: as approved (a resume expires into a new session); kept on disk.
    gate = spawn_gate.SpawnGate(
        manager=manager,
        path=spawn_gate.path(),
        create=functools.partial(_spawn_gate_create, app),
        model_permission=functools.partial(_spawn_model_permission, manager),
        notify=functools.partial(_deliver_to_session, manager),
        on_settle=lambda row: app["operators_v2"].spawn_settled(row),
    )
    app["spawn_gate"] = gate
    app.on_startup.append(gate.start)
    app.on_shutdown.append(gate.cancel)
    # workspace name -> the disk-usage measurement running for it (claunch-2oait)
    app["ws_usage_tasks"] = {}
    app["ws_sync_locks"] = {}
    app["goto_gate"] = goto_gate.GotoGate(
        app,
        manager=manager,
        timeout=goto_timeout,
        nudge=functools.partial(_nudge_sessions, manager),
    )
    # A cflow start selected immediately after session creation can arrive
    # before the harness has mounted its input.  Keep those deliveries alive
    # after the HTTP response so the run remains bound to the new session
    # while its readiness gate finishes.
    app["cflow_nudge_tasks"] = set()
    app.on_shutdown.append(_close_cflow_nudges)
    app["websockets"] = set()
    # The remote-shadow directory (daemon/shadow.py), built on first read:
    # a holder rather than a key set later, because the app is frozen by then.
    app["shadow"] = {}
    # Who is holding a socket right now, and the last hundred that closed
    # (daemon/connections.py). The close log alone could not answer whether
    # new sockets were being refused, because a refused one writes nothing.
    connections.install(app)
    # Open terminal sockets never close on their own; without this, runner
    # cleanup waits its shutdown timeout for every browser tab left open.
    app.on_shutdown.append(close_websockets)
    # The CLI tab's raw shell: one per daemon, injected for tests.
    app["shell"] = shell if shell is not None else clipty.ShellPty()
    app.on_shutdown.append(_close_cli_shell)
    # The board: one per daemon, injected for tests. Its exit sweep rides the
    # manager's hook so every ending — kill, wind-down, /exit, crash — reaches
    # the board, and a daemon shutdown (not an ending) does not.
    board = beads if beads is not None else beads_mod.Board()
    app["beads"] = board
    # Boards another daemon hosts (claunch-mfovj). The link lives on the mesh
    # manager, which is built above, so the board is handed its transport now
    # that both exist. A mesh double that is only a message sink has no link,
    # and a daemon whose mesh cannot cross to a peer genuinely cannot reach a
    # remote board -- ``None`` makes every such board answer "no relay link",
    # which is what the operator would see on a daemon with no mesh at all.
    board.bind_remote(getattr(app["mesh"], "peer_http_json", None))
    # The root the board list draws ``claunch-default`` from while it is
    # unpinned (claunch-6d3ih). Computed **once**, here, so every reader of
    # the list agrees on it and none of them asks the process's directory at
    # request time: the three Settings routes used to each call
    # ``repo_root(os.getcwd())``, and a ``None`` from any of them dropped the
    # row that reset and Create need. ``None`` is still the answer outside a
    # repository, where there is no root to name; the row is then absent by
    # design (beads_db.default_ref). It is *not* the pin: see
    # ``beads_db.pick_default_root``, which requires a database that already
    # exists and is left alone by this value.
    app["beads_board_root"] = (
        board_root_default() if beads_board_root is _UNSET else beads_board_root
    )
    # Mesh audience selectors (``to: "@in_review"``) resolve against this
    # board; the mesh manager itself knows nothing about boards.
    app["mesh"].audience_resolver = functools.partial(
        _mesh_audience, manager, board
    )
    manager.exit_hooks.append(board.session_exited)
    # The cflow v2 gates that wait on a person, recorded on disk as they open
    # and close (claunch-6vq2m.1). The rail reads compare against it; an
    # archived or removed session's gates close with the record.
    gates = gate_registry.GateRegistry(gate_registry.default_path())
    app["gates"] = gates
    gate_registry.install(gates)
    filed_hooks = getattr(manager, "filed_hooks", None)
    if filed_hooks is not None:
        filed_hooks.append(gate_registry.lifecycle_closer(gates))

    async def _uninstall_gates(_app: web.Application) -> None:
        if gate_registry.active() is gates:
            gate_registry.install(None)

    app.on_cleanup.append(_uninstall_gates)
    # A failed or paused session's sweep waits for the person settling it
    # (claunch-0j6gb.1, claunch-ijot0); test registries may not have the list.
    settle_hooks = getattr(manager, "settle_hooks", None)
    if settle_hooks is not None:
        settle_hooks.append(board.session_settled)
    # A finished sweep stamps ``swept_at`` on the session; persisting right
    # after is what keeps the next restart from sweeping that ending again.
    # Tests hand in registries without persist.
    persist = getattr(manager, "persist", None)
    if persist is not None:
        board.swept_hooks.append(persist)
    # The reserved default board. Pinned once, to the board this daemon was
    # already using, so every issue filed before workspaces had boards of
    # their own keeps reading as that one's -- nothing is copied and nothing
    # moves. Afterwards it is an ordinary setting on the Settings page like
    # any other board's.
    #
    # Two candidates, because the daemon's working directory alone is not
    # enough: a daemon launched from the home directory has no checkout
    # there, and pinned nothing at all. The checkout this code runs from is
    # the second answer -- in an editable install it is the repository whose
    # board every session was filing into. It goes through repo_root like the
    # first, so a daemon running out of a linked worktree names the main
    # checkout's board (a worktree holds no database of its own). Only a root
    # that already holds a database is pinned.
    try:
        source = beads_db.source_checkout()
        beads_db.ensure_default(beads_db.pick_default_root([
            cli_beads.repo_root(os.getcwd()),
            cli_beads.repo_root(str(source)) if source is not None else None,
        ]))
    except Exception:  # an unwritable config must not stop the daemon
        log.exception("beads: could not pin the %s board", beads_db.DEFAULT_BOARD)
    # The one-time `claunch-default` allow_boards backfill (claunch-6hhbz.2,
    # D6=A) used to run here. It is in `daemon/__main__.py`'s startup now:
    # `build_app` is called by every test, and a migration that writes the
    # operator's config must not fire from a test harness. See
    # `store.migrate_default_board_allow` and `_migrate_beads_allow` there.
    # Pending merge/handoff requests (daemon/handoff.py): one per daemon, and
    # runtime-only like the board's wind-downs. An exit of any kind makes a
    # pending request on that session moot, so it rides the same hook.
    app["handoff"] = handoff_mod.Handoffs()
    manager.exit_hooks.append(lambda s: app["handoff"].forget(s.sdef.name))
    # Semantic search over that board and this fleet (daemon/rag.py): one
    # service per daemon, injected for tests. Off until the rag: block is
    # filled in; its indexes are derived data under the daemon directory.
    app["rag"] = rag if rag is not None else rag_mod.RagService(board=board, manager=manager)
    # Its producers: every board write the daemon makes, every registry
    # change, every briefing the cache persists. All three are no-ops until
    # the block is configured; the watcher for the writes ``claunch beads``
    # makes without the daemon starts with the app and stops with it, and the
    # boot catch-up rides its first tick. The briefing hook is module-level,
    # so it is taken back at shutdown rather than left for the next app.
    rag_service: rag_mod.RagService = app["rag"]
    board.write_hooks.append(rag_service.on_board_write)
    # Tests hand in registries that carry only exit_hooks; the fleet corpus
    # then follows endings alone, which is all such a registry has.
    change_hooks = getattr(manager, "change_hooks", None)
    if change_hooks is not None:
        change_hooks.append(rag_service.on_sessions_changed)
    manager.exit_hooks.append(rag_service.on_sessions_changed)
    briefing.persist_hooks.append(rag_service.on_sessions_changed)
    from . import search_anything
    search_anything.install(app)
    from . import glossary_api
    glossary_api.install(app)
    # Workspace knowledge records: decisions, vision, needs (claunch-269q1).
    from . import knowledge_api
    knowledge_api.install(app)
    from . import retrospection_api
    retrospection_api.install(app)
    # Fleet read of session faults (daemon/session_fault_api.py,
    # claunch-pczoc): which sessions the harness itself has stopped, read
    # off each session's screen by daemon/session_fault.py.
    from . import session_fault_api
    session_fault_api.install(app)
    # Leader faults (daemon/leader_fault.py, claunch-9djny): a fault on a
    # session that holds a mesh's leader role, while its state still owes the
    # project work. The dashboard raises a fatal notification from this.
    from . import fault_pause, leader_fault
    leader_fault.install(app)
    # Usage-limit pauses whose stated reset has passed (daemon/fault_pause.py,
    # claunch-ijot0): the dashboard tells the person a resume is theirs to make.
    fault_pause.install(app)
    from . import spec_api
    spec_api.install(app)
    # Fleet presets (daemon/fleet_api.py, claunch-d0hji): agent trees that
    # expand into a work spec and launch through its import.
    # An agent's fleet launch proposal (daemon/fleet_proposals.py,
    # claunch-9t953) waits there for a person, with no deadline.
    # The milestone queue (daemon/milestone_queue.py, claunch-ptgkg): uploaded
    # milestone specs wait their turn; a turn imports and files a proposal.
    from . import fleet_api, fleet_proposals, milestone_queue
    fleet_api.install(app, proposals=fleet_proposals.FleetProposals(
        path=fleet_proposals.path(),
        notify=functools.partial(_deliver_to_session, manager)),
        queue=milestone_queue.MilestoneQueue(path=milestone_queue.path()))
    # World-model simulations (daemon/sim_api.py, claunch-efnbt): records,
    # ownership (released by an exit hook it adds), rounds, owner notices.
    from . import sim_api
    sim_api.install(app)
    # Definition-drift checks for live cflow v2 runs (daemon/cflow2_definition.py,
    # claunch-f1og0): one sweep per daemon start over the sessions that can
    # still act on the answer, never a poll. Its verdicts feed the run page
    # and the session header's update control.
    from . import cflow2_definition
    cflow2_definition.install(app)
    # Session QA (daemon/qa_api.py, claunch-l8vyi): questions a session puts
    # to the user, answered in its QA pane and typed back into it.
    from . import qa_api
    qa_api.install(app)
    # Session plans (daemon/plan_api.py, claunch-7jzp8): the steps, branch
    # decisions and closure items a session shows in its plan pane; the
    # user's decisions there are typed back into it.
    from . import plan_api
    plan_api.install(app, create=_create_session)
    # Session wrap-up drafts (daemon/wrapup_api.py, claunch-ar8jn): glossary,
    # category and knowledge entries a session files, written into their
    # stores only when the user confirms them in the wrap-up pane.
    from . import wrapup_api
    wrapup_api.install(app)
    # Turn-end QA nudges (daemon/qa_nudge.py, claunch-165w6): a session that
    # ended its turn asking the user in plain text is told to use qa_ask.
    # After qa_api: the clock reads app["qa"] for the agent's own writes.
    from . import qa_nudge
    qa_nudge.install(app)
    # Context summaries (daemon/ctxsum.py, claunch-5cijd.1): each session's
    # conversation summarized as it grows, into its own ledger. Off by
    # default (daemon.ctxsum); the routes answer either way.
    from . import ctxsum
    ctxsum.install(app)
    # Reference graph (daemon/refgraph*.py, claunch-5cijd.15): which record
    # points at which, read from the stores and from the segment summaries.
    from . import refgraph_api
    _refgraph = refgraph_api.install(app)
    app["ctxsum"].refgraph = _refgraph.record_model
    # The attention event log (daemon/attention_log.py, claunch-5cijd.11):
    # where the person looked, appended in order, beside the ctxsum ledger.
    from . import attention_log
    attention_log.install(app)
    # Session threads (daemon/threads_api.py, claunch-doj98): sub-topic
    # conversations beside the terminal, typed into the session by id.
    from . import threads_api
    # ``threads_store``: a test standing up two daemons in one process gives
    # each its own store, as two machines have (claunch-zh0l8).
    threads_api.install(app, threads_store)
    # Each session's own shell (daemon/session_shells.py), and its agent
    # face (daemon/shell_api.py). The CLI tab's shell above is the user's
    # alone — no agent route reaches it (claunch-jg8pt rolled that back).
    # Installed before shell_api, which reads app["session_shells"].
    from . import session_shells
    session_shells.install(app)
    from . import shell_api
    shell_api.install(app)
    # Mega threads (daemon/megathread_api.py, claunch-v5nhp): one input box
    # that reaches several session threads, with Jev deciding which of them a
    # message is for. After threads_api: delivery posts a user message into
    # the chosen thread through its path.
    from . import megathread_api
    megathread_api.install(app)
    # Notice sync (daemon/notice_sync.py, claunch-mfzlv): a card read or put
    # away in one browser goes down in the others on their next poll.
    from . import notice_sync
    notice_sync.install(app)
    # The web debug page (daemon/webdebug.py, claunch-o8pb7.2): a page under
    # development loaded in the daemon's own headless browser, whose screen is
    # streamed to a window the user drives, and to the session the user picked.
    from . import webdebug
    webdebug.install(app)
    # The VM registry (daemon/vmhub.py, vm-setup-8s6): tart VMs the daemon
    # runs, who may look at and drive each, and the macOS VM slots.
    from . import vm_api
    vm_api.install(app)
    # A session that ends gives back the VM control it held (its grants stay,
    # so a resumed session of the same name keeps its access).
    manager.exit_hooks.append(vm_api.exit_hook(app))
    # deep_think (daemon/deep_think.py): a session asks itself a question and
    # a quick-fork of it answers. Needs app["handoff"] (set above): the answer
    # is a merge, and the module hooks how that merge is written and kept.
    from . import deep_think
    deep_think.install(app)
    # Category trees (daemon/category_api.py, claunch-p2v4m): the workspace
    # keyword index of sessions and issues. After app["handoff"]: assign to
    # tree is a quick-fork whose merge the module writes and settles.
    from . import category_api
    category_api.install(app)
    app.on_startup.append(_start_rag)
    app.on_shutdown.append(_stop_rag)
    # How late the loop runs its callbacks: the part of the page's round
    # trip that is the daemon being busy (claunch-y9ax9).
    try:
        lag_threshold = float(
            store.daemon_config().get("loop_lag_log_s", loop_lag_mod.LOG_THRESHOLD)
        )
    except (TypeError, ValueError):
        lag_threshold = loop_lag_mod.LOG_THRESHOLD
    app["loop_lag"] = loop_lag_mod.LoopLag(
        log_threshold=lag_threshold,
        sample_stalls=bool(store.daemon_config().get("loop_lag_sample", True)),
    )
    app.on_startup.append(_start_loop_lag)
    app.on_shutdown.append(_stop_loop_lag)
    # The profile registry and the borrow verdicts derived from it, read once
    # per interval instead of once per request (daemon/profile_facts.py,
    # claunch-89eom). Every profile-reading handler answers from here.
    try:
        facts_interval = float(
            store.daemon_config().get("profile_facts_s", profile_facts.DEFAULT_INTERVAL)
        )
    except (TypeError, ValueError):
        facts_interval = profile_facts.DEFAULT_INTERVAL
    app["profile_facts"] = profile_facts.ProfileFacts(interval=facts_interval)
    app.on_startup.append(_start_profile_facts)
    app.on_shutdown.append(_stop_profile_facts)
    # The machine's CPU, memory and disk I/O for the rail header and the
    # System performance page, with a rotating sample log (claunch-zuk0b).
    from . import sysperf as sysperf_mod
    try:
        sysperf_interval = float(
            store.daemon_config().get("sysperf_interval_s", sysperf_mod.INTERVAL)
        )
    except (TypeError, ValueError):
        sysperf_interval = sysperf_mod.INTERVAL
    sysperf_mod.install(app, interval=sysperf_interval)
    # Killed sessions archived after auto_archive_killed_days, a batch per
    # tick (daemon/auto_archive.py, claunch-wz6a5).
    from . import auto_archive
    auto_archive.install(app, manager)
    # Every profile's subscription usage read once per period, a timer per
    # (profile, provider) key, each read a history sample
    # (daemon/usage_clock.py, claunch-f5w4x.3).
    from . import usage_clock
    usage_clock.install(app)
    # Writes sessions queued while this daemon was unreachable, applied once
    # each (daemon/spool_drain.py, claunch-19liw.2.1).
    from . import spool_drain
    spool_drain.install(app)
    # The routing shims: started and retired by this daemon only, and asked
    # for here by processes outside it (daemon/shims.py, claunch-19liw.2.3).
    from . import shims as shims_mod
    shims_mod.install(app, manager)
    # Thread files past their 30 days (daemon/uploads.py, claunch-5gpcf).
    uploads.install(app)
    # The Stats page reads transcripts in a child process, off this loop's
    # GIL (claunch-3r94d); started on first use.
    app["stats_worker"] = statsworker.StatsWorker()
    app.on_shutdown.append(_stop_stats_worker)
    # The Stats page's window overview reads the metering ledger instead
    # of every transcript (daemon/statsboard.py). One reader per daemon,
    # so each poll parses only the lines appended since the last one.
    app["stats_ledger"] = statsboard.Ledger()
    # Sessions on an OAuth route write no ledger line (Anthropic's
    # subscription, a Codex login). Their window figures come from their own
    # transcript, read through the same call the detail panel makes and kept
    # for a short while so a poll pays only for the append since the last one.
    app["stats_transcripts"] = statsboard.Transcripts()
    # The Chart page's series asks the same of those sessions at the ledger's
    # five-minute grid: bins folded from the requests each transcript gained
    # since the last poll (claunch-gbj4h).
    app["stats_transcript_bins"] = statsboard.TranscriptBins()
    # The measurement window: one per daemon, injected for tests. Its
    # session_exited rides the same exit funnel as the board's, for the same
    # reason: a holder that dies must release without a human noticing.
    window = window if window is not None else window_mod.WindowManager(manager)
    app["window"] = window
    # Test load running without a grant (2026-11-17): scanned off the loop
    # by the clock __main__ starts, charged against the window's budget.
    from . import window_unwindowed
    if getattr(window, "unwindowed", None) is None:
        window.unwindowed = window_unwindowed.UnwindowedClock(
            manager, covered=window.covered_pids)
    app["window_unwindowed"] = window.unwindowed
    manager.exit_hooks.append(window.session_exited)
    _install_window_borrow(app)
    from . import artifact_cleanup_api
    artifact_cleanup_api.install(app)
    # A restart never lets some endings reach the hook above: restore_all
    # retires what it does not relaunch before this board exists, so each
    # retired record's in_progress issues would keep claiming a dead session
    # is working. Sweep the board for them here, where board and loop exist.
    board.sessions_exited(manager.take_retired_for_sweep())

    r = app.router
    r.add_get("/api/health", h_health)
    # Open sockets as state (daemon/connections.py), for `claunch connections`
    # and for anyone diagnosing a terminal that will not come up.
    r.add_post("/api/batch", h_batch)
    r.add_get("/api/control/ws", h_control_ws)
    r.add_get("/api/connections", h_connections)
    r.add_get("/api/shared-reads", h_shared_reads)
    r.add_post("/api/connections/close", h_connections_close)
    # The measurement window (daemon/window.py): the machine's test-run
    # arbiter as readable state — who holds it, who waits — so the sweep
    # protocol stops standing on process scans and mesh chat.
    r.add_get("/api/window", h_window_status)
    r.add_post("/api/window/acquire", h_window_acquire)
    r.add_post("/api/window/release", h_window_release)
    r.add_post("/api/window/cancel", h_window_cancel)
    r.add_post("/api/window/prioritize", h_window_prioritize)
    r.add_post("/api/window/force", h_window_force)
    r.add_post("/api/window/report", h_window_report)
    r.add_get("/api/window/history", h_window_history)
    # Remote borrowing (daemon/window_borrow.py, claunch-ohsyx): a waiter's
    # client awaits a borrowed run here; this daemon's operator lists the
    # peers' queues, borrows one and follows the runs it borrowed.
    r.add_post("/api/window/await", h_window_await)
    r.add_get("/api/window/remote", h_window_remote)
    r.add_post("/api/window/borrow", h_window_borrow)
    r.add_get("/api/window/borrows", h_window_borrows)
    r.add_post("/api/window/borrows/{run_id}/stop", h_window_borrow_stop)
    r.add_get("/api/window/limits", h_window_limits)
    r.add_put("/api/window/limits", h_window_set_limits)
    r.add_post("/api/auth/session", h_auth_session)
    r.add_get("/api/daemon", h_daemon_info)
    r.add_post("/api/daemon/shutdown", h_daemon_shutdown)
    r.add_post("/api/daemon/restart", h_daemon_restart)
    r.add_get("/api/daemon/restart-check", h_daemon_restart_check)
    # The approval gate for agent-requested restarts (see
    # :mod:`restart_gate`): one request, its state, and the two settlements.
    r.add_get("/api/daemon/restart-request", h_restart_request_get)
    r.add_post("/api/daemon/restart-request", h_restart_request_submit)
    r.add_post("/api/daemon/restart-request/approve", h_restart_request_approve)
    r.add_post("/api/daemon/restart-request/reject", h_restart_request_reject)
    r.add_post("/api/daemon/restart-request/extend", h_restart_request_extend)
    r.add_get("/api/profiles", h_profiles)
    # The key pool a session's launch reads (claunch-wllke.1): the modal's
    # list. Masks only — see h_profile_keys.
    r.add_get("/api/profiles/{profile}/keys", h_profile_keys)
    # The pool's strategy, written from the create form (claunch-yx2bd), and
    # its manual key (claunch-i985h).
    r.add_post("/api/profiles/{profile}/keys/strategy", h_profile_key_strategy)
    # A fresh draw for a random pool, from the create form's roll button: the
    # draw is what its next launch takes (claunch-i985h).
    r.add_post("/api/profiles/{profile}/keys/roll", h_profile_key_roll)
    # Path-addressed config edits and the profile token, for a remote settings
    # page (mux-relay /sync) reaching this daemon through its relay tunnel
    # (claunch-gr62q, config_doc.py).
    r.add_get("/api/config/doc", h_config_doc_get)
    r.add_post("/api/config/doc", h_config_doc_post)
    r.add_get("/api/config/profiles/{profile}/token", h_config_profile_token_get)
    r.add_put("/api/config/profiles/{profile}/token", h_config_profile_token_put)
    r.add_post("/api/profiles/permission-mode", h_profiles_permission_mode)
    r.add_post("/api/profiles/pi-tui-mode", h_profiles_pi_tui_mode)
    r.add_post("/api/profiles/reasoning-effort", h_profiles_reasoning_effort)
    # Installing a provider from Settings (claude_launcher.provider_install):
    # the listing (installed providers, the preset files, profiles), one save
    # that validates before it writes, and one connection check that reports
    # without ever blocking the save.
    r.add_get("/api/providers", h_providers)
    r.add_post("/api/providers", h_providers_save)
    r.add_post("/api/providers/check", h_providers_check)
    r.add_get("/api/install", h_install_overview)
    r.add_get("/api/install/plan", h_install_plan)
    r.add_post("/api/install/apply", h_install_apply)
    r.add_get("/api/usage", h_usage)
    r.add_get("/api/usage/targets", h_usage_targets)
    r.add_get("/api/usage/history", h_usage_history)
    r.add_get("/api/usage/profile-series", h_usage_profile_series)
    # What the create form's Runs-as section shows for the selected profile
    # (claunch-yx2bd): its usage, its key pool with each key's own usage, and
    # the key the next launch would take.
    r.add_get("/api/usage/keys", h_usage_keys)
    r.add_get("/api/metering", h_metering)
    r.add_get("/api/metering/live", h_metering_live)
    r.add_get("/api/borrow-options", h_borrow_options)
    r.add_get("/api/roles", h_roles)
    r.add_get("/api/projects", h_projects)
    r.add_post("/api/projects", h_project_add)
    r.add_patch("/api/projects/{name}", h_project_update)
    r.add_delete("/api/projects/{name}", h_project_remove)
    r.add_get("/api/workspaces", h_workspaces)
    r.add_get("/api/workspaces/usage", h_workspace_usage)
    r.add_post("/api/workspaces/{name}/usage", h_workspace_usage_measure)
    r.add_get("/api/git", h_git)
    r.add_get("/api/commit", h_commit)
    r.add_get("/api/worktrees", h_worktrees)
    r.add_get("/api/worktrees/changes", h_worktree_changes)
    r.add_post("/api/worktrees/remove", h_worktrees_remove)
    r.add_post("/api/workspaces", h_workspace_add)
    r.add_delete("/api/workspaces/{name}", h_workspace_remove)
    r.add_get("/api/prompt-packs", h_prompt_packs)
    r.add_get("/api/prompt-packs/offer", h_prompt_packs_offer)
    r.add_get("/api/prompt-packs/text", h_prompt_packs_text)
    r.add_get("/api/daemon-prompt", h_daemon_prompt_get)
    r.add_put("/api/daemon-prompt", h_daemon_prompt_put)
    r.add_post("/api/prompt-packs/install", h_prompt_packs_install)
    r.add_post("/api/prompt-packs/install-all", h_prompt_packs_install_all)
    r.add_post("/api/prompt-packs/remove", h_prompt_packs_remove)
    r.add_put("/api/prompt-packs/role-packs", h_prompt_packs_role_packs)
    r.add_get("/api/briefing/llm", h_briefing_llm)
    r.add_put("/api/briefing/llm", h_briefing_llm_save)
    # The card's "Test connection": one minimal call through the same path a
    # briefing takes, with the form's current (possibly unsaved) values.
    r.add_post("/api/briefing/llm/test", h_briefing_llm_test)
    r.add_get("/api/briefing/faq", h_briefing_faq)
    r.add_post("/api/briefing/faq", h_briefing_faq_add)
    r.add_put("/api/briefing/faq/{faq_id}", h_briefing_faq_update)
    r.add_delete("/api/briefing/faq/{faq_id}", h_briefing_faq_remove)
    r.add_get("/api/prompt-presets", h_prompt_presets)
    r.add_post("/api/prompt-presets", h_prompt_presets_add)
    r.add_put("/api/prompt-presets/{preset_id}", h_prompt_presets_update)
    r.add_delete("/api/prompt-presets/{preset_id}", h_prompt_presets_remove)
    r.add_get("/api/prompter", h_prompter_get)
    r.add_put("/api/prompter", h_prompter_set)
    r.add_get("/api/window-enforcement", h_window_enforcement_get)
    r.add_put("/api/window-enforcement", h_window_enforcement_set)
    r.add_get("/api/wsl-reg-stub", h_wsl_reg_stub_get)
    r.add_put("/api/wsl-reg-stub", h_wsl_reg_stub_set)
    r.add_get("/api/pty-host-setting", h_pty_host_setting_get)
    r.add_put("/api/pty-host-setting", h_pty_host_setting_set)
    r.add_get("/api/test-output-dir", h_test_output_dir)
    r.add_get("/api/planner-token", h_planner_token)
    r.add_put("/api/planner-token", h_planner_token_save)
    r.add_delete("/api/planner-token", h_planner_token_clear)
    r.add_get("/api/loop-lag-setting", h_loop_lag_setting_get)
    r.add_put("/api/loop-lag-setting", h_loop_lag_setting_set)
    # How long a browser login lasts (daemon/web_login_lifetime_days,
    # claunch-vagw7). Read live; the login screen reads the same answer from
    # /api/health, which needs no credential.
    r.add_get("/api/login-lifetime", h_login_lifetime_get)
    r.add_put("/api/login-lifetime", h_login_lifetime_set)
    r.add_get("/api/sweep-batch-setting", h_sweep_batch_setting_get)
    r.add_put("/api/sweep-batch-setting", h_sweep_batch_setting_set)
    # How many key switches one session may spend per usage-limit fault
    # (daemon/key_switch.py). A machine default, read live by the pause clock.
    r.add_get("/api/key-switch-setting", h_key_switch_setting_get)
    r.add_put("/api/key-switch-setting", h_key_switch_setting_set)
    r.add_get("/api/model-tiers", h_model_tiers_get)
    r.add_put("/api/model-tiers", h_model_tiers_put)
    r.add_put("/api/model-tiers/yaml", h_model_tiers_yaml_put)
    # Per-slot routing of the sessions workflows spawn (claunch-cvife.1):
    # profile / own tier / inherited global tier, with a strategy.
    r.add_get("/api/routing-slots", h_routing_slots_get)
    r.add_put("/api/routing-slots", h_routing_slots_put)
    r.add_get("/api/provider-affinity", h_provider_affinity_get)
    r.add_put("/api/provider-affinity", h_provider_affinity_set)
    r.add_get("/api/prompter/prompts", h_prompter_prompts)
    r.add_get("/api/prompter/contexts", h_prompter_contexts)
    r.add_get("/api/status-checks", h_status_checks)
    r.add_post("/api/status-checks", h_status_checks_add)
    r.add_put("/api/status-checks/{check_id}", h_status_checks_update)
    r.add_delete("/api/status-checks/{check_id}", h_status_checks_remove)
    r.add_get("/api/harnesses", h_harnesses)
    r.add_put("/api/harnesses/{name}/models", h_harness_models_save)
    r.add_get("/api/cflow", h_cflow_runs)
    r.add_get("/api/cflow/run", h_cflow_run_detail)
    r.add_get("/api/cflow/workflows", h_cflow_workflows)
    r.add_get("/api/cflow/definitions", h_cflow_definitions)
    r.add_get("/api/cflow/definition", h_cflow_definition)
    r.add_post("/api/cflow/definition/validate", h_cflow_definition_validate)
    r.add_put("/api/cflow/definition", h_cflow_definition_save)
    r.add_post("/api/cflow/start", h_cflow_start)
    r.add_post("/api/cflow/request", h_cflow_request)
    r.add_post("/api/cflow/request/cancel", h_cflow_request_cancel)
    r.add_post("/api/cflow/skip", h_cflow_skip)
    r.add_post("/api/cflow/archive", h_cflow_archive)
    r.add_post("/api/cflow/approve", h_cflow_approve)
    r.add_post("/api/cflow/state", h_cflow_state_set)
    r.add_post("/api/cflow/select", h_cflow_select)
    r.add_post("/api/cflow/nudge", h_cflow_nudge)
    r.add_post("/api/cflow/goto", h_cflow_goto)
    r.add_post("/api/cflow/goto/resolve", h_cflow_goto_resolve)
    # A leader session's request to move a CHILD session's run (see
    # :mod:`goto_gate`): submit, watch, and the three settlements — the web
    # UI's approve/deny and the filing leader's withdraw.
    r.add_get("/api/cflow/goto-requests", h_goto_requests_list)
    r.add_post("/api/cflow/goto-requests", h_goto_request_submit)
    r.add_post("/api/cflow/goto-requests/{rid}/approve", h_goto_request_approve)
    r.add_post("/api/cflow/goto-requests/{rid}/deny", h_goto_request_deny)
    r.add_post("/api/cflow/goto-requests/{rid}/withdraw", h_goto_request_withdraw)
    # One resource, three verbs: GET/PUT are the machine defaults (the config
    # file, read live by the reminder clock, so a PUT applies by its next
    # tick); POST is one run's override, stored in that run's state.
    r.add_get("/api/cflow/reminder", h_cflow_reminder_defaults)
    r.add_put("/api/cflow/reminder", h_cflow_reminder_defaults_set)
    # The stall ping's machine settings — the reminder's complement: that
    # clock steers a session that is working, this one wakes one that stopped
    # at a step no gate is holding. Machine-wide only (no per-run override),
    # read live like the reminder's.
    r.add_get("/api/cflow/ping", h_cflow_ping_defaults)
    r.add_put("/api/cflow/ping", h_cflow_ping_defaults_set)
    # Per-model token prices for the dashboard's cost estimates (the rail
    # row under the context gauge and the detail panel). Keyed by the model
    # id the transcript records; read live like the reminder/ping defaults.
    r.add_get("/api/model-prices", h_model_prices)
    r.add_put("/api/model-prices", h_model_prices_set)
    r.add_get("/api/quickjob", h_quickjob_get)
    r.add_put("/api/quickjob", h_quickjob_set)
    r.add_post("/api/cflow/reminder", h_cflow_reminder_run_set)
    r.add_post("/api/cflow/reminder/skip", h_cflow_reminder_skip)
    # cflow v2 (docs/cflow-v2.md section 9): its run page, the person's side
    # of a run (a chooser: user choice, a loop at its max) and a read-only
    # definition view. Same token as the v1 approve/select endpoints.
    r.add_get("/api/cflow2/run", h_cflow2_run)
    r.add_get("/api/cflow2/layout", h_cflow2_layout)
    r.add_get("/api/cflow2/layouts", h_cflow2_layouts)
    r.add_get("/api/cflow2/node", h_cflow2_node)
    r.add_get("/api/cflow2/runs", h_cflow2_runs)
    r.add_get("/api/cflow2/rail", h_cflow2_rail)
    r.add_get("/api/gates", h_gates)
    r.add_get("/api/cflow2/definition", h_cflow2_definition)
    r.add_post("/api/cflow2/select", h_cflow2_select)
    # sub procedures (docs 2.12.1-2.12.3, claunch-8t5r0)
    r.add_get("/api/cflow2/procedures", h_cflow2_procedures)
    r.add_post("/api/cflow2/call", h_cflow2_call)
    # the session header's review button: a side run beside the main run
    # (claunch-72cmk.1)
    r.add_post("/api/cflow2/review-request", h_cflow2_review_request)
    r.add_get("/api/cflow2/packs", h_cflow2_packs)
    r.add_post("/api/cflow2/packs/install", h_cflow2_pack_install)
    r.add_post("/api/cflow2/packs/remove", h_cflow2_pack_remove)
    r.add_post("/api/cflow2/packs/roles", h_cflow2_pack_roles)
    r.add_post("/api/cflow2/extend", h_cflow2_extend)
    r.add_post("/api/cflow2/input", h_cflow2_input)
    r.add_post("/api/cflow2/approve", h_cflow2_approve)
    r.add_post("/api/cflow2/nudge", h_cflow2_nudge)
    r.add_post("/api/cflow2/abort", h_cflow2_abort)
    r.add_post("/api/cflow2/archive", h_cflow2_archive)
    r.add_post("/api/cflow2/report", h_cflow2_report)
    r.add_post("/api/cflow2/move", h_cflow2_move)
    # A live run's definition moved on: read the verdict, then apply it while
    # keeping the callstack (claunch-f1og0).
    r.add_get("/api/cflow2/definition-check", h_cflow2_definition_check)
    r.add_post("/api/cflow2/definition-update", h_cflow2_definition_update)
    r.add_post("/api/cflow2/step-out", h_cflow2_step_out)
    r.add_post("/api/cflow2/move/resolve", h_cflow2_move_resolve)
    r.add_get("/api/cflow2/asks", h_cflow2_asks)
    # The landing queue a request WOULD be filed on, asked before it is made
    # (claunch-od1mx.1). The same Router the push clock runs, so "somebody
    # can merge this" is answered by the code that decides it rather than by
    # a second reading.
    r.add_get("/api/cflow2/landing-target", h_cflow2_landing_target)
    # ... and the message channel to that receiver, opened by the daemon
    # because a worker may not wire itself (claunch-4ec0k).
    r.add_post("/api/cflow2/landing-target/connect", h_cflow2_landing_target_connect)
    r.add_post("/api/cflow2/collection", h_cflow2_collection)
    r.add_post("/api/cflow2/landing-ack", h_cflow2_landing_ack)
    r.add_post("/api/cflow2/inputs/check", h_cflow2_inputs_check)
    # Watching another session's cflow run (claunch-ijg51.1): read + subscribe.
    # The board itself is built by the daemon's main and held on the app.
    r.add_get("/api/cflow-watch/runs", h_cflow_watch_runs)
    r.add_get("/api/cflow-watch/subscriptions", h_cflow_watch_subscriptions)
    r.add_post("/api/cflow-watch/subscribe", h_cflow_watch_subscribe)
    r.add_post("/api/cflow-watch/unsubscribe", h_cflow_watch_unsubscribe)
    r.add_get("/api/mesh", h_mesh_list)
    r.add_post("/api/mesh", h_mesh_create)
    r.add_delete("/api/mesh/outgoing/{rid}", h_mesh_outgoing_cancel)
    r.add_get("/api/mesh/{mesh}", h_mesh_get)
    r.add_delete("/api/mesh/{mesh}", h_mesh_delete)
    r.add_post("/api/mesh/{mesh}/members", h_mesh_join)
    r.add_delete("/api/mesh/{mesh}/members/{handle}", h_mesh_leave)
    r.add_patch("/api/mesh/{mesh}/members/{handle}/subroles", h_mesh_member_subroles)
    r.add_patch("/api/mesh/{mesh}/members/{handle}/roles", h_mesh_member_roles)
    r.add_post("/api/mesh/{mesh}/messages", h_mesh_send)
    r.add_post("/api/mesh/{mesh}/urgent", h_mesh_urgent)
    r.add_get("/api/mesh/{mesh}/messages", h_mesh_history)
    r.add_get("/api/mesh/{mesh}/owed", h_mesh_owed)
    r.add_get("/api/mesh/{mesh}/flows", h_mesh_flows)
    r.add_post("/api/mesh/{mesh}/members/{handle}/nudge", h_mesh_nudge)
    # Dismissing is deleting from the ledger, so it is a DELETE against it:
    # the whole of a member's unanswered mail, or one message of it.
    r.add_delete("/api/mesh/{mesh}/members/{handle}/owed", h_mesh_owed_dismiss)
    r.add_delete(
        "/api/mesh/{mesh}/members/{handle}/owed/{id}", h_mesh_owed_dismiss
    )
    r.add_post("/api/mesh/{mesh}/invite", h_mesh_invite)
    r.add_get("/api/mesh/{mesh}/invites", h_mesh_invites_list)
    r.add_delete("/api/mesh/{mesh}/invites/{prefix}", h_mesh_invite_revoke)
    r.add_post("/api/mesh/{mesh}/requests/{rid}/approve", h_mesh_request_approve)
    r.add_post("/api/mesh/{mesh}/requests/{rid}/deny", h_mesh_request_deny)
    r.add_get("/api/mesh-join-requests", h_mesh_join_requests_all)
    r.add_delete("/api/mesh/{mesh}/guests/{machine}", h_mesh_guest_revoke)
    r.add_put("/api/mesh/{mesh}/peers", h_mesh_peers_reorder)
    r.add_patch("/api/mesh/{mesh}/links/{a}/{b}", h_mesh_link_set)
    r.add_patch("/api/mesh/{mesh}/members/{a}/links/{b}", h_mesh_member_link_set)
    r.add_get("/api/mesh/{mesh}/wire-requests", h_mesh_wire_requests)
    r.add_post("/api/mesh/{mesh}/wire-requests", h_mesh_wire_file)
    r.add_get("/api/mesh/{mesh}/connect-status", h_mesh_connect_status)
    r.add_post("/api/mesh/{mesh}/wire-requests/decline", h_mesh_wire_decline)
    r.add_post("/api/mesh/{mesh}/rewire", h_mesh_rewire)
    r.add_get("/api/mesh/{mesh}/policy", h_mesh_policy_get)
    r.add_put("/api/mesh/{mesh}/policy", h_mesh_policy_set)
    r.add_post("/api/mesh/{mesh}/policy/revert", h_mesh_policy_revert)
    r.add_get("/api/mesh/{mesh}/policy/history", h_mesh_policy_history)
    r.add_get("/api/mesh/{mesh}/roles", h_mesh_roles_get)
    r.add_put("/api/mesh/{mesh}/roles", h_mesh_roles_set)
    r.add_post("/api/mesh/{mesh}/invitations", h_mesh_invitation)
    # Daemon attach (docs/mesh-design.md "Daemon attach"): the daemon joins
    # a remote mesh with no member; the owner publishes or offers it.
    r.add_post("/api/mesh/{mesh}/attach", h_mesh_attach)
    r.add_delete("/api/mesh/{mesh}/attach", h_mesh_detach)
    r.add_put("/api/mesh/{mesh}/visibility", h_mesh_visibility)
    r.add_put("/api/mesh/{mesh}/project", h_mesh_project)
    r.add_post("/api/mesh/{mesh}/offers", h_mesh_offer)
    r.add_delete("/api/mesh/{mesh}/offers/{machine}", h_mesh_offer_cancel)
    # Peer operations: read another member's checkout, coordinate on keys
    # (docs/mesh-design.md "Peer operations"). The caller names itself by
    # session; the target by handle; the member graph is the ACL.
    r.add_post("/api/mesh/{mesh}/ops/file", h_mesh_ops_file)
    r.add_post("/api/mesh/{mesh}/ops/git", h_mesh_ops_git)
    r.add_get("/api/mesh/{mesh}/leases", h_mesh_leases_list)
    r.add_post("/api/mesh/{mesh}/leases", h_mesh_lease)
    r.add_get("/api/relays", h_relay_settings)
    r.add_post("/api/relays", h_relay_save)
    # The boards one relay may be handed (claunch-6hhbz.2). Its own route,
    # not a field of POST /api/relays: that one takes the whole row, and the
    # Settings screen's gate is a checkbox list that shows none of the row's
    # other fields — a full-row save from it would blank them.
    r.add_put("/api/relays/{relay}/allow-boards", h_relay_allow_boards)
    r.add_put("/api/relays/{relay}/allow-writes", h_relay_allow_writes)
    r.add_get("/api/relay/peers", h_relay_peers)
    r.add_get("/api/relay/peers/{machine}/sessions", h_relay_peer_sessions)
    # Repository sync across machines (reposync, claunch-dh73y): what a peer's
    # registered workspaces look like (remote address keys and branch tips,
    # read-only) and the approval gate a sync that pushes waits behind.
    r.add_get("/api/relay/peers/{machine}/repos", h_relay_peer_repos)
    r.add_get("/api/reposync/repos", h_reposync_repos)
    r.add_get("/api/reposync/requests", h_reposync_requests_list)
    r.add_get("/api/reposync/pause", h_reposync_pause)
    r.add_post("/api/reposync/requests", h_reposync_request_submit)
    r.add_get("/api/reposync/requests/{rid}", h_reposync_request_get)
    r.add_post("/api/reposync/requests/{rid}/approve", h_reposync_request_approve)
    r.add_post("/api/reposync/requests/{rid}/reject", h_reposync_request_reject)
    # Agents' requests to resume an exited session (claunch-yjhgx,
    # :mod:`resume_gate`): file, read, and the person's two answers from the
    # web UI's notification card; the asker may withdraw its own.
    r.add_get("/api/resume-requests", h_resume_requests_list)
    r.add_post("/api/resume-requests", h_resume_request_submit)
    r.add_get("/api/resume-requests/{rid}", h_resume_request_get)
    r.add_post("/api/resume-requests/{rid}/approve", h_resume_request_approve)
    r.add_post("/api/resume-requests/{rid}/reject", h_resume_request_reject)
    r.add_post("/api/resume-requests/{rid}/withdraw", h_resume_request_withdraw)
    # Agents' kills of other sessions (claunch-5aysr, :mod:`kill_gate`):
    # filed by the kill routes themselves, read and answered from the web
    # UI's notification card; the asker may withdraw its own.
    # Agents' sends to five or more sessions (claunch-gaz90, :mod:`broadcast_gate`).
    r.add_get("/api/broadcast-requests", h_broadcast_requests_list)
    r.add_post("/api/broadcast-requests/{rid}/approve", h_broadcast_request_approve)
    r.add_post("/api/broadcast-requests/{rid}/reject", h_broadcast_request_reject)
    r.add_get("/api/kill-requests", h_kill_requests_list)
    r.add_get("/api/kill-requests/{rid}", h_kill_request_get)
    r.add_post("/api/kill-requests/{rid}/approve", h_kill_request_approve)
    r.add_post("/api/kill-requests/{rid}/reject", h_kill_request_reject)
    r.add_post("/api/kill-requests/{rid}/withdraw", h_kill_request_withdraw)
    # A driver asking its person to act on its cflow run (claunch-g08xz,
    # :mod:`flow_nudge`): filed by the flow_nudge MCP tool, read by the web
    # UI's notification card; settles itself when the run stops waiting.
    r.add_post("/api/flow-nudges", h_flow_nudge_file)
    r.add_get("/api/flow-nudges", h_flow_nudges_list)
    r.add_post("/api/flow-nudges/{id}/resolve", h_flow_nudge_resolve)
    # Requests for a session (claunch-iw5i8.15, :mod:`spawn_gate`): filed by
    # the operator v2 agent routes, read and answered from the web UI's
    # notification card -- approve, reject, +5 min, manual (spawn) or a new
    # session instead (resume); the manual form links what it created.
    r.add_get("/api/spawn-requests", h_spawn_requests_list)
    r.add_get("/api/spawn-requests/{rid}", h_spawn_request_get)
    for verb in spawn_gate_verbs():
        r.add_post("/api/spawn-requests/{rid}/" + verb, h_spawn_request_settle)
    # The Workspaces page's Sync panel (claunch-tqm2e). Its pushes wait
    # behind the gate above like a session's do: the button files the card,
    # a person approves it, the panel's next call runs it.
    r.add_get("/api/reposync/workspaces/summary", h_reposync_ws_summary)
    r.add_get("/api/reposync/workspaces/{name}/status", h_reposync_ws_status)
    r.add_post("/api/reposync/workspaces/{name}/agent-preview", h_reposync_ws_agent_preview)
    r.add_post("/api/reposync/workspaces/{name}/sync", h_reposync_ws_sync)
    r.add_post("/api/reposync/workspaces/{name}/branch-push", h_reposync_ws_branch_push)
    r.add_post("/api/reposync/workspaces/{name}/branch-pull", h_reposync_ws_branch_pull)
    r.add_get("/api/relay/meshes", h_relay_meshes)
    # A relay daemon was renamed: rewrite every mesh reference to it here.
    r.add_post("/api/relay/peers/{machine}/rename", h_relay_peer_rename)
    # Peer federation endpoints. Deliberately outside /api/: the auth
    # middleware only guards /api/*, and these are called by *other daemons*
    # (via the relay's backend bridge) that hold mesh-scoped link tokens,
    # not this daemon's Bearer token. Each handler authenticates the caller
    # itself (invite consumption or the per-link token_in).
    r.add_post("/peer/mesh/join_request", h_peer_join_request)
    r.add_post("/peer/mesh/grant", h_peer_grant)
    r.add_post("/peer/mesh/invite", h_peer_mesh_invite)
    r.add_post("/peer/mesh/unlink", h_peer_unlink)
    # Same-relay convenience surface (one relay = one operator's machines):
    # lets a mesh owner's wizard enumerate a peer daemon's sessions before
    # pushing an invitation. Session names only — no capture, no control.
    r.add_post("/peer/sessions", h_peer_sessions)
    # Daemon attach: the public meshes this daemon owns (one hop — never a
    # mirror), an owner's offer pushed to us and the question we ask the
    # owner back before storing it (the relay does not say who sent it),
    # and a guest detaching itself (link-token authenticated).
    r.add_post("/peer/meshes", h_peer_meshes)
    r.add_post("/peer/mesh/offer", h_peer_mesh_offer)
    r.add_post("/peer/mesh/offer/check", h_peer_mesh_offer_check)
    r.add_post("/peer/mesh/detach", h_peer_detach)
    # A linked peer announces its new relay name (link-token authenticated).
    r.add_post("/peer/mesh/renamed", h_peer_renamed)
    r.add_post("/peer/mesh/join", h_peer_join)
    r.add_post("/peer/mesh/leave", h_peer_leave)
    r.add_post("/peer/mesh/link", h_peer_link)
    r.add_post("/peer/mesh/member-link", h_peer_member_link)
    r.add_post("/peer/mesh/roles", h_peer_roles)
    r.add_post("/peer/mesh/send", h_peer_send)
    r.add_post("/peer/mesh/sync", h_peer_sync)
    r.add_post("/peer/mesh/deliver", h_peer_deliver)
    r.add_post("/peer/ops/file", h_peer_ops_file)
    r.add_post("/peer/ops/git", h_peer_ops_git)
    r.add_post("/peer/ops/lease", h_peer_ops_lease)
    # The board relay (claunch-mfovj): a linked peer reads ONE of this
    # daemon's boards, named in the path by its board name. Link-token
    # authenticated like /peer/ops/*, NOT like /peer/sessions below -- the
    # relay holds bd serve's own bearer token, so this check is the only
    # gate in front of it. An unregistered board name is a 400.
    # The bare form (claunch-6hhbz.2 step 3) is the READ-ONLY PROBE: it
    # answers which boards this host will hand out, so an operator can ask
    # before pointing a board here. Registered BEFORE the {board} pattern,
    # which would otherwise read "probe" as a board name.
    r.add_post("/peer/beads", h_peer_beads_probe)
    r.add_post("/peer/beads/{board}", h_peer_beads)
    # Same trust as /peer/sessions (any backend on a relay this daemon is
    # registered with): workspace names, remote address KEYS (never URLs, so
    # no credentials) and branch tips. Read-only; nothing is fetched.
    r.add_post("/peer/repos", h_peer_repos)
    # The window's lender side (claunch-ohsyx), the same relay trust as
    # /peer/repos for the queue and a borrow; a beat, a result and a release
    # must carry the token the borrow returned.
    r.add_post("/peer/window/queue", h_peer_window_queue)
    r.add_post("/peer/window/borrow", h_peer_window_borrow)
    r.add_post("/peer/window/beat", h_peer_window_beat)
    r.add_post("/peer/window/result", h_peer_window_result)
    r.add_post("/peer/window/release", h_peer_window_release)
    # Remote-shadow sessions (daemon/shadow.py): a linked peer's operator
    # LOOKS at this daemon's members of the mesh that link belongs to -- a
    # card, an output-only terminal, the session line, the transcript.
    # Link-token authenticated and member-scoped; nothing else a local card
    # can do (kill, pause, note, raw keys, resize, paste-image) has a peer
    # route.
    r.add_post("/peer/shadow/cards", h_peer_shadow_cards)
    r.add_post("/peer/shadow/stream", h_peer_shadow_stream)
    r.add_post("/peer/shadow/line", h_peer_shadow_line)
    r.add_post("/peer/shadow/transcript", h_peer_shadow_transcript)
    # ...and this daemon's side of it: the other daemons' members, kept out
    # of /api/sessions (keyed by bare name) and addressed by machine too.
    r.add_get("/api/shadows", h_shadows_list)
    r.add_get("/api/shadows/{machine}/{session}/ws", h_shadow_ws)
    r.add_post("/api/shadows/{machine}/{session}/line", h_shadow_line)
    r.add_get("/api/shadows/{machine}/{session}/transcript", h_shadow_transcript)
    r.add_get("/api/sessions", h_sessions_list)
    # Recorded PRs across every session, for the PR page (#/pr). Read-only and
    # local: no gh call, so it answers without gh installed or logged in.
    r.add_get("/api/prs", h_prs)
    # The PR page's second tab: where each leader / merger stands in merging
    # (landing queue, preview merges, delayed sweep queue and its pause).
    # Read-only and local, like /api/prs (daemon/merge_status.py).
    r.add_get("/api/merge-status", h_merge_status)
    # One PR, read from the forge by the daemon (daemon/pr_actions.py). The
    # page never calls gh and never leaves the daemon's origin: a browser
    # behind a relay tunnel cannot reach github.ncsoft.com at all.
    r.add_get("/api/prs/{host}/{owner}/{name}/{number}", h_pr_detail)
    # The merge is the user's, from the dashboard: a cookie request and only
    # that (see h_pr_merge), never an MCP tool and never a bearer token. The
    # documented residue -- a token traded for a cookie -- is in that
    # handler's docstring and docs/pr-tab.md section 4.
    r.add_post("/api/prs/{host}/{owner}/{name}/{number}/merge", h_pr_merge)
    r.add_post("/api/prs/{host}/{owner}/{name}/{number}/rebase-request",
               h_pr_rebase_request)
    r.add_get("/api/transcripts", h_transcripts_list)
    r.add_post("/api/sessions", h_sessions_create)
    r.add_delete("/api/sessions", h_sessions_clear)
    # The bulk verbs, one segment deep so they cannot be read as a session
    # name: nothing else routes POST /api/sessions/<something>, and the two
    # routes that do take {name} there are a GET and a DELETE.
    r.add_post("/api/sessions/kill", h_sessions_kill_all)
    r.add_post("/api/sessions/pause", h_sessions_pause_all)
    r.add_post("/api/sessions/resume", h_sessions_resume_all)
    r.add_post("/api/sessions/respawn", h_sessions_respawn_all)
    r.add_post("/api/sessions/hold-pinned", h_sessions_hold_pinned)
    r.add_post("/api/sessions/archive", h_sessions_archive_all)
    # What a create would be told before it is asked for (claunch-lrdva): the
    # same request body, checked and answered, with nothing created. One
    # segment deep, so it cannot be read as a session named "check" — the same
    # reason the bulk verbs above sit here.
    r.add_post("/api/sessions/check", h_sessions_check)
    r.add_get("/api/sessions/{name}", h_session_get)
    r.add_get("/api/sessions/{name}/meta", h_session_meta)
    r.add_get("/api/sessions/{name}/stats", h_session_stats)
    # How much the session's scratch directory holds, walked off the loop and
    # cached per session (daemon/storage.py). `?refresh=1` measures again now.
    r.add_get("/api/sessions/{name}/storage", h_session_storage)
    r.add_get("/api/sessions/{name}/token-series", h_session_token_series)
    r.add_get("/api/stats/compare", h_stats_compare)
    r.add_get("/api/stats/overview", h_stats_overview)
    r.add_get("/api/stats/llm-usage", h_stats_llm_usage)
    r.add_get("/api/stats/delivery", h_stats_delivery)
    r.add_get("/api/stats/series", h_stats_series)
    r.add_get("/api/sessions/{name}/input-journal", h_session_input_journal)
    r.add_delete("/api/sessions/{name}/input-journal/{request_id}",
                 h_session_input_cancel)
    r.add_get("/api/sessions/{name}/status-checks", h_session_status_checks)
    r.add_post("/api/sessions/{name}/status-checks/reports", h_session_status_checks_report)
    r.add_post("/api/sessions/{name}/status-checks/refresh", h_session_status_checks_refresh)
    r.add_get("/api/sessions/{name}/briefing", h_session_briefing)
    r.add_get("/api/sessions/{name}/queued", h_session_queued)
    r.add_get("/api/sessions/{name}/window", h_session_window)
    r.add_get("/api/sessions/{name}/timers", h_session_timers)
    # Creating the one kind the API owns: a report timer the agent set for
    # itself (daemon/agent_timers.py). The GET above reads every source.
    r.add_post("/api/sessions/{name}/timers", h_session_timer_add)
    # A session waiting for the daemon to restart (daemon/restart_wait.py):
    # the await_daemon_restart MCP tool registers before it waits and clears
    # when its wait ends without a restart.
    r.add_post("/api/sessions/{name}/restart-wait", h_session_restart_wait_add)
    r.add_delete("/api/sessions/{name}/restart-wait", h_session_restart_wait_clear)
    r.add_get("/api/sessions/{name}/procs", h_session_procs)
    # This session's delayed-sweep jobs and the way to stop one
    # (claunch-h1gi4): the merges it enqueued, and the runner the daemon
    # started for them. Read by the terminal header's sweep line.
    r.add_get("/api/sessions/{name}/sweeps", h_session_sweeps)
    r.add_post("/api/sessions/{name}/sweeps/{job}/stop", h_session_sweep_stop)
    r.add_get("/api/sessions/{name}/rail-commits", h_session_rail_commits)
    r.add_post("/api/sessions/{name}/procs/{pid}/kill", h_session_proc_kill)
    r.add_post("/api/sessions/{name}/queued/flush", h_session_queued_flush)
    r.add_delete("/api/sessions/{name}/queued/{id}", h_session_queued_discard)
    r.add_post("/api/sessions/{name}/queued/hold", h_session_hold)
    r.add_post("/api/sessions/{name}/mcp-ready", h_session_mcp_ready)
    r.add_get("/api/sessions/{name}/reminder", h_session_reminder)
    r.add_get("/api/score-goal/defaults", h_score_goal_defaults)
    r.add_put("/api/score-goal/defaults", h_score_goal_defaults_set)
    r.add_get("/api/role-workflows", h_role_workflows)
    r.add_put("/api/role-workflows", h_role_workflows_set)
    r.add_get("/api/sessions/{name}/score-goal", h_session_score_goal)
    r.add_post("/api/sessions/{name}/reminder", h_session_reminder_set)
    r.add_post("/api/sessions/{name}/reminder/skip", h_session_reminder_skip)
    r.add_post("/api/sessions/{name}/reminder/note", h_session_reminder_note)
    r.add_get("/api/sessions/{name}/children", h_session_children)
    r.add_post("/api/sessions/{name}/children", h_session_spawn)
    r.add_post("/api/sessions/{name}/children/{child}/kill", h_session_child_kill)
    r.add_post("/api/sessions/{name}/parent", h_session_reparent)
    r.add_post("/api/sessions/{name}/detach", h_session_detach)
    r.add_post("/api/sessions/{name}/kill", h_session_kill)
    # A copy of this session's conversation to work in, and the way back
    # (daemon/handoff.py). The merge and the general handoff share a route:
    # what differs is who the target may be, not what happens after.
    r.add_post("/api/sessions/{name}/quick-fork", h_session_quick_fork)
    r.add_post("/api/sessions/{name}/handoff", h_session_handoff)
    r.add_delete("/api/sessions/{name}/handoff", h_session_handoff_cancel)
    r.add_post("/api/sessions/{name}/self-merge", h_session_self_merge)
    r.add_post("/api/sessions/{name}/pause", h_session_pause)
    r.add_post("/api/sessions/{name}/hold", h_session_idle_hold)
    r.add_post("/api/sessions/{name}/wake", h_session_wake)
    r.add_post("/api/sessions/{name}/archive", h_session_archive)
    r.add_delete("/api/sessions/{name}", h_session_delete)
    r.add_post("/api/sessions/{name}/keep-alive", h_session_keep_alive)
    r.add_post("/api/sessions/{name}/provider-warning", h_session_provider_warning)
    r.add_post("/api/sessions/{name}/note", h_session_note)
    r.add_post("/api/sessions/{name}/cflow-declined", h_session_cflow_declined)
    r.add_delete("/api/sessions/{name}/cflow-declined", h_session_cflow_declined)
    r.add_get("/api/sessions/{name}/progress", h_session_progress)
    r.add_post("/api/sessions/{name}/progress", h_session_progress_set)
    r.add_delete("/api/sessions/{name}/progress", h_session_progress_clear)
    r.add_post("/api/sessions/{name}/model", h_session_model)
    r.add_post("/api/sessions/{name}/respawn", h_session_respawn)
    r.add_post("/api/sessions/{name}/migrate", h_session_migrate)
    r.add_post("/api/sessions/{name}/reborrow", h_session_reborrow)
    # Pin this session to one key of its profile's pool and restart it
    # (claunch-wllke.1). `.../keys` above is keystrokes into the pty; this
    # one is a launcher key.
    r.add_post("/api/sessions/{name}/key", h_session_key)
    # Whether the daemon may switch this session onto another pool key when
    # its harness paints a usage limit (claunch-d2t79). A definition edit,
    # not a restart: the answer is about the next fault, not this process.
    r.add_post("/api/sessions/{name}/auto-key-switch", h_session_auto_key_switch)
    r.add_post(
        "/api/sessions/{name}/skip-permissions", h_session_skip_permissions
    )
    r.add_post("/api/sessions/{name}/auto-compact", h_session_auto_compact)
    r.add_get("/api/compaction", h_compaction)
    r.add_post("/api/sessions/{name}/runtime-mode", h_session_runtime_mode)
    r.add_post("/api/sessions/{name}/keys", h_session_keys)
    r.add_post("/api/sessions/{name}/paste-image", h_session_paste_image)
    r.add_get("/api/sessions/{name}/pastes/{file}", h_session_paste_file)
    # Files of any kind (claunch-5gpcf): staged for a create form or a
    # thread post, or stored straight into a running session's uploads.
    r.add_post("/api/uploads", h_upload)
    r.add_post("/api/sessions/{name}/uploads", h_session_upload)
    r.add_post("/api/opening-images", h_opening_image_upload)
    # A thread message stages its images the same way (claunch-shl2r).
    r.add_post("/api/threads/images", h_opening_image_upload)
    r.add_post("/api/sessions/{name}/deliver", h_session_deliver)
    # The PR wizard (prflow.py): what the session's directory would push,
    # and the push itself. GET is the preview the form opens on, POST does
    # it. Neither touches the session's checkout.
    r.add_get("/api/sessions/{name}/pr/preview", h_session_pr_preview)
    r.add_post("/api/sessions/{name}/pr", h_session_pr)
    r.add_post("/api/sessions/{name}/notice", h_session_notice)
    # The session line's sync mode and its shared text (daemon/line_sync.py).
    # Keystrokes ride the terminal socket; this is the door for the mode
    # switch, for a page reading the state as it attaches, and for a writer
    # with no socket open.
    r.add_get("/api/sessions/{name}/line-sync", h_session_line_sync)
    r.add_post("/api/sessions/{name}/line-sync", h_session_line_sync)
    # One composition, two verbs: GET hands the text to whoever will read it
    # into context (the SessionStart hook, the MCP tool, the CLI); POST types
    # it into the terminal — the operator's push for a session that does not
    # know it needs one.
    r.add_get("/api/sessions/{name}/rebrief", h_session_rebrief)
    r.add_get("/api/sessions/{name}/retrospective", h_session_retrospective)
    r.add_post("/api/sessions/{name}/retrospective", h_session_retrospective)
    r.add_post("/api/sessions/{name}/rebrief", h_session_rebrief)
    r.add_get("/api/sessions/{name}/packs", h_session_packs)
    r.add_post("/api/sessions/{name}/packs", h_session_packs)
    r.add_delete("/api/sessions/{name}/packs", h_session_packs)
    r.add_get("/api/sessions/{name}/opening", h_session_opening)
    r.add_post("/api/sessions/{name}/opening", h_session_opening)
    r.add_get("/api/sessions/{name}/contexts", h_session_contexts)
    r.add_get("/api/sessions/{name}/contexts/{n}", h_session_context)
    # The images and files the opening carried, for the Opening task section.
    r.add_get("/api/sessions/{name}/opening/attachments", h_session_opening_attachments)
    r.add_get("/api/sessions/{name}/opening/images/{image}", h_session_opening_image)
    r.add_get("/api/sessions/{name}/opening/files/{fid}/{fname}", h_session_opening_file)
    # The harness telling the daemon which conversation the session is on
    # now — claude's SessionStart hook after /clear mints a new session id
    # (see SessionManager.repin_conversation).
    r.add_post("/api/sessions/{name}/conversation", h_session_conversation)
    r.add_get("/api/sessions/{name}/loops", h_session_loops)
    r.add_post("/api/sessions/{name}/loops", h_session_loop_add)
    r.add_post("/api/sessions/{name}/loops/{loop}/close", h_session_loop_close)
    r.add_get("/api/sessions/{name}/capture", h_session_capture)
    r.add_get("/api/sessions/{name}/transcript", h_session_transcript)
    r.add_get("/api/sessions/{name}/transcript/info", h_session_transcript_info)
    r.add_get("/api/sessions/{name}/transcript/search", h_session_transcript_search)
    r.add_get("/api/sessions/{name}/chat", h_session_chat)
    r.add_get("/api/sessions/{name}/wait", h_session_wait)
    r.add_post("/api/sessions/{name}/resize", h_session_resize)
    r.add_get("/api/sessions/{name}/ws", ws_mod.terminal_ws)
    # The CLI tab's raw shell — one socket per viewer, one child under it.
    r.add_get("/api/cli/ws", ws_mod.cli_ws)
    # A session's own shell, under the session (its `cli` split pane). The
    # address is the session, which is what keeps one session's shell out of
    # another's reach (daemon/session_shells.py).
    r.add_get("/api/sessions/{name}/shell/ws", ws_mod.session_shell_ws)
    # The board: every repository board the fleet touches, one issue in
    # full, and a session's own slice of it (GET), with the one write the
    # dashboard offers — an issue for a session that has none (POST).
    r.add_get("/api/beads", h_beads_fleet)
    # File an issue on a board without a session and without a shell: the
    # Beads page's own form. Registered before the "{id}" routes for the
    # same reason the literal GETs below are.
    r.add_post("/api/beads", h_beads_create)
    # The boards a create may be filed on, and the workspaces it may record.
    r.add_get("/api/beads/boards", h_beads_boards)
    # Which database each board is, and the one place that is decided: the
    # Settings page's Beads boards card. Registered before "/api/beads/{id}"
    # for the same reason the literal GETs below it are.
    r.add_get("/api/beads/settings", h_beads_settings)
    r.add_put("/api/beads/settings/{board}", h_beads_settings_set)
    r.add_post("/api/beads/settings/{board}/init", h_beads_settings_init)
    # The Settings ▸ Beads tab's one read model (claunch-6hhbz.2 step A): a
    # board per row with its transport, host, the bd serve settings this
    # daemon runs under, and the relay gates. Assembled so the tab draws from
    # ONE answer instead of joining /api/beads/settings and /api/relays in
    # JavaScript — a join in the view is how two screens come to disagree.
    r.add_get("/api/beads/connection", h_beads_connection)
    # "Check connection": a read-only probe of one machine, asked from the
    # tab. The daemon holds the link; the browser does not.
    r.add_post("/api/beads/connection/probe", h_beads_connection_probe)
    # Turn one board's own ``bd serve`` on or off (claunch-wjty1). The child
    # process is the daemon's, so the switch is a route rather than an
    # environment variable: Settings writes ``beads.bd_serve.<board>`` and the
    # daemon starts or stops that board's serve in the same call.
    r.add_put("/api/beads/serve/{board}", h_beads_serve_set)
    # Before the {id} route, which would otherwise swallow it: aiohttp matches
    # in registration order and "candidates" is a perfectly good issue id as
    # far as that pattern is concerned.
    r.add_get("/api/beads/candidates", h_beads_candidates)
    # Before "/api/beads/{id}": a literal segment registered after the
    # pattern would be read as an issue called "queues".
    r.add_get("/api/beads/queues", h_beads_queues)
    r.add_get("/api/beads/stream", h_beads_stream)
    # Before "/api/beads/{id}": the substring fallback behind the board
    # page's search box when the rag is not configured.
    r.add_get("/api/beads/text-search", h_beads_text_search)
    r.add_get("/api/beads/{id}", h_beads_issue)
    r.add_post("/api/beads/{id}/assign", h_beads_assign)
    r.add_post("/api/beads/{id}/workspace", h_beads_workspace)
    # Semantic search (daemon/rag.py): the board or the fleet ranked for a
    # query, an issue's nearest neighbours, and the index's own state.
    r.add_get("/api/beads/{id}/related", h_beads_related)
    r.add_get("/api/search", h_search)
    r.add_get("/api/search/stream", h_search_stream)
    r.add_get("/api/rag/status", h_rag_status)
    r.add_post("/api/rag/reindex", h_rag_reindex)
    r.add_post("/api/rag/cancel", h_rag_cancel)
    r.add_post("/api/rag/compact", h_rag_compact)
    # The GitHub CLI as the daemon sees it (ghcli.py): installed, signed in
    # to each host the registered repositories push to, and what to run when
    # not -- the Settings card behind improv-worker-remote's remote-setup.
    r.add_get("/api/tools/gh", h_gh_status)
    r.add_get("/api/sessions/{name}/beads", h_session_beads)
    # The issues this session and its descendant sessions hold, plus their
    # parent-child neighbours, as one forest — the session's beads tree pane
    # (claunch-e8nos). Read-only: the pane draws it, the board page writes.
    r.add_get("/api/sessions/{name}/beads/tree", h_session_beads_tree)
    r.add_post("/api/sessions/{name}/beads", h_session_beads_create)
    # A session's round reports: the index, and the page itself. The index is
    # already inside the beads view above (one panel, one fetch); this route
    # exists for a caller that wants only the files, and the second one is
    # what a link in that panel actually opens.
    r.add_get("/api/sessions/{name}/reports", h_session_reports)
    r.add_get("/api/sessions/{name}/reports/{file}", h_session_report_file)
    # And every report on this machine at once — the Reports page, which is
    # the only reading of these that does not start from a session or an
    # issue the reader already has in hand.
    r.add_get("/api/reports", h_reports_index)
    # The decision timeline (claunch-al7b9.3): its page at /timeline/, its
    # reads and allow-listed writes under /api/timeline/*. Its collectors
    # read this daemon over loopback and run only while the page is open.
    from ..timeline import service as timeline_service
    timeline_service.install(app, token)
    r.add_get("/", h_index)
    if _STATIC_DIR.is_dir():
        r.add_static("/static", _STATIC_DIR)
    _time_shutdown_hooks(app)
    return app


#: A shutdown hook at least this long (seconds) is named in the log.
#:
#: ``__main__`` times the teardown steps, but every one of these hooks runs
#: *inside* the single ``http runner`` step, so a slow one was invisible:
#: the 2026-10-21 keep restarts showed "http runner 6.1s" with nothing
#: saying which hook held it (claunch-9akgh).
SLOW_SHUTDOWN_HOOK = 1.0


def _time_shutdown_hooks(app: web.Application) -> None:
    """Name any shutdown hook that holds the teardown for a second or more.

    aiohttp calls each hook with the app; these wrappers keep that call
    shape and pass the exception through untouched, so a failing hook still
    fails the cleanup the way it did.
    """
    hooks = list(app.on_shutdown)

    def timed(hook):
        async def wrapper(application) -> None:
            began = time.monotonic()
            try:
                await hook(application)
            finally:
                took = time.monotonic() - began
                if took >= SLOW_SHUTDOWN_HOOK:
                    log.info(
                        "shutdown hook %r took %.1fs",
                        getattr(hook, "__name__", hook), took,
                    )

        wrapper.__name__ = getattr(hook, "__name__", "shutdown_hook")
        return wrapper

    app.on_shutdown[:] = [timed(hook) for hook in hooks]


#: How long one socket gets to answer a close before teardown abandons it.
#:
#: The closing handshake is a courtesy: the peer is being told why its pipe
#: went away, and a peer that cannot hear it (a browser tab that was killed,
#: a relay connection whose far end is gone) is not a reason to hold the
#: restart. aiohttp's own default for this handshake is 10s **per socket**,
#: and the closes used to run one after another -- a handful of such peers
#: made `runner.cleanup()` the slowest step of a keep restart (measured
#: 6.1s and 8.5s of a 19.6s restart on 2026-10-21, claunch-9akgh).
WS_CLOSE_TIMEOUT = 1.0


async def close_websockets(app: web.Application) -> None:
    """Close every open socket, concurrently and within a bound.

    Concurrent and bounded on purpose: the shutdown must not cost one
    unresponsive peer per open terminal, and it must not cost its full close
    timeout each either (``WS_CLOSE_TIMEOUT``). The sockets are dropped by
    the transport whatever happens here -- this only decides how long the
    rest of the teardown waits for the polite half of it.
    """
    from aiohttp import WSCloseCode

    sockets = list(set(app["websockets"]))
    if not sockets:
        return
    began = time.monotonic()

    async def close(ws) -> None:
        try:
            await asyncio.wait_for(
                ws.close(code=WSCloseCode.GOING_AWAY, message=b"daemon shutdown"),
                WS_CLOSE_TIMEOUT,
            )
        except Exception:  # noqa: BLE001 -- a close never fails a shutdown
            pass

    await asyncio.gather(*(close(ws) for ws in sockets))
    took = time.monotonic() - began
    if took >= 1.0:
        # Named where the person reading a slow teardown finds it: the
        # `http runner` step covers this and every other app hook.
        log.info("closed %d websocket(s) in %.1fs", len(sockets), took)


async def _close_cflow_nudges(app: web.Application) -> None:
    """Cancel start nudges that are still waiting for terminal readiness."""
    tasks = set(app["cflow_nudge_tasks"])
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _start_rag(app: web.Application) -> None:
    """Start the search index's board watcher (its first tick is the boot
    catch-up: every known board and the fleet are queued)."""
    app["rag"].start()


async def _stop_rag(app: web.Application) -> None:
    """Cancel the watcher, the consumer and any sync in flight, and take the
    module-level briefing hook back."""
    service = app["rag"]
    with contextlib.suppress(ValueError):
        briefing.persist_hooks.remove(service.on_sessions_changed)
    await service.shutdown()


async def _stop_stats_worker(app: web.Application) -> None:
    await app["stats_worker"].close()


async def _start_loop_lag(app: web.Application) -> None:
    app["loop_lag"].start()


async def _stop_loop_lag(app: web.Application) -> None:
    await app["loop_lag"].stop()


async def _start_profile_facts(app: web.Application) -> None:
    app["profile_facts"].start()


async def _stop_profile_facts(app: web.Application) -> None:
    app["profile_facts"].stop()


async def _close_cli_shell(app: web.Application) -> None:
    """Kill the CLI tab's shell child. A raw shell restores nothing across a
    daemon restart — the daemon dies, the shell dies with it, and the tab's
    first viewer after the restart starts a fresh one."""
    try:
        await app["shell"].shutdown()
    except Exception:  # noqa: BLE001 — never let shutdown fail on this
        pass


async def notify_shutdown(app: web.Application) -> None:
    """Tell every terminal viewer the daemon itself is going down.

    Must be sent before the sessions are terminated: once ``shutdown_all``
    kills a child, viewers receive the same ``exit`` frame a program dying on
    its own would produce, and an attached CLI would give the wrong advice
    (respawn) for what is really a daemon stop/restart (reattach).
    """
    # ``restart`` separates "a successor is coming" from "this daemon is
    # being stopped": the page shows one as an outage that resolves itself
    # and the other as an outage that will not (claunch-9akgh). The
    # shutdown event is already set here, so the flag it was set for --
    # ``restart_requested`` -- is what is left to read.
    frame = json.dumps({"type": "shutdown", "restart": bool(app["restart_requested"])})
    for ws in set(app["websockets"]):
        try:
            await ws.send_str(frame)
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# handlers
# --------------------------------------------------------------------------- #
async def h_health(request: web.Request) -> web.Response:
    # Open, and deliberately the only place a client can learn *both* that the
    # daemon is answering and which daemon it is without holding a credential:
    # a browser whose cookie died in the restart still needs to be able to tell
    # "not back yet" from "back, and I must log in again". started_at rides
    # along so the restart notice can say when the new daemon came up.
    #
    # 503 once a stop/restart has been requested. The listener stays up until
    # the very end of teardown (sessions drain first, so attached viewers
    # see the notice), and a 200 in that window is a lie the restart flow
    # acts on: with daemon.json still on disk (its unlink lost a race, see
    # runtime_state.remove_daemon_json) the CLI's ``connect()`` judged the
    # dying daemon SERVING, ``restart()`` returned it as the successor and
    # spawned nothing -- 2026-09-11 22:18, no daemon for 45 minutes.
    stopping = request.app["shutdown_event"].is_set()
    return json_response(
        {
            "status": "stopping" if stopping else "ok",
            "version": __version__,
            "boot_id": request.app["boot_id"],
            "started_at": request.app["started_wall"],
            "assets": request.app.get("assets", ""),
            # A successor answers here the moment its port is bound, while
            # it is still restoring sessions (claunch-9akgh). "This daemon
            # is serving" and "this daemon is done booting" are different
            # sentences, and a client that needs the second reads this.
            "boot": boot_status(request.app),
            # How long a login minted now would last (claunch-vagw7). It is
            # here rather than behind auth because the login screen is what
            # shows it, and a browser that has not logged in yet holds no
            # credential to read anything else with.
            "login": login_policy(),
        },
        status=503 if stopping else 200,
    )


async def h_auth_session(request: web.Request) -> web.Response:
    body = await _json_body(request)
    supplied = str(body.get("token") or "")
    if not _token_eq(supplied, request.app["token"]):
        return json_error(401, "bad token")
    session_id = secrets.token_urlsafe(32)
    request.app["cookie_sessions"].add(session_id)
    # How long this login lasts is daemon.web_login_lifetime_days, read LIVE
    # so the Settings page applies from the next login. 0 (the default) keeps
    # the browser-session cookie this route always sent -- no Max-Age -- and
    # the same answer rides on /api/health for the login screen to show
    # before anyone has logged in (claunch-vagw7).
    policy = login_policy()
    resp = json_response({"ok": True, "login": policy})
    resp.set_cookie(
        request.app["cookie_name"], session_id,
        httponly=True, samesite="Strict", path="/",
        **({"max_age": policy["max_age"]} if policy["max_age"] else {}),
    )
    return resp


#: How many reads one batch may carry. The dashboard's own tick asks for
#: nine; the cap is above that with room for a view's extra reads, and low
#: enough that one request cannot be made to walk the whole API.
BATCH_MAX = 24


async def h_batch(request: web.Request) -> web.Response:
    """Answer several reads on one connection.

    A browser holds a small number of connections to one server -- Firefox's
    default is six -- and every one of them is spent for as long as a request
    is in flight. The dashboard polls nine paths at once every few seconds,
    which took all six, and a WebSocket needs a connection of its own: the
    handshake was queued behind the polls and never sent, so the terminal
    never came up and the daemon never saw a request to refuse
    (claunch-restart-disconnect-banner-12p2; measured as `firefox 6` in
    /api/connections while one socket was open).

    The paths come from the caller, one list per request, so a client keeps
    whatever cadence each read deserves: it asks for the ones that are due
    and leaves out the rest. Nothing here decides how often anything is
    read.

    Only this daemon's own GET routes are reachable, each answer is put
    under the path that asked for it, and a read that fails is reported in
    ``errors`` rather than failing the others -- a batch is a convenience of
    transport, so one bad path must not cost a reader the other eight.
    """
    # Taken before the body is read: aiohttp refuses to clone a request whose
    # content has been consumed, and every read below is a clone of this one
    # (same app, same credential, same peer).
    template = request.clone(method="GET")
    body = await _json_body(request)
    paths = body.get("paths")
    if not isinstance(paths, list) or not paths:
        return json_error(400, "paths must be a non-empty list")
    if len(paths) > BATCH_MAX:
        return json_error(400, f"at most {BATCH_MAX} paths per batch")
    answers: dict = {}
    errors: dict = {}
    statuses: dict = {}
    for raw in paths:
        if not isinstance(raw, str) or not raw.startswith("/api/"):
            errors[str(raw)] = "only this daemon's /api/ paths"
            continue
        if raw.split("?", 1)[0] == "/api/batch":
            errors[raw] = "a batch cannot carry a batch"
            continue
        try:
            answers[raw] = await _batch_one(template, raw)
        except _ReadRefused as exc:
            errors[raw] = exc.message
            statuses[raw] = exc.status
        except web.HTTPException as exc:
            errors[raw] = f"{exc.status} {exc.reason}"
            statuses[raw] = exc.status
        except Exception as exc:  # noqa: BLE001 -- one bad read, eight good
            log.debug("batch read %s failed", raw, exc_info=True)
            errors[raw] = repr(exc)
    return json_text_response(
        _with_answers({"errors": errors, "statuses": statuses}, answers))


class _ReadRefused(Exception):
    """A carried read whose route answered with an error status.

    Carries the route's own status and ``error`` text so the page can treat a
    batched read exactly like a direct one: a 400 or 404 means something
    different from a 502 to the briefing card, and the route's message is
    what the person needs to see. Raising a bare ``web.HTTPException`` here
    lost both -- its ``status`` is -1, so a failed briefing read as
    "-1 502" (claunch-authx).
    """

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _refusal_message(response) -> str:
    """The ``error`` field of a :func:`json_error` body, else the status."""
    status = getattr(response, "status", 0)
    payload = getattr(response, "body", None)
    try:
        body = json.loads(bytes(payload).decode("utf-8")) if payload else None
    except (TypeError, ValueError):
        body = None
    if isinstance(body, dict) and isinstance(body.get("error"), str) and body["error"]:
        return body["error"]
    return f"HTTP {status}"


async def _batch_one(template: web.Request, path: str, args: Optional[dict] = None):
    """Run one of this app's own GET routes and hand back its JSON.

    The route is resolved through the same router that serves it normally,
    so a batched read and a direct one are the same code answering: there is
    no second copy of any payload to drift.

    A JSON body comes back as the route wrote it, as :class:`JSONText`, and
    the reply splices it in rather than parsing and re-encoding it
    (claunch-xrrn0). That trusts the route's ``application/json`` to be
    JSON, which holds for :func:`json_response` and aiohttp's own, the two
    ways a route here writes one. Any other body is parsed, as before.

    ``args`` is what a control read sent for this path beside it
    (``read_args``, see :func:`h_control_ws`); a route reads it with
    ``request.get("read_args")``. A direct GET never has it, so a route must
    answer in full without it.
    """
    sub = template.clone(rel_url=path)
    if isinstance(args, dict):
        sub["read_args"] = args
    match = await template.app.router.resolve(sub)
    handler = getattr(match, "handler", None)
    if handler is None or getattr(match, "http_exception", None) is not None:
        raise web.HTTPNotFound(reason=f"no route for {path}")
    # What aiohttp's own request handler does before calling a route: hand
    # the match to the request (it is where path parameters live) and name
    # the app the route belongs to (``request.app`` reads it from there).
    sub._match_info = match  # noqa: SLF001
    match.add_app(template.app)
    response = await handler(sub)
    status = getattr(response, "status", 200)
    if status >= 400:
        raise _ReadRefused(status, _refusal_message(response))
    payload = getattr(response, "body", None)
    if payload is None:
        return None
    text = bytes(payload).decode("utf-8")
    if getattr(response, "content_type", None) == "application/json":
        return JSONText(text)
    return json.loads(text)


#: How long a control socket waits between heartbeats. Same value the
#: terminal sockets use, and for the same reason -- see ws.HEARTBEAT.
CONTROL_HEARTBEAT = 60

#: How many reads this socket will serve at once. Reads run off the receive
#: loop (see :func:`h_control_ws`), so without a ceiling a client could make
#: one connection hold an arbitrary number of router dispatches open. The
#: page has at most a tick's batch and a few widget polls in flight.
CONTROL_READS_IN_FLIGHT = 8


async def h_control_ws(request: web.Request) -> web.WebSocketResponse:
    """The page's reads, on a connection it already holds.

    ``/api/batch`` put the dashboard's tick on one connection instead of
    nine, which was not enough. A browser keeps a connection in its pool
    after the answer arrives, so the page still held one for the poll, one
    for the liveness probe and one for each terminal socket -- five against
    Firefox's ceiling of six. One more tab, and a terminal's upgrade sat in
    the connection queue until an idle pooled connection timed out, roughly
    two minutes later (claunch-riq5).

    A socket does not have that shape. It is one connection for as long as
    the page is open, every read of every tick rides it, and the count stops
    depending on what the person clicks. The reads themselves are unchanged:
    each frame names paths, and :func:`_batch_one` answers them through the
    same router that serves them over HTTP, so there is no second copy of
    any payload to drift.

    Frames, client to server:

    - ``{"type":"read","id":N,"paths":[...]}`` -> ``{"type":"read_result",
      "id":N,"answers":{...},"errors":{...}}``. ``id`` is the client's, echoed
      back, because several reads may be in flight on one socket -- and they
      are answered as each finishes, which is not the order they arrived in.
    - ``{"type":"link_failed", ...}`` -> recorded, not answered. What the page
      reports when it could not open a terminal socket at all; see
      :meth:`connections.Registry.link_failed`.
    - ``{"type":"ping"}`` -> ``{"type":"pong"}``. A ping carrying ``t``
      gets it back, with the relay status beside it -- see
      :func:`_control_pong`.
    - A read carrying ``"parts": true`` may be answered in ``read_part``
      frames; the page acknowledges each with ``{"type":"read_ack","id":N,
      "seq":K}`` -> not answered. See :class:`channel.Carrier`.
    - A read carrying ``"hashes": {path: digest}`` is answered conditionally:
      the reply has ``hashes`` for every answer and lists in ``unchanged``
      the paths whose digest the page already holds, leaving their answers
      out (see :func:`_read_hashes`). ``"spans": true`` adds where each
      answer's text sits in the reply (see :func:`_with_answers`).
      ``"args": {path: {...}}`` hands a route arguments that do not belong in
      its path (see :func:`_batch_one`): the sessions rail's row digests.

    Frames, server to client, unasked:

    - ``{"type":"ledger","seq":N,"parts":[...]}``: the context ledger
      changed (:mod:`.ledger_push`, claunch-5cijd.19); the attention path
      panel re-reads those parts.

    The socket being open is itself the liveness answer, which is what
    retires the probe the page used to spend a connection on.
    """
    # Auth already happened: /api/ prefix, so the shared middleware validated
    # a Bearer header or the session cookie.
    template = request.clone(method="GET")
    ws = web.WebSocketResponse(heartbeat=CONTROL_HEARTBEAT)
    await ws.prepare(request)
    request.app["websockets"].add(ws)
    conns = connections.install(request.app)
    record = conns.opened("control", "(control)", request, ws=ws)
    carrier = channel.Carrier(ws, request.app, request)
    # the context ledger's change frames (claunch-5cijd.19, ledger_push)
    pusher = ledger_push.current()
    if pusher is None or pusher.loop is not asyncio.get_running_loop():
        pusher = ledger_push.install()
    pusher.register(carrier)
    reads: set[asyncio.Task] = set()
    # P2P signalling (claunch-mhzt4): offered only on a socket that is not
    # itself a P2P bridge, and only when the daemon has a hub.
    hub = request.app.get("p2p")
    if hub is not None and p2p.via_p2p(request, hub):
        hub = None
    owner = f"c{id(ws):x}"
    negotiating: set[asyncio.Task] = set()

    async def p2p_send(frame: dict) -> None:
        await carrier.send_soon(json.dumps(frame))

    async def answer_read(frame: dict) -> None:
        known = frame.get("hashes")
        try:
            answers, errors, statuses = await _control_read(
                template, frame.get("paths"), frame.get("args")
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 -- one read, not the socket
            log.debug("control read failed", exc_info=True)
            answers, errors, statuses = {}, {"": repr(exc)}, {}
        head = {
            "type": "read_result",
            "id": frame.get("id"),
            "errors": errors,
            "statuses": statuses,
        }
        if isinstance(known, dict):
            hashes, unchanged = _read_hashes(answers, known)
            head["hashes"] = hashes
            head["unchanged"] = unchanged
            for path in unchanged:
                del answers[path]
        # The bulk lane: a pong or a terminal's output queued after this goes
        # ahead of it, and a page that takes parts gets it in parts
        # (claunch-iss86, see channel.Carrier).
        # Encoded around the routes' own text, not parsed and re-encoded
        # (claunch-xrrn0): this runs on the loop every terminal waits on.
        await carrier.send_bulk(
            _with_answers(head, answers, spans=frame.get("spans") is True),
            parts=frame.get("parts") is True, key=frame.get("id"),
        )

    try:
        init = {
            "type": "init",
            # Which daemon this socket reached, in the same shape
            # /api/health publishes it (claunch-r35k1). The page's tick rides
            # this socket and skips the health probe while it is open, so
            # without the identity here the tick has nothing to compare
            # against after a restart: `boot_id` is the only value that says
            # a different daemon is serving, and a page that cannot see it
            # keeps drawing the previous daemon's read as current until
            # someone reloads.
            "boot_id": request.app["boot_id"],
            "version": __version__,
            "started_at": request.app["started_wall"],
            "assets": request.app.get("assets", ""),
            "boot": boot_status(request.app),
            # this daemon sends "ledger" frames (ledger_push,
            # claunch-5cijd.19): a page that reads this keeps polling the
            # attention path only against a daemon that does not
            "ledger": True,
        }
        if hub is not None and p2p.available():
            init["p2p"] = hub.browser_info()
        await carrier.send_str(json.dumps(init))
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                carrier.deliver_binary(msg.data)
                continue
            if msg.type != WSMsgType.TEXT:
                if msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                    break
                continue
            received = time.monotonic()
            try:
                frame = json.loads(msg.data)
            except (ValueError, TypeError):
                continue
            if not isinstance(frame, dict):
                continue
            if await carrier.deliver_text(frame):
                continue
            kind = frame.get("type")
            if kind == "ping":
                # Queued, not awaited: this loop is the lane every
                # terminal's keystrokes arrive in, and a page that has
                # stopped draining parks a write for as long as it
                # stays stopped (test_control_write_offloop).
                # Built as it is written, so the time it spent here -- the
                # queue included -- is measured, not guessed (claunch-iss86).
                await carrier.send_soon(functools.partial(
                    _control_pong_text, request, frame, received))
            elif kind == "read_ack":
                carrier.ack(frame)
            elif kind == "link_failed":
                conns.link_failed(request, frame)
            elif kind in ("p2p_offer", "p2p_ice", "p2p_bye"):
                if hub is None:
                    if kind == "p2p_offer":
                        await p2p_send({"type": "p2p_error", "id": frame.get("id"),
                                        "error": "p2p unavailable"})
                    continue
                if kind == "p2p_offer":
                    # Answering gathers candidates (about a second with
                    # STUN), so it runs beside this loop like a read does.
                    task = asyncio.ensure_future(hub.offer(owner, frame, p2p_send))
                    negotiating.add(task)
                    task.add_done_callback(negotiating.discard)
                elif kind == "p2p_ice":
                    await hub.ice(owner, frame)
                else:
                    await hub.bye(owner, frame)
            elif kind == "read":
                # Off this loop, on a task of its own. A read is a router
                # dispatch per path and some of them are slow -- /api/mesh
                # answered 1.7MB in 3.3s on this machine, 2026-09-20 -- and
                # the loop is now also the lane every terminal's keystrokes
                # arrive in. Awaited here, one read stopped this socket from
                # reading anything for its whole duration: nothing typed in
                # any terminal reached a PTY, and no resize or repaint got
                # through, which is a terminal that paints once and then sits
                # there (claunch-gh4f made the terminals share this socket;
                # the reads were already on it from claunch-riq5).
                if len(reads) >= CONTROL_READS_IN_FLIGHT:
                    await carrier.send_soon(json.dumps({
                        "type": "read_result",
                        "id": frame.get("id"),
                        "answers": {},
                        "errors": {"": "too many reads in flight"},
                    }))
                    continue
                task = asyncio.ensure_future(answer_read(frame))
                reads.add(task)
                task.add_done_callback(reads.discard)
    except ConnectionResetError:
        pass
    finally:
        for task in list(reads) + list(negotiating):
            task.cancel()
        if hub is not None:
            await hub.socket_gone(owner)
        pusher.unregister(carrier)
        await carrier.shutdown(ws.exception())
        request.app["websockets"].discard(ws)
        if not ws.closed:
            await ws.close()
        conns.closed(record, ws.close_code, ws.exception())
    return ws


def _control_pong(request: web.Request, frame: dict) -> dict:
    """The answer to a control-socket ping.

    A bare ping gets a bare pong: that is the liveness answer older pages
    wait for. A ping that carries ``t`` (the page's own clock, opaque here)
    is a latency probe (claunch-8ufey): ``t`` comes back untouched so the
    page measures its own round trip -- through whatever sits between, a
    relay tunnel included, and through this socket's send queue, which is
    the delay a person actually waits on. The relay status rides along,
    because that is where the uplink's round trip to the relay lives and
    the page would otherwise need another read to show the two together.
    So does the event loop's own lag (claunch-y9ax9): the page's round trip
    includes however long the loop was busy before it read the ping, and
    only the daemon can say how much of it that was.
    """
    if "t" not in frame:
        return {"type": "pong"}
    pong = {
        "type": "pong",
        "t": frame.get("t"),
        "relay": request.app["relay_state"](),
        "loop": request.app["loop_lag"].snapshot(),
    }
    # Carried over a DataChannel (claunch-mhzt4): the relay's round trip is
    # not on this socket's path, and the page must not subtract it.
    if p2p.via_p2p(request, request.app.get("p2p")):
        pong["via"] = "p2p"
    return pong


def _control_pong_text(request: web.Request, frame: dict, received: float) -> str:
    """:func:`_control_pong` as the writer puts it on the socket, with
    ``daemon_ms``: how long the ping was in this daemon, from its frame being
    read to its answer being written -- the socket's queue included. The page
    subtracts it, and the relay's round trip, from its own round trip to show
    what is left for the path between the browser and the relay
    (claunch-iss86)."""
    pong = _control_pong(request, frame)
    if "t" in pong:
        pong["daemon_ms"] = round((time.monotonic() - received) * 1000.0, 1)
    return json.dumps(pong)


def _answer_hash(value) -> str:
    """A short digest of one answer as it goes on the wire."""
    text = value if isinstance(value, JSONText) else _dumps(value)
    return hashlib.blake2b(text.encode("utf-8"), digest_size=8).hexdigest()


def _read_hashes(answers: dict, known: dict) -> tuple[dict, list]:
    """Each answer's digest, and the paths whose digest the page already holds.

    A read frame that carries ``hashes`` (path -> the digest of the answer the
    page kept from its last read of that path) is answered conditionally:
    a path whose answer has the same digest is listed in ``unchanged`` and
    left out of ``answers``, and the page reuses what it kept
    (claunch-4thlk.2). The answer is still built -- what this saves is the
    wire and the page's parse, which for a dashboard that changes nothing
    between two polls was the whole of both. Nothing is kept here: the page
    says what it holds on every read, so a reconnect, a second tab or a page
    that dropped its copy simply sends no digest for that path and gets the
    answer. A frame without ``hashes`` (an older page) is answered as before.
    """
    hashes: dict = {}
    unchanged: list = []
    for path, value in answers.items():
        digest = _answer_hash(value)
        hashes[path] = digest
        if known.get(path) == digest:
            unchanged.append(path)
    return hashes, unchanged


async def _control_read(
    template: web.Request, paths, args=None,
) -> tuple[dict, dict, dict]:
    """The read half of :func:`h_control_ws`, with the same rules as a batch.

    Kept beside the socket rather than shared with :func:`h_batch` at the
    top: what the two have in common is :func:`_batch_one`, and that is
    already the part where a payload could drift. The validation above it is
    six lines that read better twice than they would behind a third name.
    """
    answers: dict = {}
    errors: dict = {}
    statuses: dict = {}
    if not isinstance(paths, list) or not paths:
        return answers, {"": "paths must be a non-empty list"}, statuses
    if len(paths) > BATCH_MAX:
        return answers, {"": f"at most {BATCH_MAX} paths per read"}, statuses
    for raw in paths:
        if not isinstance(raw, str) or not raw.startswith("/api/"):
            errors[str(raw)] = "only this daemon's /api/ paths"
            continue
        extra = args.get(raw) if isinstance(args, dict) else None
        try:
            answers[raw] = await (
                _batch_one(template, raw, extra) if isinstance(extra, dict)
                else _batch_one(template, raw)
            )
        except _ReadRefused as exc:
            errors[raw] = exc.message
            statuses[raw] = exc.status
        except web.HTTPException as exc:
            errors[raw] = f"{exc.status} {exc.reason}"
            statuses[raw] = exc.status
        except Exception as exc:  # noqa: BLE001 -- one bad read, eight good
            log.debug("control read %s failed", raw, exc_info=True)
            errors[raw] = repr(exc)
    return answers, errors, statuses


async def h_connections(request: web.Request) -> web.Response:
    """Every socket the daemon holds open, and the last hundred that closed.

    Authenticated like the rest of ``/api/``: this names sessions and remote
    addresses, which is exactly what the open endpoint above must not.
    """
    registry = connections.install(request.app)
    return json_response(
        registry.snapshot(
            connections.http_connection_count(request.app),
            connections.live_peer_ports(request.app),
        )
    )


async def h_shared_reads(request: web.Request) -> web.Response:
    """What the shared reads did since the daemon started (claunch-jkvpv).

    Per wrapped route: how many reads ran it (``computes``), were answered
    from a stored answer (``hits``) or waited on one being built
    (``joins``), and which accepted writes dropped its answers. Two readings
    a minute apart give the rates the live measurement compares across tab
    counts; see daemon/shared_reads.py.
    """
    return json_response(request.app["shared_reads"].stats())


async def h_connections_close(request: web.Request) -> web.Response:
    """Close sockets the caller names, by the ids a reading gave them.

    An operator's lever, and the only way to test from this side what a
    connection is costing: end one and watch whether the page that could not
    get a socket now gets one. A viewer whose socket is closed here is not
    harmed -- the page's own retry brings it back, which is the same path a
    daemon restart puts it on.

    ``ids`` names them; ``all`` takes every open one. An id that has already
    closed is reported as such rather than failing the call, because the
    reading a caller acted on is always a moment old.
    """
    body = await _json_body(request)
    registry = connections.install(request.app)
    if body.get("all"):
        wanted = [row["id"] for row in registry.snapshot()["open"]]
    else:
        wanted = [int(i) for i in (body.get("ids") or [])]
    if not wanted:
        return json_error(400, "name ids, or pass all")
    closed, gone = [], []
    for socket_id in wanted:
        ws = registry.socket(socket_id)
        if ws is None:
            gone.append(socket_id)
            continue
        with contextlib.suppress(Exception):
            await ws.close()
        closed.append(socket_id)
    log.info("closed %d socket(s) on request: %s", len(closed), closed)
    return json_response({"closed": closed, "already_gone": gone})


async def h_window_status(request: web.Request) -> web.Response:
    """The measurement window as state: holders, queue, caps.

    This read is the protocol's replacement for the process scan: the answer
    comes from the arbiter, so it has no blind spot and no staleness, and it
    reaches sessions that no mesh message would (board claunch-fnhu).
    """
    return json_response(request.app["window"].status())


async def h_window_acquire(request: web.Request) -> web.Response:
    """Ask for the window. ``wait`` seconds > 0 queues and long-polls."""
    body = await _json_body(request)
    cls = body.get("class") or body.get("cls") or ""

    def gone() -> bool:
        # aiohttp keeps running a handler whose client disconnected, so the
        # wait asks the transport instead of expecting a cancellation
        # (claunch-zawnr).
        transport = request.transport
        return transport is None or transport.is_closing()

    result = await request.app["window"].acquire(
        cls,
        session=body.get("session"),
        pid=int(body.get("pid") or 0),
        label=str(body.get("label") or ""),
        wait=float(body.get("wait") or 0),
        workers=int(body.get("workers") or 0),
        priority=body.get("priority", 0),
        force=bool(body.get("force")),
        # A pid is only this machine's to check from a loopback caller.
        bound=bool(body.get("bound")) and request.remote in ("127.0.0.1", "::1"),
        gone=gone,
        requested_by=body.get("requested_by") or None,
        # The client's own id, sent again after a broken long-poll (a daemon
        # restart) to take its place in the queue back.
        request_id=body.get("request_id") or None,
        # Paths and a commit of this machine: only a local client's to state.
        borrow=body.get("borrow") if request.remote in ("127.0.0.1", "::1")
        and isinstance(body.get("borrow"), dict) else None,
    )
    if result.get("error"):
        return json_response(result, status=400)
    return json_response(result)


# ---- remote borrowing (daemon/window_borrow.py, claunch-ohsyx) ------------ #

def _install_window_borrow(app: web.Application) -> None:
    from . import window_borrow

    mesh = app["mesh"]

    async def transport(machine: str, path: str, body: dict) -> dict:
        if mesh.peer_transport is None:
            raise RuntimeError("relay uplink is not running")
        return await mesh.peer_transport(machine, path, body)

    async def lister():
        if mesh.peer_lister is None:
            raise RuntimeError("relay uplink is not running")
        return await mesh.peer_lister()

    def machine() -> str:
        return str((app["relay_state"]() or {}).get("name") or socket.gethostname())

    runner = window_borrow.BorrowRunner(app["window"], transport, machine, lister=lister)
    app["window_borrow"] = runner

    async def recover(app: web.Application) -> None:
        async def later() -> None:
            # The relay connects after startup; a release sent before it is
            # lost and the lender's heartbeat deadline recovers instead.
            await asyncio.sleep(20.0)
            await runner.recover()
        app["window_borrow_recover"] = asyncio.ensure_future(later())

    async def close(app: web.Application) -> None:
        task = app.get("window_borrow_recover")
        if task is not None:
            task.cancel()
        await runner.close()

    app.on_startup.append(recover)
    app.on_shutdown.append(close)


async def h_window_await(request: web.Request) -> web.Response:
    """One step of a borrowed waiter's wait (``WindowManager.await_entry``)."""
    body = await _json_body(request)
    grant_id = body.get("grant_id")
    if not grant_id:
        return json_response({"error": "await wants a grant_id"}, status=400)

    def gone() -> bool:
        transport = request.transport
        return transport is None or transport.is_closing()

    try:
        wait = float(body.get("wait") or window_mod.AWAIT_STEP)
    except (TypeError, ValueError):
        return json_response({"error": "wait must be a number"}, status=400)
    return json_response(
        await request.app["window"].await_entry(str(grant_id), wait=wait, gone=gone)
    )


async def h_window_remote(request: web.Request) -> web.Response:
    """The relay peers' waiting requests, each row told whether this machine
    could borrow it, for the Window page's Other machines section."""
    from . import window_borrow

    return json_response({
        "machine": _machine_name(request),
        "enabled": window_borrow.enabled(),
        "peers": await request.app["window_borrow"].remote_queues(),
    })


async def h_window_borrow(request: web.Request) -> web.Response:
    """Borrow one peer's waiting request and run it here: a person's action.

    A session's request is refused (D8): the user asked for the manual
    trigger only, and automatic borrowing is a later decision.
    """
    if actors.from_request(request).get("kind") in (actors.AGENT, actors.CFLOW):
        return json_error(403, "a borrow is started by a person on the Window page, "
                               "not by a session")
    body = await _json_body(request)
    machine, grant_id = body.get("machine"), body.get("grant_id")
    if not machine or not grant_id:
        return json_error(400, "borrow wants a machine and a grant_id")
    try:
        run = await request.app["window_borrow"].start(str(machine), str(grant_id))
    except (ValueError, RuntimeError, asyncio.TimeoutError) as exc:
        return json_error(409, str(exc) or "the lender did not answer")
    except Exception as exc:  # noqa: BLE001 — PeerUnreachable, MeshError
        return json_error(502, f"{machine}: {exc}")
    return json_response({"run": run})


async def h_window_borrows(request: web.Request) -> web.Response:
    return json_response({"runs": request.app["window_borrow"].runs()})


async def h_window_borrow_stop(request: web.Request) -> web.Response:
    if actors.from_request(request).get("kind") in (actors.AGENT, actors.CFLOW):
        return json_error(403, "a borrowed run is stopped by a person")
    stopped = request.app["window_borrow"].stop(request.match_info["run_id"])
    return json_response({"stopped": stopped})


def _lending() -> bool:
    from . import window_borrow

    return window_borrow.enabled()


async def h_peer_window_queue(request: web.Request) -> web.Response:
    from . import window_borrow

    rows = await asyncio.to_thread(window_borrow.queue_rows, request.app["window"])
    if not _lending():
        for row in rows:
            row.update(borrowable=False, reason="window_borrow is off on the lender")
    return json_response({"queue": rows, "lending": _lending()})


async def h_peer_window_borrow(request: web.Request) -> web.Response:
    from . import window_borrow

    if not _lending():
        return json_response({"ok": False, "error": "window_borrow is off on the lender"})
    body = await _json_body(request)
    grant_id = str(body.get("grant_id") or "")
    window = request.app["window"]
    entry = next((q for q in window.borrowable() if q.get("grant_id") == grant_id), None)
    if entry is None:
        return json_response({"ok": False, "error": f"no borrowable request {grant_id}"})
    made = await asyncio.to_thread(window_borrow.recipe, entry.get("borrow_info") or {})
    if not made.get("ok"):
        return json_response({"ok": False, "error": made.get("reason") or "not reproducible"})
    answer = window.borrow(grant_id, str(body.get("machine") or "?"))
    if answer.get("ok"):
        answer["recipe"] = made
    return json_response(answer)


async def h_peer_window_beat(request: web.Request) -> web.Response:
    body = await _json_body(request)
    verdict = request.app["window"].borrow_beat(
        str(body.get("grant_id") or ""), str(body.get("token") or ""),
        str(body.get("phase") or ""))
    return json_response({"beat": verdict})


async def h_peer_window_result(request: web.Request) -> web.Response:
    from . import window_borrow

    try:
        body = await request.clone(client_max_size=window_borrow.RESULT_BODY_MAX).json()
    except Exception:  # noqa: BLE001 — too large or not JSON
        return json_response({"result": "unreadable"}, status=400)
    result = body.get("result") if isinstance(body, dict) else None
    if not isinstance(result, dict):
        return json_response({"result": "unreadable"}, status=400)
    verdict = request.app["window"].borrow_result(
        str(body.get("grant_id") or ""), str(body.get("token") or ""), result)
    return json_response({"result": verdict})


async def h_peer_window_release(request: web.Request) -> web.Response:
    body = await _json_body(request)
    released = request.app["window"].borrow_release(
        str(body.get("grant_id") or ""), str(body.get("token") or ""),
        str(body.get("reason") or ""))
    return json_response({"released": released})


async def h_window_prioritize(request: web.Request) -> web.Response:
    """Operator override: set a waiting request's priority (claunch-8kald).

    ``priority`` omitted moves the request to the top. The CLI refuses this
    inside a managed session; the daemon, as with restart, does not tell
    callers apart.
    """
    body = await _json_body(request)
    grant_id = body.get("grant_id")
    if not grant_id:
        return json_response({"error": "prioritize wants a grant_id"}, status=400)
    raw = body.get("priority")
    try:
        priority = None if raw is None or raw == "" else int(raw)
    except (TypeError, ValueError):
        return json_response({"error": f"priority must be an integer, not {raw!r}"}, status=400)
    result = request.app["window"].prioritize(str(grant_id), priority)
    if result is None:
        return json_response({"error": f"no waiting request {grant_id}"}, status=404)
    return json_response(result)


async def h_window_report(request: web.Request) -> web.Response:
    """Attach a test run's result to a held grant (claunch-8kald).

    ``tests/conftest.py`` calls this when pytest finishes, for its own grant
    or for the parent's grant it ran under; the result reaches the run
    history when the grant is released.
    """
    body = await _json_body(request)
    grant_id = body.get("grant_id")
    if not grant_id:
        return json_response({"error": "report wants a grant_id"}, status=400)
    ok = request.app["window"].report_result(str(grant_id), body.get("result"))
    if not ok:
        return json_response(
            {"reported": False, "error": f"no held grant {grant_id} or no usable result"},
            status=404,
        )
    return json_response({"reported": True})


async def h_window_history(request: web.Request) -> web.Response:
    """The window's run log and statistics. Kept 7 days, then dropped."""
    q = request.query
    try:
        days = float(q["days"]) if q.get("days") else None
        limit = int(q.get("limit") or 50)
    except ValueError:
        return json_response({"error": "days and limit must be numbers"}, status=400)
    return json_response(
        request.app["window"].history(
            days=days, cls=q.get("class") or None, session=q.get("session") or None,
            limit=limit,
        )
    )


async def h_window_limits(request: web.Request) -> web.Response:
    """The test window's limits: what is in force and who may change them."""
    return json_response(request.app["window"].status()["limits_control"])


async def h_window_set_limits(request: web.Request) -> web.Response:
    """Change the test window's limits (claunch-k7x63).

    Body ``{"limits": {name: value | null}, "by": "<who>"}``; ``null`` clears
    an override back to the config default. Only the daemon that owns the
    limits accepts it -- the main daemon on a machine window. A daemon that
    shares the main one's window answers 409 and names where to set them.
    """
    body = await _json_body(request)
    changes = body.get("limits")
    try:
        view = request.app["window"].set_limits(
            changes if isinstance(changes, dict) else {},
            by=str(body.get("by") or "").strip()[:80],
        )
    except window_mod.LimitsNotEditable as exc:
        return json_response({"error": str(exc), "editable": False}, status=409)
    except ValueError as exc:
        return json_response({"error": str(exc)}, status=400)
    return json_response(view)


async def h_window_force(request: web.Request) -> web.Response:
    """Operator override: grant a waiting request now, past every limit."""
    body = await _json_body(request)
    grant_id = body.get("grant_id")
    if not grant_id:
        return json_response({"error": "force wants a grant_id"}, status=400)
    holder = request.app["window"].force(str(grant_id))
    if holder is None:
        return json_response({"error": f"no waiting request {grant_id}"}, status=404)
    return json_response({"forced": True, "holder": holder})


async def h_window_release(request: web.Request) -> web.Response:
    """Hand a grant back. ``grant_id`` picks one; ``session`` releases all of
    that session's, which is how a caller that lost its grant id (a compacted
    context) can still do the honest thing."""
    body = await _json_body(request)
    window = request.app["window"]
    grant_id = body.get("grant_id")
    if grant_id:
        if body.get("result") is not None:
            window.report_result(str(grant_id), body.get("result"))
        try:
            owner_pid = int(body.get("owner_pid") or 0)
        except (TypeError, ValueError):
            return json_response({"error": "invalid owner_pid"}, status=400)
        ok = window.release(str(grant_id), owner_pid=owner_pid, protect_live=True)
        return json_response({"released": 1 if ok else 0})
    session = body.get("session")
    if session:
        return json_response({"released": window.release_session(str(session), protect_live=True)})
    return json_response(
        {"released": 0, "error": "release wants a grant_id or a session"},
        status=400,
    )


async def h_window_cancel(request: web.Request) -> web.Response:
    """Withdraw a waiting request without releasing any held grant."""
    body = await _json_body(request)
    window = request.app["window"]
    grant_id = body.get("grant_id")
    if grant_id:
        return json_response({"cancelled": 1 if window.cancel(str(grant_id)) else 0})
    session = body.get("session")
    if session:
        return json_response({"cancelled": window.cancel_session(str(session))})
    return json_response(
        {"cancelled": 0, "error": "cancel wants a grant_id or a session"},
        status=400,
    )


def boot_status(app: web.Application) -> dict:
    """What this boot is still doing, for the surfaces a restart reader has.

    ``phase`` is ``restoring`` while ``restore_all`` is bringing the fleet
    back and ``ready`` afterwards. Before claunch-9akgh the restore ran
    entirely before the port was bound, so every client saw a dead daemon
    for its whole duration; now the port answers first and this is how the
    page can say what is happening instead of showing the previous daemon's
    last frame as if it were current.
    """
    boot = app.get("boot") or {}
    out = {
        "phase": str(boot.get("phase") or "ready"),
        "done": int(boot.get("done") or 0),
        "total": int(boot.get("total") or 0),
    }
    started = boot.get("started")
    if started is not None:
        out["elapsed"] = round(time.monotonic() - started, 1)
    return out


def fleet_partial(app: web.Application) -> bool:
    """True while this boot is still filling its session set (claunch-3jw1i).

    The port answers before ``restore_all_async`` has loaded every record
    (claunch-9akgh), so for that stretch ``manager.list()`` is a part of the
    fleet. An answer built from it lists only the sessions already loaded,
    and a reader that takes "not listed" for "gone" settles what is merely
    not loaded yet: the page dropped the Hide, read and Remind marks of every
    gate whose session came later in the registry, and put those cards up
    again once the full answer returned. The answers built from the fleet
    (``/api/cflow2/rail``, ``/api/cflow``) carry this as ``partial``."""
    return boot_status(app)["phase"] != "ready"


async def h_daemon_info(request: web.Request) -> web.Response:
    manager: SessionManager = request.app["manager"]
    sessions = manager.list()
    return json_response(
        {
            "version": __version__,
            "boot_id": request.app["boot_id"],
            "uptime": round(time.monotonic() - request.app["started_at"], 1),
            # 'sessions' counts records, most of which may be exited ones kept
            # for respawn; 'running' is how many have a live child.
            "sessions": len(sessions),
            "running": sum(1 for s in sessions if not s.exited),
            "relay": request.app["relay_state"](),
            "loop": request.app["loop_lag"].snapshot(),
            # The PTY host and whether it runs the daemon's code
            # (claunch-xnnct.3; daemon/host_code.py).
            "pty_host": host_code.info(),
            # The interpreter build and the live state of its GIL
            # (claunch-d18v8.3; daemon/pools.py).
            "gil": pools.gil_state(),
            # What this boot has left to do; "ready" on a serving daemon
            # (claunch-9akgh).
            "boot": boot_status(request.app),
            # Profiled restarts (claunch-1owdq): whether this host can run
            # one, and whether this very process is the profiled one.
            "profiling": profiling.info(),
            # How many session terminals one control socket carries (contract
            # `claunch-canvas-view-mode-e6w1s` 2.1): the canvas sizes its own
            # budget against this rather than against a number it guessed, so
            # a daemon configured for more channels gets a canvas that can use
            # them. `Tmax` is the page's arithmetic on this value.
            "max_channels": channel.MAX_CHANNELS,
        }
    )


async def h_daemon_restart_check(request: web.Request) -> web.Response:
    """Whether a keep restart now would leave the PTY host on older code
    (claunch-xnnct.3). The CLI asks before it restarts or files a gate
    request, so it can refuse with the files and the two ways forward
    instead of failing on the 409 below. Read-only."""
    check = host_code.keep_check()
    body = dict(check)
    if check["stale"]:
        body["message"] = host_code.refusal(check)
        body["hint"] = host_code.HINT
    return json_response(body)


def _stale_keep_refusal(body: dict) -> Optional[web.Response]:
    """The 409 for a keep restart onto a stale host, or None to go ahead.

    ``keep_stale: true`` in the body is the explicit "keep it anyway"; the
    check is skipped for it, and for every mode but keep."""
    if body.get("keep_stale") is True:
        return None
    check = host_code.keep_check()
    if not check["stale"]:
        return None
    return web.json_response(
        {"error": host_code.refusal(check), "stale": check, "hint": host_code.HINT},
        status=409,
    )


def _wants_profiling(body: dict) -> bool:
    """Whether this body asks for a profiled restart (claunch-1owdq).

    Strictly JSON ``true``: a string, a number or a missing field is not a
    request for it. The flag turns the successor's parent into py-spy, so it
    must be something the caller sent on purpose, never something guessed
    from a truthy value.
    """
    return body.get("profiling") is True


def _profiling_refusal() -> Optional[web.Response]:
    """The 409 for a profiled restart this host cannot run, or None.

    Asked before the intent is marked, so a refusal leaves the daemon
    serving: a person who pressed the button gets the reason (Linux only --
    the user's decision on claunch-1owdq -- or py-spy missing) instead of a
    restart whose capture never happens.
    """
    ok, reason = profiling.availability()
    if ok:
        return None
    return web.json_response(
        {"error": reason, "profiling": {"available": False, "reason": reason}},
        status=409,
    )


async def h_daemon_shutdown(request: web.Request) -> web.Response:
    """Stop the daemon, taking every attached terminal and session with it.

    Operator only. The daemon cannot tell an operator's Bearer token from a
    managed session's (they read the same file), and by decision it does not
    try: the immediate path stays for the operator's own CLI and the web UI.
    An agent session has no authority to call this (or ``restart`` below)
    regardless -- the CLI's approval gate (``restart_gate``) is the one door
    a session's restart goes through, and ``stop`` has none.
    """
    body = await _json_body(request)
    mode = body.get("mode") or "stop"
    if mode not in SHUTDOWN_MODES:
        return json_error(400, f"mode must be one of {', '.join(SHUTDOWN_MODES)}")
    if mode == "keep":
        refused = _stale_keep_refusal(body)
        if refused is not None:
            return refused
    # A CLI restart is this call followed by a fresh start (daemon_client.
    # restart): "keep" is how it says so, "stop" (and no body) is a stop.
    request.app["restart_mode"] = mode
    loop = asyncio.get_running_loop()
    loop.call_later(0.1, request.app["shutdown_event"].set)
    return json_response({"ok": True, "mode": mode})


#: What ``/api/daemon/shutdown`` accepts as ``mode`` (claunch-xnnct.1).
SHUTDOWN_MODES = ("keep", "full", "stop")


async def h_daemon_restart(request: web.Request) -> web.Response:
    """Shut down and hand this port to a fresh daemon process.

    Identical to shutdown from in here — same event, same teardown, same
    notice to attached clients — plus one bit of intent that ``__main__``
    reads once the loop has drained. The successor is spawned there, after
    the singleton lock is released, so it finds the lock free instead of
    spending its grace window waiting this process out. Sessions come back
    the way they do on any restart: relaunched per their ``restore`` flag --
    or, with the PTY host on, still running and adopted by the successor
    (body ``{"mode": "keep"}``, the default); ``"full"`` ends them and the
    host, and they are relaunched (claunch-xnnct.1).

    It records itself first, exactly as the CLI door does. The API cannot
    name a caller -- an HTTP request carries no session -- so this record
    owes nobody a notice; what it does is stop the successor from reporting
    this boot as one that nothing asked for.
    """
    body = await _json_body(request)
    mode = body.get("mode") or "keep"
    if mode not in restart_gate.PTY_HOST_MODES:
        return json_error(400, "mode must be keep or full")
    # The successor would refuse to start, and this daemon would be gone.
    missing = config_mod.missing_config_error()
    if missing is not None:
        return json_error(409, missing)
    # A profiled boot (claunch-1owdq) is checked the same way and for the
    # same reason: a host that cannot run py-spy refuses now rather than
    # restarting into a capture that never starts.
    profiled = _wants_profiling(body)
    if profiled:
        refused = _profiling_refusal()
        if refused is not None:
            return refused
    if mode == "keep":
        refused = _stale_keep_refusal(body)
        if refused is not None:
            return refused
    request.app["restart_requested"] = True
    request.app["restart_mode"] = mode
    request.app["restart_profiling"] = profiled
    restart_notice.record_request(via="api")
    loop = asyncio.get_running_loop()
    loop.call_later(0.1, request.app["shutdown_event"].set)
    return json_response(
        {"ok": True, "restarting": True, "mode": mode, "profiling": profiled}
    )


async def h_restart_request_get(request: web.Request) -> web.Response:
    """The gate's current state: the pending request, the last settled one,
    or nothing. Polled by the web UI's notification card and by the asking
    CLI, whose two readers are exactly the two parties of the gate."""
    return json_response({
        "request": request.app["restart_gate"].get(),
        # The host's own answer to "can this restart be profiled"
        # (claunch-1owdq), so the card can disable its button with the
        # reason instead of finding out by pressing it.
        "profiling": profiling.info(),
    })


async def h_restart_request_submit(request: web.Request) -> web.Response:
    """Open the gate on behalf of one session.

    Called by the CLI when it has recognized its shell as a managed session
    (``CLAUNCH_SESSION``) — the daemon cannot see the caller's environment,
    so the session travels in the body and the CLI is the one that decided it
    was an agent asking. ``reason`` (optional) is why the restart is needed,
    shown in full on the web UI's card. ``GateBusy`` (a request already
    pending) escapes to the middleware and comes back as 409.
    """
    body = await _json_body(request)
    session = str(body.get("session") or "").strip()
    if not session:
        return json_error(400, "session is required")
    reason = body.get("reason")
    if reason is not None and not isinstance(reason, str):
        return json_error(400, "reason must be a string")
    pty_host = body.get("pty_host") or "keep"
    if pty_host not in restart_gate.PTY_HOST_MODES:
        return json_error(400, "pty_host must be keep or full")
    record = request.app["restart_gate"].submit(
        session=session, reason=reason or "", pty_host=pty_host,
        keep_stale=body.get("keep_stale") is True,
        profiling=_wants_profiling(body),
    )
    return json_response({"ok": True, "request": record})


async def h_restart_request_approve(request: web.Request) -> web.Response:
    """The web UI's Approve: settle the gate and restart — the same intent
    and event as ``/api/daemon/restart``, minus one difference the gate owns:
    the request is recorded with the asking session's name, so the successor
    daemon owes that session the account of the boot."""
    body = await _json_body(request)
    pty_host = body.get("pty_host")
    if pty_host is not None and pty_host not in restart_gate.PTY_HOST_MODES:
        return json_error(400, "pty_host must be keep or full")
    # "Approve, with profiling" (claunch-1owdq): the approver's own choice,
    # checked before anything settles so a host without py-spy answers the
    # card with the reason and leaves the request pending.
    profiled = _wants_profiling(body)
    if profiled:
        refused = _profiling_refusal()
        if refused is not None:
            return refused
    gate = request.app["restart_gate"]
    try:
        record = gate.approve(decided_by="web", pty_host=pty_host,
                              keep_stale=body.get("keep_stale") is True,
                              profiling=True if profiled else None)
    except restart_gate.ConfigMissing as exc:
        return json_error(409, str(exc))
    except restart_gate.StaleHost as exc:
        # The card offers both answers: "Restart with PTY host" sends
        # pty_host full, "Keep anyway" sends keep_stale (claunch-xnnct.3).
        return web.json_response(
            {"error": str(exc), "stale": exc.check, "hint": host_code.HINT}, status=409,
        )
    if record is None:
        return json_error(409, "no pending restart request")
    return json_response({"ok": True, "restarting": True, "request": record})


async def h_restart_request_reject(request: web.Request) -> web.Response:
    """The web UI's Reject: settle the gate and restart nothing. The asking
    session's turn is alive (nothing died), and its CLI poll reads the
    settled record from here."""
    record = request.app["restart_gate"].reject(decided_by="web")
    if record is None:
        return json_error(409, "no pending restart request")
    return json_response({"ok": True, "rejected": True, "request": record})


async def h_restart_request_extend(request: web.Request) -> web.Response:
    """The web UI's Extend: move the deadline out, settle nothing.

    The gate's default answer belongs to the clock, and this is how somebody
    who is at the page takes it back without having decided: the request
    stays pending, the asking session stays where it was, and both sides read
    the new deadline off the same record. It may be pressed any number of
    times (claunch-mm8zv)."""
    record = request.app["restart_gate"].extend(decided_by="web")
    if record is None:
        return json_error(409, "no pending restart request")
    return json_response({"ok": True, "extended": True, "request": record})


class _EffortSource:
    """What a profile's launches read their reasoning effort from.

    Resolved once per profile and asked once per harness row. ``spec`` is the
    profile's spec with the template under the provider and the profile chain
    over it (:func:`providers.spec_for`, the launch's own resolution);
    ``claude_env`` is the chain's Claude-vocabulary env, which the Claude
    launch applies *after* the provider translation, so a
    ``CLAUDE_CODE_EFFORT_LEVEL`` written there is the one Claude Code reads.
    ``provider`` is the name the chain resolved to, so a message can send the
    reader to that provider's own fields (Settings ▸ Providers) by name.
    ``error`` is why either could not be read -- a launch of this profile
    fails on the same error.
    """

    def __init__(self, profile_obj, doc: dict):
        self.spec = None
        self.claude_env: dict = {}
        self.provider = ""
        self.error: Optional[str] = None
        try:
            self.spec = providers.spec_for(profile_obj, doc=doc)
            self.claude_env = runner._claude_profile_env(profile_obj)
            self.provider = providers.resolve_name(profile_obj, doc)
        except (
            providers.ProviderError,
            lineage.LineageError,
            runner.RunnerError,
        ) as exc:
            self.spec = None
            self.error = str(exc)

    def row(self, harness_name: str) -> dict:
        """``reasoning_effort`` and ``reasoning_effort_problem`` for one row.

        ``reasoning_effort`` is the value a launch on ``harness_name`` applies,
        None when nothing is configured (the harness's own default decides).
        ``reasoning_effort_problem`` is None unless that launch cannot carry
        the value, and ``reasoning_effort_refused`` tells the two reasons
        apart, because they ask the person for different things:

        * a harness with no translation for the field cannot launch a profile
          that sets one (:func:`runner.harness_translation`); the row carries
          the configured value, says why it will not run, and is refused.
        * the Pi adapter drops a provider's effort that it cannot encode --
          the provider declares no ``openai_reasoning_format`` -- and launches
          without it, logging a warning (claunch-2pthl). That is not a
          refusal, so the message points at the provider field to fill in
          rather than at the profile value to clear.

        A row whose spec cannot be read at all reports the launch's error and
        is refused, which is what a launch on it does.
        """
        if self.spec is None:
            return {
                "reasoning_effort": None,
                "reasoning_effort_problem": self.error,
                "reasoning_effort_refused": True,
            }
        if harness_name == harness_registry.CLAUDE_HARNESS:
            var = provider_spec.CLAUDE_REASONING_EFFORT
            env = translators.claude(self.spec).env
            if var in self.claude_env:
                env = self.claude_env
            return {
                "reasoning_effort": str(env.get(var) or "").strip() or None,
                "reasoning_effort_problem": None,
                "reasoning_effort_refused": False,
            }
        value = self.spec.reasoning_effort or None
        problem = None
        refused = False
        if value:
            entry = harness_registry.get(harness_name)
            if entry is not None and entry.provider_adapter == pi_provider.ADAPTER:
                # Ask the launch's own projection, not a copy of its rule -- and
                # show its sentence rather than a second copy of the same
                # wording: the message names the provider, so the name has to
                # come from the projection that was asked.
                _projected, warning = pi_provider.projected_effort(
                    self.spec, None, provider=self.provider or None
                )
                if warning:
                    problem = warning
            elif "reasoning_effort" in (
                translators.for_harness(harness_name, self.spec).missing
            ):
                problem = (
                    f"harness {harness_name!r} cannot translate configured "
                    "provider field(s): reasoning_effort"
                )
                refused = True
        return {
            "reasoning_effort": value,
            "reasoning_effort_problem": problem,
            "reasoning_effort_refused": refused,
        }


def _profile_default_tools(profile_obj, entry) -> Optional[list]:
    """The builtin tools a session of this profile+harness gets by default.

    ``None`` for a harness that declares none (the form shows no Tools
    section); otherwise the enabled names, so a form can pre-check them and
    send ``tools`` only when the person changed the set.
    """
    if entry is None or not entry.tools:
        return None
    try:
        return list(pi_provider.enabled_tools(profile_obj, entry))
    except pi_provider.PiProviderError:
        return list(entry.tools)


#: The one settings key the profiles page reports and writes, spelled once.
#: Every reader (the form, the card, the CLI listing) goes through the store's
#: declaration, so the spelling is the identity of the thing being converged.
PERMISSION_MODE_KEY = "permissions.defaultMode"


def _permission_mode(profile_obj, doc: dict) -> dict:
    """What this profile's permission mode is, and where that answer came from.

    Four values, because they answer different questions and a UI that shows
    one of them lies by omission:

    * ``value``      -- what the profile's ``settings.json`` holds right now,
                        or ``None`` when it holds nothing (which is the state
                        that asks before every tool call).
    * ``target``     -- what claunch converges it to (the declaration, or the
                        packaged default under it).
    * ``declared``   -- the declaration as the config file spells it, ``None``
                        when nobody declared one and the packaged default is
                        what is in force. This is the half that says *who*
                        decided: "claunch's default" is not a decision anybody
                        made, and the page says so.
    * ``converged``  -- whether ``value`` already equals ``target``. A profile
                        that disagrees is one whose convergence has not run
                        yet, which is exactly the state ``claunch apply``
                        closes; showing the value alone would make a pending
                        profile look settled.
    """
    shared_declared = store.shared_settings(doc).get(PERMISSION_MODE_KEY)
    override = store.profile_settings(profile_obj.name, doc).get(PERMISSION_MODE_KEY)
    declared = override if override is not None else shared_declared
    value = settings.dotted_get(settings.load(profile_obj), PERMISSION_MODE_KEY)
    target = store.effective_profile_settings(profile_obj.name, doc).get(PERMISSION_MODE_KEY)
    return {
        "key": PERMISSION_MODE_KEY,
        "value": value,
        "target": target,
        "declared": declared,
        "source": "profile" if override is not None else (
            "claunch-default" if declared is None else "declared"
        ),
        "override": override,
        "shared_declared": shared_declared,
        "shared_target": store.effective_shared_settings(doc).get(PERMISSION_MODE_KEY),
        "packaged_default": store.SHARED_SETTINGS_DEFAULTS[PERMISSION_MODE_KEY],
        "converged": value == target,
        "modes": list(settings.PERMISSION_MODES),
    }


#: Pi's TUI mode, a key of pi's own ``settings.json``. claunch does not keep
#: it anywhere new: a profile declares it on the channel every pi settings
#: key already rides (``harness_options.pi.settings``), and the launch merges
#: that into the profile's pi home (``translators`` -> ``runner``). Absent
#: means pi's own default, fullscreen.
PI_TUI_MODE_KEY = "tuiMode"
PI_TUI_MODES = ("regular", "fullscreen")
PI_TUI_MODE_DEFAULT = "fullscreen"


def _runs_pi(profile_obj, default_harness: str, doc: Optional[dict] = None) -> bool:
    """Whether a session of this profile can be launched on pi.

    Either pi is the profile's default harness, or the harness policy allows
    the explicit ``<profile>:pi`` selector -- the common case, since a pi
    profile usually keeps Claude as its default.
    """
    if default_harness == PI_HARNESS:
        return True
    try:
        return bool(harness_policy.evaluate(profile_obj, PI_HARNESS, doc=doc).allowed)
    except (
        harness_policy.HarnessPolicyError,
        lineage.LineageError,
        providers.ProviderError,
    ):
        return False


def _pi_tui_mode(profile_obj, doc: dict, entry) -> dict:
    """What the next pi session of this profile runs its TUI in, and why.

    * ``declared``   -- this profile's own declaration, ``None`` when it has
                        none (the page's selector edits exactly this).
    * ``effective``  -- what the launch writes: the declaration merged over
                        template, provider and parent profiles. ``None`` when
                        no layer declares one, and the launch leaves the key
                        in the file alone.
    * ``file_value`` -- what the profile's pi ``settings.json`` holds now. A
                        hand-written value there survives a launch only while
                        ``effective`` is ``None``.
    * ``next``       -- the mode the next session gets, all of the above
                        resolved; ``source`` says which of them decided it.
    """
    own = store.profile_entry(profile_obj.name, doc).get(provider_spec.HARNESS_OPTIONS_FIELD)
    declared = None
    if isinstance(own, dict):
        block = own.get(PI_HARNESS)
        channel = block.get("settings") if isinstance(block, dict) else None
        if isinstance(channel, dict):
            declared = channel.get(PI_TUI_MODE_KEY)
    error = None
    effective = None
    try:
        declared_settings = providers.spec_for(profile_obj, doc=doc).options(
            PI_HARNESS
        ).get("settings")
        if isinstance(declared_settings, dict):
            effective = declared_settings.get(PI_TUI_MODE_KEY)
    except (providers.ProviderError, lineage.LineageError) as exc:
        error = str(exc)
    file_value = None
    if entry is not None:
        path = entry.profile_home(profile_obj.config_dir) / translators.PI_SETTINGS_FILE
        try:
            loaded = json.loads(path.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError):
            loaded = {}
        if isinstance(loaded, dict):
            file_value = loaded.get(PI_TUI_MODE_KEY)
    if effective is not None:
        source = "profile" if declared is not None else "inherited"
        nxt = effective
    elif file_value is not None:
        source = "file"
        nxt = file_value
    else:
        source = "pi-default"
        nxt = PI_TUI_MODE_DEFAULT
    return {
        "key": PI_TUI_MODE_KEY,
        "declared": declared,
        "effective": effective,
        "file_value": file_value,
        "next": nxt,
        "source": source,
        "default": PI_TUI_MODE_DEFAULT,
        "modes": list(PI_TUI_MODES),
        "error": error,
    }


#: The two rule lists the profiles page reports on, spelled once each for the
#: same reason :data:`PERMISSION_MODE_KEY` is. ``defaultMode`` is one value and
#: the page shows it; these are lists, and the question a person asks about a
#: list is not "what does it hold" but "is the rule claunch plants in it" --
#: so they are reported as presence set against an expectation, and the value
#: rides along only as the evidence for that answer.
PERMISSION_ALLOW_KEY = "permissions.allow"
PERMISSION_DENY_KEY = "permissions.deny"


def _permission_rule_list(data: dict, key: str, expected, declared) -> dict:
    """One rule list, read against what claunch plants in it.

    ``expected`` is the gate guard's half for this key. ``missing`` is the
    whole answer to "is it whole" -- a list rather than a boolean because a
    half-planted guard is the state worth seeing, and the names of the absent
    rules are what makes the page actionable. Counts are read off
    ``expected``/``missing`` by the caller; carrying them here as well would be
    a third spelling of the same fact, free to disagree with the other two.
    """
    found = settings.dotted_get(data, key)
    found = [str(rule) for rule in found] if isinstance(found, list) else []
    missing = [rule for rule in expected if rule not in found]
    return {
        "key": key,
        "value": found,
        "expected": [*expected],
        "missing": missing,
        "declared": declared,
        "converged": not missing,
    }


def _permission_rules(profile_obj, doc: dict) -> dict:
    """Which of the gate guard's rules this profile's settings file is missing.

    The guard has two halves and they fail in opposite directions, which is why
    both are reported and neither is folded into a single "ok":

    * ``allow`` -- the claunch MCP server. Missing it is the failure this
      project spent a round on: Claude Code's ``auto`` classifier reads the
      ``deny`` half, finds the MCP tool that reaches the same commands, and
      refuses the second as circumvention of the first, leaving a run with no
      channel to advance on.
    * ``deny`` -- the four human gate commands, taken off the agent's shell.
      Expect-many (a shell times both spellings of each verb), so it is the one
      that can be *partly* planted, and a count that silently rounds to "has
      some" would hide exactly that.

    ``expected`` is read off :mod:`install` rather than re-spelled here. That
    module is where the guard is defined; a second copy is a second thing to
    forget the day a gate command gains a shell.

    ``declared`` is the shared declaration (``claunch shared permissions.allow``
    and friends), ``None`` when nobody declared one. It is reported beside the
    files rather than instead of them, because the two routes are not the same:
    a declaration reaches profiles through ``claunch apply``, which converges a
    list by *assigning* it, while the guard reaches them through ``claunch
    install``, which merges. A profile can hold the rules with nothing declared
    and vice versa, and the page is the place that says which is in play.
    """
    data = settings.load(profile_obj)
    shared = store.shared_settings(doc)
    allow = _permission_rule_list(
        data, PERMISSION_ALLOW_KEY, install.GATE_ALLOW_RULES,
        shared.get(PERMISSION_ALLOW_KEY))
    deny = _permission_rule_list(
        data, PERMISSION_DENY_KEY, install.GATE_DENY_RULES,
        shared.get(PERMISSION_DENY_KEY))
    return {
        "allow": allow,
        "deny": deny,
        "converged": allow["converged"] and deny["converged"],
    }


def _converge_profiles() -> list:
    """Every Claude Code profile, the set the shared layer writes to.

    Filters the way :mod:`plugins` does and for the same reason: a profile on
    another harness has a config dir ``claude`` never reads, so converging a
    Claude Code settings key into it would write a file nothing loads.
    """
    doc = store.load()
    out = []
    for candidate in profile_mod.list_all():
        try:
            if lineage.effective_harness(candidate, doc) == harness_registry.CLAUDE_HARNESS:
                out.append(candidate)
        except lineage.LineageError:
            # A profile whose chain is broken is not one to write into; the
            # listing already reports it as an error row.
            continue
    return out


@shared_reads.shared("profiles")
async def h_profiles(request: web.Request) -> web.Response:
    # One config read for the whole listing, one availability probe per
    # harness. Both used to happen inside the double loop below: fourteen
    # profiles times six harnesses is 98 rows, and each row re-read and
    # re-parsed ~/.claude-launcher/.claunch.yaml (once per link of the profile's inheritance
    # chain, plus once per registry lookup) and re-ran shutil.which -- which
    # on Windows walks every PATH directory against every PATHEXT extension.
    # That was ten thousand filesystem probes and a stack of YAML parses to
    # answer six distinct questions, on a handler the dashboard calls while
    # it is booting -- so it was also half a second of event loop that every
    # other request on the page had to wait behind.
    #
    # The document, the listing and the registry now come from the daemon's
    # profile facts (daemon/profile_facts.py, claunch-89eom): the same read
    # the borrow picker and the session detail poll answer from, kept current
    # on an interval instead of repeated here.
    facts = request.app["profile_facts"].facts()
    doc = facts.doc
    profiles = list(facts.profiles)
    registry = facts.registry
    harness_names = list(facts.harness_names)
    # available() asks the machine, not the profile, so it has exactly as many
    # answers as there are harnesses.
    available = facts.available
    items = []
    selectors = []
    profile_options = []
    for p in profiles:
        default_name = None
        default_offered = False
        # What each harness's model *choices* resolve to on this profile, once
        # per profile rather than once per row: it is a property of the
        # profile's provider and env, and both rows below read the same map.
        # A form cannot work it out itself -- the alias is what the launch
        # passes and the id behind it is written by config the form never
        # sees -- so it is published here (see runner.model_ids).
        try:
            model_ids = runner.model_ids(p, list(registry.values()), doc=doc)
        except (
            runner.RunnerError,
            providers.ProviderError,
            harness_registry.HarnessConfigError,
        ):
            # A profile whose provider cannot be read is reported as such by
            # its own rows below; this map simply has nothing to say.
            model_ids = {}
        # Which backend this profile's launches talk to, and what service
        # that backend is (``providers.service``). The create form's Runs-as
        # block needs both: a Claude-harness session still has its permission
        # classifier billed to Claude when the provider is not Claude's own,
        # so the form recommends skip permissions there, and the name is what
        # it puts in that sentence. A form never reads the config file that
        # decides either, so they are published here.
        try:
            provider_name = providers.resolve_name(p, doc)
            provider_service = providers.service(provider_name, doc)
        except (providers.ProviderError, lineage.LineageError):
            # The error row below already reports why the profile is unusable;
            # an empty pair says "nothing to compare", not "Claude's own".
            provider_name, provider_service = "", ""
        # The reasoning effort a launch of this profile applies, resolved the
        # way the launch resolves it. The session form shows it as the
        # "profile default" effort: for a harness that declares no
        # ``efforts`` this setting is the only source of the value, and the
        # form cannot resolve the layers itself.
        effort = _EffortSource(p, doc)
        try:
            name = lineage.effective_harness(p, doc)
            default_name = name
            default_offered = True
            default_selector = f"{p.name}:{name}"
            borrow_cap = borrowing.capability(registry.get(name))
            policy_doc = harness_policy.evaluate(p, name, doc=doc).to_dict()
            selectors.append(default_selector)
            profile_options.append(
                {
                    "value": default_selector,
                    "label": f"{p.name}/{name}",
                    "profile": p.name,
                    "harness": name,
                    "default": True,
                    "harness_available": available.get(name, False),
                    **effort.row(name),
                }
            )
            items.append(
                {
                    "name": p.name,
                    "profile": p.name,
                    "harness": name,
                    "harness_available": available.get(name, False),
                    "provider": provider_name,
                    "provider_service": provider_service,
                    "borrow_allowed": borrow_cap["allowed"],
                    "borrow_mode": borrow_cap["mode"],
                    "harness_allowed": True,
                    "harness_policy": policy_doc,
                    "explicit": False,
                    "tools": _profile_default_tools(p, registry.get(name)),
                    "model_ids": model_ids.get(name, {}),
                    **effort.row(name),
                    # The profile's own declaration under the resolved value
                    # above: the page's editor writes this one, and needs it
                    # apart from the resolved value to tell "declared here"
                    # from "inherited from the provider" (``None`` = nothing
                    # declared, which is not the same as "runs at none").
                    "reasoning_effort_declared": _declared_effort(p.name, doc),
                    # Where the profile actually lives. The management page
                    # shows it because a profile IS a directory, and the one
                    # question that needs it ("which of these is the one I am
                    # running in?") is answered by reading the path.
                    "directory": str(p.config_dir),
                    # One row per profile carries this, on the profile's own
                    # harness: it is a Claude Code settings key, so a row for
                    # another harness would be reporting something that
                    # harness never reads. None says "not applicable here"
                    # rather than "no value", which is what ``value: null``
                    # on a Claude row means.
                    "permission_mode": (
                        _permission_mode(p, doc)
                        if name == harness_registry.CLAUDE_HARNESS
                        else None
                    ),
                    # The other half of the same settings file, gated on the
                    # same harness for the same reason: a rule list another
                    # harness never reads has no answer here, and ``None``
                    # says that rather than ``missing: everything``.
                    "permission_rules": (
                        _permission_rules(p, doc)
                        if name == harness_registry.CLAUDE_HARNESS
                        else None
                    ),
                    # A pi settings key: answered for a profile that can run
                    # pi at all, which is usually not its default harness (a
                    # Claude profile launched as ``<p>:pi``). None elsewhere,
                    # for the same reason as above.
                    "pi_tui_mode": (
                        _pi_tui_mode(p, doc, registry.get(PI_HARNESS))
                        if _runs_pi(p, name, doc)
                        else None
                    ),
                }
            )
        except lineage.LineageError as exc:
            items.append(
                {
                    "name": p.name,
                    "profile": p.name,
                    "harness": "?",
                    "harness_available": False,
                    "harness_allowed": False,
                    "explicit": False,
                    "error": str(exc),
                }
            )
        for harness_name in harness_names:
            selector = f"{p.name}:{harness_name}"
            borrow_cap = borrowing.capability(registry.get(harness_name))
            try:
                policy = harness_policy.evaluate(
                    p, harness_name, doc=doc
                )
                policy_doc = policy.to_dict()
            except (
                harness_policy.HarnessPolicyError,
                lineage.LineageError,
                providers.ProviderError,
            ) as exc:
                policy = None
                policy_doc = {
                    "allowed": False,
                    "profile": p.name,
                    "harness": harness_name,
                    "reason": str(exc),
                }
            allowed = bool(policy and policy.allowed)
            # The canonical default option was already added above. Do not
            # add the same ``p:default`` selector a second time here.
            offered = allowed and not (
                default_offered and harness_name == default_name
            )
            if offered:
                selectors.append(selector)
                profile_options.append(
                    {
                        "value": selector,
                        "label": f"{p.name}/{harness_name}",
                        "profile": p.name,
                        "harness": harness_name,
                        "default": False,
                        "harness_available": available.get(harness_name, False),
                        **effort.row(harness_name),
                    }
                )
            items.append(
                {
                    "name": selector,
                    "profile": p.name,
                    "harness": harness_name,
                    "harness_available": available.get(harness_name, False),
                    "provider": provider_name,
                    "provider_service": provider_service,
                    "borrow_allowed": allowed and borrow_cap["allowed"],
                    "borrow_mode": borrow_cap["mode"],
                    "harness_allowed": allowed,
                    "harness_policy": policy_doc,
                    "explicit": True,
                    "tools": _profile_default_tools(p, registry.get(harness_name)),
                    "model_ids": model_ids.get(harness_name, {}),
                    **effort.row(harness_name),
                }
            )
    return json_response(
        {
            # Bare names remain for credential/profile-management clients.
            "profiles": [p.name for p in profiles],
            # Session creation uses these policy-filtered execution choices.
            "profile_selectors": selectors,
            "profile_options": profile_options,
            "profile_details": items,
            # The levels ``profiles.<name>.reasoning_effort`` accepts, in the
            # neutral spec every harness translates. Published rather than
            # spelled in the page so a level added to the spec (or removed
            # from it) is offered without a second edit here.
            "reasoning_effort_choices": list(provider_spec.REASONING_EFFORTS),
            # Profiles whose auto_compact_at exceeds their context_window:
            # a session on one is refused (harness.normalize), and the form
            # says so next to the profile picker before Create is pressed.
            "compact_problems": _compact_problems(doc),
        }
    )


def _declared_effort(name: str, doc: dict) -> Optional[str]:
    """This profile's own ``reasoning_effort``, as the config spells it.

    ``reasoning_effort`` resolves through four layers (template, provider,
    profile chain, and Claude's own env channel); this is only the profile's
    own entry. The page edits exactly this one, and needs it apart from the
    resolved value to tell "declared here" from "inherited" -- a select whose
    value is the resolved number would claim a declaration nobody made.
    """
    raw = store.profile_entry(name, doc).get("reasoning_effort")
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def _compact_problems(doc: dict) -> dict:
    try:
        return providers.compact_problems(doc)
    except (providers.ProviderError, store.StoreError):
        return {}


async def h_profiles_pi_tui_mode(request: web.Request) -> web.Response:
    """Declare (or, with ``mode: null``, undeclare) one pi profile's TUI mode.

    Writes ``profiles.<profile>.harness_options.pi.settings.tuiMode`` and
    nothing else: the next pi session of that profile gets it merged into its
    ``settings.json`` at launch, and a session already running keeps what it
    started with. Undeclaring prunes the containers it leaves empty, so the
    config reads as if the page had never touched it.
    """
    body = await _json_body(request)
    name = body.get("profile")
    if not isinstance(name, str) or not name.strip():
        return json_error(400, "profile must be a non-empty profile name")
    try:
        target = profile_mod.require(name)
        if target.name not in {p.name for p in profile_mod.list_all()}:
            return json_error(400, "profile must name an existing profile")
        if not _runs_pi(target, lineage.effective_harness(target)):
            return json_error(
                400, "TUI mode is only available for profiles that can run pi"
            )
    except (profile_mod.ProfileError, lineage.LineageError) as exc:
        return json_error(400, str(exc))
    if "mode" not in body:
        return json_error(400, "mode is required; use null to restore pi's default")
    raw = body.get("mode")
    declared = str(raw).strip() if raw is not None else ""
    if declared and declared not in PI_TUI_MODES:
        return json_error(
            400,
            f"unknown TUI mode {declared!r} (known: {', '.join(PI_TUI_MODES)})",
        )

    def _mutate(doc: dict) -> None:
        section = doc.get("profiles")
        entry = section.get(target.name) if isinstance(section, dict) else None
        if not isinstance(entry, dict):
            if not declared:
                return
            entry = store._writable_entry(doc, target.name)
        path = (provider_spec.HARNESS_OPTIONS_FIELD, PI_HARNESS, "settings")
        if declared:
            node = entry
            for key in path:
                child = node.get(key)
                if not isinstance(child, dict):
                    child = {}
                    node[key] = child
                node = child
            node[PI_TUI_MODE_KEY] = declared
            return
        chain = [entry]
        for key in path:
            child = chain[-1].get(key)
            if not isinstance(child, dict):
                return
            chain.append(child)
        chain[-1].pop(PI_TUI_MODE_KEY, None)
        for parent, key in zip(reversed(chain[:-1]), reversed(path)):
            if parent[key]:
                break
            parent.pop(key)

    doc = store.update(_mutate)
    # The listing the form reads is answered from the daemon's profile facts;
    # a write here is a person waiting to see the new value.
    request.app["profile_facts"].invalidate()
    return json_response(
        {
            "profile": target.name,
            "declared": declared or None,
            "pi_tui_mode": _pi_tui_mode(
                target, doc, harness_registry.registry(doc).get(PI_HARNESS)
            ),
        }
    )


async def h_profiles_permission_mode(request: web.Request) -> web.Response:
    """Save a shared default or a profile override, then apply that scope.

    Without ``profile``, update the shared declaration and converge all Claude
    profiles, preserving their overrides. With ``profile``, update and apply
    only that existing Claude profile. A null/empty mode removes the scoped
    declaration: profiles resume the shared default; shared resumes the
    packaged default. Both paths use the same planner as ``claunch apply``.
    """
    body = await _json_body(request)
    target_profile = None
    if "profile" in body:
        name = body["profile"]
        if not isinstance(name, str) or not name.strip():
            return json_error(400, "profile must be a non-empty profile name")
        try:
            target_profile = profile_mod.require(name)
            if target_profile.name not in {p.name for p in profile_mod.list_all()}:
                return json_error(400, "profile must name an existing profile")
            if lineage.effective_harness(target_profile) != harness_registry.CLAUDE_HARNESS:
                return json_error(400, "permission mode is only available for Claude Code profiles")
        except (profile_mod.ProfileError, lineage.LineageError) as exc:
            return json_error(400, str(exc))
    if "mode" not in body:
        return json_error(400, "mode is required; use null to restore the default")
    raw = body.get("mode")
    declared = str(raw).strip() if raw is not None else ""
    if declared and not settings.is_permission_mode(declared):
        return json_error(
            400,
            f"unknown permission mode {declared!r} (known: "
            f"{', '.join(settings.PERMISSION_MODES)})",
        )
    if target_profile is not None:
        store.set_profile_setting(target_profile.name, PERMISSION_MODE_KEY, declared or None)
    elif declared:
        plugins.set_shared_setting(PERMISSION_MODE_KEY, declared)
    else:
        # Undeclaring pops the key. Setting it to ``None`` would be a
        # different act: the store would keep the key and the convergence
        # would write ``"defaultMode": null`` into every profile -- a value
        # Claude Code ignores, so the mode would fall back to asking while
        # the page reported a value nobody chose.
        plugins.unset_shared_setting(PERMISSION_MODE_KEY)
    targets = [target_profile] if target_profile is not None else _converge_profiles()
    results = await asyncio.to_thread(plugins.apply_all, targets)
    failed = [
        {"profile": result.profile, "reason": plugins.error_line(error)}
        for result in results
        for _action, error in result.failed
    ]
    return json_response(
        {
            "key": PERMISSION_MODE_KEY,
            # What the declaration reads now. Null means "nobody declared one",
            # not "no value in force" -- ``target`` is what is in force.
            "profile": target_profile.name if target_profile is not None else None,
            "declared": declared or None,
            "target": (
                store.effective_profile_settings(target_profile.name)
                if target_profile is not None else store.effective_shared_settings()
            ).get(PERMISSION_MODE_KEY),
            "converged": [r.profile for r in results if r.changed],
            "unchanged": [r.profile for r in results if not r.changed and r.ok],
            "failed": failed,
        }
    )


async def h_profiles_reasoning_effort(request: web.Request) -> web.Response:
    """Declare (or, with ``effort: null``, undeclare) one profile's default effort.

    Writes ``profiles.<profile>.reasoning_effort`` and nothing else. Every
    harness that translates the field applies it at its next launch (Claude
    reads ``CLAUDE_CODE_EFFORT_LEVEL``, Codex ``-c model_reasoning_effort``,
    Pi ``--thinking`` plus ``defaultThinkingLevel``); a session already
    running keeps the effort it started with, and an effort chosen when a
    session was created wins over this default for that session. Undeclaring
    removes the key, so the provider's value -- or the harness's own default
    when no layer sets one -- decides again.

    Only the neutral spec's levels are accepted: they are the ones every
    translator carries without lossy mapping, so a value written here can
    never make a launch of any harness invalid.
    """
    body = await _json_body(request)
    name = body.get("profile")
    if not isinstance(name, str) or not name.strip():
        return json_error(400, "profile must be a non-empty profile name")
    doc = store.load()
    try:
        target = profile_mod.require(name)
        if target.name not in {p.name for p in profile_mod.list_all()}:
            return json_error(400, "profile must name an existing profile")
        # Resolved before the write: a profile whose chain selects no harness
        # cannot report what the value would apply to, and writing a key into
        # it would leave the page claiming a change it cannot describe.
        harness_name = lineage.effective_harness(target, doc)
    except (profile_mod.ProfileError, lineage.LineageError) as exc:
        return json_error(400, str(exc))
    if "effort" not in body:
        return json_error(400, "effort is required; use null to restore the default")
    raw = body.get("effort")
    declared = str(raw).strip() if raw is not None else ""
    if declared and declared not in provider_spec.REASONING_EFFORTS:
        return json_error(
            400,
            f"unknown reasoning effort {declared!r} (known: "
            f"{', '.join(provider_spec.REASONING_EFFORTS)})",
        )
    store.set_profile_field(target.name, "reasoning_effort", declared or None)
    # The listing the form reads is answered from the daemon's profile facts;
    # a write here is a person waiting to see the new value.
    request.app["profile_facts"].invalidate()
    doc = store.load()
    row = _EffortSource(target, doc).row(harness_name)
    return json_response(
        {
            "profile": target.name,
            # What the profile's own entry reads now; null means the
            # declaration is gone, not that launches apply no effort.
            "declared": declared or None,
            **row,
        }
    )


async def h_install_overview(request: web.Request) -> web.Response:
    """Every install command this machine can run, each previewed as a dry run.

    Counts and pending paths per target (see :func:`install_plan.overview`);
    nothing is written. File reads across every profile, so off the loop.
    """
    return json_response(await asyncio.to_thread(install_plan.overview))


async def h_install_plan(request: web.Request) -> web.Response:
    """One target's dry run in full: every file, its before/after text, the
    lines the CLI would print and the effect of each kind of write."""
    target = str(request.query.get("target") or "").strip()
    if not target:
        return json_error(400, "target is required")
    try:
        return json_response(await asyncio.to_thread(install_plan.plan, target))
    except install_plan.TargetError as exc:
        return json_error(404, str(exc))


async def h_install_apply(request: web.Request) -> web.Response:
    """Run one install target for real, from the daemon rather than a shell.

    ``{"target": <id>}``, the ids ``GET /api/install`` lists. The answer
    carries the dry run taken just before (what it was about to change) and
    the lines the run printed -- the same lines the CLI command prints.
    """
    body = await _json_body(request)
    target = str(body.get("target") or "").strip()
    if not target:
        return json_error(400, "target is required")
    try:
        result = await asyncio.to_thread(install_plan.apply, target)
    except install_plan.TargetError as exc:
        return json_error(404, str(exc))
    except (OSError, ProfileError) as exc:
        return json_error(500, f"install failed: {exc}")
    log.info("install target %s applied from the web", target)
    return json_response(result)


async def h_metering(request: web.Request) -> web.Response:
    """Throughput records from the metering shim (see ``metering``).

    ``?session=<name>`` narrows to one session and adds its summary (the
    same object the session list carries as ``tps``); ``?limit=N`` caps the
    record count (default 20). File reads, so off the loop.
    """
    session = str(request.query.get("session") or "").strip() or None
    try:
        limit = max(0, min(500, int(request.query.get("limit") or 20)))
    except ValueError:
        return json_error(400, "limit must be an integer")

    def read() -> dict:
        if session:
            records = metering.recent(session, limit=limit)
            summary = metering.session_summary(session)
        else:
            records = metering.load(limit=limit)
            summary = metering.summarize(metering.load())
        return {
            "session": session,
            "enabled": metering.enabled(),
            "summary": summary,
            "records": records,
        }

    return json_response(await asyncio.to_thread(read))


async def h_metering_live(request: web.Request) -> web.Response:
    """What a session's backend is doing right now (``metering.live_summary``).

    ``?session=<name>`` is required. Answers ``{"session", "live"}`` with
    ``live`` null when the session has no live file (never went through a
    shim of this build). Polled about twice a second by the page while the
    session's terminal is on screen, so it reads only that session's files.
    """
    session = str(request.query.get("session") or "").strip()
    if not session:
        return json_error(400, "session is required")
    # Every session's live files, not only this one's: ``parallel`` needs the
    # other sessions on the same shim (claunch-b28pp). The listing re-reads
    # only the files that changed since the last poll.
    live = await asyncio.to_thread(
        lambda: metering.live_summary(session, peers=metering.live_index())
    )
    return json_response({"session": session, "live": live})


async def h_usage(request: web.Request) -> web.Response:
    """Return subscription usage for a profile selector.

    Usage providers perform network and subprocess I/O. Run them in a worker
    thread so one slow account endpoint cannot block the event loop. Dashboard
    page-entry reads opt into the profile usage cooldown with ``refresh=auto``;
    an unqualified or ``refresh=manual`` request fetches immediately.
    """
    selector = str(request.query.get("profile") or "").strip()
    if not selector:
        return json_error(400, "profile is required")
    manual = request.query.get("refresh") != "auto"
    try:
        payload, cached, updated_at = await asyncio.to_thread(
            profile_usage.fetch, selector, manual=manual
        )
    except (
        profile_mod.ProfileError,
        usage.UsageError,
        credentials.CredentialsError,
    ) as exc:
        return json_error(400, str(exc))
    # The cache facts ride in the body as well as the headers: a dashboard
    # read that goes through /api/batch gets the body only. ``next_at`` is
    # when the daemon's clock reads this key again (daemon/usage_clock.py).
    return json_response(
        {
            **payload,
            "cached": cached,
            "updated_at": updated_at,
            "next_at": updated_at + profile_usage.PERIOD_SECONDS,
        },
        headers={
            "X-Usage-Cached": "true" if cached else "false",
            "X-Usage-Updated-At": str(updated_at),
        },
    )


async def h_usage_targets(request: web.Request) -> web.Response:
    """List the (profile, provider) pairs the usage page shows.

    One row per profile (``profile_usage.targets``): its provider, the
    harness that reads the quota and whether a reader applies. Read from
    configuration only, so the page can draw every row before any account
    is asked.
    """
    rows = await asyncio.to_thread(profile_usage.targets)
    history = await asyncio.to_thread(usage_history.total)
    return json_response(
        {"targets": rows, "period_s": profile_usage.PERIOD_SECONDS, "history": history}
    )


async def h_usage_keys(request: web.Request) -> web.Response:
    """What the selected profile's credentials report, for the create form.

    One read for the Runs-as section (claunch-yx2bd): the profile's own
    subscription usage, the key pool a launch of it selects from with each
    key's own usage where the reader can tell keys apart, the key the next
    launch would take, and the strategies that can be set.

    ``profile`` is a selector as the form writes it. ``refresh=auto`` (the
    form's page-entry read) answers from the cache and reads only accounts
    whose period has run out; any other value forces the provider read — the
    same convention as ``/api/usage``. Tokens stay masked: the daemon reads
    each key itself and this answer never carries a plaintext one.
    """
    selector = str(request.query.get("profile") or "").strip()
    if not selector:
        return json_error(400, "profile is required")
    manual = request.query.get("refresh") != "auto"
    try:
        prof = profile_mod.require_selector(selector)
    except profile_mod.ProfileError as exc:
        return json_error(400, str(exc))
    try:
        payload = await asyncio.to_thread(_credential_preview, prof, selector, manual)
    except (profile_keys.KeysError, credentials.CredentialsError) as exc:
        # Same rule as h_profile_keys: an unreadable pool is an error, not an
        # empty one.
        return json_error(409, str(exc))
    return json_response(payload)


def _credential_preview(prof, selector: str, manual: bool) -> dict:
    """The create form's Runs-as facts about ``prof`` (blocking; worker thread).

    Reads at most one account per key that is not already cached, and this
    read writes nothing: opening the form must not consume a rotation or a
    random draw (claunch-i985h).

    Three decisions worth naming:

    - the profile's own reading answers for the key currently in its token
      file, so that key is skipped in the per-key pass rather than read twice;
    - every strategy now names a key. A usage strategy is compared on the
      numbers this read already collected (``peek(readings=…)``), so naming
      its pick costs no account read -- but the launch reads the accounts
      again, which is why that answer is marked ``exact: False``. A random
      pool names the draw it stored; a random pool with no stored draw is the
      one case that cannot promise anything, and says so;
    - a failed key read is a row with an error, never a failed request: a
      form that cannot read one key still shows the others.
    """
    view = profile_keys.view(prof)
    keys = list(view.get("keys") or [])
    strategy = view.get("strategy")
    current = next((key for key in keys if key.get("current")), None)

    body = None
    usage_error = None
    try:
        body, cached, updated_at = profile_usage.fetch(selector, manual=manual)
        body = {
            "source": body.get("source"),
            "windows": body.get("windows") or [],
            "cached": cached,
            "updated_at": updated_at,
            "next_at": updated_at + profile_usage.PERIOD_SECONDS,
            # The account's month split by API key and the daemon's reason
            # for an empty one: the profile usage card draws both under the
            # total (:func:`keyRows`), so a body rebuilt without them makes a
            # Fireworks account claim it did not break its spend down
            # (claunch-feb3f review). They are already in the fetch answer.
            "api_keys": body.get("api_keys") or [],
            "api_keys_note": body.get("api_keys_note"),
        }
    except (usage.UsageError, credentials.CredentialsError) as exc:
        usage_error = str(exc)

    # The key in the token file is what the profile's own read just asked
    # about — unless that read failed, in which case it is measured with the
    # rest rather than left blank.
    skip = [current["id"]] if (current and body is not None) else []
    try:
        readings = profile_usage.key_usage(selector, manual=manual, skip=skip)
    except (usage.UsageError, credentials.CredentialsError) as exc:
        readings = {"keys": {}, "unmeasurable": str(exc)}

    # Peak utilization per key, from the readings this answer already carries:
    # the same number ``usage.utilization_for_token`` returns at launch
    # (max over the reading's windows). ``None`` means "this key cannot be
    # compared", which the usage strategies skip rather than score as zero.
    # A key any of whose windows is spent is ``None`` here too: the launch
    # leaves that key out of its pick (``usage.health_for_report``), so naming
    # it as "next launch takes" would point at a key the launch cannot take
    # (claunch-hego3).
    peaks: Dict[str, Optional[float]] = {}
    for key in keys:
        reading = readings.get("keys", {}).get(key["id"])
        if reading is None and key.get("current") and body is not None:
            reading = {"windows": body["windows"]}
        health = usage.health_for_rows((reading or {}).get("windows") or [])
        peaks[key["id"]] = (
            health.peak if health is not None and health.usable else None
        )

    next_key = None
    next_unknown = None
    if view.get("pooled"):
        try:
            selection = profile_keys.peek(prof, readings=peaks)
        except (profile_keys.KeysError, credentials.CredentialsError):
            selection = None
        if selection is None:
            next_unknown = "the daemon could not read this pool's selection"
        elif selection.exact or strategy in profile_keys.MEASURING_STRATEGIES:
            next_key = {
                "key_id": selection.key.id,
                "strategy": selection.strategy,
                "fallback": selection.fallback,
                # A usage strategy re-reads every account at launch, so the
                # key named here is this read's answer and may move before the
                # launch picks. Every other strategy stores its pick.
                "exact": selection.exact,
            }
        elif strategy == "random":
            next_unknown = (
                "random has not drawn a key for this pool yet — roll to draw "
                "the key the next launch takes"
            )
        else:
            next_unknown = f"{strategy} picks at launch"

    rows = []
    for key in keys:
        row = dict(key)
        row["next"] = bool(next_key and next_key["key_id"] == key["id"])
        reading = readings.get("keys", {}).get(key["id"])
        if reading is None and key.get("current") and body is not None:
            reading = {
                "key_id": key["id"],
                "windows": body["windows"],
                "source": body["source"],
                "updated_at": body["updated_at"],
                "error": None,
            }
        row["usage"] = reading
        rows.append(row)

    return {
        "profile": prof.name,
        "owner": view.get("owner"),
        "pooled": bool(view.get("pooled")),
        "strategy": strategy,
        "strategies": list(profile_keys.STRATEGIES),
        "pick": view.get("pick"),
        "next": next_key,
        "next_unknown": next_unknown,
        "unmeasurable": readings.get("unmeasurable"),
        "keys": rows,
        "usage": body,
        "usage_error": usage_error,
    }


async def h_usage_history(request: web.Request) -> web.Response:
    """The usage samples of one key and what its file weighs.

    ``key`` is a ``key`` of ``/api/usage/targets``; ``since`` (epoch
    seconds) keeps the samples at or after it. A sample is the time and each
    window's utilization, reset and dollar amounts (a Fireworks account
    reports spend and credit in dollars, claunch-f5w4x.5); the rest of the
    reading stays in the file (``usage_history``, claunch-f5w4x.3).
    """
    key = str(request.query.get("key") or "").strip()
    if not key:
        return json_error(400, "key is required")
    since = None
    if request.query.get("since"):
        try:
            since = float(request.query["since"])
        except ValueError:
            return json_error(400, "since must be epoch seconds")

    def read() -> dict:
        samples = [
            {
                "at": row["at"],
                "windows": [
                    {
                        "name": w.get("name"),
                        "utilization": w.get("utilization"),
                        "resets_at": w.get("resets_at"),
                        **{
                            field: w[field]
                            for field in ("used_dollars", "limit_dollars", "remaining_dollars")
                            if w.get(field) is not None
                        },
                    }
                    for w in row.get("windows") or []
                    if isinstance(w, dict)
                ],
            }
            for row in usage_history.read(key, since=since)
        ]
        stats = usage_history.stats(key, period=profile_usage.PERIOD_SECONDS)
        return {"key": key, "samples": samples, "stats": stats}

    return json_response(await asyncio.to_thread(read))


async def h_borrow_options(request: web.Request) -> web.Response:
    """Validated base-profile lenders for one runtime profile selector.

    The response includes the runtime's base profile.  A spawn uses that
    explicit lender to replace authentication inherited from its parent;
    creation and reborrow clients have a separate own-profile authentication
    choice and collapse the duplicate there.

    Answered from the daemon's profile facts (``daemon/profile_facts.py``):
    the lender matrix is validated once per refresh interval, not once per
    panel (claunch-89eom). ``refresh=1`` rebuilds that row now -- the manual
    path for a person who just replaced a token.
    """
    selector = str(request.query.get("profile") or "").strip()
    if not selector:
        return json_error(400, "query parameter 'profile' is required")
    try:
        # The existence check stays in the request: an unknown profile is a
        # 400 about this request, not a build error to keep in the snapshot.
        profile_mod.require_selector(selector)
        manual = str(request.query.get("refresh") or "").lower() in (
            "1", "true", "yes", "manual",
        )
        payload = await asyncio.to_thread(
            request.app["profile_facts"].borrow_options, selector, refresh=manual
        )
    except (ProfileError, lineage.LineageError) as exc:
        return json_error(400, str(exc))
    return json_response(payload)


async def h_harnesses(request: web.Request) -> web.Response:
    """The declared harnesses, each with whether this machine can run it.

    ``available`` is reported rather than filtered on: a harness claunch knows
    about but the machine has not installed is a *different* thing from one
    claunch does not know about. Session forms do not use this as a selector;
    they project the harness already configured on their selected profile.

    Both the registry and the name order come from the daemon's profile facts.
    They used to be rebuilt inside the comprehension below -- one config read
    and one merge per declared harness, per request (claunch-89eom).
    """
    facts = request.app["profile_facts"].facts()
    return json_response(
        {
            "harnesses": [
                facts.registry[name].to_dict() for name in facts.harness_names
            ]
        }
    )


async def h_harness_models_save(request: web.Request) -> web.Response:
    """Edit only a harness's model choices; null restores its declaration."""
    name = request.match_info["name"]
    body = await _json_body(request)
    if "models" not in body:
        return json_error(400, "models is required (null restores defaults)")
    try:
        models = (
            None if body["models"] is None
            else harness_registry.validate_model_choices(body["models"])
        )

        def mutate(doc: dict) -> None:
            if harness_registry.get(name, doc) is None:
                raise KeyError(name)
            section = doc.get("model_choices", {})
            if not isinstance(section, dict):
                raise ValueError("model_choices must be a mapping; repair the config first")
            if models is None:
                section.pop(name, None)
            else:
                section[name] = models
            if section:
                doc["model_choices"] = section
            else:
                doc.pop("model_choices", None)

        saved = store.update(mutate)
        # The harness registry merged from this document is part of the
        # profile facts every listing and borrow verdict is answered from.
        request.app["profile_facts"].invalidate()
    except KeyError:
        return json_error(404, f"unknown harness: {name}")
    except (harness_registry.HarnessConfigError, ValueError) as exc:
        return json_error(400, str(exc))
    except store.StoreError as exc:
        return json_error(500, str(exc))
    return json_response({"harness": harness_registry.get(name, saved).to_dict()})


async def h_projects(request: web.Request) -> web.Response:
    """The projects meshes and sessions are filed under, for the pickers.

    Each carries its default workspace both as the registered *name* and as
    the resolved directory (``default_cwd``), so the create form can fill
    its directory field from a project choice without a second round trip.
    """
    return json_response({"projects": [p.to_dict() for p in projects.list_all()]})


async def h_project_add(request: web.Request) -> web.Response:
    """Create a project — the browser's ``claunch project add``.

    Idempotent like the CLI: an existing name with the same default
    workspace is returned as it is, and a different ``default_workspace``
    updates the setting. The workspace must already be registered, because
    a default that names nothing would send every session of the project
    nowhere.
    """
    body = await _json_body(request)
    ws = body.get("default_workspace")
    mesh_args, error = _project_mesh_arg(request, body)
    if error:
        return json_error(400, error)
    try:
        project = projects.add(
            str(body.get("name") or ""),
            default_workspace=None if ws is None else str(ws or ""),
            **mesh_args,
        )
    except projects.ProjectError as exc:
        return json_error(400, str(exc))
    return json_response({"project": project.to_dict()}, status=201)


def _project_mesh_arg(request: web.Request, body: dict) -> Tuple[dict, str]:
    """The ``default_mesh`` keyword a project write passes on, or an error.

    The body says it three ways, one per state the setting has
    (:mod:`claude_launcher.projects`): ``"default_mesh": "<name>"`` sets it,
    ``"default_mesh": null`` sets it to no mesh, and
    ``"default_mesh_unset": true`` drops it back to never-configured. Absent
    both keys, nothing is passed and the setting is left as it is. A name
    must be a mesh this daemon can resolve, for the same reason a default
    workspace must be registered.
    """
    unset = bool(body.get("default_mesh_unset"))
    if unset and "default_mesh" in body:
        return {}, "send either 'default_mesh' or 'default_mesh_unset', not both"
    if unset:
        return {"default_mesh": projects.UNSET}, ""
    if "default_mesh" not in body:
        return {}, ""
    value = body.get("default_mesh")
    if value is None or not str(value).strip():
        return {"default_mesh": None}, ""
    try:
        name = projects.check_mesh_name(value)
        _mesh_mgr(request).get(name)
    except projects.ProjectError as exc:
        return {}, str(exc)
    except MeshError as exc:
        return {}, str(exc)
    return {"default_mesh": name}, ""


async def h_project_update(request: web.Request) -> web.Response:
    """Change a project's defaults: ``default_workspace`` (null/"" clears it)
    and/or the default mesh (see :func:`_project_mesh_arg`)."""
    body = await _json_body(request)
    if not any(k in body for k in ("default_workspace", "default_mesh", "default_mesh_unset")):
        return json_error(
            400,
            "send 'default_workspace' (null clears it), 'default_mesh' "
            "(null = no mesh) or 'default_mesh_unset': true",
        )
    try:
        project = projects.require(request.match_info["name"])
    except projects.ProjectError as exc:
        return json_error(404, str(exc))
    mesh_args, error = _project_mesh_arg(request, body)
    if error:
        return json_error(400, error)
    ws = None
    if "default_workspace" in body:
        ws = str(body.get("default_workspace") or "")
    try:
        project = projects.add(project.name, default_workspace=ws, **mesh_args)
    except projects.ProjectError as exc:
        return json_error(400, str(exc))
    return json_response({"project": project.to_dict()})


async def h_project_remove(request: web.Request) -> web.Response:
    """Drop one project from the registry. Its sessions and meshes keep the
    name on their records and are neither killed nor moved."""
    try:
        removed = projects.remove(request.match_info["name"])
    except projects.ProjectError as exc:
        return json_error(404 if "no project named" in str(exc) else 400, str(exc))
    return json_response({"project": removed.to_dict()})


async def h_workspaces(request: web.Request) -> web.Response:
    """The directories a session may be spawned in, for the pickers."""
    return json_response(
        {"workspaces": [w.to_dict() for w in workspaces.list_all()]}
    )


async def h_git(request: web.Request) -> web.Response:
    """What a directory looks like to git: is it a repository, on what, and
    what checkouts are beside it.

    The pickers that offer a worktree need three facts about a directory, and
    all three are read where the directory *is* -- the ``spawn`` form is
    describing the parent's directory, which is the daemon's filesystem and
    not necessarily the asker's, and the same is true of every workspace in
    the create form. One endpoint rather than three, so a picker cannot show
    branches from one reading and worktrees from another.
    """
    cwd = cflow_state.resolve_cwd(request.query.get("cwd") or None)
    # Three git processes. Off the loop, because read inline they held every
    # terminal's output for the half-second a spawn form took to open (measured
    # at 450-800ms of loop stall per call on a busy checkout).
    info = await asyncio.to_thread(worktree_mod.info, cwd)
    return json_response({"cwd": cwd, **info})


async def h_commit(request: web.Request) -> web.Response:
    """One commit with its diff, for the dashboard's commit page.

    Query: ``sha`` and the repository it lives in, named one of two ways --
    ``session`` (the session whose directory's repository it is: every list
    of a session's commits has that name to hand) or ``cwd`` (a directory,
    for the surfaces that know a repository but no session). A ``cwd`` must
    belong to a repository the fleet already works in (a workspace's or a
    session's), so this endpoint cannot be pointed at an arbitrary directory
    on the daemon's machine. See :mod:`claude_launcher.commit_detail`.
    """
    sha = request.query.get("sha", "")
    name = request.query.get("session", "")
    manager: SessionManager = request.app["manager"]
    if name:
        try:
            cwd = _session_cwd(manager.get(name))
        except (ManagerError, KeyError):
            return json_error(404, f"no session named {name}")
        if not cwd:
            return json_error(400, f"session {name} has no directory")
    else:
        cwd = request.query.get("cwd", "")
        if not cwd:
            return json_error(400, "session or cwd is required")
        sessions = _worktree_sessions(manager)
        known = await asyncio.to_thread(
            lambda: {worktree_inventory._key(r) for r in _worktree_roots(sessions)}
        )
        root = await asyncio.to_thread(worktree_inventory.repo_roots, [cwd])
        if not root or worktree_inventory._key(root[0]) not in known:
            return json_error(404, "not a repository any workspace or session uses")
    try:
        detail = await asyncio.to_thread(commit_detail.read, cwd, sha)
    except commit_detail.CommitError as exc:
        return json_error(exc.status, str(exc))
    return json_response({"cwd": cwd, "session": name or None, **detail})


def _worktree_sessions(manager: "SessionManager") -> List[dict]:
    """Every session record reduced to what the worktree join reads."""
    out: List[dict] = []
    for session in manager.list():
        out.append({
            "name": session.sdef.name,
            "cwd": session.sdef.cwd or "",
            "category": session_mod.session_category(session),
            "status": session.status() if not session.exited else "exited",
            "created_at": session.created_at,
        })
    return out


def _worktree_roots(sessions: List[dict]) -> List[str]:
    return worktree_inventory.repo_roots(
        [w.path for w in workspaces.list_all()] + [s["cwd"] for s in sessions]
    )


async def h_worktrees(request: web.Request) -> web.Response:
    """The launcher worktrees of every repository the fleet has touched.

    Each carries its branch, whether that branch is merged into the trunk,
    when it was made, and the sessions whose directory is inside it -- the
    reading the web UI's Worktrees page is drawn from. See
    :mod:`claude_launcher.daemon.worktree_inventory` for the three states.
    """
    manager: SessionManager = request.app["manager"]
    sessions = _worktree_sessions(manager)
    answer = await asyncio.to_thread(
        lambda: worktree_inventory.inventory(_worktree_roots(sessions), sessions)
    )
    return json_response(answer)


async def h_worktree_changes(request: web.Request) -> web.Response:
    """Read changes only for a registered launcher checkout, on expansion."""
    path = request.query.get("path", "")
    if not path:
        return json_response({"error": "path is required"}, status=400)
    sessions = _worktree_sessions(request.app["manager"])

    def read():
        found = worktree_inventory.find(_worktree_roots(sessions), path)
        if found is None:
            return None
        return worktree_inventory.changes(path)

    try:
        files = await asyncio.to_thread(read)
    except worktree_mod.WorktreeError as exc:
        return json_response({"error": str(exc)}, status=500)
    if files is None:
        return json_response({"error": "워크트리를 찾을 수 없습니다"}, status=404)
    return json_response({"path": path, "files": files})


async def h_worktrees_remove(request: web.Request) -> web.Response:
    """Remove launcher worktrees, one or a batch; the branches stay.

    Body: ``{"paths": [...], "archive": false, "force": false}``.

    A checkout is refused while any session joined to it is not archived
    (running, paused or killed): such a session can come back into that
    directory. ``archive: true`` archives those sessions first -- ending the
    running ones, as the session archive route does -- and then removes the
    checkout. ``force`` discards modified and untracked files, which git
    otherwise refuses to delete.

    Partial results are reported rather than raised: one checkout that
    cannot go is no reason to keep the rest of a batch.
    """
    manager: SessionManager = request.app["manager"]
    try:
        body = await request.json()
    except Exception:
        return json_error(400, "body must be JSON")
    paths = body.get("paths") if isinstance(body, dict) else None
    if not isinstance(paths, list) or not paths or not all(
        isinstance(p, str) and p for p in paths
    ):
        return json_error(400, "'paths' must be a non-empty list of paths")
    archive = bool(body.get("archive"))
    force = bool(body.get("force"))
    removed: List[dict] = []
    failed: List[dict] = []
    archived: List[str] = []
    sessions = _worktree_sessions(manager)
    known = await asyncio.to_thread(
        lambda: worktree_inventory.index(_worktree_roots(sessions))
    )
    for path in paths:
        found = known.get(worktree_inventory.path_key(path))
        if found is None:
            failed.append({"path": path, "error": "not a launcher worktree"})
            continue
        root, _ = found
        live = [
            s for s in _worktree_sessions(manager)
            if s["category"] != session_mod.CATEGORY_ARCHIVED
            and s["cwd"] and worktree_inventory.inside(s["cwd"], path)
        ]
        if live and not archive:
            failed.append({
                "path": path,
                "error": "sessions that are not archived use this worktree",
                "sessions": [s["name"] for s in live],
            })
            continue
        name = ""
        try:
            for s in live:
                name = s["name"]
                session = manager.get(name)
                if session.exited:
                    manager.archive(name)
                else:
                    request.app["handoff"].forget(name)
                    request.app["beads"].winddowns.pop(name, None)
                    await manager.stop_and_archive(
                        name, by=actors.with_reason(
                            actors.from_request(request), "worktree-remove"))
                # Recorded per session as it lands, so a failure further
                # down the list still reports the ones already archived.
                archived.append(name)
        except Exception as exc:
            failed.append({
                "path": path, "error": f"archive of {name} failed: {exc}",
                "sessions": [name],
            })
            continue
        try:
            done = await asyncio.to_thread(
                worktree_inventory.remove, root, path, force=force
            )
        except (worktree_inventory.RemoveError, worktree_mod.WorktreeError) as exc:
            failed.append({"path": path, "error": str(exc)})
            continue
        removed.append(done)
    return json_response(
        {"removed": removed, "failed": failed, "archived": archived}
    )


async def h_workspace_add(request: web.Request) -> web.Response:
    """Register a directory — the browser's ``claunch workspace add``.

    Writable, where the create form's directory field deliberately is not, and
    the difference is not a contradiction but the whole shape of the feature:
    a free-text path is typed **once**, here, where it is checked against the
    filesystem before it is stored and the answer comes back immediately. What
    the registry removes is that same path being retyped at every spawn, where
    a typo surfaces late and blames the harness. Registering is the vouching
    step; it cannot happen without someone spelling a directory out.

    The path is resolved on the **daemon**, which is what a workspace means —
    a browser on another machine is describing the daemon's filesystem, not
    its own.
    """
    body = await _json_body(request)
    try:
        workspace = workspaces.add(
            str(body.get("path") or ""), str(body.get("name") or "") or None
        )
    except workspaces.WorkspaceError as exc:
        return json_error(400, str(exc))
    return json_response({"workspace": workspace.to_dict()}, status=201)


async def h_workspace_remove(request: web.Request) -> web.Response:
    """Unregister one workspace. The directory itself is never touched.

    Sessions already running in it are left alone too: their cwd was resolved
    when they spawned, so unregistering decides what may be spawned *next*,
    not what is running now.
    """
    try:
        removed = workspaces.remove(request.match_info["name"])
    except workspaces.WorkspaceError as exc:
        return json_error(404, str(exc))
    return json_response({"workspace": removed.to_dict()})


def _prompt_packs_doc() -> dict:
    """Everything the Settings ▸ Install card draws, in one read."""
    roleset = mesh_roles.resolve()
    return {
        "catalog": [p.to_dict() for p in prompt_packs.catalog()],
        "workspaces": [
            {**w.to_dict(), "packs": prompt_packs.workspace_rows(Path(w.path))}
            for w in workspaces.list_all()
        ],
        # The merged answer, and the config's own half of each setting so the
        # card can tell an operator's row from the package's.
        "role_packs": prompt_packs.role_packs(),
        "saved_role_packs": prompt_packs.saved_role_packs(),
        "default_role_packs": prompt_packs.DEFAULT_ROLE_PACKS,
        "default_packs": prompt_packs.default_packs(),
        # What the packs' own headers say, so the card can show which rows
        # the config overrode rather than what it computed.
        "shipped_default_packs": prompt_packs.shipped_default_packs(),
        "saved_default_packs": prompt_packs.saved_default_packs(),
        # Shown for install like any pack, kept out of the two settings.
        "on_demand_packs": prompt_packs.on_demand_ids(),
        "roles": sorted(roleset.roles),
    }


async def h_prompt_packs(request: web.Request) -> web.Response:
    """Shipped packs, what each workspace holds, and the two settings."""
    return json_response(await asyncio.to_thread(_prompt_packs_doc))


async def h_prompt_packs_offer(request: web.Request) -> web.Response:
    """What the create form offers for one directory.

    The packs installed in the workspace that owns ``cwd`` (none when no
    workspace does), which of them start ticked, and the role → pack mapping
    so the form can lock the ones a chosen role or subrole requires.
    ``shipped`` is the package catalog: the form offers those the workspace
    has not installed as boxes too, and one that is ticked or required goes in
    as the shipped copy (prompt_packs.pack_copy), named as such.
    An on-demand pack (prompt_packs.ON_DEMAND) is in neither list: it is
    never part of an opening, so the form has nothing to offer for it.
    """
    cwd = cflow_state.resolve_cwd(request.query.get("cwd") or None)
    owner = workspaces.owning(str(cwd))
    root = Path(owner.path) if owner is not None else None
    packs = (
        [p.to_dict() for p in prompt_packs.installed(root)
         if not prompt_packs.is_on_demand(p.id, root)]
        if root is not None else []
    )
    return json_response({
        "cwd": str(cwd),
        "workspace": owner.to_dict() if owner is not None else None,
        "packs": packs,
        # Ticked on every opening of the form, installed or not. The
        # workspace's copies are read too: one whose header states
        # ``check_default`` overrides the shipped answer for its id.
        "default_packs": prompt_packs.default_packs(workspace=root),
        "role_packs": prompt_packs.role_packs(),
        "shipped": [p.to_dict() for p in prompt_packs.catalog()
                    if not p.on_demand],
        # This daemon's own prompt, null when it has none: the form draws it
        # first and ticked, and sends daemon_prompt: false when unticked.
        "daemon_prompt": daemon_prompt.offer(),
    })


async def h_prompt_packs_text(request: web.Request) -> web.Response:
    """One pack's text as a session created in ``cwd`` would be given it.

    The create form's preview: the workspace's copy when installed (edits
    included), else claunch's, with where it came from
    (prompt_packs.preview). 404 for an id that is neither.
    """
    pack_id = request.query.get("id") or ""
    cwd = cflow_state.resolve_cwd(request.query.get("cwd") or None)
    owner = workspaces.owning(str(cwd))
    try:
        doc = await asyncio.to_thread(
            prompt_packs.preview,
            Path(owner.path) if owner is not None else None,
            pack_id,
        )
    except prompt_packs.PackError as exc:
        return json_error(404, str(exc))
    doc["workspace"] = owner.to_dict() if owner is not None else None
    return json_response(doc)


async def h_daemon_prompt_get(request: web.Request) -> web.Response:
    """This daemon's own prompt: where it lives, what it says."""
    return json_response(await asyncio.to_thread(daemon_prompt.read))


async def h_daemon_prompt_put(request: web.Request) -> web.Response:
    """Replace this daemon's prompt (``text``; empty turns it off).

    ``by`` names the writer for the log beside the file -- the MCP tool sends
    the calling session, Settings sends nothing and is logged as the web UI.
    """
    body = await _json_body(request)
    by = str(body.get("by") or "web")
    try:
        doc = await asyncio.to_thread(
            daemon_prompt.write, body.get("text", ""), by=by
        )
    except daemon_prompt.DaemonPromptError as exc:
        return json_error(400, str(exc))
    return json_response(doc)


def _pack_target(body: dict):
    ws = workspaces.find(str(body.get("workspace") or ""))
    if ws is None:
        raise prompt_packs.PackError(
            f"no registered workspace {body.get('workspace')!r}"
        )
    return Path(ws.path), str(body.get("pack") or "")


async def h_prompt_packs_install(request: web.Request) -> web.Response:
    """Copy a shipped pack into a workspace (``force`` over an edited copy)."""
    body = await _json_body(request)
    try:
        root, pack_id = _pack_target(body)
        before = prompt_packs.install(root, pack_id, force=body.get("force") is True)
    except prompt_packs.PackError as exc:
        return json_error(400, str(exc))
    return json_response({"pack": pack_id, "was": before, **_prompt_packs_doc()})


async def h_prompt_packs_install_all(request: web.Request) -> web.Response:
    """Install all shipped packs in one registered workspace, keeping edits."""
    body = await _json_body(request)
    try:
        root, _ = _pack_target(body)
    except prompt_packs.PackError as exc:
        return json_error(400, str(exc))
    results = await asyncio.to_thread(prompt_packs.install_all, root)
    return json_response({"batch": results, **await asyncio.to_thread(_prompt_packs_doc)})


async def h_prompt_packs_remove(request: web.Request) -> web.Response:
    """Delete a workspace's copy (``force`` for an edited or local one)."""
    body = await _json_body(request)
    try:
        root, pack_id = _pack_target(body)
        before = prompt_packs.remove(root, pack_id, force=body.get("force") is True)
    except prompt_packs.PackError as exc:
        return json_error(400, str(exc))
    return json_response({"pack": pack_id, "was": before, **_prompt_packs_doc()})


async def h_prompt_packs_role_packs(request: web.Request) -> web.Response:
    """Save the role → required packs overrides and/or the default-pack ones.

    Each key is optional; ``null`` clears that setting, so its answers come
    from the defaults again. Both settings override item by item -- the rows
    or packs the request names, and nothing else -- so an unmentioned role
    keeps the package's packs and an unmentioned pack keeps its header's
    ``check_default``. ``default_packs`` takes ``{pack id: bool}`` (one
    statement per pack) or a list of ids (the ticked set, with the packs it
    leaves out stated false).
    """
    body = await _json_body(request)
    if "role_packs" not in body and "default_packs" not in body:
        return json_error(400, "send role_packs and/or default_packs")
    try:
        # Both checked before either is written, so a bad half saves nothing.
        if body.get("role_packs") is not None:
            prompt_packs.clean_role_packs(body["role_packs"])
        stated = body.get("default_packs")
        if isinstance(stated, dict):
            for pack_id, value in stated.items():
                if prompt_packs.as_bool(value) is None:
                    raise prompt_packs.PackError(
                        f"{pack_id}: check_default must be true or false")
                prompt_packs.check_offerable(
                    [prompt_packs.check_id(str(pack_id))], "a default pack")
        elif isinstance(stated, list):
            prompt_packs.check_offerable(
                [prompt_packs.check_id(str(i)) for i in stated],
                "a default pack",
            )
        if "role_packs" in body:
            prompt_packs.set_role_packs(body["role_packs"])
        if "default_packs" in body:
            prompt_packs.set_default_packs(body["default_packs"])
    except prompt_packs.PackError as exc:
        return json_error(400, str(exc))
    return json_response(_prompt_packs_doc())


#: The ``llm`` block fields the Settings page may write. ``params`` is left
#: out on purpose: it is a free map of extra chat/completions fields, which a
#: text box cannot validate and which nothing in the UI reads back.
LLM_EDITABLE = frozenset(
    {"profile", "model", "endpoint", "api_key", "key_id", "max_tokens",
     "presets", "preset"}
)
#: Upper bound for the completion budget a form may save. The endpoint's own
#: limit is the real one; this only keeps a typo (a pasted model id, a stray
#: zero) from being written as a number the call then spends a minute failing
#: on.
LLM_MAX_TOKENS_CEILING = 1_000_000


def _llm_profile_rows(doc: dict) -> List[dict]:
    """Every on-disk profile the briefing could call, with what it resolves to.

    Profiles whose provider names no OpenAI-compatible endpoint are left out
    rather than offered and refused on save: the reason belongs to the
    provider, and this list is a picker, not a diagnosis. The one profile
    that *is* configured is reported separately (``error`` below), so a
    hand-edited name that cannot serve still says why.
    """
    rows: List[dict] = []
    for prof in profile_mod.list_all():
        try:
            backend = briefing.profile_backend(prof.name, doc)
        except briefing.BriefingError:
            continue
        row = {
            "name": prof.name,
            "endpoint": backend.endpoint,
            "models": list(backend.models),
            "has_key": bool(backend.api_key),
        }
        # The profile's key pool, for the card's key picker: ids, labels and
        # masks only — a token never crosses to the browser. A pool that
        # cannot be read is a row error, not a failed settings payload.
        try:
            pool = profile_keys.view(prof)
        except profile_keys.KeysError as exc:
            row["keys"] = []
            row["keys_error"] = str(exc)
        else:
            if pool.get("pooled"):
                row["keys"] = [
                    {
                        "id": k["id"],
                        "label": k["label"],
                        "masked": k["masked"],
                        "current": k["current"],
                    }
                    for k in pool.get("keys") or []
                ]
        rows.append(row)
    return rows


def _llm_settings_payload(doc: Optional[dict] = None) -> dict:
    """What the Settings card draws, and what a save answers with.

    Two layers, deliberately both: ``profile``/``model``/``endpoint`` are the
    block as *written* (what the form's fields hold), ``resolved`` is what a
    call would actually use after a profile is applied. A card showing only
    the second could not tell a typed endpoint from an inherited one; one
    showing only the first could not show that a profile supplies the key.

    No secret crosses this boundary. The key itself is never returned —
    ``api_key_set`` says the block holds one, ``resolved.has_key`` says a
    call would have one (from the block or from the profile).
    """
    doc = store.load() if doc is None else doc
    block = doc.get("llm")
    if not isinstance(block, dict):
        block = {}
    cfg = briefing.llm_config(doc)
    error = ""
    if cfg["profile"]:
        # The pin the active source wrote, so a stale one (the key was
        # removed from the pool) is reported here instead of leaving the
        # feature silently off: llm_config blanks the backend on the same
        # error, and resolving without the pin would succeed and say nothing.
        written_pin = str(block.get("key_id") or "").strip()
        if cfg["preset"]:
            written_pin = next(
                (
                    p.get("key_id", "")
                    for p in briefing.presets(doc)
                    if p["id"] == cfg["preset"]
                ),
                "",
            )
        try:
            briefing.profile_backend(cfg["profile"], doc, key_id=written_pin)
        except briefing.BriefingError as exc:
            error = str(exc)
    presets = briefing.presets_for_display(doc)
    active = cfg["preset"]
    # ``cfg["preset"]`` is already filtered — it is ``""`` for a pointer that
    # names no saved preset, which is exactly the case the card has to report.
    # The name of a pointer that was deleted or hand-renamed is still in the
    # block, so read that: the card shows both it and the fields the call
    # actually falls back to, and the next save does not clear it in silence.
    wanted = str(block.get("preset") or "").strip()
    if wanted and not active:
        error = error or (
            f"active preset {wanted!r} is not saved — the call uses the "
            "fields below"
        )
    return {
        "preset": active,
        # The block's own four fields, regardless of the active preset: the
        # card binds its inputs to whichever set is in play, and the payload
        # has to carry both or a preset could not be edited without the
        # direct form being overwritten on the way back.
        "profile": str(block.get("profile") or "").strip(),
        "model": str(block.get("model") or "").strip(),
        "endpoint": str(block.get("endpoint") or "").strip(),
        # The block's own key pin (a preset's pin rides its row): the card
        # preselects the key picker from it. An id, never a secret.
        "key_id": str(block.get("key_id") or "").strip(),
        "max_tokens": cfg["max_tokens"],
        "api_key_set": bool(str(block.get("api_key") or "").strip()),
        "configured": briefing.llm_configured(cfg),
        "resolved": {
            "endpoint": cfg["endpoint"],
            "model": cfg["model"],
            "has_key": bool(cfg["api_key"]),
            # The pool key the call authenticates with, when the profile
            # holds a pool and the key could be named ("" otherwise).
            "key_id": cfg.get("key_id", ""),
            # The provider the endpoint belongs to, when a profile supplies
            # it: its declared request-header rules go out on the call
            # (briefing.briefing_request_headers), and a card that cannot say
            # which provider is in play cannot explain a 400 from it.
            "provider": cfg.get("provider", ""),
        },
        "error": error,
        "profiles": _llm_profile_rows(doc),
        "presets": presets,
        "max_presets": briefing.MAX_PRESETS,
        "preset_name_re": briefing.PRESET_ID_RE.pattern,
    }


def _llm_block_update(body: dict, doc: dict) -> dict:
    """Validate a save and return the ``llm`` block it would write.

    ``api_key`` follows the convention the search settings set: an empty
    string keeps the stored secret (a password field arrives blank on every
    reload), and ``null`` is the explicit "remove it" — without that, a key
    typed for a backend nobody calls any more would sit in the file with no
    way to take it out from the page that put it there. Saving a profile is
    one such moment, and the card says so itself: it sends ``""`` for the
    endpoint and ``null`` for the key, because the profile now supplies both
    and the pair left behind describes whatever was typed in before.
    """
    if not isinstance(body, dict) or set(body) - LLM_EDITABLE:
        raise ValueError("unsupported briefing llm setting")
    block = dict(doc.get("llm") if isinstance(doc.get("llm"), dict) else {})
    # ``presets`` and ``preset`` are handled first: the active pointer is
    # checked against the list this same save would store, not the one on
    # disk, so a card that adds a preset and selects it lands in one request.
    submitted = None
    if "presets" in body:
        submitted = briefing.check_preset_list(body["presets"])
        # Each preset's ``api_key`` follows the same convention as the block's
        # own: a value stores it, ``null`` removes it, and blank or absent
        # keeps what is stored under that preset id. The "keep" case is the
        # common one, not an edge: the card's password boxes arrive blank on
        # every render, so a save of any other field would otherwise wipe
        # every preset's secret.
        stored = {p["id"]: p for p in briefing.presets(doc)}
        by_id: dict = {}
        for item in body["presets"]:
            if isinstance(item, dict):
                by_id.setdefault(str(item.get("id") or "").strip(), item)
        for row in submitted:
            item = by_id.get(row["id"], {})
            if "api_key" in item and item["api_key"] is None:
                continue  # explicit removal; check_preset_list already dropped it
            if row.get("api_key"):
                continue  # a typed key won
            # blank or absent: keep this preset's stored secret. A renamed row
            # says which name to inherit from — the card's Name box edits the
            # id in place, and the secret is filed under the id it was saved
            # as, so looking only at the new name would drop it (and take the
            # briefing's credentials with it).
            previous = str(item.get("previous_id") or "").strip()
            for name in (row["id"], previous):
                if name and stored.get(name, {}).get("api_key"):
                    row["api_key"] = stored[name]["api_key"]
                    break
        block["presets"] = submitted
    if "preset" in body:
        pointer = body["preset"]
        if pointer is None:
            block.pop("preset", None)
        elif not isinstance(pointer, str):
            raise ValueError("preset must be text")
        else:
            pointer = pointer.strip()
            if not pointer:
                block.pop("preset", None)
            else:
                known = submitted
                if known is None:
                    known = [{"id": p["id"]} for p in briefing.presets(doc)]
                if not any(p["id"] == pointer for p in known):
                    raise ValueError(
                        f"preset {pointer!r} is not one of the saved presets"
                    )
                block["preset"] = pointer
    for key, value in body.items():
        if key in ("presets", "preset"):
            continue
        if key == "max_tokens":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError("max_tokens must be a whole number")
            if value < 1 or value > LLM_MAX_TOKENS_CEILING:
                raise ValueError(
                    f"max_tokens must be between 1 and {LLM_MAX_TOKENS_CEILING}"
                )
            block["max_tokens"] = value
            continue
        if key == "api_key" and value is None:
            block.pop("api_key", None)
            continue
        if not isinstance(value, str):
            raise ValueError(f"{key} must be text")
        value = value.strip()
        if key == "api_key":
            if not value:
                continue  # a blank password field preserves the saved secret
            block["api_key"] = value
            continue
        if key == "profile" and value:
            # A name the picker did not offer is still checked, because this
            # endpoint is also how a script saves: an unknown profile would
            # otherwise turn the feature off with nothing said.
            try:
                profile_mod.require_selector(value)
            except ProfileError as exc:
                raise ValueError(str(exc)) from exc
        if key == "endpoint" and value:
            address = urlsplit(value)
            if (
                address.scheme not in ("http", "https")
                or not address.hostname
                or address.username
                or address.password
                or address.query
                or address.fragment
            ):
                raise ValueError(
                    "endpoint must be an HTTP(S) URL without credentials, "
                    "query or fragment"
                )
        if value:
            block[key] = value
        else:
            block.pop(key, None)
    # ``key_id`` pins one key of the named profile's pool. Without a profile
    # it addresses nothing and is dropped — the same pairing rule that drops
    # a typed endpoint once a profile supplies one. With a profile, a pin
    # that names no key of its pool is refused: storing it would turn every
    # briefing call into a BriefingError at compose time instead.
    key_id = str(block.get("key_id") or "").strip()
    if key_id:
        pinned_profile = str(block.get("profile") or "").strip()
        if not pinned_profile:
            block.pop("key_id", None)
        else:
            _check_llm_key_id(pinned_profile, key_id)
    # An empty block is no block: dropping ``llm:`` entirely is what makes
    # the feature read as off rather than as configured with blanks.
    for field in ("presets",):
        if not block.get(field):
            block.pop(field, None)
    return block


def _check_llm_key_id(profile_name: str, key_id: str) -> None:
    """Refuse (ValueError) a pin that names no key of the profile's pool.

    Save-time check for the block's own ``key_id``. Preset rows are not
    checked here: the list is refused as a whole on any bad row, and a key
    removed from a pool by ``claunch keys remove`` would otherwise make an
    old preset block every later save of an unrelated field. A stale preset
    pin surfaces instead as the payload's ``error`` and a briefing that is
    off until the card picks another key.
    """
    try:
        prof = profile_mod.require_selector(profile_name)
    except ProfileError as exc:
        raise ValueError(str(exc)) from exc
    try:
        source = profile_keys.owner(prof)
        pool = profile_keys.load(source) if source is not None else None
    except profile_keys.KeysError as exc:
        raise ValueError(str(exc)) from exc
    known = {key.id for key in pool.keys} if pool is not None else set()
    if key_id not in known:
        raise ValueError(
            f"profile {profile_name!r} holds no key {key_id!r} — pick one of "
            "its pool's keys, or save without a pin"
        )


async def h_briefing_llm(request: web.Request) -> web.Response:
    """Which backend and model the session briefing calls."""
    return json_response(_llm_settings_payload())


#: The bodies ``POST /api/briefing/llm/test`` accepts: the card's backend
#: fields, plus ``preset`` to say which saved row supplies the ones left out.
#: ``presets`` and ``max_tokens`` are refused rather than ignored — a probe
#: tests a *backend*, and silently dropping a field the caller sent would
#: report on something other than what was asked about.
LLM_TESTABLE = frozenset(
    {"profile", "model", "endpoint", "api_key", "key_id", "preset"}
)


def _llm_probe_config(body: dict, doc: dict) -> Tuple[dict, str]:
    """Resolve the card's current fields into a callable config, unsaved.

    The Settings card has to be able to test what is *typed*, before a save:
    an operator choosing a preset is checking exactly the values that are not
    in the file yet, and a probe that read the saved block would test the
    backend they are trying to replace.

    So this resolves the same way :func:`briefing.llm_config` does, with the
    submitted fields laid over a base: ``preset`` names which saved row the
    fields that were *not* submitted come from, and ``""`` (or no ``preset``)
    means the block's own. Submitting a field overrides that base.

    ``preset`` is also what makes a blank ``api_key`` mean "that row's stored
    key" instead of "the block's". The card's password box arrives blank on
    every render and never holds a secret, so without the row's own name the
    key of whichever preset is *saved* would be sent to the endpoint of one
    being tried out. Same convention the PUT follows, scoped to the row asked
    about.

    ``max_tokens`` and ``params`` stay the block's: they bound the call rather
    than describe the backend, and the probe floors the budget anyway.
    """
    if not isinstance(body, dict) or set(body) - LLM_TESTABLE:
        raise ValueError("unsupported briefing llm test field")
    saved = briefing.llm_config(doc)
    block = dict(doc.get("llm") if isinstance(doc.get("llm"), dict) else {})
    base = block
    wanted = body.get("preset")
    if wanted is not None and not isinstance(wanted, str):
        raise ValueError("preset must be text")
    wanted = (wanted or "").strip()
    if wanted:
        # An unknown name falls back to the block, matching llm_config: the
        # card shows a pointer at a preset that was deleted or hand-renamed,
        # and the backend a briefing would use in that state is the block's.
        base = next(
            (p for p in briefing.presets(doc) if p["id"] == wanted), block
        )
    fields = dict(base)
    for field in ("profile", "model", "endpoint", "api_key", "key_id"):
        if field not in body:
            continue
        value = body[field]
        if field == "api_key":
            # ``null`` removes the key and a blank one keeps the base's — the
            # same convention the save follows, and the only way the button
            # can test a backend whose key is already stored: the card never
            # receives a secret to send back.
            if value is None:
                fields[field] = ""
            elif not isinstance(value, str):
                raise ValueError(f"{field} must be text")
            elif value.strip():
                fields[field] = value.strip()
            continue
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{field} must be text")
        # For the other four a blank value is the card saying the box is
        # empty, and an empty box on save clears the field — so clearing it
        # here too is what keeps the button honest about what a save would
        # do. ``key_id`` is no secret, so blank genuinely means "no pin",
        # never "keep the base's pin".
        fields[field] = str(value or "").strip()
    fields = {
        field: str(fields.get(field) or "").strip()
        for field in briefing.PRESET_FIELDS
    }
    profile_name = fields["profile"]
    endpoint = fields["endpoint"]
    api_key = fields["api_key"]
    model = fields["model"]
    provider = ""
    key_id = ""
    if profile_name:
        try:
            backend = briefing.profile_backend(
                profile_name, doc, key_id=fields["key_id"]
            )
        except briefing.BriefingError as exc:
            # Handed back as a reason rather than raised: a profile that
            # cannot serve is a fact about the backend, which is the thing
            # the button exists to tell the operator. The card shows it in
            # the same place a refused call's answer goes.
            return (
                {"profile": profile_name, "model": model, "endpoint": ""},
                str(exc),
            )
        endpoint, api_key = backend.endpoint, backend.api_key
        model = model or backend.model
        provider = backend.provider
        key_id = backend.key_id
    cfg = {
        "preset": "",
        "profile": profile_name,
        "provider": provider,
        "endpoint": endpoint,
        "model": model,
        "api_key": api_key,
        "key_id": key_id,
        "max_tokens": saved.get("max_tokens") or briefing.DEFAULT_MAX_TOKENS,
        "params": dict(saved.get("params") or {}),
    }
    return cfg, ""


async def h_briefing_llm_test(request: web.Request) -> web.Response:
    """Send one minimal call to the backend the card is showing.

    Refused with 400 only when the body itself is malformed. Everything the
    operator needs to read — unreachable host, rejected key, a provider rule
    that cannot be applied, an answer that is not a chat completion — comes
    back as ``ok: false`` with a ``detail`` sentence, so the card has one
    shape to render whatever the endpoint did.
    """
    body = await _json_body(request)
    doc = store.load()
    try:
        cfg, refused = _llm_probe_config(body, doc)
    except ValueError as exc:
        return json_error(400, str(exc))
    if refused:
        return json_response(
            {
                "ok": False,
                "status": None,
                "detail": f"not sent: {refused}",
                "model": cfg.get("model", ""),
                "endpoint": "",
                "provider": "",
                "key_id": "",
                "seconds": 0.0,
            }
        )
    probe = await briefing.probe_llm(cfg)
    return json_response(
        {
            "ok": probe.ok,
            "status": probe.status,
            "detail": probe.detail,
            "model": probe.model,
            "endpoint": probe.endpoint,
            "provider": probe.provider,
            "key_id": cfg.get("key_id", ""),
            "seconds": probe.seconds,
        }
    )


async def h_briefing_llm_save(request: web.Request) -> web.Response:
    """Write the ``llm`` block from the Settings card.

    Cached briefings are retired when the resolved backend changed, so the
    next card is composed by the model that was just chosen instead of
    showing the previous one's answer until the session's transcript moves.
    Their text stays on the rail, marked stale, until then (claunch-lluxq).
    """
    body = await _json_body(request)
    doc = store.load()
    before = briefing.llm_config(doc)
    try:
        block = _llm_block_update(body, doc)
    except (ValueError, briefing.PresetError) as exc:
        return json_error(400, str(exc))
    try:
        def mutate(document: dict) -> None:
            if block:
                document["llm"] = block
            else:
                document.pop("llm", None)

        saved = store.update(mutate)
    except store.StoreError as exc:
        return json_error(500, str(exc))
    after = briefing.llm_config(saved)
    if (after["endpoint"], after["model"]) != (before["endpoint"], before["model"]):
        await briefing.retire_all_async()
    return json_response(_llm_settings_payload(saved))


def _faq_body(body: dict) -> dict:
    question = str(body.get("question") or "").strip()
    answer = str(body.get("answer") or "").strip()
    if not question:
        raise ValueError("an FAQ needs a question")
    if len(question) > 1000 or len(answer) > 5000:
        raise ValueError("FAQ question or answer is too long")
    return {
        "id": str(body.get("id") or ""),
        "question": question,
        "answer": answer,
        "enabled": body.get("enabled", True) is not False,
    }


async def h_briefing_faq(request: web.Request) -> web.Response:
    try:
        return json_response({"faq": briefing.faq_entries()})
    except briefing.FaqError as exc:
        return json_error(500, str(exc))


async def h_briefing_faq_add(request: web.Request) -> web.Response:
    try:
        row = _faq_body(await _json_body(request))
    except ValueError as exc:
        return json_error(400, str(exc))
    try:
        rows = briefing.faq_entries()
        rows.append(row)
        saved = briefing.set_faq_entries(rows)
        return json_response({"faq": saved, "entry": saved[-1]}, status=201)
    except briefing.FaqError as exc:
        return json_error(500, str(exc))


async def h_briefing_faq_update(request: web.Request) -> web.Response:
    faq_id = request.match_info["faq_id"]
    try:
        incoming = _faq_body(await _json_body(request))
    except ValueError as exc:
        return json_error(400, str(exc))
    try:
        rows = briefing.faq_entries()
        for index, row in enumerate(rows):
            if row.get("id") == faq_id:
                incoming["id"] = faq_id
                rows[index] = incoming
                saved = briefing.set_faq_entries(rows)
                return json_response({"faq": saved, "entry": incoming})
        return json_error(404, f"no FAQ named {faq_id!r}")
    except briefing.FaqError as exc:
        return json_error(500, str(exc))


async def h_briefing_faq_remove(request: web.Request) -> web.Response:
    faq_id = request.match_info["faq_id"]
    try:
        rows = briefing.faq_entries()
        kept = [row for row in rows if row.get("id") != faq_id]
        if len(kept) == len(rows):
            return json_error(404, f"no FAQ named {faq_id!r}")
        saved = briefing.set_faq_entries(kept)
        return json_response({"faq": saved, "removed": faq_id})
    except briefing.FaqError as exc:
        return json_error(500, str(exc))


def _prompt_preset_body(body: dict) -> dict:
    name = str(body.get("name") or "").strip()
    text = str(body.get("text") or "").strip()
    if not name or not text:
        raise ValueError("a prompt preset needs a name and message")
    if len(name) > 1000 or len(text) > 10000:
        raise ValueError("prompt preset name or message is too long")
    return {
        "id": str(body.get("id") or ""),
        "name": name,
        "text": text,
        "enabled": body.get("enabled", True) is not False,
    }


async def h_prompt_presets(request: web.Request) -> web.Response:
    try:
        return json_response({"presets": prompt_presets.entries()})
    except prompt_presets.PromptPresetError as exc:
        return json_error(500, str(exc))


async def h_prompt_presets_add(request: web.Request) -> web.Response:
    try:
        row = _prompt_preset_body(await _json_body(request))
    except ValueError as exc:
        return json_error(400, str(exc))
    try:
        rows = prompt_presets.entries()
        rows.append(row)
        saved = prompt_presets.set_entries(rows)
        return json_response({"presets": saved, "preset": saved[-1]}, status=201)
    except prompt_presets.PromptPresetError as exc:
        return json_error(500, str(exc))


async def h_prompt_presets_update(request: web.Request) -> web.Response:
    preset_id = request.match_info["preset_id"]
    try:
        incoming = _prompt_preset_body(await _json_body(request))
    except ValueError as exc:
        return json_error(400, str(exc))
    try:
        rows = prompt_presets.entries()
        for index, row in enumerate(rows):
            if row.get("id") == preset_id:
                incoming["id"] = preset_id
                rows[index] = incoming
                saved = prompt_presets.set_entries(rows)
                return json_response({"presets": saved, "preset": incoming})
        return json_error(404, f"no prompt preset named {preset_id!r}")
    except prompt_presets.PromptPresetError as exc:
        return json_error(500, str(exc))


async def h_prompter_get(request: web.Request) -> web.Response:
    """The prompter server setting: ``{"url": <base URL or null>}``."""
    try:
        return json_response({"url": prompter.configured_url()})
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_prompter_set(request: web.Request) -> web.Response:
    """Set or clear (blank/null ``url``) the prompter server's base URL.

    Answers with the stored URL and a fresh fetch of its prompts, so the
    settings page can say at once whether the address works.
    """
    body = await _json_body(request)
    try:
        url = prompter.set_url(body.get("url"))
        answer = await prompter.prompts(refresh=True)
        return json_response({"url": url, "status": answer})
    except prompter.PrompterURLError as exc:
        return json_error(400, str(exc))
    except store.StoreError as exc:
        return json_error(500, str(exc))


def _wsl_reg_stub_state() -> dict:
    return {
        "enabled": wsl_reg_stub.enabled(store.daemon_config()),
        "wsl": wsl_reg_stub.is_wsl(),
    }


#: The settings that keep test runs inside the machine test window
#: (README "The machine test window"), as the Settings card edits them:
#: key -> (type, low, high). Read where they act, so none needs a restart:
#: the Bash hook and the scan read the config on each use, and
#: ``window_enforce`` is read when a session is spawned.
WINDOW_ENFORCEMENT_FIELDS = {
    "window_guard": (bool, None, None),
    "window_enforce": (bool, None, None),
    "window_unwindowed_scan": (int, 0, 3600),
    "window_charge_unwindowed": (bool, None, None),
}


def _window_enforcement_state() -> dict:
    cfg = store.daemon_config()
    out = {}
    for key, (kind, _low, _high) in WINDOW_ENFORCEMENT_FIELDS.items():
        value = cfg.get(key, store.DAEMON_DEFAULTS.get(key))
        try:
            out[key] = kind(value)
        except (TypeError, ValueError):
            out[key] = store.DAEMON_DEFAULTS.get(key)
    return {"values": out,
            "defaults": {k: store.DAEMON_DEFAULTS.get(k) for k in WINDOW_ENFORCEMENT_FIELDS}}


async def h_window_enforcement_get(request: web.Request) -> web.Response:
    """The window enforcement settings (hook, runner check, scan, charge)."""
    try:
        return json_response(_window_enforcement_state())
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_window_enforcement_set(request: web.Request) -> web.Response:
    """Change some of them: ``{"values": {key: value}}``; a key not listed in
    :data:`WINDOW_ENFORCEMENT_FIELDS`, a wrong type or an out-of-range number
    is refused whole (400) before anything is written."""
    body = await _json_body(request)
    values = body.get("values")
    if not isinstance(values, dict) or not values:
        return json_error(400, "'values' must be a non-empty object")
    clean = {}
    for key, value in values.items():
        spec = WINDOW_ENFORCEMENT_FIELDS.get(key)
        if spec is None:
            return json_error(400, f"unknown setting {key!r}")
        kind, low, high = spec
        if kind is bool:
            if not isinstance(value, bool):
                return json_error(400, f"{key} must be true or false")
        else:
            if isinstance(value, bool) or not isinstance(value, int):
                return json_error(400, f"{key} must be a whole number")
            if not low <= value <= high:
                return json_error(400, f"{key} must be between {low} and {high}")
        clean[key] = value
    try:
        for key, value in clean.items():
            store.set_daemon_field(key, value)
        return json_response(_window_enforcement_state())
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_wsl_reg_stub_get(request: web.Request) -> web.Response:
    """``daemon.wsl_hide_reg_exe`` and whether this daemon runs under WSL."""
    try:
        return json_response(_wsl_reg_stub_state())
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_wsl_reg_stub_set(request: web.Request) -> web.Response:
    """Turn ``daemon.wsl_hide_reg_exe`` on or off (``{"enabled": bool}``).

    Applies to sessions spawned from now on; running ones are left as they
    started."""
    body = await _json_body(request)
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return json_error(400, "'enabled' must be true or false")
    try:
        store.set_daemon_field(wsl_reg_stub.SETTING, enabled)
        return json_response(_wsl_reg_stub_state())
    except store.StoreError as exc:
        return json_error(500, str(exc))


def _pty_host_setting_state() -> dict:
    return {
        "enabled": bool(store.daemon_config().get("pty_host")),
        "supported": sys.platform != "win32",
        "host": host_code.info(),
    }


async def h_pty_host_setting_get(request: web.Request) -> web.Response:
    """``daemon.pty_host``, whether this platform has a PTY host, and the
    host as this daemon runs it (``host_code.info()``, what the badge shows).

    ``host.configured`` is the setting this daemon started with; the two
    differ until the next restart."""
    try:
        return json_response(_pty_host_setting_state())
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_pty_host_setting_set(request: web.Request) -> web.Response:
    """Turn ``daemon.pty_host`` on or off (``{"enabled": bool}``)
    (claunch-xnnct.5).

    Only the config file changes: the daemon decides at start whether it
    runs a PTY host, so the new value applies from the next restart, which
    is the user's to run. This handler never restarts anything."""
    body = await _json_body(request)
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return json_error(400, "'enabled' must be true or false")
    try:
        store.set_daemon_field("pty_host", enabled)
        return json_response(_pty_host_setting_state())
    except store.StoreError as exc:
        return json_error(500, str(exc))


def _test_output_dir_state() -> dict:
    """``daemon.test_output_dir`` as saved and the root it resolves to now."""
    from .. import pytest_basetemp

    configured = store.daemon_config().get("test_output_dir")
    return {
        "configured": configured if isinstance(configured, str) else "",
        "resolved": str(pytest_basetemp.root()),
    }


async def h_test_output_dir(request: web.Request) -> web.Response:
    """``daemon.test_output_dir`` (claunch-pyv3d.1), read-only on purpose.

    Answers the saved setting ("" when unset) and the root it resolves to
    now: the built-in per-platform default when empty, the launcher home
    plus the value when relative. There is deliberately no PUT — the
    operator edits ``~/.claude-launcher/.claunch.yaml``."""
    try:
        return json_response(_test_output_dir_state())
    except store.StoreError as exc:
        return json_error(500, str(exc))


def _planner_token_state() -> dict:
    from .. import planner_token

    return planner_token.state()


async def h_planner_token(request: web.Request) -> web.Response:
    """The planner machine token's sources as this daemon sees them
    (claunch-vmll8): ``CLAUNCH_PLANNER_TOKEN``, ``CLAUNCH_PLANNER_TOKEN_FILE``
    and the value stored in ``<daemon dir>/secrets/planner-token``, each
    with whether it is set and a masked form, and which one wins. Never
    the token itself. Sessions the daemon starts inherit its environment,
    so the winner here is what their ``planner_http`` calls send unless a
    session sets its own variable."""
    return json_response(_planner_token_state())


def _planner_token_from_dashboard(request: web.Request) -> Optional[web.Response]:
    """A refusal unless the request came from the dashboard (the login
    cookie). The bearer token is what every session holds, and a session
    must not be able to replace the token other sessions send."""
    if request.get(actors.AUTH_VIA_KEY) != actors.AUTH_COOKIE:
        return json_error(
            403, "the planner token is set and cleared from this daemon's dashboard "
                 "(Settings) only; a token-authenticated request (a shell or an "
                 "agent session) cannot change it")
    return None


async def h_planner_token_save(request: web.Request) -> web.Response:
    """Store the planner token (body ``{"token": "..."}``) in this daemon's
    directory, 0600. A value dypt-1 refuses (empty, whitespace, a line
    break) is 400 and nothing is written. Answers the masked state."""
    from .. import planner_token

    refused = _planner_token_from_dashboard(request)
    if refused is not None:
        return refused
    body = await _json_body(request)
    token = body.get("token") if isinstance(body, dict) else None
    if not isinstance(token, str):
        return json_error(400, "token must be a string")
    try:
        planner_token.save(token)
    except planner_token.TokenError as exc:
        return json_error(400, str(exc))
    except OSError as exc:
        return json_error(500, f"could not write the stored planner token: {exc.strerror or exc}")
    log.info("planner token stored in %s", planner_token.stored_path())
    return json_response(_planner_token_state())


async def h_planner_token_clear(request: web.Request) -> web.Response:
    """Remove the stored planner token. The environment sources are not
    this daemon's to change and stay as they are."""
    from .. import planner_token

    refused = _planner_token_from_dashboard(request)
    if refused is not None:
        return refused
    try:
        removed = planner_token.clear()
    except OSError as exc:
        return json_error(500, f"could not remove the stored planner token: {exc.strerror or exc}")
    if removed:
        log.info("planner token removed from %s", planner_token.stored_path())
    return json_response({**_planner_token_state(), "removed": removed})


def _loop_lag_setting_state(app: web.Application) -> dict:
    """``daemon.loop_lag_log_s`` / ``loop_lag_sample`` as saved, their
    defaults, and what this daemon's LoopLag started with."""
    cfg = store.daemon_config()
    default_log = float(store.DAEMON_DEFAULTS["loop_lag_log_s"])
    try:
        log_s = float(cfg.get("loop_lag_log_s", default_log))
    except (TypeError, ValueError):
        log_s = default_log
    lag = app.get("loop_lag")
    running = None
    if lag is not None:
        running = {
            "log_s": float(lag.log_threshold),
            "sample": lag.sampler is not None,
        }
    return {
        "log_s": log_s,
        "sample": bool(cfg.get("loop_lag_sample", True)),
        "defaults": {
            "log_s": default_log,
            "sample": bool(store.DAEMON_DEFAULTS["loop_lag_sample"]),
        },
        "running": running,
    }


async def h_loop_lag_setting_get(request: web.Request) -> web.Response:
    """``daemon.loop_lag_log_s`` and ``daemon.loop_lag_sample``
    (claunch-1o4bz.4): the seconds of event-loop lateness the daemon logs
    as a stall (0 = off) and whether it samples the loop thread's stack
    during one. ``running`` is what this daemon started with; the two read
    the config only at start, so a saved change waits for the next
    restart."""
    try:
        return json_response(_loop_lag_setting_state(request.app))
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_loop_lag_setting_set(request: web.Request) -> web.Response:
    """Set either field (``{"log_s": number >= 0, "sample": bool}``).

    Only the config file changes; the running LoopLag keeps the values it
    started with until the user restarts the daemon. This handler never
    restarts anything."""
    body = await _json_body(request)
    fields = {}
    if "log_s" in body:
        log_s = body.get("log_s")
        if (
            isinstance(log_s, bool)
            or not isinstance(log_s, (int, float))
            or not math.isfinite(log_s)
            or log_s < 0
        ):
            return json_error(400, "'log_s' must be a number of seconds >= 0")
        fields["loop_lag_log_s"] = float(log_s)
    if "sample" in body:
        sample = body.get("sample")
        if not isinstance(sample, bool):
            return json_error(400, "'sample' must be true or false")
        fields["loop_lag_sample"] = sample
    if not fields:
        return json_error(400, "give 'log_s' or 'sample'")

    def _mutate(doc: dict) -> None:
        block = doc.get("daemon")
        if not isinstance(block, dict):
            block = {}
            doc["daemon"] = block
        block.update(fields)

    try:
        store.update(_mutate)
        return json_response(_loop_lag_setting_state(request.app))
    except store.StoreError as exc:
        return json_error(500, str(exc))


#: The login lifetimes the Settings page offers, in days. 0 = never expires.
LOGIN_LIFETIME_CHOICES = (0.0, 1.0, 7.0, 30.0, 90.0)


def _login_lifetime_state() -> dict:
    """``daemon.web_login_lifetime_days`` as saved, its built-in default, and
    the choices the card offers (``choices`` carries the same 0 = no expiry
    spelling, so the page never invents one of its own)."""
    cfg = store.daemon_config()
    days = login_sessions.lifetime_days(cfg)
    return {
        "days": days,
        "default": store.DAEMON_DEFAULTS[login_sessions.LIFETIME_KEY],
        "choices": list(LOGIN_LIFETIME_CHOICES),
        "policy": login_sessions.policy(cfg),
        "setting": login_sessions.LIFETIME_KEY,
    }


async def h_login_lifetime_get(request: web.Request) -> web.Response:
    """How long a browser login lasts, for the Settings card
    (claunch-vagw7). Read LIVE by the daemon at every login and every
    request, so a saved value applies without a restart."""
    try:
        return json_response(_login_lifetime_state())
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_login_lifetime_set(request: web.Request) -> web.Response:
    """Set ``daemon.web_login_lifetime_days`` (``{"days": number}``, 0 =
    never expires); ``null`` restores the built-in default.

    The value is bounded: negative, non-finite and above
    ``login_sessions.MAX_LIFETIME_DAYS`` are refused rather than quietly
    read as "no expiry". A change applies from the next login; logins
    already handed out keep the lifetime they were minted with only until
    the new value is shorter than their age, at which point they expire --
    the registry compares their age against the current setting."""
    body = await _json_body(request)
    if "days" not in body:
        return json_error(400, "give 'days'")
    raw = body["days"]
    if raw is None:
        try:
            store.set_daemon_field(login_sessions.LIFETIME_KEY, None)
            login_sessions.forget_memo()
            return json_response(_login_lifetime_state())
        except store.StoreError as exc:
            return json_error(500, str(exc))
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return json_error(400, "'days' must be a number (0 = never expires)")
    days = float(raw)
    if not math.isfinite(days) or days < 0 or days > login_sessions.MAX_LIFETIME_DAYS:
        return json_error(
            400,
            f"'days' must be between 0 and {login_sessions.MAX_LIFETIME_DAYS:g} "
            "(0 = never expires)",
        )
    try:
        store.set_daemon_field(login_sessions.LIFETIME_KEY, days)
        login_sessions.forget_memo()
        return json_response(_login_lifetime_state())
    except store.StoreError as exc:
        return json_error(500, str(exc))


#: The sweep batching settings the Settings page edits, with the largest value
#: each accepts (a hundred merges in one batch, a day of settle).
_SWEEP_BATCH_FIELDS = {
    "size": ("delayed_sweep_batch_size", 100),
    "settle": ("delayed_sweep_batch_settle", 86400),
}


def _sweep_batch_setting_state() -> dict:
    cfg = store.daemon_config()
    return {
        "size": cfg["delayed_sweep_batch_size"],
        "settle": cfg["delayed_sweep_batch_settle"],
        "defaults": {
            "size": store.DAEMON_DEFAULTS["delayed_sweep_batch_size"],
            "settle": store.DAEMON_DEFAULTS["delayed_sweep_batch_settle"],
        },
    }


async def h_sweep_batch_setting_get(request: web.Request) -> web.Response:
    """``daemon.delayed_sweep_batch_size`` / ``delayed_sweep_batch_settle``:
    how the post-merge sweeps are grouped (``delayed_sweep.batch_policy``),
    with the built-in defaults. The clock reads them each tick, so a change
    applies without a restart."""
    try:
        return json_response(_sweep_batch_setting_state())
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_sweep_batch_setting_set(request: web.Request) -> web.Response:
    """Set either field (``{"size": int, "settle": seconds}``); ``null``
    restores the built-in default. ``size`` 0 turns batching off; ``settle``
    0 closes a batch at the next tick."""
    body = await _json_body(request)
    writes = {}
    for field, (key, ceiling) in _SWEEP_BATCH_FIELDS.items():
        if field not in body:
            continue
        value = body[field]
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return json_error(400, f"'{field}' must be a number or null")
            if not 0 <= value <= ceiling:
                return json_error(400, f"'{field}' must be between 0 and {ceiling}")
            if field == "size":
                if value != int(value):
                    return json_error(400, "'size' must be a whole number")
                value = int(value)
            else:
                value = float(value)
        writes[key] = value
    if not writes:
        return json_error(400, "give 'size' and/or 'settle'")
    try:
        for key, value in writes.items():
            store.set_daemon_field(key, value)
        return json_response(_sweep_batch_setting_state())
    except store.StoreError as exc:
        return json_error(500, str(exc))


def _key_switch_setting_state() -> dict:
    cfg = store.daemon_config()
    return {
        "retries": cfg["fault_key_switch_retries"],
        "defaults": {
            "retries": store.DAEMON_DEFAULTS["fault_key_switch_retries"],
        },
    }


async def h_key_switch_setting_get(request: web.Request) -> web.Response:
    """``daemon.fault_key_switch_retries``: how many keys one session may be
    switched onto for the same usage limit, with the built-in default."""
    try:
        return json_response(_key_switch_setting_state())
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_key_switch_setting_set(request: web.Request) -> web.Response:
    """Set the retry cap (``{"retries": int}``); ``null`` restores the default.

    ``0`` switches the feature off fleet-wide without touching each session's
    own answer; ``1`` (the default) means one switch per fault, and a session
    that hits the limit again after it falls back to the pause.
    """
    body = await _json_body(request)
    value = body.get("retries")
    if value is not None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return json_error(400, "'retries' must be a whole number or null")
        if value != int(value):
            return json_error(400, "'retries' must be a whole number")
        if not 0 <= value <= 10:
            return json_error(400, "'retries' must be between 0 and 10")
        value = int(value)
    try:
        store.set_daemon_field("fault_key_switch_retries", value)
        return json_response(_key_switch_setting_state())
    except store.StoreError as exc:
        return json_error(500, str(exc))


def _entry_catalog() -> dict:
    """What an entry editor's selects need: profiles, the harnesses each may
    run, the models per (profile, harness) and the model presets. Shared by
    the model tier card and the routing slot card."""
    from ..input_options import Catalog
    from .. import provider_spec

    catalog = Catalog()
    profiles = sorted(catalog.profiles())
    harnesses_by_profile = {
        name: (catalog.harnesses(name) or []) for name in profiles
    }
    models_by_profile = {
        name: (catalog.models(name) or []) for name in profiles
    }
    # The editor's Model select must offer what ``validate`` accepts, and
    # ``validate`` reads the entry's harness, not the profile default. So the
    # list is per (profile, harness): "" is the effective harness, every
    # allowed harness name its own list (claunch-61vj3 review).
    models_by_harness = {}
    for name in profiles:
        per = {"": models_by_profile[name]}
        for harness in harnesses_by_profile.get(name) or []:
            per[harness] = catalog.models_for(name, harness) or []
        models_by_harness[name] = per
    return {
        "profiles": profiles,
        "harnesses": harnesses_by_profile,
        "models": models_by_profile,
        "models_by_harness": models_by_harness,
        "presets": list(provider_spec.MODEL_ROLES),
    }


def _model_tiers_state() -> dict:
    """The stored tiers with the catalogs the editor's selects need."""
    doc = store.load()
    block = model_tiers.load(doc)
    return {
        "block": block,
        # Per tier, per entry: valid / why not / the model id it launches
        # with -- a stale entry is shown, not a reason to refuse the card
        # (claunch-jih5f.1).
        "diagnostics": model_tiers.diagnose(block, doc),
        # Who uses each tier id (fleet preset groups today; a list per tier
        # so other kinds add rows, not shapes).
        "references": model_tiers.references(doc),
        "yaml": model_tiers.to_yaml(block),
        **_entry_catalog(),
        "max_tiers": model_tiers.MAX_TIERS,
    }


async def h_model_tiers_get(request: web.Request) -> web.Response:
    """``model_tiers:``: the tier table the settings page edits (claunch-cvife)."""
    try:
        return json_response(_model_tiers_state())
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_model_tiers_put(request: web.Request) -> web.Response:
    """Replace the whole ``model_tiers:`` block after validation.

    The body is the block itself (``{"tiers": [...], "active": {...}}``).
    A combination that cannot launch — unknown profile, denied harness,
    unknown model, duplicate tuple — is refused with the field and reason.
    """
    body = await _json_body(request)
    if not isinstance(body, dict) or "tiers" not in body:
        return json_error(400, "the body must be a model_tiers block with 'tiers'")
    # ``renames`` ({old_id: new_id}) is the editor saying which tier was
    # renamed: the slots inheriting it follow in the same write
    # (claunch-cvife.1). Not part of the stored block.
    renames = body.pop("renames", None)
    if renames is not None and not (
        isinstance(renames, dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in renames.items())
    ):
        return json_error(400, "'renames' must map old tier ids to new ones")
    try:
        model_tiers.save(body, renames=renames)
        return json_response(_model_tiers_state())
    except model_tiers.TierError as exc:
        return json_error(400, str(exc))
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_model_tiers_yaml_put(request: web.Request) -> web.Response:
    """Import a ``model_tiers:`` block from YAML text (``{"yaml": "..."}``).

    Parsed by :func:`model_tiers.from_yaml`, then stored through
    :func:`model_tiers.save` -- the same validation the editor's PUT runs, so
    an import is refused with the same field and reason (claunch-jih5f.1).
    """
    body = await _json_body(request)
    if not isinstance(body, dict) or not isinstance(body.get("yaml"), str):
        return json_error(400, "the body must be {'yaml': <text>}")
    try:
        model_tiers.save(model_tiers.from_yaml(body["yaml"]))
        return json_response(_model_tiers_state())
    except model_tiers.TierError as exc:
        return json_error(400, str(exc))
    except store.StoreError as exc:
        return json_error(500, str(exc))


def _routing_slots_state() -> dict:
    """The declared slots with their settings, a preview of what each would
    resolve to now, and the catalogs the card's selects need."""
    from . import routing_slots

    routing_slots.migrate_once()
    doc = store.load()
    block = routing_slots.load(doc)
    rows = []
    for slot_id, decl in sorted(routing_slots.declared().items()):
        preview = routing_slots.resolve(slot_id, decl=decl, doc=doc, commit=False)
        rows.append({
            "id": slot_id, "workflow": decl["workflow"], "slot": decl["slot"],
            "label": decl["label"], "help": decl.get("help") or "",
            "input": decl.get("input") or "", "model": bool(decl.get("model", True)),
            "default": decl.get("default"),
            "setting": block["slots"].get(slot_id),
            "preview": preview,
        })
    # A setting whose slot no workflow declares any more is still shown, so
    # it can be cleared.
    declared_ids = {row["id"] for row in rows}
    for slot_id, setting in sorted(block["slots"].items()):
        if slot_id not in declared_ids:
            workflow, _, slot = slot_id.partition("/")
            rows.append({"id": slot_id, "workflow": workflow, "slot": slot,
                         "label": slot_id, "help": "", "input": "", "model": True,
                         "default": None, "setting": setting, "undeclared": True,
                         "preview": None})
    tiers = model_tiers.load(doc)
    return {
        "slots": rows,
        "tiers": [t["id"] for t in tiers["tiers"]],  # type: ignore[index]
        "tier_entries": {t["id"]: t["entries"] for t in tiers["tiers"]},  # type: ignore[index]
        "modes": list(routing_slots.MODES),
        "strategies": list(routing_slots.STRATEGIES),
        **_entry_catalog(),
    }


async def h_routing_slots_get(request: web.Request) -> web.Response:
    """Routing slots (claunch-cvife.1): each declared slot's setting and preview."""
    try:
        return json_response(await asyncio.to_thread(_routing_slots_state))
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_routing_slots_put(request: web.Request) -> web.Response:
    """Replace the slot settings (``{"slots": {slot_id: setting | null}}``).

    A setting that cannot launch -- unknown profile, denied harness, a model
    the harness cannot route, an inherited tier that does not exist -- is
    refused with the slot and the reason.
    """
    from . import routing_slots

    body = await _json_body(request)
    if not isinstance(body, dict) or not isinstance(body.get("slots"), dict):
        return json_error(400, "the body must be {'slots': {slot_id: setting}}")
    try:
        await asyncio.to_thread(routing_slots.save, body["slots"])
        return json_response(await asyncio.to_thread(_routing_slots_state))
    except routing_slots.SlotError as exc:
        return json_error(400, str(exc))
    except store.StoreError as exc:
        return json_error(500, str(exc))


def _provider_affinity_state() -> dict:
    """Every configured provider with its sticky session-affinity flag.

    ``fronted`` tells the UI whether the provider's traffic passes through a
    routing/metering shim at all — the flag only means something when it does.
    A malformed flag (or spec) reads back as off with the error surfaced, so
    the page shows *why* the toggle looks wrong instead of hiding it.

    ``prompt_cache_ttl``/``prompt_cache_ttl_source`` carry the cache lifetime
    the claude harness resolves for that provider (see
    :func:`providers.prompt_cache_ttl`). The launcher sets neither, so the
    row answers "what will a session on this provider actually get".
    """
    from .. import metering as metering_mod
    from .. import routing as routing_mod

    doc = store.load()
    section = doc.get("providers")
    rows = []
    if isinstance(section, dict):
        for name in sorted(section):
            if not isinstance(section[name], dict):
                continue
            row = {"name": name, "session_affinity": False, "error": "",
                   "fronted": False, "prompt_cache_ttl": "",
                   "prompt_cache_ttl_source": ""}
            try:
                row["session_affinity"] = routing_mod.session_affinity(name, doc)
            except routing_mod.RoutingError as exc:
                row["error"] = str(exc)
            # Reading the TTL needs only the service identity, which a
            # malformed entry can still fail on; leave the row readable.
            try:
                ttl = providers.prompt_cache_ttl(name, doc)
                row["prompt_cache_ttl"] = ttl["ttl"]
                row["prompt_cache_ttl_source"] = ttl["source"]
            except providers.ProviderError:
                pass
            try:
                row["fronted"] = bool(routing_mod.spec(name, doc)) or (
                    metering_mod.provider_enabled(name, doc)
                )
            except routing_mod.RoutingError:
                row["fronted"] = True  # a malformed spec still forces a shim
            rows.append(row)
    return {"providers": rows}


async def h_provider_affinity_get(request: web.Request) -> web.Response:
    """``providers.<name>.session_affinity`` for every configured provider.

    The web Settings page renders one toggle per provider; the flag is read
    live by the routing shims, so a write here reaches running traffic
    without a daemon restart (claunch-vjgwd.1.1)."""
    try:
        return json_response(_provider_affinity_state())
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_provider_affinity_set(request: web.Request) -> web.Response:
    """Set one provider's flag (``{"name": str, "session_affinity": bool}``).

    ``true`` writes the key; ``false`` drops it (absent is off, so the file
    stays minimal). The provider must exist in the config.
    """
    from .. import routing as routing_mod

    body = await _json_body(request)
    name = body.get("name")
    if not isinstance(name, str) or not name.strip():
        return json_error(400, "'name' must be a non-empty string")
    value = body.get("session_affinity")
    if not isinstance(value, bool):
        return json_error(400, "'session_affinity' must be a boolean")
    try:
        doc = store.load()
    except store.StoreError as exc:
        return json_error(500, str(exc))
    entry = (doc.get("providers") or {}).get(name)
    if not isinstance(entry, dict):
        return json_error(400, f"unknown provider {name!r}")

    def _mutate(doc: dict) -> None:
        entry = doc["providers"][name]
        if value:
            entry[routing_mod.AFFINITY_KEY] = True
        else:
            entry.pop(routing_mod.AFFINITY_KEY, None)

    try:
        store.update(_mutate)
    except store.StoreError as exc:
        return json_error(500, str(exc))
    # Provider affinity feeds the provider constraints behind every harness
    # policy verdict in the profile facts.
    request.app["profile_facts"].invalidate()
    return json_response(_provider_affinity_state())


async def h_prompter_prompts(request: web.Request) -> web.Response:
    """The prompter server's prompt snippets for the footer.

    Always 200: an unset URL answers ``enabled: false`` and an unreachable
    server ``connected: false`` — both with an empty list the UI hides.
    ``?refresh=1`` skips the short cache.
    """
    refresh = request.query.get("refresh") in ("1", "true", "yes")
    try:
        return json_response(await prompter.prompts(refresh=refresh))
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_prompter_contexts(request: web.Request) -> web.Response:
    """Context snippets for the New/Spawn prompt-pack selection."""
    refresh = request.query.get("refresh") in ("1", "true", "yes")
    try:
        return json_response(await prompter.contexts(refresh=refresh))
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_prompt_presets_remove(request: web.Request) -> web.Response:
    preset_id = request.match_info["preset_id"]
    try:
        rows = prompt_presets.entries()
        kept = [row for row in rows if row.get("id") != preset_id]
        if len(kept) == len(rows):
            return json_error(404, f"no prompt preset named {preset_id!r}")
        saved = prompt_presets.set_entries(kept)
        return json_response({"presets": saved, "removed": preset_id})
    except prompt_presets.PromptPresetError as exc:
        return json_error(500, str(exc))


def _status_check_body(body: dict) -> dict:
    name = str(body.get("name") or "").strip()
    question = str(body.get("question") or "").strip()
    if not name:
        raise ValueError("a status check needs a name")
    if not question:
        raise ValueError("a status check needs a question")
    if len(name) > 120:
        raise ValueError("a status-check name is too long")
    if len(question) > 1000:
        raise ValueError("a status-check question is too long")
    return {
        "id": str(body.get("id") or ""),
        "name": name,
        "question": question,
        "enabled": body.get("enabled", True) is not False,
    }


async def h_status_checks(request: web.Request) -> web.Response:
    try:
        return json_response({"checks": status_checks.entries()})
    except status_checks.StatusCheckError as exc:
        return json_error(500, str(exc))


async def h_status_checks_add(request: web.Request) -> web.Response:
    try:
        row = _status_check_body(await _json_body(request))
        rows = status_checks.entries()
        rows.append(row)
        saved = status_checks.set_entries(rows)
        return json_response({"checks": saved, "check": saved[-1]}, status=201)
    except ValueError as exc:
        return json_error(400, str(exc))
    except status_checks.StatusCheckError as exc:
        return json_error(500, str(exc))


async def h_status_checks_update(request: web.Request) -> web.Response:
    check_id = request.match_info["check_id"]
    try:
        incoming = _status_check_body(await _json_body(request))
        rows = status_checks.entries()
        for index, row in enumerate(rows):
            if row.get("id") == check_id:
                incoming["id"] = check_id
                rows[index] = incoming
                saved = status_checks.set_entries(rows)
                return json_response({"checks": saved, "check": incoming})
        return json_error(404, f"no status check named {check_id!r}")
    except ValueError as exc:
        return json_error(400, str(exc))
    except status_checks.StatusCheckError as exc:
        return json_error(500, str(exc))


async def h_status_checks_remove(request: web.Request) -> web.Response:
    check_id = request.match_info["check_id"]
    try:
        rows = status_checks.entries()
        kept = [row for row in rows if row.get("id") != check_id]
        if len(kept) == len(rows):
            return json_error(404, f"no status check named {check_id!r}")
        return json_response({"checks": status_checks.set_entries(kept), "removed": check_id})
    except status_checks.StatusCheckError as exc:
        return json_error(500, str(exc))


async def h_roles(request: web.Request) -> web.Response:
    """The packaged fallback vocabulary for clients with no mesh selected.

    A selected mesh's ``/api/mesh/{mesh}/roles`` response is authoritative for
    a membership. The stance travels with each entry so a picker can show the
    common opening briefing before creation.
    """
    roleset = mesh_roles.resolve()
    return json_response(
        {
            # What a blank role resolves to when nothing in the handle names
            # one -- the create form needs it to say which role packs follow.
            "default": roleset.default,
            "roles": [
                {
                    "name": r.name,
                    "aliases": list(r.aliases),
                    "stance": r.stance,
                }
                for r in (roleset.roles[n] for n in sorted(roleset.roles))
            ]
        }
    )


#: Recent step reports included per run in a run's own payload.
_CFLOW_REPORT_TAIL = 10

#: How much of a finished run's journal the session detail panel is sent.
#: The panel draws the newest 40 lines and the total (app.js
#: SESS_RUN_JOURNAL), out of the step name and the event -- never the
#: summary or the details, which reach it as ``reports``. Whole, the journal
#: of a 63-step run was 135KB of a 166KB answer, polled every five seconds
#: (s586 on 2026-09-20).
_META_JOURNAL_TAIL = 40

#: Fields of a journal entry the detail panel does not draw. They are the
#: run's own record, which the agent-facing payload still carries in full.
_META_JOURNAL_DROP = ("summary", "details")


def _clip_journal(entry: dict) -> dict:
    """A run entry with its journal cut to what the detail panel draws.

    Only a finished run has one at all (``engine._done_payload``), which is
    why this is worth its own function rather than a line: the size arrives
    with the last step, so a run that was cheap to poll all round becomes
    expensive exactly when it ends.
    """
    journal = entry.get("journal")
    if not isinstance(journal, list):
        return entry
    return {
        **entry,
        "journal": [
            {k: v for k, v in e.items() if k not in _META_JOURNAL_DROP}
            for e in journal[-_META_JOURNAL_TAIL:]
        ],
        # The count is over the whole journal, so "newest 40 of N" stays
        # true after the cut.
        "journal_total": len(journal),
    }


#: What the *list* poll carries instead. /api/cflow is fetched every two
#: seconds by every open page, and it answers for every run slot this machine
#: knows about -- around a hundred of them on a working machine, most of them
#: finished. Sending each one its whole journal and its step's whole
#: instructions made that poll a multi-megabyte response the daemon spent
#: longer building than the interval it was asked on, which starved the event
#: loop that also serves the terminals. The list draws a card per run: three
#: report lines, with the details as their tooltip. So it is sent three, with
#: the details clipped to a tooltip's worth -- everything the whole run holds
#: is one click away on /api/cflow/run, which is not polled.
_CFLOW_LIST_REPORTS = 3
_CFLOW_LIST_SUMMARY = 240
_CFLOW_LIST_DETAILS = 400

#: Free text no card in the list draws: a finished run's replayed journal, the
#: current step's instructions and completion criteria, the run's opening
#: context, and the prose an agent is meant to read. Composed anyway (they are
#: what ``status`` answers with) and dropped here rather than made conditional
#: deeper down, so the agent-facing payload keeps its exact shape.
_CFLOW_LIST_DROP = (
    "journal", "instructions", "note", "done_when", "context", "report",
    "how_to_unblock",
)


#: Which press settles a v1 run position, and its options -- shared with the
#: nudge requests (:mod:`flow_nudge`), which ask the same question.
_operator_gate_kind = flow_nudge.v1_gate_kind
_operator_gate_options = flow_nudge.v1_gate_options


def _operator_gates(sessions) -> list:
    """The cflow gates waiting on a person among ``sessions`` — what an
    operator surfaces to its user, and what its panel offers to press. Read
    off the event loop by the caller.

    Only the live sessions' own runs, one slot each, keyed the same way the
    rail binds a run to a session. Each carries the ``cwd`` and ``scope`` the
    dashboard's own presses post (``/api/cflow/approve``, ``select``,
    ``goto/resolve``), so the Operator panel settles it the same way.

    A session that drives a v2 run gets that run's person gates instead
    (claunch-whm4e.1.1): the rail row's ``answers`` (cflow2_web
    ``rail_entries``, the same read the dashboard's cards stand on), each
    with ``version: 2`` and its ``presses`` -- ``/api/cflow2/approve``,
    ``select``, ``extend`` or ``move/resolve`` with the strip's body. A slot
    that holds a v2 run is not read as v1: the v1 engine refuses it.
    """
    gates = []
    live = [(s, _session_cwd(s)) for s in sessions]
    live = [(s, cwd) for s, cwd in live if not s.exited and cwd]
    try:
        rail = cflow2_web.rail_entries([(s.sdef.name, cwd) for s, cwd in live])
    except Exception:  # noqa: BLE001 - the v1 gates still go out
        log.debug("operator gates: v2 rail read failed", exc_info=True)
        rail = {}
    for session, cwd in live:
        name = session.sdef.name
        row = rail.get(name)
        if row is not None and row.get("status") != "error":
            for g in flow_nudge.v2_gates(row):
                gates.append({"session": name, "cwd": row.get("cwd") or cwd,
                              "scope": row.get("scope") or name, "version": 2,
                              "status": row.get("status"), "run": row.get("run"),
                              "workflow": row.get("workflow"), "step_id": g["instance"],
                              "title": g["label"], "reason": row.get("reason"),
                              "goto_request": None, **g,
                              "prompt": _clip(g["prompt"], 1200)})
            continue
        try:
            entry = _slim_cflow_payload(cflow_engine.status(cwd, scope=name))
        except (CflowError, WorkflowError, StateError, OSError):
            continue
        kind = _operator_gate_kind(entry)
        if not kind:
            continue
        ask = entry.get("ask") or {}
        goto = entry.get("goto_request") or {}
        gates.append({"session": name, "cwd": cwd, "scope": name, "kind": kind, "version": 1,
                      "status": entry.get("status"), "run": entry.get("run"),
                      "workflow": entry.get("workflow"), "step_id": entry.get("step_id"),
                      "title": entry.get("title"), "reason": entry.get("reason"),
                      "prompt": _clip(ask.get("prompt") or entry.get("prompt") or entry.get("gate"), 1200),
                      "options": _operator_gate_options(entry) if kind == "selection" else [],
                      "goto_request": ({"step": goto.get("step"), "from": goto.get("from"),
                                        "reason": _clip(goto.get("reason"), 1200)} if goto else None),
                      "ask": entry.get("ask")})
    return gates


async def _operator_work(app, sessions) -> dict:
    """Each session's work progress, for the operator: the status-check
    answers it last reported (the user's commit / tests / merge questions) and
    the board issue it is on — the first open one the board matches to it
    (the linked one first, in the rail's own order), else the most relevant
    closed one: a session that closed its opening issue and took the next
    keeps the old link, so the link alone would report a finished round. The
    board read is the rail's own (cached, one listing per board), so an
    operator poll costs no more than a rail refresh.

    The answers come from the status-check store, not ``session.info()``:
    the info carries none, the session-list handler attaches them to its own
    rows, so reading the info answered every operator with no checks at all
    (claunch-iw5i8.11). Each entry also carries the branch and the recorded
    PRs (``session_prs``, no network) — what the operator's landing lookup
    reads, since a squash merge leaves a branch's commits off master."""
    board = app.get("beads")
    names = [session.sdef.name for session in sessions]

    def recorded():
        from . import work_location
        checkouts = {}
        for s in sessions:
            try:
                record = work_location.read(s.sdef.name)
                checkouts[s.sdef.name] = (work_location.validated(s.sdef.name, s.sdef.cwd)
                                          if record else
                                          s.info().get(work_checkout.FIELD) or _session_cwd(s))
            except work_location.WorkLocationError:
                checkouts[s.sdef.name] = ""
        return (status_checks.digests(names),
                {s.sdef.name: session_prs.for_session(_session_cwd(s), s.sdef.name) for s in sessions},
                checkouts)

    digests, prs, checkouts = await asyncio.to_thread(recorded)
    out = {}
    for session in sessions:
        name = session.sdef.name
        checkout = checkouts[name]
        out[name] = {"checks": [c for c in digests.get(name) or [] if isinstance(c, dict)], "issue": None,
                     "branch": _branch_of(checkout), "prs": prs.get(name) or []}
        if board is None or not board.available() or not session.sdef.cwd:
            continue
        try:
            root = await board.root_for(session.sdef.cwd)
            if not board.has_board(root):
                continue
            rows = await board.issues(root)
        except Exception:  # an unreadable board leaves the issue unknown
            continue
        found = beads_mod.match(rows, name, issue=session.sdef.issue, task=session.sdef.task)
        active = [m for m in found if m.get("status") != "closed"]
        pick = (active or found or [None])[0]
        if pick:
            out[name]["issue"] = {"id": pick.get("id"), "status": pick.get("status"),
                                  "title": pick.get("title")}
    return out


def _session_cwd(session) -> str:
    """A session's directory, canonical — or '' when it has none.

    Canonical because that is the form a run is keyed by, and empty stays
    empty: an empty cwd must not fall through to the resolver's default, the
    *daemon's* own directory, which would silently hand this session the run
    of whoever is working there.
    """
    raw = session.sdef.cwd
    return cflow_state.resolve_cwd(raw) if raw else ""


#: How long a session's git-branch reading stays plausible. A branch moves
#: rarely (a worktree is cut once; an agent switches branches at most a few
#: times a turn), while this reading rides the rail's every-poll list — so
#: the per-cwd result is remembered for a spell rather than spawning a git
#: process per session per poll, which would be the exact cost the poll was
#: built to avoid.
_BRANCH_TTL = 30.0
_branch_cache: Dict[str, Tuple[str, float]] = {}

#: Directories whose reading is in flight. One at a time per directory: a
#: stale entry is served on every poll until the reader lands, and without
#: this each of those polls would start a reader of its own.
_branch_reading: Set[str] = set()


def _read_branch_later(cwd: str) -> None:
    """Start (or leave running) an off-loop reading of ``cwd``'s branch.

    Off the loop because this is a git process, and a git process is a thing
    that can hang: a lock another program holds, a checkout on a filesystem
    that stopped answering. Read inline — as this was — such a git does not
    delay one response, it stops the daemon: the event loop sits inside
    ``subprocess.run`` and every session, every socket and every timer waits
    on it, including the shutdown that would end the wedge. That is not
    hypothetical; it is where a daemon was found, frozen, mid-``rev-parse``.

    So the loop never waits for git. The reading happens in a worker thread
    and lands in the cache for whoever asks next; callers get the last known
    answer meanwhile.
    """
    if cwd in _branch_reading:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # No loop — a CLI or a test calling straight in. Nothing to block,
        # so read it here and answer with it.
        try:
            branch = worktree_mod.current_branch(Path(cwd))
        except Exception:  # noqa: BLE001 — a branch is never worth raising for
            branch = ""
        _branch_cache[cwd] = (branch, time.monotonic())
        return

    def _read() -> str:
        try:
            return worktree_mod.current_branch(Path(cwd))
        except Exception:  # noqa: BLE001 — same: no branch, not an error
            return ""

    def _landed(fut) -> None:
        _branch_reading.discard(cwd)
        try:
            branch = fut.result()
        except Exception:  # noqa: BLE001
            branch = ""
        _branch_cache[cwd] = (branch, time.monotonic())

    _branch_reading.add(cwd)
    loop.run_in_executor(None, _read).add_done_callback(_landed)


def _branch_dir(cwd: str) -> str:
    """``cwd`` when it is an existing directory, else ``''``.

    The stat half of :func:`_branch_of`, for a caller that runs it off the
    loop: on a disk saturated by test runs one ``isdir`` per session of the
    list was seconds of loop stall (claunch-6oxg6)."""
    return cwd if cwd and os.path.isdir(cwd) else ""


def _branch_of(cwd: str, *, checked: bool = False) -> str:
    """The git branch checked out at ``cwd``, or ``''``.

    ``checked``: ``cwd`` already came through :func:`_branch_dir`.

    Empty for a directory that is not a git checkout, for a detached HEAD,
    and for no directory — the three cases the UI must not dress as a branch.
    Also empty for a directory nobody has read yet: the reading is started
    here and answered on a later poll, which costs the rail one refresh to
    show a branch and costs the daemon nothing to wait for it.
    """
    if not cwd or not (checked or os.path.isdir(cwd)):
        return ""
    now = time.monotonic()
    hit = _branch_cache.get(cwd)
    if hit is not None and now - hit[1] < _BRANCH_TTL:
        return hit[0]
    _read_branch_later(cwd)
    return hit[0] if hit is not None else ""


def _scope_sessions(
    manager: SessionManager,
    cwd: str,
    scope: str,
    *,
    live_sessions: Optional[Dict[Tuple[str, str], object]] = None,
    include_held: bool = False,
    include_revivable: bool = False,
) -> list:
    """The session this run maps 1:1 to (scope == session name; a v2 slot of
    this daemon without its ``@<daemon>``), if alive.

    ``include_held`` also answers a held record (daemon/hold.py): a person
    acting on its run is a use of it, and the nudge that follows wakes it
    (:func:`_cflow_nudge_held`, claunch-2xyjw).

    ``include_revivable`` extends that to the endings a person's own answer
    brings back — a paused or killed record, resumed by
    :meth:`SessionManager.resume_soon` (:func:`_cflow_nudge_resumed`,
    claunch-xxxsx). ``failed`` and ``archived`` stay out: one ended on its own
    with an error, the other was filed away on purpose."""
    name = cflow_clock.session_name(scope)
    if not name:
        return []
    if live_sessions is not None:
        return [name] if (cwd, name) in live_sessions else []
    for session in manager.list():
        if (
            session.sdef.name == name
            and (
                not session.exited
                or (include_held and cflow_clock.is_held(session))
                or (include_revivable
                    and session_mod.session_category(session) in _REVIVABLE_CATEGORIES)
            )
            and _session_cwd(session) == cwd
        ):
            return [name]
    return []


#: The ending partitions a person's action on a run brings back
#: (:func:`_scope_sessions`'s ``include_revivable``): paused, and killed —
#: exit without the pause marker, whether the process was killed or ended by
#: itself. A failed record and an archived one are not revived.
_REVIVABLE_CATEGORIES = (
    session_mod.CATEGORY_PAUSED,
    session_mod.CATEGORY_KILLED,
)


# --------------------------------------------------------------------------- #
# what the typing clocks are about to do
# --------------------------------------------------------------------------- #
#: The two clocks that type into a driving session on a timer. Every other
#: clock in :mod:`.cflow_clock` fires on an event a reader can already see —
#: a gate entered, a window opening at a stated time. These two fire out of
#: silence, which is why they are the ones worth publishing a countdown for.
_CLOCK_KINDS = ("reminder", "ping")


def _clock_snapshots(app) -> dict:
    """Both clocks' timer tables, read once per request.

    Missing whenever the daemon was built without them — the test app, and
    any embedding that never started the ticks. That absence is reported as
    ``running: false`` below rather than hidden: "no clock" and "a clock that
    is not going to fire" are the same fact to somebody reading a countdown,
    and inventing a number for either is worse than saying so.
    """
    clocks = app.get("cflow_clocks") or {}
    # One instant for both tables, kept beside them: the ages are relative to
    # it, and _cflow_timers turns them back into absolute times with it.
    now = time.monotonic()
    out = {"now": now}
    for kind in _CLOCK_KINDS:
        clock = clocks.get(kind)
        if clock is None:
            out[kind] = {"running": False, "timers": {}}
            continue
        try:
            out[kind] = {"running": bool(clock.running), "timers": clock.timers(now)}
        except Exception:  # noqa: BLE001 — a readout must never break the poll
            # Swallowed without a trace on purpose: this module keeps no
            # logger, and the failure it can actually take is a table read
            # while the clock's worker thread rewrites it. Reporting "no
            # timers" for one poll is the correct degradation — the next
            # poll, two seconds later, has them.
            out[kind] = {"running": False, "timers": {}}
    return out


def _cflow_timers(
    manager: SessionManager, snaps: dict, cfg: Optional[dict],
    cwd: str, scope: str, payload: dict, *,
    live_sessions: Optional[Dict[Tuple[str, str], object]] = None,
) -> dict:
    """The two clocks' standing with one run, as the dashboard states it.

    Three sources, deliberately kept apart. The *policy* (on? how often?)
    comes from the config read this instant, through the same
    :func:`cflow_clock.reminder_policy` the clock itself uses — so a reader
    and the clock cannot disagree about the interval, floor included. The
    *timer* comes from the clock's in-memory table. The *reason it is quiet*
    comes from the run's own position and its session's status, because the
    honest answer to "is the nudge timer working" is usually neither yes nor
    no: it is armed and correctly saying nothing, and which of the several
    ways that happens is the whole content of the answer.

    The times are absolute (``due_at``, ``fired_at``: epoch seconds,
    :mod:`.wallclock`), so an unchanged timer reads the same bytes on every
    poll; the page subtracts its own clock (claunch-4thlk.1). ``due_at`` may
    be in the past. That is not a bug to clamp away: past it the clock is due
    and has not delivered — held for a session that stopped, or inside the
    fifteen seconds until the next poll — and a floor of "now" would hide
    exactly the stretch a reader is trying to see.
    """
    cfg = cfg or {}
    key = (cwd, scope)
    actionable = cflow_clock._actionable(payload)
    session = (
        live_sessions.get((cwd, scope))
        if live_sessions is not None
        else cflow_clock.session_for(manager, cwd, scope)
    )
    try:
        busy = session is not None and session.status() != STATUS_IDLE
    except Exception:  # noqa: BLE001 — raced with an exit
        busy = False

    now = snaps.get("now")
    if now is None:
        now = time.monotonic()

    def base(kind, enabled, interval):
        snap = snaps.get(kind) or {}
        timer = (snap.get("timers") or {}).get(key)
        fired_ago = (timer or {}).get("fired_ago")
        view = {
            "running": bool(snap.get("running")),
            "enabled": bool(enabled),
            "interval": interval,
            "due_at": None,
            "fired_at": None if fired_ago is None else wallclock.wall(now - fired_ago),
            "state": "",
        }
        due_in = None
        if timer is not None and interval > 0:
            due_in = interval - timer["armed_ago"]
            view["due_at"] = wallclock.wall(now + due_in)
        return view, timer, due_in

    awaits = payload.get("awaits") or {}
    enabled, interval = cflow_clock.reminder_policy(payload, cfg)
    rem, timer, due_in = base("reminder", enabled, interval)
    if not rem["running"]:
        rem["state"] = "stopped"
    elif not enabled:
        rem["state"] = "off"
    elif not actionable:
        # A gate, a selection, a responder's answer. The clock stays out of
        # these on purpose (see cflow_clock._ACTIONABLE); reporting "off"
        # here would blame the configuration for a silence the protocol owns.
        rem["state"] = "blocked"
    elif timer is None:
        rem["state"] = "arming"
    elif interval <= 0:
        # The one configuration where this clock says nothing but news: no
        # repeat, and an `awaits` probe watching for the thing to move.
        rem["state"] = "watching"
    elif due_in > 0:
        rem["state"] = "counting"
    else:
        rem["state"] = "held" if not busy else "due"
    # Which block is coming, not just when. The reminder restates the step in
    # full the first time it speaks at a position and says the short form
    # after that (:class:`cflow_clock.ReminderClock`), and a countdown that
    # cannot tell the two apart understates the next fire by more than half.
    rem["form"] = "short" if (timer or {}).get("restated") else "full"
    if awaits.get("probe"):
        rem["awaits"] = awaits.get("describe") or awaits.get("probe")
        rem["probe_code"] = (timer or {}).get("probe_code")

    enabled, interval = cflow_clock.ping_policy(cfg)
    ping, timer, due_in = base("ping", enabled, interval)
    if not ping["running"]:
        ping["state"] = "stopped"
    elif not enabled:
        ping["state"] = "off"
    elif not actionable or session is None:
        ping["state"] = "blocked"
    elif timer is None:
        ping["state"] = "arming"
    elif timer.get("working"):
        # Armed but not counting: this clock measures an unbroken stretch of
        # *stopped*, and somebody is at work. The number is real, it is just
        # being reset every pass, and a countdown drawn without this reads as
        # a clock that has frozen.
        ping["state"] = "waiting"
    elif due_in > 0:
        ping["state"] = "counting"
    else:
        ping["state"] = "due"
    return {"reminder": rem, "ping": ping}


async def h_cflow_runs(request: web.Request) -> web.Response:
    """All monitorable cflow runs, keyed by (directory, scope): the
    machine-local run registry, plus every scope with state in an explicit
    ``?cwd=`` (reported even when idle). A run's ``scope`` is the managed
    session it belongs to (``default`` = started outside any session).

    A run nobody is driving carries ``orphaned: true``
    (:func:`cflow_clock.run_orphaned`), which the dashboard's Orphans tab
    lists. That tab is the standing view of the set; the run event clock
    pushes only a crash, once, at the exit.
    """
    manager: SessionManager = request.app["manager"]
    # Resolve the session registry once for the whole sweep.  The old path
    # called ``manager.list()`` once per run to bind a scope, then ``get()``
    # once more per run for its timers.  A busy machine has hundreds of run
    # slots, so that repeated sorting and delayed-Codex discovery dominated
    # the endpoint even when every run file was cached.
    # Every registered session can have a rail card, including held, killed,
    # paused and archived records. Bind runs by directory and name regardless
    # of process state; retain the existing live/paused timer lookup separately.
    def _live_or_paused(session) -> bool:
        if not session.exited:
            return True
        return bool(getattr(session, "paused_at", None)) and not getattr(
            session, "archived_at", None
        )

    rail_view = request.query.get("view") == "rail"
    explicit_raw = request.query.get("cwd") or ""
    wanted = request.query.get("scope") if explicit_raw else None
    if wanted and not cflow_state.valid_scope(wanted):
        if not _valid_cflow2_scope(wanted):
            return json_error(400, f"invalid scope: {wanted!r}")
        # A v2 slot ('s15@main'): it has no v1 run to list.
        wanted = ""
    # The registry is the loop's: take the list here, and read the
    # directories it names (a realpath walk per session) in the worker.
    sessions = list(manager.list())

    def gather():
        # Registry and run-state reads are filesystem operations: the session
        # directories resolve through realpath, and the complete Flows view
        # can include hundreds of slots and takes seconds on a cold cache, so
        # keep that work off the event loop that also pumps terminals
        # (claunch-6oxg6.1 moved the directory resolution here too).
        rail = {}
        for session in sessions:
            cwd = _session_cwd(session)
            if cwd:
                rail[(cwd, session.sdef.name)] = session
        keys: list = []
        for cwd, scope in cflow_state.known_runs():
            if (cwd, scope) not in keys:
                keys.append((cwd, scope))
        explicit = ""
        if explicit_raw:
            explicit = cflow_state.resolve_cwd(explicit_raw)
            if wanted:
                scopes = [wanted]
            elif wanted == "":
                scopes = []
            else:
                scopes = (
                    cflow_state.scopes_in(explicit) or [cflow_state.DEFAULT_SCOPE]
                )
            for scope in scopes:
                if (explicit, scope) not in keys:
                    keys.append((explicit, scope))
        try:
            cfg = store.daemon_config()
        except store.StoreError:
            cfg = None  # unreadable config: the clocks read "off", never a guess
        return rail, keys, explicit, cfg

    rail_sessions, keys, explicit, cfg = await asyncio.to_thread(gather)
    live_sessions = {
        key: session for key, session in rail_sessions.items()
        if _live_or_paused(session)
    }

    # The background poll annotates all registered session rows. Historical
    # unbound runs remain available from the Flows page through the default
    # response, but they no longer require state/journal reads or network
    # transfer in every tab every two seconds.
    if rail_view and not explicit:
        keys = [key for key in keys if key in rail_sessions]

    # Read once for the whole sweep, not per run: the config is one file
    # (read above, in the worker) and the clocks are two tables, and this
    # handler is on a two-second poll.
    snaps = _clock_snapshots(request.app)

    def build_entries() -> list:
        runs = []
        for cwd, scope in keys:
            entry = _cflow_entry(
                manager,
                cwd,
                scope,
                reports=not rail_view,
                slim=True,
                live_sessions=rail_sessions if rail_view else live_sessions,
            )
            # An idle slot is only interesting when it was asked about explicitly,
            # or when a human's start request is waiting to be picked up there.
            if (
                entry.get("status") == "idle"
                and cwd != explicit
                and not entry.get("pending_start")
            ):
                continue
            if entry.get("status") not in ("idle", "error"):
                entry["timers"] = _cflow_timers(
                    manager, snaps, cfg, cwd, scope, entry,
                    live_sessions=live_sessions,
                )
                # Carried on the entry so the Flows page can list the runs
                # nobody is driving without re-deriving the rule. Skipped
                # on the rail poll, which does not render the Orphans tab.
                if not rail_view and cflow_clock.run_orphaned(
                    manager, cwd, scope, entry
                ):
                    entry["orphaned"] = True
            runs.append(entry)
        return runs

    runs = await asyncio.to_thread(build_entries)
    body = {"runs": runs}
    if fleet_partial(request.app):
        # Runs are bound to sessions by the registry, which is still being
        # read: this list is not the whole set yet (fleet_partial).
        body["partial"] = True
    return json_response(body)


def _cflow_entry(
    manager: SessionManager, cwd: str, scope: str, *, reports: bool = True,
    slim: bool = False,
    live_sessions: Optional[Dict[Tuple[str, str], object]] = None,
) -> dict:
    """One (cwd, scope) slot as the dashboard sees it: live status, the recent
    step reports, and any pending start request.

    ``reports=False`` skips reading the run's journal — a whole file, parsed
    per slot per poll — for the callers that show a track rather than prose.
    ``slim=True`` is the shape the two-second list poll takes: the same entry
    with the free text no list card draws cut out of it (see
    ``_CFLOW_LIST_DROP``) and its reports clipped to what one card shows.
    """
    entry = {
        "cwd": cwd,
        "scope": scope,
        "sessions": _scope_sessions(
            manager, cwd, scope, live_sessions=live_sessions,
        ),
    }
    try:
        payload = cflow_engine.status(cwd, scope=scope)
    except (CflowError, WorkflowError, StateError, OSError) as exc:
        return {**entry, "status": "error", "error": str(exc)}
    if slim:
        payload = _slim_cflow_payload(payload)
    if not reports:
        return {**entry, **payload}
    recent = [
        {
            "step": e.get("step"),
            "visit": e.get("visit"),
            "summary": e.get("summary"),
            "details": e.get("details"),
            "at": e.get("at"),
        }
        for e in cflow_state.read_journal(cwd, scope, run_id=payload.get("run"))
        if e.get("event") == "step_report"
    ]
    if slim:
        recent = [
            {
                **r,
                "summary": _clip(r.get("summary"), _CFLOW_LIST_SUMMARY),
                "details": _clip(r.get("details"), _CFLOW_LIST_DETAILS),
            }
            for r in recent[-_CFLOW_LIST_REPORTS:]
        ]
        return {**entry, **payload, "reports": recent}
    return {**entry, **payload, "reports": recent[-_CFLOW_REPORT_TAIL:]}


def _slim_cflow_payload(payload: dict) -> dict:
    """Fields a run-list card or rail badge can render."""
    payload = {k: v for k, v in payload.items() if k not in _CFLOW_LIST_DROP}
    if payload.get("checklist"):
        payload["checklist"] = _slim_checklist(payload["checklist"])
    return payload


#: Per-item fields the list poll does not carry. The card draws a checkbox, a
#: description and the exit code; the command and its captured output are for
#: the run's own view, which is not polled. Left in, a gate whose items print
#: anything at all would multiply that output by every run in the list, every
#: two seconds — the same cost the whole of _CFLOW_LIST_DROP exists to avoid.
_CFLOW_LIST_ITEM_DROP = ("check", "output")


def _slim_checklist(checklist: dict) -> dict:
    return {
        **checklist,
        "items": [
            {k: v for k, v in item.items() if k not in _CFLOW_LIST_ITEM_DROP}
            for item in (checklist.get("items") or [])
        ],
    }


def _clip(text, limit: int):
    """``text`` shortened to ``limit`` characters, with the cut marked."""
    if not isinstance(text, str) or len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _serialize_workflow(wf) -> dict:
    steps = []
    for s in wf.steps.values():
        entry = {
            "id": s.id,
            "title": s.title,
            "instructions": s.instructions,
            "gate": s.gate,
            "ask": _serialize_ask(s.ask),
            "verify": s.verify.command if s.verify else None,
            "next": s.next,
            "select": None,
            # A timed wait's schedule, so a *drawing* can say what the
            # engine's payload already says in prose: this step sits until
            # the daemon moves it, `every` seconds per fire, `max` fires per
            # round. `select` and `timer` are mutually exclusive (model
            # validation), so the two fields never both carry a value.
            "timer": (
                {
                    "every": s.timer.every,
                    "max": s.timer.max,
                    "then": s.timer.then,
                    "after": s.timer.after,
                }
                if s.timer
                else None
            ),
            # A checklist is the step's exit, so a workflow view that omitted
            # it would draw the step as a dead end.
            "checklist": (
                {
                    "prompt": s.checklist.prompt,
                    "then": s.checklist.then,
                    "poll": s.checklist.poll,
                    "items": [
                        {"id": i.id, "describe": i.describe, "check": i.check,
                         **({"by": list(i.by)} if i.manual else {})}
                        for i in s.checklist.items
                    ],
                }
                if s.checklist
                else None
            ),
        }
        if s.select:
            entry["select"] = {
                "prompt": s.select.prompt,
                "chooser": s.select.chooser,
                "from": _serialize_from(s.select.delegate),
                "otherwise": (
                    s.select.delegate.otherwise if s.select.delegate else None
                ),
                "options": [
                    {
                        "name": o.name,
                        "description": o.description,
                        "next": o.next,
                        # The cadence, so a *drawing* can say what the run
                        # page's prose already says: this branch is paced,
                        # and a choice made inside its interval is held
                        # rather than taken. Without it the graph has no way
                        # to know, and a reader looking at the picture sees
                        # an ordinary branch. Null on the options (most of
                        # them) that declare none.
                        "interval": o.interval,
                    }
                    for o in s.select.options.values()
                ],
            }
        steps.append(entry)
    return {
        "name": wf.name,
        "description": wf.description,
        "start": wf.start,
        "max_visits": wf.max_visits,
        "recur": wf.recur,
        "default_role": wf.default_role,
        "default_child_cflow": wf.default_child_cflow,
        "priority": wf.priority,
        "filter_roles": (
            {"type": wf.filter_roles.type, "roles": list(wf.filter_roles.roles)}
            if wf.filter_roles
            else None
        ),
        "warnings": wf.warnings,
        # `deprecations` deliberately NOT served here. This feeds the run
        # pages, and advice about how a file is written does not belong in
        # front of somebody watching it execute — it would be on screen for
        # every run of every workflow that still spells a gate the old way.
        # `claunch cflow show` is where its author reads it.
        "steps": steps,
    }


def _serialize_from(delegate) -> list:
    """A delegation's preference list as lines a reader can scan.

    The fallback is served separately (``otherwise``) rather than appended
    here: the list is who gets *asked*, and a reader that draws it as a chain
    of responders must not end up drawing the human as one of them.
    """
    if delegate is None:
        return []
    return [c.describe() for c in delegate.candidates]


def _serialize_ask(ask) -> dict | None:
    if ask is None:
        return None
    return {
        "prompt": ask.prompt,
        "from": _serialize_from(ask.delegate),
        "otherwise": ask.delegate.otherwise,
        "timeout": ask.delegate.timeout,
        "on_decline": ask.on_decline,
    }


async def h_cflow_run_detail(request: web.Request) -> web.Response:
    """Everything the dashboard's run page needs: live status, the full
    workflow graph, the step reports, and the run journal."""
    raw = request.query.get("cwd")
    if not raw:
        return json_error(400, "'cwd' query parameter required")
    cwd = cflow_state.resolve_cwd(raw)
    scope = request.query.get("scope") or cflow_state.DEFAULT_SCOPE
    if not cflow_state.valid_scope(scope):
        if not _valid_cflow2_scope(scope):
            return json_error(400, f"invalid scope: {scope!r}")
        # A v2 slot name ('s15@main'): no v1 run can live there, so this is
        # the idle answer below, pointing the view at /api/cflow2/run.
        return json_response({
            "cwd": cwd, "scope": scope, "status": "idle",
            "sessions": _scope_sessions(request.app["manager"], cwd, scope),
            "pending_start": None,
            **({"v2": True} if cflow2_web.has_run(cwd, scope) else {}),
        })
    manager: SessionManager = request.app["manager"]
    sessions = _scope_sessions(manager, cwd, scope)
    payload = cflow_engine.status(cwd, scope=scope)
    if payload.get("status") == "idle":
        idle = {
            "cwd": cwd,
            "scope": scope,
            "status": "idle",
            "sessions": sessions,
            "pending_start": payload.get("pending_start"),
        }
        # No v1 run, but a v2 one: said here so a view that asked the v1
        # endpoint can turn to /api/cflow2/run instead of reading "idle".
        if cflow2_web.has_run(cwd, scope):
            idle["v2"] = True
        return json_response(idle)
    workflow = _serialize_workflow(cflow_state.load_snapshot(cwd, scope))
    journal = cflow_state.read_journal(cwd, scope, run_id=payload.get("run"))
    try:
        reminder_defaults = _reminder_defaults()
    except store.StoreError:
        reminder_defaults = None  # broken config must not hide the run page

    def _cfg_or_none():
        try:
            return store.daemon_config()
        except store.StoreError:
            return None
    reports = [
        {
            "step": e.get("step"),
            "visit": e.get("visit"),
            "summary": e.get("summary"),
            "details": e.get("details"),
            "at": e.get("at"),
        }
        for e in journal
        if e.get("event") == "step_report"
    ]
    return json_response(
        {
            "cwd": cwd,
            "scope": scope,
            "sessions": sessions,
            "run": payload,
            "pending_start": payload.get("pending_start"),
            "workflow": workflow,
            "reports": reports,
            "journal": journal[-200:],
            # exactly what the manual Nudge button would type — shown to the
            # user for confirmation before sending
            "nudge_message": cflow_engine.NUDGE_CONTINUE,
            # so the run page's reminder control can show the effective
            # values without a second fetch (the override rides in `run`)
            "reminder_defaults": reminder_defaults,
            # ...and what those settings are actually doing right now: armed,
            # counting, held, or not running at all. The settings alone cannot
            # say which.
            "timers": _cflow_timers(
                manager, _clock_snapshots(request.app), _cfg_or_none(),
                cwd, scope, payload,
            ),
        }
    )


async def _cflow_action_cwd(request: web.Request):
    body = await _json_body(request)
    raw = str(body.get("cwd") or "")
    if not raw:
        return None, json_error(400, "'cwd' required in the JSON body")
    cwd = Path(raw).resolve()
    # Checked before anything touches the slot: acting on a run in a directory
    # that is not there is always a mistake, and the first thing a mutating
    # action does is take the slot's lock — which would otherwise create
    # `<typo>/.cflow/runs/<scope>/` on the way to failing.
    if not cwd.is_dir():
        return None, json_error(400, f"no such directory: {cwd}")
    # Same reason, one level up: the scope becomes the *next* path component,
    # and every action below writes through it (the lock, the request file,
    # the run itself). The v2 handlers share this, and a v2 slot is named
    # '<session>@<daemon>' ('+side', '~delegation'), which the v1 check
    # refuses: cflow2's own check is the one that knows those names.
    scope = str(body.get("scope") or "") or cflow_state.DEFAULT_SCOPE
    if not (cflow_state.valid_scope(scope) or _valid_cflow2_scope(scope)):
        return None, json_error(400, f"invalid scope: {scope!r}")
    return (str(cwd), scope, body), None


def _valid_cflow2_scope(scope: str) -> bool:
    try:
        cflow2_store.normalize_scope(scope)
    except cflow2_store.StoreError:
        return False
    return True


async def _nudge_sessions(
    manager: SessionManager, cwd: str, scope: str, message: str
) -> list:
    """Queue a resume nudge for the run's own session (scope == session
    name, 1:1), so an agent that stopped its turn picks the run back up.
    Default-scope runs belong to no session — nothing to nudge.

    A driver that is not running is brought back rather than skipped: a person
    answering the gate of a held, paused or killed session is a use of that
    session, and the nudge rides into the woken one (claunch-2xyjw for hold,
    claunch-xxxsx for paused and killed). A failed or archived record is left
    as it is — the answer is recorded and the run waits for a person."""
    nudged = []
    for name in _scope_sessions(manager, cwd, scope, include_held=True,
                                include_revivable=True):
        try:
            session = manager.get(name)
        except Exception:  # noqa: BLE001 — raced with a removal
            continue
        if cflow_clock.is_held(session):
            if _cflow_nudge_held(manager, name, message):
                nudged.append(name)
        elif session.exited:
            if _cflow_nudge_resumed(manager, name, message):
                nudged.append(name)
        elif session.queue_delivery(message):
            nudged.append(name)
    return nudged


def _cflow_nudge_resumed(manager: SessionManager, name: str, message: str) -> bool:
    """Resume a paused or killed driver for a person's action on its run and
    queue the nudge into the resumed session (claunch-xxxsx). The sibling of
    :func:`_cflow_nudge_held`: without it the answer lands on disk and the run
    waits on a session that is not there."""
    try:
        return bool(manager.resume_soon(name, by="cflow", deliver=message))
    except Exception:  # noqa: BLE001 — a failed resume leaves the record down
        log.exception("resume of exited session %r for a cflow nudge failed", name)
        return False


def _cflow_nudge_held(manager: SessionManager, name: str, message: str) -> bool:
    """Wake a held driver for a person's action on its run and queue the
    nudge into the woken session (claunch-2xyjw). Without this the action
    lands on disk and the run waits until something else wakes it."""
    try:
        return bool(manager.wake_soon(name, by="cflow", deliver=message))
    except Exception:  # noqa: BLE001 — a failed wake leaves it held
        log.exception("wake of held session %r for a cflow nudge failed", name)
        return False


def _schedule_cflow_nudges(
    app: web.Application,
    cwd: str,
    scope: str,
    message: str,
    *,
    force: bool = False,
) -> list:
    """Schedule a cflow nudge without holding the dashboard request open.

    A session is already the run's driver once its canonical ``cwd`` and its
    name match the slot. ``Session.deliver`` owns readiness and input-safety
    waits, which can otherwise make an Archive or Start button appear not to
    have acted. ``force`` is reserved for an operator's explicit cflow
    action: it keeps the message whole by submitting an existing draft first,
    then delivers the requested transition promptly.

    Returning matching names distinguishes a pending delivery from a default
    or stale slot, where no session is available to receive it at all.
    """
    manager: SessionManager = app["manager"]
    scheduled = []
    tasks: Set[asyncio.Task] = app["cflow_nudge_tasks"]
    for name in _scope_sessions(manager, cwd, scope, include_held=True):
        try:
            session = manager.get(name)
        except Exception:  # noqa: BLE001 — raced with a removal
            continue
        if cflow_clock.is_held(session):
            # A woken session has no draft to keep whole: ``force`` has
            # nothing to do there.
            if _cflow_nudge_held(manager, name, message):
                scheduled.append(name)
            continue
        task = asyncio.create_task(_deliver_cflow_nudge(session, message, force=force))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        scheduled.append(name)
    return scheduled


async def _deliver_cflow_nudge(session, message: str, *, force: bool = False) -> None:
    """Submit an operator-forced nudge or queue an ordinary notification.

    The session owns readiness and draft waits. Neither path retries a PTY
    write after an I/O error, which could duplicate a partial message.
    """
    if force:
        await session.deliver(message, force=True)
    else:
        session.queue_delivery(message)


#: Composed workflow lists, cwd -> (stamp, entries). See
#: :func:`_startable_workflows` for what the stamp covers.
_WORKFLOW_LISTS: Dict[str, Tuple[tuple, list]] = {}

#: Files a cwd's answer was composed from last time, so a base that is edited
#: without any of the *found* files changing still invalidates the entry.
_WORKFLOW_BASES: Dict[str, Set[str]] = {}


def _file_stamp(paths) -> tuple:
    """Each path with its mtime and size — absent files stamped as absent,
    so a file appearing or going away is a change like any other."""
    out = []
    for path in sorted({str(p) for p in paths}):
        try:
            st = os.stat(path)
        except OSError:
            out.append((path, None, None))
        else:
            out.append((path, st.st_mtime_ns, st.st_size))
    return tuple(out)


def _startable_workflows(cwd: str) -> list:
    """What can be started here, each entry saying which file it would run.

    ``origin``/``shadowed`` travel with the path because the dashboard is
    where somebody picks a workflow by name — the one surface where two
    same-named files in two layers look like one thing.

    Cached against the files it was composed from. Resolving which files
    those are costs under a millisecond; composing them costs 161ms for the
    sixteen declared in this repository, and the session detail panel asks
    for this every five seconds (measured 2026-09-20). That composition is
    synchronous Python, so it is not merely slow for its own caller -- it
    holds the event loop, and every terminal the daemon is pumping stops for
    the length of it. A workflow file changes when somebody edits one; the
    poll is not what should be paying to find that out.
    """
    located = list(cflow_state.resolved_workflows(cwd))
    watched = [f.path for f in located]
    for f in located:
        watched.extend(f.shadows)
    watched.extend(_WORKFLOW_BASES.get(cwd) or ())
    stamp = _file_stamp(watched)
    hit = _WORKFLOW_LISTS.get(cwd)
    if hit is not None and hit[0] == stamp:
        return hit[1]

    bases: Set[str] = set()
    flows = []
    for found in located:
        entry = {
            "name": found.name,
            "path": str(found.path),
            "origin": found.origin,
            "shadowed": [str(p) for p in found.shadows],
        }
        try:
            composed = cflow_state.compose_located(found, cwd)
            bases.update(str(b) for b in composed.bases)
            wf = composed.workflow
            if composed.layered:
                entry["extends"] = [str(p) for p in composed.bases]
            entry["description"] = wf.description
            entry["steps"] = wf.step_count()
            entry["recur"] = wf.recur
            # What a role-aware picker needs: who this workflow volunteers
            # itself to, its rank among rivals, and the filter that decides
            # whether volunteering even applies.
            entry["default_role"] = wf.default_role
            entry["default_child_cflow"] = wf.default_child_cflow
            entry["priority"] = wf.priority
            entry["filter_roles"] = (
                {
                    "type": wf.filter_roles.type,
                    "roles": list(wf.filter_roles.roles),
                }
                if wf.filter_roles
                else None
            )
        except WorkflowError as exc:
            entry["error"] = str(exc)
        # v1 beside v2 (docs/cflow-v2.md section 10): the format is
        # deprecated, the workflows keep running.
        cflow2_web.v1_marks(entry)
        flows.append(entry)
    # Stamped again with the bases this composition turned out to read, so
    # the next call watches them too. A base found now that was not watched
    # a moment ago makes this entry a miss once, and a hit after that.
    _WORKFLOW_BASES[cwd] = bases
    _WORKFLOW_LISTS[cwd] = (_file_stamp(watched + sorted(bases)), flows)
    return flows


async def h_cflow_workflows(request: web.Request) -> web.Response:
    """Workflows startable in a directory (project + global) — feeds the
    dashboard's start picker."""
    # An absent cwd means the daemon's own directory, which is exactly what a
    # session created with no directory runs in — so the create form's
    # "(daemon cwd)" asks about the workflows it would really see.
    raw = request.query.get("cwd")
    cwd = cflow_state.resolve_cwd(raw)
    return json_response({
        "workflows": await asyncio.to_thread(_startable_all, cwd),
        # What the package's v2 directory changed on disk since this daemon
        # pinned it at start, or null (claunch-nzrdb): an added file (a
        # workflow, library or procedure) is not used until the daemon restarts.
        "package_pin": await asyncio.to_thread(cflow2_layers.package_drift),
        # Settings' per-role auto-pick overrides, served with the list they
        # pick from so the form and the CLI wizard apply them in one read.
        "role_workflows": _role_workflows_or_none(),
    })


def _role_workflows_or_none() -> dict:
    """The overrides, or none when the config file cannot be read: the list
    is what the picker needs, and an unreadable file must not take it away."""
    try:
        return store.role_workflows()
    except store.StoreError as exc:
        log.warning("could not read daemon.role_workflows: %s", exc)
        return {}


def _startable_all(cwd: str) -> list:
    """v1 and v2 workflows startable in ``cwd``, one list, told apart by
    ``version`` (docs/cflow-v2.md section 9). v1 first, so a picker that
    takes the first match by name keeps v1 on a name both formats declare --
    the same rule the start path applies (:func:`cflow2_web.choose`)."""
    flows = list(_startable_workflows(cwd))
    try:
        flows.extend(cflow2_web.startable(cwd))
    except Exception as exc:  # noqa: BLE001 - a broken v2 layer must not hide v1
        log.warning("could not list cflow v2 workflows in %s: %s", cwd, exc)
    return flows


async def h_cflow_definitions(request: web.Request) -> web.Response:
    """Source declarations for the editor, including shadowed layers."""
    cwd = cflow_state.resolve_cwd(request.query.get("cwd"))
    try:
        # Compiles every v2 file (cached by layer stamp): off the event loop.
        v2 = await asyncio.to_thread(cflow2_web.definitions, cwd)
    except Exception as exc:  # noqa: BLE001 - a broken v2 layer must not hide v1
        log.warning("could not list cflow v2 definitions in %s: %s", cwd, exc)
        v2 = []
    return json_response({
        "definitions": cflow_editor.declarations(cwd), "cwd": cwd,
        # Read-only in the editor (GET /api/cflow2/definition); the v1 rows
        # above are the deprecated format, still editable.
        "definitions_v2": v2,
        "deprecated_note": cflow2_web.DEPRECATED_NOTE,
    })


async def h_cflow_definition(request: web.Request) -> web.Response:
    cwd = cflow_state.resolve_cwd(request.query.get("cwd"))
    try:
        return json_response(cflow_editor.read(
            cwd, request.query.get("name", ""), request.query.get("layer", ""),
            request.query.get("path", "")))
    except (WorkflowError, OSError) as exc:
        return json_error(404, str(exc))


async def _cflow_definition_body(request: web.Request):
    try:
        body = await request.json()
    except (ValueError, web.HTTPError):
        return None, json_error(400, "invalid JSON body")
    if not isinstance(body, dict) or not all(isinstance(body.get(k), str)
                                              for k in ("name", "layer", "text")):
        return None, json_error(400, "name, layer and text strings are required")
    return body, None


async def h_cflow_definition_validate(request: web.Request) -> web.Response:
    body, err = await _cflow_definition_body(request)
    if err:
        return err
    cwd = cflow_state.resolve_cwd(body.get("cwd"))
    try:
        return json_response({"valid": True, "validation": cflow_editor.validate(
            cwd, body["name"], body["layer"], body["text"], body.get("path", ""))})
    except (WorkflowError, OSError) as exc:
        return json_response({"valid": False, "error": str(exc)}, status=400)


async def h_cflow_definition_save(request: web.Request) -> web.Response:
    body, err = await _cflow_definition_body(request)
    if err:
        return err
    if not isinstance(body.get("revision"), str):
        return json_error(400, "revision is required")
    cwd = cflow_state.resolve_cwd(body.get("cwd"))
    try:
        return json_response(cflow_editor.save(
            cwd, body["name"], body["layer"], body["text"], body["revision"],
            body.get("path", "")))
    except cflow_editor.EditConflict as exc:
        return json_error(409, str(exc))
    except (WorkflowError, OSError) as exc:
        return json_error(400, str(exc))


async def h_cflow_request(request: web.Request) -> web.Response:
    """Ask the scope's agent to start a workflow, and nudge it to look.

    The preferred of the two creation paths (see ``h_cflow_start`` for the
    other): nothing is written except the request itself, the agent performs
    the ``start``, and so the run on disk and the run the agent believes it is
    driving are the same object by construction.
    """
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    workflow = str(body.get("workflow") or "")
    if not workflow:
        return json_error(400, "'workflow' required in the JSON body")
    context = str(body.get("context") or "") or None
    # cflow v2 has no start-request file for the agent to pick up, so a v2
    # workflow asked for here is started directly and the session nudged --
    # the same thing /api/cflow/start does for it.
    v2 = await _cflow2_start(request, cwd, scope, body, context)
    if v2 is not None:
        return v2
    payload = cflow_engine.request_start(
        workflow, context=context, by="web", cwd=cwd, scope=scope
    )
    name = (payload.get("request") or {}).get("workflow") or workflow
    payload["nudge_scheduled_sessions"] = _schedule_cflow_nudges(
        request.app, cwd, scope, cflow_engine.nudge_for_request(name), force=True
    )
    return json_response(payload)


async def h_cflow_request_cancel(request: web.Request) -> web.Response:
    """Withdraw a pending start request (only until the agent acts on it)."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, _ = resolved
    payload = cflow_engine.cancel_request(by="web", cwd=cwd, scope=scope)
    return json_response(payload)


async def h_cflow_start(request: web.Request) -> web.Response:
    """Start a run *directly* from the dashboard, then nudge the scope's
    session so its agent picks the run up. 400 while a run is still active in
    (cwd, scope) — archive it first; the web deliberately has no force path.

    This writes a run the agent has not read, which is why the dashboard
    offers it as the fallback: for a scope with no live session (an agent that
    will attach later, an orchestrator script) and for a human who explicitly
    wants the run to exist now. When a session *is* live, prefer
    ``/api/cflow/request``.
    """
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    workflow = str(body.get("workflow") or "")
    if not workflow:
        return json_error(400, "'workflow' required in the JSON body")
    context = str(body.get("context") or "") or None
    v2 = await _cflow2_start(request, cwd, scope, body, context)
    if v2 is not None:
        return v2
    payload = cflow_engine.start(workflow, context=context, cwd=cwd, scope=scope)
    payload["nudge_scheduled_sessions"] = _schedule_cflow_nudges(
        request.app, cwd, scope, cflow_engine.NUDGE_STARTED, force=True
    )
    return json_response(payload)


#: Typed into the scope's session after the dashboard starts a v2 run there.
NUDGE_CFLOW2_STARTED = (
    "cflow2: a new v2 workflow run was started for this session - call the "
    "flow_status tool and drive it with flow_report / flow_select"
)
NUDGE_CFLOW2_ANSWERED = (
    "cflow2: the user answered your run's open question from the dashboard - "
    "call the flow_status tool and continue"
)
#: A choice the user took from the dashboard: which option, and the note they
#: typed with it -- their instruction to the agent (claunch-e437w).
NUDGE_CFLOW2_PICKED = (
    "cflow2: the user picked '{option}' for {label} from the dashboard{note} - "
    "call the flow_status tool and continue (its person_picks keeps the pick "
    "and the whole note)"
)
#: The run page's Nudge button on a v2 run (the v1 line names /cflow).
NUDGE_CFLOW2_CONTINUE = (
    "cflow2: continue your v2 workflow run - call the flow_status tool and drive "
    "it with flow_report / flow_select"
)
NUDGE_CFLOW2_FORCED = (
    "cflow2: the user moved your run from the dashboard - what you were doing "
    "there is cancelled; call the flow_status tool and continue from its tasks"
)
NUDGE_CFLOW2_DEFINITION = (
    "cflow2: the user applied an updated definition to your live run from the "
    "dashboard - the workflow, its gates and its capabilities changed under you, "
    "the run keeps its place; call the flow_status tool and continue from its tasks"
)
NUDGE_CFLOW2_MOVE_APPROVED = (
    "cflow2: the user approved your move request from the dashboard - the run "
    "moved where you asked; call the flow_status tool and continue from its tasks"
)
NUDGE_CFLOW2_REPORT_APPROVED = (
    "cflow2: the user granted your report request from the dashboard - the task "
    "was reported as you asked (its verify may still be running); call the "
    "flow_status tool and continue from its tasks"
)
NUDGE_CFLOW2_MOVE_DENIED = (
    "cflow2: the user refused your move request from the dashboard - the run "
    "stays where it was; call the flow_status tool, read the refusal "
    "(move_request) and continue on the declared route"
)
NUDGE_CFLOW2_REPORTED = (
    "cflow2: the user reported your run's task from the dashboard - stop working "
    "on it; call the flow_status tool and continue"
)
#: A start input the user changed from the dashboard (claunch-umq1f).
NUDGE_CFLOW2_INPUT_SET = (
    "cflow2: the user changed your run's start input {name} to {value} from the "
    "dashboard - steps read it from now on; call the flow_status tool and continue"
)
NUDGE_CFLOW2_ABORTED = (
    "cflow2: the user aborted your v2 workflow run from the dashboard - stop "
    "working on it; flow_status shows it aborted"
)


def _scope_profile(manager: SessionManager, scope: str) -> Optional[str]:
    try:
        return manager.get(cflow_clock.session_name(scope)).sdef.profile or None
    except Exception:  # noqa: BLE001 - a scope with no session: ambient caps
        return None


def _scope_home_mesh(request: web.Request, scope: str) -> Optional[str]:
    """The one team mesh the session a run scope names is in, or None (no
    session, none, several). A v2 run pins it at start so its asks keep
    routing there after the session joins another mesh (claunch-5itbf)."""
    from ..cflow2 import store as cflow2_store

    try:
        session = cflow2_store.session_of(cflow2_store.normalize_scope(scope))
        rows = [row for row in _mesh_mgr(request).meshes_for_session(session)
                if not row.get("parent_channel")]
    except Exception:  # noqa: BLE001 - no session behind the scope: nothing to pin
        return None
    return rows[0]["mesh"] if len(rows) == 1 else None


async def _cflow2_start(request: web.Request, cwd: str, scope: str, body: dict,
                        context: Optional[str]) -> Optional[web.Response]:
    """Start ``body['workflow']`` on the cflow2 runtime when it is a v2
    request (:func:`cflow2_web.choose`); ``None`` leaves it to v1. Like the
    v1 web start there is no force path: a live v2 run refuses it."""
    chosen = cflow2_web.choose(
        str(body.get("workflow") or ""), body.get("workflow_version"), cwd=cwd
    )
    if chosen is None:
        return None
    ref, chart = chosen
    params = cflow2_web.params_for(chart, body.get("workflow_params"), context or "")
    profile = _scope_profile(request.app["manager"], scope)
    values = await asyncio.to_thread(  # InputsInvalid -> 400
        cflow2_web.check_inputs, chart, body.get("cflow_inputs"), profile)
    mesh = _scope_home_mesh(request, scope)

    def start() -> dict:
        return cflow2_web.start_run(
            chart, inputs=values, cwd=cwd, scope=scope, params=params,
            caps=cflow2_runtime.resolve_caps(profile), mesh=mesh,
        )

    payload = await asyncio.to_thread(start)
    payload["version"] = 2
    payload["workflow_ref"] = ref
    payload["nudge_scheduled_sessions"] = _schedule_cflow_nudges(
        request.app, cwd, scope, NUDGE_CFLOW2_STARTED, force=True
    )
    return json_response(payload)


# --------------------------------------------------------------------------- #
# cflow v2: run page, the person's answers, definitions (docs/cflow-v2.md 9)
# --------------------------------------------------------------------------- #
def _cflow2_slot(request: web.Request) -> Tuple[str, str]:
    raw = request.query.get("cwd")
    if not raw:
        raise web.HTTPBadRequest(
            text=json.dumps({"error": "'cwd' query parameter required"}),
            content_type="application/json",
        )
    scope = request.query.get("scope") or cflow2_store.DEFAULT_SCOPE
    cflow2_store.normalize_scope(scope)  # StoreError -> 400
    return cflow_state.resolve_cwd(raw), scope


async def h_cflow2_run(request: web.Request) -> web.Response:
    """A v2 run: ``run`` (runtime status), ``chart`` (the IR's display
    fields; task prompts with ``prompts=1``), the journal tail (200), the
    live instances, per-node visits and the delegation rows."""
    cwd, scope = _cflow2_slot(request)
    prompts = request.query.get("prompts") in ("1", "true", "yes")
    data = await asyncio.to_thread(cflow2_web.run_detail, cwd, scope, prompts,
                                   _scope_profile(request.app["manager"], scope))
    data["sessions"] = _scope_sessions(request.app["manager"], cwd, scope)
    data["collections"] = (
        await asyncio.to_thread(_cflow2_collections, cwd, scope) if data.get("run") else {}
    )
    data["trigger_events"] = [
        e for e in data.get("journal") or [] if str(e.get("event") or "") in CFLOW2_TRIGGER_EVENTS
    ][-CFLOW2_TRIGGER_TAIL:]
    return json_response(data)


async def h_cflow2_layout(request: web.Request) -> web.Response:
    """A v2 run's layout as a view model (``?cwd=&scope=``): the contract B
    payload ``{layout, api, title, blocks}``, built from the layout the run's
    chart snapshot carries. A block whose type the layout does not allow comes
    back as a placeholder, not as a failure (cflow2/layouts.py)."""
    cwd, scope = _cflow2_slot(request)
    data = await asyncio.to_thread(cflow2_web.layout_view, cwd, scope)
    if data is None:
        return json_error(404, f"no cflow2 run in {scope!r}")
    return json_response(data)


async def h_cflow2_layouts(request: web.Request) -> web.Response:
    """The layout registry the layers offer (``?cwd=``): each layout's id,
    version, ``api`` and allowed component types."""
    cwd = cflow_state.resolve_cwd(request.query.get("cwd"))
    data = await asyncio.to_thread(cflow2_web.layouts_view, cwd)
    return json_response(data)


async def h_cflow2_node(request: web.Request) -> web.Response:
    """One node of a v2 run in full, for the run page's node pane
    (cflow2_web.node_detail): ``?cwd=&scope=&node=<id>``."""
    cwd, scope = _cflow2_slot(request)
    node = request.query.get("node") or ""
    data = await asyncio.to_thread(cflow2_web.node_detail, cwd, scope, node)
    if data is None:
        return json_response({"error": f"no node {node!r} in this run"}, status=404)
    return json_response(data)


#: Journal events the v2 run view lists under "Triggers" (docs 4.5).
CFLOW2_TRIGGER_EVENTS = ("trigger_queued", "trigger_done", "trigger_skipped")
CFLOW2_TRIGGER_TAIL = 50


def _cflow2_collections(cwd: str, scope: str) -> dict:
    """``runtime.collection_view`` for the run payload: ``{name: {kind,
    items, ...}}``; ``{}`` when the run declares none or it cannot be read."""
    view_fn = getattr(cflow2_runtime, "collection_view", None)
    if view_fn is None:
        return {}
    try:
        view = view_fn(cwd, scope)
    except _CFLOW2_ERRORS:
        return {}
    except Exception:  # noqa: BLE001 - the run view must still render
        log.exception("cflow2 collection view of %s/%s failed", cwd, scope)
        return {}
    if isinstance(view, dict) and isinstance(view.get("collections"), dict):
        view = view["collections"]
    if not isinstance(view, dict):
        return {}
    # The declared status values, for the person's "set status" control.
    try:
        specs = (cflow2_store.RunStore(cwd, scope).load_chart().meta or {}).get("collections") or {}
    except Exception:  # noqa: BLE001 - the table renders without them
        specs = {}
    for name, entry in view.items():
        status = (specs.get(name) or {}).get("status") if isinstance(specs, dict) else None
        if isinstance(entry, dict) and isinstance(status, dict) and status.get("values"):
            entry.setdefault("status_values", list(status["values"]))
    return view


async def h_cflow2_landing_ack(request: web.Request) -> web.Response:
    """A person's landing plan read/update, with the usual cwd validation."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    result = await asyncio.to_thread(
        cflow2_runtime.landing_ack, cwd=cwd, scope=scope,
        principal="person", session=cflow2_runtime.CALLER_USER,
        owner_run=str(body.get("owner_run") or ""), updates=body.get("updates"))
    return json_response(result)


async def h_cflow2_collection(request: web.Request) -> web.Response:
    """A person's change to a v2 run's collection (principal ``person``,
    docs 2.7): ``op`` ``set`` (``key``, ``fields``) or ``remove`` (``key``).
    The collection's ``access`` decides. Body: cwd, scope, op, collection,
    key, fields. Answers the run's collections after the change."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    op = str(body.get("op") or "")
    if op not in ("set", "remove"):
        return json_error(400, "'op' must be 'set' or 'remove'")
    name = str(body.get("collection") or "").strip()
    key = body.get("key")
    if not name or key in (None, ""):
        return json_error(400, "'collection' and 'key' are required")
    fields = body.get("fields")
    if op == "set" and (not isinstance(fields, dict) or not fields):
        return json_error(400, "'set' takes 'fields' (an object of field -> value)")
    await asyncio.to_thread(
        cflow2_runtime.collection_op, op, name, cwd=cwd, scope=scope,
        principal="person", session=cflow2_runtime.CALLER_USER, key=key,
        fields=fields if op == "set" else None,
    )
    collections = await asyncio.to_thread(_cflow2_collections, cwd, scope)
    return json_response({"status": "ok", "op": op, "collection": name, "key": key,
                          "collections": collections})


async def h_cflow2_runs(request: web.Request) -> web.Response:
    """Every v2 run in the directories live sessions stand in (plus an
    explicit ``?cwd=``): one summary line each -- status and the labels of
    the active tasks."""
    manager: SessionManager = request.app["manager"]
    cwds = []
    if request.query.get("cwd"):
        cwds.append(cflow_state.resolve_cwd(request.query["cwd"]))
    for session in manager.list():
        cwd = _session_cwd(session)
        if cwd and cwd not in cwds:
            cwds.append(cwd)
    runs = await asyncio.to_thread(cflow2_web.list_runs, cwds)
    return json_response({"runs": runs})


async def h_cflow_watch_runs(request: web.Request) -> web.Response:
    board = request.app.get("cflow_watch")
    if board is None:
        return json_error(503, "cflow watch is not running in this daemon")
    return await board.h_runs(request)


async def h_cflow_watch_subscriptions(request: web.Request) -> web.Response:
    board = request.app.get("cflow_watch")
    if board is None:
        return json_error(503, "cflow watch is not running in this daemon")
    return await board.h_subscriptions(request)


async def h_cflow_watch_subscribe(request: web.Request) -> web.Response:
    board = request.app.get("cflow_watch")
    if board is None:
        return json_error(503, "cflow watch is not running in this daemon")
    return await board.h_subscribe(request)


async def h_cflow_watch_unsubscribe(request: web.Request) -> web.Response:
    board = request.app.get("cflow_watch")
    if board is None:
        return json_error(503, "cflow watch is not running in this daemon")
    return await board.h_unsubscribe(request)


def _operator_rail_fields(app, rows):
    """Add ``operator`` and ``operator_qa`` to rail rows, from the operator store.

    The header's 🗪 threads and ? qa buttons are drawn from the rail: an
    operator's session talks in the Operator view, so neither belongs there --
    except QA, which a gds6 operator may keep (``operators_v2.qa_allowed``).
    The workflow name alone answers half of that (a record names which
    workflow its session runs), so the store answers the other half. A store
    that cannot be read leaves the rows as they were.
    """
    ops = app.get("operators_v2") if hasattr(app, "get") else None
    if ops is None or not rows:
        return rows
    for name, row in rows.items():
        try:
            bound = ops.operator_of_session(name)
            if not bound:
                continue
            row["operator"] = True
            row["operator_qa"] = bool(ops.qa_allowed(name))
        except Exception:  # noqa: BLE001 -- an unreadable store says nothing about this row
            log.exception("operator fields for rail row %s failed", name)
    return rows


async def h_cflow2_rail(request: web.Request) -> web.Response:
    """The session rail's v2 lines: ``{"rows": {session: entry}}`` for each
    session whose own directory holds a v2 run under the session's own name
    (``cflow2_web.rail_entry``). Its own endpoint rather than a field of
    ``/api/cflow`` or ``/api/cflow2/runs``: the rail asks one question per
    session, keyed by the session, not by the run slots on disk.

    ``now`` is the daemon's own clock (epoch seconds) at this answer
    (claunch-l9znm.1): a gate's ``opened_at`` is the daemon's stamp, and a
    page whose clock differs from it would otherwise show a wrong age. The
    page subtracts the difference before it counts. It sits here rather than
    in a row because the rows are cached per run file and this must not be.

    Which sessions are read (claunch-6vq2m.1): the running ones, and the
    ended ones the gate registry (``gate_registry``, ``app["gates"]``) still
    holds an open gate for -- a killed or paused session's waiting run keeps
    its card. Each read compares the run with the registry when its files
    changed, and every answer carries its registry row as ``gate_id`` (and
    the registry's ``opened_at`` where the run stamped none). An ended
    session with nothing open is read once and then served from the cache
    with no ``answers`` (``rail_entries``' ``settled``): its line still shows,
    its files are not stat'ed on every poll. An archived session is served the
    same way but never compared with the registry (``filed``): its gates were
    closed when it was filed away, and its line still carries the run's
    workflow and inputs ("Spawn same setup" seeds from it).

    Each row also carries its session's lifecycle (claunch-6vq2m):
    ``session_category`` is ``session.session_category`` (running, hold,
    delayed, failed, killed, paused, archived) and ``session_status`` the
    live status word (busy, idle, starting) or ``exited``; the corner cards
    show the word beside the session's name. Stamped per answer, not cached
    with the row: the session moves without its run file changing."""
    manager: SessionManager = request.app["manager"]
    gates: Optional[gate_registry.GateRegistry] = request.app.get("gates")
    held = (await asyncio.to_thread(gates.open_sessions)) if gates is not None else None
    pairs = []
    settled = []
    filed = []
    lifecycle = {}
    for session in manager.list():
        name = session.sdef.name
        category = session_mod.session_category(session)
        cwd = _session_cwd(session)
        if cwd:
            if held is not None and category == session_mod.CATEGORY_ARCHIVED:
                filed.append((name, cwd))
            elif held is not None and session.exited and name not in held:
                settled.append((name, cwd))
            else:
                pairs.append((name, cwd))
            lifecycle[name] = {
                "session_category": category,
                "session_status": "exited" if session.exited else session.status(),
            }

    def read() -> dict:
        rows = cflow2_web.rail_entries(pairs, registry=gates, settled=settled,
                                       filed=filed)
        if gates is not None:
            gate_registry.annotate(rows, gates)
        return rows

    rows = await asyncio.to_thread(read)
    for name, row in rows.items():
        row.update(lifecycle.get(name) or {})
        landing = row.get("landing_wait")
        if landing and landing.get("owner"):
            owner = lifecycle.get(landing["owner"]) or {}
            landing["owner_state"] = owner.get("session_category", "unknown")
            if landing["owner_state"] != "running":
                landing["expected_start"] = None
    body = {"rows": _operator_rail_fields(request.app, rows), "now": time.time()}
    if fleet_partial(request.app):
        # Only the sessions this boot has loaded so far are listed; the page
        # must not read the others as gone (fleet_partial, claunch-3jw1i).
        body["partial"] = True
    return json_response(body)


async def h_gates(request: web.Request) -> web.Response:
    """``GET /api/gates``: the gate registry's rows, newest first
    (claunch-6vq2m.1). ``?state=open`` (default), ``closed`` or ``all``;
    ``?session=`` narrows to one session; ``?limit=`` (default 500). Each
    row: ``seq``, ``session``, ``cwd``, ``scope``, ``run_id``, ``workflow``,
    ``kind``, ``item``, ``label``, ``card`` (the rail answer it was opened
    from), ``opened_at``, ``recorded_at``, ``closed_at``, ``close_reason``.
    ``backfill`` is the one-time backfill's record, null before it ran."""
    gates: Optional[gate_registry.GateRegistry] = request.app.get("gates")
    if gates is None:
        return json_error(503, "the gate registry is not running in this daemon")
    state = str(request.query.get("state") or "open")
    if state not in ("open", "closed", "all"):
        return json_error(400, "'state' must be open, closed or all")
    try:
        limit = int(request.query.get("limit") or 500)
    except ValueError:
        return json_error(400, "'limit' must be an integer")
    session = str(request.query.get("session") or "").strip() or None

    def read() -> dict:
        return {"gates": gates.rows(state=state, session=session, limit=max(1, limit)),
                "backfill": gates.meta(gate_registry.META_BACKFILLED)}

    return json_response(await asyncio.to_thread(read))


async def h_cflow2_definition(request: web.Request) -> web.Response:
    """One v2 definition, read-only: compiled tree, static check findings,
    source text. ``?name=`` (and ``?cwd=`` for the project layer)."""
    name = str(request.query.get("name") or "").strip()
    if not name:
        return json_error(400, "'name' query parameter required")
    if not cflow2_layers.is_name(name):
        # Name only (docs/cflow-v2.md 1): no path reads a file outside the layers.
        return json_error(400, f"'name' must be a v2 definition name, not a path: {name!r}")
    cwd = cflow_state.resolve_cwd(request.query.get("cwd"))
    try:
        data = await asyncio.to_thread(cflow2_web.definition_view, name, cwd)
    except cflow2_web.ChoiceError as exc:
        return json_error(404, str(exc))
    return json_response(data)


async def h_cflow2_inputs_check(request: web.Request) -> web.Response:
    """Check start inputs without starting (the new-session form calls it as
    the user edits): per-field errors, cross-input constraints included
    (docs/cflow-v2.md 2.6). Body: workflow, workflow_version?, cwd?,
    cflow_inputs, profile? (the new session's: what an empty
    ``options.empty: session`` input stands for). 200 ``{ok, values, errors,
    options}``; 404 when the workflow is not a startable v2 definition."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - malformed body
        return json_error(400, "JSON body required")
    if not isinstance(body, dict):
        return json_error(400, "JSON body must be an object")
    workflow = str(body.get("workflow") or "").strip()
    if not workflow:
        return json_error(400, "'workflow' required in the JSON body")
    cwd = cflow_state.resolve_cwd(body.get("cwd"))

    def run() -> Optional[dict]:
        chosen = cflow2_web.choose(workflow, body.get("workflow_version"), cwd=cwd)
        if chosen is None:
            return None
        return cflow2_web.inputs_check(chosen[1], body.get("cflow_inputs"),
                                       str(body.get("profile") or "") or None,
                                       harness=str(body.get("harness") or "")
                                       if "harness" in body else None)

    try:
        out = await asyncio.to_thread(run)
    except cflow2_web.ChoiceError as exc:
        return json_error(404, str(exc))
    if out is None:
        return json_error(404, f"{workflow!r} is not a v2 workflow")
    return json_response(out)


async def h_cflow2_select(request: web.Request) -> web.Response:
    """Answer a v2 ``choose`` from the dashboard, as the user: a
    ``chooser: user`` choice is accepted here and refused to the agent's
    flow_select. Body: cwd, scope, option, node (instance or label; optional
    when one choice is open), reason."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    option = str(body.get("option") or "")
    if not option:
        return json_error(400, "'option' required in the JSON body")
    node = str(body.get("node") or "") or None
    reason = str(body.get("reason") or "") or None
    payload = await asyncio.to_thread(
        cflow2_runtime.select, node, option, reason,
        caller=cflow2_runtime.CALLER_USER, cwd=cwd, scope=scope,
    )
    words = cflow2_runtime.person_pick_words(payload, option)
    if await asyncio.to_thread(_cflow2_run_is_passive, cwd, scope):
        # gds-job-v2's budget gate (claunch-l0pak): the run moves on the
        # pick alone and its driver has nothing to do (its give-up door is
        # quiet, claunch-cb3kh) -- a nudge to call flow_status would only
        # spend a turn (gds6-676x.7).
        payload["nudge_scheduled_sessions"] = []
        return json_response(payload)
    payload["nudge_scheduled_sessions"] = await _nudge_sessions(
        request.app["manager"], cwd, scope,
        NUDGE_CFLOW2_PICKED.format(option=option, **words),
    )
    return json_response(payload)


def _cflow2_run_is_passive(cwd: str, scope: str) -> bool:
    """Whether the run in this slot is one whose driver has nothing to do
    (``cflow2.asks.run_is_passive``). Unreadable is not."""
    from ..cflow2 import asks as cflow2_asks

    try:
        st = cflow2_store.RunStore(cwd, scope)
    except Exception:  # noqa: BLE001 -- no slot: nudge as before
        return False
    return cflow2_asks.run_is_passive(st)


NUDGE_CFLOW2_CALLED = (
    "cflow2: {who} called sub procedure '{procedure}' through the daemon "
    "(call {call}, {mode}) on task {label} - call the flow_status tool: {how}"
)


def _session_actor(request: web.Request) -> Optional[dict]:
    """The session behind ``request`` when a session (an agent's shell or
    a cflow run) sent it, else None -- the person at the dashboard or a
    shell that is not a managed session's (claunch-8t5r0.7)."""
    actor = actors.from_request(request) or {}
    return actor if actor.get("kind") in (actors.AGENT, actors.CFLOW) else None


async def h_cflow2_procedures(request: web.Request) -> web.Response:
    """Every sub procedure a v2 run could call now, each with ``available``
    and ``why`` (``runtime.callable_procedures``, docs 2.12.3):
    ``?cwd=&scope=&node=``. The picker lists them all and greys out the
    ones that are not available, with ``why`` as the tooltip."""
    cwd, scope = _cflow2_slot(request)
    node = request.query.get("node") or None
    data = await asyncio.to_thread(cflow2_runtime.callable_procedures, cwd, scope, node)
    # the run's calls so far, open and finished (claunch-5h24e.2): the pane lists
    # them above the picker, each with the callee run's slot to open
    try:
        state = await asyncio.to_thread(cflow2_store.RunStore(cwd, scope).load_state)
        data["calls"] = cflow2_web.calls(state or {})
    except Exception:  # noqa: BLE001 - the picker still answers without the history
        data["calls"] = []
    return json_response(data)


async def h_cflow2_call(request: web.Request) -> web.Response:
    """Call a sub procedure through the daemon (docs 2.12.3): the same call
    ``flow_call`` makes, on the run's active task, judged by the same rules.
    The call records who asked: ``agent`` when a session sent the request
    (its actor header), ``user`` otherwise (claunch-8t5r0.7). Body: cwd,
    scope, procedure, node?, with?, mode?. The driver is told."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    procedure = str(body.get("procedure") or "").strip()
    if not procedure:
        return json_error(400, "'procedure' required in the JSON body")
    with_ = body.get("with")
    if with_ is not None and not isinstance(with_, dict):
        return json_error(400, "'with' must be an object")
    session = _session_actor(request)
    payload = await asyncio.to_thread(
        cflow2_runtime.call, procedure, str(body.get("node") or "") or None, with_,
        cwd=cwd, scope=scope, mode=str(body.get("mode") or "") or None,
        by=cflow2_runtime.CALL_BY_AGENT if session else cflow2_runtime.CALL_BY_USER)
    called = payload.get("called") or {}
    mode = called.get("mode") or "inline"
    how = ("the daemon quick-forks you to drive it; wait for its result"
           if mode == cflow2_runtime.CALL_MODE_FORK
           else f"drive its callee run with scope {called.get('scope')!r}")
    label = next((c.get("label") for c in payload.get("calls") or []
                  if c.get("id") == called.get("call")), called.get("instance"))
    payload["nudge_scheduled_sessions"] = await _nudge_sessions(
        request.app["manager"], cwd, scope,
        NUDGE_CFLOW2_CALLED.format(
            who=(f"session {session['name']}" if session and session.get("name")
                 else "a session" if session else "the user from the dashboard"),
            procedure=procedure, call=called.get("call"), mode=mode, label=label, how=how))
    return json_response(payload)


#: The side run the session header's review button starts (claunch-72cmk.1):
#: improv-worker-v2 declares it under ``sides:`` as review-request-v2.
REVIEW_SIDE = "review"

NUDGE_CFLOW2_REVIEW_SIDE = (
    "cflow2: {who} started the review request side run '{side}' beside your main "
    "run (slot {scope}) - drive it with the flow_* tools and side '{side}': it ensures "
    "a reviewer, then the daemon invites it into the pre-review thread and mentions it"
)


def _review_side_inputs(cwd: str, scope: str) -> dict:
    """The side run's start inputs, read from the main run: the issue its
    round is on (``data.claim.issue``, else the start input) and the reviewer
    route the person chose for it. A main run that is missing or finished is
    refused here with the reason a person reads."""
    st = cflow2_store.RunStore(cwd, scope)
    if not st.exists():
        raise cflow2_runtime.FlowError(
            f"no cflow run in slot {scope!r}: the review request needs this session's "
            f"improv-worker-v2 run to be running")
    state = st.load_state()
    status = state.get("status")
    if status not in cflow2_runtime.LIVE_STATUSES:
        raise cflow2_runtime.FlowError(
            f"the session's cflow run is {status}, not running: the review request "
            f"starts only beside a running run")
    data = state.get("data") or {}
    inputs = data.get("inputs") or {}
    issue = ((data.get("claim") or {}).get("issue")) or inputs.get("issue") or ""
    return {"issue": str(issue or ""), "reviewer_route": str(inputs.get("reviewer_route") or "")}


async def h_cflow2_review_request(request: web.Request) -> web.Response:
    """The session header's review button (claunch-72cmk.1): start the side run
    ``review`` (review-request-v2) beside the session's live main run -- ensure
    a reviewer, then the daemon's probe opens or reuses the pre-review thread,
    invites the reviewer and mentions it. A side run rather than a call, so it
    runs while the main run stands at a gate or the plan wait. Refused (400,
    the reason in ``error``) when the main run is missing or finished, when it
    declares no such side, or when the review side is already running. Body:
    cwd, scope (the main run). The driver is told."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, _body = resolved
    if cflow2_store.side_of(cflow2_store.normalize_scope(scope)):
        return json_error(400, "the review request starts beside the session's main run, "
                               "not from a side run")
    inputs = await asyncio.to_thread(_review_side_inputs, cwd, scope)
    payload = await asyncio.to_thread(
        cflow2_runtime.start_side, REVIEW_SIDE, cwd=cwd, main=scope, inputs=inputs,
        caller=cflow2_runtime.CALLER_USER)
    session = _session_actor(request)
    side_scope = cflow2_store.side_scope(cflow2_store.normalize_scope(scope), REVIEW_SIDE)
    payload["nudge_scheduled_sessions"] = await _nudge_sessions(
        request.app["manager"], cwd, scope,
        NUDGE_CFLOW2_REVIEW_SIDE.format(
            who=(f"session {session['name']}" if session and session.get("name")
                 else "a session" if session else "the user from the dashboard"),
            side=REVIEW_SIDE, scope=side_scope))
    payload["side"] = {"name": REVIEW_SIDE, "scope": side_scope}
    return json_response(payload)


def _pack_workspace(raw: str) -> str:
    if not raw:
        raise web.HTTPBadRequest(text=json.dumps({"error": "'cwd' required"}),
                                 content_type="application/json")
    path = Path(raw).resolve()
    if not path.is_dir():
        raise web.HTTPBadRequest(text=json.dumps({"error": f"no such directory: {path}"}),
                                 content_type="application/json")
    return str(path)


def _packs_payload(cwd: str) -> dict:
    from ..cflow2 import procpacks

    return {"cwd": cwd, "packs": [p.to_dict() for p in procpacks.all_packs(cwd)]}


async def h_cflow2_packs(request: web.Request) -> web.Response:
    """The procedure packs visible from ``?cwd=``: installed (project,
    global) and the catalog (package), with their roles filter."""
    cwd = _pack_workspace(request.query.get("cwd") or "")
    return json_response(await asyncio.to_thread(_packs_payload, cwd))


async def _pack_op(request: web.Request, op) -> web.Response:
    """Install, remove or re-filter a pack: a person's action. A session's
    request is refused -- a pack's roles filter decides which sessions may
    call its procedures, and a session that wrote it could admit itself
    (claunch-8t5r0.7, user decision: person only)."""
    from ..cflow2 import procpacks

    if _session_actor(request):
        return json_error(403, "procedure packs are installed, removed and "
                               "role-filtered by a person on the dashboard, "
                               "not by a session")
    body = await _json_body(request)
    cwd = _pack_workspace(str(body.get("cwd") or ""))
    pack = str(body.get("pack") or "").strip()
    if not pack:
        return json_error(400, "'pack' required in the JSON body")
    try:
        await asyncio.to_thread(op, cwd, pack, body)
    except procpacks.PackError as exc:
        return json_error(400, str(exc))
    return json_response(await asyncio.to_thread(_packs_payload, cwd))


async def h_cflow2_pack_install(request: web.Request) -> web.Response:
    """Install a catalog pack into the workspace's project layer.
    Body: cwd, pack, force?"""
    from ..cflow2 import procpacks

    return await _pack_op(request, lambda cwd, pack, body: procpacks.install(
        cwd, pack, force=bool(body.get("force"))))


async def h_cflow2_pack_remove(request: web.Request) -> web.Response:
    """Remove a pack from the workspace's project layer. Body: cwd, pack."""
    from ..cflow2 import procpacks

    return await _pack_op(request, lambda cwd, pack, body: procpacks.remove(cwd, pack))


async def h_cflow2_pack_roles(request: web.Request) -> web.Response:
    """Edit an installed pack's roles filter (claunch-8t5r0.5).
    Body: cwd, pack, roles ({type, roles} or null for every role)."""
    from ..cflow2 import procpacks

    return await _pack_op(request, lambda cwd, pack, body: procpacks.set_roles(
        cwd, pack, body.get("roles")))


async def h_cflow2_input(request: web.Request) -> web.Response:
    """Change a start input of a v2 run from the dashboard, as the user
    (claunch-umq1f): the input's ``set_by`` names ``user``; the value
    overwrites what it holds (an empty one clears it). Body: cwd, scope,
    name, value. The run's driver is told the new value."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    name = str(body.get("name") or "").strip()
    if not name:
        return json_error(400, "'name' required in the JSON body")
    payload = await asyncio.to_thread(
        cflow2_runtime.set_input, name, body.get("value"),
        caller=cflow2_runtime.CALLER_USER, cwd=cwd, scope=scope,
        catalog=cflow2_web.input_catalog(_scope_profile(request.app["manager"], scope)),
    )
    got = json.dumps((payload.get("inputs") or {}).get(name), ensure_ascii=False)
    payload["nudge_scheduled_sessions"] = await _nudge_sessions(
        request.app["manager"], cwd, scope,
        NUDGE_CFLOW2_INPUT_SET.format(name=name, value=got)
        + cflow2_inputs.format_impact(payload.get("input_impact")),
    )
    return json_response(payload)


async def h_cflow2_extend(request: web.Request) -> web.Response:
    """Answer a v2 ``loop_limit`` hold: allow ``by`` more iterations,
    ``reset`` the loop's count (it gets its full ``max`` again), or ``stop``
    the loop (it finishes ``fail``). With ``visits: true`` it answers a
    ``visit_limit`` hold instead (``runtime.extend_visits``: ``by`` more
    visits of the node over the run, or ``stop``; no reset). Body: cwd,
    scope, node (optional with one hold), by, stop, reset, visits."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    node = str(body.get("node") or "") or None
    try:
        by = int(body.get("by") or 1)
    except (TypeError, ValueError):
        return json_error(400, "'by' must be a whole number")
    stop = bool(body.get("stop"))
    reset = bool(body.get("reset"))
    if reset and body.get("visits"):
        return json_error(400, "'reset' answers a loop limit, not a visit limit")
    # ``visits: true`` answers a ``visit_limit`` hold (the chart's
    # max_visits) instead of a loop's ``loop_limit``.
    if body.get("visits"):
        extend = functools.partial(cflow2_runtime.extend_visits, node, by, stop=stop)
    else:
        extend = functools.partial(cflow2_runtime.extend_loop, node, by, stop=stop,
                                   reset=reset)
    payload = await asyncio.to_thread(extend, cwd=cwd, scope=scope)
    payload["nudge_scheduled_sessions"] = await _nudge_sessions(
        request.app["manager"], cwd, scope, NUDGE_CFLOW2_ANSWERED
    )
    return json_response(payload)


async def h_cflow2_approve(request: web.Request) -> web.Response:
    """Answer a v2 task's ``ask`` from the dashboard, as the user. Body:
    cwd, scope, node (optional with one open ask), decision (``approve``,
    ``decline`` or a decision ask's option name), reason. The handler takes
    the run lock and calls back into this API to withdraw and nudge, so it
    runs off the event loop."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    payload = await asyncio.to_thread(cflow2_approve.approve, cwd, scope, body)
    payload["nudge_scheduled_sessions"] = await _nudge_sessions(
        request.app["manager"], cwd, scope, NUDGE_CFLOW2_ANSWERED
    )
    return json_response(payload)


async def h_cflow2_nudge(request: web.Request) -> web.Response:
    """Type the v2 continue line into the run's session (the run page's
    Nudge). Body: cwd, scope."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, _ = resolved
    nudged = await _nudge_sessions(request.app["manager"], cwd, scope, NUDGE_CFLOW2_CONTINUE)
    return json_response({"ok": True, "nudge_scheduled_sessions": nudged})


async def h_cflow2_abort(request: web.Request) -> web.Response:
    """Abort the live v2 run, as the user -- the dashboard half of
    ``claunch cflow2 abort``. Body: cwd, scope, reason."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    reason = str(body.get("reason") or "").strip() or "aborted from the dashboard"
    payload = await asyncio.to_thread(cflow2_runtime.abort, reason, cwd=cwd, scope=scope)
    payload["nudge_scheduled_sessions"] = await _nudge_sessions(
        request.app["manager"], cwd, scope, NUDGE_CFLOW2_ABORTED
    )
    return json_response(payload)


async def h_cflow2_archive(request: web.Request) -> web.Response:
    """Move a finished v2 run into the archive, leaving the slot idle (the
    run page then offers a start). A live run is refused. Body: cwd, scope."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, _ = resolved
    payload = await asyncio.to_thread(cflow2_runtime.archive, cwd=cwd, scope=scope)
    return json_response(payload)


async def h_cflow2_report(request: web.Request) -> web.Response:
    """A person forces an active task's outcome (docs 2.11): the result is
    checked against the task's ``returns`` and routed like the driver's
    report, journaled ``by: user``. Body: cwd, scope, node, outcome, value,
    reason."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    outcome = str(body.get("outcome") or "")
    if not outcome:
        return json_error(400, "'outcome' required in the JSON body")
    node = str(body.get("node") or "") or None
    reason = str(body.get("reason") or "").strip()
    text = "forced by a person from the dashboard" + (f": {reason}" if reason else "")
    payload = await asyncio.to_thread(
        cflow2_runtime.report, node, outcome, body.get("value"), text,
        cwd=cwd, scope=scope, by=cflow2_runtime.CALLER_USER,
    )
    payload["nudge_scheduled_sessions"] = await _nudge_sessions(
        request.app["manager"], cwd, scope, NUDGE_CFLOW2_REPORTED
    )
    return json_response(payload)


async def h_cflow2_move(request: web.Request) -> web.Response:
    """A person moves the run to a ``force_target`` node (docs 2.11). Body:
    cwd, scope, node (the target's id or label), reason."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    target = str(body.get("node") or "")
    if not target:
        return json_error(400, "'node' required in the JSON body")
    reason = str(body.get("reason") or "").strip() or None
    payload = await asyncio.to_thread(
        cflow2_runtime.force_move, target, reason, cwd=cwd, scope=scope,
    )
    payload["nudge_scheduled_sessions"] = await _nudge_sessions(
        request.app["manager"], cwd, scope, NUDGE_CFLOW2_FORCED
    )
    return json_response(payload)


async def h_cflow2_step_out(request: web.Request) -> web.Response:
    """Release an exact live container frame and continue its parent (user UI)."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    instance = body.get("instance")
    if not isinstance(instance, str) or not instance:
        return json_error(400, "'instance' required in the JSON body")
    run = body.get("run")
    if not isinstance(run, str) or not run:
        return json_error(400, "'run' required in the JSON body")
    payload = await asyncio.to_thread(
        cflow2_runtime.step_out, instance, body.get("outcome", "ok"), body.get("value"),
        str(body.get("reason") or "").strip(), cwd=cwd, scope=scope,
        expected_run=run,
    )
    payload["nudge_scheduled_sessions"] = await _nudge_sessions(
        request.app["manager"], cwd, scope, NUDGE_CFLOW2_FORCED
    )
    return json_response(payload)


async def h_cflow2_definition_check(request: web.Request) -> web.Response:
    """Whether a live run's definition moved on (``?cwd=&scope=``).

    Read-only: it reloads the definition by name and compares it with the
    run's snapshot, then reports whether the live callstack has a seat in it
    (claunch-f1og0). Nothing is written and nothing is applied -- the person
    reads this, then presses update.
    """
    cwd, scope = _cflow2_slot(request)
    found = await asyncio.to_thread(
        cflow2_definition.check, cwd, scope)
    return json_response(found)


async def h_cflow2_definition_update(request: web.Request) -> web.Response:
    """A person applies a live run's new definition, keeping its callstack.

    Body: cwd, scope, optional run (the exact run id the page was showing --
    a stale page is refused rather than applied to a later run). Refused with
    the blocking frames when any live instance has no seat in the new
    definition; the run keeps its old definition in that case.
    """
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    run = body.get("run")
    try:
        payload = await asyncio.to_thread(
            cflow2_runtime.update_definition, cwd=cwd, scope=scope,
            by=cflow2_runtime.CALLER_USER,
            expected_run=str(run) if isinstance(run, str) and run else None,
        )
    except cflow2_runtime.FlowError as exc:
        return json_error(409, str(exc))
    # The sweep's verdict for this slot is now stale: the run runs the
    # definition it was just given.
    cflow2_definition.forget(cwd, scope)
    payload["definition_update"] = await asyncio.to_thread(
        cflow2_definition.check, cwd, scope)
    payload["nudge_scheduled_sessions"] = await _nudge_sessions(
        request.app["manager"], cwd, scope, NUDGE_CFLOW2_DEFINITION
    )
    return json_response(payload)


async def h_cflow2_move_resolve(request: web.Request) -> web.Response:
    """A person answers the driver's move request (``flow_request_move``) --
    the dashboard half of ``claunch cflow2 move --approve|--deny``. Body:
    cwd, scope, decision (approve | deny), reason. The driver is nudged
    either way: an approval moved its run (or, for a report request,
    reported its task), a refusal released it."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    decision = str(body.get("decision") or "").strip().lower()
    if decision not in ("approve", "deny"):
        return json_error(400, "'decision' must be 'approve' or 'deny'")
    reason = str(body.get("reason") or "").strip() or None
    payload = await asyncio.to_thread(
        cflow2_runtime.resolve_move, decision, reason=reason, cwd=cwd,
        scope=scope,
    )
    payload["nudge_scheduled_sessions"] = await _nudge_sessions(
        request.app["manager"], cwd, scope,
        NUDGE_CFLOW2_MOVE_DENIED if decision != "approve"
        else NUDGE_CFLOW2_REPORT_APPROVED
        if (payload.get("move_request") or {}).get("kind") == cflow2_runtime.MOVE_KIND_REPORT
        else NUDGE_CFLOW2_MOVE_APPROVED,
    )
    return json_response(payload)


async def h_cflow2_asks(request: web.Request) -> web.Response:
    """Open asks of one v2 run (``cflow2_approve.pending``)."""
    cwd, scope = _cflow2_slot(request)
    data = await asyncio.to_thread(cflow2_approve.pending, cwd, scope)
    return json_response(data)


async def h_cflow2_landing_target(request: web.Request) -> web.Response:
    """Who a landing request from this run WOULD go to, asked before it is
    filed (claunch-od1mx.1): the same :class:`.landing_route.Router` the
    push clock runs, so the answer cannot drift from the one a real push
    gets.

    ``cwd`` and ``scope`` are the run's slot. The three inputs are built the
    way the trigger path builds them -- deliberately, because a probe that
    measured a different set of directories could say "somebody can merge"
    where the push then found nobody:

    * ``cwds`` is read through
      :meth:`.cflow2_clock.Cflow2Clock.trigger_cwds`, the same method
      :meth:`.cflow2_clock.Cflow2Clock.run_triggers` uses -- one expression,
      so a probe cannot measure a different set of directories than the push
      it is predicting. With no clock (v2 off, an app built without one)
      there is no trigger path to agree with, and the walk gets the slot's
      own directory alone.
    * ``mesh`` and ``manager`` are the app's own -- the same objects the
      clock pushes through.
    * ``holders`` is :func:`.cflow2_triggers.landing_holders`, the closure
      :func:`.cflow2_triggers.push_landing` hands its Router.

    The direction (stacked, or the leader only) is the run's
    ``inputs.relation``, the value ``integration-request``'s triggers
    branch on -- not an argument. A caller outside a run may pass
    ``relation`` to ask the question for a run it has no scope for.

    Answers ``{owner, holder, why, passed, refused, undecidable, demoted,
    found_in}``:
    ``holder`` null with ``undecidable`` false is the definite "nobody",
    and with it true is "this could not be read". The probe
    (``claunch gate landing-target``) turns those into exit 1 and 2.
    ``refused`` is ``why`` split on ``"; "`` for a reader that wants the
    sentences one at a time; the sentences are the Router's own.
    ``demoted`` is non-empty when a stacked run's request goes to the mesh
    leader's queue as an independent one would (``Target.demoted``).
    ``found_in`` names the mesh the target's role was read in when that is
    not one of the worker's own -- the wide pass's one case, where the
    worker's roster cannot explain the name it is being routed to
    (``Target.found_in``, claunch-t9rj8).

    The answer is a prediction, not a reservation: the set of directories
    and the rosters can change between this call and the push. That race is
    the one the ``NOT queued`` -> ``landing-nudge`` path already handles,
    and it is why the push keeps its own routing rather than trusting this.
    """
    _cwd, _scope, data = await _landing_target_answer(request)
    return json_response(data)


async def _landing_target_answer(request: web.Request) -> Tuple[str, str, dict]:
    """``(cwd, scope, answer)`` of :func:`h_cflow2_landing_target`, shared
    with :func:`h_cflow2_landing_target_connect` so the edge that one opens
    goes to exactly the session this one names."""
    cwd, scope = _cflow2_slot(request)
    relation = (request.query.get("relation") or "").strip()
    if not relation:
        relation = await asyncio.to_thread(
            _run_relation, cwd, scope, request.app.get("manager"))
    # The run's landing record names the checkout the round actually lands
    # from: a worker whose round lives in another repository's worktree is
    # measured there, not in the slot's own directory (gds6-zvwm.3.3.1.1).
    measured = await asyncio.to_thread(_measured_checkout, cwd, scope)
    clock = request.app.get("cflow2_clock")
    if clock is not None:
        cwds = await asyncio.to_thread(clock.trigger_cwds)
    else:
        cwds = [measured]
    mesh = request.app.get("mesh")
    data = await asyncio.to_thread(
        _landing_target, request.app["manager"], mesh, cwds, measured, scope, relation
    )
    data["measured"] = measured
    return cwd, scope, data


async def h_cflow2_landing_target_connect(request: web.Request) -> web.Response:
    """Open the message channel between a run's session and the session its
    landing request goes to (claunch-4ec0k), then answer as
    :func:`h_cflow2_landing_target` does plus ``channel``.

    improv-worker-v2's ``landing-channel`` check measured that edge and, when
    it was missing, stopped the round at a person's gate. It was missing
    every time a worker's request went somewhere other than its parent --
    the stacked child of an improv-coordinator-v2 parent demoted to the
    leader's queue, a child spawned before the spawn wired its receiver, a
    child whose receiver changed after a reparent -- because the spawn only
    joins a child to its parent and a worker may not wire itself.

    The edge opened here is not the caller's choice: it is the pair (the
    run's own session, the ``owner`` the Router just named), in the run's
    mesh (``state.mesh``), so a session cannot use this to reach anybody
    else. That is why it is made without an ``actor``, as
    :func:`.cflow.responders.wire` makes the edge to an ask's routed
    responder. ``channel`` is ``{connected, opened, mesh, handle,
    owner_handle, why}``: ``connected`` false says why no edge exists
    (no receiver, the run names no mesh, a party with no member in it).
    """
    cwd, scope, data = await _landing_target_answer(request)
    data["channel"] = await _open_landing_channel(
        request.app.get("mesh"), cwd, scope, data.get("owner"))
    return json_response(data)


async def _open_landing_channel(mesh_mgr: Any, cwd: str, scope: str,
                                owner: Optional[str]) -> dict:
    """The edge :func:`h_cflow2_landing_target_connect` opens. Never raises."""
    if not owner:
        return {"connected": False, "opened": False,
                "why": "no landing receiver was named, so no channel can be opened"}
    if mesh_mgr is None:
        return {"connected": False, "opened": False, "why": "this daemon runs no mesh"}
    session = cflow2_store.session_of(cflow2_store.normalize_scope(scope))
    mesh_name = await asyncio.to_thread(_run_mesh_name, cwd, scope)
    if not mesh_name:
        return {"connected": False, "opened": False,
                "why": "the run names no mesh, so the channel has nowhere to be"}
    out: dict = {"connected": False, "opened": False, "mesh": mesh_name}
    try:
        mesh = mesh_mgr.get(mesh_name)
        me = mesh_mgr.member_for_session(mesh, session)
        them = mesh_mgr.member_for_session(mesh, owner)
    except MeshError as exc:
        return {**out, "why": str(exc)}
    if me is None or them is None:
        who = session if me is None else owner
        return {**out, "why": f"{who!r} has no member in mesh {mesh_name!r}"}
    out.update(handle=me.handle, owner_handle=them.handle)
    if me.handle == them.handle or mesh.connected(me.handle, them.handle):
        return {**out, "connected": True}
    try:
        await mesh_mgr.set_member_link(mesh_name, me.handle, them.handle, enabled=True)
    except MeshError as exc:
        return {**out, "why": str(exc)}
    return {**out, "connected": True, "opened": True}


def _run_mesh_name(cwd: str, scope: str) -> str:
    """The run's ``state.mesh``, or "" when the run is unreadable or names none."""
    try:
        state = cflow2_store.RunStore(cwd, scope).load_state()
    except Exception:  # noqa: BLE001 - no run: no mesh
        return ""
    return str(state.get("mesh") or "").strip()


def _measured_checkout(cwd: str, scope: str) -> str:
    """The checkout the run's landing record names, else the slot's ``cwd``.

    ``data.landing.worktree`` is written by ``branch-setup`` (a v2 workflow
    step) and carried into the record by the landing steps, so it is the run
    itself saying which checkout will be pushed. Measuring the slot's
    directory instead refused a round that landed from another repository's
    worktree: the worker's own repository had the request's tip already, and
    the walk said "nothing to land". A value that is not a directory (a
    worktree removed after its landing) falls back to ``cwd`` rather than
    turning a stale record into an undecidable walk, and so does a record
    whose worktree is a checkout of some other repository than the one its
    ``repo`` names (gds6-9wwj) -- the routing reads the record through the
    same check (:func:`.cflow2_triggers.landing_checkout`), so the probe and
    the push cannot measure different repositories."""
    from . import cflow2_triggers

    return cflow2_triggers.landing_checkout(cwd, scope) or cwd


def _run_relation(cwd: str, scope: str, manager: Any = None) -> str:
    """The run's ``inputs.relation``, or "" when it cannot be read. An
    unreadable run is not an error here: the probe reports the "" as a
    verdict it could not form rather than as "stacked".

    The run is looked for in the caller's directory first and then in the
    directory the daemon spawned its driver into. A probe run from another
    repository's checkout -- a round whose code lives in a clone the session
    works in, its run slot keyed to the session's own tree -- could not read
    the run at all, and the empty relation came back to the gate as exit 2
    while the run's inputs plainly said ``stacked`` (gds6-msg4). The slot,
    not the caller's directory, is what names the run."""
    for where in _run_dirs(cwd, scope, manager):
        store = cflow2_store.RunStore(where, scope)
        try:
            if not store.exists():
                continue
            state = store.load_state()
        except Exception:  # noqa: BLE001 - no run, unreadable run: try the next
            continue
        relation = ((state.get("data") or {}).get("inputs") or {}).get("relation")
        return str(relation or "").strip()
    return ""


def _run_dirs(cwd: str, scope: str, manager: Any = None) -> List[str]:
    """The directories a slot's run may live in, in the order to look: the
    caller's, then the driver session's spawn directory (as the daemon
    records it). ``manager`` None (a caller outside the daemon) leaves the
    list at the caller's directory."""
    out: List[str] = []
    if cwd:
        out.append(str(cwd))
    if manager is not None:
        name = cflow2_store.session_of(cflow2_store.normalize_scope(scope))
        try:
            session = manager.get(name)
        except Exception:  # noqa: BLE001 - unknown session: nothing to add
            session = None
        where = str(getattr(getattr(session, "sdef", None), "cwd", "") or "")
        if where and where not in out:
            out.append(where)
    return out


def _landing_target(manager: Any, mesh: Any, cwds: Sequence[str], cwd: str,
                    scope: str, relation: str) -> dict:
    """Run the Router and render it for the probe. Blocking: call it in a
    thread. A relation that is neither of the two the pushes use is a
    question this endpoint cannot answer, and says so."""
    from . import cflow2_triggers
    from .landing_route import Router

    if relation not in ("stacked", "independent"):
        return {"owner": None, "holder": None, "undecidable": True,
                "why": f"the run's relation is {relation!r}, not 'stacked' or "
                       f"'independent' -- no push would be filed for it",
                "passed": [], "refused": []}
    router = Router(manager, mesh, cflow2_triggers.landing_holders(manager, cwds))
    # ``scope`` is the run's slot (``s7051@main``); the Router reads mesh
    # membership by session name, as ``push_landing`` passes it, so a slot
    # name would find no mesh ("this session is in no mesh").
    session = cflow2_store.session_of(cflow2_store.normalize_scope(scope))
    found = (router.independent(cwd, session) if relation == "independent"
             else router.stacked(cwd, session))
    holder = found.holder
    return {
        "owner": found.owner,
        "holder": (None if holder is None else
                   {"cwd": holder.cwd, "run": holder.run, "main": holder.main,
                    "version": holder.version}),
        "why": found.why,
        "passed": list(found.passed),
        "refused": [s for s in found.why.split("; ") if s],
        "undecidable": found.undecidable,
        "demoted": found.demoted,
        "found_in": found.found_in,
        "relation": relation,
    }


async def h_cflow_skip(request: web.Request) -> web.Response:
    """Skip the rest of the current round: retire the active run and file the
    start request for the same workflow and context at round + 1.

    The forced version of what a ``recur: true`` run does by itself at a
    normal finish — the round count keeps climbing, so the loop's history
    still reads as "this is its Nth entry", and the ``web-skip`` marker on
    the archive and the request records that this round was cut short, not
    completed. Deliberately the *request* path, not a direct start: the agent
    still performs the start itself, so the run it drives is one it has read
    (see ``h_cflow_request``). Only an ACTIVE round can be skipped — once a
    round finished, its own next-round request is already on file and there
    is nothing left to cut short.
    """
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, _ = resolved
    current = cflow_engine.status(cwd, scope=scope)
    if current.get("status") in ("idle", "done", "aborted"):
        pending = current.get("pending_start") or {}
        if pending.get("by") == "recur":
            return json_error(
                400,
                "nothing to skip: this round already finished and its own "
                "next-round request is on file",
            )
        return json_error(400, "nothing to skip: no active round here")
    source = str(current.get("source") or "")
    if not source:
        return json_error(
            400, "nothing to skip: this run has no recorded source file"
        )
    context = str(current.get("context") or "") or None
    round_next = int(current.get("round") or 1) + 1
    cflow_engine.archive(by="web-skip", cwd=cwd, scope=scope)
    payload = cflow_engine.request_start(
        source, context=context, by="web-skip", round_no=round_next,
        cwd=cwd, scope=scope,
    )
    name = (payload.get("request") or {}).get("name") or source
    payload["nudge_scheduled_sessions"] = _schedule_cflow_nudges(
        request.app, cwd, scope, cflow_engine.nudge_for_request(name), force=True
    )
    return json_response(payload)


async def h_cflow_archive(request: web.Request) -> web.Response:
    """Retire the run (finished or not) into the scope's archive folder,
    freeing the slot for a new start. An active run is aborted first."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, _ = resolved
    payload = cflow_engine.archive(by="web", cwd=cwd, scope=scope)
    payload["nudge_scheduled_sessions"] = _schedule_cflow_nudges(
        request.app, cwd, scope, cflow_engine.NUDGE_ARCHIVED, force=True
    )
    return json_response(payload)


async def h_cflow_approve(request: web.Request) -> web.Response:
    """Approve the current gate / extend the loop limit — a human acting
    through the authenticated dashboard, same trust channel as the CLI.
    (Deliberately still not reachable by the agent: the MCP surface has no
    approve, and agents have no dashboard token.)"""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, _ = resolved
    payload = cflow_engine.approve(by="web", cwd=cwd, scope=scope)
    if payload.get("status") == "approved":
        payload["nudge_scheduled_sessions"] = await _nudge_sessions(
            request.app["manager"], cwd, scope, cflow_engine.NUDGE_APPROVED
        )
    return json_response(payload)


async def h_cflow_state_set(request: web.Request) -> web.Response:
    """Write one of the run's declared state paths from the dashboard.

    The web face of ``claunch cflow set``: the same engine write, as the
    person (``by="user"``) -- the dashboard token is the person's channel,
    as it is for approve. The path's ``editable:`` declaration still decides:
    an agent-only path is refused here exactly as it is on the CLI. The
    driving session is nudged so it reads the value from its payload now.
    """
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    path = str(body.get("path") or "").strip()
    if not path:
        return json_error(400, "'path' required in the JSON body")
    if "value" not in body:
        return json_error(400, "'value' required in the JSON body")
    value = body.get("value")
    payload = cflow_engine.set_state(path, value, by="user", cwd=cwd, scope=scope)
    if payload.get("changed"):
        payload["nudge_scheduled_sessions"] = await _nudge_sessions(
            request.app["manager"], cwd, scope,
            cflow_engine.nudge_for_state_write(payload["path"], payload["value"]),
        )
    return json_response(payload)


async def h_cflow_select(request: web.Request) -> web.Response:
    """Confirm (or override) a user-chooser branch from the dashboard."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    option = str(body.get("option") or "")
    if not option:
        return json_error(400, "'option' required in the JSON body")
    reason = str(body.get("reason") or "") or None
    payload = cflow_engine.select(option, reason, by="web", cwd=cwd, scope=scope)
    if payload.get("status") == "selected":
        payload["nudge_scheduled_sessions"] = await _nudge_sessions(
            request.app["manager"], cwd, scope, cflow_engine.NUDGE_SELECTED
        )
    return json_response(payload)


async def h_cflow_nudge(request: web.Request) -> web.Response:
    """Manually (re-)nudge the run directory's sessions from the dashboard —
    for when an auto-nudge was missed, or the agent simply stalled."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, _ = resolved
    nudged = await _nudge_sessions(
        request.app["manager"], cwd, scope, cflow_engine.NUDGE_CONTINUE
    )
    return json_response({"ok": True, "nudge_scheduled_sessions": nudged})


async def h_cflow_goto(request: web.Request) -> web.Response:
    """Force the run's current step (human override), then nudge the
    directory's sessions so the agent continues from the new position."""
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    step = str(body.get("step") or "")
    if not step:
        return json_error(400, "'step' required in the JSON body")
    reason = str(body.get("reason") or "") or None
    payload = cflow_engine.goto(step, by="web", reason=reason, cwd=cwd, scope=scope)
    payload["nudge_scheduled_sessions"] = await _nudge_sessions(
        request.app["manager"], cwd, scope, cflow_engine.nudge_for_state(step)
    )
    return json_response(payload)


async def h_cflow_goto_resolve(request: web.Request) -> web.Response:
    """Answer the agent's request to move to a step the workflow declares no
    route to — the dashboard half of ``claunch cflow goto --approve|--deny``.

    Separate from :func:`h_cflow_goto` rather than folded into it: that one
    forces a position the operator chose, this one answers a question the
    agent asked, and the difference is what the journal has to keep. Both end
    in a nudge, because both leave the agent with something new to read.
    """
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    decision = str(body.get("decision") or "")
    if decision not in ("approve", "deny"):
        return json_error(400, "'decision' must be 'approve' or 'deny'")
    reason = str(body.get("reason") or "") or None
    payload = cflow_engine.resolve_goto(
        decision, by="web", reason=reason, cwd=cwd, scope=scope
    )
    asked = (payload.get("goto_request") or {}).get("step") or ""
    payload["nudge_scheduled_sessions"] = await _nudge_sessions(
        request.app["manager"],
        cwd,
        scope,
        cflow_engine.NUDGE_GOTO_DENIED
        if decision == "deny"
        else cflow_engine.nudge_for_state(str(asked)),
    )
    return json_response(payload)


async def h_goto_request_submit(request: web.Request) -> web.Response:
    """Open the goto gate on a leader's request to move a child's run.

    Same caller model as the restart gate: the daemon cannot see the
    caller's environment, so the session travels in the body and the
    leader's side (the cflow MCP tool) is the one that decided who is
    asking. What the daemon DOES verify is the part only it can: that the
    named session actually commands the target (its own subtree), that the
    target owns exactly one registered run, and — inside the engine — that
    the named step exists and is not where the run already stands. Those
    failures come back as 400; a second pending request on the same run is
    a 409 (GateBusy).
    """
    body = await _json_body(request)
    record = request.app["goto_gate"].submit(
        session=str(body.get("session") or ""),
        target_session=str(body.get("target_session") or ""),
        step=str(body.get("step") or ""),
        reason=str(body.get("reason") or ""),
    )
    return json_response({"ok": True, "request": record})


async def h_goto_requests_list(request: web.Request) -> web.Response:
    """Every live request, then the recently settled ones — the web UI's
    notification cards and a leader checking on its own ask read here."""
    return json_response({"requests": request.app["goto_gate"].list()})


async def h_goto_request_approve(request: web.Request) -> web.Response:
    """The web UI's Approve: settle and apply the move through the engine's
    ordinary grant path, so the child run's journal keeps request and move
    attached to each other."""
    record = request.app["goto_gate"].approve(
        request.match_info["rid"], decided_by="web"
    )
    if record is None:
        return json_error(409, "no pending goto request with that id")
    return json_response({"ok": True, "request": record})


async def h_goto_request_deny(request: web.Request) -> web.Response:
    """The web UI's Deny: settle and move nothing. The refusal waits in the
    child run's state for its driver, exactly as when the driver itself had
    asked."""
    body = await _json_body(request)
    record = request.app["goto_gate"].deny(
        request.match_info["rid"],
        decided_by="web",
        reason=str(body.get("reason") or "") or None,
    )
    if record is None:
        return json_error(409, "no pending goto request with that id")
    return json_response({"ok": True, "denied": True, "request": record})


async def h_goto_request_withdraw(request: web.Request) -> web.Response:
    """The filing leader takes its question back. Only the asker may — the
    person's answer to a request they hold is approve or deny, and anyone
    else's withdrawal would settle a question that was not theirs."""
    body = await _json_body(request)
    actor = str(body.get("session") or "").strip()
    if not actor:
        return json_error(400, "session (the withdrawing leader) is required")
    record = request.app["goto_gate"].withdraw(request.match_info["rid"], actor=actor)
    if record is None:
        return json_error(409, "no pending goto request with that id")
    return json_response({"ok": True, "withdrawn": True, "request": record})


def _reminder_defaults() -> dict:
    """The reminder clock's machine defaults, read live from the config file
    — the same read the clock itself does each tick, so what this reports is
    what the next tick will act on."""
    cfg = store.daemon_config()
    return {
        "enabled": bool(cfg.get("cflow_reminder")),
        "interval": float(cfg.get("cflow_reminder_interval") or 0),
    }


async def h_cflow_reminder_defaults(request: web.Request) -> web.Response:
    try:
        return json_response({"defaults": _reminder_defaults()})
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_cflow_reminder_defaults_set(request: web.Request) -> web.Response:
    """Set the machine defaults for the reminder clock.

    Written to the config file, which the clock re-reads on every tick — so
    this applies within one poll, no daemon restart. The same keys answer to
    ``claunch daemon config cflow_reminder`` / ``cflow_reminder_interval``.
    """
    body = await _json_body(request)
    interval = body.get("interval")
    if interval is not None:
        try:
            interval = float(interval)
        except (TypeError, ValueError):
            return json_error(400, "'interval' must be a number of seconds")
        if interval < cflow_engine.REMINDER_MIN_INTERVAL:
            return json_error(
                400,
                f"reminder interval must be at least "
                f"{cflow_engine.REMINDER_MIN_INTERVAL:.0f}s",
            )
    try:
        if "enabled" in body:
            store.set_daemon_field("cflow_reminder", bool(body["enabled"]))
        if interval is not None:
            store.set_daemon_field("cflow_reminder_interval", interval)
        return json_response({"defaults": _reminder_defaults()})
    except store.StoreError as exc:
        return json_error(500, str(exc))


def _ping_defaults() -> dict:
    """The stall-ping clock's machine settings, read live from the config
    file — the same read the clock does each tick, so this reports what the
    next tick will act on."""
    cfg = store.daemon_config()
    return {
        "enabled": bool(cfg.get("cflow_ping")),
        "interval": float(cfg.get("cflow_ping_interval") or 0),
        "message": str(cfg.get("cflow_ping_message") or ""),
        "min_interval": cflow_clock.PING_MIN_INTERVAL,
    }


async def h_cflow_ping_defaults(request: web.Request) -> web.Response:
    try:
        return json_response({"defaults": _ping_defaults()})
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_cflow_ping_defaults_set(request: web.Request) -> web.Response:
    """Set the stall-ping clock's machine settings.

    Whether a session that has STOPPED at a step no gate is holding gets
    pinged, after how long, and with what text. Written to the config file,
    which the clock re-reads every tick — so this applies within one poll, no
    daemon restart. The same keys answer to ``claunch daemon config
    cflow_ping`` / ``cflow_ping_interval`` / ``cflow_ping_message``. Partial:
    only the keys sent change.
    """
    body = await _json_body(request)
    interval = body.get("interval")
    if interval is not None:
        try:
            interval = float(interval)
        except (TypeError, ValueError):
            return json_error(400, "'interval' must be a number of seconds")
        if interval < cflow_clock.PING_MIN_INTERVAL:
            return json_error(
                400,
                f"ping interval must be at least "
                f"{cflow_clock.PING_MIN_INTERVAL:.0f}s",
            )
    message = body.get("message")
    if message is not None:
        if not isinstance(message, str):
            return json_error(400, "'message' must be a string")
        message = message.strip()
    try:
        if "enabled" in body:
            store.set_daemon_field("cflow_ping", bool(body["enabled"]))
        if interval is not None:
            store.set_daemon_field("cflow_ping_interval", interval)
        if message is not None:
            # Empty clears it back to the packaged default rather than
            # pinging with a frame and no words in it.
            store.set_daemon_field("cflow_ping_message", message or None)
        return json_response({"defaults": _ping_defaults()})
    except store.StoreError as exc:
        return json_error(500, str(exc))


def _model_prices() -> dict:
    """The price table, read live from the config file — the same read the
    dashboard's cost estimate makes when it draws a rail row or the detail
    panel, so what this reports is what the next poll will price against.
    Keyed by provider and then by the model id as the harness records it on
    the transcript (``context.model``); each row holds per-1M-token rates
    (:mod:`claude_launcher.model_prices`). ``profiles`` maps each profile to
    the provider it resolves to: the dashboard knows a session's profile, and
    this is how it finds the provider tier to price that session under."""
    cfg = store.daemon_config()
    prices = model_prices_mod.normalize(cfg.get("model_prices"))
    currency = str(cfg.get("model_price_currency") or "$")
    try:
        profiles = model_prices_mod.profile_providers()
    except store.StoreError:
        profiles = {}
    return {"prices": prices, "currency": currency, "profiles": profiles,
            "any": model_prices_mod.ANY}


async def h_model_prices(request: web.Request) -> web.Response:
    try:
        return json_response(_model_prices())
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_model_prices_set(request: web.Request) -> web.Response:
    """Set the price table the dashboard's cost estimates use.

    Written to the config file (``daemon.model_prices``) and read live, so
    a PUT is what the next dashboard poll prices against; the currency
    symbol (``daemon.model_price_currency``) also answers to ``claunch
    daemon config model_price_currency``. The table itself is replaced
    whole — the UI reads it back after the write; an empty table clears
    it, which turns the estimated-price display back off. Partial on
    purpose: only the keys sent change. Validation is
    :func:`model_prices.clean` (provider → model → rates; a legacy row keyed
    by model id alone is stored under ``"*"``).
    """
    body = await _json_body(request)
    prices_out = None
    currency_out = None
    if "prices" in body:
        try:
            prices_out = model_prices_mod.clean(body["prices"]) or None
        except ValueError as exc:
            return json_error(400, str(exc))
    if "currency" in body:
        currency = body["currency"]
        if currency is not None:
            if not isinstance(currency, str):
                return json_error(400, "'currency' must be a string")
            currency = currency.strip()
            if len(currency) > 8:
                return json_error(400, "'currency' must be at most 8 characters")
        currency_out = currency or None
    try:
        if prices_out is not None or "prices" in body:
            store.set_daemon_field("model_prices", prices_out)
        if currency_out is not None or "currency" in body:
            store.set_daemon_field("model_price_currency", currency_out)
        return json_response(_model_prices())
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_providers(request: web.Request) -> web.Response:
    """Everything Settings ▸ Providers draws: the installed providers with the
    problems each one has, the preset files, the profiles that select one."""
    try:
        return json_response(provider_install.listing())
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_providers_save(request: web.Request) -> web.Response:
    """Create or replace ``providers.<name>`` from the install form.

    Validated before anything is written (:func:`provider_install.save`), so a
    400 leaves ``~/.claude-launcher/.claunch.yaml`` byte-identical — the answer is the reason,
    not a half-written entry. With ``profile``, the selection is written in the
    same atomic save, so the two cannot disagree. Answers with the fresh
    listing, which is what the page redraws from.
    """
    body = await _json_body(request)
    entry = body.get("entry")
    if not isinstance(entry, dict):
        return json_error(400, "'entry' must be an object of provider fields")
    profile = body.get("profile") or None
    if profile is not None and not isinstance(profile, str):
        return json_error(400, "'profile' must be a profile name or null")
    try:
        provider_install.save(body.get("name"), entry, profile=profile)
    except provider_install.InstallError as exc:
        return json_error(400, str(exc))
    except ProfileError as exc:
        return json_error(400, str(exc))
    except store.StoreError as exc:
        return json_error(500, str(exc))
    return json_response(provider_install.listing())


async def h_providers_check(request: web.Request) -> web.Response:
    """One real call to the backend the form describes (or a stored provider).

    The probe answers; it never decides. A refusal here is information for the
    person saving the entry, so the status is 200 with ``ok: false`` and the
    scheme/timeout case carries the same shape.
    """
    body = await _json_body(request)
    entry = body.get("entry")
    profile = body.get("profile") or None
    if profile is not None and not isinstance(profile, str):
        return json_error(400, "'profile' must be a profile name or null")
    if not isinstance(entry, dict) or not entry:
        name = body.get("name")
        if not name:
            return json_error(400, "pass 'entry' (the form's values) or 'name'")
        try:
            entry = providers.entries().get(str(name))
        except store.StoreError as exc:
            return json_error(500, str(exc))
        if not entry:
            return json_error(404, f"unknown provider {name!r}")
    api_key = str(entry.get("api_key") or "").strip() or None
    token_source = "provider api_key" if api_key else ""
    if not api_key and profile:
        # A profile's set-token secret is the usual place a provider's key
        # lives; the probe uses it the way a launch would, and says so.
        try:
            candidate = profile_mod.resolve(profile)
            api_key = (
                credentials.own_token(candidate)
                or credentials.access_token(candidate)
            )
            if api_key:
                token_source = f"profile {profile} token"
        except (ProfileError, credentials.CredentialsError, OSError):
            # No token on this machine is not an error here: the check goes
            # out unauthenticated and says so, which is the answer the person
            # needs before they save.
            api_key = None
    result = await provider_install.probe(entry, api_key)
    result["authenticated"] = bool(api_key)
    result["token_source"] = token_source
    return json_response(result)


async def h_quickjob_get(request: web.Request) -> web.Response:
    """The quick-job defaults — what the dashboard's leader form is prefilled
    with. Read live from the config file, like every launcher setting."""
    try:
        return json_response({"quick_job": quickjob.load()})
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_quickjob_set(request: web.Request) -> web.Response:
    """Update the quick-job defaults from the dashboard.

    Written to the config file — the same ``quick_job`` block a user edits by
    hand — so the form and the YAML can never disagree about what the
    defaults are. Partial on purpose: only the keys sent change.
    """
    body = await _json_body(request)
    try:
        return json_response({"quick_job": quickjob.save(body)})
    except (ValueError, TypeError) as exc:
        return json_error(400, str(exc))
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_cflow_reminder_run_set(request: web.Request) -> web.Response:
    """Set (or clear) one run's reminder override from the dashboard.

    Stored in the run's own state, so it is archived with the run and the
    next run in the slot starts back on the defaults. ``clear: true`` drops
    the override; otherwise ``enabled`` and/or ``interval`` merge over
    whatever override was set before.
    """
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, body = resolved
    if body.get("clear"):
        payload = cflow_engine.set_reminder(None, None, by="web", cwd=cwd, scope=scope)
    else:
        enabled = body.get("enabled")
        interval = body.get("interval")
        if enabled is None and interval is None:
            return json_error(
                400, "nothing to set: pass 'enabled' and/or 'interval', "
                "or 'clear': true"
            )
        if interval is not None:
            try:
                interval = float(interval)
            except (TypeError, ValueError):
                return json_error(400, "'interval' must be a number of seconds")
        payload = cflow_engine.set_reminder(
            None if enabled is None else bool(enabled),
            interval, by="web", cwd=cwd, scope=scope,
        )
    try:
        payload["defaults"] = _reminder_defaults()
    except store.StoreError:
        pass  # the override was set; broken config only hides the defaults
    return json_response(payload)


async def h_cflow_reminder_skip(request: web.Request) -> web.Response:
    """Let ONE of a run's cflow reminders go by, without switching it off.

    The narrow verb beside the switch above: it re-arms the clock's timer for
    this run and drops any reminder already held for a stopped session, and
    it writes nothing — no override, no state, nothing archived with the run.
    A person watching a session do one long thing wants *this* reminder not
    to land in the middle of it, and paying for that with a pause they have
    to remember to undo is how a run goes quiet for the rest of the day.

    Answers ``skipped: false`` — not an error — when this daemon's clock was
    keeping no timer for the run. Nothing was coming, so nothing was stopped,
    and the next poll's ``timers`` says why in the run's own words.
    """
    resolved, err = await _cflow_action_cwd(request)
    if err:
        return err
    cwd, scope, _body = resolved
    clock = (request.app.get("cflow_clocks") or {}).get("reminder")
    if clock is None:
        # No clock on this daemon means no reminder is ever coming from it.
        # Reported rather than answered `skipped: false`, because the two are
        # different facts and only this one is worth acting on.
        return json_error(503, "this daemon runs no cflow reminder clock")
    return json_response(
        {"cwd": cwd, "scope": scope, "skipped": bool(clock.skip(cwd, scope))}
    )


# --------------------------------------------------------------------------- #
# mesh
# --------------------------------------------------------------------------- #
def _mesh_mgr(request: web.Request) -> MeshManager:
    return request.app["mesh"]


async def h_mesh_list(request: web.Request) -> web.Response:
    mm = _mesh_mgr(request)
    rail_view = request.query.get("view") == "rail"
    # ``?project=`` narrows to one project's meshes; absent = every mesh.
    project_filter = str(request.query.get("project") or "").strip()
    # ``?state=`` is the roster filter of every mesh in the full answer, as on
    # /api/mesh/<name>; absent = the current members (claunch-cj2th).
    state = str(request.query.get("state") or mesh_mod.DEFAULT_MEMBER_STATE)
    if not rail_view and not mesh_mod.valid_member_state(state):
        return json_error(400, f"invalid member state: {state!r}")
    meshes = [m for m in mm.list() if projects.matches(m.project, project_filter)]
    if rail_view:
        # The rail view is what the sidebar polls: names, local members and
        # counts. The member graph (every pair of every member, with its
        # state) was 480KB of the 525KB full answer on a nine-mesh daemon,
        # and only the mesh page and the flow view draw it -- they fetch
        # /api/mesh/<name>, which still carries it.
        return json_response({
            "meshes": [mm.mesh_rail_info(m) for m in meshes],
            "outgoing": mm.outgoing_list(),
            "relay": _relay_rail(request.app["relay_state"]()),
        })
    # The full answer carries every mesh's member graph. Built on the loop it
    # is the same multi-second stall /api/mesh/<name> had (claunch-qfjsn,
    # claunch-1o4bz.1.1), once per mesh. As there: the rest of each mesh is
    # encoded here, since it shares objects with live state, and each mesh's
    # pair table is built
    # and encoded on a worker thread from copies taken on the loop, then
    # joined in as that mesh's last key.
    infos = [mm.mesh_info(m, state=state, defer_links=True) for m in meshes]
    builders = [info.pop("member_links") for info in infos]
    heads = [_dumps(info) for info in infos]
    tail = _dumps({"outgoing": mm.outgoing_list(), "relay": request.app["relay_state"]()})
    links = await asyncio.to_thread(lambda: [_dumps(build()) for build in builders])
    body = ", ".join(
        head[:-1] + ', "member_links": ' + link + "}" for head, link in zip(heads, links)
    )
    return json_text_response('{"meshes": [' + body + "], " + tail[1:])


#: The relay round-trip readings (relay_uplink.RelayUplink.latency). They
#: move on every uplink ping, five seconds apart, so a rail answer carrying
#: them was never the same bytes twice (claunch-4thlk.1). The rail's relay
#: badge does not draw them; the latency badge gets the same numbers on the
#: control socket's pong, which is where a fresh reading belongs.
_RELAY_LATENCY_KEYS = ("rtt_ms", "rtt_age", "pending_ms")


def _relay_rail(relay):
    """``relay`` without the per-ping latency readings, for the rail poll."""
    if not isinstance(relay, dict) or not isinstance(relay.get("relays"), list):
        return relay
    rows = [
        {k: v for k, v in row.items() if k not in _RELAY_LATENCY_KEYS}
        if isinstance(row, dict) else row
        for row in relay["relays"]
    ]
    return {**relay, "relays": rows}


async def h_mesh_create(request: web.Request) -> web.Response:
    body = await _json_body(request)
    mesh = _mesh_mgr(request).create(
        str(body.get("name") or ""), project=str(body.get("project") or "")
    )
    return json_response(_mesh_mgr(request).mesh_info(mesh), status=201)


async def h_mesh_get(request: web.Request) -> web.Response:
    mm = _mesh_mgr(request)
    mesh = mm.get(request.match_info["mesh"])
    # `?session=` asks "which member am I?" — answered as `you`. Optional, so
    # the dashboard poll (which is nobody's session) is unchanged.
    session = str(request.query.get("session") or "")
    # `?state=` is the roster filter, applied before the expensive half of
    # the answer is built rather than after it reaches the page. Absent means
    # the current members (claunch-cj2th); `?state=all` is the whole roster.
    state = str(request.query.get("state") or mesh_mod.DEFAULT_MEMBER_STATE)
    if not mesh_mod.valid_member_state(state):
        return json_error(400, f"invalid member state: {state!r}")
    info = mm.mesh_info(mesh, session=session, state=state, defer_links=True)
    build_links = info.pop("member_links")
    head = _dumps({**info, "relay": request.app["relay_state"]()})
    # Every member pair, built and encoded on a worker thread: on a roster of
    # thousands that is millions of rows, and on the loop it stalled every
    # terminal for 4.9s to 12.9s (claunch-1o4bz.1.1). The builder reads only
    # copies taken above, on the loop. The rest of the answer is encoded
    # here, since it shares objects with live state; the two are joined as
    # text, so member_links is simply the last key.
    links = await asyncio.to_thread(lambda: _dumps(build_links()))
    return json_text_response(head[:-1] + ', "member_links": ' + links + "}")


async def h_mesh_delete(request: web.Request) -> web.Response:
    _mesh_mgr(request).delete(request.match_info["mesh"])
    return json_response({"ok": True})


async def h_mesh_join(request: web.Request) -> web.Response:
    body = await _json_body(request)
    session = str(body.get("session") or "")
    if not session:
        return json_error(400, "'session' required in the JSON body")
    # DEPRECATED body "handle" (claunch-exo1o): the member's handle is its
    # session name; a handle sent anyway only hints the role, then is dropped.
    result = await _mesh_mgr(request).join(
        request.match_info["mesh"],
        session,
        handle="",
        role=mesh_mod.legacy_handle_role(
            body.get("handle"), session, body.get("role")),
        subroles=_subroles_in(body),
        code=str(body.get("code") or "") or None,
    )
    if isinstance(result, dict):  # codeless remote join: pended for approval
        return json_response(result, status=202)
    return json_response(result.to_dict(), status=201)


def _subroles_in(body: dict) -> list:
    """``subroles`` as a request body carries it: a list, or one
    comma-separated string from a hand-typed call."""
    raw = body.get("subroles")
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, list):
        return []
    return [str(r).strip() for r in raw if str(r or "").strip()]


async def h_mesh_member_subroles(request: web.Request) -> web.Response:
    """Change one live member's subroles.

    Body: ``{"add": [...]}`` and/or ``{"remove": [...]}``, or ``{"set":
    [...]}`` for the whole list. The primary role is not edited here:
    :func:`h_mesh_member_roles` takes it, so a caller that meant only the
    subroles cannot move the primary by a stray field.
    """
    body = await _json_body(request)
    if "role" in body:
        return json_error(
            400, "the primary 'role' is not edited here — PATCH "
            ".../members/<handle>/roles changes it; send 'add', 'remove' or "
            "'set' for the subroles"
        )
    replace = None
    if "set" in body:
        replace = _subroles_in({"subroles": body.get("set")})
    member = _mesh_mgr(request).set_subroles(
        request.match_info["mesh"],
        request.match_info["handle"],
        add=_subroles_in({"subroles": body.get("add")}),
        remove=_subroles_in({"subroles": body.get("remove")}),
        replace=replace,
    )
    return json_response(member.to_dict())


async def h_mesh_member_roles(request: web.Request) -> web.Response:
    """Change one live member's roles: its primary and/or its subroles.

    Body: ``{"role": "leader"}`` for the primary, and ``add``/``remove`` or
    ``set`` for the subroles as :func:`h_mesh_member_subroles` takes them;
    any combination in one call, applied as one change. The member is typed
    a notice of the change, with the new stance when the primary moved.
    """
    body = await _json_body(request)
    fields = ("role", "add", "remove", "set")
    if not any(k in body for k in fields):
        return json_error(
            400, "send 'role' for the primary and/or 'add', 'remove' or "
            "'set' for the subroles"
        )
    role = body.get("role")
    if role is not None and not isinstance(role, str):
        return json_error(400, "'role' is one role name")
    replace = None
    if "set" in body:
        replace = _subroles_in({"subroles": body.get("set")})
    member = _mesh_mgr(request).set_member_roles(
        request.match_info["mesh"],
        request.match_info["handle"],
        role=role,
        add=_subroles_in({"subroles": body.get("add")}),
        remove=_subroles_in({"subroles": body.get("remove")}),
        replace=replace,
    )
    return json_response(member.to_dict())


async def h_mesh_leave(request: web.Request) -> web.Response:
    member = await _mesh_mgr(request).leave(
        request.match_info["mesh"], request.match_info["handle"]
    )
    return json_response({"ok": True, "handle": member.handle})


async def _mesh_audience(
    manager: SessionManager, board, session: str, status: str
) -> List[str]:
    """The sessions assigned an issue in ``status`` on ``session``'s board.

    The board is the one the sender's directory files on — the leader's
    selector means *its* landing queue, not every board the daemon serves.
    """
    try:
        cwd = manager.get(session).sdef.cwd
    except ManagerError:
        raise MeshError(
            f"audience selectors need a sender session on this daemon; "
            f"{session!r} is not one"
        ) from None
    try:
        root = await board.root_for(cwd)
        if root is None:
            raise MeshError(f"{session!r} files on no board ({cwd})")
        rows = await board.issues(root)
    except BeadsError as exc:
        raise MeshError(f"the board could not be read: {exc}") from None
    return sorted({
        str(r.get("assignee")) for r in rows
        if r.get("status") == status and r.get("assignee")
    })


async def h_mesh_send(request: web.Request) -> web.Response:
    body = await _json_body(request)
    sender = str(body.get("from") or "")
    to = body.get("to")
    text = body.get("body")
    if not sender:
        return json_error(400, "'from' required (a handle or a session name)")
    if not isinstance(to, (str, list)) or not to:
        return json_error(
            400, "'to' must be '*', an audience selector (@in_review), a "
            "handle, or a list of handles"
        )
    if not isinstance(text, str):
        return json_error(400, "'body' must be a string")
    sections = body.get("sections")
    ref = body.get("ref")
    # A send that timed out on the client is queued there with this id
    # (claunch-19liw.2.1). The id is claimed before the send is awaited, so
    # a drain that runs meanwhile leaves the queued copy alone, and recorded
    # as applied once it is sent, so that copy is dropped afterwards. A copy
    # that arrives live again is answered without a second send.
    from .. import request_spool
    from . import spool_drain
    request_id = request.headers.get(request_spool.HEADER, "")
    if request_id and not spool_drain.claim(request.app, request_id):
        return json_response({
            "id": None, "recipients": [], "duplicate": request_id,
            "relay": request.app["relay_state"](),
        })
    try:
        result = await _mesh_mgr(request).send(
            request.match_info["mesh"],
            sender,
            to,
            text,
            external=bool(body.get("external")),
            type=str(body.get("type") or "say"),
            reply_to=str(body.get("reply_to") or "") or None,
            sections=sections if isinstance(sections, dict) else None,
            ref=ref if isinstance(ref, dict) else None,
            # Which NAMESPACE the caller meant: a handle or a session name.
            # Both can be live at once on one daemon, and the token alone
            # does not say which (claunch-k1a10). Callers that typed a
            # handle (the dashboard's sender picker) say so; the CLI's
            # default (`$CLAUNCH_SESSION`) does not, and is read as a
            # session name.
            sender_is_handle=bool(body.get("sender_is_handle")),
        )
        if request_id:
            spool_drain.seen_ids(request.app).add(request_id)
    finally:
        if request_id:
            spool_drain.release(request.app, request_id)
    return json_response({**result, "relay": request.app["relay_state"]()})


async def h_mesh_urgent(request: web.Request) -> web.Response:
    """The exception path to a member the sender is not connected to.

    ``from`` is the caller's own session (empty: the human operator). A body
    ``external`` flag is not read — see :meth:`MeshManager.urgent_send`.
    """
    body = await _json_body(request)
    to = body.get("to")
    text = body.get("body")
    if not isinstance(to, str) or not to:
        return json_error(400, "'to' must be one handle or session name")
    if not isinstance(text, str):
        return json_error(400, "'body' must be a string")
    result = _mesh_mgr(request).urgent_send(
        request.match_info["mesh"],
        str(body.get("from") or ""),
        to,
        text,
        reason=str(body.get("reason") or ""),
        target_mesh=str(body.get("target_mesh") or ""),
    )
    return json_response({**result, "relay": request.app["relay_state"]()})


async def h_mesh_history(request: web.Request) -> web.Response:
    try:
        limit = int(request.query.get("limit", 50))
        offset = int(request.query.get("offset", 0))
    except ValueError:
        return json_error(400, "limit and offset must be integers")
    if limit < 0 or offset < 0:
        return json_error(400, "limit and offset must be zero or greater")
    message_filter = request.query.get("filter", "all")
    if message_filter not in {"all", "current", "archived"}:
        return json_error(400, "filter must be all, current, or archived")
    # Annotated: each message carries who it resolves to *now*, and which of
    # those have actually had it typed in. The sequence view is drawn from
    # this — an arrow that has left but not landed is a different fact from
    # one that landed, and the log alone cannot tell them apart.
    page = _mesh_mgr(request).history_annotated_page(
        request.match_info["mesh"],
        limit=limit,
        offset=offset,
        message_filter=message_filter,
    )
    return json_response(page)


async def h_mesh_owed(request: web.Request) -> web.Response:
    """Who has been asked something and answered nothing — per message.

    ``?state=`` narrows the roster before the ledger is built, the same way
    and for the same cost as on the mesh itself (see :func:`h_mesh_get`).
    ``?handle=`` narrows it to one member, which overrides ``state`` so that
    a member asked for by name is answered for whatever its session's state.
    """
    mm = _mesh_mgr(request)
    state = str(request.query.get("state") or "all")
    if not mesh_mod.valid_member_state(state):
        return json_error(400, f"invalid member state: {state!r}")
    handle = request.query.get("handle") or None
    return json_response(
        mm.owed_report(
            mm.get(request.match_info["mesh"]), state=state, handle=handle
        )
    )


async def h_mesh_flows(request: web.Request) -> web.Response:
    """What every member of this mesh is *doing*: its cflow run, and the
    workflow graph that run is walking.

    The roster says who is in the room and who may speak to whom; this says
    where each of them has got to. Kept off ``/api/mesh/{mesh}`` on purpose —
    that payload is polled by a page which does not need the graphs, and a
    workflow snapshot is an order of magnitude bigger than a member row.

    Graphs are deduplicated by what they contain, not by where they came
    from. ``workflow@cwd`` was the key, and a mesh whose members each stand
    in their own worktree defeats it entirely: one workflow file, copied into
    73 trees, shipped 73 identical 247KB graphs -- 16.3MB of a 11.9MB answer
    (mesh-0826, 2026-09-20). The digest collapses those to one and still
    separates two runs of the same name over an edited YAML, which is what
    the directory in the old key was there to do.

    ``state`` narrows the roster first, the same word :func:`h_mesh_get`
    takes: a lane is drawn per member, and a member whose session has ended
    has a run nobody is driving.

    Remote members carry no run: their state lives on their own daemon, and
    saying so is more use than an empty track that reads as "not started".

    An *exited* session still carries one. A run outlives the agent driving
    it — the state is on disk, and the session is resumable — so a stopped
    member reports where its run got to, flagged ``stopped``; only a member
    whose session is not even a record any more has nothing to show. Reading
    the first as the second is how a run that has real work in it comes to
    look like one that never started.
    """
    mm = _mesh_mgr(request)
    mesh = mm.get(request.match_info["mesh"])
    state = str(request.query.get("state") or "all")
    if not mesh_mod.valid_member_state(state):
        return json_error(400, f"invalid member state: {state!r}")
    manager: SessionManager = request.app["manager"]
    known = {s.sdef.name: s for s in manager.list()}

    flows: dict = {}
    workflows: dict = {}
    #: workflow@cwd -> digest, so one tree's snapshot is read once per poll
    #: even though several members may stand in it.
    digests: dict = {}
    for handle in sorted(mesh.members):
        member = mesh.members[handle]
        if not mesh_mod.member_in_state(mm.member_category(mesh, member), state):
            continue
        if not mm.is_local_member(mesh, member):
            flows[handle] = {
                "session": member.session,
                "machine": member.machine,
                "remote": True,
            }
            continue
        session = known.get(member.session)
        if session is None:
            flows[handle] = {"session": member.session, "status": "no_session"}
            continue
        cwd = _session_cwd(session)
        if not cwd:
            # A run is keyed by a directory; a session that has none drives no
            # run. Saying so beats attributing it whatever is running in the
            # daemon's own directory, which is where an empty cwd resolves to.
            flows[handle] = {"session": member.session, "status": "no_cwd"}
            continue
        # No reports: the card shows a track, not prose — and this endpoint
        # now reads every member's slot, retired ones included.
        entry = _cflow_entry(manager, cwd, member.session, reports=False)
        flows[handle] = {**entry, "session": member.session}
        if session.exited:
            # Stated, not left to be inferred from an empty `sessions`: it
            # outranks the run's own status on the card, because a recorded
            # position nobody is driving is not progress and cannot be
            # unblocked into any.
            flows[handle]["stopped"] = True
        name = entry.get("workflow")
        if entry.get("status") in (None, "idle", "error") or not name:
            continue
        where = f"{name}@{cwd}"
        if where not in digests:
            try:
                graph = _serialize_workflow(
                    cflow_state.load_snapshot(cwd, member.session)
                )
            except (WorkflowError, StateError, OSError) as exc:
                # A missing or unreadable snapshot costs the track, not the
                # card: status, step and blockage all still read.
                digests[where] = None
                flows[handle]["graph_error"] = str(exc)
                continue
            digest = hashlib.sha256(
                json.dumps(graph, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()[:16]
            digests[where] = digest
            workflows.setdefault(digest, graph)
        if digests[where] is None:
            flows[handle]["graph_error"] = "workflow snapshot unreadable"
            continue
        flows[handle]["key"] = digests[where]
    return json_response(
        {"mesh": mesh.name, "flows": flows, "workflows": workflows}
    )


async def h_mesh_nudge(request: web.Request) -> web.Response:
    """Ask a member about its unanswered mail now, without waiting for the
    heartbeat. Optional ``{"body": "..."}`` replaces the heartbeat's text."""
    body = await _json_body(request)
    note = body.get("body")
    if note is not None and not isinstance(note, str):
        return json_error(400, "'body' must be a string")
    result = await _mesh_mgr(request).nudge(
        request.match_info["mesh"],
        request.match_info["handle"],
        str(note or ""),
    )
    return json_response(result)


async def h_mesh_owed_dismiss(request: web.Request) -> web.Response:
    """Write off a member's unanswered mail: one message with ``{id}`` on the
    path, the lot without it."""
    mid = request.match_info.get("id")
    result = _mesh_mgr(request).dismiss_owed(
        request.match_info["mesh"],
        request.match_info["handle"],
        [mid] if mid else None,
    )
    return json_response(result)


async def h_mesh_policy_get(request: web.Request) -> web.Response:
    mm = _mesh_mgr(request)
    mesh = mm.get(request.match_info["mesh"])
    return json_response({"policy": mesh.policy})


async def h_mesh_policy_set(request: web.Request) -> web.Response:
    body = await _json_body(request)
    policy = _mesh_mgr(request).set_policy(
        request.match_info["mesh"], body, by="api")
    return json_response({"policy": policy,
                          "warnings": delivery_strategy.mesh_warnings(policy)})


async def h_mesh_policy_revert(request: web.Request) -> web.Response:
    """Put back the mesh's delivery blocks as they were before the last
    recorded change (claunch-2ybw3.1)."""
    policy = _mesh_mgr(request).revert_policy(
        request.match_info["mesh"], by="api")
    return json_response({"policy": policy,
                          "warnings": delivery_strategy.mesh_warnings(policy)})


async def h_mesh_policy_history(request: web.Request) -> web.Response:
    return json_response(
        {"history": _mesh_mgr(request).policy_history(request.match_info["mesh"])})


async def h_mesh_roles_get(request: web.Request) -> web.Response:
    return json_response(
        _mesh_mgr(request).roles_view(request.match_info["mesh"])
    )


async def h_mesh_roles_set(request: web.Request) -> web.Response:
    """Upload this mesh's role set, or reset it to the packaged vocabulary.

    The body is ``{"yaml": "..."}`` (what a user edits) or ``{"roles": {...}}``
    (an already-parsed document); either may be null to reset. Uploads are not
    retroactive — members already on the roster keep the role they joined with.
    """
    body = await _json_body(request)
    if "yaml" in body:
        doc = body.get("yaml")
        if doc is not None and not isinstance(doc, str):
            return json_error(400, "'yaml' must be a string or null")
        if isinstance(doc, str) and not doc.strip():
            doc = None  # an emptied editor means "reset", not "empty set"
    elif "roles" in body:
        doc = body.get("roles")
    else:
        return json_error(400, "send {'yaml': ...} or {'roles': ...}")
    result = await _mesh_mgr(request).set_roles(request.match_info["mesh"], doc)
    return json_response(result)


async def h_mesh_invite(request: web.Request) -> web.Response:
    result = _mesh_mgr(request).invite(request.match_info["mesh"])
    return json_response({**result, "relay": request.app["relay_state"]()})


async def h_mesh_invites_list(request: web.Request) -> web.Response:
    return json_response(
        {"invites": _mesh_mgr(request).invite_list(request.match_info["mesh"])}
    )


async def h_mesh_invite_revoke(request: web.Request) -> web.Response:
    revoked = _mesh_mgr(request).invite_revoke(
        request.match_info["mesh"], request.match_info["prefix"]
    )
    return json_response({"revoked": revoked})


async def h_mesh_join_requests_all(request: web.Request) -> web.Response:
    # The notice panel's poll (claunch-efpoi.2): every mesh's waiting join
    # requests in one list, each row naming its mesh for approve/deny.
    return json_response({"requests": _mesh_mgr(request).join_requests_all()})


async def h_mesh_request_approve(request: web.Request) -> web.Response:
    result = await _mesh_mgr(request).approve_request(
        request.match_info["mesh"], request.match_info["rid"]
    )
    return json_response(result)


async def h_mesh_request_deny(request: web.Request) -> web.Response:
    result = await _mesh_mgr(request).deny_request(
        request.match_info["mesh"], request.match_info["rid"]
    )
    return json_response(result)


async def h_mesh_invitation(request: web.Request) -> web.Response:
    body = await _json_body(request)
    machine = str(body.get("machine") or "")
    session = str(body.get("session") or "")
    if not machine or not session:
        return json_error(400, "'machine' and 'session' required")
    # DEPRECATED body "handle" (claunch-exo1o): see h_mesh_join.
    member = await _mesh_mgr(request).invite_member(
        request.match_info["mesh"],
        machine,
        session,
        handle="",
        role=mesh_mod.legacy_handle_role(
            body.get("handle"), session, body.get("role")),
        subroles=_subroles_in(body),
    )
    return json_response({"member": member}, status=201)


async def h_relay_settings(request: web.Request) -> web.Response:
    service = request.app.get("relay_settings")
    if service is None:
        return json_error(503, "Relay settings are not available yet")
    return json_response(service.state())


async def h_relay_save(request: web.Request) -> web.Response:
    service = request.app.get("relay_settings")
    if service is None:
        return json_error(503, "Relay settings are not available yet")
    try:
        result = await service.save(await _json_body(request))
    except ValueError as exc:
        return json_error(400, str(exc))
    return json_response(result)


async def h_relay_allow_boards(request: web.Request) -> web.Response:
    """Set the boards ONE relay may hand out (claunch-6hhbz.2).

    Body: ``{"boards": ["<board>", ...]}``. ``[]`` turns the relay off as a
    board host — the key's absent state and an empty list mean the same thing,
    so the empty form removes the key rather than storing ``[]``.

    The key is off by default, and this route is the only way to set it: it
    touches nothing else on the row, so a relay's token and url cannot be lost
    by a screen that never showed them.
    """
    service = request.app.get("relay_settings")
    if service is None:
        return json_error(503, "Relay settings are not available yet")
    body = await _json_body(request)
    try:
        result = await service.save_allow_boards(
            request.match_info["relay"], body.get("boards"),
        )
    except ValueError as exc:
        return json_error(400, str(exc))
    return json_response(result)


async def h_relay_allow_writes(request: web.Request) -> web.Response:
    """Set the boards ONE relay may WRITE to (claunch-0rz8h).

    Body: ``{"boards": ["<board>", ...]}``. ``[]`` turns writes off for that
    relay. A board the row does not also hand out for reading is refused with
    400 and named — see ``store.set_allow_writes`` for why that is a refusal
    rather than a silent drop.

    Separate from the read route because the two keys are separate: a save of
    one must not touch the other, or a screen showing both tick columns would
    clear one of them on every save.
    """
    service = request.app.get("relay_settings")
    if service is None:
        return json_error(503, "Relay settings are not available yet")
    body = await _json_body(request)
    try:
        result = await service.save_allow_writes(
            request.match_info["relay"], body.get("boards"),
        )
    except ValueError as exc:
        return json_error(400, str(exc))
    return json_response(result)


async def h_relay_peers(request: web.Request) -> web.Response:
    mm = _mesh_mgr(request)
    if mm.peer_lister is None:
        return json_error(
            400, "relay uplink is not running — no peers to list"
        )
    try:
        names = await mm.peer_lister()
    except Exception as exc:  # noqa: BLE001 — surface PeerError as 400
        return json_error(400, str(exc))
    return json_response(
        {"peers": sorted(names), "relay": request.app["relay_state"]()}
    )


async def h_relay_peer_sessions(request: web.Request) -> web.Response:
    mm = _mesh_mgr(request)
    if mm.peer_transport is None:
        return json_error(400, "relay uplink is not running")
    machine = request.match_info["machine"]
    payload = await mm.peer_transport(machine, "/peer/sessions", {})
    return json_response(
        {"machine": machine, "sessions": payload.get("sessions", [])}
    )


def _describe_workspaces() -> list:
    """Every registered workspace as :func:`reposync.describe` sees it. A
    workspace that is not a readable git repository is listed with its error,
    so the asker can tell "not here" from "here but broken"."""
    rows = []
    for ws in workspaces.list_all():
        try:
            doc = reposync.describe(reposync.toplevel(ws.path))
        except reposync.SyncError as exc:
            rows.append({"workspace": ws.name, "error": str(exc)})
            continue
        rows.append({"workspace": ws.name, **doc})
    return rows


async def h_peer_repos(request: web.Request) -> web.Response:
    return json_response({"repos": await asyncio.to_thread(_describe_workspaces)})


async def h_reposync_repos(request: web.Request) -> web.Response:
    """This daemon's own answer to /peer/repos, for the CLI and the web UI."""
    return json_response({
        "repos": await asyncio.to_thread(_describe_workspaces),
        "relay": request.app["relay_state"](),
    })


async def h_relay_peer_repos(request: web.Request) -> web.Response:
    mm = _mesh_mgr(request)
    if mm.peer_transport is None:
        return json_error(400, "relay uplink is not running")
    machine = request.match_info["machine"]
    try:
        payload = await mm.peer_transport(machine, "/peer/repos", {})
    except Exception as exc:  # noqa: BLE001 — PeerError, an old peer's 404
        return json_error(502, f"{machine}: {exc}")
    return json_response({"machine": machine, "repos": payload.get("repos", [])})


#: How long one peer gets to answer /peer/repos before the Sync panel
#: reports it unreadable and plans without it.
PEER_REPOS_TIMEOUT = 15.0


async def _peer_repos_all(
    request: web.Request,
) -> Tuple[Dict[str, list], List[str], List[str]]:
    """Every relay peer's registered repositories, one line per peer that
    could not be read, and the names of those peers. Peers are advisory: no
    relay, or a peer whose daemon predates reposync, narrows what the panel
    shows and nothing else."""
    mm = _mesh_mgr(request)
    if mm.peer_lister is None or mm.peer_transport is None:
        return {}, ["relay uplink is not running -- peers not consulted"], []
    try:
        names = await mm.peer_lister()
    except Exception as exc:  # noqa: BLE001 — PeerError
        return {}, [f"cannot list relay peers ({exc})"], []
    me = (request.app["relay_state"]() or {}).get("name")
    found: Dict[str, list] = {}
    problems: List[str] = []
    unreadable: List[str] = []

    async def one(machine: str) -> None:
        try:
            payload = await asyncio.wait_for(
                mm.peer_transport(machine, "/peer/repos", {}), PEER_REPOS_TIMEOUT
            )
        except Exception as exc:  # noqa: BLE001 — PeerError, timeout, an old peer's 404
            problems.append(f"{machine}: cannot read its repositories ({exc or type(exc).__name__})")
            unreadable.append(machine)
            return
        found[machine] = list(payload.get("repos") or [])

    await asyncio.gather(*(one(m) for m in sorted(names) if m != me))
    return found, sorted(problems), sorted(unreadable)


def _ws_path(request: web.Request) -> Tuple[Optional[str], Optional[web.Response]]:
    name = request.match_info["name"]
    ws = workspaces.find(name)
    if ws is None or ws.name != name:
        return None, json_error(404, f"no workspace named {name!r}")
    return ws.path, None


def _machine_name(request: web.Request) -> str:
    """This machine as the shared remote's branch namespace knows it: the
    relay name when there is one, as the CLI uses (reposync_flow.relay_identity)."""
    return str((request.app["relay_state"]() or {}).get("name") or socket.gethostname())


def _ws_usage_doc(app: web.Application) -> dict:
    tasks = app["ws_usage_tasks"]
    cached = workspace_usage.load()
    out = {}
    for w in workspaces.list_all():
        row = dict(cached.get(w.name) or {})
        if w.name in tasks:
            row["running"] = True
        if row:
            out[w.name] = row
    return {"workspaces": out}


async def h_workspace_usage(request: web.Request) -> web.Response:
    """The Workspaces page's size badges (claunch-2oait): each workspace's
    last measurement with the time it was taken, and ``running`` while one
    is being taken. Reads the cache only; nothing is walked here."""
    return json_response(await asyncio.to_thread(_ws_usage_doc, request.app))


async def h_workspace_usage_measure(request: web.Request) -> web.Response:
    """Measure one workspace's repository and worktrees in the background
    (workspace_usage.measure) and keep the answer. Answers at once (202);
    a measurement already running for it is not started twice."""
    path, err = _ws_path(request)
    if err is not None:
        return err
    name = request.match_info["name"]
    tasks = request.app["ws_usage_tasks"]
    if name not in tasks:
        tasks[name] = asyncio.ensure_future(_ws_usage_run(tasks, name, path))
    return json_response({"name": name, "running": True}, status=202)


async def _ws_usage_run(tasks: dict, name: str, path: str) -> None:
    def now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    try:
        doc = await asyncio.to_thread(workspace_usage.measure, path)
        await asyncio.to_thread(workspace_usage.save, name, {**doc, "at": now()})
    except Exception as exc:  # the row says it failed; the last number stays
        log.warning("disk usage of workspace %s failed: %s", name, exc)
        prev = (await asyncio.to_thread(workspace_usage.load)).get(name) or {}
        try:
            await asyncio.to_thread(workspace_usage.save, name,
                                    {**prev, "error": str(exc), "failed_at": now()})
        except OSError:
            pass
    finally:
        tasks.pop(name, None)


async def h_reposync_ws_summary(request: web.Request) -> web.Response:
    """The Workspaces page's row badges: branch, ahead/behind and changed
    files for every registered workspace that is there, read from local git
    only (claunch-gax44). One ``git status`` per workspace, run side by side
    off the loop; a workspace that is missing is left out, one git cannot
    read carries ``error``."""
    present = [w for w in workspaces.list_all() if w.exists()]
    docs = await asyncio.gather(*(
        asyncio.to_thread(reposync_flow.git_summary, w.path) for w in present
    ))
    return json_response({"workspaces": {w.name: d for w, d in zip(present, docs)}})


async def h_reposync_ws_status(request: web.Request) -> web.Response:
    """The Sync panel's view of one workspace: remotes, the peers sharing an
    address with it, and the plan a sync of its default branch would carry
    out (``?fetch=0`` plans against the remote-tracking refs as they are)."""
    path, err = _ws_path(request)
    if err is not None:
        return err
    name = request.match_info["name"]
    do_fetch = request.query.get("fetch", "1") not in ("0", "false", "no")
    # The remotes the Sync panel has checked (claunch-y3tuk). Without them one
    # remote is chosen as before, so the CLI and the MCP tool are unaffected.
    selected = [r for r in (request.query.get("remotes") or "").replace(" ", "").split(",") if r]
    basis = request.query.get("basis") or None
    if request.query.get("peers", "1") in ("0", "false", "no"):
        peers, problems, unreadable = {}, [], []
    else:
        peers, problems, unreadable = await _peer_repos_all(request)
    doc = await asyncio.to_thread(
        reposync_flow.workspace_status, path, name, peers, problems,
        do_fetch=do_fetch, remote=request.query.get("remote") or None,
        branch=request.query.get("branch") or None, machine=_machine_name(request),
        remotes=selected or None, basis=basis,
    )
    if doc.get("repo"):
        doc["remote_comparisons"] = await asyncio.to_thread(
            reposync_flow.remote_comparisons, doc["repo"],
            branch=request.query.get("branch") or (doc.get("plan") or {}).get("branch"),
            # a checked set was already fetched by its plans; do not fetch twice
            do_fetch=do_fetch and not selected,
            already_fetched=(doc.get("plan") or {}).get("remote") if do_fetch else None,
            only=selected or None,
        )
    doc["machine"] = _machine_name(request)
    # the peers table shows these as unreadable rows (claunch-gjjdp)
    doc["unreadable"] = unreadable
    agent = reposync_agent.active(request.app["manager"], doc["repo"]) if doc.get("repo") else None
    doc["agent"] = reposync_agent.summary(agent) if agent else None
    # The picker labels each candidate with its meshes and its role in each,
    # so a parent is chosen by what it is on the team (claunch-7ez8s).
    parents = await asyncio.to_thread(_ws_parent_candidates, request.app, doc.get("repo") or path)
    doc["agent_parents"] = parents["parents"]
    doc["agent_parents_mode"] = parents["mode"]
    return json_response(doc)


def _ws_authorize(request: web.Request, card: dict, rid: str) -> Optional[web.Response]:
    """Whether a push the Sync panel asked for may run now. ``None`` means
    go; anything else is the answer to send instead.

    The panel's button is NOT the approval (claunch-tqm2e, s469's decline of
    d641c8fe): any holder of the daemon token -- a session included -- can
    POST here, so a push waits behind the same gate a session's CLI push
    does (:mod:`daemon.reposync_gate`, ``daemon.reposync_push``). The first
    call files the card and answers 202 with the request id; a later call
    naming that id runs only once a person approved it on the card AND the
    plan still has the tips the card showed (:func:`reposync_flow.approval_matches`).
    Rejected and expired requests refuse; nothing is pushed on any of them."""
    if reposync_flow.approval_mode() == reposync_flow.AUTO:
        return None
    gate = request.app["reposync_gate"]
    if not rid:
        record = gate.submit(session="", plan=card)
        return json_response({
            "status": "waiting_approval", "request": record["id"],
            "deadline": record["deadline"], "plan": card,
        }, status=202)
    record = gate.get(rid)
    if record is None:
        return json_error(404, f"no reposync request {rid!r}")
    if record.get("status") == reposync_gate.PENDING:
        return json_response({
            "status": "waiting_approval", "request": rid,
            "deadline": record.get("deadline"), "plan": card,
        }, status=202)
    if record.get("status") != reposync_gate.APPROVED:
        return json_response({
            "error": f"reposync request {rid} was {record.get('status')}; nothing was pushed",
            "status": record.get("status"), "request": rid, "plan": card,
        }, status=409)
    if not reposync_flow.approval_matches(record, card):
        return json_response({
            "error": "the branch or the remote moved after the approval; "
                     "nothing was pushed -- ask again",
            "status": "stale_approval", "request": rid, "plan": card,
        }, status=409)
    return None


def _ws_plan(path: str, name: str, body: dict, *, do_fetch: bool = True):
    repo = reposync.toplevel(path)
    remote = str(body.get("remote") or "")
    if not remote:
        raise reposync.SyncError("no remote named -- read the status first")
    p = reposync.plan(repo, remote, str(body.get("branch") or "") or None, do_fetch=do_fetch)
    key = reposync.url_key(reposync.remotes(repo).get(remote, ""))
    return p, reposync_flow.plan_card(p, workspace=name, key=key)


def _ws_multi_sync_card(path: str, name: str, body: dict):
    """The card for a sync delegated with several remotes checked
    (claunch-y3tuk). The top-level fields are the basis plan, so the existing
    assignment builder keeps working; ``remotes`` carries every selected
    remote in execution order with its own tips, and ``basis`` names the one
    the fast-forward/rebase lands on."""
    repo = reposync.toplevel(path)
    remotes = [str(r) for r in (body.get("remotes") or []) if str(r)]
    if not remotes:
        raise reposync.SyncError("no remotes given")
    out, _made = reposync_flow.selected_plans(
        repo, remotes, do_fetch=False, branch=str(body.get("branch") or "") or None,
        basis=str(body.get("basis") or "") or None, workspace=name)
    if out.get("error"):
        raise reposync.SyncError(out["error"])
    if out.get("incompatible"):
        pairs = ", ".join(f"{a} / {b}" for a, b in out["incompatible"])
        raise reposync.SyncError(
            "these remotes cannot share one local branch (their tips are not on "
            f"one line): {pairs}")
    if out.get("basis_error"):
        raise reposync.SyncError(out["basis_error"])
    rows = [r for r in out["plans"] if r.get("plan")]
    if not rows:
        raise reposync.SyncError("no plan for the selected remotes")
    basis = out.get("basis") or rows[0]["remote"]
    first = next((r["plan"] for r in rows if r["remote"] == basis), rows[0]["plan"])
    ordered = [out["sync_order"].index(r["remote"]) if r["remote"] in out["sync_order"] else 99
               for r in rows]
    rows = [r for _i, r in sorted(zip(ordered, rows), key=lambda pair: pair[0])]
    card = {
        "repo": repo, "workspace": name, "basis": basis,
        "remote": first["remote"], "remote_key": first.get("remote_key"),
        "branch": first["branch"], "action": first["action"],
        "local": first["local"], "upstream": first["upstream"],
        "ahead": first.get("ahead"), "behind": first.get("behind"),
        "source": first.get("source"),
        "summary": f"sync {first['branch']} through {basis}, then push to "
                   + ", ".join(r["remote"] for r in rows if r["remote"] != basis),
        "remotes": [
            {**{k: r["plan"].get(k) for k in
                ("remote", "remote_key", "branch", "action", "local",
                 "upstream", "ahead", "behind", "summary")},
             "basis": r["remote"] == basis}
            for r in rows
        ],
    }
    return card


def _ws_multi_publish_card(path: str, name: str, body: dict, machine: str) -> dict:
    """The approval card for publishing one work branch to several remotes
    (claunch-y3tuk). Every remote gets its own row and the same local tip."""
    repo = reposync.toplevel(path)
    remotes = [str(r) for r in (body.get("remotes") or []) if str(r)]
    if not remotes:
        raise reposync.SyncError("no remotes given")
    branch = str(body.get("branch") or "")
    if not branch:
        raise reposync.SyncError("branch is required")
    names = reposync.remotes(repo)
    unknown = [r for r in remotes if r not in names]
    if unknown:
        raise reposync.SyncError(f"no remote named {', '.join(unknown)}")
    sha = reposync.git(repo, "rev-parse", "--verify", "-q",
                       f"refs/heads/{branch}", check=False)
    if not sha:
        raise reposync.SyncError(f"no local branch {branch!r}")
    target = reposync.shared_ref(machine, branch)
    force = bool(body.get("force_with_lease"))
    action = "publish-force" if force else "publish"
    rows = [{
        "remote": remote, "remote_key": reposync.url_key(names.get(remote, "")),
        "branch": target, "action": action, "local": sha, "upstream": "",
        "source": branch,
        "summary": f"push {branch} {sha[:8]} to {remote}/{target}"
                   + (" (force-with-lease)" if force else ""),
    } for remote in remotes]
    basis = str(body.get("basis") or "") or remotes[0]
    return {
        "repo": repo, "workspace": name, "basis": basis,
        "remote": rows[0]["remote"], "remote_key": rows[0]["remote_key"],
        "branch": target, "action": action, "local": sha, "upstream": "",
        "source": branch,
        "summary": f"push {branch} {sha[:8]} to {target} on "
                   + ", ".join(r["remote"] for r in rows),
        "remotes": rows,
    }


def _ws_plans_moved(card: dict, body: dict) -> bool:
    """Whether a remote moved since the panel showed its tips. The panel
    sends the ``plans`` it drew; an absent list is a first request.

    Only the remotes the body names are compared (claunch-y3tuk): a remote
    the panel left out is not evidence that it moved -- an up-to-date remote
    carries no pending row -- while a named remote the card no longer has
    was checked after the panel read the plans and is stale."""
    shown = {str(p.get("remote")): (p.get("local"), p.get("upstream"))
             for p in (body.get("plans") or []) if isinstance(p, dict)}
    if not shown:
        return False
    now = {str(r.get("remote")): (r.get("local"), r.get("upstream"))
           for r in card.get("remotes") or []}
    if set(shown) - set(now):
        return True
    return any(tips != now[remote] for remote, tips in shown.items())


def _ws_plan_rows(card: dict) -> list:
    """A multi card's remotes in the shape the status answer uses for
    ``plans`` (``{remote, key, plan}``), so a 409's fresh plans can be drawn
    by the same code that draws the panel (claunch-y3tuk).

    Each ``plan`` carries the card's ``repo``, as every status plan does
    (``reposync_flow.plan_card``): the panel draws a tip as a commit link only
    when the plan says which checkout it is in, so rows built without it drew
    bare hashes in the recovery screen (claunch-y3tuk.1)."""
    rows = []
    for r in card.get("remotes") or []:
        plan = {k: v for k, v in r.items() if k != "basis"}
        if card.get("repo"):
            plan["repo"] = card["repo"]
        rows.append({"remote": r.get("remote"), "key": r.get("remote_key"),
                     "plan": plan})
    return rows


def _ws_execute(p: "reposync.Plan", card: dict, remember: str = "") -> dict:
    # the daemon has no session scratch of its own; its rebase worktrees live
    # under the daemon directory, never in the workspace
    result = reposync.execute(p, scratch=str(paths.daemon_dir() / "reposync-scratch"))
    reposync.git(p.repo, "config", reposync.REMOTE_CONFIG, remember or p.remote, check=False)
    board = []
    if result.rewritten:
        board = reposync_flow.annotate_board(p.repo, result.rewritten, remote=p.remote, branch=p.branch)
    return {"ok": True, "plan": card, **result.to_dict(), "board": board}


async def h_reposync_ws_agent_preview(request: web.Request) -> web.Response:
    """Read-only assignment preview; use the same task builder as child spawn."""
    path, err = _ws_path(request)
    if err is not None:
        return err
    body = await _json_body(request)
    name = request.match_info["name"]
    remotes = [str(r) for r in (body.get("remotes") or []) if str(r)]
    try:
        if body.get("kind") == "sync":
            if remotes:
                card = await asyncio.to_thread(_ws_multi_sync_card, path, name, body)
                if _ws_plans_moved(card, body):
                    return json_response(
                        {"error": "The plans changed; refresh Sync before previewing.",
                         "stale": True, "plans": _ws_plan_rows(card)}, status=409)
            else:
                p, card = await asyncio.to_thread(_ws_plan, path, name, body, do_fetch=False)
                if p.local != body.get("local") or p.upstream != body.get("upstream"):
                    return json_response({"error": "The plan changed; refresh Sync before previewing.",
                                          "stale": True, "plan": card}, status=409)
        elif body.get("kind") == "push":
            card = await asyncio.to_thread(
                _ws_multi_publish_card if remotes else _ws_publish_card,
                path, name, body, _machine_name(request))
        else:
            return json_error(400, "kind must be sync or push")
    except reposync.SyncError as exc:
        return json_error(409, str(exc))
    mode = body.get("agent_mode", "agent")
    if mode not in reposync_agent.WORKFLOWS:
        return json_error(400, "agent_mode must be agent or on_failure")
    return json_response({"prompt": reposync_agent.task(card, mode=mode), "plan": card,
                          "workflow": reposync_agent.WORKFLOWS[mode]})


async def _ws_sync_serialized(request: web.Request, handler) -> web.Response:
    path, err = _ws_path(request)
    if err is not None:
        return err
    key = os.path.normcase(os.path.realpath(path))
    lock = request.app["ws_sync_locks"].setdefault(key, asyncio.Lock())
    async with lock:
        return await handler(request)


async def _ws_agent_options(request: web.Request, body: dict, path: str) -> str:
    mode = body.get("agent_mode", "commands")
    if mode not in ("commands", "agent", "on_failure"):
        raise ValueError("agent_mode must be commands, agent or on_failure")
    if mode != "commands":
        parent = body.get("agent_parent")
        if not isinstance(parent, str) or not parent:
            raise ValueError("select a parent session for the sync agent")
        session = request.app["manager"].get(parent)
        if not _ws_parent_usable(session):
            raise ValueError("the sync agent needs a live agent parent session")
        allowed = await asyncio.to_thread(_ws_parent_candidates, request.app, path)
        if parent not in {p["name"] for p in allowed["parents"]}:
            raise ValueError(
                "the sync agent's parent must be this repository's mesh leader"
                if allowed["mode"] == "leader" else
                "with no mesh leader for this repository, the parent must be a session in no mesh")
    return mode


def _ws_parent_candidates(app, repo: str) -> dict:
    """Who may parent a sync agent for ``repo`` (claunch-z6da6, user decision
    qa-f8fbee5b): the mesh leaders whose checkout is this repository, live or
    held -- the session whose merges the sync pauses. With no such leader,
    only sessions in no mesh, marked ``merge_pause: False``: nobody's merges
    are held back then. A mesh member that is not a leader never qualifies.
    ``mode`` is ``leader`` or ``no-leader``."""
    from ..cflow import landing as cflow_landing

    mesh_mgr = app["mesh"]
    usable = [s for s in app["manager"].list() if _ws_parent_usable(s)]
    memberships = {s.sdef.name: mesh_mgr.meshes_for_session(s.sdef.name) for s in usable}
    target = cflow_landing.common_dir(repo) if repo else None

    def row(s, pause: bool) -> dict:
        return {"name": s.sdef.name, "profile": s.sdef.profile,
                "held": bool(s.exited and getattr(s, "held_at", None)),
                "merge_pause": pause,
                "meshes": [{"mesh": m["mesh"], "role": m["role"]} for m in memberships[s.sdef.name]]}

    leaders = [s for s in usable
               if any("leader" in (m.get("roles") or [m.get("role")]) for m in memberships[s.sdef.name])
               and target and cflow_landing.common_dir(s.sdef.cwd or "") == target]
    if leaders:
        return {"mode": "leader", "parents": [row(s, True) for s in leaders]}
    return {"mode": "no-leader",
            "parents": [row(s, False) for s in usable if not memberships[s.sdef.name]]}


def _ws_parent_usable(session) -> bool:
    """Whether ``session`` may parent a sync agent: an agent session that is
    live or held. A held one is woken before the child is staged
    (:func:`_ws_start_agent`, claunch-8tvq7)."""
    if session.sdef.harness == "shell":
        return False
    return not session.exited or bool(getattr(session, "held_at", None))


def _ws_active_agent(request: web.Request, card: dict, mode: str):
    agent = reposync_agent.active(request.app["manager"], card["repo"])
    if not agent:
        return None
    doc = {"status": "delegated", "agent": reposync_agent.summary(agent), "plan": card}
    if mode == "agent":
        return json_response(doc, status=202)
    return json_response({**doc, "error": "a sync agent is already assigned; open its session"},
                         status=409)


async def _ws_start_agent(request: web.Request, card: dict, body: dict, *, error: str = ""):
    """Use normal spawn policy, board onboarding and launch; never approve a push."""
    manager = request.app["manager"]
    parent = body["agent_parent"]
    assignment = reposync_agent.assignment(card, mode=body["agent_mode"], error=error)
    assignment["workspace"] = request.match_info["name"]
    warnings = []
    child = None
    try:
        # A held parent comes back first: staging refuses an exited parent,
        # and the child reports to it over the mesh.
        await manager.wake_async(parent, by="workspace-sync")
        child = await manager.stage_child_async(
            parent, assignment, warnings=warnings,
            created_by=actors.with_reason(actors.from_request(request), "workspace-sync"),
        )
        arranged = await _onboard_and_launch(request, child, assignment, parent=parent)
    except (spawn_mod.SpawnDenied, ManagerError, HarnessError, worktree_mod.WorktreeError,
            onboard.OnboardError, ValueError, TypeError, OSError) as exc:
        if child is not None:
            manager.discard(child.sdef.name)  # only drops an unstarted record
        return json_response({
            "error": (f"{error}\n" if error else "") + f"Could not start sync agent: {exc}",
            "operation_error": error, "agent_error": str(exc),
        }, status=409)
    return json_response({
        "status": "delegated", "agent": reposync_agent.summary(child), "plan": card,
        "operation_error": error, "warnings": warnings, "onboarding": arranged,
    }, status=202)


async def h_reposync_ws_sync(request: web.Request) -> web.Response:
    return await _ws_sync_serialized(request, _h_reposync_ws_sync)


async def _h_reposync_ws_sync(request: web.Request) -> web.Response:
    """Carry out the plan the Sync panel showed. The body names the plan's
    two tips; if either moved, nothing runs (409) and the fresh plan comes
    back. A plan that pushes goes through the approval gate first
    (:func:`_ws_authorize`); a fast-forward only moves the local branch and
    runs at once."""
    path, err = _ws_path(request)
    if err is not None:
        return err
    body = await _json_body(request)
    try:
        mode = await _ws_agent_options(request, body, path)
    except (ValueError, ManagerError) as exc:
        return json_error(400, str(exc))
    remotes = [str(r) for r in (body.get("remotes") or []) if str(r)]
    if remotes:
        # A checked set runs one remote per request in commands mode: each
        # push keeps its own approval card and its own tips (claunch-y3tuk).
        if mode != "agent":
            return json_error(
                400, "commands mode runs one remote per request -- send one "
                     "request per remote, basis first")
        try:
            card = await asyncio.to_thread(
                _ws_multi_sync_card, path, request.match_info["name"], body)
        except reposync.SyncError as exc:
            return json_error(409, str(exc))
        active = _ws_active_agent(request, card, mode)
        if active is not None:
            return active
        if _ws_plans_moved(card, body):
            return json_response({"error": "a remote moved since its plan was shown",
                                  "stale": True, "plans": _ws_plan_rows(card)}, status=409)
        return await _ws_start_agent(request, card, body)
    try:
        p, card = await asyncio.to_thread(_ws_plan, path, request.match_info["name"], body)
    except reposync.SyncError as exc:
        return json_error(409, str(exc))
    active = _ws_active_agent(request, card, mode)
    if active is not None:
        return active
    if p.local != body.get("local") or p.upstream != body.get("upstream"):
        return json_response({"error": "the branch or the remote moved since the plan was shown",
                              "stale": True, "plan": card}, status=409)
    if p.action == reposync.UP_TO_DATE:
        return json_response({"ok": True, "plan": card, "new": p.local, "pushed": False})
    if mode == "agent":
        return await _ws_start_agent(request, card, body)
    approval = {"mode": "none"}
    if p.pushes:
        answer = _ws_authorize(request, card, str(body.get("request") or ""))
        if answer is not None:
            return answer
        approval = _ws_approval(request, str(body.get("request") or ""))

    # the basis is what the next CLI/MCP call should find, not the last mirror
    remember = str(body.get("basis") or "")

    def run() -> dict:
        # history_entry runs git (repo_identity), so it stays off the event loop
        entry = reposync_flow.history_entry(
            p.repo, kind="master", workspace=request.match_info["name"], remote=p.remote,
            branch=p.branch, by="web", approval=approval)
        return reposync_flow.recorded(entry, lambda: _ws_execute(p, card, remember),
                                      reposync_flow.master_done(p))

    try:
        return json_response(await asyncio.to_thread(run))
    except reposync.SyncError as exc:
        if mode == "on_failure":
            return await _ws_start_agent(request, card, body, error=str(exc))
        return json_error(409, str(exc))


def _ws_approval(request: web.Request, rid: str) -> dict:
    """How a push :func:`_ws_authorize` let through was approved, for the
    history (claunch-iaihd): ``auto``, or the card a person answered."""
    if reposync_flow.approval_mode() == reposync_flow.AUTO:
        return {"mode": reposync_flow.AUTO}
    return reposync_flow.card_approval(request.app["reposync_gate"].get(rid) or {"id": rid})


def _ws_publish_card(path: str, name: str, body: dict, machine: str) -> dict:
    """The approval card for publishing a work branch. A force-with-lease is
    a different action than a plain push, so an approval of one does not
    cover the other (the action is one of the fields an approval binds)."""
    repo = reposync.toplevel(path)
    branch = str(body.get("branch") or "")
    remote = reposync.choose_remote(repo, str(body.get("remote") or "") or None)
    sha = reposync.git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False)
    if not sha:
        raise reposync.SyncError(f"no local branch {branch!r}")
    target = reposync.shared_ref(machine, branch)
    force = bool(body.get("force_with_lease"))
    return {
        "repo": repo, "workspace": name, "remote": remote,
        "remote_key": reposync.url_key(reposync.remotes(repo).get(remote, "")),
        "branch": target, "action": "publish-force" if force else "publish",
        "local": sha, "upstream": "", "source": branch,
        "summary": f"push {branch} {sha[:8]} to {remote}/{target}"
                   + (" (force-with-lease)" if force else ""),
    }


async def h_reposync_ws_branch_push(request: web.Request) -> web.Response:
    return await _ws_sync_serialized(request, _h_reposync_ws_branch_push)


async def _h_reposync_ws_branch_push(request: web.Request) -> web.Response:
    """Publish a local work branch as ``<this machine>/<branch>``, behind the
    approval gate like every push (:func:`_ws_authorize`)."""
    path, err = _ws_path(request)
    if err is not None:
        return err
    body = await _json_body(request)
    try:
        mode = await _ws_agent_options(request, body, path)
    except (ValueError, ManagerError) as exc:
        return json_error(400, str(exc))
    if not str(body.get("branch") or ""):
        return json_error(400, "branch is required")
    machine = _machine_name(request)
    remotes = [str(r) for r in (body.get("remotes") or []) if str(r)]
    if remotes and mode != "agent":
        return json_error(
            400, "commands mode publishes to one remote per request -- send "
                 "one request per remote")
    try:
        card = await asyncio.to_thread(
            _ws_multi_publish_card if remotes else _ws_publish_card,
            path, request.match_info["name"], body, machine)
    except reposync.SyncError as exc:
        return json_error(409, str(exc))
    active = _ws_active_agent(request, card, mode)
    if active is not None:
        return active
    if mode == "agent":
        return await _ws_start_agent(request, card, body)
    answer = _ws_authorize(request, card, str(body.get("request") or ""))
    if answer is not None:
        return answer

    def push() -> dict:
        # the sha the approval named is what goes out, never a later tip
        current = reposync.git(card["repo"], "rev-parse", "--verify", "-q",
                               f"refs/heads/{card['source']}", check=False)
        if current != card["local"]:
            raise reposync.SyncError(f"{card['source']} moved after the approval; nothing was pushed")
        ref = reposync.publish_branch(card["repo"], card["remote"], card["source"], machine,
                                      force_with_lease=card["action"] == "publish-force")
        return {"ok": True, "remote": card["remote"], "ref": ref, "sha": card["local"]}

    approval = _ws_approval(request, str(body.get("request") or ""))

    def run() -> dict:
        # history_entry runs git (repo_identity), so it stays off the event loop
        entry = reposync_flow.history_entry(
            card["repo"], kind="publish", workspace=request.match_info["name"],
            remote=card["remote"], branch=card["source"], by="web", approval=approval,
            ref=card["branch"], force=card["action"] == "publish-force")
        return reposync_flow.recorded(entry, push,
                                      lambda out: {"after": out["sha"], "pushed": True})

    try:
        return json_response(await asyncio.to_thread(run))
    except reposync.SyncError as exc:
        if mode == "on_failure":
            return await _ws_start_agent(request, card, body, error=str(exc))
        return json_error(409, str(exc))


async def h_reposync_ws_branch_pull(request: web.Request) -> web.Response:
    """Fetch another machine's ``<machine>/<branch>`` into the local branch
    of the same name, fast-forward only."""
    path, err = _ws_path(request)
    if err is not None:
        return err
    body = await _json_body(request)
    machine, branch = str(body.get("machine") or ""), str(body.get("branch") or "")
    if not machine or not branch:
        return json_error(400, "machine and branch are required")

    def run() -> dict:
        repo = reposync.toplevel(path)
        remote = reposync.choose_remote(repo, str(body.get("remote") or "") or None)
        entry = reposync_flow.history_entry(
            repo, kind="pull", workspace=request.match_info["name"], remote=remote,
            branch=branch, by="web", approval={"mode": "none"},
            ref=reposync.shared_ref(machine, branch))
        local, sha = reposync_flow.recorded(
            entry, lambda: reposync.receive_branch(repo, remote, machine, branch),
            lambda got: {"after": got[1], "pushed": False})
        return {"ok": True, "remote": remote, "branch": local, "sha": sha}

    try:
        return json_response(await asyncio.to_thread(run))
    except reposync.SyncError as exc:
        return json_error(409, str(exc))


async def h_reposync_request_submit(request: web.Request) -> web.Response:
    """A session's sync plan, waiting for a person. The CLI decided that the
    caller is a managed session and that the setting asks for approval; the
    daemon only holds the question."""
    body = await _json_body(request)
    try:
        record = request.app["reposync_gate"].submit(
            session=str(body.get("session") or ""), plan=body.get("plan") or {},
        )
    except ValueError as exc:
        return json_error(400, str(exc))
    return json_response({"ok": True, "request": record})


async def h_reposync_requests_list(request: web.Request) -> web.Response:
    return json_response({"requests": request.app["reposync_gate"].list()})


async def h_reposync_request_get(request: web.Request) -> web.Response:
    record = request.app["reposync_gate"].get(request.match_info["rid"])
    if record is None:
        return json_error(404, "no reposync request with that id")
    return json_response({"request": record})


async def h_reposync_request_approve(request: web.Request) -> web.Response:
    record = request.app["reposync_gate"].approve(request.match_info["rid"], decided_by="web")
    if record is None:
        return json_error(409, "no pending reposync request with that id")
    return json_response({"ok": True, "request": record})


async def h_reposync_request_reject(request: web.Request) -> web.Response:
    record = request.app["reposync_gate"].reject(request.match_info["rid"], decided_by="web")
    if record is None:
        return json_error(409, "no pending reposync request with that id")
    return json_response({"ok": True, "request": record})


def _reposync_pause(app, repo: str) -> dict:
    from ..cflow import landing as cflow_landing
    return reposync_pause.for_repo(
        app["manager"], repo, cards=app["reposync_gate"].list(),
        common_dir=cflow_landing.common_dir, load_state=cflow2_web.live_run,
    )


async def h_reposync_pause(request: web.Request) -> web.Response:
    """Whether a Workspaces sync agent holds the merge pause on ``?repo=``'s
    repository (:mod:`daemon.reposync_pause`). ``claunch delayed-sweep admit``
    reads this and refuses every candidate but the sync's own issue."""
    repo = request.query.get("repo") or ""
    if not repo or not os.path.isabs(repo):
        return json_error(400, "repo must be an absolute path")
    return json_response(await asyncio.to_thread(_reposync_pause, request.app, repo))


def _deliver_to_session(manager: SessionManager, name: str, message: str) -> bool:
    """Type ``message`` into a live session -- waking it first when it is
    held, the way a cflow nudge does. False when it is gone or exited."""
    try:
        session = manager.get(name)
    except Exception:  # noqa: BLE001 -- the record is gone
        return False
    if session.exited:
        return False
    if cflow_clock.is_held(session):
        return _cflow_nudge_held(manager, name, message)
    return bool(session.queue_delivery(message))


def _resume_gate_error(exc: Exception) -> web.Response:
    return json_error(getattr(exc, "status", 400), str(exc))


async def h_resume_request_submit(request: web.Request) -> web.Response:
    """An agent asks for an exited session back (claunch-yjhgx). Nothing is
    relaunched here: the request waits, without a deadline, for a person's
    answer on the web UI's notification card."""
    body = await _json_body(request)
    try:
        record = request.app["resume_gate"].submit(
            session=str(body.get("session") or ""),
            target=str(body.get("target") or ""),
            reason=str(body.get("reason") or ""),
        )
    except resume_gate.GateRefused as exc:
        return _resume_gate_error(exc)
    return json_response({"ok": True, "request": record})


async def h_resume_requests_list(request: web.Request) -> web.Response:
    return json_response({"requests": request.app["resume_gate"].list()})


async def h_resume_request_get(request: web.Request) -> web.Response:
    record = request.app["resume_gate"].get(request.match_info["rid"])
    if record is None:
        return json_error(404, "no resume request with that id")
    return json_response({"request": record})


async def h_resume_request_approve(request: web.Request) -> web.Response:
    record = await request.app["resume_gate"].approve(
        request.match_info["rid"], decided_by="web"
    )
    if record is None:
        return json_error(409, "no pending resume request with that id")
    return json_response({"ok": record["status"] == resume_gate.APPROVED, "request": record})


async def h_resume_request_reject(request: web.Request) -> web.Response:
    record = request.app["resume_gate"].reject(request.match_info["rid"], decided_by="web")
    if record is None:
        return json_error(409, "no pending resume request with that id")
    return json_response({"ok": True, "request": record})


async def h_resume_request_withdraw(request: web.Request) -> web.Response:
    """The asking session takes its request back; only the asker may."""
    body = await _json_body(request)
    session = str(body.get("session") or "").strip()
    if not session:
        return json_error(400, "session (the withdrawing asker) is required")
    try:
        record = request.app["resume_gate"].withdraw(
            request.match_info["rid"], session=session
        )
    except resume_gate.GateRefused as exc:
        return _resume_gate_error(exc)
    if record is None:
        return json_error(409, "no pending resume request with that id")
    return json_response({"ok": True, "withdrawn": True, "request": record})


async def _kill_gate_end(app, target: str, by: dict, force: bool) -> dict:
    """End ``target`` for an approved kill request (:mod:`kill_gate`): what
    the agent's own kill call would have done, wind-down included."""
    manager: SessionManager = app["manager"]
    session = manager.get(target)
    if session.exited:
        if getattr(session, "held_at", None):
            manager.unhold(target, by=by)
            return {**session.info(), "unheld": True}
        return {**session.info(), "already_exited": True}
    if await _winding_down_app(app, session, force=force, by=by):
        return {**session.info(), "winding_down": True}
    return manager.kill(target, force=force, by=by).info()


async def _gated_kill(request: web.Request, target, by: dict, *,
                      force: bool, route: str, reason: str = "") -> Optional[web.Response]:
    """File an agent's kill of another session instead of doing it
    (claunch-5aysr). None when ``by`` is not gated (a person, a run, the
    daemon, a session ending itself): the caller ends the target as before."""
    name = target.sdef.name
    if not kill_gate.is_gated(by, name):
        return None
    if target.exited and not getattr(target, "held_at", None):
        return None
    if not force:
        # A forced kill skips the end decision as it skips the wind-down
        # (claunch-g08xz.2): the caller has already decided the session ends now.
        ended = await _end_instead_of_kill(request, target, by, reason)
        if ended is not None:
            return ended
    try:
        record = request.app["kill_gate"].submit(
            session=str(by.get("name") or ""), target=name, reason=reason,
            force=force, route=route,
        )
    except kill_gate.GateRefused as exc:
        return json_error(exc.status, str(exc))
    return json_response({**target.info(), **kill_gate.pending_reply(record)},
                         status=202)


def _nudge_alive(manager, name: str) -> bool:
    try:
        return not manager.get(name).exited
    except ManagerError:
        return False


async def h_flow_nudge_file(request: web.Request) -> web.Response:
    """``POST /api/flow-nudges`` ``{session, message, scope?, cwd?}``: raise
    ``session``'s run on the dashboard's notification channel
    (:mod:`flow_nudge`). The run is the session's own -- its directory, and
    its own slot or one of its side runs -- so a session nudges for nothing
    but the run it drives. 409 when that run waits on no person."""
    body = await _json_body(request)
    if not isinstance(body, dict):
        return json_error(400, "body must be a JSON object")
    name = str(body.get("session") or "").strip()
    manager: SessionManager = request.app["manager"]
    try:
        session = manager.get(name)
    except ManagerError:
        return json_error(404, f"no session named {name!r}")
    actor = actors.from_request(request)
    if actor.get("kind") == actors.AGENT and actor.get("name") not in (None, "", name):
        return json_error(403, f"{actor.get('name')} cannot nudge for {name}'s run")
    cwd = _session_cwd(session)
    if body.get("cwd"):
        cwd = cflow_state.resolve_cwd(str(body["cwd"]))
    if not cwd:
        return json_error(409, f"session {name!r} has no directory, so no run")
    scope = str(body.get("scope") or "").strip() or name
    if scope.split("@")[0].split("+")[0] != name:
        return json_error(403, f"scope {scope!r} is not {name}'s own run")
    try:
        if body.get("start_failure") in (True, "1", "true", 1):
            # Filed by flow_start itself when it failed and left the slot
            # runless (claunch-jlr6m): an error card, not a request the
            # agent makes, so nothing about the run's owed list applies.
            result = await asyncio.to_thread(
                request.app["flow_nudge"].start_failure, session=name, cwd=cwd,
                scope=scope, workflow=str(body.get("workflow") or ""),
                error=str(body.get("message") or ""))
        elif body.get("emergency") in (True, "1", "true", 1):
            result = await asyncio.to_thread(
                request.app["flow_nudge"].emergency, session=name, cwd=cwd, scope=scope,
                message=str(body.get("message") or ""),
                cancel=body.get("cancel") in (True, "1", "true", 1))
        else:
            result = await asyncio.to_thread(
                request.app["flow_nudge"].submit, session=name, cwd=cwd, scope=scope,
                message=str(body.get("message") or ""))
    except flow_nudge.NudgeRefused as exc:
        return json_error(exc.status, str(exc))
    return json_response(result)


async def h_flow_nudge_resolve(request: web.Request) -> web.Response:
    """``POST /api/flow-nudges/{id}/resolve``: a person's answer to a nudge --
    the card is closed as settled (claunch-8myyt). An agent cannot: the point
    of the card is that a person releases it, and an agent that could close its
    own would end the wait it raised. It withdraws an emergency nudge with
    ``cancel`` on the filing route instead."""
    if actors.from_request(request).get("kind") == actors.AGENT:
        return json_error(403, "a nudge is resolved by a person; to withdraw your own "
                               "emergency nudge call emergency_nudge with cancel")
    try:
        rec = await asyncio.to_thread(
            request.app["flow_nudge"].resolve, request.match_info["id"])
    except flow_nudge.NudgeRefused as exc:
        return json_error(exc.status, str(exc))
    return json_response({"request": rec})


async def h_flow_nudges_list(request: web.Request) -> web.Response:
    rows = await asyncio.to_thread(request.app["flow_nudge"].list)
    return json_response({"requests": rows})


async def _end_instead_of_kill(request: web.Request, target, by: dict,
                               reason: str) -> Optional[web.Response]:
    """An agent's kill of a session whose run stands on its end decision
    (claunch-g08xz.1): the person is asked to answer that decision's 'end'
    through a nudge card instead of a kill request -- the run then ends the
    session through its own ending. None (file the kill request as before)
    when the target is not standing there, the caller asked to skip it
    (``skip_end_decision``), or no card could be raised. A forced kill never
    gets here (:func:`_gated_kill`)."""
    if target.exited:
        return None
    body = await _json_body(request)
    if body.get("skip_end_decision") in (True, "1", "true", 1):
        return None
    name = target.sdef.name
    cwd = _session_cwd(target)
    if not cwd:
        return None
    try:
        decision = await asyncio.to_thread(flow_nudge.end_decision, cwd, name)
    except Exception:  # noqa: BLE001 - an unreadable run gets the kill request
        log.exception("end decision of %s could not be read", name)
        return None
    if decision is None:
        return None
    asker = str(by.get("name") or "an agent")
    message = (f"{asker} asks to end {name}: its run stands on {decision.get('label')} -- "
               f"answer '{flow_nudge.END_OPTION}' there to end it. Reason: "
               f"{reason.strip() or '(no reason given)'}")
    try:
        result = await asyncio.to_thread(
            request.app["flow_nudge"].submit, session=name, cwd=cwd, scope=name,
            message=message, by=asker)
    except flow_nudge.NudgeRefused as exc:
        log.info("end decision of %s not raised (%s); filing the kill request", name, exc)
        return None
    return json_response({**target.info(),
                          **flow_nudge.end_request_reply(name, decision, result)},
                         status=202)


async def _broadcast_gate_send(app: web.Application, record: dict) -> dict:
    """Send an approved gated message as its sender asked (claunch-gaz90)."""
    opts = record.get("options") or {}
    return await app["mesh"].send(
        record["mesh"],
        record.get("sender") or record.get("from_handle") or "",
        record.get("to"),
        record.get("body") or "",
        type=str(opts.get("type") or "say"),
        reply_to=opts.get("reply_to") or None,
        sections=opts.get("sections") if isinstance(opts.get("sections"), dict) else None,
        ref=opts.get("ref") if isinstance(opts.get("ref"), dict) else None,
        sender_is_handle=bool(opts.get("sender_is_handle")),
        broadcast_approved=True,
    )


async def h_broadcast_requests_list(request: web.Request) -> web.Response:
    return json_response({"requests": request.app["broadcast_gate"].list()})


async def h_broadcast_request_approve(request: web.Request) -> web.Response:
    try:
        record = await request.app["broadcast_gate"].approve(
            request.match_info["rid"], decided_by="web"
        )
    except broadcast_gate.GateRefused as exc:
        return json_error(exc.status, str(exc))
    if record is None:
        return json_error(409, "no pending broadcast request with that id")
    return json_response({"ok": record["status"] == broadcast_gate.APPROVED,
                          "request": record})


async def h_broadcast_request_reject(request: web.Request) -> web.Response:
    record = request.app["broadcast_gate"].reject(request.match_info["rid"], decided_by="web")
    if record is None:
        return json_error(409, "no pending broadcast request with that id")
    return json_response({"ok": True, "request": record})


async def h_kill_requests_list(request: web.Request) -> web.Response:
    return json_response({"requests": request.app["kill_gate"].list()})


async def h_kill_request_get(request: web.Request) -> web.Response:
    record = request.app["kill_gate"].get(request.match_info["rid"])
    if record is None:
        return json_error(404, "no kill request with that id")
    return json_response({"request": record})


async def h_kill_request_approve(request: web.Request) -> web.Response:
    try:
        record = await request.app["kill_gate"].approve(
            request.match_info["rid"], decided_by="web"
        )
    except kill_gate.GateRefused as exc:
        return json_error(exc.status, str(exc))
    if record is None:
        return json_error(409, "no pending kill request with that id")
    return json_response({"ok": record["status"] == kill_gate.APPROVED, "request": record})


async def h_kill_request_reject(request: web.Request) -> web.Response:
    record = request.app["kill_gate"].reject(request.match_info["rid"], decided_by="web")
    if record is None:
        return json_error(409, "no pending kill request with that id")
    return json_response({"ok": True, "request": record})


async def h_kill_request_withdraw(request: web.Request) -> web.Response:
    """The asking session takes its request back; only the asker may."""
    body = await _json_body(request)
    session = str(body.get("session") or "").strip()
    if not session:
        return json_error(400, "session (the withdrawing asker) is required")
    try:
        record = request.app["kill_gate"].withdraw(
            request.match_info["rid"], session=session
        )
    except kill_gate.GateRefused as exc:
        return json_error(exc.status, str(exc))
    if record is None:
        return json_error(409, "no pending kill request with that id")
    return json_response({"ok": True, "withdrawn": True, "request": record})


def spawn_gate_verbs() -> Tuple[str, ...]:
    """The answers ``POST /api/spawn-requests/{rid}/<verb>`` takes."""
    return ("approve", "reject", "extend", "manual", "spawn", "created", "withdraw", "retry")


class _GateRequest:
    """What :func:`_create_session` and :func:`_spawn_child` read off a
    request, for a create the spawn gate makes with no HTTP request in hand
    (an approval by the clock, or by a person's press on a different route):
    the app, and the actor -- the asking agent, which is who the session was
    created for, with ``via: spawn-gate`` and who set it up."""

    def __init__(self, app, asker: str, actor: Optional[dict] = None) -> None:
        self.app = app
        self.headers = {actors.HEADER: actors.header_value(actors.AGENT, asker)}
        self.gate_actor = actor
        self.match_info: dict = {}

    def get(self, key, default=None):
        return default


async def _spawn_gate_create(app, spec: dict, asker: str, record: dict) -> Tuple[int, dict]:
    """Create the session a settled spawn request asks for: top-level through
    the same path as the dashboard's New session form, or as the asker's
    child through the same path as an agent's spawn."""
    actor = actors.make(actors.AGENT, asker, via="spawn-gate",
                        reason=f"setup:{record.get('setup') or spawn_gate.SETUP_APPROVED}")
    request = _GateRequest(app, asker, actor)
    if record.get("created_as") == spawn_gate.CHILD:
        return await _spawn_child_reported(request, asker, dict(spec), created_by=actor)
    return await _create_session(request, dict(spec))


def _with_card_facts(manager: SessionManager, record: dict) -> dict:
    """``record`` plus ``facts``: the project, profile, model, workspace,
    role and workflow its session would run as, inherited values resolved
    against the asker (claunch-mgope, claunch-1x549.1). Read-time only --
    the stored record keeps the spec as the agent sent it."""
    resume = record.get("kind") == spawn_gate.RESUME
    spec = record.get("fallback") if resume else record.get("spec")
    child = not resume and record.get("scope") == spawn_gate.CHILD
    try:
        asker = manager.get(str(record.get("session") or "")).sdef.to_dict()
    except Exception:  # the asker is gone: show the spec alone
        asker = None
    # A child that names no workflow is given the pair its asker's run
    # declares (onboard.inherit_workflow); the card reads the same answer
    # so it does not say "none" for a session that starts with a run
    # (claunch-1pfnx).
    paired = ""
    if child and asker and not str((spec or {}).get("workflow") or "").strip():
        parent_cwd = str(asker.get("cwd") or "")
        try:
            paired = onboard.paired_child_workflow(
                parent=str(record.get("session") or ""), parent_cwd=parent_cwd,
                cwd=str((spec or {}).get("cwd") or "") or parent_cwd)
        except Exception:  # noqa: BLE001 - the card must not fail on a broken run
            paired = ""
    facts = spawn_gate.card_facts(
        spec, asker, top_level=not child,
        # a root spec is _root_spec's completion; the agent's own words are
        # its child_spec, and what they leave out was copied from the asker
        asked=record.get("child_spec") if record.get("scope") == spawn_gate.ROOT else None,
        project_home=spawn_mod.SpawnPolicy.load().allow_workspace if child else True,
        paired_workflow=paired)
    return {**record, "facts": facts}


async def h_spawn_requests_list(request: web.Request) -> web.Response:
    manager: SessionManager = request.app["manager"]
    records = request.app["spawn_gate"].list()
    # off the loop: the pair is read from run files and the v2 layers
    return json_response({"requests": await asyncio.to_thread(
        lambda: [_with_card_facts(manager, rec) for rec in records])})


async def h_spawn_request_get(request: web.Request) -> web.Response:
    record = request.app["spawn_gate"].get(request.match_info["rid"])
    if record is None:
        return json_error(404, "no spawn request with that id")
    return json_response({"request": await asyncio.to_thread(
        _with_card_facts, request.app["manager"], record)})


async def h_spawn_request_settle(request: web.Request) -> web.Response:
    """One answer to a spawn request; the verb is the path's last part."""
    gate: spawn_gate.SpawnGate = request.app["spawn_gate"]
    rid = request.match_info["rid"]
    verb = request.path.rsplit("/", 1)[-1]
    # The answer is the person's: an agent (the asker or any other) that
    # could approve, extend or reject would make the card decoration. Only
    # the asker's withdrawal comes from an agent.
    if verb != "withdraw" and actors.from_request(request).get("kind") == actors.AGENT:
        return json_error(403, "a spawn request is answered by the person, not by an agent")
    body = await _json_body(request)
    try:
        if verb == "approve":
            record = await gate.approve(rid, decided_by="web")
        elif verb == "reject":
            record = gate.reject(rid, decided_by="web")
        elif verb == "extend":
            record = gate.extend(rid, decided_by="web")
        elif verb == "retry":
            record = await gate.retry(rid, decided_by="web")
        elif verb == "manual":
            record = gate.manual(rid, decided_by="web")
        elif verb == "spawn":
            record = gate.spawn_instead(rid, decided_by="web")
        elif verb == "created":
            created_as = body.get("created_as")
            record = gate.link(rid, str(body.get("session") or ""),
                               str(created_as) if created_as else None)
        else:
            record = gate.withdraw(rid, session=str(body.get("session") or ""))
    except spawn_gate.GateRefused as exc:
        return json_error(exc.status, str(exc))
    ok = record.get("status") != spawn_gate.FAILED
    return json_response({"ok": ok, "request": record})


async def h_relay_meshes(request: web.Request) -> web.Response:
    """Meshes this daemon could attach: public ones owned by any daemon on
    any connected relay, plus offers pushed here (one hop, deduplicated)."""
    mm = _mesh_mgr(request)
    result = await mm.discover()
    result["offers"] = mm.offers_received()
    return json_response(result)


async def h_mesh_attach(request: web.Request) -> web.Response:
    body = await _json_body(request)
    result = await _mesh_mgr(request).attach(
        request.match_info["mesh"], code=str(body.get("code") or "") or None,
        project=str(body.get("project") or ""),
    )
    return json_response(result, status=202 if result.get("pending") else 201)


async def h_mesh_detach(request: web.Request) -> web.Response:
    force = request.query.get("force", "") in ("1", "true", "yes")
    result = await _mesh_mgr(request).detach(
        request.match_info["mesh"], force=force
    )
    return json_response(result)


async def h_mesh_project(request: web.Request) -> web.Response:
    body = await _json_body(request)
    result = _mesh_mgr(request).set_project(
        request.match_info["mesh"], str(body.get("project") or "")
    )
    return json_response(result)


async def h_mesh_visibility(request: web.Request) -> web.Response:
    body = await _json_body(request)
    result = await _mesh_mgr(request).set_visibility(
        request.match_info["mesh"], str(body.get("visibility") or "")
    )
    return json_response(result)


async def h_mesh_offer(request: web.Request) -> web.Response:
    body = await _json_body(request)
    result = await _mesh_mgr(request).offer_mesh(
        request.match_info["mesh"], str(body.get("machine") or "")
    )
    return json_response(result, status=201)


async def h_mesh_offer_cancel(request: web.Request) -> web.Response:
    result = await _mesh_mgr(request).cancel_offer(
        request.match_info["mesh"], request.match_info["machine"]
    )
    return json_response(result)


async def h_mesh_outgoing_cancel(request: web.Request) -> web.Response:
    result = _mesh_mgr(request).cancel_request(request.match_info["rid"])
    return json_response(result)


async def h_mesh_guest_revoke(request: web.Request) -> web.Response:
    result = await _mesh_mgr(request).revoke_guest(
        request.match_info["mesh"], request.match_info["machine"]
    )
    return json_response(result)


async def h_mesh_peers_reorder(request: web.Request) -> web.Response:
    """Rewrite the rank list — rank 0 is the mesh's authority."""
    body = await _json_body(request)
    order = body.get("order")
    if not isinstance(order, list):
        return json_error(400, "'order' must be a list of machine names")
    result = await _mesh_mgr(request).reorder_peers(
        request.match_info["mesh"],
        [str(m) for m in order],
        force=bool(body.get("force")),
    )
    return json_response(result)


async def h_mesh_link_set(request: web.Request) -> web.Response:
    """Cut or restore the direct edge between two peers."""
    body = await _json_body(request)
    if "enabled" not in body:
        return json_error(400, "'enabled' must be true or false")
    result = await _mesh_mgr(request).set_link(
        request.match_info["mesh"],
        request.match_info["a"],
        request.match_info["b"],
        enabled=bool(body.get("enabled")),
    )
    return json_response(result)


async def h_mesh_member_link_set(request: web.Request) -> web.Response:
    """Connect or disconnect two members — the mesh's own topology, one
    layer up from the peer-daemon graph ``/links`` edits.

    ``actor`` names the session asking, and is what makes this callable by an
    agent: with it, the edit is checked against the session tree (a session
    rewires only what it spawned). Without it the caller is a human at the
    CLI or dashboard, who owns the whole graph.
    """
    body = await _json_body(request)
    if "enabled" not in body:
        return json_error(400, "'enabled' must be true or false")
    result = await _mesh_mgr(request).set_member_link(
        request.match_info["mesh"],
        request.match_info["a"],
        request.match_info["b"],
        enabled=bool(body.get("enabled")),
        actor=str(body.get("actor") or ""),
        by=str(body.get("by") or ""),
    )
    return json_response(result)


async def h_mesh_wire_requests(request: web.Request) -> web.Response:
    """The standing asks for edges this mesh does not have.

    A GET rather than part of the roster: a request is not a property of a
    member, it is a decision waiting on one, and folding it into
    ``/members`` would put it in front of every reader of the topology
    instead of the one session that can answer it.
    """
    rows = _mesh_mgr(request).wire_request_rows(
        request.match_info["mesh"], state=request.query.get("state") or ""
    )
    return json_response({"requests": rows})


async def h_mesh_wire_file(request: web.Request) -> web.Response:
    """Ask for an edge on purpose: ``requester`` wants ``target``.

    The explicit form of the request a refused send files by itself. Answered
    with the pair's standing, so the asker sees at once whether it is already
    connected or was declined before.
    """
    body = await _json_body(request)
    result = _mesh_mgr(request).request_connect(
        request.match_info["mesh"],
        str(body.get("requester") or ""),
        str(body.get("target") or ""),
    )
    return json_response(result, status=201)


async def h_mesh_connect_status(request: web.Request) -> web.Response:
    """Whether the pair ``a``/``b`` may message each other, and the request
    between them: what a waiting asker polls."""
    result = _mesh_mgr(request).connect_status(
        request.match_info["mesh"],
        str(request.query.get("a") or ""),
        str(request.query.get("b") or ""),
    )
    return json_response(result)


async def h_mesh_wire_decline(request: web.Request) -> web.Response:
    """Answer a wire request with no. ``actor`` gates it like a link edit;
    ``by`` only names the decider (the CLI's calling session)."""
    body = await _json_body(request)
    result = _mesh_mgr(request).decline_wire_request(
        request.match_info["mesh"],
        str(body.get("a") or ""),
        str(body.get("b") or ""),
        actor=str(body.get("actor") or ""),
        reason=str(body.get("reason") or ""),
        by=str(body.get("by") or ""),
    )
    return json_response(result)


async def h_mesh_rewire(request: web.Request) -> web.Response:
    """Apply the mesh's ``auto_link`` rules to the members already enrolled.

    The explicit form of a join's wiring, for the case a join cannot cover:
    the rule (or the packaged default carrying it) arrived after the members
    did. Opens only, and never touches a pair somebody already decided — so
    it is safe to run twice, and a deliberate ``disconnect`` outlives it.

    ``actor`` gates it exactly as it gates a single link edit: named, the
    sweep is confined to the edges touching that session's subtree; omitted,
    the whole graph is in scope. The field is declared rather than proven —
    the shared machine token authenticates the daemon's door, not which
    session is behind it — and the one caller this change ships does not
    send one: ``claunch mesh rewire`` posts an empty body. Nothing else
    reaches this route yet because nothing else knows it — this change is
    what adds the route, so "nothing else" is not a survey of the existing
    ecosystem. So ``actor`` is not what makes the operation safe, and it is
    not doing anything yet. What makes it safe is that it opens
    only edges the mesh's rules already sanction and overrules no recorded
    decision.
    """
    body = await _json_body(request)
    opened = await _mesh_mgr(request).rewire_members(
        request.match_info["mesh"], actor=str(body.get("actor") or "")
    )
    return json_response({"opened": opened})


async def h_peer_member_link(request: web.Request) -> web.Response:
    """A peer forwards a member-graph edit up to us (the authority)."""
    body = await _json_body(request)
    if "enabled" not in body:
        return json_error(400, "'enabled' must be true or false")
    result = _mesh_mgr(request).peer_member_link_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("token") or ""),
        str(body.get("a") or ""),
        str(body.get("b") or ""),
        bool(body.get("enabled")),
    )
    return json_response(result)


def _peer_role(body: dict) -> str:
    """The role a peer's join asks for, with its DEPRECATED ``handle`` read
    only as a role hint (claunch-exo1o, :func:`mesh.legacy_handle_role`)."""
    return mesh_mod.legacy_handle_role(
        body.get("handle"), str(body.get("session") or ""), body.get("role"))


async def h_peer_join_request(request: web.Request) -> web.Response:
    body = await _json_body(request)
    result = _mesh_mgr(request).peer_join_request_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("session") or ""),
        # DEPRECATED (claunch-exo1o): a peer's requested handle is dropped --
        # the member is its session name, whatever an older guest daemon sent.
        "",
        _peer_role(body),
        str(body.get("reply_token") or ""),
        str(body.get("code") or ""),
        subroles=_subroles_in(body),
        offer=str(body.get("offer") or ""),
    )
    return json_response(result)


async def h_peer_meshes(request: web.Request) -> web.Response:
    return json_response({"meshes": _mesh_mgr(request).peer_meshes_list()})


async def h_peer_mesh_offer(request: web.Request) -> web.Response:
    body = await _json_body(request)
    result = await _mesh_mgr(request).peer_offer_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("token") or ""),
        cancel=bool(body.get("cancel")),
        project=str(body.get("project") or ""),
        members=body.get("members") or 0,
    )
    return json_response(result)


async def h_peer_mesh_offer_check(request: web.Request) -> web.Response:
    """The owner's half of an offer: the daemon it was pushed to asks back."""
    body = await _json_body(request)
    return json_response(_mesh_mgr(request).peer_offer_check(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("token") or ""),
    ))


async def h_peer_renamed(request: web.Request) -> web.Response:
    body = await _json_body(request)
    result = _mesh_mgr(request).peer_renamed_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("token") or ""),
        str(body.get("old") or ""),
    )
    return json_response(result)


async def h_relay_peer_rename(request: web.Request) -> web.Response:
    body = await _json_body(request)
    result = _mesh_mgr(request).rename_peer(
        request.match_info["machine"], str(body.get("new") or "")
    )
    return json_response(result)


async def h_peer_detach(request: web.Request) -> web.Response:
    body = await _json_body(request)
    result = _mesh_mgr(request).peer_detach_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("token") or ""),
    )
    return json_response(result)


async def h_peer_grant(request: web.Request) -> web.Response:
    body = await _json_body(request)
    grant = body.get("grant")
    result = _mesh_mgr(request).peer_grant_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("request_id") or ""),
        str(body.get("token") or ""),
        bool(body.get("denied")),
        grant if isinstance(grant, dict) else None,
    )
    return json_response(result)


async def h_peer_mesh_invite(request: web.Request) -> web.Response:
    body = await _json_body(request)
    result = await _mesh_mgr(request).peer_invite_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("session") or ""),
        "",  # DEPRECATED handle (claunch-exo1o), see h_peer_join_request
        _peer_role(body),
        str(body.get("code") or ""),
        subroles=_subroles_in(body),
    )
    return json_response(result)


async def h_peer_sessions(request: web.Request) -> web.Response:
    manager: SessionManager = request.app["manager"]
    return json_response(
        {
            "sessions": [
                {"name": s.sdef.name, "status": s.status()}
                for s in manager.list()
                if not s.exited
            ]
        }
    )


async def h_peer_unlink(request: web.Request) -> web.Response:
    body = await _json_body(request)
    result = _mesh_mgr(request).peer_unlink_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("token") or ""),
    )
    return json_response(result)


async def h_peer_join(request: web.Request) -> web.Response:
    body = await _json_body(request)
    result = _mesh_mgr(request).peer_join_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("token") or ""),
        str(body.get("session") or ""),
        "",  # DEPRECATED handle (claunch-exo1o), see h_peer_join_request
        _peer_role(body),
        str(body.get("parent") or ""),
        subroles=_subroles_in(body),
    )
    return json_response(result)


async def h_peer_leave(request: web.Request) -> web.Response:
    body = await _json_body(request)
    result = _mesh_mgr(request).peer_leave_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("token") or ""),
        str(body.get("handle") or ""),
    )
    return json_response(result)


async def h_peer_link(request: web.Request) -> web.Response:
    """A peer asks us to cut or restore an edge it terminates."""
    body = await _json_body(request)
    if "enabled" not in body:
        return json_error(400, "'enabled' must be true or false")
    result = _mesh_mgr(request).peer_link_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("token") or ""),
        str(body.get("a") or ""),
        str(body.get("b") or ""),
        bool(body.get("enabled")),
    )
    return json_response(result)


async def h_peer_roles(request: web.Request) -> web.Response:
    """A peer asks us, the authority, to change the mesh's role set."""
    body = await _json_body(request)
    result = _mesh_mgr(request).peer_roles_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("token") or ""),
        body.get("roles"),
    )
    return json_response(result)


async def h_peer_send(request: web.Request) -> web.Response:
    body = await _json_body(request)
    message = body.get("message")
    result = _mesh_mgr(request).peer_send_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("token") or ""),
        message if isinstance(message, dict) else {},
    )
    return json_response(result)


async def h_peer_sync(request: web.Request) -> web.Response:
    body = await _json_body(request)
    try:
        base = int(body.get("base") or 0)
    except (TypeError, ValueError):
        return json_error(400, "'base' must be an integer")
    messages = body.get("messages")
    members = body.get("members")
    nudges = body.get("nudges")
    peers = body.get("peers")
    links = body.get("links")
    result = _mesh_mgr(request).peer_sync_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("token") or ""),
        base,
        messages if isinstance(messages, list) else [],
        members if isinstance(members, list) else [],
        body.get("policy"),
        nudges if isinstance(nudges, list) else [],
        peers=peers if isinstance(peers, list) else None,
        epoch=body.get("epoch"),
        links=links if isinstance(links, list) else None,
        edges=body.get("edges") if isinstance(body.get("edges"), dict) else None,
        member_edges=(
            body.get("member_edges")
            if isinstance(body.get("member_edges"), dict) else None
        ),
        roles=body.get("roles") if isinstance(body.get("roles"), dict) else None,
        lineage=(
            body.get("lineage")
            if isinstance(body.get("lineage"), dict) else None
        ),
    )
    return json_response(result)


async def h_peer_deliver(request: web.Request) -> web.Response:
    """Fast path: a peer delivers a send its authority has not sequenced."""
    body = await _json_body(request)
    message = body.get("message")
    result = _mesh_mgr(request).peer_deliver_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("token") or ""),
        message if isinstance(message, dict) else {},
    )
    return json_response(result)


def _ops_actor(body: dict, request: web.Request) -> str:
    """The calling session: body ``actor``, else ``?session=``."""
    return str(body.get("actor") or request.query.get("session") or "")


async def h_mesh_ops_file(request: web.Request) -> web.Response:
    body = await _json_body(request)
    actor = _ops_actor(body, request)
    handle = str(body.get("member") or "")
    path = str(body.get("path") or "")
    if not actor:
        return json_error(400, "'actor' required (the calling session)")
    if not handle:
        return json_error(400, "'member' required (whose checkout to read)")
    if not path:
        return json_error(400, "'path' required")
    max_bytes = body.get("max_bytes")
    try:
        max_bytes = int(max_bytes) if max_bytes not in (None, "") else None
    except (TypeError, ValueError):
        return json_error(400, "'max_bytes' must be an integer")
    result = await _mesh_mgr(request).ops_file(
        request.match_info["mesh"], actor, handle, path, max_bytes=max_bytes
    )
    return json_response(result)


async def h_mesh_ops_git(request: web.Request) -> web.Response:
    body = await _json_body(request)
    actor = _ops_actor(body, request)
    handle = str(body.get("member") or "")
    op = str(body.get("op") or "")
    args = body.get("args")
    if not actor:
        return json_error(400, "'actor' required (the calling session)")
    if not handle:
        return json_error(400, "'member' required (whose checkout to query)")
    if not op:
        return json_error(400, "'op' required (status, diff, log, show, branch)")
    if args is not None and not isinstance(args, dict):
        return json_error(400, "'args' must be an object")
    result = await _mesh_mgr(request).ops_git(
        request.match_info["mesh"], actor, handle, op, args or {}
    )
    return json_response(result)


async def h_mesh_leases_list(request: web.Request) -> web.Response:
    actor = str(request.query.get("session") or "")
    if not actor:
        return json_error(400, "'session' required (the calling session)")
    result = await _mesh_mgr(request).lease(
        request.match_info["mesh"], actor, "list",
        str(request.query.get("holder") or ""),
    )
    return json_response(result)


async def h_mesh_lease(request: web.Request) -> web.Response:
    body = await _json_body(request)
    actor = _ops_actor(body, request)
    op = str(body.get("op") or "acquire")
    key = str(body.get("key") or "")
    if not actor:
        return json_error(400, "'actor' required (the calling session)")
    if op != "list" and not key:
        return json_error(400, "'key' required")
    result = await _mesh_mgr(request).lease(
        request.match_info["mesh"], actor, op, key,
        ttl=body.get("ttl"), note=str(body.get("note") or ""),
    )
    return json_response(result)


async def h_peer_beads_probe(request: web.Request) -> web.Response:
    """Which boards this host will hand out, READ-ONLY (claunch-6hhbz.2).

    The bare form of ``/peer/beads`` — no board in the path. Answers
    ``{relay: "beads", boards: [{board, ready, reason}]}`` for every board the
    ``allow_boards`` gate names, with a real ``ready`` round trip behind each
    ``ready`` flag. Nothing is written and nothing that is not already gated
    in is revealed.

    A separate handler from :func:`h_peer_beads` rather than a branch inside
    it: the existing route is the actual CALL path and its behaviour is not
    changed by this one (the issue's step 3 says exactly that).
    """
    body = await _json_body(request)
    result = await _mesh_mgr(request).peer_beads_probe(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("token") or ""),
    )
    return json_response(result)


async def h_peer_beads(request: web.Request) -> web.Response:
    """One board operation for a linked peer (claunch-mfovj).

    ``{board}`` is a board NAME from this daemon's ``beads.boards`` settings,
    never a path: the scope of a remote board call is the board, and a name
    that is not configured is a 400. ``op`` and ``payload`` name one
    operation the relay carries (``daemon/beads_relay.OPERATIONS``); the
    relay decides the URL, so a peer cannot reach an endpoint the table does
    not name.
    """
    body = await _json_body(request)
    result = await _mesh_mgr(request).peer_beads_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("token") or ""),
        request.match_info["board"],
        str(body.get("op") or ""),
        body.get("payload") or {},
    )
    return json_response(result)


async def h_peer_ops_file(request: web.Request) -> web.Response:
    body = await _json_body(request)
    result = _mesh_mgr(request).peer_ops_file_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("token") or ""),
        str(body.get("session") or ""),
        str(body.get("path") or ""),
        body.get("max_bytes"),
    )
    return json_response(result)


def _peer_shadow_member(request: web.Request, body: dict):
    """The (session, member) a ``/peer/shadow/*`` call names, or the refusal.

    Token and membership are checked by the mesh (``peer_shadow_member``);
    a refusal is 403 here, where peer ops say 400, because nothing about
    the request is malformed -- the caller is not allowed to see it.
    """
    mm = _mesh_mgr(request)
    session_name = str(body.get("session") or "")
    try:
        member = mm.peer_shadow_member(
            str(body.get("mesh") or ""),
            str(body.get("machine") or ""),
            str(body.get("token") or ""),
            session_name,
        )
    except MeshError as exc:
        raise web.HTTPForbidden(
            text=json.dumps({"error": str(exc)}), content_type="application/json"
        ) from None
    manager: SessionManager = request.app["manager"]
    try:
        session = manager.get(session_name)
    except ManagerError:
        raise web.HTTPNotFound(
            text=json.dumps({"error": f"session {session_name!r} is gone"}),
            content_type="application/json",
        ) from None
    return session, member


async def h_peer_shadow_cards(request: web.Request) -> web.Response:
    body = await _json_body(request)
    mm = _mesh_mgr(request)
    try:
        members = mm.peer_shadow_members(
            str(body.get("mesh") or ""),
            str(body.get("machine") or ""),
            str(body.get("token") or ""),
        )
    except MeshError as exc:
        return json_error(403, str(exc))
    manager: SessionManager = request.app["manager"]

    def build() -> list:
        cards = []
        # One read of the status-check file for every card, as the rail's
        # session poll does it.
        checks = status_checks.digests([m.session for m in members])
        for member in members:
            try:
                session = manager.get(member.session)
            except ManagerError:
                continue
            cwd = _session_cwd(session)
            flow = (
                _cflow_entry(manager, cwd, session.sdef.name, reports=False, slim=True)
                if cwd else None
            )
            cards.append(shadow_mod.card(
                session, member, cflow=flow, checks=checks.get(member.session),
            ))
        return cards

    return json_response({"cards": await asyncio.to_thread(build)})


async def h_peer_shadow_stream(request: web.Request) -> web.StreamResponse:
    body = await _json_body(request)
    session, _member = _peer_shadow_member(request, body)
    return await shadow_mod.serve_stream(request, session, request.app)


async def h_peer_shadow_line(request: web.Request) -> web.Response:
    body = await _json_body(request)
    session, _member = _peer_shadow_member(request, body)
    try:
        cfg = store.daemon_config()
    except store.StoreError:
        cfg = None
    if not shadow_mod.input_enabled(cfg):
        return json_error(
            403, "this daemon does not take the session line from peers "
                 "(daemon.shadow_input is off)")
    machine = str(body.get("machine") or "")
    try:
        result = await shadow_mod.type_line(
            session, body.get("text"), body.get("input_id"),
            origin=f"peer:{machine}",
        )
    except shadow_mod.ShadowRefused as exc:
        return json_error(exc.status, str(exc))
    return json_response(result)


async def h_peer_shadow_transcript(request: web.Request) -> web.Response:
    """One page of a member's conversation, for a linked peer's reader.

    The page the local transcript route serves (h_session_transcript), cut
    to what leaves this daemon (``shadow.transcript_cut``). In a thread for
    the same reason: the first page of a large transcript builds its index.
    """
    body = await _json_body(request)
    session, _member = _peer_shadow_member(request, body)
    try:
        cfg = store.daemon_config()
    except store.StoreError:
        cfg = None
    if not shadow_mod.transcript_enabled(cfg):
        return json_error(
            403, "this daemon does not show its sessions' transcripts to peers "
                 "(daemon.shadow_transcript is off)")
    try:
        before, limit = shadow_mod.page_args(body.get("before"), body.get("limit"))
    except shadow_mod.ShadowRefused as exc:
        return json_error(exc.status, str(exc))
    page = await asyncio.to_thread(shadow_mod.transcript_page, session, before, limit)
    return json_response(page)


async def h_shadows_list(request: web.Request) -> web.Response:
    """Every other daemon's member of every mesh held here, with its card."""
    holder = request.app["shadow"]
    mm = _mesh_mgr(request)
    directory = holder.get("directory")
    if directory is None or holder.get("mesh") is not mm:
        directory = holder["directory"] = shadow_mod.Directory(mm)
        holder["mesh"] = mm
    return json_response({
        "machine": mm.machine or None,
        "relay_connected": bool(mm.relay_connected()),
        "shadows": await directory.list(),
    })


async def h_shadow_ws(request: web.Request) -> web.WebSocketResponse:
    """A shadow's terminal for this page: output only, relayed from its host."""
    machine = request.match_info["machine"]
    session = request.match_info["session"]
    ws = web.WebSocketResponse(heartbeat=ws_mod.HEARTBEAT)
    await ws.prepare(request)
    request.app["websockets"].add(ws)
    conns = connections.install(request.app)
    record = conns.opened("shadow", f"{machine}/{session}", request, ws=ws)
    try:
        await shadow_mod.bridge_to_viewer(ws, _mesh_mgr(request), machine, session)
    finally:
        request.app["websockets"].discard(ws)
        if not ws.closed:
            await ws.close()
        conns.closed(record, ws.close_code, ws.exception())
    return ws


async def h_shadow_line(request: web.Request) -> web.Response:
    """The session line, typed into another daemon's member via its host."""
    body = await _json_body(request)
    text = body.get("text")
    input_id = body.get("input_id")
    if not isinstance(text, str) or not text.strip():
        return json_error(400, "'text' must be a non-empty string")
    if not isinstance(input_id, str) or not input_id.strip():
        return json_error(400, "'input_id' must be a non-empty string")
    try:
        result = await _mesh_mgr(request).shadow_call(
            request.match_info["machine"], request.match_info["session"],
            "/peer/shadow/line", {"text": text, "input_id": input_id},
        )
    except mesh_mod.PeerUnreachable as exc:
        return json_error(502, str(exc))
    return json_response(result)


async def h_shadow_transcript(request: web.Request) -> web.Response:
    """A page of another daemon's member's conversation, via its host.

    ``before``/``limit`` as the local route takes them. The host's answer is
    cut again here (``shadow.transcript_cut``), as a card is. A host that
    answers the route with a plain 404 predates it: said so, rather than
    passed on as a bare status the page cannot explain.
    """
    machine = request.match_info["machine"]
    try:
        before, limit = shadow_mod.page_args(
            request.query.get("before"), request.query.get("limit"))
    except shadow_mod.ShadowRefused as exc:
        return json_error(exc.status, str(exc))
    body: dict = {"limit": limit}
    if before is not None:
        body["before"] = before
    try:
        result = await _mesh_mgr(request).shadow_call(
            machine, request.match_info["session"], "/peer/shadow/transcript", body,
        )
    except mesh_mod.PeerUnreachable as exc:
        if exc.status == 404:
            return json_error(
                502, f"daemon {machine!r} serves no transcripts to peers — "
                     f"it runs a claunch older than the shadow transcript")
        return json_error(502, str(exc))
    available = isinstance(result, dict) and result.get("available") is True
    return json_response(shadow_mod.transcript_cut(result, available=available))


async def h_peer_ops_git(request: web.Request) -> web.Response:
    body = await _json_body(request)
    args = body.get("args")
    result = _mesh_mgr(request).peer_ops_git_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("token") or ""),
        str(body.get("session") or ""),
        str(body.get("op") or ""),
        args if isinstance(args, dict) else {},
    )
    return json_response(result)


async def h_peer_ops_lease(request: web.Request) -> web.Response:
    body = await _json_body(request)
    result = _mesh_mgr(request).peer_lease_accept(
        str(body.get("mesh") or ""),
        str(body.get("machine") or ""),
        str(body.get("token") or ""),
        str(body.get("op") or ""),
        str(body.get("key") or ""),
        str(body.get("holder") or ""),
        body.get("ttl"),
        str(body.get("note") or ""),
    )
    return json_response(result)


#: How long the aggregated PR answer is reused. A recorded row changes when a
#: session opens a PR, which is not a frequent event; without the cache every
#: page poll would walk every session's run state.
PRS_CACHE_SECONDS = 30.0
_prs_cache: Dict[str, Any] = {"at": 0.0, "rows": None, "projects": None}


def _recorded_prs(manager) -> Tuple[List[dict], List[str]]:
    """Every PR recorded by a session on this daemon, newest first.

    Recorded sources only — the wizard's ``prs.json`` and each v2 run's
    ``prs`` collection — so this reads local files and never starts a ``gh``
    call. ``status`` and ``title`` are the values recorded when the PR was
    opened; the PR page says so beside the list.
    """
    now = time.monotonic()
    if _prs_cache["rows"] is not None and now - _prs_cache["at"] < PRS_CACHE_SECONDS:
        return _prs_cache["rows"], _prs_cache["projects"]
    merged: Dict[str, dict] = {}
    seen_projects: Set[str] = set()
    for s in manager.list():
        name = s.sdef.name
        project = str(s.sdef.project or "").strip() or projects.DEFAULT
        for row in session_prs.for_session(_session_cwd(s), name):
            url = row.get("url")
            if not isinstance(url, str) or not url:
                continue
            seen_projects.add(project)
            merged.setdefault(url, {**row, "session": name, "project": project})
    rows = list(merged.values())
    # A row that has no title yet is looked up by a background ``gh`` pass and
    # cached: this handler is polled, so it never waits on the forge for one.
    # The cache is read here (``pr_stamps.stamp``, via ``for_session``), and
    # the pass warms it when it fills; the next poll shows the title.
    try:
        pr_stamps.kick([r["url"] for r in rows if not r.get("title")])
    except Exception:  # noqa: BLE001 -- a cache warm-up must not fail the list
        pass
    rows.sort(key=lambda r: (r.get("at") or "", r.get("number") or 0), reverse=True)
    _prs_cache.update({"at": now, "rows": rows, "projects": sorted(seen_projects)})
    return rows, _prs_cache["projects"]


async def h_prs(request: web.Request) -> web.Response:
    """Recorded pull requests across every session, for the PR page (#/pr).

    ``?project=`` narrows the list to one project's rows. No network call:
    the answer comes from what the sessions themselves recorded, so it works
    without ``gh`` being installed or logged in.
    """
    manager: SessionManager = request.app["manager"]
    project = str(request.query.get("project") or "").strip()
    rows, projects = await asyncio.to_thread(_recorded_prs, manager)
    if project:
        rows = [r for r in rows if r.get("project") == project]
    return json_response({"prs": rows, "projects": projects, "count": len(rows)})


#: How long one merge-status answer is reused. The tab polls; one answer reads
#: every leader run, the sweep queue database and the preview refs.
MERGE_STATUS_CACHE_SECONDS = 10.0
_merge_status_cache: Dict[str, Any] = {"at": 0.0, "body": None}


def _merge_status(app) -> Dict[str, Any]:
    from . import merge_status

    now = time.monotonic()
    if (_merge_status_cache["body"] is not None
            and now - _merge_status_cache["at"] < MERGE_STATUS_CACHE_SECONDS):
        return _merge_status_cache["body"]
    candidates = merge_status.session_candidates(app["manager"], app.get("mesh"))
    body = merge_status.collect(candidates)
    body["at"] = time.time()
    _merge_status_cache.update(at=now, body=body)
    return body


async def h_merge_status(request: web.Request) -> web.Response:
    """Merge state of every leader / merger on this daemon, for the PR page's
    「머지 상태」 tab (claunch-izik1): each session's improv-leader-v2 run
    (phase, active nodes, landing queue with the preview of each row) and,
    per repository, the delayed sweep queue with its regression pause.

    ``?project=`` keeps one project's sessions. No gh call is made."""
    try:
        body = await asyncio.to_thread(_merge_status, request.app)
    except Exception as exc:  # noqa: BLE001 -- the tab shows the reason
        log.exception("merge status failed")
        return json_error(500, f"머지 상태를 읽지 못했습니다: {exc}")
    project = str(request.query.get("project") or "").strip()
    if project:
        sessions = [s for s in body["sessions"] if s.get("project") == project]
        keep = {s.get("repo") for s in sessions}
        body = {**body, "sessions": sessions,
                "repos": [r for r in body["repos"] if r.get("common") in keep]}
    return json_response(body)


#: A repository coordinate in a PR route: host, owner and name are one path
#: segment each, so an encoded slash cannot smuggle a second one in.
_PR_PART = re.compile(r"^[A-Za-z0-9._-]+$")
_PR_METHODS = ("auto", "merge", "squash", "rebase")


def _pr_target(request: web.Request) -> Optional[tuple]:
    """``(host, owner, name, number)`` from the route, or ``None``.

    The four are separate segments rather than one ``owner/name`` slug
    because aiohttp routes on the decoded path: ``%2F`` would be a separator
    by the time the match ran."""
    info = request.match_info
    host = str(info.get("host") or "").strip()
    owner = str(info.get("owner") or "").strip()
    name = str(info.get("name") or "").strip()
    try:
        number = int(str(info.get("number") or ""))
    except (TypeError, ValueError):
        return None
    if not all(_PR_PART.match(part) for part in (host, owner, name)):
        return None
    if number <= 0:
        return None
    return host, owner, name, number


def _recorded_pr(manager, host: str, owner: str, name: str, number: int) -> dict:
    """The row a session recorded for this PR, or ``{}``.

    It is what the page already shows beside the live values: which session
    opened the PR and which issues it names. ``_recorded_prs`` is the same
    cached scan the list uses, so this costs nothing extra."""
    wanted = pr_actions.slug(host, owner, name).lower()
    try:
        rows, _projects = _recorded_prs(manager)
    except Exception:  # noqa: BLE001 -- a live read must not depend on records
        return {}
    for row in rows:
        if (str(row.get("repo") or "").lower() == wanted
                and row.get("number") == number):
            return row
    return {}


async def h_pr_detail(request: web.Request) -> web.Response:
    """One recorded PR, read from the forge by the daemon.

    The answer is always the same shape: ``{"ok", "pr", "verdict",
    "conflicts", "error", "recorded"}``. A failed read is ``ok: False`` with
    ``error.kind``/``error.raw`` -- the page keeps the recorded row it
    already has and shows the reason beside it.

    Conflict paths are computed only when the verdict says the PR collides:
    it costs a ``git fetch`` and a ``merge-tree`` in a local checkout, and a
    PR that is clean has no use for them."""
    target = _pr_target(request)
    if target is None:
        return json_error(400, "PR 주소는 /api/prs/<host>/<owner>/<name>/<number> 형식이어야 합니다.")
    host, owner, name, number = target
    view = await asyncio.to_thread(pr_actions.detail, host, owner, name, number)
    pr = view.get("pr") or {}
    if view.get("ok") and (view.get("verdict") or {}).get("kind") == "conflict":
        view["conflicts"] = await asyncio.to_thread(
            pr_actions.conflict_files, host, owner, name,
            str(pr.get("base") or ""), str(pr.get("head") or ""))
    # Off the loop: the answer is cached for PRS_CACHE_SECONDS, and the read
    # that fills it walks every session's run state. On a cold cache that is
    # a filesystem walk per session, and this handler is polled per open card.
    view["recorded"] = await asyncio.to_thread(
        _recorded_pr, request.app["manager"], host, owner, name, number)
    view["repo"] = pr_actions.slug(host, owner, name)
    view["number"] = number
    return json_response(view)


async def h_pr_merge(request: web.Request) -> web.Response:
    """Merge one PR -- the user's action from the dashboard, and only that.

    Three gates before gh is run at all:

    - **The dashboard's cookie.** A bearer token is how a shell and a managed
      session reach this API, and merging master is not something an agent
      may do (AGENTS.md). The token is not a secret from a session on this
      host, so the check is on *how* the request authenticated
      (``daemon/actors.py``), not on who it claims to be.
    - **``confirm: true``.** The page asks once more before it sends this;
      a lone POST does not merge.
    - **The delayed queue's pause.** A repository whose sweep failed admits
      only its repair issue's merge, and this route asks the same queue
      before gh runs (``pr_actions.admit_state``, claunch-0r2m2).

    What this closes is the path an agent normally takes -- CLI, MCP, the
    daemon client all authenticate with the token. What it does NOT close is
    a session that deliberately trades that token for a cookie at
    ``/api/auth/session`` (a route the middleware exempts) and then posts
    here with no ``Origin``/``Sec-Fetch-Site``: ``_foreign_origin`` lets such
    a request through, as it does for every other cookie write on this
    daemon. That residue is the same one AGENTS.md describes for the restart
    gate, and it is why the rule is written down rather than claimed to be
    enforced -- see ``docs/pr-tab.md`` section 4.

    A refusal is HTTP 409 with ``error.kind`` (or 403/502 where that is the
    truer code), never a silent no."""
    target = _pr_target(request)
    if target is None:
        return json_error(400, "PR 주소는 /api/prs/<host>/<owner>/<name>/<number> 형식이어야 합니다.")
    if request.get(actors.AUTH_VIA_KEY) != actors.AUTH_COOKIE:
        return json_error(
            403, "머지는 대시보드에서만 실행합니다. 토큰으로 인증한 요청(셸·에이전트 세션)은 "
                 "이 경로를 쓸 수 없습니다 — 워커는 master에 머지하지 않는다는 규칙이 그대로입니다.")
    host, owner, name, number = target
    body = await _json_body(request)
    if not isinstance(body, dict) or body.get("confirm") is not True:
        return json_error(400, "confirm: true 를 함께 보내야 머지를 실행합니다(2단계 확인).")
    method = str(body.get("method") or "auto").strip().lower()
    if method not in _PR_METHODS:
        return json_error(400, f"method 는 {', '.join(_PR_METHODS)} 가운데 하나여야 합니다.")
    # The commit the page showed the person. Optional so an older page still
    # merges, but a page that sends it makes the merge act on what was read
    # (claunch-ijkge.3.1); a malformed value is refused rather than ignored.
    pin = str(body.get("match_head_commit") or "").strip().lower()
    if pin and not pr_actions.SHA_PATTERN.fullmatch(pin):
        return json_error(400, "match_head_commit 은 40자 커밋 SHA 여야 합니다.")
    # The queue's pause is the repository's own verdict on merging right now:
    # a failed delayed sweep stops every merge but the repair issue's
    # (claunch-0r2m2). The merge asks it before gh runs, and the refusal is
    # written to the ledger the same way a skipped sweep is, so "attempted and
    # nothing merged" is readable afterwards.
    recorded = await asyncio.to_thread(
        _recorded_pr, request.app["manager"], host, owner, name, number)
    result = await asyncio.to_thread(
        pr_actions.merge, host, owner, name, number, method,
        match_head_commit=pin or None, issues=recorded.get("issues") or ())
    if result.get("ok"):
        sweep = await asyncio.to_thread(
            pr_actions.sweep_after_merge, host, owner, name, number,
            issues=recorded.get("issues") or (),
            owner_label=str(recorded.get("session") or "daemon"))
        await asyncio.to_thread(
            pr_actions.record_merge, host, owner, name, number, result.get("method", method),
            actors.from_request(request) or {}, remote=request.remote or "", sweep=sweep)
        return json_response({**result, "sweep": sweep,
                              "repo": pr_actions.slug(host, owner, name),
                              "number": number})
    kind = str((result.get("error") or {}).get("kind") or "other")
    if kind == "paused":
        admit = result.get("admit") or {}
        await asyncio.to_thread(
            pr_actions.record_merge, host, owner, name, number,
            str(result.get("method") or method), actors.from_request(request) or {},
            remote=request.remote or "",
            refused={"kind": "paused", "issue": str(admit.get("issue") or ""),
                     "job": str(admit.get("job") or ""),
                     "why": str(admit.get("why") or "")})
    status = {"permission": 403, "network": 502, "no-gh": 503,
              "not-found": 404}.get(kind, 409)
    return json_response(
        {**result, "repo": pr_actions.slug(host, owner, name), "number": number},
        status=status)


async def h_pr_rebase_request(request: web.Request) -> web.Response:
    """Ask the session that opened this PR to rebase it.

    The request goes over the mesh as the operator (``external``, no sender
    handle) to the session recorded with the PR, and it is *also* written to
    the issue the record names -- a mesh message is delivered once and only
    to a live member, so a session that exited, or belongs to another
    machine, would otherwise leave no trace of the ask anywhere. The board
    line is what the next session to pick the issue up reads.

    Cookie-only, like the merge: ``external`` means "the operator typed
    this", and a token is not a secret from a session on this host. Without
    the gate, a session could put words in the operator's mouth into any
    member's terminal. ``docs/pr-tab.md`` section 4 describes the residue
    this shares with every cookie write on the daemon.

    A request that was not delivered over the mesh is never reported as
    sent; ``text`` is returned either way so the user can still pass it on."""
    target = _pr_target(request)
    if target is None:
        return json_error(400, "PR 주소는 /api/prs/<host>/<owner>/<name>/<number> 형식이어야 합니다.")
    if request.get(actors.AUTH_VIA_KEY) != actors.AUTH_COOKIE:
        return json_error(
            403, "rebase 요청은 대시보드에서만 보냅니다. 토큰으로 인증한 요청(셸·에이전트 세션)은 "
                 "운영자 이름으로 다른 세션에 메시지를 넣을 수 없습니다.")
    host, owner, name, number = target
    body = await _json_body(request)
    body = body if isinstance(body, dict) else {}
    recorded = await asyncio.to_thread(
        _recorded_pr, request.app["manager"], host, owner, name, number)
    session = str(recorded.get("session") or body.get("session") or "").strip()
    note = str(body.get("note") or "").strip()
    text = note or (
        f"PR #{number} ({pr_actions.slug(host, owner, name)})이 기준선과 충돌합니다. "
        f"브랜치를 rebase해 다시 push하고, 끝나면 이 스레드에 알려 주세요.")
    if not session:
        return json_response({
            "delivered": False, "session": "", "text": text,
            "why": "이 PR을 기록한 세션을 찾지 못했습니다.",
            "noted": [], "noted_why": "기록된 세션이 없어 이슈도 알 수 없습니다.",
        }, status=200)
    delivered, why = await _ask_session(request, session, text)
    noted, noted_why = await _note_rebase_request(
        request, recorded, host, owner, name, number, text, delivered, why)
    return json_response({
        "delivered": delivered, "session": session, "text": text, "why": why,
        "noted": noted, "noted_why": noted_why,
    })


async def _note_rebase_request(
    request: web.Request, recorded: dict, host: str, owner: str, name: str,
    number: int, text: str, delivered: bool, why: str,
) -> tuple:
    """Write the ask to the board the PR's session works on; ``(ids, why)``.

    The record names the issues the PR was opened for (``issues`` in the
    row). One comment per issue, so the ask survives the mesh message: a
    member that is offline never reads a message, but the next session to
    claim the issue reads the board. Delivery is stated in the line -- a
    request that reached only the board must not read as one that reached
    the session."""
    issues = [str(i).strip() for i in (recorded.get("issues") or []) if str(i).strip()]
    if not issues:
        return [], "이 PR을 기록한 행이 이슈를 이름으로 남기지 않았습니다."
    session = str(recorded.get("session") or "").strip()
    manager = request.app.get("manager")
    # ``list`` rather than ``get``: the row was produced by the same listing,
    # and it keeps answering for a session that has exited -- which is
    # exactly the case where the mesh message went nowhere.
    live = None
    for candidate in (manager.list() if manager is not None else []):
        if getattr(getattr(candidate, "sdef", None), "name", "") == session:
            live = candidate
            break
    if live is None:
        return [], f"기록한 세션 '{session}'이 이 데몬에 없어 그 보드를 알 수 없습니다."
    board = request.app.get("beads")
    if board is None:
        return [], "이 데몬에 보드 하위 시스템이 없습니다."
    try:
        root = await board.root_for(_session_cwd(live))
    except Exception as exc:  # noqa: BLE001 -- the note is best effort
        return [], f"보드 루트를 찾지 못했습니다: {str(exc)[:200]}"
    if root is None:
        return [], f"세션 '{session}'의 디렉터리에 이슈 보드가 없습니다."
    line = f"REBASE REQUEST @ {pr_actions.slug(host, owner, name)}#{number}: {text}"
    line += " (메시로도 전달됨)" if delivered else (
        f" (메시 전달 실패 — {why})" if why else " (메시 미전달)")
    noted, failed = [], []
    for issue in issues:
        try:
            await board.br(root, ["comments", "add", issue, line])
            noted.append(issue)
        except Exception as exc:  # noqa: BLE001 -- one issue must not sink the rest
            failed.append(f"{issue}: {str(exc)[:120]}")
    why = "" if not failed else "일부 이슈에 남기지 못했습니다 — " + "; ".join(failed)
    return noted, why


async def _ask_session(request: web.Request, session: str, text: str) -> tuple:
    """Send ``text`` to ``session`` as the operator; ``(delivered, why)``."""
    try:
        manager = _mesh_mgr(request)
    except Exception:  # noqa: BLE001 -- no mesh subsystem is not a crash
        return False, "이 데몬에 메시 하위 시스템이 없습니다."
    for mesh in manager.list():
        member = mesh.members.get(session) if getattr(mesh, "members", None) else None
        if member is None:
            for handle, candidate in (getattr(mesh, "members", {}) or {}).items():
                if str(getattr(candidate, "session", "") or "") == session:
                    member, session = candidate, handle
                    break
        if member is None:
            continue
        try:
            await manager.send(mesh.name, "", session, text, external=True, type="ask")
        except Exception as exc:  # noqa: BLE001 -- report, do not fail the read
            return False, f"메시 전송이 거절되었습니다: {str(exc)[:300]}"
        return True, ""
    return False, "그 세션이 이 데몬이 아는 어느 메시에도 속해 있지 않습니다(종료되었거나 다른 머신)."


async def h_sessions_list(request: web.Request) -> web.Response:
    """The session list; for a rail read that sends its row digests, only
    the rows that changed (claunch-4thlk.3, :func:`_rail_rows_delta`).

    The list itself is a shared read, one answer for every page; the digests
    are this page's own, so the cut is made here, after it, from the per-row
    texts the shared answer carries beside its body (``rail_rows``).
    """
    response = await _sessions_list(request)
    known = (request.get("read_args") or {}).get("rows")
    rows = response.get("rail_rows") if isinstance(known, dict) else None
    if rows is None:
        return response
    changed, digests = [], {}
    for name, digest, text in zip(rows["names"], rows["digests"], rows["texts"]):
        if known.get(name) != digest:
            changed.append(text)
            digests[name] = digest
    head = {**rows["head"], "names": rows["names"], "row_hashes": digests,
            "delta": True}
    return json_text_response(_with_member(head, "sessions", "[" + ", ".join(changed) + "]"))


h_sessions_list.shared_read = "sessions"


def _with_member(head: dict, key: str, text: str) -> str:
    """``head`` as JSON text with ``key`` spliced in last as ``text``."""
    encoded = _dumps(head)
    return encoded[:-1] + (", " if head else "") + _dumps(key) + ": " + text + "}"


def _watch_rows(session: str) -> List[dict]:
    """The session's cflow-watch subscriptions, as the card and panel draw them.

    The record is the watcher's own ``loops.json`` (``"watch"`` beside
    ``"loops"``, `daemon/cflow_watch.py`). This only drops the cursor and the
    delivery bookkeeping beside it (token, owed set) — state for the next
    delivery, not something a reader acts on — and
    normalises ``kinds`` so the page does not have to tell "every event" from
    a list it cannot parse. A read that fails is an empty list: one
    unreadable ledger must not cost the caller the session list.
    """
    try:
        rows = loops.watch_rows(session)
    except Exception:  # noqa: BLE001 - one unreadable row is not a 500
        return []
    out = []
    for row in rows:
        target = str(row.get("target") or "").strip()
        if not target:
            continue
        kinds = row.get("kinds")
        out.append({
            "target": target,
            "kinds": [str(k) for k in kinds] if isinstance(kinds, list) else None,
            "since": row.get("since"),
            # The board's own row for a child (``cflow_watch.AUTO_CHILD``):
            # it hears only gate closes and comes back on the next tick if
            # removed, so the page must not draw it as a subscription the
            # session chose (claunch-xznwr.2). ``retire``: the child left the
            # tree and the row is read once more before it goes.
            "auto": str(row.get("auto")) if row.get("auto") else None,
            "retire": bool(row.get("retire")),
        })
    return out


#: The session keys a rail row carries. The dashboard reads this resource
#: repeatedly, so the detail panel's own /meta request keeps an opening task
#: and environment out of every rail response. This lives at module scope so a
#: test can hold the page that reads a row (`megathread-page.js`: the member
#: picker draws each session from these keys) to what the poll really sends —
#: the picker's second line was written against a `task` key the rail had
#: already dropped, and every live row came out blank (claunch-cn8v6).
#:
#: ``delayed_at``/``failed_at``/``restore_queue`` are the two partitions the
#: rail draws apart from hold and killed (claunch-0j6gb): without them every
#: delayed row reached the page as a plain hold, and a boot's queue read as
#: sessions that failed to come back (claunch-v4uyt).
RAIL_FIELDS = {
    "name", "harness", "profile", "cwd", "args", "model", "effort",
    "tools", "restore", "conversation_id", "role", "parent", "borrow",
    # The parent a top-level row lost when its record was removed: the rail
    # draws such a row as an orphan, not a root (railOrphanOf, claunch-ikiys).
    "orphan_of",
    "null_token", "issue", "keep_alive", "reminder_paused", "note",
    # The pool key this session is pinned to, or absent. The rail draws the
    # key chip from it and the modal preselects it (claunch-wllke.1).
    "key_id",
    # Whether the daemon may switch this session onto another pool key when a
    # usage limit stops it (claunch-d2t79). The rail draws the auto badge off
    # this poll, so leaving it out would keep the badge off every live card
    # while the detail panel still showed it on.
    "auto_key_switch",
    "reminder_note",
    "status",
    "score_goal", "user_reward", "user_penalty",
    "pid", "exit_code", "created_at", "last_output_at",
    "last_visited_at", "last_input_at", "last_activity_at", "viewers",
    "moved_rows", "tool_calls",
    "exited_at", "archived_at", "paused_at", "held_at", "delivery_hold",
    "delayed_at", "failed_at", "restore_queue",
    "pending_deliveries", "compacting", "fault",
    "context", "branch", "briefing", "winddown", "session_reminder",
    # What the conversation has spent so far, and its subagents beside it:
    # the card draws the two cost lines off this poll and nothing else. It
    # was attached to every live row and then dropped here by the whitelist,
    # so the rail read a session with no cumulative figure at all and only
    # the last request's cost (claunch-ge1ap).
    "token_usage",
    # Whose conversation this session is a copy of, and the merge or
    # handoff the operator has already asked for. The header's
    # fork/merge pair reads both off this list and nothing else
    # (``forkControlState``/``handoffControlState`` in app.js), so
    # leaving them out is not a saving: it hid ``↩ merge`` on every
    # quick-fork there has ever been, and left ``⑂ fork`` offered on
    # the copy — the fork button's guard is the same absent field.
    "quick_fork_of", "handoff", "self_merge_allowed",
    "status_checks", "tps",
    # The project a session is filed under. The page polls every
    # project and narrows the rail itself (``railSessions`` in
    # app.js), so a row without this key reads as the default
    # project's: with it left out, picking any other project drew an
    # empty rail while "All projects" still listed them.
    "project",
    # What the session declared itself to be at creation, and the
    # progress it publishes while it runs (daemon/progress.py): the
    # rail's meta line and progress line read both off this poll.
    "kind", "progress", "prs", "rail_commits",
    # The cflow runs this session watches (cflow-watch subscriptions): the
    # card draws a count and the targets in its hover, and the detail panel
    # draws the whole list from its own /meta request.
    "watch",
    # How much this session's scratch directory holds (daemon/storage.py):
    # the card's size badge and its hover read the *cached* measurement off
    # this poll -- the walk itself never runs on the poll path, and the
    # breakdown behind the badge comes from /api/sessions/{name}/storage.
    "storage",
    # Which provider the launch actually uses, what service that is, and
    # whether its person dismissed the provider warning: the strip at the
    # top of a session (``termProviderWarnView`` in app.js) decides from
    # these three and nothing else. The rail is the dashboard's only
    # session poll, so leaving them out is not a saving -- the strip was
    # never drawn on a live page, and only the stub rows of its own check
    # ever reached it (claunch-1ztit.1).
    "provider", "provider_service", "provider_warning_ignored",
}


@shared_reads.shared("sessions")
async def _sessions_list(request: web.Request) -> web.Response:
    manager: SessionManager = request.app["manager"]
    rail_view = request.query.get("view") == "rail"
    list_state = request.query.get("state") or "all"
    if list_state not in {
        "all", "active", "current", "killed", "paused", "hold", "delayed",
        "failed", "archived",
    }:
        return json_error(400, f"invalid session list state: {list_state!r}")
    # ``?project=`` narrows the list to one project's sessions; absent means
    # every project, which is what this route has always answered. Applied
    # here, before the per-session assembly, for the same reason the state
    # filter is: what the reader cannot see is not built.
    project_filter = str(request.query.get("project") or "").strip()
    # ``?kind=`` keeps the sessions that declared that kind at creation
    # (SessionDef.kind); absent means every session, kind or not.
    kind_filter = str(request.query.get("kind") or "").strip()
    reminder_service = request.app.get("session_reminder")
    reminder_cfg = None
    if reminder_service is not None:
        try:
            reminder_cfg = store.daemon_config()
        except store.StoreError:
            # The session list remains available; the service view reports
            # the role source as off until the live config is readable again.
            reminder_cfg = {}
    # ``attach`` rather than ``info`` — every reader of this list wants to know
    # which session is filling up, and the reading is cached against the
    # transcript's own mtime, so a poll where nothing was said costs one stat.
    # Whether the briefing summariser is usable rides the list the UI already
    # polls, so the rail can disable the briefing toggles (and say why) up
    # front instead of every click discovering the 400 for itself.
    sessions = []
    for s in manager.list():
        # Paused is a partition of the exited records, as the rail draws it:
        # ``killed`` is the exited ones that were not paused, so a record is
        # in exactly one of the two lists and the filter counts add up. The
        # partition itself is defined once, in ``session.session_category``,
        # because the mesh roster filters its members by the same words and
        # two copies of the rule would file one record two ways.
        category = session_mod.session_category(s)
        archived = category == session_mod.CATEGORY_ARCHIVED
        paused = category == session_mod.CATEGORY_PAUSED
        if list_state == "active" and s.exited:
            continue
        if list_state == "current" and archived:
            continue
        if list_state == "killed" and category != session_mod.CATEGORY_KILLED:
            continue
        if list_state == "paused" and not paused:
            continue
        if list_state == "hold" and category != session_mod.CATEGORY_HOLD:
            continue
        if list_state == "delayed" and category != session_mod.CATEGORY_DELAYED:
            continue
        if list_state == "failed" and category != session_mod.CATEGORY_FAILED:
            continue
        if list_state == "archived" and not archived:
            continue
        if not projects.matches(s.sdef.project, project_filter):
            continue
        if kind_filter and getattr(s.sdef, "kind", None) != kind_filter:
            continue
        sessions.append(s)
    winddowns = request.app["beads"].winddowns
    handoffs = request.app["handoff"].pending

    def collect() -> tuple:
        # The per-session assembly, in a worker: ``attach`` re-reads a
        # transcript tail whenever its file grew, and ten busy sessions grow
        # theirs continuously, so this loop was 30-150ms of the event loop
        # per poll -- time no terminal socket could be served in.
        # One inline read budget for the whole list: after a daemon restart
        # every transcript is unread, and whatever this request cannot read
        # within it is finished in the background and shown as partial. The
        # background work is handed over after the loop (``release``), so it
        # does not compete with the loop for the GIL.
        usage_budget = tokenusage.budget()
        try:
            rows = _collect(usage_budget)
        finally:
            usage_budget.release()
        # The status-check answers for every row, read here rather than on
        # the loop: the file read and the cleaning of every session's reports
        # held the GIL on the thread that pumps every terminal
        # (claunch-2t37a).
        try:
            checks = status_checks.digests([info.get("name") or "" for info in rows])
        except status_checks.StatusCheckError:
            checks = {}
        return rows, checks

    def _collect(usage_budget) -> list:
        out = []
        # One look at the metering files for the whole list, however many
        # rows read it (claunch-vyw9s), and one read of its age bound
        # (claunch-2t37a).
        meter = metering.snapshot()
        # And one listing of the live files: whether a call is in flight now.
        meter_live = metering.live_index()
        # Which sessions share a shim right now, once for every row.
        meter_groups = metering.live_groups(meter_live)
        # What the daemon's restart commands left running for each session
        # (claunch-ihwel): the tracker's memory, kept current by its own
        # clock, so a list poll reads no process table.
        try:
            running = session_procs.tracker().summary()
        except Exception:
            running = {}
        try:
            meter_age = metering.summary_max_age()
        except store.StoreError:
            # Each row reads it for itself, as before, and answers as before.
            meter_age = None
        for s in sessions:
            # An archived record carries none of the per-row reads below
            # (context, tool calls, ``tps``, ``token_usage``): the list holds
            # hundreds of them, and each read is work in this worker that
            # holds the GIL while the event loop -- every terminal and
            # control socket -- waits (claunch-vyw9s). Nobody is watching a
            # retired session's numbers move; its detail panel still reads
            # them all when opened (``h_session_meta``).
            archived = session_mod.session_category(s) == session_mod.CATEGORY_ARCHIVED
            # An exited record's transcript no longer grows: its readings
            # (and its PRs) are read once after the exit and kept while the
            # files they came from are unchanged (claunch-0gysk). Only
            # ``tps`` is read here, off the shared snapshot.
            kept = s.exited and not archived
            if archived:
                info = s.info()
            elif kept:
                info = exited_rows.attach(s, usage_budget, _session_cwd(s))
                metering.attach(info, meter, meter_age, meter_live, meter_groups)
            else:
                info = ctxsize.attach(s)
                # The session's latest throughput through the metering shim
                # (``tps``), read off the record file tails; absent when the
                # session never went through a shim (the OAuth routes).
                metering.attach(info, meter, meter_age, meter_live, meter_groups)
                # What the conversation has spent so far (``token_usage``),
                # read incrementally off the same transcript; absent where the
                # harness has no reader.
                tokenusage.attach(info, s.sdef, usage_budget)
                # Where the session works when that is not where it was
                # started (``work_cwd``): read off the same transcript, so
                # gates asking "where does this session stand" measure the
                # worktree it moved into rather than the main checkout
                # (claunch-4zc51.1.2).
                work_checkout.attach(info, s.sdef)
            # The cached briefing's one-liner, when it exists — rides the list
            # the UI already polls so a row can show it without an open card or
            # an LLM call, and so a browser refresh repaints it from the
            # daemon's session state instead of regenerating.
            d = briefing.digest(info.get("name") or "")
            if d:
                info["briefing"] = d
            # Same scoped PR records as the detail panel, read locally and
            # cached; a list poll never starts a GitHub request.
            if not kept:
                info["prs"] = session_prs.for_session(_session_cwd(s), info["name"])
            # The card's commit chips: the newest stamped commits, whether
            # master or a remote has each, and which recorded PR carries it.
            # One walk per repository, kept until its refs move
            # (session_commits.rail), so the rows of a fleet share it. An
            # exited session's row got its chips from exited_rows above:
            # kept on disk and brought up to date only while a commit is
            # unmerged, since the list carries hundreds of those
            # (claunch-0gysk, claunch-ork3b).
            if not s.exited and not info.get("work_cwd_error"):
                rail_cwd = info.get(work_checkout.FIELD) or _session_cwd(s)
                chips = session_commits.rail(rail_cwd, info["name"], info.get("prs"))
                # A rebased-away commit is struck through: its change landed
                # under another hash. Judged once per commit and kept in the
                # session's directory (rail_superseded, claunch-rqtpe).
                rail_superseded.mark(info["name"], functools.partial(
                    session_commits.rail_superseded, rail_cwd, info["name"], chips))
                if chips:
                    info["rail_commits"] = chips
            # A kill that is still a wind-down (see beads.Board): the row says
            # so and its kill button turns into "stop now".
            wd = winddowns.get(info.get("name") or "")
            if wd:
                info["winddown"] = wd
            # A merge/handoff the operator asked for and the agent has not
            # handed in yet: the row says `merging…` and the button turns
            # into "stop now" (daemon/handoff.py).
            ho = handoffs.get(info.get("name") or "")
            if ho:
                info["handoff"] = ho
            if running.get(info.get("name") or ""):
                info["procs"] = running[info["name"]]
            if reminder_service is not None:
                info["session_reminder"] = reminder_service.status(
                    info.get("name") or "", cfg=reminder_cfg, session=s,
                )
            # Which runs this session watches. Read here, in the worker, for
            # the same reason as the row's other per-session files; an
            # archived record skips it like its other numbers, since a
            # subscription belongs to a watcher that is still running.
            if not archived:
                info["watch"] = _watch_rows(info.get("name") or "")
            # How much its scratch directory holds, from the measurement
            # daemon/storage.py keeps. Only the standing numbers ride this
            # poll: the walk costs hundreds of milliseconds to seconds on the
            # trees these sessions leave behind, and this resource is polled
            # once a second. A row with no measurement (or an old one) is
            # queued for the background walker instead, and only for a session
            # that is still running -- the rail carries hundreds of exited
            # rows and none of them is worth a walk.
            if not archived:
                stale = storage_mod.attach(info, info.get("name") or "")
                if stale and rail_view and not s.exited:
                    need_storage.append(info.get("name") or "")
            out.append(info)
        # The one-lines each session showed before its current one, in this
        # same worker (one SQLite read for the whole list, not one per row):
        # the rail's search box must keep finding a session by the words it
        # used to describe itself, or advancing a session silently removes
        # keywords that were searchable a minute ago (claunch-pnwwn). Only
        # the rail reads the rows; the detail panel has its own request.
        if rail_view:
            past = briefing.past_one_lines(i.get("name") or "" for i in out)
            for info in out:
                lines = past.get(info.get("name") or "")
                if lines:
                    info["briefing"] = {**(info.get("briefing") or {}),
                                        "past": list(lines)}
        return out

    # Collected in the worker, walked after it: names whose measurement the
    # poll queued (daemon/storage.py, one walk at a time).
    need_storage: list[str] = []
    attached, check_digests = await asyncio.to_thread(collect)
    if need_storage:
        storage_mod.STORAGE.prefetch(need_storage)
    # Which backend each profile's launches talk to, and what service that
    # backend is (``providers.service``) — the pair ``h_profiles`` publishes,
    # keyed by profile so a row can name its own. Read once for the whole
    # list: a browser cannot open the config that answers it, and a row asked
    # by the screen is "does this session's claude harness run on a provider
    # that is not Anthropic's" (the provider warning). One unreadable config
    # leaves the map empty, which says "nothing to compare" — not "Claude's
    # own" — and costs only the warning, never the list.
    provider_of: Dict[str, str] = {}
    provider_service_of: Dict[str, str] = {}
    try:
        facts = request.app["profile_facts"].facts()
    except (KeyError, AttributeError, store.StoreError):
        # ``StoreError`` is what a config that cannot be parsed raises out of
        # the facts' first build. ``store.load`` serves a repeat read inside
        # its 100ms window without opening the file, so this only surfaced
        # when a slow poll arrived after the window (a loaded sweep).
        facts = None
    if facts is not None:
        # Per profile rather than one all-or-nothing try: a single profile
        # whose provider cannot be read answers "nothing to compare" for its
        # own rows, and must not silence the warning for every other session.
        for p in facts.profiles:
            try:
                provider_of[p.name] = providers.resolve_name(p, facts.doc)
            except (providers.ProviderError, lineage.LineageError):
                continue
        for name in set(provider_of.values()):
            try:
                provider_service_of[name] = providers.service(name, facts.doc)
            except providers.ProviderError:
                continue
        # The sessions that name no profile run on the global selection.
        try:
            provider_of[""] = providers.active(facts.doc) or providers.DEFAULT_PROVIDER
            provider_service_of.setdefault(
                provider_of[""], providers.service(provider_of[""], facts.doc)
            )
        except providers.ProviderError:
            pass
    # The directories each row's branch is read in, resolved and stat'ed in a
    # worker: ``_session_cwd`` is a realpath and ``_branch_dir`` an isdir, and
    # on the loop the two were 19 s of the 2026-11-17 stalls (claunch-6oxg6).
    branch_dirs = await asyncio.to_thread(
        lambda: [_branch_dir("" if info.get("work_cwd_error") else
                             info.get(work_checkout.FIELD) or _session_cwd(s))
                 for s, info in zip(sessions, attached)])
    for s, info, branch_dir in zip(sessions, attached, branch_dirs):
        # Which git branch the session's checkout is on — one fact that tells
        # two sessions in the same worktree apart without opening either. On
        # the loop, because a miss schedules its git read on the loop (see
        # _read_branch_later); the hit itself is a dict lookup.
        info["branch"] = _branch_of(branch_dir, checked=True)
        # The provider this session's process is launched against: a borrowed
        # profile's provider wins (that is the auth the launch uses), then the
        # session's own profile, then the global default. Base names only —
        # the definition carries ``profile:harness`` selectors.
        lender = str(getattr(s.sdef, "borrow", None) or s.sdef.profile or "")
        provider = provider_of.get(lender.split(":")[0], "")
        info["provider"] = provider
        info["provider_service"] = provider_service_of.get(provider, "")
        # The rail's observe-pin box and the observer card's read the same
        # definition field. Answering it here rather than in the observer's
        # snapshot is what lets the rail draw it off the poll it already
        # makes, with no second request and no state of its own to keep.
        info["observe_pin"] = bool(getattr(s.sdef, "observe_pin", False))
    # A config file that cannot be read must not cost the caller the session
    # list: this poll is the rail's lifeline (it carries every row, and the
    # client rebuilds the whole list off it), while the llm flag is one
    # toggle's enabled-ness. So the read is guarded here rather than allowed
    # to leave the handler -- StoreError is not in error_middleware's list and
    # would surface as a 500 on the one request the UI cannot do without.
    try:
        llm_ok = briefing.llm_configured(briefing.llm_config())
    except store.StoreError:
        llm_ok = False
    # Same guard, same reason, for the rail's search box: whether a semantic
    # search is on offer is one toggle, not a reason to lose the list.
    rag_service = request.app.get("rag")
    rag_ok = bool(rag_service is not None and rag_service.configured())
    published = manager.progress.snapshot(info.get("name") or "" for info in attached)
    # The boot's restore queue (claunch-v4uyt): each delayed row says where it
    # stands, and the list says how far the queue has got, so the rail can
    # tell "starts in a minute" apart from a hold.
    queue = request.app.get("restore_queue")
    queue_status = queue.status() if queue is not None else None
    queue_places = queue.positions() if queue_status else {}
    for info in attached:
        place = queue_places.get(info.get("name") or "")
        if place:
            info["restore_queue"] = place
        checks = check_digests.get(info.get("name") or "")
        if checks:
            info["status_checks"] = checks
        # What the session last said about its own progress; absent when it
        # never published any (daemon/progress.py).
        prog = published.get(info.get("name") or "")
        if prog:
            info["progress"] = prog
    body = {"llm_configured": llm_ok, "rag_configured": rag_ok}
    if queue_status:
        body["restore_queue"] = queue_status

    def encode() -> tuple:
        """Cut the rows to the rail's fields and encode them (claunch-4p0st).

        Runs on a worker thread: with a few thousand sessions the rail cut,
        the per-row ``_dumps`` and the digests were the loop-side tail of
        this route that the stall sampler kept catching (0.5s to 2.5s per
        poll). It reads ``attached`` (rows this poll built, most of them in
        the ``collect`` worker already) and ``body``, and writes only rows it
        builds itself, so nothing on the loop sees a half-made answer.
        """
        if not rail_view:
            return _dumps({"sessions": attached, **body}), None
        # The dashboard reads this resource repeatedly. The detail panel has
        # its own /meta request, so an opening task and environment do not
        # belong in every rail response.
        # ``delayed_at``/``failed_at``/``restore_queue`` are the two partitions
        # the rail draws apart from hold and killed (claunch-0j6gb): without
        # them every delayed row reached the page as a plain hold, and a
        # boot's queue read as sessions that failed to come back
        # (claunch-v4uyt).
        rail_fields = RAIL_FIELDS
        rows = [
            {key: value for key, value in info.items() if key in rail_fields}
            for info in attached
        ]
        # The tps reading's ``age_s`` grows by the poll interval on every
        # answer, so no two rail answers were the same bytes; the rail draws
        # the age from ``ts`` itself (claunch-4thlk.1).
        for row in rows:
            tps = row.get("tps")
            if isinstance(tps, dict) and "age_s" in tps:
                row["tps"] = {k: v for k, v in tps.items() if k != "age_s"}
        check_defs = _rail_slim_rows(rows)
        head = dict(body)
        if check_defs:
            head["status_check_defs"] = check_defs
        # Each rail row encoded on its own and joined, so the same texts
        # serve a page that asks for only the rows it does not hold
        # (h_sessions_list). Kept on the response for that cut; a shared read
        # keeps them with the stored answer (shared_reads._Stored.extra).
        texts = [_dumps(row) for row in rows]
        text = _with_member(head, "sessions", "[" + ", ".join(texts) + "]")
        return text, {
            "head": head,
            "names": [row.get("name") for row in rows],
            "digests": [_row_digest(t) for t in texts],
            "texts": texts,
        }

    try:
        text, rail_rows = await asyncio.to_thread(encode)
    except RuntimeError:
        # A nested value the rows share with live state changed while the
        # worker walked it ("changed size during iteration"). Encode again on
        # the loop, where nothing else runs: one slow poll, not a 500.
        text, rail_rows = encode()
    response = json_text_response(text)
    if rail_rows is not None:
        response["rail_rows"] = rail_rows
    return response


#: The parts of a status check that are the check's, not the session's
#: answer: the same on every row that reports it.
_CHECK_DEF_KEYS = ("name", "question")


def _rail_slim_rows(rows: list) -> dict:
    """Take what repeats on every rail row out of the rows (claunch-4thlk.5).

    Measured on a working daemon: the status checks were 76KB of a 360KB
    rail, nearly all of it each check's name and question repeated on every
    row that answered it, and an exited row's commit chips another large
    share for cards that are folded away. So, in place:

    - each row's checks keep their ``id`` and the session's answer; the
      name and question go once into the returned ``{id: {name, question}}``,
      which the list carries as ``status_check_defs`` and the page joins
      back (``sessionRowsJoin`` in app.js);
    - an exited row's ``rail_commits`` is left out and the row says
      ``rail_commits_deferred``; the page reads them from
      ``/api/sessions/<name>/rail-commits`` when the card is selected.
    """
    defs: dict = {}
    for row in rows:
        checks = row.get("status_checks")
        if isinstance(checks, list):
            slim = []
            for check in checks:
                if isinstance(check, dict) and check.get("id"):
                    defs.setdefault(check["id"], {k: check.get(k) for k in _CHECK_DEF_KEYS})
                    check = {k: v for k, v in check.items() if k not in _CHECK_DEF_KEYS}
                slim.append(check)
            row["status_checks"] = slim
        if row.get("status") == "exited" and row.get("rail_commits"):
            del row["rail_commits"]
            row["rail_commits_deferred"] = True
    return defs


def _row_digest(text: str) -> str:
    """The digest a page keeps for one rail row (claunch-4thlk.3).

    The page sends ``{name: digest}`` for the rows it kept from its last
    read, beside the read (``read_args.rows``), and gets back only the rows
    whose digest differs (new ones included), every row's name in order --
    a name missing from it is a row gone -- and the digests of the rows it
    got, to keep for the next read. Nothing is kept here: a page that sends
    no digests (its first read, a reconnect, an error) gets every row, and a
    read with no ``rows`` at all (HTTP, an older page) gets the answer it
    always had.
    """
    return hashlib.blake2b(text.encode("utf-8"), digest_size=8).hexdigest()


async def h_sessions_create(request: web.Request) -> web.Response:
    """Create a session — and, if asked, everything it needs to start work.

    ``mesh``/``handle``/``connect``, ``workflow``/``context`` and ``task`` are
    optional and composed here, the same way and in the same order the spawn
    endpoint has always composed them for an agent's children (see
    :mod:`claude_launcher.daemon.onboard`). They are checked *before* anything
    is built, so a mistyped mesh is a 400 with no session left behind, and
    *arranged* before it too, so the opening message can be handed to the
    harness on its command line instead of typed into it.

    The response keeps the session's own fields at the top level, as it always
    has, and reports each onboarding leg beside them.
    """
    status, payload = await _create_session(request, await _json_body(request))
    return json_response(payload, status=status)


async def _create_session(request: web.Request, body: dict) -> Tuple[int, dict]:
    """The body of :func:`h_sessions_create`, as (status, payload), so the
    operator's start button creates its session through the same checks."""
    manager: SessionManager = request.app["manager"]
    # The project is settled first: it is checked against the registry (a
    # session filed under an unknown name is reachable from no listing), and
    # its default workspace is what a request naming no directory starts
    # in — before the worktree below is resolved against that directory.
    project_name = str(body.get("project") or "").strip()
    if project_name:
        try:
            project_name = projects.require(project_name).name
        except projects.ProjectError as exc:
            return 400, {"error": str(exc)}
        body["project"] = project_name
    if not str(body.get("cwd") or "").strip():
        default_cwd = projects.default_cwd(project_name)
        if default_cwd:
            body["cwd"] = default_cwd
    # The browser sends a worktree name separately from the session directory.
    # Resolve it before SessionDef is built so the persistent definition keeps
    # the actual checkout path, just like the CLI launch path does. An empty
    # name means the standard generated name; omitting the key means no
    # worktree.
    settled_auto = None
    if "worktree" in body:
        choice = body.pop("worktree")
        if choice is True or choice is None:
            choice = ""
        if not str(choice).strip():
            # The generated name is the session's, so the session's name is
            # settled first, as a spawn does for its child (claunch-2yiij.3):
            # the default would read the pane or session from this daemon's
            # own environment, which is nobody's. A taken name is refused
            # here, with the status stage() below would give it, before a
            # checkout is cut.
            #
            # This only *computes* a name: the session-name counter is not
            # touched until stage() reserves it, because this request can
            # still be refused by the harness, profile and kind checks a few
            # lines down (and by the worktree resolve just below). A name that
            # spent a number here would leave an empty directory for every
            # rejected form submission -- the litter the counter exists to
            # stop.
            # ``settled_auto`` carries the counter's answer down to stage(),
            # which cannot tell a settled candidate from a hand-typed name
            # once the name is on the definition.
            settled_auto = not str(body.get("name") or "").strip()
            try:
                body["name"] = manager.settle_name(
                    str(body.get("name") or ""),
                    parent=str(body.get("parent") or "").strip() or None,
                )
            except ManagerError as exc:
                return 409 if "already exists" in str(exc) else 400, {"error": str(exc)}
            choice = worktree_mod.default_name(token=body["name"])
        try:
            base = cflow_state.resolve_cwd(body.get("cwd") or None)
            tree = worktree_mod.resolve(
                base, str(choice),
                rebase_onto=str(body.pop("rebase_onto", "") or ""),
                branch_from=str(body.pop("branch_from", "") or ""),
            )
        except worktree_mod.WorktreeError as exc:
            return 400, {"error": str(exc)}
        if tree is None:
            return 400, {"error": "worktree selection did not produce a checkout"}
        body["cwd"] = str(tree.path)
    if "harness" in body:
        return 400, {
            "error": "harness is read-only and comes from profile; omit 'harness'"
        }
    if not str(body.get("profile") or "").strip():
        return 400, {"error": "a session needs profile; its harness comes from it"}
    # A session created already pinned to a pool key — the create form's
    # "use this key" (claunch-i985h). The pin is applied on every launch
    # (``daemon/harness.build_command``), so a key id the pool does not hold
    # would be a pin that silently falls back to the strategy at the first
    # launch and again at every restore. Refuse it here, while the operator is
    # still looking at the form.
    pin_error = await _checked_key_pin(body)
    if pin_error:
        return 400, {"error": pin_error}
    if body.get("key_id"):
        body["key_id"] = str(body["key_id"]).strip()
    # What the session is for (SessionDef.kind), checked here because the
    # definition's own reader only trims: a value it would store verbatim
    # must already be one the list column and the ``?kind=`` filter can take.
    if "kind" in body:
        try:
            body["kind"] = check_kind(body.get("kind"))
        except ValueError as exc:
            return 400, {"error": str(exc)}
    # The prompt packs the form's checkboxes left on: only their shape is
    # checked here. They are read from the workspace (together with the ones
    # the session's roles require) in _onboard_and_launch, which spawns share.
    try:
        body["prompt_packs"] = _asked_prompt_packs(body)
    except prompt_packs.PackError as exc:
        return 400, {"error": str(exc)}
    body.setdefault("restore", manager.restore_default)
    body.setdefault("name", "")
    # ``role`` is onboarding state owned by the selected mesh. Keep the
    # original request for :func:`onboard.preflight`, while the persistent
    # session definition receives no harness-specific second copy.
    definition = dict(body)
    definition.pop("role", None)
    definition.pop("subroles", None)
    # ``issue_text`` belongs to the newly minted board record.  It is needed
    # below while beads creates that record, but must not enter the temporary
    # session-definition copy (or a future SessionDef field could retain the
    # specification in the daemon's restart record).
    # Creation hooks are consumed once; respawn never repeats them.
    definition.pop("on_created", None)
    definition.pop("issue_text", None)
    # The context items go to their own files (daemon/opening_contexts.py);
    # the definition is the restart record and does not carry their text.
    definition.pop("opening_contexts", None)
    # Nor the initial thread's (claunch-m21yg): it was opened once, at start,
    # and a restart record that carried it would be a second thread nothing
    # opens.
    for _key in INITIAL_THREAD_KEYS:
        definition.pop(_key, None)
    definition.pop("prompt_packs", None)
    # v2 start inputs belong to the run (chart.json), not to the session.
    definition.pop("cflow_inputs", None)
    # Who created it is the request's, never the body's (claunch-o6xws). A
    # create the spawn gate makes carries its own actor (who set it up).
    definition["created_by"] = (getattr(request, "gate_actor", None)
                                or actors.from_request(request))
    try:
        sdef = SessionDef.from_dict(definition)
    except (KeyError, ValueError, TypeError) as exc:
        return 400, {"error": f"bad session definition: {exc}"}
    try:
        session = manager.stage(sdef, auto=settled_auto)
    except ManagerError as exc:
        return 409 if "already exists" in str(exc) else 400, {"error": str(exc)}
    try:
        result = await _onboard_and_launch(request, session, body)
    except onboard.OnboardError as exc:
        return 400, onboard.error_body(exc)
    return 201, {**session.info(), **result}


async def h_sessions_check(request: web.Request) -> web.Response:
    """What a create would be told about itself, with nothing created.

    The first step of a two-step create (claunch-lrdva): the form (and an
    agent's ``spawn`` tool) asks here first, reads ``warnings`` and ``errors``,
    and only then asks for the session — or, when a warning is all there is,
    asks for it with the warning acknowledged.

    The body is the create's own, so the answers cannot drift from what the
    create would do: the same ``meshes`` names are read against the same
    roster, the same ``cflow_inputs.relation`` decides which router is walked.
    Nothing is staged, reserved or joined — the name in the reply is the one
    the create *would* take, computed without spending a number
    (``manager.settle_name``).

    Two grades, and the split is the point of the route:

    * ``errors`` — the request cannot be honoured as asked. Two things land
      here: the landing receiver could not be *decided*
      (:data:`onboard.PRECHECK_ERROR`), and a ``meshes`` name this daemon does
      not know. Neither may be dismissed — "could not check" is not "nothing
      there", and the second one is refused by ``POST /api/sessions`` itself.
    * ``warnings`` — the request is creatable and something about it is worth
      saying: no session would take its landing request
      (:data:`onboard.PRECHECK_WARNING`). That one is dismissible once seen.

    Both lists are empty in the ordinary case, and then the answer is just
    ``{"ok": true, "warnings": [], "errors": []}`` — a form that skips the
    check (an older page, a script) loses nothing but the early notice.
    """
    body = await _json_body(request)
    manager: SessionManager = request.app["manager"]
    mesh_mgr = _mesh_mgr(request)
    warnings: List[str] = []
    errors: List[str] = []
    out: dict = {"ok": True, "warnings": warnings, "errors": errors}

    parent = str(body.get("parent") or "").strip()
    actor = actors.from_request(request)
    if actor.get("kind") == actors.AGENT:
        asker = parent or str(actor.get("name") or "")
        if asker:
            permission = _spawn_model_permission(manager, asker, body)
            out["model_permission"] = {
                "requires_user_approval": bool(permission), "reason": permission,
            }
    name = ""
    try:
        name = manager.settle_name(str(body.get("name") or ""),
                                   parent=parent or None)
    except ManagerError as exc:
        errors.append(str(exc))
        out["name"] = ""
        out["ok"] = False
        return json_response(out)

    out["name"] = name
    # A child body naming no `mesh` is NOT a request for no main mesh: the
    # create settles it first (`onboard.inherit_mesh` — the parent's mesh, an
    # ancestor's, or one opened for the pair) and only then reads `meshes`,
    # where a name with no main mesh is refused. Checking the raw body would
    # grade that create an error it does not have, so the settled name is read
    # here — without doing any of it (`onboard.inherited_mesh_name`), because
    # the pair-opening branch both writes and notifies the parent. An empty
    # answer there means the create decides, and a request whose main mesh is
    # still unknown is simply not graded for its extras.
    checked_body = dict(body)
    if parent and not str(checked_body.get("mesh") or "").strip():
        try:
            settled = onboard.inherited_mesh_name(parent, _mesh_mgr(request))
        except Exception:  # noqa: BLE001 - a check must not become a failure
            log.warning("mesh inheritance read failed for %s", name, exc_info=True)
            settled = ""
        if settled:
            checked_body["mesh"] = settled
    # The secondary meshes (claunch-lrdva): read exactly as the create reads
    # them, so a name the create would refuse is refused here too. Resolving a
    # workspace or a profile is deliberately NOT done — those are the create's
    # own refusals and reproducing them here would make this route a second
    # implementation of the create, which is the drift this route exists to
    # avoid.
    main_mesh = str(checked_body.get("mesh") or "").strip()
    try:
        extra = onboard._extra_meshes(
            checked_body, main_mesh, mesh_mgr, main_undecided=not main_mesh)
    except onboard.OnboardError as exc:
        errors.append(str(exc))
        extra = ()
    out["meshes"] = list(extra)

    # Where the landing request would go. `relation` comes from the start
    # inputs; empty means this session files no landing request at all and
    # there is nothing to grade.
    cwd = str(body.get("cwd") or "").strip()
    if not cwd:
        project = str(body.get("project") or "").strip()
        try:
            cwd = (projects.default_cwd(projects.require(project).name)
                   if project else "") or ""
        except projects.ProjectError:
            cwd = ""
    if not cwd:
        cwd = manager.get(parent).sdef.cwd if parent else ""
    try:
        precheck = await asyncio.to_thread(
            onboard.landing_precheck, manager, mesh_mgr,
            cwd=cwd, name=name, parent=parent,
            relation=str(body.get("relation") or ""), body=checked_body,
        )
    except Exception:  # noqa: BLE001 - a check must not become a failure
        log.warning("landing precheck failed for %s", name, exc_info=True)
        precheck = None
    if precheck is not None:
        out["landing"] = precheck
        message = onboard.precheck_message(precheck, name)
        if message:
            (errors if precheck.get("level") == onboard.PRECHECK_ERROR
             else warnings).append(message)
    if errors:
        out["ok"] = False
    return json_response(out)


async def _checked_key_pin(body: dict) -> Optional[str]:
    """Why the ``key_id`` a create carries is unusable, or ``None``.

    A pin the profile's pool does not hold is refused before a session exists
    (claunch-i985h): the launch would otherwise apply it, find nothing, warn
    to a log nobody reads, and run on the pool's strategy — a session the
    operator believes is on one key, on another.

    This is the New session form's pin. A spawn request cannot carry one: the
    child's definition is built field by field under the spawn policy, which
    has no key field, so a Spawn child picks its key through the profile's
    strategy (manual included) rather than per child.

    A create that borrows pins a key of the lender's pool: the lender's token
    is what the launch authenticates with (claunch-e48es,
    ``harness.key_pool_profile``).
    """
    pinned = str(body.get("key_id") or "").strip()
    if not pinned:
        return None
    if not str(body.get("profile") or "").strip():
        return None
    selector = (
        str(body.get("borrow") or "").strip()
        or str(body.get("profile") or "").strip()
    )
    try:
        prof = profile_mod.require_selector(selector)
        view = await asyncio.to_thread(profile_keys.view, prof)
    except (
        profile_mod.ProfileError,
        profile_keys.KeysError,
        credentials.CredentialsError,
    ) as exc:
        return str(exc)
    held = {str(k.get("id")) for k in view.get("keys") or []}
    if pinned not in held:
        return (
            f"key {pinned!r} is not in the key pool of profile {prof.name!r}"
        )
    return None


def _asked_prompt_packs(body: dict) -> List[str]:
    """``body["prompt_packs"]`` as a list of pack ids (a comma string too)."""
    raw = body.get("prompt_packs")
    if raw in (None, "", []):
        return []
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.split(",") if part.strip()]
    if not isinstance(raw, list):
        raise prompt_packs.PackError("prompt_packs must be a list of pack ids")
    return [prompt_packs.check_id(str(x)) for x in raw]


def _session_prompt_packs(
    request: web.Request, body: dict, plan, *, name: str, cwd: str
):
    """The packs a session is given: the workspace's own prompt, ticked ones
    and role-required ones.

    Roles are matched by their canonical names on the mesh being joined, so
    an alias the roleset knows brings the same packs as the role itself.
    Read from the workspace that owns ``cwd``; see :func:`prompt_packs.choose`.
    Every creation path comes through here (create, spawn, the web form), so
    a workspace's ``delivery: always`` packs reach each of them unless the
    request turned them off (``workspace_prompt: false``).
    """
    roles = [r for r in (plan.role, *plan.subroles) if r]
    roleset = _plan_roleset(request, plan)
    if roleset is not None:
        roles = [_plan_primary_role(roleset, plan, name),
                 *(roleset.canonical(r) or r for r in plan.subroles)]
    asked = _asked_prompt_packs(body)
    required = prompt_packs.required_for(roles)
    # The daemon's own prompt comes first, for every role, unless the
    # request turned it off (daemon_prompt.wanted).
    own = daemon_prompt.pack() if daemon_prompt.wanted(body) else None
    head = prompt_packs.records([own]) if own is not None else []
    owner = workspaces.owning(str(cflow_state.resolve_cwd(cwd or None)))
    root = Path(owner.path) if owner is not None else None
    always = prompt_packs.always_wanted(body)
    detected = prompt_packs.detected_for(root)
    if (not asked and not required and not detected
            and not (always and prompt_packs.always_packs(root))):
        return head, {}
    recs, required = prompt_packs.choose(root, asked, roles, always=always,
                                         detected=detected)
    return head + recs, required


def _plan_roleset(request: web.Request, plan):
    """The roleset of the local mesh ``plan`` joins, or None."""
    mm = _mesh_mgr(request)
    if not plan.mesh or "@" in plan.mesh or mm is None:
        return None
    try:
        return mm.get(plan.mesh).roleset
    except MeshError:
        return None


def _plan_primary_role(roleset, plan, name: str) -> str:
    """The primary role as the join will store it: an explicit one through
    the aliases, else inferred from the handle -- so a member named
    ``unreal1`` is treated as ``--role unreal`` would be."""
    if roleset is None:
        return plan.role or ""
    try:
        return roleset.resolve(plan.handle or name, plan.role) or ""
    except mesh_roles.RoleError:
        return plan.role or ""


async def _onboard_and_launch(
    request: web.Request, session, body: dict, *, parent: Optional[str] = None
) -> dict:
    """Arrange a staged session, then start it — the shared second half of
    create and spawn.

    The order is the point. Everything checkable is checked before the harness
    exists, so a mistyped mesh costs nothing; the join and the run then happen
    while the session is registered but not running, which is what lets their
    composed opening message go in as an argument rather than be typed into a
    terminal that may not be reading yet. Anything arranged is undone if the
    harness then fails to start, because the name goes straight back into
    circulation and a leftover membership would be inherited by whoever takes
    it next.

    A child's mesh is settled first of all, before the request is validated:
    naming no mesh means *the parent's*, and preflight has to see the mesh
    that decision produced — it is the one that has to exist, hold a free
    handle, and end up in the system prompt.
    """
    manager: SessionManager = request.app["manager"]
    name, cwd = session.sdef.name, session.sdef.cwd
    try:
        try:
            selected = score_goal.enabled(body.get(
                "score_goal", store.daemon_config().get("score_goal_default", False)
            ))
        except ValueError as exc:
            raise onboard.OnboardError(str(exc)) from None
        session.sdef = replace(session.sdef, score_goal=selected)
        # The operator's note, written in the form that starts the session
        # (claunch-zy9yk): the same field and limit as the note endpoint
        # (manager.set_note), set here so create and spawn both carry it.
        if "note" in body:
            raw_note = body.get("note")
            if raw_note is not None and not isinstance(raw_note, str):
                raise onboard.OnboardError("'note' must be text")
            note_text = str(raw_note or "").strip()
            if len(note_text) > MAX_NOTE:
                raise onboard.OnboardError(f"a note is at most {MAX_NOTE} characters")
            session.sdef = replace(session.sdef, note=note_text or None)
        # Inside the discarding try, and before anything is arranged: a board
        # answer that contradicts itself is checkable without a session, and
        # the alternative is a request that half-happens.
        try:
            beads_mod.check_request(body)
        except beads_mod.BoardRequestError as exc:
            raise onboard.OnboardError(str(exc)) from None
        image_ids = _opening_image_ids(body, session.sdef.harness)
        file_ids = _opening_file_ids(body)
        context_items = _opening_contexts(body)
        # The thread this session starts in (claunch-m21yg), checked here with
        # everything else a request can get wrong: a guest that does not exist
        # is a refused request, not a session that comes up with a thread
        # missing the person it was meant to talk to.
        initial_thread = _initial_thread(body, name, manager)
        created_hook = await asyncio.to_thread(_checked_on_created, request, body, name)
        # The operator's explicit "no workflow" on a session they create
        # (claunch-val3l.1): the CLI's --no-workflow, the form's cleared
        # role default. Taken out before preflight, which reads '-' as a
        # workflow name, and recorded on the session below. A spawn's '-'
        # keeps its own meaning (decline the parent's pair, inherit_workflow).
        declined_at_creation = (
            not parent and body.get("workflow") == onboard.NO_WORKFLOW
        )
        if declined_at_creation:
            body.pop("workflow")
        # The v2 layers compiled off the loop (claunch-cb65c.1): what follows
        # reads them synchronously, and a cold cache (a new cwd, a daemon
        # just started) cost seconds of compile on the loop.
        parent_cwd = manager.get(parent).sdef.cwd if parent else ""
        await asyncio.to_thread(cflow2_web.warm, cwd)
        if parent:
            await onboard.inherit_mesh(
                body,
                parent=parent,
                mesh_mgr=_mesh_mgr(request),
                project=session.sdef.project or "",
                child=name,
            )
            onboard.inherit_workflow(
                body,
                parent=parent,
                parent_cwd=manager.get(parent).sdef.cwd,
                cwd=cwd,
            )
        if body.get("workflow"):
            await asyncio.to_thread(
                cflow2_web.warm, cwd, str(body.get("workflow") or "").strip(),
                body.get("workflow_version"), (parent_cwd,),
            )
        plan = onboard.preflight(
            body,
            mesh_mgr=_mesh_mgr(request),
            session_name=name,
            cwd=cwd,
            harness=session.sdef.harness,
            parent=parent or "",
            parent_cwd=manager.get(parent).sdef.cwd if parent else "",
            profile=session.sdef.profile or "",
        )
        # Checked before anything is arranged, like the board answer above: a
        # pack, ticked or role-required, that exists neither where the session
        # will run nor in claunch is a refused request, never a session that
        # started without guidance it was promised. One the workspace has not
        # installed goes in as claunch's copy (prompt_packs.pack_copy).
        try:
            packs, packs_required = _session_prompt_packs(
                request, body, plan, name=name, cwd=cwd
            )
            if body.get("prompter_prompts") is not None:
                raise prompt_packs.PackError("Prompter prompts belong in Opening task; reopen the form")
            packs += await prompter.selected_records(body.get("prompter_contexts"))
        except prompt_packs.PackError as exc:
            raise onboard.OnboardError(str(exc)) from None
        if packs:
            session.sdef = replace(session.sdef, prompt_packs=tuple(packs))
        # TEMPORARY (claunch-z7b0n): a v2 start input 'issue' is folded into
        # the board answer, or refused when it contradicts it. Removed with
        # the overwrite below once no v2 workflow declares that input.
        if plan.workflow_version == 2 and plan.cflow_inputs:
            try:
                beads_mod.adopt_input_issue(body, plan.cflow_inputs)
            except beads_mod.BoardRequestError as exc:
                raise onboard.OnboardError(str(exc)) from None
    except Exception:
        manager.discard(name)
        raise
    manager.assign_identity(session, plan.identity)

    # Where this session's landing request would go, read with the same Router
    # the push uses (claunch-lrdva). Reported, never a refusal: the caller and
    # the operator both get the grade in the response, and the form's own check
    # route (`POST /api/sessions/check`) is what refuses an `error` grade
    # before a create is ever asked for. A read here can only inform, because
    # by this point the session is staged and discarding it over a routing
    # fact would be the silent-failure problem in reverse.
    #
    # Blocking (git reads); off the loop for the same reason `preflight`'s
    # workflow compile is.
    try:
        precheck = await asyncio.to_thread(
            onboard.landing_precheck, manager, _mesh_mgr(request),
            cwd=cwd, name=name, parent=parent or "",
            relation=plan.relation, body=body,
        )
    except Exception:  # noqa: BLE001 - a check must not fail a create
        log.warning("landing precheck failed for %r", name, exc_info=True)
        precheck = None
    if precheck and precheck.get("applicable"):
        message = onboard.precheck_message(precheck, name)
        if message:
            precheck["message"] = message

    # The board link, settled before the opening is composed so the agent's
    # first message names the issue it will be working — the record the
    # workflows tell it to read (`claunch beads show <id> --json`). Never a
    # reason to refuse the session: a board that cannot be written is logged
    # and the session starts without one.
    #
    # The one exception (claunch-z7b0n, W1): a request that names an issue the
    # board was read and does not hold is refused like any other bad request
    # -- whichever field the id came in (the Board pick, --issue, spawn's
    # issue, a v2 input folded in above). An `issue: <id>` read out of the
    # task or context is not refused: prose like "Known issue: flaky tests"
    # matches the same pattern (s88 P1). A board that cannot be read is
    # still no reason to refuse; that is reported in `unsettled` below.
    #
    # A workflow with no terminal for the board (gds-job-v2, the one-shot
    # analysis session an application starts) answers the board question the
    # same way a caller does when it wants no issue, and it is answered here
    # so the mint, the opening and the report read one answer
    # (beads.default_board_answer). Every board answer the request carried
    # itself -- the v2 input folded in just above included -- has had its say
    # by now and wins.
    beads_mod.default_board_answer(body)
    unsettled: dict = {}
    try:
        linked = await request.app["beads"].ensure_issue(
            session, body=body, parent=parent, manager=manager, unsettled=unsettled
        )
    except beads_mod.IssueNotOnBoard as exc:
        manager.discard(name)
        raise onboard.OnboardError(str(exc)) from None
    report: dict = {}
    if linked:
        beads_mod.link_issue(session, linked["issue"])
        report["beads"] = {k: v for k, v in linked.items() if k != "issue_row"}
        # A JOIN is always spelled out, even when the task already carries the
        # id: `issue: <id>` on its own reads as "this is yours", which is the
        # one thing a joiner must not conclude. Only the ordinary cases are
        # skipped when the reference is already there.
        # An issue written from its own box is spelled out for the same
        # reason: the note is the only place the session is told that the
        # record holds instructions this task does not repeat.
        joined = linked.get("mode") == beads_mod.JOIN
        written = bool(linked.get("from_issue_text"))
        named = linked["issue"] in beads_mod.issue_refs(plan.task, plan.context)
        if joined or written or not named:
            plan = replace(
                plan,
                task=(plan.task + "\n\n" if plan.task else "")
                + beads_mod.compose_link_note(
                    linked["issue"],
                    mode=linked.get("mode") or beads_mod.MINTED,
                    held_by=linked.get("held_by"),
                    mesh=plan.mesh or "",
                    text=written,
                ),
            )
    else:
        # No issue, and until now the session was told nothing about that --
        # so it could not tell an operator's deliberate "no issue" from a
        # mint that failed, and improv-worker's issue-check, which asks it to
        # tell exactly those apart, had no record to read. The answer is
        # written into the opening instead of being left to inference, and
        # which of the two "no issue" answers it was decides what the block
        # says (beads.compose_none_note).
        #
        # Every "no issue" answer is added, whatever else the request holds.
        # NONE_AUTO because there the block IS the instruction -- go and take
        # work off the board -- and ISSUE_PENDING because it tells the session
        # that an issue is coming and how to record it (claunch-5p2j4). NONE_WAIT
        # too, even for a bare session with no task, mesh, workflow or parent
        # (claunch-1g84z.2): leaving it out gave that session a zero-byte
        # opening, so the operator's "do not search the board" never reached
        # it, and a missing `no issue:` line is what a mint that *failed* looks
        # like (AGENTS.md). The note becomes the task, which makes the plan
        # ``wanted`` and gives the session an opening below.
        none = beads_mod.none_mode(body)
        if unsettled:
            # The request named an issue and the board could not be asked:
            # the session starts without it, and both the caller and the
            # session are told which id and why, so the next step is theirs.
            report["beads"] = {"issue": None, "input_issue": unsettled["issue"],
                               "settled": False, "why": unsettled["why"]}
            plan = replace(
                plan,
                task=(plan.task + "\n\n" if plan.task else "")
                + f"[board] Issue {unsettled['issue']} was named for this "
                  f"session but is not linked: {unsettled['why']}. Link it "
                  "once the board is reachable, or ask whoever started you.",
            )
        elif none:
            report["beads"] = {"issue": None, "mode": none}
            plan = replace(
                plan,
                task=(plan.task + "\n\n" if plan.task else "")
                + beads_mod.compose_none_note(none, session=name),
            )

    # Where the landing request would go, when the session files one
    # (claunch-lrdva): reported in the response so the operator and the caller
    # both see the grade, and the form's own `POST /api/sessions/check` is what
    # stops an `error` grade before a create is asked for. Set before the
    # role/workflow offer below so the report reads in the same order the form
    # presents it.
    if precheck is not None and precheck.get("applicable"):
        report["landing"] = precheck

    # A session someone created by hand, holding a mesh role, with no run
    # (claunch-val3l.1). Nothing is started for it here: a run begins only on
    # its user's explicit yes, so the opening carries the question (when its
    # role selects a workflow) or, when the operator already said no, the
    # recorded refusal that a mesh leader reads off the roster.
    if not parent and plan.mesh and not plan.workflow:
        offered, version = "", 0
        # the role the join stores, handle-inferred or through an alias
        role = _plan_primary_role(_plan_roleset(request, plan), plan, name)
        if role:
            try:
                entries = await asyncio.to_thread(_startable_all, cwd)
                offered, version = onboard.role_default_workflow(
                    entries, role, _role_workflows_or_none()
                )
            except Exception:  # noqa: BLE001 - a hint, never a refusal
                log.warning("could not resolve the %s role's workflow for %s",
                            role, name, exc_info=True)
        note = ""
        # A '-' with nothing to refuse (the form judged another directory's
        # list, or the override picks none) records nothing.
        if declined_at_creation and offered:
            session.sdef = replace(session.sdef, cflow_declined={
                "workflow": offered,
                "reason": "declined by the operator at creation",
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "by": "operator",
            })
            note = onboard.compose_cflow_declined_note(workflow=offered)
            report["cflow"] = {"declined": True, "workflow": offered}
        elif offered:
            note = onboard.compose_cflow_offer(
                role=role, workflow=offered, version=version
            )
            report["cflow"] = {"offered": offered}
        if note:
            plan = replace(
                plan, task=(plan.task + "\n\n" if plan.task else "") + note
            )

    # TEMPORARY (claunch-z7b0n), during the v1 -> v2 migration: the run's
    # inputs.issue is the issue the board settled -- minted, taken or joined
    # -- and empty when there is none. The input stays declared so the
    # workflows keep their text, but the daemon's answer is the only one a
    # run starts with. Remove this, and beads.adopt_input_issue, once no v2
    # workflow declares an 'issue' input.
    if (plan.workflow_version == 2 and plan.cflow_inputs is not None
            and "issue" in plan.cflow_inputs):
        plan = replace(plan, cflow_inputs={
            **plan.cflow_inputs, "issue": linked["issue"] if linked else ""})

    opening = ""
    if plan.wanted:
        try:
            arranged, opening = await onboard.arrange(
                plan, name=name, cwd=cwd, mesh_mgr=_mesh_mgr(request),
                manager=manager,
            )
        except Exception:
            manager.discard(name)
            raise
        report.update(arranged)
        # The meshes joined beside the main one report their failures here
        # (claunch-lrdva): a name that does not exist was already refused in
        # preflight, so what is left is a join the roster could not complete
        # (a taken handle, a pending remote grant). The session is valid, and
        # the operator is told which membership did not land rather than
        # having to notice its absence later.
        extra = report.get("meshes_extra") or []
        if extra:
            extra_warnings = onboard.extra_mesh_warnings(extra, name)
            if extra_warnings:
                report["warnings"] = extra_warnings
    if session.sdef.prompt_packs:
        # Ahead of the arranged part, so the opening still ends with the task:
        # the packs are standing rules for the whole session, and the task is
        # what it acts on first.
        rules = prompt_packs.opening(session.sdef.prompt_packs)
        # A child's parent block still leads (onboard.arrange: the frame the
        # rest is read in); the packs follow it. Every spawned member with a
        # role now carries its role pack, so this is the common case.
        head = (onboard._parent_block(plan, channel=report.get("parent_channel"))
                if plan.parent and plan.wanted else "")
        if head and opening.startswith(head):
            rest = opening[len(head):].lstrip("\n")
            opening = head + "\n\n" + rules + ("\n\n" + rest if rest else "")
        else:
            opening = rules + ("\n\n" + opening if opening else "")
        report["prompt_packs"] = [p["id"] for p in session.sdef.prompt_packs]
        if packs_required:
            report["prompt_packs_required"] = packs_required
        shipped_copies = [
            p["id"] for p in session.sdef.prompt_packs
            if p.get("source") == prompt_packs.PACKAGE
        ]
        if shipped_copies:
            report["prompt_packs_shipped"] = shipped_copies
    if selected:
        # The goal is the head of the opening itself — one block either way
        # it travels (argv or typed in), never a slash command.
        opening = score_goal.prompt(session.sdef) + (
            "\n\n" + opening if opening else ""
        )
    if created_hook is not None:
        from . import threads_api
        tid, actor, target_thread = created_hook
        guest_block = threads_api.guest_invited_text(target_thread, actor)
        # Instructions belong in the first prompt, before the review task
        # can run. Registration itself is only attempted after launch.
        guest_block = guest_block.replace("You are invited", "You are to be invited", 1)
        guest_block += (" The daemon registers this invitation after launch; wait for its "
                        "invitation notice before using this thread. If registration fails, "
                        "the creation result reports it; do not perform review work elsewhere.")
        opening = (opening + "\n\n" if opening else "") + guest_block
    contexts = opening_contexts.store(name, context_items)
    if contexts:
        # After the task they belong to and ahead of uploaded files: each item
        # is its own file, and the opening says where and how to read it.
        opening = (opening + "\n\n" if opening else "") + opening_contexts.block(contexts)
        report["opening_contexts"] = [c["path"] for c in contexts]
    files = uploads.claim(file_ids, name)
    if files:
        # The paths ride at the end of the opening, after the task they
        # belong to; the files are the session's from here on.
        opening = (opening + "\n\n" if opening else "") + uploads.block(files)
        report["opening_files"] = [str(f.path) for f in files]
    images = opening_images.claim(image_ids, name)
    # The session starts in its own thread (claunch-m21yg): opened here, ahead
    # of the opening's record, so the [claunch thread <id>] block is part of
    # what the session is first told — the pane's "re-inject" then hands over
    # the same text. A thread that cannot be opened is a refused request, not
    # a session that comes up without the conversation it was asked for.
    thread = None
    if initial_thread is not None:
        try:
            thread = _open_initial_thread(request, initial_thread, name)
        except Exception:
            manager.discard(name)
            await onboard.unwind(report, name=name, cwd=cwd, mesh_mgr=_mesh_mgr(request))
            raise
        opening = (opening + "\n\n" if opening else "") + thread.pop("block")
        report["thread"] = thread
    # The parent-child thread (claunch-pubfq): a child that plans under its
    # parent's accept gets its channel with the parent before it starts, the
    # parent seated as its guest. Opened ahead of the launch so the child's
    # opening names it; never a reason to refuse the session (logged and
    # reported instead -- the parent can open it later, thread_open_child).
    parent_thread = None
    if _wants_parent_channel(parent, plan, session, body):
        try:
            parent_thread = await request.app["thread_parent_channel"](
                parent, name, title=f"부모 {parent} ↔ {name}: plan 협의", at_spawn=True)
            pt = parent_thread["thread"]
            from . import threads_api
            opening = ((opening + "\n\n" if opening else "")
                       + threads_api.parent_channel_owner_text(pt, parent, at_spawn=True))
            report["parent_thread"] = {"id": pt["id"], "parent": parent}
        except Exception as exc:  # noqa: BLE001 -- the channel is optional
            log.warning("parent-child thread for %r failed", name, exc_info=True)
            report["parent_thread"] = {"error": str(exc), "parent": parent}
    # Keep the block before it goes out: the panel's "re-inject" hands over
    # exactly this text when a start did not land (daemon/session_opening.py),
    # and a copy made after the launch could miss a create that died mid-way.
    # A record that cannot be written is not a reason to refuse the session —
    # it costs the panel its re-inject, not the agent its job.
    try:
        session_opening.record(name, opening, images=len(images),
                               image_names=[img.path.name for img in images],
                               files=[f.record() for f in files])
    except OSError:
        log.warning("could not record the opening of %r", name, exc_info=True)
    try:
        # An opening with images is typed in, never put on the command line:
        # the images go into the composer first and the text is submitted
        # with them (_opening_image_step), and a command-line prompt would be
        # submitted on its own before any image could join it.
        await manager.launch_async(session, opening="" if images else opening)
    except Exception:
        if thread is not None:
            # The thread belongs to a session that never started: leaving it
            # behind puts a conversation in a pane whose owner does not exist.
            _drop_initial_thread(request, thread.get("id") or "")
        if parent_thread is not None and parent_thread.get("created"):
            _drop_initial_thread(request, parent_thread["thread"]["id"])
        manager.discard(name)
        await onboard.unwind(report, name=name, cwd=cwd, mesh_mgr=_mesh_mgr(request))
        raise
    if created_hook is not None:
        # The session now exists. A failed hook must not turn a successful
        # launch into an HTTP error that invites a duplicate-session retry.
        tid, actor, _ = created_hook
        try:
            invited = await request.app["thread_invite"](actor, tid, name)
            report["on_created"] = {"thread_guest": tid, "ok": True,
                                    "added": invited["added"]}
        except Exception as exc:
            log.exception("session %s created, but thread guest hook failed", name)
            report["on_created"] = {"thread_guest": tid, "ok": False, "error": str(exc)}
    if images:
        report["opening_images"] = [str(img.path) for img in images]
        step, text = _opening_image_step(session, images, opening)
        onboard.open_with(session, text, before=step)
    else:
        onboard.open_with(session, opening)
    if linked and linked.get("mode") == beads_mod.JOIN:
        # Last, because it names a session that now exists: the holder is told
        # only once there is something for it to settle with. After launch for
        # the same reason the join comment is written before it — the board
        # keeps the record either way, the message is the nudge.
        report["beads"]["notified"] = await _tell_issue_holder(
            request, joiner=name, linked=linked
        )
    notice = deprecated_workflow_notice(plan.workflow, plan.workflow_version)
    if notice:
        # The session starts all the same (D4, claunch-fvbz0): a caller that
        # has not moved yet keeps working; the response and the log say what
        # to move to.
        log.warning("session %s: %s", name, notice["message"])
        report["deprecated"] = notice
    return report


#: v1 workflows that still start but have a v2 replacement, as
#: ``{name: (replacement, message)}``. An entry is removed together with the
#: v1 definition once its callers have moved (claunch-fvbz0 D4; gds-job went
#: in claunch-7jmeg).
DEPRECATED_WORKFLOWS: dict = {}


def deprecated_workflow_notice(workflow: str, version: int) -> Optional[dict]:
    """``{"workflow", "replacement", "message"}`` for a deprecated v1
    workflow, else None."""
    if version == 2 or not workflow:
        return None
    entry = DEPRECATED_WORKFLOWS.get(str(workflow).strip())
    if entry is None:
        return None
    replacement, message = entry
    return {"workflow": workflow, "replacement": replacement, "message": message}


async def _tell_issue_holder(request: web.Request, *, joiner: str, linked: dict) -> str:
    """Tell the session that holds an issue that a second session joined it.

    The daemon's half of the ownership rule: it refuses to move the
    assignment, so the two sessions have to settle it, and the holder cannot
    see that there is anything to settle from inside its own terminal. Sent
    on a mesh the two share, as ``fyi`` from the board rather than from the
    joiner — nobody owes the daemon a reply, and the holder keeps the issue
    whether it reads this or not.

    Returns the mesh it went out on, or "" — a notice that could not be sent
    is never a reason to fail a session that has already started.
    """
    holder = linked.get("held_by") or ""
    if not holder:
        return ""
    mm = _mesh_mgr(request)
    if mm is None:
        return ""
    try:
        mine = {m["mesh"] for m in mm.meshes_for_session(joiner)}
        shared = [m for m in mm.meshes_for_session(holder) if m["mesh"] in mine]
    except Exception as exc:  # noqa: BLE001 - a roster read must not fail a launch
        beads_mod.log.debug("beads: no holder notice for %r: %s", holder, exc)
        return ""
    if not shared:
        return ""
    row = linked.get("issue_row") or {"id": linked.get("issue")}
    body = beads_mod.compose_join_notice(joiner, row, holder=holder)
    for entry in shared:
        try:
            await mm.send(
                entry["mesh"], beads_mod.BOARD_SENDER, entry["handle"], body,
                external=True, type="fyi",
            )
            return entry["mesh"]
        except Exception as exc:  # noqa: BLE001
            beads_mod.log.debug("beads: holder notice on %r failed: %s", entry["mesh"], exc)
    return ""


async def h_session_children(request: web.Request) -> web.Response:
    """A session's subtree plus what it may still spawn.

    Each child row also carries the cflow run that child drives, when there
    is one — the overseer-facing counterpart of the run event clock's push,
    so "where is everybody" is one call instead of one shell read per child.

    ``child_cflow`` is the run the NEXT child would start on: the pair this
    session's own workflow declares (``default_child_cflow``), "" when it
    declares none. It rides here because this is the call every spawn form
    already makes about its parent, and because a form that computed the pair
    itself would be a second reading of it — :func:`onboard.inherit_workflow`
    applies exactly this answer when the spawn names no workflow.
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    manager.get(name)  # 404 for an unknown parent, before reporting on it

    def describe() -> dict:
        # In a worker: every child's run state, the parent's own run and
        # workflow snapshot, the declared workflows and the spawn policy are
        # all files (YAML and JSON, parsed each time). The session page polls
        # this every five seconds, and read inline it was 500-600ms of event
        # loop per call -- half a second in which no terminal was served.
        children = []
        for child in manager.children(name):
            sess = manager.get(child)
            entry = {
                "name": child,
                "status": sess.status(),
                "children": manager.children(child),
                # A held session's process is gone but its run is not: the
                # hold stops the program and leaves the cflow run live with
                # its question still open (claunch-7vf2z). Without this row
                # a parent reads a held child exactly like a dead one and
                # never sees the gate it is waiting on.
                "held": bool(sess.exited and getattr(sess, "held_at", None)),
            }
            run = cflow_clock.run_summary(child, sess.sdef.cwd or "")
            if run:
                entry["cflow"] = run
            # No run because the child's user said no (claunch-val3l.2).
            if sess.sdef.cflow_declined:
                entry["cflow_declined"] = dict(sess.sdef.cflow_declined)
            # A quick-fork is the person's, not a child the parent disposes
            # of: its kill is refused and settle does not count it
            # (claunch-5aysr).
            if sess.sdef.quick_fork_of:
                entry["quick_fork_of"] = sess.sdef.quick_fork_of
            children.append(entry)
        parent_cwd = manager.get(name).sdef.cwd or ""
        return {
            "session": name,
            "parent": manager.get(name).sdef.parent,
            "children": children,
            "descendants": manager.descendants(name),
            # The other teams this spawn could put the child in, beside its
            # main mesh (claunch-lrdva). The names come from this daemon's
            # roster — that is the same list the create reads a `meshes` entry
            # against, so a caller choosing from here cannot pick one the
            # create would refuse. `joined` says the parent is already in it,
            # which is usually the reason to add it; the parent's own
            # memberships ride separately because a session can be in meshes
            # this list is filtered out of only by state, not by rank.
            "meshes": request.app["mesh"].candidate_meshes(name),
            "parent_meshes": request.app["mesh"].meshes_for_session(name),
            # A child inherits its parent's directory unless the spawn sends
            # it elsewhere, so that is the cwd this answer is about; a form
            # aiming a child at another workspace re-reads the workflows
            # declared there anyway.
            "child_cflow": onboard.paired_child_workflow(
                parent=name, parent_cwd=parent_cwd, cwd=parent_cwd
            ),
            **manager.spawn_capabilities(name),
        }

    return json_response(await asyncio.to_thread(describe))


async def h_session_spawn(request: web.Request) -> web.Response:
    """Create a child session — the agent-facing way a session grows a team.

    One call because the steps are not independently useful: a child spawned
    but not enrolled is a terminal nobody is listening to, and a child
    enrolled but not briefed is an agent that does not know why it exists.
    Doing them here also makes the ordering a property of the daemon rather
    than of whichever client got it right — join before the opening task, so
    the child's first turn already has its mesh identity.

    Everything past the session itself is optional and reported back
    individually, so a partial success is legible: the caller is told the
    child exists even when the mesh join is what failed.

    ``warnings`` is the same idea one step earlier: what the policy allowed
    and still wants said. A crossed child cap lands there instead of in a 403,
    so the caller gets the child AND the sentence about it in one answer.
    """
    manager: SessionManager = request.app["manager"]
    parent = request.match_info["name"]
    body = await _json_body(request)
    try:
        manager.get(parent)
    except ManagerError as exc:
        return json_error(404, str(exc))
    actor = actors.from_request(request)
    root = bool(body.pop("root", False))
    reason = body.pop("reason", None)
    if root and actor.get("kind") != actors.AGENT:
        return json_error(400, "'root' is an agent's request for a top-level session; "
                          "a person creates one with the New session form")
    # DEPRECATED body "handle" (claunch-exo1o): the child's handle is its
    # session name. A handle sent anyway is not refused (the ef6m4 refusal is
    # gone with the input); onboarding reads it as a role hint and drops it.
    # An agent's spawn waits behind the person's approval (claunch-iw5i8.16)
    # -- except a reviewer, which a workflow stands up at every landing and
    # the user chose to keep off the card.
    permission_reason = (_spawn_model_permission(manager, parent, body)
                         if actor.get("kind") == actors.AGENT else "")
    if actor.get("kind") == actors.AGENT and (root or permission_reason or not spawn_gate_exempt(body)):
        return await _file_spawn_request(request, parent, body, root=root, reason=reason)
    status, payload = await _spawn_child_reported(request, parent, body, created_by=actor)
    return json_response(payload, status=status)


class _PersonRequest:
    """What :func:`_spawn_child` reads off a request, for a child a person's
    fleet launch creates with no HTTP request of its own in hand."""

    def __init__(self, app, actor: dict) -> None:
        self.app = app
        self.headers = {actors.HEADER: actors.header_value(actors.USER, actor.get("name"))}
        self.match_info: dict = {}

    def get(self, key, default=None):
        return default


async def spawn_child_as_person(app, parent: str, body: dict, *,
                                actor: dict) -> Tuple[int, dict]:
    """A child of ``parent`` that a PERSON asked for, member by member, in
    the dashboard's fleet launch (``daemon/fleet_api``): the spawn path an
    agent takes, with the profile/model gates lifted
    (:data:`claude_launcher.spawn.PERSON_FIELDS`). Every other policy check
    -- enabled, depth, the other field gates -- is the agent's. Never
    reached from a request body: the fleet route refuses an agent caller
    before it gets here."""
    return await _spawn_child_reported(_PersonRequest(app, actor), parent, dict(body),
                                       created_by=actor, person_fields=True)


def spawn_gate_exempt(body: dict) -> bool:
    """Whether an agent's child spawn skips the spawn-request gate: a
    ``reviewer`` child (the user's decision, th-17c48c)."""
    return str(body.get("role") or "").strip().lower() == "reviewer"


def _spawn_model_permission(manager, parent: str, body: dict) -> str:
    """Why this agent request needs an explicit person decision.

    Unknown model IDs are treated conservatively: their tier is not known.
    Explicit small/large presets are authoritative even if their IDs overlap
    with a higher preset.
    """
    model = str(body.get("model") or "").strip()
    if not model or model.lower() == "default":
        return "The default model requires explicit person approval."
    if model.lower() in ("small", "large"):
        return ""
    if model.lower() in ("xlarge", "fable"):
        return "The xlarge model requires explicit person approval."
    try:
        parent_def = manager.get(parent).sdef
        selector = str(body.get("profile") or parent_def.profile)
        borrow = str(body.get("borrow") or getattr(parent_def, "borrow", "") or "")
        spec = providers.launch_spec(profile_mod.require_selector(selector),
                                     borrow=profile_mod.require(borrow) if borrow else None)
        selected = spec.model("subagent") if model.lower() == "subagent" else model
        if selected and selected in (spec.model("small"), spec.model("large")):
            return ""
    except (profile_mod.ProfileError, providers.ProviderError, ManagerError, ValueError):
        pass
    return "The model is xlarge or its tier cannot be verified; explicit person approval is required."


#: The children-body keys a top-level ask carries over to its
#: ``POST /api/sessions`` spec; profile, project, cwd and worktree are set
#: from the asker (:func:`_root_spec`).
ROOT_SPEC_KEYS = (
    "name", "task", "workflow", "workflow_version", "workflow_params", "cflow_inputs",
    "context", "issue", "issue_text", "beads", "prompt_packs", "daemon_prompt",
    "workspace_prompt", "opening_contexts",
)


def _root_spec(manager, parent: str, body: dict) -> dict:
    """The top-level session an agent's ``root`` spawn asks for: the
    asker's profile and project, the project's default workspace (else the
    asker's directory), on a fresh worktree."""
    sdef = manager.get(parent).sdef
    project = projects.normalize(str(body.get("project") or getattr(sdef, "project", "") or ""))
    if project == projects.DEFAULT:
        project = ""
    spec = {k: body[k] for k in ROOT_SPEC_KEYS if body.get(k) not in (None, "")}
    if body.get("beads") is False:
        spec["beads"] = False
    cwd = projects.default_cwd(project) if project else ""
    spec.update({"profile": sdef.profile, "cwd": cwd or sdef.cwd, "worktree": ""})
    if project:
        spec["project"] = project
    return spec


async def _file_spawn_request(request: web.Request, parent: str, body: dict, *,
                              root: bool, reason) -> web.Response:
    gate: spawn_gate.SpawnGate = request.app["spawn_gate"]
    manager: SessionManager = request.app["manager"]
    permission_reason = _spawn_model_permission(manager, parent, body)
    reason = spawn_gate.clean_reason(reason) or _first_line(body.get("task")) or (
        f"{parent} asks for a {'top-level session' if root else 'child session'}")
    try:
        if root:
            record = gate.submit_spawn(session=parent, spec=_root_spec(manager, parent, body),
                                       child_spec=dict(body), reason=reason,
                                       scope=spawn_gate.ROOT, permission_reason=permission_reason,
                                       check_model_permission=True)
        else:
            record = gate.submit_spawn(session=parent, spec=dict(body), reason=reason,
                                       scope=spawn_gate.CHILD, permission_reason=permission_reason,
                                       check_model_permission=True)
    except spawn_gate.GateRefused as exc:
        return json_error(exc.status, str(exc))
    # The same rule as the card's own expiry sentence (spawn_gate.
    # outcome_message): a retry naming a model is gated by spawn.allow_args,
    # so the always-open route is the person's approval (claunch-1x549.2).
    unanswered = ("cancelled; ask the person to approve this request, or set "
                  "'spawn.allow_args: true' before retrying with a model named"
                  if permission_reason else
                  "created as your child from this spec" if root else "created as asked")
    return json_response({
        "pending": True,
        "request": record,
        "note": (f"spawn request {record['id']} is waiting for the person (deadline "
                 f"{record['deadline']}); unanswered, it is {unanswered}. The outcome is "
                 "typed into your terminal as a [claunch spawn-request] block -- do not "
                 "spawn again for the same work."),
    }, status=202)


def _first_line(text) -> str:
    for line in str(text or "").splitlines():
        if line.strip():
            return spawn_gate.clean_reason(line.strip()[:300])
    return ""


async def _spawn_child(request, parent: str, body: dict, *,
                       created_by: Optional[dict],
                       person_fields: bool = False) -> Tuple[int, dict]:
    """Stage, enrol and launch a child of ``parent`` -- the agent's spawn,
    and the spawn gate's create of a child it approved. ``person_fields``
    is the fleet launch's (see :func:`spawn_child_as_person`)."""
    manager: SessionManager = request.app["manager"]
    warnings: list = []
    try:
        session = await manager.stage_child_async(parent, body, warnings=warnings, created_by=created_by,
                                      person_fields=person_fields)
    except spawn_mod.SpawnDenied as exc:
        return 403, {"error": str(exc)}
    except worktree_mod.WorktreeError as exc:
        # A checkout that was asked for and could not be cut (or could not be
        # brought up to date) fails the spawn, exactly as it fails a launch:
        # an agent started in a directory that is not the one it was promised
        # is worse than one that was never started.
        return 400, {"error": str(exc)}
    except (HarnessError, ValueError, TypeError) as exc:
        return 400, {"error": f"bad spawn request: {exc}"}
    except ManagerError as exc:
        return (409 if "already exists" in str(exc) else 400), {"error": str(exc)}
    try:
        result = await _onboard_and_launch(request, session, body, parent=parent)
    except onboard.OnboardError as exc:
        return 400, onboard.error_body(exc)
    except (HarnessError, ValueError, TypeError) as exc:
        return 400, {"error": f"bad spawn request: {exc}"}
    body_out = {"session": session.info(), "parent": parent, "name": session.sdef.name,
                **result}
    # Two sources of warnings meet here: the spawn policy's (a crossed child
    # cap) collected before staging, and the onboarding legs' (a mesh that was
    # asked for and did not join, claunch-lrdva) carried on the report. Merged
    # rather than one overwriting the other — both are facts the caller has to
    # hear, and dropping either would make the other look like the whole story.
    warnings = list(warnings) + list(result.get("warnings") or ())
    body_out.pop("warnings", None)
    # Only when there is one: an always-present empty list would read, to a
    # client eyeballing the response, as a field that never says anything.
    if warnings:
        body_out["warnings"] = warnings
    return 201, body_out


async def _spawn_child_reported(request, parent: str, body: dict, *,
                                created_by: Optional[dict],
                                person_fields: bool = False) -> Tuple[int, dict]:
    """:func:`_spawn_child`, with a refused creation recorded for the user.

    A spawn that answers 4xx/5xx has no session to look at afterwards: the
    refusal goes back to whichever client asked, and if that client is a run
    engine or the delayed sweep, the person hears nothing (claunch-ull6m,
    claunch-k3acp). Every refusal that comes back through here is one warning
    event on the parent -- the session the person was watching when the work
    was started -- and one warn notice over its terminal (claunch-is4o4).
    """
    # The keyword goes only when set: everything else calls _spawn_child
    # exactly as before (tests stand in for it with that signature).
    extra = {"person_fields": True} if person_fields else {}
    status, payload = await _spawn_child(request, parent, body, created_by=created_by,
                                         **extra)
    if status >= 400:
        _report_spawn_failure(
            request, parent, payload.get("error") or "", site="api.spawn",
            status=status, task=_first_line(body.get("task")),
        )
    return status, payload


def _report_spawn_failure(request, target: str, reason: str, *, site: str, **details) -> None:
    """One warning event for a creation this route refused.

    Uses the app's manager reporter, and falls back to the installed one for
    a manager that has none (a stub an older test builds the app with): a
    refusal must not turn into a second failure because its report is
    missing. That is also why the call itself is guarded -- this runs on the
    way out of a refusal whose response is already decided, and a report that
    raised would answer 500 where the route meant 4xx (claunch-is4o4,
    s1389-rev)."""
    failures = getattr(request.app["manager"], "spawn_failures", None)
    if failures is None:
        failures = spawn_events.installed()
    if failures is None:
        return
    try:
        failures.report(target, kind="fail", reason=reason, site=site, **details)
    except Exception:  # noqa: BLE001 - see the docstring
        log.exception("could not report the refused spawn for %r (%s)", target, site)


async def h_session_reparent(request: web.Request) -> web.Response:
    """Move a session (with its subtree) under another parent — the topology
    ``spawn`` fixes at birth, edited after the fact.

    Why it exists: a lead whose workers have crowded into one area wants a
    nested worker to own that area — collect their branches, request one
    integration — without killing and respawning sessions that hold live
    conversations, worktrees and cflow runs. The move is
    :meth:`SessionManager.reparent`; the rules (no cycle, no exited parent,
    the depth limit, authority down the tree) live there.

    ``actor`` names the session asking, as it does on the link route: with it
    the move is checked against the tree, without it the caller is an
    operator. On success the child's edge to its new parent is opened in every
    mesh the two share, so it can report there the way a spawned child can
    from its first turn; the old parent's edge is left as it was, because the
    move changes who commands the child, not who may hear from it.
    """
    manager: SessionManager = request.app["manager"]
    child = request.match_info["name"]
    body = await _json_body(request)
    parent = str(body.get("parent") or "").strip()
    if not parent:
        return json_error(400, "'parent' is required")
    try:
        result = manager.reparent(child, parent, actor=str(body.get("actor") or ""))
    except ManagerError as exc:
        msg = str(exc)
        if "no session named" in msg:
            return json_error(404, msg)
        if "does not command" in msg or "cannot move itself" in msg:
            return json_error(403, msg)
        return json_error(400, msg)
    mm = request.app.get("mesh")
    result["connected"] = await mm.link_lineage(child, parent) if mm else []
    return json_response(result)


async def h_session_detach(request: web.Request) -> web.Response:
    """End a session's parent/child relation: it becomes a root
    (claunch-mz09h).

    :meth:`SessionManager.detach` holds the rules (an ``actor`` must command
    the child; nobody detaches itself). Once the pair is no longer kin the
    mesh stops letting them past a cut edge, and the private channel the
    daemon opened for them is cut here; a team mesh both share keeps its own
    wiring. There is no re-attach beyond the operator's reparent.
    """
    manager: SessionManager = request.app["manager"]
    child = request.match_info["name"]
    body = await _json_body(request)
    try:
        result = manager.detach(child, actor=str(body.get("actor") or ""))
    except ManagerError as exc:
        msg = str(exc)
        if "no session named" in msg:
            return json_error(404, msg)
        if "does not command" in msg or "cannot detach itself" in msg:
            return json_error(403, msg)
        return json_error(400, msg)
    mm = request.app.get("mesh")
    result["cut"] = await mm.unlink_lineage(child, result["previous"]) if mm else []
    return json_response(result)


async def h_sessions_clear(request: web.Request) -> web.Response:
    """Drop the records of all exited sessions (``?logs=1`` also deletes their
    session directories — captured output, scratch and uploads). Running
    sessions are untouched.

    The daemon keeps exited sessions around indefinitely so they stay
    respawnable, so this is the explicit cleanup — nothing else discards them
    in bulk.

    A session a mesh still names is **kept** and reported rather than dropped
    (see :func:`_mesh_holds`) — skipped, not refused, because this is the bulk
    call and one held record should not stop the other nine. ``kept`` says
    which and why, so the omission is visible instead of looking like the
    clear did not take.

    ``?force=1`` resolves the hold instead of honouring it: each held record
    is taken off its rosters (:meth:`MeshManager.leave`, the same call as the
    roster's ×) and then dropped, so the row and the record go together — the
    invariant the guard exists for, kept from the other side. A membership
    that will not release (a mirror's leave is a call to a primary that may
    be unreachable) keeps its record and reports the refusal in that row's
    ``error``, because a force that half-releases must say which half.

    ``?running=1`` widens it from "the exited ones" to "all of them": every
    running session is shut down first — terminated, waited out, force-killed
    if it will not go — and only then are the records dropped. That wait is
    the reason this is one call and not two. :func:`h_sessions_kill_all`
    returns as soon as the signal is sent, and a session that has been sent a
    signal is not yet ``exited``; a clear issued straight after it would skip
    exactly the sessions it was asked to remove, and look like it had done
    nothing. ``stopped`` names what was shut down on the way through.

    ``?dry_run=1`` answers the plan instead of carrying it out: the same
    ``removed``/``kept`` lists a plain clear would produce, computed and
    nothing more — no record dropped, no directory removed, no mesh row
    released. The dashboard asks for it before it asks a person to confirm,
    because the page cannot count this itself: its poll leaves archived
    records out, and a clear takes them too. ``marks`` counts the removed
    records somebody had filed on purpose (paused, archived), which the
    confirmation has to say out loud. ``force`` and ``running`` change what a
    clear would do in ways a plan cannot show, so they are refused with it
    rather than silently ignored.
    """
    manager: SessionManager = request.app["manager"]
    mesh = request.app["mesh"]
    logs = request.query.get("logs") in ("1", "true")
    force = request.query.get("force") in ("1", "true")
    dry_run = request.query.get("dry_run") in ("1", "true")
    if dry_run and (force or request.query.get("running") in ("1", "true")):
        return json_error(
            400,
            "dry_run previews the plain clear only; `force` and `running` "
            "change what it would do and cannot be combined with it",
        )
    stopped: List[str] = []
    if request.query.get("running") in ("1", "true"):
        live = [s for s in manager.list() if not s.exited]
        if live:
            # Concurrently: the grace period is per session, and waiting out
            # ten of them in a row is ten graces long for no reason.
            by = actors.with_reason(actors.from_request(request), "clear")
            for s in live:
                actors.note(s, by)
            await asyncio.gather(*(s.shutdown() for s in live))
        stopped = [s.sdef.name for s in live]
    kept: List[dict] = []
    for name, held in (
        (s.sdef.name, _mesh_holds(request, s.sdef.name))
        for s in manager.list()
        if s.exited
    ):
        if held and force:
            held = await _leave_meshes(mesh, held)
        if held:
            kept.append({"name": name, "meshes": held})
    if dry_run:
        spared = {k["name"] for k in kept}
        doomed = [s for s in manager.list() if s.exited and s.sdef.name not in spared]
        # `archived_at`/`paused_at` are only on the record classes that carry
        # them; a plain read keeps this from depending on which one it is.
        marks = {
            "paused": sum(1 for s in doomed if getattr(s, "paused_at", None)),
            "archived": sum(1 for s in doomed if getattr(s, "archived_at", None)),
        }
        return json_response(
            {
                "removed": [s.sdef.name for s in doomed],
                "kept": kept,
                "logs": logs,
                "stopped": [],
                "marks": marks,
                "dry_run": True,
            }
        )
    removed = manager.clear(logs=logs, keep=[k["name"] for k in kept])
    return json_response(
        {"removed": removed, "kept": kept, "logs": logs, "stopped": stopped}
    )


async def h_sessions_kill_all(request: web.Request) -> web.Response:
    """Kill every running session at once (``?force=1`` to go straight to
    SIGKILL). Exited ones are left alone.

    Records are untouched, which is the whole difference between this and the
    clear above: a killed session reads ``exited`` and stays respawnable,
    exactly as if each terminal's kill button had been pressed in turn. So
    does its mesh row, so there is nothing here for :func:`_mesh_holds` to
    guard — stopping a member is what a member is for.

    One refusal does not stop the rest. This is the bulk call, and a loop that
    gives up on the third of ten leaves an operator with seven sessions they
    asked to stop and no way to tell which; ``failed`` names them instead.
    """
    manager: SessionManager = request.app["manager"]
    force = request.query.get("force") in ("1", "true")
    killed: List[str] = []
    winding: List[str] = []
    failed: List[dict] = []
    by = actors.from_request(request)
    if by.get("kind") == actors.AGENT:
        # Every session at once is the one kill no card can stand for: an
        # agent's kills wait for a person one target at a time (claunch-5aysr).
        return json_error(
            403,
            "an agent does not end every session at once: kill one session "
            "at a time (each waits for a person's approval), or ask the user.",
        )
    for session in list(manager.list()):
        if session.exited:
            continue
        name = session.sdef.name
        try:
            if await _winding_down(request, session, force=force, by=by):
                winding.append(name)
                continue
            manager.kill(name, force=force, by=by)
        except Exception as exc:  # one refusal must not strand the other nine
            failed.append({"name": name, "error": str(exc)})
        else:
            killed.append(name)
    return json_response(
        {"killed": killed, "winding_down": winding, "failed": failed}
    )


async def h_sessions_pause_all(request: web.Request) -> web.Response:
    """Pause every running session at once (``?force=1`` for SIGKILL).

    :func:`h_sessions_kill_all` with the records marked paused, and without
    the wind-down: a pause is the operator's emergency stop — the fleet is
    looping, or two sessions are racing on one checkout — and typing a
    settle-your-issues request into a session that is misbehaving is the
    opposite of what was asked. Every record stays respawnable, and
    :func:`h_sessions_resume_all` brings back exactly this set.

    Partial results are reported rather than raised, for the reason the kill
    above gives: ``failed`` names the sessions that would not stop.
    """
    manager: SessionManager = request.app["manager"]
    force = request.query.get("force") in ("1", "true")
    board = request.app["beads"]
    paused: List[str] = []
    failed: List[dict] = []
    by = actors.from_request(request)
    for session in list(manager.list()):
        if session.exited:
            continue
        name = session.sdef.name
        try:
            # A wind-down already in flight for this session is overtaken:
            # the pause is the second, immediate stop that the kill button
            # turns into while one runs.
            board.winddowns.pop(name, None)
            manager.pause(name, force=force, by=by)
        except Exception as exc:  # one refusal must not strand the other nine
            failed.append({"name": name, "error": str(exc)})
        else:
            paused.append(name)
    return json_response({"paused": paused, "failed": failed})


async def h_sessions_resume_all(request: web.Request) -> web.Response:
    """Relaunch every paused record — the undo of :func:`h_sessions_pause_all`.

    Only the paused ones: a rail that also holds sessions somebody killed on
    purpose must not get those back from a button that said *resume the
    paused*. Each comes back through :meth:`SessionManager.respawn`, which
    constructs a fresh Session and so clears the marker. Archived records
    are left where they are unless ``?archived=1`` asks for them too.

    In creation order, so a session is back before the ones it spawned.
    """
    manager: SessionManager = request.app["manager"]
    include_archived = request.query.get("archived", "0") in ("1", "true")
    resumed: List[str] = []
    failed: List[dict] = []
    for session in list(manager.list()):
        if not session.exited or not getattr(session, "paused_at", None):
            continue
        if session.archived_at and not include_archived:
            continue
        name = session.sdef.name
        try:
            await manager.respawn_async(name)
        except Exception as exc:
            failed.append({"name": name, "error": str(exc)})
        else:
            resumed.append(name)
    return json_response({"resumed": resumed, "failed": failed})


async def h_sessions_respawn_all(request: web.Request) -> web.Response:
    """Relaunch every exited session under its own name and definition.

    :func:`h_session_respawn` applied to the whole rail, which is what a rail
    full of exited sessions usually wants: the claude harness comes back with
    ``--resume`` of the conversation pinned at creation, so a laptop that slept
    through a daemon restart comes back as the work that was there rather than
    as a set of fresh, empty terminals.

    In creation order, so a session is back before the ones it spawned — the
    children's records name it, and respawn reads the record.

    Partial results are reported rather than raised, for the same reason as
    the kill above: a name that will not come back is worth knowing, and it is
    no reason to abandon the ones that would have.
    """
    manager: SessionManager = request.app["manager"]
    include_archived = request.query.get("archived", "1") not in ("0", "false")
    # ``?paused=0`` leaves the paused records to their own resume: the rail's
    # "resume N" counts the killed ones and must bring back exactly those.
    include_paused = request.query.get("paused", "1") not in ("0", "false")
    respawned: List[str] = []
    failed: List[dict] = []
    for session in list(manager.list()):
        if not session.exited:
            continue
        if session.archived_at and not include_archived:
            continue
        if getattr(session, "paused_at", None) and not include_paused:
            continue
        # A held record is a running session asleep (claunch-5l35i): not
        # done, so not archived in bulk; and it wakes on use, so a bulk
        # relaunch would only undo the hold.
        if getattr(session, "held_at", None):
            continue
        name = session.sdef.name
        try:
            await manager.respawn_async(name)
        except Exception as exc:
            failed.append({"name": name, "error": str(exc)})
        else:
            respawned.append(name)
    return json_response({"respawned": respawned, "failed": failed})


async def h_sessions_archive_all(request: web.Request) -> web.Response:
    """Archive every exited record that is still in the working fleet.

    ``?paused=0`` skips the paused records — a pause is meant to be undone,
    and the rail's "archive N exited" counts only the killed ones.
    """
    manager: SessionManager = request.app["manager"]
    include_paused = request.query.get("paused", "1") not in ("0", "false")
    archived: List[str] = []
    failed: List[dict] = []
    for session in list(manager.list()):
        if not session.exited or session.archived_at:
            continue
        if getattr(session, "paused_at", None) and not include_paused:
            continue
        # A held record is a running session asleep (claunch-5l35i): not
        # done, so not archived in bulk; and it wakes on use, so a bulk
        # relaunch would only undo the hold.
        if getattr(session, "held_at", None):
            continue
        name = session.sdef.name
        try:
            manager.archive(name)
        except Exception as exc:
            failed.append({"name": name, "error": str(exc)})
        else:
            archived.append(name)
    return json_response({"archived": archived, "failed": failed})


def _session(request: web.Request):
    manager: SessionManager = request.app["manager"]
    return manager.get(request.match_info["name"])


async def h_session_get(request: web.Request) -> web.Response:
    session = _session(request)
    info = session.info()
    await asyncio.to_thread(work_checkout.attach, info, session.sdef)
    return json_response(info)


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


async def h_session_storage(request: web.Request) -> web.Response:
    """A session's scratch storage: totals and the breakdown per entry.

    The walk is cached per session (``daemon/storage.py``), so this answers
    from the standing measurement most of the time and says how old it is
    with ``stale``. ``?refresh=1`` -- what the panel's button sends -- pays
    for a new walk. A session that is not on this daemon is a 404; a session
    whose scratch was never written answers zeros, which is an ordinary state
    and not an error.
    """
    name = request.match_info["name"]
    manager: SessionManager = request.app["manager"]
    try:
        manager.get(name)
    except (ManagerError, KeyError):
        return json_error(404, f"no session named {name}")
    refresh = _truthy(request.query.get("refresh"))
    return json_response(await storage_mod.STORAGE.read(name, refresh=refresh))


async def h_score_goal_defaults(request: web.Request) -> web.Response:
    return json_response({"enabled": bool(store.daemon_config().get("score_goal_default", False))})


async def h_score_goal_defaults_set(request: web.Request) -> web.Response:
    body = await _json_body(request)
    try:
        value = score_goal.enabled(body.get("enabled"))
    except ValueError as exc:
        return json_error(400, str(exc))
    store.set_daemon_field("score_goal_default", value)
    return json_response({"enabled": value})


async def h_role_workflows(request: web.Request) -> web.Response:
    """Per-role overrides of the workflow the session pickers auto-select
    (``daemon.role_workflows``), read live from the config file."""
    try:
        return json_response({"role_workflows": store.role_workflows()})
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_role_workflows_set(request: web.Request) -> web.Response:
    """Set one role's auto-selected workflow, from the Settings page.

    Body ``{"role": <role>, "workflow": <value>}``: a workflow name,
    ``v2:<name>``, ``-`` for no auto-pick, or ``""``/null to drop the
    override and let the workflows' own ``default_role`` decide again. The
    workflow is not checked against a directory's list: which workflows
    exist depends on where a session stands, so a picker applies an
    override only where it is declared and falls back elsewhere.
    """
    body = await _json_body(request)
    try:
        role = mesh_roles._check_name(body.get("role"), "role")
    except mesh_roles.RoleError as exc:
        return json_error(400, str(exc))
    workflow = body.get("workflow")
    if workflow is not None and not isinstance(workflow, str):
        return json_error(400, "'workflow' must be a string or null")
    workflow = (workflow or "").strip()
    if workflow and (any(c.isspace() for c in workflow) or len(workflow) > 200):
        return json_error(400, f"invalid workflow value {workflow!r}")
    try:
        store.set_role_workflow(role, workflow or None)
        return json_response({"role_workflows": store.role_workflows()})
    except store.StoreError as exc:
        return json_error(500, str(exc))


async def h_session_score_goal(request: web.Request) -> web.Response:
    return json_response(score_goal.view(_session(request).sdef))


def _session_reminder_service(request: web.Request):
    service = request.app.get("session_reminder")
    if service is None:
        return None, json_error(503, "this daemon runs no session reminder service")
    return service, None


async def h_session_reminder(request: web.Request) -> web.Response:
    """The attached header's session-level reminder state."""
    session = _session(request)
    if session.exited:
        return json_error(409, f"session {session.sdef.name!r} has exited")
    service, err = _session_reminder_service(request)
    if err:
        return err
    return json_response(service.status(session.sdef.name))


async def h_session_reminder_set(request: web.Request) -> web.Response:
    """Pause or resume every repeating session reminder source for one session."""
    session = _session(request)
    if session.exited:
        return json_error(409, f"session {session.sdef.name!r} has exited")
    body = await _json_body(request)
    if "paused" not in body:
        return json_error(400, "missing 'paused' boolean")
    if not isinstance(body["paused"], bool):
        return json_error(400, "'paused' must be a boolean")
    service, err = _session_reminder_service(request)
    if err:
        return err
    paused = service.set_paused(session.sdef.name, body["paused"])
    return json_response({**service.status(session.sdef.name), "paused": paused})


async def h_session_reminder_skip(request: web.Request) -> web.Response:
    """Re-arm the current session's active repeating reminder sources."""
    session = _session(request)
    if session.exited:
        return json_error(409, f"session {session.sdef.name!r} has exited")
    service, err = _session_reminder_service(request)
    if err:
        return err
    sources = service.skip_session(session.sdef.name)
    return json_response(
        {
            **service.status(session.sdef.name),
            "skipped": bool(sources),
            "sources": sources,
        }
    )


async def h_session_reminder_note(request: web.Request) -> web.Response:
    """Set (or, with an empty value, clear) a session's temporary
    instructions (claunch-ozyje, :attr:`SessionDef.reminder_note`).

    Every session reminder delivered into the session carries the text as
    its last section until it is cleared. Refused on an exited session, like
    the other reminder levers: nothing would be delivered there.
    """
    manager: SessionManager = request.app["manager"]
    body = await _json_body(request)
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        return json_error(400, "'note' must be text, or null to clear it")
    session = _session(request)
    if session.exited:
        return json_error(409, f"session {session.sdef.name!r} has exited")
    try:
        session = manager.set_reminder_note(session.sdef.name, note or "")
    except ValueError as exc:
        return json_error(400, str(exc))
    return json_response(session.info())


async def _stats_call(app: web.Application, request: dict):
    """``(result, reader)`` for one stats request: answered by the stats
    worker process, or -- when it cannot answer -- read in a thread here.
    ``reader`` says which, so the page and a probe can tell."""
    worker = app.get("stats_worker")
    request = {**request, "offset": statsworker.zone_offset()}
    if worker is not None:
        try:
            return await worker.call(request), "worker"
        except statsworker.WorkerUnavailable as exc:
            log.warning("stats: %s; reading in the daemon", exc)
    return await asyncio.to_thread(statsworker.handle, request), "thread"


async def h_session_stats(request: web.Request) -> web.Response:
    """One session's usage over time and the origin of its input, for the
    dashboard's Stats page (``?unit=hour|day|week``, default day). See
    :mod:`sessionstats` for what each figure means and how it is estimated;
    the reading runs in the stats worker process (:mod:`statsworker`)."""
    manager: SessionManager = request.app["manager"]
    session = manager.get(request.match_info["name"])
    unit = request.query.get("unit", "day")
    if unit not in sessionstats.UNITS:
        return json_error(400, f"unit must be one of: {', '.join(sessionstats.UNITS)}")
    sdef = getattr(session, "sdef", None)
    head, path = await asyncio.to_thread(sessionstats.locate, sdef)
    try:
        reading, reader = await _stats_call(request.app, {
            "op": "read", "head": head,
            "path": str(path) if path is not None else None, "unit": unit})
    except statsworker.WorkerError as exc:
        return json_error(500, f"reading the transcript failed: {exc}")
    return json_response({**reading, "reader": reader})


async def h_session_token_series(request: web.Request) -> web.Response:
    """The terminal overlay's chart: the context size of each request (fresh
    input, cache read and cache write) in request order, with the compaction
    times (``?window=cap|full``, default ``cap`` = the last 200 requests;
    the overlay's hover view asks for ``full``; ``?points=`` bounds the number
    of points, past which consecutive requests are grouped) and the times the
    session swapped its profile's token for a borrowed one or back
    (``swaps``). Each point also carries its request's ``output`` tokens (not
    drawn; the overlay prices the request with them) and ``totals`` sums the
    four components over the window's requests. See
    :func:`sessionstats.series`."""
    manager: SessionManager = request.app["manager"]
    session = manager.get(request.match_info["name"])
    window = request.query.get("window", "cap")
    if window not in sessionstats.SERIES_WINDOWS:
        return json_error(400, f"window must be one of: {', '.join(sessionstats.SERIES_WINDOWS)}")
    try:
        points = int(request.query.get("points", sessionstats.SERIES_POINTS))
    except ValueError:
        return json_error(400, "points must be an integer")
    sdef = getattr(session, "sdef", None)
    head, path = await asyncio.to_thread(sessionstats.locate, sdef)
    try:
        reading, reader = await _stats_call(request.app, {
            "op": "series", "head": head,
            "path": str(path) if path is not None else None,
            "window": window, "points": points})
    except statsworker.WorkerError as exc:
        return json_error(500, f"reading the transcript failed: {exc}")
    if reading.get("points"):
        # The daemon's own event history, not the transcript: the transcript
        # does not say which account answered a request.
        events = getattr(manager, "events", None)
        reading["swaps"] = sessionstats.swap_marks(
            events.rows(session) if events is not None else [],
            getattr(sdef, "profile", "") or "",
            reading.get("start") or 0, reading.get("until") or 0)
    if reading.get("points"):
        reading["limits"] = await asyncio.to_thread(
            lambda: ctxsize.series_limits(sdef, ctxsize.for_session(sdef)))
    return json_response({**reading, "reader": reader})


def _stats_overview(manager: "SessionManager", window: str,
                    include_ended: bool, ledger, transcripts=None,
                    include_killed=None, include_archived=None,
                    prices=None, currency: str = "$") -> dict:
    """The overview payload, built off the event loop.

    ``Session.info()`` would carry a definition, a briefing and an environment
    for every session the machine has ever run; :func:`statsboard.session_meta`
    keeps only what a row draws. Both this and the ledger read run in a
    thread: the first ledger read parses the whole metering directory, and a
    parse on the loop is the cost claunch-3r94d took the transcript reading off
    the loop for. The transcript reading for OAuth sessions runs in this same
    thread for that reason.

    ``prices`` is the Settings price table for the model rows' estimates
    (``daemon.model_prices``; see :mod:`statsboard.estimate_cost`).
    """
    events = getattr(manager, "events", None)
    metas = [statsboard.session_meta(s, events) for s in manager.list()]
    extra = {}
    if include_killed is not None:
        extra["include_killed"] = include_killed
    if include_archived is not None:
        extra["include_archived"] = include_archived
    return statsboard.overview(window=window, include_ended=include_ended,
                               sessions=metas, ledger=ledger,
                               transcripts=transcripts,
                               prices=prices, currency=currency, **extra)


async def h_stats_overview(request: web.Request) -> web.Response:
    """Several sessions' usage over one window, for the Stats page's
    overview (``?window=today|week|month``, and ``?ended=1`` to include the
    killed and archived sessions the page leaves out by default).

    The figures come from the metering ledger, one line per forwarded API
    request -- not from reading every transcript, which is what the
    single-session route does and what a fleet-wide table cannot afford. A
    session on an OAuth route writes no ledger line; its window figures are
    read from its own transcript (the call the detail panel makes) and marked
    ``source: "transcript"``, or reported as ``source: "none"`` with no figure
    rather than a zero when there is no transcript to read. See
    :mod:`statsboard` for what each field means.

    ``models``/``estimate`` split the window's tokens one provider's model at
    a time and price each row from Settings → Model prices (read live; the
    same table ``/api/model-prices`` serves)."""
    manager: SessionManager = request.app["manager"]
    window = request.query.get("window", "today")
    if window not in statsboard.WINDOWS:
        return json_error(
            400, f"window must be one of: {', '.join(statsboard.WINDOWS)}")
    # `killed` and `archived` are the page's two boxes; `ended` (the older
    # spelling) asks for both, and a request that names neither leaves both
    # out -- what the page showed before the boxes were split.
    def _flag(name):
        raw = request.query.get(name)
        return None if raw is None else raw in ("1", "true", "yes")

    include_ended = request.query.get("ended", "0") in ("1", "true", "yes")
    include_killed = _flag("killed")
    include_archived = _flag("archived")
    ledger = request.app.get("stats_ledger")
    if ledger is None:
        ledger = statsboard.Ledger()
    transcripts = request.app.get("stats_transcripts")
    if transcripts is None:
        transcripts = statsboard.Transcripts()
    # The price table is read live from the config file, as the dashboard's
    # own cost estimate does (Settings → Model prices). A read failure leaves
    # every model row unpriced instead of taking the page down with it.
    try:
        table = _model_prices()
        prices, currency = table["prices"], table["currency"]
    except Exception:  # noqa: BLE001 - the overview must outlive a bad table
        log.warning("stats overview: reading the price table failed", exc_info=True)
        prices, currency = {}, "$"
    try:
        payload = await asyncio.to_thread(
            _stats_overview, manager, window, include_ended, ledger, transcripts,
            include_killed, include_archived, prices, currency)
    except Exception as exc:  # noqa: BLE001 - one ledger read must not 500 the page
        log.warning("stats overview: %s", exc, exc_info=True)
        return json_error(500, f"reading the usage ledger failed: {exc}")
    return json_response(payload)


async def h_stats_llm_usage(request: web.Request) -> web.Response:
    """The daemon's own LLM calls over one window -- briefing, observer,
    search embedding/rerank, Jev -- for the Stats page's section beside the
    session overview (``?window=today|week|month``, ``?provider=`` and
    ``?session=`` to narrow it). These calls never reach the routing shim, so
    the metering ledger the overview reads does not hold them; they are kept
    in :mod:`llm_usage`'s own ledger (claunch-60y0d)."""
    window = request.query.get("window", "today")
    if window not in llm_usage.WINDOWS:
        return json_error(
            400, f"window must be one of: {', '.join(llm_usage.WINDOWS)}")
    try:
        table = _model_prices()
        payload = await asyncio.to_thread(
            llm_usage.overview, window,
            provider=request.query.get("provider", ""),
            session=request.query.get("session", ""),
            prices=table["prices"], currency=table["currency"])
    except Exception as exc:  # noqa: BLE001 - one ledger read must not 500 the page
        log.warning("stats llm usage: %s", exc, exc_info=True)
        return json_error(500, f"reading the daemon LLM ledger failed: {exc}")
    return json_response(payload)


#: How many sessions one delivery-statistics call reads transcripts for.
DELIVERY_STATS_MAX_TRANSCRIPTS = 40


async def h_stats_delivery(request: web.Request) -> web.Response:
    """Delivery strategies over one window (``?window=today|week|month``):
    per configured strategy and per kind the deliveries, turns, delay median
    and p90, fallbacks and, where a transcript could be read, tokens per turn;
    and what the ``observe`` entries estimated (claunch-2ybw3.1)."""
    window = request.query.get("window", "today")
    try:
        since, until = statsboard.window_bounds(window)
    except ValueError as exc:
        return json_error(400, str(exc))
    manager = request.app["manager"]
    try:
        rows = await asyncio.to_thread(delivery_strategy.read_log, since)
        names: List[str] = []
        for r in rows:
            name = r.get("session")
            if r.get("type") == "delivery" and name and name not in names:
                names.append(name)
        items = []
        for name in names[-DELIVERY_STATS_MAX_TRANSCRIPTS:]:
            try:
                sdef = manager.get(name).sdef
            except Exception:  # noqa: BLE001 - a removed session has no transcript
                continue
            head, path = await asyncio.to_thread(sessionstats.locate, sdef)
            if path is not None:
                items.append({"head": head, "path": str(path)})
        tokens: Dict[str, list] = {}
        if items:
            try:
                found, _reader = await _stats_call(request.app, {"op": "turns", "items": items})
                tokens = {k: [tuple(t) for t in v] for k, v in (found or {}).items()}
            except statsworker.WorkerError as exc:
                log.warning("stats delivery: transcripts unreadable: %s", exc)
        out = delivery_strategy.overview(since, until=until, turn_tokens=tokens, rows=rows)
        raw = await asyncio.to_thread(lambda: store.daemon_config().get("notice_delivery"))
    except Exception as exc:  # noqa: BLE001 - one log read must not 500 the page
        log.warning("stats delivery: %s", exc, exc_info=True)
        return json_error(500, f"reading the delivery log failed: {exc}")
    out["window"] = window
    out["transcripts"] = {"read": len(tokens), "sessions": len(names),
                          "cap": DELIVERY_STATS_MAX_TRANSCRIPTS}
    out["config"] = {"notice_delivery": delivery_strategy.notice_config(),
                     "warnings": delivery_strategy.notice_warnings(raw)}
    return json_response(out)


async def h_usage_profile_series(request: web.Request) -> web.Response:
    """Locally recorded daily token counts and estimated costs by profile."""
    manager = request.app["manager"]
    ledger = request.app.get("stats_ledger") or statsboard.Ledger()
    transcripts = request.app.get("stats_transcript_bins") or statsboard.TranscriptBins()
    events = getattr(manager, "events", None)

    def build():
        metas = [statsboard.session_meta(s, events) for s in manager.list()]
        ledger.labels = dict(statsboard.provider_labels())
        ledger.refresh()
        try:
            table = _model_prices()
        except Exception:  # noqa: BLE001 - missing prices leave tokens unpriced
            table = {"prices": {}, "currency": "$"}
        return statsboard.profile_series(ledger, metas, transcripts,
                                         table["prices"], table["currency"])
    try:
        return json_response(await asyncio.to_thread(build))
    except Exception as exc:  # noqa: BLE001
        log.warning("profile usage series: %s", exc, exc_info=True)
        return json_error(500, f"reading profile usage failed: {exc}")


async def h_stats_series(request: web.Request) -> web.Response:
    """The fleet's token use over time, for the Chart page
    (``?window=24h|7d|30d|all``, and ``?project=`` and the page's
    ``killed``/``archived`` boxes to narrow it the way its rows are narrowed).

    Each point carries the four components' sums for one bucket, so drawing
    ``total / bucket_s`` as a rate and integrating over the axis gives the
    window's total -- the same reading the terminal overlay's throughput
    line gives for a single call. :meth:`statsboard.Ledger.series` chooses
    the bucket width from the window so one answer is one screen. A session
    the ledger never saw (an OAuth route) is filled from its own transcript
    through the daemon's :class:`statsboard.TranscriptBins`, which keeps the
    bins and folds only what each transcript gained since the last poll."""
    manager: SessionManager = request.app["manager"]
    window = request.query.get("window", "7d")
    if window not in statsboard.SERIES_WINDOWS:
        return json_error(
            400, f"window must be one of: {', '.join(statsboard.SERIES_WINDOWS)}")

    def _flag(name):
        raw = request.query.get(name)
        return None if raw is None else raw in ("1", "true", "yes")

    ledger = request.app.get("stats_ledger")
    if ledger is None:
        ledger = statsboard.Ledger()
    transcripts = request.app.get("stats_transcript_bins")
    if transcripts is None:
        transcripts = statsboard.TranscriptBins()
    events = getattr(manager, "events", None)
    project = str(request.query.get("project") or "").strip()

    def build() -> dict:
        metas = [statsboard.session_meta(s, events) for s in manager.list()]
        ledger.labels = dict(statsboard.provider_labels())
        ledger.refresh()
        return ledger.series(window, sessions=metas, project=project,
                             include_killed=bool(_flag("killed")),
                             include_archived=bool(_flag("archived")),
                             transcripts=transcripts)

    try:
        payload = await asyncio.to_thread(build)
    except Exception as exc:  # noqa: BLE001 - one ledger read must not 500 the page
        log.warning("stats series: %s", exc, exc_info=True)
        return json_error(500, f"reading the usage ledger failed: {exc}")
    return json_response(payload)


async def h_stats_compare(request: web.Request) -> web.Response:
    """Several sessions side by side (``?sessions=a,b,c&unit=day``): each
    one's figures and their spread across the set -- mean, median, standard
    deviation, z-score and rank per session (:mod:`statscompare`)."""
    manager: SessionManager = request.app["manager"]
    unit = request.query.get("unit", "day")
    if unit not in sessionstats.UNITS:
        return json_error(400, f"unit must be one of: {', '.join(sessionstats.UNITS)}")
    names: list = []
    for name in request.query.get("sessions", "").split(","):
        name = name.strip()
        if name and name not in names:
            names.append(name)
    if not names:
        return json_error(400, "sessions: give at least one session name")
    if len(names) > statscompare.MAX_SESSIONS:
        return json_error(
            400, f"sessions: at most {statscompare.MAX_SESSIONS} at a time")
    sdefs = [getattr(manager.get(n), "sdef", None) for n in names]
    located = await asyncio.to_thread(lambda: [sessionstats.locate(d) for d in sdefs])
    items = [{"head": head, "path": str(path) if path is not None else None}
             for head, path in located]
    try:
        result, reader = await _stats_call(
            request.app, {"op": "compare", "items": items, "unit": unit})
    except statsworker.WorkerError as exc:
        return json_error(500, f"reading the transcripts failed: {exc}")
    return json_response({**result, "reader": reader})


async def h_session_meta(request: web.Request) -> web.Response:
    """Everything known *about* one session, gathered in one call.

    A session is described by four registries that otherwise only meet in the
    operator's head: its own definition (harness, profile, role, conversation),
    the workspace its directory belongs to, the meshes it is a member of, and —
    the reason this endpoint exists — the cflow run it drives. That last link
    is exact rather than heuristic: a run is keyed by (directory, scope) and
    the scope IS the session name, so a session maps to exactly one slot, and
    the workflows startable in it are the ones declared in its directory.
    """
    manager: SessionManager = request.app["manager"]
    session = manager.get(request.match_info["name"])
    cwd = _session_cwd(session)
    # Read outside ``describe``: the profile facts are shared by every
    # request, and the worker below only needs the object.
    facts = request.app["profile_facts"]

    def describe() -> dict:
        # In a worker, like the children view: the transcript tail, the
        # profile and credential check, the run state (journal included) and
        # the workflow files are all reads, and the detail panel polls this
        # every two seconds. Inline it was 80ms of loop per poll, at p90.
        info = ctxsize.attach(session)
        info["prs"] = session_prs.for_session(cwd, session.sdef.name)
        metering.attach(info, live=metering.live_index())
        tokenusage.attach(info, getattr(session, "sdef", None))
        # A model id the harness registry cannot read back into one of its
        # aliases. Reconciliation deliberately leaves the saved model alone in
        # that case rather than guess, so the disagreement would otherwise be
        # invisible; here it is, next to the lever that resolves it
        # (POST /api/sessions/<name>/model).
        unmapped = getattr(session, "unmapped_model_id", None)
        if unmapped:
            info["unmapped_model_id"] = unmapped
        harness = facts.harness(info.get("harness") or "")
        borrowed_auth = None
        if info.get("borrow") and info.get("profile"):
            # Live for this one pair -- the rail must go red on the next poll
            # when a lender's credential is replaced or expires -- but the
            # config document behind the verdict comes from the daemon's
            # profile facts instead of being re-parsed per poll
            # (claunch-89eom).
            borrowed_auth = facts.borrow_validation(
                info["profile"], info["borrow"],
                harness_name=info.get("harness") or "",
            )
        # Containment, not equality: a session launched with `--worktree`
        # sits in `<repo>/.claude/worktrees/<name>`, which is the workspace
        # the user vouched for with another branch checked out -- not a
        # directory nobody approved. Matching only the exact path reported
        # those as workspace-less, which is the one thing the registry exists
        # to make impossible.
        workspace = workspaces.owning(cwd) if cwd else None
        within = workspaces.subpath(workspace, cwd) if workspace else ""
        role = None
        if info.get("role"):
            roleset = mesh_roles.resolve()
            entry = roleset.roles.get(info["role"])
            if entry:
                role = {"name": entry.name, "stance": entry.stance}
        out = {
            "session": info,
            "harness": harness.to_dict() if harness else None,
            # A live, secret-free validation rather than a creation-time
            # snapshot: deleting/expiring the lender's credential must turn
            # the detail rail red on its next poll, without restarting or
            # exposing the value.
            "borrowed_auth": borrowed_auth,
            "workspace": workspace.to_dict() if workspace else None,
            # Empty when the session is at the workspace root, which is the
            # usual case; the worktree's own directory name when it is not.
            "workspace_subpath": within,
            "role": role,
            "cflow": None,
            "cflow2": None,
            "workflows": [],
        }
        if cwd:
            out["cflow"] = _clip_journal(_cflow_entry(manager, cwd, info["name"]))
            out["workflows"] = _startable_all(cwd)
            # The v2 run this session drives, if any: its own slot
            # (.cflow2/runs/<name>/), read beside the v1 one.
            out["cflow2"] = cflow2_web.run_summary(cwd, info["name"])
        return out

    async def commits():
        # In a thread: this is a git walk over every ref, and the detail
        # panel polls. A pathological repository must cost this response,
        # never the whole daemon's loop.
        if not cwd:
            return None
        return session_commits.summary(
            await asyncio.to_thread(session_commits.for_session, cwd, session.sdef.name)
        )

    # The three slow reads do not depend on each other, so they run side by
    # side: the response waits for the slowest of them, not their sum
    # (claunch-74t39). The board's listing may be one poll old -- the panel
    # polls past its cache, and waiting on a ``br`` fork of the whole board
    # was most of a poll's time.
    body, beads_view, commit_summary = await asyncio.gather(
        asyncio.to_thread(describe),
        request.app["beads"].session_view(session, stale_ok=True),
        commits(),
    )
    info = body["session"]
    prog = manager.progress.get(info.get("name") or "")
    if prog:
        info["progress"] = prog
    # Same branch the rail row carries, so the detail panel's head and the
    # Details list need no second guess. On the loop: a miss schedules its
    # git read there (see _read_branch_later).
    info["branch"] = _branch_of(cwd)
    name = info["name"]
    body.update({
        "meshes": request.app["mesh"].meshes_for_session(name),
        "queued": _session_queued(request, session),
        # The board's slice for this session: the issue it is for and every
        # issue that names it (see beads.match). Keyed by repository, not by
        # session — one board per repo, reached from any worktree.
        "beads": beads_view,
        # What this session actually committed, read back off the
        # ``Claunch-Session`` trailers rather than kept in a registry (see
        # :mod:`claude_launcher.session_commits`). It belongs beside the
        # round report for the same reason the report exists: the terminal
        # closes, and then the commits are the only thing left that says what
        # the round did.
        #
        # ``None`` until a directory is known, and it stays ``None`` for a
        # session that has none — deliberately, because the alternative is a
        # lie. An empty summary here would reach the panel as "this session
        # committed nothing", which is a claim about the SESSION; what is
        # actually true is that there was no repository to look in. The panel
        # draws nothing for ``None`` and says so for ``[]``, and those are the
        # two different facts.
        "commits": commit_summary,
        # The pending merge/handoff on this session, if any — the detail
        # panel's Hand off box reads it to show the request and its cancel.
        "handoff": request.app["handoff"].state(name),
        # The cflow runs this session watches. The card draws the same rows
        # off the rail poll; the panel draws them whole here.
        "watch": _watch_rows(name),
    })
    return json_response(body)


def _session_queued(request: web.Request, session) -> dict:
    """The session's delivery backlog, with the reason it is still a backlog.

    ``messages`` is what the mesh has accepted for this session but not yet
    typed into its terminal (see :meth:`MeshManager.queued_for_session`), and
    ``reason`` is why the worker is holding them, derived from the SAME two
    signals the worker's own gate reads (status and the keyboard) so the
    banner drawn from this cannot claim a hold the daemon is not applying:

    * ``exited``   — nobody to type into; held until the session respawns.
    * ``hold``     — a person pinned this session shut (``hold`` below, set
      via :func:`h_session_hold`). Ahead of ``busy`` and ``keyboard`` because
      the gate reads it first, and unlike them it does not time out: the
      others give up after ``busy_hold`` and type in anyway, which is the
      right ending for a guess drawn from timing and the wrong one for a
      decision somebody made.
    * ``busy``     — mid-turn (or still starting); held until it goes idle.
    * ``keyboard`` — the screen is idle but someone is typing here (the web
      terminal or an attach). This is the hold a human causes *themselves*
      by keeping focus in the terminal they are waiting on, which is why it
      is told apart from ``busy`` rather than folded into it.
      ``draft_open`` sharpens it into the two very different waits it covers:
      with a draft, the hold ends when they send or clear the line they are
      writing (their Enter, not a timer); without one it ends a few seconds
      after the last keystroke. A banner that told someone to "leave the
      keyboard alone" while their own half-written line is what holds the
      message would be advice that never comes true.
    * ``paced``    — nothing about the SESSION is holding it: the mesh is,
      because it typed a block into this terminal less than ``min_gap`` ago
      (mesh policy ``backpressure.min_gap``). Last of the automatic holds
      because that is where the delivery gate puts it — it is the one that
      still binds after ``busy_hold`` has given up and decided to interrupt
      a running turn, and it is what turns a burst of arrivals into one
      later block instead of three interruptions.
    * ``settling`` — nothing is holding it; the next worker tick delivers.

    The raw signals ride along so a client can sharpen the wording (the web
    UI says "your typing" when its own keystrokes are recent), and
    ``busy_hold`` says when a busy/keyboard hold gives up and types anyway.

    ``backpressure`` is the other half of the same subject and does not fit
    the ladder, because it is about the DOOR rather than the hold: a member
    at ``inbox_max`` is no longer accepting mail at all, and its senders are
    being turned away with a retry-after (see
    :meth:`MeshManager.backpressure_for_session`). That is invisible from
    everything above — the backlog stops growing, which looks exactly like
    calm — so it is reported as its own object, with who has been refused
    and how recently.

    ``reason`` stays null while the backlog is empty — there is no backlog to
    explain — but ``state`` is always filled in, and that is the difference
    the header chip needed: "nothing is queued *and* the next message would
    go straight in" and "nothing is queued *yet*, because I have this session
    pinned shut" are the same empty list and opposite situations. ``state``
    is what ``reason`` would be if a message arrived this instant, so a
    reader can see the hold before it has cost them anything.
    """
    mm = _mesh_mgr(request)
    messages = mm.queued_for_session(session.sdef.name)
    status = session.status()
    keyboard = session.keyboard_busy()
    draft = session.draft_open()
    hold = session.delivery_held()
    bp = mm.backpressure_for_session(session.sdef.name)
    # One ladder, walked in the delivery gate's own order (see
    # :meth:`MeshManager._deliver_to`), so the banner can never name a hold
    # the daemon is not applying — or miss the one it is.
    if session.exited:
        state = "exited"
    elif hold:
        state = "hold"
    elif status != STATUS_IDLE:
        state = "busy"
    elif keyboard:
        state = "keyboard"
    elif bp.get("paced_for"):
        state = "paced"
    else:
        state = "settling"
    return {
        "messages": messages,
        "status": status,
        "keyboard_busy": keyboard,
        "draft_open": draft,
        "hold": hold,
        "state": state,
        "reason": state if messages else None,
        "busy_hold": mm.busy_hold,
        "backpressure": bp,
    }


async def h_session_queued(request: web.Request) -> web.Response:
    """What the daemon is holding FOR this session: messages accepted into a
    mesh log, addressed to one of its handles, and not yet typed into its
    terminal. Polled by the terminal page's banner, which exists to answer
    the operator staring at a quiet terminal wondering where their message
    went — most often: it is held because their own focus keeps the keyboard
    busy. The same payload rides inside ``/meta`` for the detail panel."""
    return json_response(_session_queued(request, _session(request)))


async def h_session_window(request: web.Request) -> web.Response:
    """The measurement window as it concerns this session (claunch-bwzkt):
    the grant it holds (elapsed, and the remaining time the kept history
    suggests), the place it waits in the queue and the rule that keeps it
    there, and the machine's load in a few numbers. Polled by the terminal
    header's window strip; a read, like ``GET /api/window``."""
    session = _session(request)
    return json_response(request.app["window"].session_view(session.sdef.name))


async def h_session_timers(request: web.Request) -> web.Response:
    """Every countdown this session waits on, soonest first (claunch-7dzae):
    a cflow v2 choice held until its interval window opens, a v2 wait, a
    loop pause, an ask deadline -- whatever the providers registered in
    ``session_timers`` report. Polled by the terminal's timer line
    (#term-timers); a read."""
    session = _session(request)
    data = await asyncio.to_thread(
        session_timers.collect, session.sdef.name, _session_cwd(session), app=request.app)
    return json_response(data)


async def h_session_timer_add(request: web.Request) -> web.Response:
    """Create a report timer for this session (daemon/agent_timers.py).

    The daemon's clock owns it from here: it fires ``times`` times, one
    ``every`` seconds apart, typing ``message`` into the session and waking
    it if it is held or paused. The ``timer`` MCP tool
    (claude_launcher/timer_mcp.py) is the caller this route exists for.
    """
    session = _session(request)
    body = await _json_body(request)
    try:
        record = agent_timers.add(
            session.sdef.name,
            every=body.get("every"),
            times=body.get("times"),
            message=body.get("message"),
            by=str(body.get("by") or session.sdef.name),
        )
    except ValueError as exc:
        return json_error(400, str(exc))
    return json_response(
        {"session": session.sdef.name, "timer": record}, status=201)


async def h_session_restart_wait_add(request: web.Request) -> web.Response:
    """Register this session's wait for a daemon restart (claunch-2ybw3.4).

    Answers what the ``await_daemon_restart`` MCP tool needs before it waits:
    which daemon this is (``boot_id`` -- a different one answering later is
    the restart), how long to wait, and whether the call can outlive a
    restart at all (``supported``, :func:`restart_wait.kept`). When it
    cannot, nothing is recorded and the tool returns at once. Otherwise the
    marker written here is what keeps the next daemon's resume nudge from
    typing the same news into a session that already has it as a tool result.
    This route starts no restart: that stays the user's command.
    """
    session = _session(request)
    name = session.sdef.name
    body = await _json_body(request)
    try:
        timeout = restart_wait.timeout_from(body.get("timeout"))
    except ValueError as exc:
        return json_error(400, str(exc))
    out = {
        "session": name,
        "boot_id": request.app["boot_id"],
        "started_at": request.app["started_wall"],
        "timeout": timeout,
    }
    supported, reason = restart_wait.kept(session)
    if not supported:
        return json_response({**out, "supported": False, "reason": reason})
    record = await asyncio.to_thread(
        restart_wait.register, name, timeout=timeout, boot_id=request.app["boot_id"],
    )
    return json_response({**out, "supported": True, "deadline": record["deadline"]},
                         status=201)


async def h_session_restart_wait_clear(request: web.Request) -> web.Response:
    """Drop this session's restart wait: its call timed out or was cancelled."""
    session = _session(request)
    cleared = await asyncio.to_thread(restart_wait.clear, session.sdef.name)
    return json_response({"session": session.sdef.name, "cleared": cleared})


async def h_session_procs(request: web.Request) -> web.Response:
    """The processes the daemon started for this session (a restart
    command) that are still running, with what they started -- the
    terminal's process line (#term-procs) polls it (claunch-ihwel)."""
    session = _session(request)
    found = session_procs.tracker()
    await asyncio.to_thread(found.refresh)
    return json_response({"session": session.sdef.name,
                          "procs": found.listing(session.sdef.name)})


def delayed_sweep_queue():
    """The delayed sweep queue this daemon's jobs live in (claunch-h1gi4).

    Built per call rather than cached: ``Queue`` opens the database lazily and
    closes it again, and its path follows the launcher home, which a test can
    move under the daemon. The clock's own instance is not reachable from
    here, and it does not need to be -- the queue file is the shared state."""
    from ..delayed_sweep import Queue

    return Queue()


async def h_session_sweeps(request: web.Request) -> web.Response:
    """This session's delayed-sweep jobs that have not reached a verdict
    (claunch-h1gi4): the merges it enqueued and the runner the daemon
    started for each. The terminal's sweep line (#term-sweeps) polls it.
    A read, like ``GET /api/sessions/<name>/procs``."""
    session = _session(request)
    name = session.sdef.name
    rows = await asyncio.to_thread(delayed_sweep_queue().for_session, name)
    return json_response({"session": name, "sweeps": rows})


async def h_session_sweep_stop(request: web.Request) -> web.Response:
    """End one of this session's sweeps: cancel the queue row, then stop its
    runner and the pytest tree under it (claunch-h1gi4).

    Only a job this session owns is touched -- any other job, or one that
    already reached a verdict, is refused, so this route cannot end another
    session's sweep or rewrite a result. ``delayed-sweep cancel`` alone is
    not this: it deliberately leaves a running runner to finish.
    """
    session = _session(request)
    job = request.match_info["job"]
    body = {}
    if request.can_read_body:
        body = await request.json() if request.content_type == "application/json" else {}
    reason = str((body or {}).get("reason") or "").strip()
    try:
        result = await asyncio.to_thread(
            delayed_sweep_queue().stop, session.sdef.name, job, reason)
    except LookupError as exc:
        return json_error(404, str(exc))
    except ValueError as exc:
        return json_error(409, str(exc))
    return json_response({"session": session.sdef.name, **result,
                          "sweeps": await asyncio.to_thread(
                              delayed_sweep_queue().for_session, session.sdef.name)})


async def h_session_rail_commits(request: web.Request) -> web.Response:
    """Every stamped commit of this session, in the shape of the list's
    ``rail_commits`` (session_commits.rail) with nothing left over: the card
    the reader selected unfolds its ``+N`` with it (claunch-7myrv). The list
    poll keeps carrying the newest few, so its size does not grow with the
    session's history. ``rail_commits`` is ``None`` when nothing was found,
    for the reason the list leaves the field out."""
    session = _session(request)
    name = session.sdef.name

    def read():
        # Each from where the list reads it, so a chip's PR frame does not
        # change when the card is selected: the PRs off the run store of the
        # directory the session was started in, the commits off the worktree
        # it moved into, else that same directory.
        home = _session_cwd(session)
        cwd = work_checkout.of(session.sdef) or home
        found = session_commits.rail(
            cwd, name, session_prs.for_session(home, name), everything=True)
        rail_superseded.mark(name, functools.partial(
            session_commits.rail_superseded, cwd, name, found))
        return found

    from . import work_location
    try:
        chips = await asyncio.to_thread(read)
    except work_location.WorkLocationError as exc:
        return json_error(409, f"work location cannot be used: {exc}")
    return json_response({"session": name, "rail_commits": chips})


async def h_session_proc_kill(request: web.Request) -> web.Response:
    """End one of this session's tracked processes and everything under it.
    Only a pid the tracker holds for this session is signalled: any other
    is 404, so this route cannot be used to stop an arbitrary process."""
    session = _session(request)
    try:
        pid = int(request.match_info["pid"])
    except ValueError:
        return json_error(400, "pid must be an integer")
    found = session_procs.tracker()
    try:
        killed = await asyncio.to_thread(found.kill, session.sdef.name, pid)
    except session_procs.NotAMember as exc:
        return json_error(404, str(exc))
    return json_response({"session": session.sdef.name, "killed": killed,
                          "procs": found.listing(session.sdef.name)})


async def h_session_queued_flush(request: web.Request) -> web.Response:
    """Deliver this session's held backlog now, because a human said so.

    The button beside the banner :func:`h_session_queued` feeds, and the
    ``claunch deliver-now`` command. It drops every hold a person is in a
    position to overrule (see :meth:`MeshManager.flush_session`): the pinned
    hold, the idle-gate, and the keyboard holds inside
    :meth:`Session.deliver`, where an unsent line is submitted ahead of the
    delivery instead of refusing it. The operator has decided that
    interleaving with the running turn is fine, which is a judgement the
    daemon is not in a position to make on its own — and the one wait that
    survives, a TUI whose input has not come up, is not that judgement but
    the difference between delivering and typing into nothing.

    Answers with the flush result *and* the re-read backlog, so a caller can
    render the truth after the attempt in one round trip instead of racing
    its own poll. ``flushed: 0`` is a real outcome, not an error: a session
    that has exited, or whose terminal is not yet able to take a paste, keeps
    its backlog and says so.
    """
    session = _session(request)
    result = await _mesh_mgr(request).flush_session(session.sdef.name)
    return json_response(
        {**result, "queued": _session_queued(request, session)}
    )


async def h_session_queued_discard(request: web.Request) -> web.Response:
    """Delete one held message from this session's backlog, because a human
    said so: the per-row delete in the queued strip, the opposite answer to
    :func:`h_session_queued_flush`. The message is never typed into this
    terminal (see :meth:`MeshManager.discard_queued`); the mesh log and every
    other recipient are left alone.

    ``?mesh=`` and ``?handle=`` narrow the match to the row the button was
    on. An id that is not queued for this session right now -- already
    delivered, or never addressed here -- is a 400, not a silent success.
    Answers with the deletion *and* the re-read backlog, like the flush, so
    the strip redraws from one round trip.
    """
    session = _session(request)
    result = _mesh_mgr(request).discard_queued(
        session.sdef.name,
        request.match_info["id"],
        mesh_name=request.query.get("mesh") or None,
        handle=request.query.get("handle") or None,
    )
    return json_response(
        {**result, "queued": _session_queued(request, session)}
    )


async def h_session_hold(request: web.Request) -> web.Response:
    """Pin this session shut, or let it go again, because a person said so.

    The other half of :func:`h_session_queued_flush`, and its opposite: that
    one is "type it in now, I know what is running", this one is "type
    nothing in here until I say". Both exist for the same reason — the daemon
    guesses from status and keystroke timing whether a moment is a good one,
    and a guess is all it can do. Flush overrules a guess that is too
    cautious; hold covers the one that is too eager, the case the timing
    signals cannot see at all: somebody reading the scrollback, or thinking
    with their hands off the keys, where nothing on the wire says "not now"
    and every automatic hold has already lapsed.

    ``{"hold": true|false}``; omitting the field toggles, so the button in
    the header needs no read-then-write race. Answers with the re-read
    backlog so the caller renders the truth after the change in one trip.

    Nothing is dropped: held messages stay in their mesh log with the
    recipient's cursor where it was, and resuming types in the backlog that
    built up. Nothing is *promised* either — resume returns the session to
    the ordinary gate, so a message still waits out a running turn.

    The new state is written to the session records here rather than left for
    the next shutdown to save. A daemon that is killed, crashes, or is
    restarted by an installer never reaches its orderly ``persist()``, and
    those are exactly the restarts a person did not schedule — the ones after
    which a silently released hold is discovered by a message landing in a
    terminal that was supposed to be shut.
    """
    manager: SessionManager = request.app["manager"]
    session = _session(request)
    body = await _json_body(request)
    want = body.get("hold")
    held = session.set_delivery_hold(
        not session.delivery_held() if want is None else bool(want)
    )
    manager.persist()
    return json_response(
        {"hold": held, "queued": _session_queued(request, session)}
    )


async def h_session_mcp_ready(request: web.Request) -> web.Response:
    """``claunch mcp`` of this session finished its handshake (claunch-xixag).

    The opening of a session with MCP servers waits for it
    (:mod:`mcp_ready`); recording it twice is harmless.
    """
    session = _session(request)
    session.note_mcp_ready()
    return json_response({"ready": True})


def _mesh_holds(request: web.Request, name: str) -> List[dict]:
    """The local mesh rows that still name session ``name``.

    Dropping a record one of these names leaves a member pointing at nothing:
    it reads ``missing`` in the roster, it cannot be respawned because respawn
    reads the record that was just deleted, and — because a member's lineage is
    derived from the live session tree rather than stored — the spawn edge that
    said who it worked for silently disappears from the topology. The mesh has
    no way back from that state on its own; only an operator's ``×`` clears it.

    So the record and the row are kept together, and this is the test that
    keeps them so. It is asked here rather than in :class:`SessionManager`
    because the manager knows nothing of meshes, and locally rather than of the
    authority because it must always be answerable — on a mirror, removing a
    member is a call to another daemon that may be unreachable, and a guard
    that can time out is a guard that gets skipped.
    """
    return request.app["mesh"].meshes_for_session(name)


def _mesh_holds_error(name: str, held: List[dict]) -> str:
    where = ", ".join(
        f"{h['mesh']} (as {h['handle']})"
        + (f" — leave failed: {h['error']}" if h.get("error") else "")
        for h in held
    )
    return (
        f"{name!r} is still a mesh member — {where}. Dropping its record now "
        "would leave that row naming a session nobody can respawn or reach. "
        "Remove it from the mesh first (the roster's ×, or claunch mesh "
        "leave), then clear the record — or force the delete to do both "
        "at once."
    )


async def _leave_meshes(mesh_mgr, held: List[dict]) -> List[dict]:
    """The force path's answer to :func:`_mesh_holds`: release each row
    instead of honouring it, with :meth:`MeshManager.leave` — the same call
    the roster's × makes, so everything that × keeps consistent (cursors,
    write-offs, member edges, guest fan-out) stays consistent here.

    Returns the rows that would NOT release, each carrying the refusal as
    ``error``. Leave is not guaranteed: on a mirror it is a call to the
    primary, which may be unreachable — and a session held by two meshes
    where only one released is still held, so the caller keeps its record.
    """
    still: List[dict] = []
    for row in held:
        try:
            await mesh_mgr.leave(row["mesh"], row["handle"])
        except Exception as exc:  # one refusal must not strand the others
            still.append({**row, "error": str(exc)})
    return still


async def h_session_kill(request: web.Request) -> web.Response:
    """Kill a running session; do nothing to one that has already exited.

    This route only ends — it never drops a record, so it is safe to repeat:
    a second kill is what a caller reaches for when the first one *looked*
    like it had not worked, and that call must not be the destructive one.
    Forgetting is the DELETE beside it, and it refuses a running session, so
    the two verbs cannot be reached through each other.

    On an exited session the reply says ``already_exited`` rather than being
    silent: a caller that asks twice deserves to know the second ask changed
    nothing, or it will keep asking.

    A *paused* record is the one exited state a kill still changes: the
    process is already gone, but the record is filed as a temporary stop.
    Killing it clears the marker (:meth:`SessionManager.unpause`) so it reads
    as killed and leaves the bulk resume's set; the reply carries
    ``unpaused: true`` beside ``already_exited``.

    ``?force=1`` is SIGKILL, as it always was, and means nothing on an exited
    session — there is nothing left for it to carry. The mesh is untouched
    either way: a member row is *meant* to outlive the terminal, reading
    ``exited``.
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    force = request.query.get("force") in ("1", "true")
    session = manager.get(name)  # ManagerError -> 400, as it always did
    by = actors.from_request(request)
    # An agent's kill of another session waits for a person (claunch-5aysr).
    if kill_gate.is_gated(by, name):
        refusal = kill_gate.quick_fork_refusal(session)
        if refusal:
            return json_error(403, refusal)
        reason = str((await _json_body(request)).get("reason") or "")
        gated = await _gated_kill(request, session, by, force=force,
                                  route="kill", reason=reason)
        if gated is not None:
            return gated
    if session.exited:
        unpaused = manager.unpause(name, by=by)
        # A held record is filed as killed the same way, and the exit hooks
        # the hold put off run now (SessionManager.unhold).
        unheld = manager.unhold(name, by=by)
        body = {**session.info(), "already_exited": True}
        if unpaused:
            body["unpaused"] = True
        if unheld:
            body["unheld"] = True
        return json_response(body)
    if await _winding_down(request, session, force=force, by=by):
        return json_response({**session.info(), "winding_down": True})
    session = manager.kill(name, force=force, by=by)
    return json_response(session.info())


async def h_session_pause(request: web.Request) -> web.Response:
    """Pause a running session: :func:`h_session_kill` with the record marked
    ``paused_at``, and without the wind-down.

    The process side is a kill — the program is terminated, the record
    stays and stays respawnable, the mesh row outlives the terminal. What
    differs is what the record says afterwards: *paused*, a temporary stop
    the operator means to undo, which the rail files apart from the killed
    and the bulk resume brings back as a set. No wind-down because the
    reason to pause is a session misbehaving — looping, racing another on
    the same checkout — and typing a settle-your-issues request into it is
    the thing being stopped. Its board issues are left in_progress, as a
    hold's are (claunch-ijot0): the pause is meant to be resumed. The
    ``SESSION ENDED`` sweep runs when the pause becomes an ending -- the kill
    route on the paused record, an archive or a removal
    (``SessionManager.settle_pause``).

    On an exited session the reply says ``already_exited``, as the kill
    route does; the record keeps whichever marker it has.
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    force = request.query.get("force") in ("1", "true")
    session = manager.get(name)  # ManagerError -> 400, as it always did
    if session.exited:
        return json_response({**session.info(), "already_exited": True})
    request.app["beads"].winddowns.pop(name, None)
    session = manager.pause(name, force=force, by=actors.from_request(request))
    return json_response(session.info())


async def h_session_idle_hold(request: web.Request) -> web.Response:
    """Hold a running session now (claunch-5l35i): end its program, keep the
    session. What the idle clock (``daemon/hold.py``) does on its own after
    ``hold_idle_minutes``, asked for by hand. No wind-down: nothing is ending
    for the board. 400 for a session a respawn would bring back blank.

    On an exited session the reply says ``already_exited``, as pause does.

    ``?pin=1`` (claunch-oq0a8) asks for a pinned hold: no automatic wake (a
    mesh message, a notice, an attach, the restore queue) ends it, only this
    API's ``/wake`` or a respawn; the blank-respawn refusal is skipped. An
    exited held or delayed record is pinned in place (``pinned: true``).
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    force = request.query.get("force") in ("1", "true")
    pin = request.query.get("pin") in ("1", "true")
    session = manager.get(name)
    if session.exited:
        if pin:
            session = manager.hold(name, pin=True, reason="manual",
                                   by=actors.from_request(request))
        return json_response({**session.info(), "already_exited": True,
                              "pinned": manager.hold_pinned(name)})
    session = manager.hold(name, force=force, reason="manual",
                           by=actors.from_request(request), pin=pin)
    return json_response({**session.info(), "pinned": pin})


async def h_sessions_hold_pinned(request: web.Request) -> web.Response:
    """Pinned-hold many sessions at once (claunch-oq0a8): body
    ``{"names": [...], "force": bool}``. Each name is handled as
    ``POST /api/sessions/{name}/hold?pin=1``; the reply sorts them into
    ``held`` (a running program was ended), ``pinned`` (an exited held or
    delayed record was pinned), ``skipped`` (exited without a hold: killed,
    paused, failed, archived -- nothing to hold) and ``missing``/``errors``."""
    manager: SessionManager = request.app["manager"]
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    names = body.get("names") if isinstance(body, dict) else None
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        return json_response({"error": "names: a list of session names"}, status=400)
    force = bool(body.get("force"))
    by = actors.from_request(request)
    out: Dict[str, list] = {"held": [], "pinned": [], "skipped": [],
                            "missing": [], "errors": []}
    for name in dict.fromkeys(n.strip() for n in names if n.strip()):
        try:
            session = manager.get(name)
        except ManagerError:
            out["missing"].append(name)
            continue
        try:
            was_exited = session.exited
            manager.hold(name, force=force, reason="manual", by=by, pin=True)
        except Exception as exc:  # noqa: BLE001 -- one bad record must not stop the rest
            out["errors"].append({"name": name, "error": str(exc)})
            continue
        if not was_exited:
            out["held"].append(name)
        elif manager.hold_pinned(name):
            out["pinned"].append(name)
        else:
            out["skipped"].append(name)
    return json_response(out)


async def h_session_wake(request: web.Request) -> web.Response:
    """Bring a held session back now. The manual twin of the wake an attach,
    a mesh message or a cflow notice does; anything not held is returned as
    it is (``woken: false``). A killed or paused record is the respawn
    route's, not this one's."""
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    before = manager.get(name)
    held = bool(before.exited and getattr(before, "held_at", None))
    session = await manager.wake_async(name, by="api")
    return json_response({**session.info(), "woken": held})


async def h_session_delete(request: web.Request) -> web.Response:
    """Drop the record of an exited session (operator). Never ends anything.

    The mirror of the kill route above: DELETE is forget, POST kill is end,
    and each refuses the other's job — a running session gets a 400 naming
    the kill route, because an operator who meant "end it" must not get
    "forgotten" from a command that said no such thing.

    The exited half is guarded: see :func:`_mesh_holds`. ``?force=1`` takes
    a held record off its rosters first (:func:`_leave_meshes`) and then
    drops it. One word because it is one stance — do it anyway.

    ``?children=escalate`` (the default) moves the sessions below this one up
    to its own parent, so a grandchild keeps answering to the grandparent
    instead of becoming a root nobody commands; each promoted session's mesh
    edge to that new parent is opened here, the same way the re-parent route
    opens it. ``?children=remove`` drops their records too, and is refused
    (409) while any of them is still running or is still named by a mesh row.
    The reply carries ``escalated`` or ``removed_children`` accordingly.
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    force = request.query.get("force") in ("1", "true")
    cascade = request.query.get("children") in ("remove", "cascade")
    session = manager.get(name)  # ManagerError -> 400, as it always did
    if not session.exited:
        return json_error(
            400,
            f"{name!r} is still running — DELETE only drops a record. "
            f"Kill it first (POST /api/sessions/{name}/kill).",
        )
    # A cascade drops several records, so the mesh guard is asked of every one
    # of them: the roster of a grandchild strands just as badly as the named
    # session's own, and it must be asked before anything is deleted.
    doomed = [name] + (manager.descendants(name) if cascade else [])
    for one in doomed:
        rows = _mesh_holds(request, one)
        if rows and force:
            rows = await _leave_meshes(request.app["mesh"], rows)
        if rows:
            # Named per session rather than per call: on a cascade the record
            # that will not go is usually not the one the operator typed, and
            # an error naming the wrong session sends them to the wrong roster.
            return json_error(409, _mesh_holds_error(one, rows))
    above = manager.get(name).sdef.parent
    if above not in {s.sdef.name for s in manager.list()}:
        above = ""  # already dangling — the same answer escalate_children gives
    try:
        session, touched = manager.remove(
            name, children="remove" if cascade else "escalate"
        )
    except ManagerError as exc:
        return json_error(409, str(exc))
    body = {**session.info()}
    if cascade:
        body["removed_children"] = touched
    else:
        body["escalated"] = touched
        # The promoted sessions need the mesh edge to their new parent for the
        # same reason a re-parented one does: a child that cannot reach its
        # parent cannot report. link_lineage is a no-op when the pair share no
        # mesh, or when the grandparent is gone.
        mm = request.app.get("mesh")
        opened: List[dict] = []
        if mm and above:
            for child in touched:
                opened.extend(await mm.link_lineage(child, above))
        body["connected"] = opened
    return json_response(body)


async def h_session_archive(request: web.Request) -> web.Response:
    """File a session in the archive, ending it first if it is still running.

    Archive is available at every moment of a session's life, not only after
    it has ended. On a live session this route IS the ending: the program is
    terminated and the record is filed in the one call, so an operator who
    has decided a session is finished presses once instead of pressing kill,
    watching for the exit to land, and pressing archive.

    Nothing waits in between. The board wind-down that a first kill turns
    into is dropped rather than run (:func:`_winding_down` is not consulted
    here), because it asks the session for one more turn and a session being
    archived has none left to give; a pending merge or handoff is forgotten
    for the same reason the kill route forgets it — the operator pressed past
    it. The issues the session held are released by the daemon's own exit
    sweep, exactly as they are for a kill.

    ``?force=1`` is SIGKILL rather than a graceful stop. The reply carries
    ``stopped: true`` when this call was the one that ended the session, so a
    caller can tell "archived a record that was already dead" from "ended a
    running session and archived it" — the second is the destructive one, and
    a UI that cannot tell them apart cannot warn about it.
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    force = request.query.get("force") in ("1", "true")
    session = manager.get(name)  # ManagerError -> 400, as it always did
    if session.exited:
        return json_response(manager.archive(name).info())
    request.app["handoff"].forget(name)
    request.app["beads"].winddowns.pop(name, None)
    session = await manager.stop_and_archive(
        name, force=force, by=actors.from_request(request))
    return json_response({**session.info(), "stopped": True})


async def h_session_keep_alive(request: web.Request) -> web.Response:
    """Set (or, with ``?off=1``, clear) a session's keep-alive flag.

    The flag is what the kill-on-end hook reads right beside its kill: a
    session whose driving one-shot run finished is recorded and ended by the
    daemon, and this is the one lever that says "record it, but do not end
    it". The session itself sets it on a user's explicit "don't close me",
    and the operator clears it when the context is no longer wanted. A plain
    POST records the session's position; the reply echoes the full record.
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    on = request.query.get("off") not in ("1", "true")
    session = manager.set_keep_alive(name, on)
    return json_response({**session.info(), "keep_alive": bool(on)})


async def h_session_provider_warning(request: web.Request) -> web.Response:
    """Record (or, with ``"ignore": false``, clear) a session's dismissal of
    the provider warning.

    Body: ``{"ignore": true|false}``. The warning sits at the top of a session
    whose claude harness runs on a provider that is not Anthropic's own, and
    offers two answers: restart it on yolo mode (the existing
    ``/skip-permissions`` route) or stop showing this. The second is recorded
    on the definition, so it is per session and survives a reload, a daemon
    restart and a respawn; a session that never dismissed it keeps showing
    the warning, which is what makes the rule retroactive across the fleet.
    """
    manager: SessionManager = request.app["manager"]
    body = await _json_body(request)
    ignore = body.get("ignore")
    if not isinstance(ignore, bool):
        return json_error(400, "pass 'ignore': true to hide it, false to show it again")
    session = manager.set_provider_warning_ignored(request.match_info["name"], ignore)
    return json_response({**session.info(), "provider_warning_ignored": bool(ignore)})


async def h_session_note(request: web.Request) -> web.Response:
    """Set (or, with an empty value, clear) a session's user note.

    The note is the *operator's* annotation on a terminal — why this one is
    being kept around — so it lives on the session record and is read back by
    the rail row, the session header and the detail panel (and by search).
    Nothing sends it into the session: it is the person's, not the agent's,
    which is what keeps it usable as a reminder to self rather than an
    instruction. Unlike the reminder and score levers this one is deliberately
    settable on a session that has already exited, since "why am I keeping
    this record" is asked most often about one that is gone.
    """
    manager: SessionManager = request.app["manager"]
    body = await _json_body(request)
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        return json_error(400, "'note' must be text, or null to clear it")
    try:
        session = manager.set_note(request.match_info["name"], note or "")
    except ValueError as exc:
        return json_error(400, str(exc))
    return json_response(session.info())


async def h_session_cflow_declined(request: web.Request) -> web.Response:
    """Record (POST) or withdraw (DELETE) a user's "no" to a cflow run for
    this session (claunch-val3l.2, :attr:`SessionDef.cflow_declined`).

    POST takes ``{"workflow", "reason", "by"}``, all optional text: the
    workflow that was offered, the user's answer in their words, and who
    recorded it (the CLI sends the calling session). The record is what a mesh
    leader reads -- on the roster and on ``children`` -- to tell a worker that
    runs no cflow by its user's decision from one whose run is missing.
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    if request.method == "DELETE":
        return json_response(manager.clear_cflow_declined(name).info())
    body = await _json_body(request)
    fields = {}
    for key in ("workflow", "reason", "by"):
        value = body.get(key)
        if value is not None and not isinstance(value, str):
            return json_error(400, f"'{key}' must be text")
        fields[key] = value or ""
    return json_response(manager.set_cflow_declined(name, **fields).info())


async def h_session_progress(request: web.Request) -> web.Response:
    """What one session last published about its progress (daemon/progress.py)."""
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    try:
        manager.get(name)
    except ManagerError:
        return json_error(404, f"no session named {name!r}")
    return json_response({"session": name, "progress": manager.progress.get(name)})


async def h_session_progress_set(request: web.Request) -> web.Response:
    """Publish a session's progress from outside its terminal.

    The body is the record itself (``stage``, ``done``, ``total``,
    ``active``, ``text``, ``file``, ``url``) and replaces the previous one;
    ``{}`` or ``null`` clears it. The same store the terminal's
    ``777;claunch;progress;`` sequence writes, so a run may use either. An
    exited session takes one too: a supervisor reports how its run ended
    after the terminal is gone. Not parsed with :func:`_json_body`, which
    reads a malformed body as ``{}`` -- here that would clear.
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    try:
        manager.get(name)
    except ManagerError:
        return json_error(404, f"no session named {name!r}")
    try:
        raw = await request.json()
    except Exception:
        return json_error(400, "progress must be a JSON object (or null to clear)")
    try:
        stored = manager.progress.set(name, raw or None)
    except ValueError as exc:
        return json_error(400, str(exc))
    return json_response({"session": name, "progress": stored})


async def h_session_progress_clear(request: web.Request) -> web.Response:
    """Clear a session's published progress."""
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    try:
        manager.get(name)
    except ManagerError:
        return json_error(404, f"no session named {name!r}")
    manager.progress.set(name, None)
    return json_response({"session": name, "progress": None})


async def h_session_model(request: web.Request) -> web.Response:
    """Set the model this session's *next* launch uses (``{"model": "opus"}``).

    The running program keeps the model it started on -- a harness chooses at
    startup -- so this lands at the next restore or respawn, exactly like the
    creation-time choice. An empty value clears it back to the harness default.

    Most of the time nothing needs to call this: the daemon follows what the
    session actually answers on and writes that down itself. This is for what
    that cannot see -- a session that has not taken a turn, a model id the
    registry does not map, or a deliberate "next time, something else".
    An unknown model is a 400 from the manager's own check.
    """
    manager: SessionManager = request.app["manager"]
    body = await _json_body(request)
    session = manager.set_model(request.match_info["name"], str(body.get("model") or ""))
    return json_response(session.info())


async def _winding_down(request: web.Request, session, *, force: bool,
                        by: Optional[dict] = None) -> bool:
    """Whether a kill of ``session`` is now a wind-down instead (see
    :meth:`beads.Board.begin_winddown`) — the considerate ending for a live
    session holding active board issues. Skipped by ``force`` (the operator
    wants it gone now) and by ``?winddown=0`` (the same, without SIGKILL);
    a second kill of a session already winding down goes straight through,
    which is what the button turns into while one is running."""
    return await _winding_down_app(
        request.app, session, force=force,
        skip=request.query.get("winddown") in ("0", "false"), by=by)


async def _winding_down_app(app, session, *, force: bool, skip: bool = False,
                            by: Optional[dict] = None) -> bool:
    """:func:`_winding_down` without the request: the kill gate's approval
    (:mod:`kill_gate`) ends the target the way the agent's own call would
    have, long after that call returned."""
    # Any kill, wind-down or not, ends a pending merge/handoff request: the
    # operator pressed past it, and a row that kept saying `merging…` on a
    # session being terminated would be describing a request nobody holds.
    app["handoff"].forget(session.sdef.name)
    if force or skip:
        board = app["beads"]
        board.winddowns.pop(session.sdef.name, None)
        return False
    if session.sdef.name in app["beads"].winddowns:
        app["beads"].winddowns.pop(session.sdef.name, None)
        return False
    return await app["beads"].begin_winddown(
        session, app["manager"], by=by)


def _quick_fork_joined(reported, inherited: bool, asked: str) -> str:
    """The NAME of what the copy ended up in, whatever shape the onboarding
    reported it as.

    Onboarding answers a join with a record (``{ok, mesh, handle, role}``)
    and an inheritance with whatever it settled on, so the name is read back
    from that rather than from the request: an inherited mesh has no name in
    the request at all, and a requested one can still fail to join. Falls
    back to what was asked only when the report says nothing and the caller
    did name one -- never inventing a name for an inheritance nobody
    confirmed.
    """
    if isinstance(reported, dict):
        name = reported.get("mesh") or reported.get("workflow") or reported.get("name")
        return str(name or "")
    if isinstance(reported, str) and reported.strip():
        return "" if reported.strip() in (onboard.NO_MESH, onboard.NO_WORKFLOW) else reported.strip()
    if inherited:
        return ""
    return "" if asked in (onboard.NO_MESH, onboard.NO_WORKFLOW, ".") else asked


async def h_session_quick_fork(request: web.Request) -> web.Response:
    """Copy this session's conversation into a child and mark where the copy
    begins — the one-press fork (see :mod:`daemon.handoff`).

    Built on the spawn route's own pieces rather than beside them: the child
    is staged with ``fork: true`` (Claude's ``--resume --fork-session`` or
    Codex's ``fork`` of the parent's pinned conversation), so it is a child of this session and
    restores like one. What this route adds is the marker block as the
    child's opening — the line the merge later refers back to — and the
    record (``quick_fork_of``) that makes merge available on the copy.

    The copy joins no mesh and drives no run unless the body says otherwise.
    That default is for the common press: a scratch branch of ONE session's
    conversation, whose work is the origin's, and a session with no issue
    sitting on a roster is one a leader cannot place. It is a default and not
    a rule -- ``mesh`` and ``workflow`` in the body take the copy the other
    way, and the CLI and the header button both offer the choice, because the
    other use is real: a fork given a job of its own has to be able to report
    it. (An earlier draft of this docstring justified the default by saying
    an inherited mesh would make the copy "a second agent answering for the
    same conversation". That was wrong and is corrected here: the copy joins
    under its OWN session name, so no handle is ever shared.) It does not
    mint a board issue from the marker text (``beads: false``) either -- the
    work it does is the origin's.

    What the copy cannot have is a checkout of its own. ``fork`` and
    ``worktree`` are refused together by :func:`claude_launcher.spawn.check`,
    because claude keeps transcripts per working directory and a copy started
    elsewhere would resolve nothing and boot empty. So the copy stands in the
    origin's directory, sharing its files and its git state, and the marker
    block says so in as many words -- the only defence available against two
    claude sessions writing one checkout is that both of them know.
    """
    try:
        out = await stage_quick_fork(
            request, request.match_info["name"], await _json_body(request)
        )
    except QuickForkError as exc:
        # A fork the engine asked for (a cflow ``fork`` delegation) fails the
        # same way a spawn does, and is as invisible to the person: one
        # warning event on the origin (claunch-is4o4).
        _report_spawn_failure(request, request.match_info["name"], str(exc),
                              site="api.quick_fork", status=exc.status)
        return json_error(exc.status, str(exc))
    return json_response(out, status=201)


def _quick_fork_run(workflow: str, version: int, *, parent: str, cwd: str) -> Tuple[str, int]:
    """``(name, version)`` of the run a quick-fork is started on, for its
    marker: ``("", 0)`` for none, version 0 when it cannot be told.

    A "." is resolved the way the child's inheritance will resolve it -- the
    origin is the copy's parent there -- so the marker can name the run
    instead of leaving it out. Nothing here changes what is started; a
    reading that fails only costs the marker its tool names.
    """
    if workflow == onboard.NO_WORKFLOW:
        return "", 0
    if workflow == ".":
        try:
            return onboard._paired(parent=parent, parent_cwd=cwd, cwd=cwd)
        except Exception as exc:  # noqa: BLE001 - the marker only
            log.debug("could not read %r's paired workflow: %s", parent, exc)
            return "", 0
    if version in (1, 2):
        return workflow, version
    try:
        chosen = cflow2_web.choose(workflow, None, cwd=cwd, roots=(cwd,))
    except Exception as exc:  # noqa: BLE001 - onboarding reports the real error
        log.debug("could not tell %r's cflow version: %s", workflow, exc)
        return workflow, 0
    return workflow, 2 if chosen is not None else 1


def _origin_run_name(origin: str, cwd: str) -> str:
    """The workflow of the run ``origin`` drives in ``cwd`` (v2 first, then
    v1), or "" -- named in the copy's marker so the copy can tell that run's
    steps in the conversation it inherited from its own run's."""
    if not cwd:
        return ""
    state = cflow2_web.live_run(cwd, origin)
    if state:
        return str(state.get("workflow") or "")
    try:
        status = cflow_engine.status(cwd, scope=origin)
    except Exception as exc:  # noqa: BLE001 - the marker only
        log.debug("no v1 run to read for %r: %s", origin, exc)
        return ""
    if not status or status.get("status") in ("idle", "done", "aborted"):
        return ""
    return str(status.get("workflow") or "")


#: The origin's side items a quick-fork may carry (claunch-yydhs). The
#: conversation itself is the harness's copy; these live in the daemon's own
#: stores and have to be carried on purpose.
QUICK_FORK_CARRY = ("plan", "qa", "threads")


def _quick_fork_carry(value) -> list:
    """The ``copy`` field of a quick-fork body as a list of store names.

    Omitted or empty is "carry none". A name outside :data:`QUICK_FORK_CARRY`
    is a bad request rather than a silently dropped item: a caller that asked
    for something the fork does not carry should hear so."""
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise QuickForkError(400, "copy must be a list of plan, qa, threads")
    wanted = []
    for raw in value:
        name = str(raw or "").strip()
        if name not in QUICK_FORK_CARRY:
            raise QuickForkError(
                400, f"copy names {name!r}; a quick-fork carries {', '.join(QUICK_FORK_CARRY)}"
            )
        if name not in wanted:
            wanted.append(name)
    return wanted


def _copy_quick_fork_carry(origin: str, fork: str, wanted: list, warnings: list) -> dict:
    """Copy the asked-for items of ``origin`` onto the freshly launched
    ``fork``: its plan, its still-open questions, its open threads.

    Each part is its own try: a store that refuses costs that part and a
    warning line, never the fork -- the session is already running, and the
    copy is what it asked for on top. Returns what landed, shaped
    ``{"plan": bool, "qa": <count>, "threads": <count>}`` for the parts that
    were asked for."""
    out: dict = {}
    if not wanted:
        return out
    if "plan" in wanted:
        try:
            from ..plan import store as plan_store

            out["plan"] = plan_store.PlanStore(paths.plan_db()).copy(origin, fork)
        except Exception as exc:  # noqa: BLE001 - the fork stands without it
            log.warning("quick-fork %s: plan not copied from %s: %s", fork, origin, exc)
            warnings.append(f"the plan was not copied from {origin}: {exc}")
            out["plan"] = False
    if "qa" in wanted:
        try:
            from ..qa import store as qa_store

            out["qa"] = qa_store.QaStore(paths.qa_db()).copy_open(origin, fork)
        except Exception as exc:  # noqa: BLE001
            log.warning("quick-fork %s: questions not copied from %s: %s", fork, origin, exc)
            warnings.append(f"the questions were not copied from {origin}: {exc}")
            out["qa"] = 0
    if "threads" in wanted:
        try:
            from ..threads import store as thread_store

            out["threads"] = thread_store.ThreadStore(paths.threads_db()).copy_session(origin, fork)
        except Exception as exc:  # noqa: BLE001
            log.warning("quick-fork %s: threads not copied from %s: %s", fork, origin, exc)
            warnings.append(f"the threads were not copied from {origin}: {exc}")
            out["threads"] = 0
    return out


class QuickForkError(Exception):
    """A quick-fork that cannot be made, with the HTTP status it answers."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def quick_fork_blocked(origin, parent: str) -> str:
    """Why ``origin`` (the session named ``parent``) cannot be quick-forked:
    the answer a 400 carries, or "" when it can.

    One copy, because two routes ask it: :func:`stage_quick_fork` before it
    forks, and the threads pane's fork mode (daemon/threads_api.py's
    ``fork_blocked``, claunch-uaxp8) before it writes the thread the copy
    would own. The offer and the refusal drifting apart is the failure this
    keeps out -- a pane offering a fork the spawn then refuses, or a refusal
    whose words do not match the checkbox's reason.
    """
    if getattr(origin, "exited", False):
        return f"session {parent!r} has exited — an exited session cannot be quick-forked"
    definition = {}
    try:
        definition = origin.sdef.to_dict()
    except Exception:  # noqa: BLE001 -- a record too old or odd to describe
        pass
    if not spawn_mod.can_fork(definition):
        return (
            f"session {parent!r} has no conversation to copy: quick-fork needs "
            "a Claude or Codex session whose conversation is on disk (its first turn "
            "has landed)"
        )
    return ""


async def stage_quick_fork(
    request: web.Request, parent: str, body: dict, *, tag: str = "qf",
    spawn_extra: Optional[dict] = None, before_launch=None,
    self_merge_allowed: Optional[bool] = None,
    created_by: Optional[dict] = None,
) -> dict:
    """The quick-fork itself, shared by the operator's press (above) and the
    ``deep_think`` tool (daemon/deep_think.py), which forks the asking
    session the same way and adds its own fields: ``tag`` names the copy
    (``<parent>-<tag><n>``), ``spawn_extra`` rides the spawn body (``model``
    and ``effort``, under the spawn policy like any child's), and
    ``before_launch(session)`` writes onto the staged copy before it starts.
    ``self_merge_allowed`` (the body's field when not given) lets the copy
    merge without the operator's press; it is written onto the staged record
    here rather than carried by the spawn body, so a plain spawn has no way
    to set it.
    Raises :class:`QuickForkError` with the status the route answers.
    """
    manager: SessionManager = request.app["manager"]
    try:
        origin = manager.get(parent)
    except ManagerError as exc:
        raise QuickForkError(404, str(exc)) from None
    why = quick_fork_blocked(origin, parent)
    if why:
        raise QuickForkError(400, why)
    name = str(body.get("name") or "").strip() or handoff_mod.fork_name(
        parent, {s.sdef.name for s in manager.list()}, tag=tag,
    )
    marker = handoff_mod.new_marker()
    forked_at = handoff_mod._utcnow()
    # Three answers, not two. A spawn that names no mesh INHERITS the
    # parent's (``onboard.inherit_mesh``), so "the origin's" is spelled by
    # leaving the field out — and this route cannot simply leave it out,
    # because its default is the opposite. The dot is that third answer said
    # out loud: the caller asks for the origin's without having to know its
    # name, and the inheritance that already exists does the work.
    mesh = str(body.get("mesh") or onboard.NO_MESH)
    workflow = str(body.get("workflow") or onboard.NO_WORKFLOW)
    role = str(body.get("role") or "").strip()
    # Sibling: the copy answers to the origin's parent (a root when the origin
    # is one) instead of the origin. It is still BUILT from the origin -- its
    # conversation, its directory -- which is what stage_child's place_under
    # keeps apart.
    sibling = body.get("sibling") in (True, "true", "1", 1)
    # Which of the origin's side items the copy carries (claunch-yydhs): the
    # plan, the questions still waiting on the user, the open threads. Omitted
    # is "none", which is what every other caller of this route has always
    # got (the conversation is copied by the harness; these three are not).
    carry = _quick_fork_carry(body.get("copy"))
    if self_merge_allowed is None:
        self_merge_allowed = body.get("self_merge_allowed") in (True, "true", "1", 1)
    placed = (origin.sdef.parent or "") if sibling else parent
    mesh_mgr = _mesh_mgr(request)
    origin_meshes = [
        row for row in mesh_mgr.meshes_for_session(parent)
        if not row.get("parent_channel")
    ]
    if mesh == ".":
        # The origin's mesh, read here rather than by inherit_mesh downstream
        # when it can be named outright: inherit_mesh reads the PARENT's, and
        # a sibling's parent is not the origin. With none or several the child
        # keeps the downstream reading (it opens one, or takes the one the
        # parent joined first); a sibling has no such parent to fall back on.
        if len(origin_meshes) == 1:
            mesh = origin_meshes[0]["mesh"]
        elif sibling:
            if origin_meshes:
                raise QuickForkError(400, (
                    f"session {parent!r} is in {len(origin_meshes)} meshes "
                    f"({', '.join(sorted(m['mesh'] for m in origin_meshes))}) "
                    "— name the one the copy joins"
                ))
            mesh = onboard.NO_MESH
    if workflow == "." and sibling:
        # The same pair a child would get (inherit_workflow), read from the
        # origin's run, because the sibling's parent is not the origin.
        paired, version = onboard._paired(
            parent=parent, parent_cwd=origin.sdef.cwd or "",
            cwd=origin.sdef.cwd or "",
        )
        workflow = paired or onboard.NO_WORKFLOW
        workflow_version = version if paired else 0
    else:
        workflow_version = 0
    inherit_mesh = mesh == "."
    inherit_workflow = workflow == "."
    # What the marker says about the run, which the spawn body does not
    # settle: the name an inherited one resolves to (the same pair the
    # child's inherit_workflow reads, the origin being its parent), the
    # version whose tools drive it, and the origin's own run, which the copy
    # must not mistake for its own (claunch-ychal).
    marker_workflow, marker_version = _quick_fork_run(
        workflow, workflow_version, parent=parent, cwd=str(origin.sdef.cwd or ""),
    )
    origin_workflow = _origin_run_name(parent, str(origin.sdef.cwd or ""))
    named_mesh = "" if mesh in (onboard.NO_MESH, ".") else mesh
    # The origin's role where the copy lands (or, with no mesh, its only one),
    # and the copy's own: asked for, or what the join will resolve its name to.
    origin_role = next(
        (m["role"] for m in origin_meshes if m["mesh"] == named_mesh), ""
    ) if named_mesh else (
        origin_meshes[0]["role"] if len(origin_meshes) == 1 and mesh == onboard.NO_MESH else ""
    )
    fork_role = role
    if named_mesh and not fork_role:
        try:
            fork_role = mesh_mgr.get(named_mesh).roleset.resolve(name, "")
        except Exception:
            fork_role = ""
    opening = handoff_mod.compose_marker(
        origin=parent, fork=name, marker=marker, forked_at=forked_at,
        # The origin's own directory, because a fork cannot be moved out of
        # it. Named in the block so the copy can see what it shares.
        cwd=str(origin.sdef.cwd or ""),
        # An inherited one the origin's roster could not name is not named
        # here: it is settled downstream, and the block would be guessing.
        mesh=named_mesh,
        workflow=marker_workflow,
        role=fork_role, origin_role=origin_role,
        sibling=sibling, placed_under=placed,
        workflow_version=marker_version, origin_workflow=origin_workflow,
        self_merge_allowed=self_merge_allowed,
    )
    task = str(body.get("task") or "").strip()
    if task:
        opening = opening + "\n\n" + task
    spawn_body = {
        "name": name,
        "fork": True,
        "quick_fork_of": parent,
        "task": opening,
        "beads": False,
    }
    # The "none" spellings are read by the inheritance step, which only runs
    # for a session with a parent; a root says none by leaving the field out.
    if not inherit_mesh and (placed or mesh != onboard.NO_MESH):
        spawn_body["mesh"] = mesh
    if not inherit_workflow and (placed or workflow != onboard.NO_WORKFLOW):
        spawn_body["workflow"] = workflow
    if workflow_version == 2:
        spawn_body["workflow_version"] = 2
    # The copy's v2 start inputs (the dialog's Workflow variables,
    # claunch-fqkqt), checked by onboarding against the workflow the copy is
    # started on -- the same check a spawn's cflow_inputs gets, and the same
    # refusal when the workflow is none or not v2.
    if body.get("cflow_inputs") is not None:
        spawn_body["cflow_inputs"] = body.get("cflow_inputs")
    if role:
        # Without a mesh preflight refuses it ("only mean something with a
        # mesh"); with one, it refuses an exclusive role (leader) a live
        # member already holds -- the authority behind the form's check.
        spawn_body["role"] = role
    for key, value in (spawn_extra or {}).items():
        spawn_body.setdefault(key, value)
    warnings: list = []
    try:
        session = await manager.stage_child_async(
            parent, spawn_body, warnings=warnings,
            place_under=None if not sibling else placed,
            created_by=created_by or actors.from_request(request),
        )
    except spawn_mod.SpawnDenied as exc:
        raise QuickForkError(403, str(exc)) from None
    except (HarnessError, ValueError, TypeError) as exc:
        raise QuickForkError(400, f"bad quick-fork request: {exc}") from None
    except ManagerError as exc:
        raise QuickForkError(409 if "already exists" in str(exc) else 400, str(exc)) from None
    if self_merge_allowed:
        session.sdef = replace(session.sdef, self_merge_allowed=True)
        manager.persist()
    if before_launch is not None:
        before_launch(session)
    try:
        result = await _onboard_and_launch(
            request, session, spawn_body, parent=(placed or None),
        )
    except onboard.OnboardError as exc:
        raise QuickForkError(400, str(exc)) from None
    except (HarnessError, ValueError, TypeError) as exc:
        raise QuickForkError(400, f"bad quick-fork request: {exc}") from None
    # After the launch, so a fork that never started leaves nothing copied,
    # and before the response, so the caller is told what landed.
    carried = _copy_quick_fork_carry(parent, session.sdef.name, carry, warnings)
    out = {
        "session": session.info(), "origin": parent, "marker": marker,
        "forked_at": forked_at, **result,
    }
    # Under its own key, not spread beside `result`: onboarding already
    # answers `mesh` with the join itself (ok/handle/role), and a second
    # `mesh` meaning only the name silently took its place — the spread put
    # `result` last, so what the caller read depended on which side won.
    # One key, one meaning, and nothing of the join is lost.
    out["quick_fork"] = {
        "mesh": _quick_fork_joined(result.get("mesh"), inherit_mesh, mesh),
        "workflow": _quick_fork_joined(
            result.get("workflow"), inherit_workflow, workflow,
        ),
        # The origin's directory, and the fact that the copy is standing in
        # it. A caller that prints one line about this fork should print this.
        "cwd": str(origin.sdef.cwd or ""),
        "shared_checkout": True,
        # Where the copy hangs: under the origin, or beside it ("" = a root).
        "sibling": sibling,
        "parent": placed,
        "role": fork_role if named_mesh else "",
        # The origin's side items the copy carried (claunch-yydhs): only the
        # parts that were asked for, and what each one actually landed.
        "carried": carried,
    }
    if warnings:
        out["warnings"] = warnings
    return out


async def h_session_handoff(request: web.Request) -> web.Response:
    """Request a merge/handoff from this session, or complete one.

    With ``text`` in the body this is the completion — the agent handing in
    its wrap-up (the MCP ``handoff`` tool and the two CLI verbs post here
    from inside the session): the report is delivered to the target and then
    the session is ended, in that order. Without ``text`` it is the
    operator's request: the instruction block is typed into the session and
    the request is recorded as pending (the row's ``handoff`` field).

    ``to`` names the target for a handoff; a quick-fork's merge needs none
    (it goes back to the origin, or to the nearest live session above it
    when the origin has ended) and refuses any other. ``kind`` may force
    ``handoff`` on a quick-fork that wants to report elsewhere. ``actor`` is
    the session filing a request (the CLI sends ``$CLAUNCH_SESSION``); a
    quick-fork's request is the operator's, so one with an actor is refused
    unless the copy may merge on its own (see ``Handoffs.request``).
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    body = await _json_body(request)
    to = str(body.get("to") or "").strip()
    kind = str(body.get("kind") or "").strip()
    text = body.get("text")
    actor = str(body.get("actor") or "").strip()
    handoffs: handoff_mod.Handoffs = request.app["handoff"]
    try:
        if text is not None and str(text).strip():
            result = await handoffs.complete(manager, name, text=str(text), to=to, kind=kind)
            # A merge moved the copy's live children under the target
            # (claunch-dsqhp). They need the mesh edge to their new parent
            # for the same reason an escalated or re-parented child does: a
            # child that cannot reach its parent cannot report. No edge is
            # opened when the pair share no mesh, and an open one is not
            # reported again.
            adopted = result.get("adopted") or []
            above = result.get("target") or ""
            mm = request.app.get("mesh")
            if adopted and above and mm is not None:
                opened: List[dict] = []
                for child in adopted:
                    opened.extend(await mm.link_lineage(child, above))
                if opened:
                    result["connected"] = opened
            # A merge with no live session above the copy is answered, not
            # refused: the wrap-up was saved and the copy kept (``note`` says
            # where), and ``completed`` is false because nothing landed.
            return json_response({"completed": not result.get("undelivered"), **result})
        result = await handoffs.request(manager, name, to=to, kind=kind, actor=actor)
        return json_response({"requested": True, "source": name, **result})
    except handoff_mod.HandoffError as exc:
        msg = str(exc)
        return json_error(404 if "no session named" in msg else 400, msg)


async def h_session_self_merge(request: web.Request) -> web.Response:
    """Set (or, with ``?off=1``, clear) whether a quick-fork may merge on its
    own (:attr:`SessionDef.self_merge_allowed`).

    The operator's lever, like the merge press it stands in for: a body
    ``actor`` naming the fork itself is refused, since a copy that could
    grant itself the flag would need no press at all.
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    body = await _json_body(request)
    on = request.query.get("off") not in ("1", "true")
    try:
        session = manager.set_self_merge_allowed(
            name, on, actor=str(body.get("actor") or "").strip(),
        )
    except ManagerError as exc:
        msg = str(exc)
        return json_error(404 if "no session" in msg.lower() else 400, msg)
    return json_response({**session.info(), "self_merge_allowed": bool(on)})


async def h_session_handoff_cancel(request: web.Request) -> web.Response:
    """Withdraw a pending merge/handoff request: the row stops saying
    ``merging…`` and the session is told to carry on."""
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    try:
        result = await request.app["handoff"].cancel(manager, name)
    except handoff_mod.HandoffError as exc:
        return json_error(404, str(exc))
    return json_response({"source": name, **result})


async def h_session_child_kill(request: web.Request) -> web.Response:
    """Retire a session an agent spawned — the counterpart of the POST above.

    Scoped by the route rather than by a flag: ``POST
    /api/sessions/{name}/kill`` is the operator's, who may end anything, and
    this one only reaches down ``name``'s own subtree. The rule is
    :meth:`SessionManager.commands`, the
    same one that decides which mesh edges an agent may rewire, so an agent
    ends what it created and nothing else — not a sibling, and not itself,
    which would leave the caller answering from a terminal it just closed.

    On an already-exited child this does **nothing** and says so — the call is
    idempotent. It used to deregister instead, which made the second call the
    destructive one, and a caller reaches for a second call precisely when the
    first *looked* like it had not worked. That is not hypothetical: the first
    real use hit a since-fixed budget bug (the slot did not come back), the
    agent retried the way anyone would, and the retry deleted a record that was
    supposed to stay respawnable. A retry an agent can be induced into must be
    safe, so ending and forgetting are now separate verbs with separate callers
    — forgetting stays the operator's (``clear``), where the mesh guard is.

    What it does not touch either way is the mesh: the member row stays,
    reading ``exited``, because that is what it is, and because a killed child
    is respawnable until somebody clears it.
    """
    manager: SessionManager = request.app["manager"]
    parent = request.match_info["name"]
    child = request.match_info["child"]
    try:
        manager.get(parent)
        target = manager.get(child)
    except ManagerError as exc:
        return json_error(404, str(exc))
    if parent == child:
        return json_error(
            400,
            f"{parent!r} cannot end itself here — this route ends a session "
            "you spawned. An operator can (claunch kill-session).",
        )
    if not manager.commands(parent, child):
        return json_error(
            403,
            f"{parent!r} may not end {child!r}: an agent ends a session it "
            "spawned (or a descendant of one), not a peer. Ask the session "
            "that spawned it, or an operator (claunch kill-session).",
        )
    if target.exited:
        # Already done, so the answer is the same one the first call gave.
        # Reported rather than silent: an agent that asks twice deserves to
        # know the second ask changed nothing, or it will keep asking.
        return json_response({**target.info(), "already_exited": True})
    force = request.query.get("force") in ("1", "true")
    # The parent named in the path, unless the request says the parent's
    # run did it (the cflow2 orphan reap sends ``cflow:<parent>``).
    by = actors.parse_header(request.headers.get(actors.HEADER)) or actors.make(
        actors.AGENT, parent)
    # An agent's kill waits for a person (claunch-5aysr); a quick-fork is
    # the person's and is refused. The run's own reaps (``cflow:``) pass.
    if kill_gate.is_gated(by, child):
        refusal = kill_gate.quick_fork_refusal(target)
        if refusal:
            return json_error(403, refusal)
        reason = str((await _json_body(request)).get("reason") or "")
        gated = await _gated_kill(request, target, by, force=force,
                                  route="child-kill", reason=reason)
        if gated is not None:
            return gated
    if await _winding_down(request, target, force=force, by=by):
        return json_response({**target.info(), "winding_down": True})
    session = manager.kill(child, force=force, by=by)
    return json_response(session.info())


async def h_session_respawn(request: web.Request) -> web.Response:
    manager: SessionManager = request.app["manager"]
    session = await manager.respawn_async(request.match_info["name"])
    return json_response(session.info())


async def h_session_migrate(request: web.Request) -> web.Response:
    """Move a session to another checkout — and, if asked, the children that
    share its directory.

    Body: exactly one of ``worktree`` (a worktree of the session's own
    repository, created or reused under ``.claude/worktrees/``; ``""`` for a
    generated name) or ``cwd`` (an existing directory, resolved on the daemon
    like every path in this API). ``children: true`` also migrates every
    descendant standing in the *same* directory the session is leaving —
    those elsewhere (their own worktrees included) are exactly where someone
    put them, and stay. Optional ``project`` re-files the named session under
    that project (validated against the registry); followers keep their own
    project — it is a filing of the session, not of the directory.

    A mirror mesh the named session built by joining is filed where that
    session stood (``MeshManager.join`` seeds it from the session), so the
    same ``project`` re-files it too — while this session is its one local
    member (``MeshManager.refile_mirrors_for``); the answer's
    ``mirrors_refiled`` names what moved.

    The move itself is :meth:`SessionManager.migrate`: stop, carry the claude
    transcript to the new directory's slug, move the session's cflow v2 run
    slots to the same scope under the new directory (runs are keyed
    ``(cwd, scope)``), relaunch there. The named session
    is all-or-nothing (a refusal leaves it untouched); the children are each
    their own attempt, reported per name, because "the parent moved but w3
    would not" is a state the operator can finish by hand, while unwinding a
    parent that already moved over one stubborn child is not.

    Operator-only, like respawn: no agent-facing route reaches this. An agent
    that wants a child in a worktree says so at spawn time, which is the
    moment the move is free.
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    body = await _json_body(request)
    session = manager.get(name)  # ManagerError -> 400
    old_cwd = session.sdef.cwd
    wt_name, to = body.get("worktree"), body.get("cwd")
    project = body.get("project")
    if (wt_name is None) == (to is None):
        return json_error(400, "pass exactly one of 'worktree' or 'cwd'")
    wt = None
    if wt_name is not None:
        root = worktree_mod.repo_root(old_cwd)
        if root is None:
            return json_error(
                400,
                f"{old_cwd} is not inside a git repository, so there is "
                "nothing to make a worktree of — pass 'cwd' instead",
            )
        try:
            # Unnamed, it is named after the session moving into it -- not
            # after the pane in this daemon's environment (claunch-2yiij.3).
            wt = worktree_mod.create(
                root, str(wt_name).strip() or worktree_mod.default_name(token=name)
            )
        except worktree_mod.WorktreeError as exc:
            return json_error(400, str(exc))
        new_cwd = str(wt.path)
    else:
        new_cwd = str(to)
    # Who follows is decided against the directory being LEFT, before the
    # parent moves — afterwards the parent's cwd is the answer to a different
    # question.
    followers: List[str] = []
    if body.get("children"):
        old_key = os.path.normcase(os.path.abspath(old_cwd or ""))
        followers = [
            child
            for child in manager.descendants(name)
            if os.path.normcase(
                os.path.abspath(manager.get(child).sdef.cwd or "")
            ) == old_key
        ]
    migrated, carried, slots_moved = await manager.migrate(
        name, new_cwd, project=project
    )
    # A mirror is filed where the session that built it stood (MeshManager.join
    # seeds it from the session), so re-filing the session alone would leave
    # that row in the project it came from. Asked of the mesh manager here, not
    # done inside SessionManager, for the same reason as _mesh_holds: the
    # manager knows nothing of meshes. Only when ``project`` was given — without
    # it the filing did not change, and a mesh an operator filed by hand keeps
    # its project.
    mirrors_refiled = (
        request.app["mesh"].refile_mirrors_for(
            name, migrated.sdef.project or ""
        )
        if project is not None else []
    )
    children = []
    for child in followers:
        try:
            # a follower's project is its own filing, not the parent's —
            # only the directory follows
            _, child_carried, child_slots = await manager.migrate(child, new_cwd)
            children.append(
                {
                    "name": child,
                    "ok": True,
                    "transcript_moved": child_carried,
                    "slots_moved": child_slots,
                }
            )
        except (ManagerError, HarnessError, ProfileError) as exc:
            children.append({"name": child, "ok": False, "error": str(exc)})
    return json_response(
        {
            **migrated.info(),
            "transcript_moved": carried,
            # the scopes whose run slots travelled — an empty list is the
            # ordinary answer for a session driving no cflow run
            "slots_moved": slots_moved,
            # mirrors this session's re-filing moved with it (see above) — an
            # empty list is the ordinary answer for a session on no mesh
            "mirrors_refiled": mirrors_refiled,
            "worktree": (
                {
                    "name": wt.name,
                    "path": str(wt.path),
                    "branch": wt.branch,
                    "created": wt.created,
                }
                if wt
                else None
            ),
            "children": children,
        }
    )


#: Serialises ``POST /api/config/doc`` within this daemon, so the hash check
#: and the write it guards are one step for every writer that comes through
#: here. A CLI command writing the file in that window is not covered; it
#: changes the hash, and the next POST answers 409.
_config_doc_lock = asyncio.Lock()


def _config_facts_changed(request: web.Request) -> None:
    facts = request.app.get("profile_facts")
    if facts is not None:
        facts.invalidate()


async def h_config_doc_get(request: web.Request) -> web.Response:
    """The config file as JSON, with its hash and each profile's credential kind.

    ``{"doc", "hash", "machine", "credentials": {profile: {"kind",
    "has_token"}}}``. ``hash`` is the sha256 of the file's bytes; a write
    sends it back as ``base_hash``. Token values are not part of the answer.
    """
    try:
        current = config_doc.read()
    except store.StoreError as exc:
        return json_error(500, str(exc))
    return json_response({
        "doc": config_doc.jsonable(current["doc"]),
        "hash": current["hash"],
        "machine": config_doc.machine(),
        "credentials": config_doc.credential_kinds(current["doc"]),
    })


async def h_config_doc_post(request: web.Request) -> web.Response:
    """Apply ``{"base_hash", "ops": [{"op": "set"|"delete", "path", "value"}]}``.

    409 ``{"error", "hash"}`` when the file is no longer the one ``base_hash``
    names; 422 when an op cannot be applied or the result fails the store's
    load checks (the file is untouched); 200 ``{"doc", "hash"}`` after the
    store's atomic write.
    """
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        return json_error(400, "body must be JSON")
    if not isinstance(body, dict):
        return json_error(400, "body must be a JSON object")
    base_hash = body.get("base_hash")
    if not isinstance(base_hash, str) or not base_hash:
        return json_error(400, "base_hash is required (the hash GET /api/config/doc returned)")
    if not isinstance(body.get("ops"), list):
        return json_error(400, "ops must be a list")
    async with _config_doc_lock:
        data = config_doc.file_bytes()
        now = config_doc.digest(data)
        if now != base_hash:
            return json_response(
                {"error": "the config file changed since base_hash was read", "hash": now},
                status=409,
            )
        try:
            # Parse the bytes the hash was checked on: a second read would
            # apply the ops to whatever another process wrote in between.
            current = config_doc.parse(data)
            updated = config_doc.apply_ops(current, body["ops"])
            config_doc.validate(updated)
        except (config_doc.OpError, config_doc.InvalidDoc, store.StoreError) as exc:
            return json_error(422, str(exc))
        # The lock above only orders this process's requests; the CLI writes
        # the same file. Check once more right before the write, so a write
        # that landed while the ops were applied is refused rather than
        # overwritten. (The gap left is this check to the store's rename.)
        now = config_doc.digest(config_doc.file_bytes())
        if now != base_hash:
            return json_response(
                {"error": "the config file changed since base_hash was read", "hash": now},
                status=409,
            )
        try:
            store.save(updated)
        except store.StoreError as exc:
            return json_error(500, str(exc))
        _config_facts_changed(request)
        saved = config_doc.read()
    return json_response({"doc": config_doc.jsonable(saved["doc"]), "hash": saved["hash"]})


def _config_token_profile(request: web.Request):
    """``(profile, None)`` for a token-kind profile, else ``(None, error response)``."""
    try:
        prof = profile_mod.require(request.match_info["profile"])
    except profile_mod.ProfileError as exc:
        return None, json_error(404, str(exc))
    kind = config_doc.profile_kind(prof)
    if kind != "token":
        return None, json_error(
            400, f"profile {prof.name!r} has no launcher token to carry (credential kind {kind})"
        )
    return prof, None


async def h_config_profile_token_get(request: web.Request) -> web.Response:
    """``{"token"}``: the profile's ``.launcher-token``, for a token-kind profile.

    404 when the profile or its token file is missing, 400 for an ``oauth`` or
    ``none`` profile. Nothing here logs the value.
    """
    prof, error = _config_token_profile(request)
    if error is not None:
        return error
    try:
        token = credentials.stored_token(prof)
    except OSError as exc:
        return json_error(500, f"cannot read the token of {prof.name!r}: {exc.strerror or exc}")
    if token is None:
        return json_error(404, f"profile {prof.name!r} has no stored token")
    return json_response({"token": token})


async def h_config_profile_token_put(request: web.Request) -> web.Response:
    """Store ``{"token"}`` as the profile's ``.launcher-token`` (credentials.save_token).

    The answer does not repeat the value: ``{"profile", "has_token": true}``.
    """
    prof, error = _config_token_profile(request)
    if error is not None:
        return error
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        return json_error(400, "body must be JSON")
    token = body.get("token") if isinstance(body, dict) else None
    if not isinstance(token, str) or not token.strip():
        return json_error(400, "token must be a non-empty string")
    try:
        credentials.save_token(prof, token)
    except credentials.CredentialsError as exc:
        return json_error(400, str(exc))
    except OSError as exc:
        return json_error(500, f"cannot store the token of {prof.name!r}: {exc.strerror or exc}")
    _config_facts_changed(request)
    return json_response({"profile": prof.name, "has_token": True})


async def h_profile_keys(request: web.Request) -> web.Response:
    """The key pool a launch of this profile would select from.

    ``{profile}`` is a profile selector as the create forms write it
    (``name`` or ``name:harness``). The answer names the profile whose pool it
    actually is — a profile that holds no token of its own rotates its
    nearest ancestor's pool — and lists that pool's keys by id and label with
    a masked token, plus which one is the effective token right now.

    The plaintext token is never part of this answer. It exists to pick a key
    with, not to read one out, and a modal in a browser is not where a stored
    credential belongs.
    """
    try:
        prof = profile_mod.require_selector(request.match_info["profile"])
    except profile_mod.ProfileError as exc:
        return json_error(400, str(exc))
    try:
        return json_response(profile_keys.view(prof))
    except (profile_keys.KeysError, credentials.CredentialsError) as exc:
        # An unreadable pool is reported as such rather than drawn as an
        # empty one: "no keys" and "I cannot read the keys" lead an operator
        # to opposite next steps.
        return json_error(409, str(exc))


async def h_profile_key_strategy(request: web.Request) -> web.Response:
    """Set the strategy of the pool a launch of this profile reads.

    Body: ``{"strategy": "usage-min"}`` — one of ``profile_keys.STRATEGIES``
    — and, for ``manual``, ``"key_id": "k-ab12cd"`` naming the key the next
    launch takes (a 1-based position is accepted too, as the CLI does). A
    ``manual`` switch without a key keeps the pool's current pick, or the key
    the token file already holds, so it never leaves the pool in a state a
    launch would fall back from (claunch-i985h).
    The write lands on the pool's own profile, not necessarily the one named:
    a profile holding no token of its own matches its ancestor's pool, and a
    strategy written to the child's (nonexistent) pool would silently do
    nothing (the same split ``claunch keys strategy`` has, claunch-wllke.5.1).

    This is a profile setting, not a property of one launch: it decides the
    next key for every session of that profile, and the daemon's launch path
    reads it there. The create form says so where it offers the row.
    """
    try:
        prof = profile_mod.require_selector(request.match_info["profile"])
    except profile_mod.ProfileError as exc:
        return json_error(400, str(exc))
    body = await _json_body(request)
    strategy = str(body.get("strategy") or "").strip().lower()
    key_id = body.get("key_id")
    if key_id is not None and not isinstance(key_id, str):
        return json_error(400, "'key_id' must be a key id string or null")
    try:
        source = profile_keys.owner(prof)
    except (profile_keys.KeysError, credentials.CredentialsError) as exc:
        return json_error(409, str(exc))
    if source is None:
        return json_error(
            409,
            f"profile {prof.name!r} has no key pool; a strategy applies once "
            f"it holds keys ('claunch keys add {prof.name}')",
        )
    try:
        pool = await asyncio.to_thread(
            profile_keys.set_strategy, source, strategy, (key_id or "").strip() or None
        )
    except profile_keys.KeysError as exc:
        return json_error(400, str(exc))
    return json_response(
        {
            "profile": prof.name,
            "owner": source.name,
            "strategy": pool.strategy,
            "pick": pool.pick,
            "keys": len(pool.keys),
        }
    )


async def h_profile_key_roll(request: web.Request) -> web.Response:
    """Draw a new key for a ``random`` pool: the create form's roll button.

    The draw a ``random`` pool stores is what its next launch takes
    (``profile_keys.PINNED_STRATEGIES``), so re-drawing here re-decides that
    launch — as often as the operator presses it, which is what makes the
    strategy's effect visible before the session exists (claunch-i985h).
    Any other strategy is refused: rotation, the two usage strategies and
    manual each answer "which key" from something other than a draw.
    """
    try:
        prof = profile_mod.require_selector(request.match_info["profile"])
    except profile_mod.ProfileError as exc:
        return json_error(400, str(exc))
    try:
        selection = await asyncio.to_thread(profile_keys.roll, prof)
    except profile_keys.KeysError as exc:
        return json_error(409, str(exc))
    return json_response(
        {
            "profile": prof.name,
            "owner": selection.owner.name,
            "strategy": selection.strategy,
            "pick": selection.key.id,
            "key": {
                "id": selection.key.id,
                "label": selection.key.label,
                "masked": selection.key.masked(),
            },
        }
    )


async def h_session_key(request: web.Request) -> web.Response:
    """Pin a session to one key of its profile's pool, and restart it.

    Body: ``{"key_id": "k-ab12cd"}`` to pin that key, ``{"key_id": null}`` to
    unpin and go back to the pool's strategy. The pin is
    :meth:`SessionManager.set_key` — written to the definition, then the
    session is stopped and relaunched through the restore path, so the
    conversation is reopened (``--resume``) and the name, directory and
    everything else are untouched. Because the pin lives in the definition,
    the key survives daemon restarts and later restores: every launch of the
    session writes that key into the profile's token file instead of taking
    the pool's next one.

    Operator-only, like reborrow: which key a session authenticates with is
    the operator's arrangement, and switching it costs a restart.
    """
    manager: SessionManager = request.app["manager"]
    body = await _json_body(request)
    if "key_id" not in body:
        return json_error(
            400, "pass 'key_id' (a key id, or null to go back to the pool's strategy)"
        )
    key_id = body.get("key_id")
    if key_id is not None and not isinstance(key_id, str):
        return json_error(400, "'key_id' must be a key id string or null")
    try:
        session = await manager.set_key(
            request.match_info["name"], (key_id or "").strip() or None
        )
    except ManagerError as exc:
        return json_error(400, str(exc))
    return json_response(session.info())


async def h_session_auto_key_switch(request: web.Request) -> web.Response:
    """Allow (or stop) the automatic key switch for one session.

    Body: ``{"enabled": true|false}``. The answer is the session's own, kept
    in its definition (:meth:`SessionManager.set_auto_key_switch`), so it
    survives a daemon restart like the rest of it. Nothing is restarted here:
    the switch clock reads the answer off the live session on its next pass,
    and only then -- when a usage limit actually appears -- is the session
    relaunched onto another key (``daemon/key_switch.py``).

    Operator-only, like reborrow and the key pin: whether a session may be
    moved under the person's feet is the operator's arrangement.
    """
    manager: SessionManager = request.app["manager"]
    body = await _json_body(request)
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return json_error(400, "pass 'enabled': true or false")
    session = manager.set_auto_key_switch(request.match_info["name"], enabled)
    return json_response(session.info())


async def h_session_reborrow(request: web.Request) -> web.Response:
    """Restart a session on another answer to "whose token".

    Body: ``{"borrow": "NAME"}`` to borrow that profile's token (and
    provider), ``{"borrow": null}`` (or ``""``) for its own profile's, and
    ``{"null_token": true}`` for none at all (``--null``). These are one
    choice — picking any clears the others, so a borrow set on a ``--null``
    session turns the token back on. Claude sessions may also pass
    ``disable_artifact_tool: true|false`` to disable or restore the Artifact
    tool in the same restart. When auth fields are omitted, their current
    choice is retained, allowing the tool setting to be changed by itself.
    The restart is
    :meth:`SessionManager.reborrow` — stop, relaunch under the definition
    with the auth swapped. The directory does not move, so the conversation
    stays filed where it always was and there is nothing to carry.

    Operator-only, like migrate and respawn: no agent-facing route reaches
    this. An agent's auth is its spawner's arrangement, changed by the human
    or at spawn time, never by the agent mid-run.
    """
    manager: SessionManager = request.app["manager"]
    body = await _json_body(request)
    disable_artifact_tool = body.get("disable_artifact_tool")
    if "disable_artifact_tool" in body and not isinstance(
        disable_artifact_tool, bool
    ):
        return json_error(400, "'disable_artifact_tool' must be a boolean")
    if (
        "borrow" not in body and "null_token" not in body
        and "disable_artifact_tool" not in body
    ):
        return json_error(
            400,
            "pass 'borrow', 'null_token', or 'disable_artifact_tool'",
        )
    borrow = body.get("borrow")
    if borrow is not None and not isinstance(borrow, str):
        return json_error(400, "'borrow' must be a profile name or null")
    null_token = body.get("null_token", False)
    if not isinstance(null_token, bool):
        return json_error(400, "'null_token' must be a boolean")
    current = manager.get(request.match_info["name"])
    has_auth_choice = "borrow" in body or "null_token" in body
    if not has_auth_choice:
        borrow = current.sdef.borrow
        null_token = current.sdef.null_token
    session = await manager.reborrow(
        request.match_info["name"], borrow, null_token=null_token,
        disable_artifact_tool=disable_artifact_tool,
    )
    return json_response(session.info())


async def h_session_skip_permissions(request: web.Request) -> web.Response:
    """Restart a session with permission prompts off — or back on.

    Body: ``{"skip": true|false}``. The toggle is
    :meth:`SessionManager.skip_permissions` — the flag is added to (or
    removed from) the definition's args and the session is relaunched, so
    the new answer holds across daemon restarts like one given at creation.
    Only that one flag is touched; the conversation, directory and auth are
    untouched, so there is nothing to carry.

    Operator-only, like reborrow: an agent does not get to switch off the
    questions asked of it.
    """
    manager: SessionManager = request.app["manager"]
    body = await _json_body(request)
    skip = body.get("skip")
    if not isinstance(skip, bool):
        return json_error(
            400, "pass 'skip': true to stop asking, false to ask again"
        )
    session = await manager.skip_permissions(request.match_info["name"], skip)
    return json_response(session.info())


async def h_session_runtime_mode(request: web.Request) -> web.Response:
    """Restart a session with its YOLO and Sandbox switches rewritten.

    Body: ``{"yolo": true|false, "sandbox": true|false}`` — both, always: the
    detail panel turns one and sends the other as it reads now, so a
    request names the whole mode and never leans on what the daemon would
    infer. The change is :meth:`SessionManager.runtime_mode`.

    Operator-only, like skip-permissions.
    """
    manager: SessionManager = request.app["manager"]
    body = await _json_body(request)
    yolo, sandbox = body.get("yolo"), body.get("sandbox")
    if not isinstance(yolo, bool) or not isinstance(sandbox, bool):
        return json_error(
            400, "pass both 'yolo' and 'sandbox' as true or false"
        )
    session = await manager.runtime_mode(
        request.match_info["name"], yolo, sandbox
    )
    return json_response(session.info())


async def h_session_auto_compact(request: web.Request) -> web.Response:
    """Restart a claude session with auto-compact on or off, and its
    threshold pinned or returned to the profile's.

    Body: ``{"enabled": true|false, "window": <tokens>|null}``. ``window``
    omitted or null drops the session's own pin. The change is
    :meth:`SessionManager.auto_compact` — an edit of the definition's env
    and a relaunch, so the conversation, directory and auth are untouched.
    Operator-only, like skip-permissions.
    """
    manager: SessionManager = request.app["manager"]
    body = await _json_body(request)
    try:
        enabled, window = auto_compact_mod.parse(body)
    except ValueError as exc:
        return json_error(400, str(exc))
    session = await manager.auto_compact(
        request.match_info["name"], enabled, window
    )
    return json_response(session.info())


#: What a pasted image may weigh. A screenshot off a 4K display is a few MiB,
#: and the aiohttp default body cap (1 MiB) is below that -- hence the
#: route reading its own payload rather than calling request.read(), which
#: would enforce the app-wide cap on every other route's behalf.
PASTE_IMAGE_MAX_BYTES = 24 * 1024 * 1024

#: Clipboard image types a browser actually produces, and the extension each
#: one is saved under. Anything else is refused: the file is named for what it
#: claims to be, and a wrong name is what makes a reader open the wrong thing.
PASTE_IMAGE_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}

#: The reverse map, for a stored file whose media type is read back off its
#: name (a staged image named by a later send, or served to the journal).
PASTE_IMAGE_KINDS = {suffix: kind for kind, suffix in PASTE_IMAGE_TYPES.items()}

#: The names this route writes, and the only ones a later request may name or
#: fetch: a stamp, six hex characters, and the extension of a type it accepts.
#: Anything else is a 404/400 rather than a path this module will open, so a
#: request cannot walk out of the session's ``pastes/`` folder.
PASTE_IMAGE_NAME = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{6}\.(png|jpg|gif|webp)$")

#: How many images one session-line send may carry. The same bound an opening
#: uses (``opening_images.MAX_IMAGES``): each one is a clipboard round trip
#: paced by the paste settle window.
PASTE_SEND_MAX_IMAGES = opening_images.MAX_IMAGES


async def h_session_paste_image(request: web.Request) -> web.Response:
    """Store one pasted image for a session and hand it to the harness.

    The web session line cannot hand a harness an *attachment*: the program in
    the PTY reads bytes, and an image is not bytes it can read as a prompt.
    This route stores the file and uses the harness's declared image
    transport: a path paste into its terminal, or the host clipboard and
    an image paste keystroke (see :func:`_deliver_pasted_image`).

    The path used to go into the browser's text composer. That only worked for a
    browser on the daemon's own machine: a person connecting from another PC
    was handed a path to a file that does not exist on their side, and nothing
    in the round trip told them so.

    The file is kept either way. It is how the clipboard gets the bytes, and
    it is the only record of what was handed over.

    ``?stage=1`` stores the file and hands over nothing: the image is held for
    a session-line send, which names it in ``images`` on ``/keys`` so the
    picture and the text land in the composer together instead of the image
    attaching to whatever the session was doing when it was pasted
    (claunch-wxmcw). A staged send answers the same way otherwise, with
    ``staged: true`` and no ``delivered``/``keys`` -- nothing was handed over.

    The body is the image itself, with its media type in ``Content-Type``. It
    is read in chunks against this route's own ceiling rather than through
    ``request.read()``: raising the app-wide ``client_max_size`` for this one
    route would raise it for every route.

    The file lands in the session's state directory (``pastes/``), never in
    the session's working directory -- a repository is not a place to drop
    somebody's screenshot, and an untracked file there shows up in every
    ``git status`` the session runs afterwards.
    """
    session = _session(request)
    kind = (request.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    suffix = PASTE_IMAGE_TYPES.get(kind)
    if suffix is None:
        return json_error(
            415,
            f"{kind or 'no Content-Type'} is not an image this accepts "
            f"({', '.join(sorted(PASTE_IMAGE_TYPES))})",
        )
    chunks: List[bytes] = []
    total = 0
    async for chunk in request.content.iter_chunked(64 * 1024):
        total += len(chunk)
        if total > PASTE_IMAGE_MAX_BYTES:
            return json_error(
                413,
                f"the image is larger than "
                f"{PASTE_IMAGE_MAX_BYTES // (1024 * 1024)} MiB",
            )
        chunks.append(chunk)
    if not total:
        return json_error(400, "the body carried no image bytes")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    folder = paths.session_dir(session.sdef.name) / "pastes"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{stamp}-{secrets.token_hex(3)}{suffix}"
    # Written through an open file rather than Path.write_bytes: the delivery
    # contract's guard (tests/test_delivery_contract.py) reads call names, and
    # a PTY write is spelled .write_bytes() too. Allowlisting this handler
    # would excuse a real PTY write here later; spelling it differently does
    # not.
    with target.open("wb") as fh:
        for chunk in chunks:
            fh.write(chunk)
    if _query_flag(request, "stage"):
        return json_response({
            "ok": True,
            "path": str(target),
            "name": target.name,
            "bytes": total,
            "staged": True,
        })
    delivered, keys, reason = await _deliver_pasted_image(session, target, kind)
    return json_response({
        "ok": True,
        "path": str(target),
        "name": target.name,
        "bytes": total,
        "delivered": delivered,
        "keys": keys,
        "reason": reason,
    })


def _query_flag(request: web.Request, name: str) -> bool:
    """A switch sent as ``?name=1`` (or ``true``/``yes``): a body that is the
    image itself leaves nowhere else to put one."""
    return (request.query.get(name) or "").strip().lower() in ("1", "true", "yes")


async def h_session_paste_file(request: web.Request) -> web.Response:
    """Serve one stored paste image back to the dashboard.

    The session input journal names the images a line carried; showing them is
    a ``<img src>`` in the detail panel, which cannot carry an Authorization
    header. It rides the login cookie like every other dashboard fetch (the
    thread images do the same, threads_api.h_image).

    Only names this module writes are opened (PASTE_IMAGE_NAME), so a request
    cannot reach any other file in the session's state directory. The name
    holds a random suffix and never names other bytes, so the answer may be
    cached for good.
    """
    session = _session(request)
    name = request.match_info["file"]
    if not PASTE_IMAGE_NAME.match(name):
        return json_error(404, f"{name!r} is not a stored paste image")
    path = paths.session_dir(session.sdef.name) / "pastes" / name
    if not path.is_file():
        return json_error(404, f"no stored paste image {name!r} for this session")
    return web.FileResponse(path, headers={
        "Content-Type": PASTE_IMAGE_KINDS.get(path.suffix, "application/octet-stream"),
        "Cache-Control": "private, max-age=31536000, immutable",
    })


async def h_opening_image_upload(request: web.Request) -> web.Response:
    """Stage one image for the opening of a session not created yet.

    The create form's Opening task takes images (claunch-jmrmc). The create
    request is JSON, so each image is uploaded here first, as its own raw
    body with its media type in ``Content-Type`` -- the paste route's shape
    and size ceiling -- and the create request names the returned ids in
    ``opening_images``. Staging and claiming are
    :mod:`claude_launcher.daemon.opening_images`.
    """
    kind = (request.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if kind not in opening_images.TYPES:
        return json_error(
            415,
            f"{kind or 'no Content-Type'} is not an image this accepts "
            f"({', '.join(sorted(opening_images.TYPES))})",
        )
    chunks: List[bytes] = []
    total = 0
    async for chunk in request.content.iter_chunked(64 * 1024):
        total += len(chunk)
        if total > PASTE_IMAGE_MAX_BYTES:
            return json_error(
                413,
                f"the image is larger than "
                f"{PASTE_IMAGE_MAX_BYTES // (1024 * 1024)} MiB",
            )
        chunks.append(chunk)
    if not total:
        return json_error(400, "the body carried no image bytes")
    image_id = await asyncio.to_thread(opening_images.stage, chunks, kind)
    return json_response({"id": image_id, "bytes": total, "type": kind}, status=201)


async def _receive_upload(request: web.Request, writer) -> "uploads.Stored":
    """Stream ``request``'s body into ``writer`` (uploads.Writer).

    Gathered into buffers of :data:`UPLOAD_BUFFER` bytes and written off the
    loop: a 2 GiB capture written 64 KiB at a time on the loop would stall
    every other route for as long as the disk takes.
    """
    buf = bytearray()
    try:
        async for chunk in request.content.iter_chunked(64 * 1024):
            buf += chunk
            if len(buf) >= UPLOAD_BUFFER:
                await asyncio.to_thread(writer.write, bytes(buf))
                buf.clear()
        if buf:
            await asyncio.to_thread(writer.write, bytes(buf))
        return await asyncio.to_thread(writer.finish)
    except BaseException:
        await asyncio.to_thread(writer.abort)
        raise


#: How much of an upload is held before it is written (_receive_upload).
UPLOAD_BUFFER = 4 * 1024 * 1024


def _upload_name(request: web.Request) -> str:
    """The file's own name: ``?name=`` (the browser's File.name)."""
    return request.query.get("name") or ""


async def h_upload(request: web.Request) -> web.Response:
    """Stage one file of any kind for a request that names it later
    (claunch-5gpcf): a create form's ``opening_files``, a thread post's
    ``files``. The body is the file itself, its name in ``?name=``; it is
    streamed to disk against ``daemon.upload_max_bytes``. Staging and
    claiming are :mod:`claude_launcher.daemon.uploads`.
    """
    try:
        writer = await asyncio.to_thread(uploads.stage_writer, _upload_name(request))
        stored = await _receive_upload(request, writer)
    except uploads.UploadError as exc:
        return json_error(413 if "larger than" in str(exc) else 400, str(exc))
    return json_response({**stored.record(), "max_bytes": uploads.max_bytes()}, status=201)


async def h_session_upload(request: web.Request) -> web.Response:
    """Store one file for a running session (the session line's 📎).

    Written straight into the session's uploads (no staging: the session
    exists), and answered with the ``line`` that tells the agent where it
    is. Nothing is typed into the session here: the page puts the line in
    the session line, so the person sends it with what they want done
    with the file.
    """
    session = _session(request)
    try:
        writer = await asyncio.to_thread(uploads.session_writer, session.sdef.name, _upload_name(request))
        stored = await _receive_upload(request, writer)
    except uploads.UploadError as exc:
        return json_error(413 if "larger than" in str(exc) else 400, str(exc))
    return json_response({
        **stored.record(),
        "path": str(stored.path),
        "line": uploads.line(stored.name, stored.bytes, stored.path),
    }, status=201)


def _opening_contexts(body: dict) -> List["opening_contexts.Item"]:
    """``body["opening_contexts"]`` checked, as items to store (gds6-bfu7)."""
    try:
        return opening_contexts.check(body.get("opening_contexts"))
    except opening_contexts.ContextError as exc:
        raise onboard.OnboardError(str(exc)) from None


#: The keys a create or spawn request carries for the thread the new session
#: starts in (claunch-m21yg). All three empty is the ordinary case: no thread.
INITIAL_THREAD_KEYS = ("thread_title", "thread_text", "thread_guests")


def _checked_on_created(request, body: dict, name: str):
    """A declarative creation hook, never executable code or a browser callback.

    Kept in the spawn request's spec across approval and daemon restore;
    consumed only by the common create/spawn path, never by session respawn.
    """
    from ..threads import store as thread_store

    hook = body.get("on_created")
    if hook is None:
        return None
    if (not isinstance(hook, dict) or set(hook) != {"thread_guest"}
            or not isinstance(hook["thread_guest"], str) or not hook["thread_guest"].strip()):
        raise onboard.OnboardError("'on_created' must be {thread_guest: <thread id>}")
    tid = hook["thread_guest"].strip()
    by = getattr(request, "gate_actor", None) or actors.from_request(request)
    actor = thread_store.USER if by.get("kind") == actors.USER else by.get("name") or ""
    try:
        thread = request.app["threads"].check_invite(actor, tid, name)
    except thread_store.ThreadError as exc:
        raise onboard.OnboardError(str(exc)) from None
    return tid, actor, thread


#: The workflows whose plan stage asks the parent's accept
#: (``parent-plan-accept``, claunch-pubfq): a child that runs one of them is
#: given its parent-child thread at spawn.
PARENT_CHANNEL_WORKFLOWS = frozenset({"improv-worker-v2"})


def _wants_parent_channel(parent: Optional[str], plan, session, body: dict) -> bool:
    """Whether a new session gets a parent-child thread at spawn: it has a
    parent and runs a workflow that plans under the parent's accept, and it
    is not a reviewer child, a quick-fork (its parent already holds the
    conversation it copies) or a fork in general (down-delegate)."""
    if not parent:
        return False
    if str(getattr(plan, "workflow", "") or "").strip() not in PARENT_CHANNEL_WORKFLOWS:
        return False
    role = str(getattr(plan, "role", "") or body.get("role") or "").strip().lower()
    if role == "reviewer":
        return False
    if body.get("fork") or getattr(session.sdef, "quick_fork_of", None):
        return False
    return True


def _initial_thread(body: dict, name: str, manager) -> Optional[dict]:
    """``{"title", "text", "guests"}`` for the thread the new session starts
    in, or None when the request asked for none.

    Checked before anything is built, like the board answer and the context
    items: an unknown guest, an over-long title or a guest that is the
    session itself is a refused request, never a session that comes up with
    half the arrangement. The limits are the thread store's own, so the
    create path cannot accept something ``POST /api/threads`` would refuse.
    """
    from ..threads import store as thread_store

    def text(key: str) -> str:
        raw = body.get(key)
        if raw is None:
            return ""
        if not isinstance(raw, str):
            raise onboard.OnboardError(f"'{key}' must be text")
        return raw.strip()

    title = text("thread_title")
    first = text("thread_text")
    raw_guests = body.get("thread_guests")
    if raw_guests is None:
        guests: List[str] = []
    elif isinstance(raw_guests, str):
        guests = [g.strip() for g in raw_guests.split(",")]
    elif isinstance(raw_guests, (list, tuple)):
        guests = [g.strip() for g in raw_guests if isinstance(g, str)]
        if len(guests) != len(raw_guests):
            raise onboard.OnboardError("'thread_guests' must be session names")
    else:
        raise onboard.OnboardError("'thread_guests' must be a list of session names")
    # Kept in the order they were written, each once: a session invited twice
    # in one line is one guest, and the store would refuse the second row.
    seen: set = set()
    ordered: List[str] = []
    for guest in guests:
        if guest and guest not in seen:
            seen.add(guest)
            ordered.append(guest)
    if len(title) > thread_store.MAX_TITLE:
        raise onboard.OnboardError(f"a thread title is at most {thread_store.MAX_TITLE} characters")
    if len(first) > thread_store.MAX_BODY:
        raise onboard.OnboardError(f"a thread's first message is at most {thread_store.MAX_BODY} characters")
    if len(ordered) > thread_store.MAX_GUESTS:
        raise onboard.OnboardError(f"at most {thread_store.MAX_GUESTS} guests can be invited to the thread")
    for guest in ordered:
        if guest == name:
            raise onboard.OnboardError(f"{guest} owns the new thread; it cannot be its guest")
        try:
            manager.get(guest)
        except Exception:  # noqa: BLE001 -- no such session on this daemon
            raise onboard.OnboardError(f"no session {guest!r} on this daemon") from None
    if not (title or first or ordered):
        return None
    return {"title": title, "text": first, "guests": ordered}


def _open_initial_thread(request: web.Request, spec: dict, name: str) -> dict:
    """Open the new session's own thread, invite its guests, and return what
    reports it: ``{"id", "title", "guests", "block"}``.

    The store call is the route's (``threads.store.ThreadStore.open``) with
    the dashboard as the actor, because a thread opened for a session that
    does not exist yet is the person's, exactly as one opened from the pane
    is. ``block`` is the ``[claunch thread <id>]`` text the session is first
    told — the same block a user-written opening message produces, so a
    session opened this way answers in its thread rather than in its
    terminal."""
    from ..threads import store as thread_store
    from . import threads_api

    threads = request.app.get("threads") or thread_store.ThreadStore(paths.threads_db())
    user = thread_store.USER
    res = threads.open(user, name, spec["title"], spec["text"] or None)
    tid = res["thread"]["id"]
    invited: List[str] = []
    try:
        for guest in spec["guests"]:
            threads.invite(user, tid, guest)
            invited.append(guest)
    except Exception:
        # Half a guest list is a refusal, not a partial thread: drop what was
        # written so a retry does not find a thread nobody asked for.
        threads.delete_thread(tid)
        raise
    thread = threads.get(tid)
    block = (
        threads_api.user_wrote_text(thread, res["message"], opened=True)
        if res.get("message")
        else f'{threads_api.PREFIX} {tid} "{thread["title"]}"] The user opened this thread '
             f'for you as this session started. Answer in the thread, not the terminal: '
             f'thread_reply(thread_id="{tid}", text=...), the text in markdown.'
    )
    return {"id": tid, "title": thread["title"], "guests": invited, "block": block}


def _drop_initial_thread(request, tid: str) -> None:
    """Remove a thread whose session never started. Best effort: the launch
    failure is the error worth raising, not this cleanup."""
    if not tid:
        return
    try:
        from ..threads import store as thread_store
        threads = request.app.get("threads") or thread_store.ThreadStore(paths.threads_db())
        threads.delete_thread(tid)
    except Exception:  # noqa: BLE001 -- see the docstring
        log.warning("could not drop the initial thread %s", tid, exc_info=True)


def _opening_file_ids(body: dict) -> List[str]:
    """``body["opening_files"]`` checked, as staged ids."""
    try:
        return uploads.check_ids(body.get("opening_files"))
    except uploads.UploadError as exc:
        raise onboard.OnboardError(str(exc)) from None


def _opening_image_ids(body: dict, harness: str) -> List[str]:
    """``body["opening_images"]`` checked, as staged ids.

    Refused for a harness that declares no image transport: the images
    could be stored but never handed over, and a session told about a picture
    it never received starts work on a wrong premise.
    """
    try:
        ids = opening_images.check_ids(body.get("opening_images"))
    except opening_images.OpeningImageError as exc:
        raise onboard.OnboardError(str(exc)) from None
    if ids:
        entry = harness_registry.registry().get(harness or "")
        if not (entry and entry.takes_images):
            raise onboard.OnboardError(
                f"harness {harness or 'unknown'!r} declares no image paste key "
                f"(image_paste_keys) or path transport, so it cannot be handed opening images"
            )
    return ids


def _opening_image_step(session, images, opening: str, *, what: str = "opening images"):
    """The pre-paste step of an opening that carries images, and its text.

    Each image goes into the composer the way the session line's paste does
    (:func:`_deliver_pasted_image`), in order; then the step waits out the
    settle window, so the harness has read the last image off the clipboard
    before the text is pasted behind it and submitted. Runs once: a delivery
    retried after the images went in does not paste them a second time.

    The text is a factory :meth:`Session.deliver` calls after the step. It
    names every image that could not be handed over, with the stored file's
    path, so the agent knows a picture it was meant to see is missing and
    where it is (``what`` names them: a thread message's images use this
    step too, daemon/threads_api.py). An opening with no task text still
    says that images were attached: an empty text would cancel the delivery.
    """
    done = {"ran": False}
    failed: List[str] = []

    async def step() -> None:
        if done["ran"]:
            return
        done["ran"] = True
        for problem in await _paste_image_series(session, images, what=what):
            failed.append(f"- {problem['path']} ({problem['reason']})")

    def text() -> str:
        parts = [opening] if opening else [
            f"{len(images)} image(s) attached to this opening message."
        ]
        if failed:
            parts.append(
                f"These {what} could not be pasted here; the files "
                "are on this machine:\n" + "\n".join(failed)
            )
        return "\n\n".join(parts)

    return step, text


#: How long an opening waits for the harness to show that it took one image
#: (``image_paste_marker``) before it goes on without that evidence.
IMAGE_ATTACH_TIMEOUT = 10.0


def _marker_count(session, marker) -> int:
    return sum(len(marker.findall(line)) for line in session.capture())


async def _await_marker(session, marker, seen: int) -> bool:
    """Wait until the screen shows more ``marker`` matches than ``seen``.

    A pasted image is taken after the paste event: Claude Code reads the
    pasted path and only then draws ``[Image #N]``. Text pasted and submitted
    before that goes out as a message of its own, and the image is left in an
    empty composer (claunch-1lfrh). Counting, rather than looking for any
    match, keeps the second of two images from being satisfied by the first.
    """
    deadline = time.monotonic() + IMAGE_ATTACH_TIMEOUT
    while not session.exited:
        if _marker_count(session, marker) > seen:
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.1)
    return False


#: Held across the clipboard write AND the keystroke that reads it back. The
#: clipboard is one per machine while sessions are many, so without this two
#: pastes racing each other would hand one session the other's image -- the
#: one failure of this route that produces a wrong result instead of an error.
_paste_image_lock = asyncio.Lock()

#: How long the clipboard is left alone after a paste key was sent, before
#: the next image may overwrite it. Sending the key is not the harness reading
#: the clipboard: Claude Code on Windows starts a PowerShell to do that, which
#: takes the better part of a second, so an image written right behind the key
#: can be the one it reads -- the second of two pictures pasted twice, the
#: first never. Several images in a row (the web file picker takes many at
#: once) are exactly that case. The wait is paid by the NEXT paste, and only
#: when it follows within this window; a single paste answers at once. It is
#: machine-wide on purpose, like the lock: a paste into another session
#: overwrites the same clipboard, so it waits too.
PASTE_SETTLE_SECONDS = 3.0

#: ``loop.time()`` before which the clipboard is still being read. Guarded by
#: ``_paste_image_lock``.
_paste_settle = {"until": 0.0}


async def _deliver_pasted_image(session, path, media_type: str):
    """Deliver a stored image using the harness's declared paste transport.

    Answers ``(delivered, keys, reason)``. A failure here is not an error
    response: the file is stored by the time this runs, so the useful answer
    is "stored, not delivered, because X" -- which the web session line shows
    where the person who pressed the key is looking.

    The path transport sends a path in one bracketed paste, which a
    supporting harness converts into an attachment without the clipboard.
    For the clipboard transport, the image keystroke is a property of the
    harness, so it comes from its declaration (``image_paste_keys``) rather
    than from a name check here. An undeclared harness gets nothing sent: a
    chord that means "paste an image" to one program means something else to
    another, and guessing would type that something else into a session.
    """
    entry = harness_registry.registry().get(session.sdef.harness or "")
    if not (entry and entry.takes_images):
        return False, [], (
            f"harness {session.sdef.harness or 'unknown'!r} has no image paste "
            f"key or path transport declared, so the image was stored but not handed over"
        )
    if entry and entry.image_paste_transport == "path":
        # A paste event lets the harness recognize the whole filename, even
        # with spaces. Never send Enter: attaching must preserve the draft.
        if not session.screen.bracketed_paste:
            return False, [], "the session is not ready for an image path paste"
        target = Path(path).resolve()
        pasted_path = (str(target) if entry.image_paste_path_format == "native"
                       else target.as_uri())
        try:
            await session.paste(pasted_path, enter=False)
        except Exception as exc:
            return False, [], f"the image path did not reach the session: {exc}"
        return True, [], ""
    keys = list(entry.image_paste_keys)
    loop = asyncio.get_running_loop()
    async with _paste_image_lock:
        wait = _paste_settle["until"] - loop.time()
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            await clipboard.put_image(path, media_type)
        except clipboard.ClipboardError as exc:
            return False, [], str(exc)
        try:
            await session.send_keys(keys, force=True)
        except Exception as exc:  # the PTY is gone, or the session refused
            return False, keys, f"the keystroke did not reach the session: {exc}"
        _paste_settle["until"] = loop.time() + PASTE_SETTLE_SECONDS
    return True, keys, ""


def _staged_images(session, raw) -> List["opening_images.Image"]:
    """The staged paste images a session-line send names, in order.

    ``raw`` is the request's ``images``: file names this daemon wrote into the
    session's ``pastes/`` folder (``POST .../paste-image?stage=1``). Anything
    else is refused rather than resolved -- a name from a request must never
    become a path this module opens.
    """
    if raw is None or raw == []:
        return []
    if not isinstance(raw, list) or not all(isinstance(n, str) for n in raw):
        raise ValueError("'images' must be a list of staged image names")
    if len(raw) > PASTE_SEND_MAX_IMAGES:
        raise ValueError(
            f"one send carries at most {PASTE_SEND_MAX_IMAGES} images")
    folder = paths.session_dir(session.sdef.name) / "pastes"
    out: List["opening_images.Image"] = []
    for name in raw:
        if not PASTE_IMAGE_NAME.match(name):
            raise ValueError(f"{name!r} is not a staged image of this session")
        path = folder / name
        if not path.is_file():
            raise ValueError(f"no staged image {name!r} for this session "
                             f"-- paste it again")
        kind = PASTE_IMAGE_KINDS.get(path.suffix, "application/octet-stream")
        out.append(opening_images.Image(path, kind))
    return out


def _image_records(images) -> List[dict]:
    """The journal's record of the images a line carried: name, type, size.

    The name is what the journal view fetches back from
    ``GET /api/sessions/{name}/pastes/{file}``; the path is not stored, because
    the folder follows the session and the file name is enough to find it.
    """
    out: List[dict] = []
    for img in images:
        try:
            size = Path(img.path).stat().st_size
        except OSError:
            size = None
        out.append({"name": Path(img.path).name, "type": img.media_type,
                    "bytes": size})
    return out


async def _deliver_queued_images(session, records) -> List[dict]:
    """Hand the images a queued line carried to a session that just came back.

    Called by ``session_input.flush`` through a lazy import: that module owns
    the queue and this one owns the clipboard, and importing api from
    session_input at module load would close the circle.
    """
    folder = paths.session_dir(session.sdef.name) / "pastes"
    images: List["opening_images.Image"] = []
    for rec in records or []:
        name = rec.get("name") if isinstance(rec, dict) else None
        if not isinstance(name, str) or not PASTE_IMAGE_NAME.match(name):
            continue
        path = folder / name
        if not path.is_file():
            log.warning("queued image %s for %r is gone; the line goes without it",
                        path, session.sdef.name)
            continue
        kind = rec.get("type") or PASTE_IMAGE_KINDS.get(
            path.suffix, "application/octet-stream")
        images.append(opening_images.Image(path, kind))
    if not images:
        return []
    return await _paste_image_series(session, images, what="queued line images")


async def _paste_image_series(session, images, *, what: str = "images"):
    """Hand each image to the harness's composer, in order, and wait it out.

    The shape an opening and a session-line send both need: the pictures are
    attached before the text that goes behind them, and the settle window is
    waited out after the last one so the harness has read the clipboard before
    the text is typed. A harness that declares ``image_paste_marker`` is given
    its timeout to show the attachment placeholder; the text goes on either
    way, because a picture that did not attach is not a reason to lose the
    line.

    Returns one record per image that was not handed over:
    ``{name, path, reason}``. The caller decides how to say it -- an opening
    puts it in the delivered text, the session line in its send note.
    """
    entry = harness_registry.registry().get(session.sdef.harness or "")
    marker = (
        re.compile(entry.image_paste_marker)
        if entry and entry.image_paste_marker else None
    )
    failed: List[dict] = []
    for img in images:
        seen = _marker_count(session, marker) if marker else 0
        delivered, _keys, reason = await _deliver_pasted_image(
            session, img.path, img.media_type
        )
        if not delivered:
            log.warning(
                "%s %s for %r not handed over: %s",
                what, img.path, session.sdef.name, reason,
            )
            failed.append({"name": Path(img.path).name, "path": str(img.path),
                           "reason": reason})
        elif marker and not await _await_marker(session, marker, seen):
            log.warning(
                "%s %s for %r: no attachment placeholder within %.0fs; "
                "going on without that evidence",
                what, img.path, session.sdef.name, IMAGE_ATTACH_TIMEOUT,
            )
    wait = _paste_settle["until"] - asyncio.get_running_loop().time()
    if wait > 0:
        await asyncio.sleep(wait)
    return failed


def _keys_payload(session, nbytes: int, **extra) -> dict:
    out = {"ok": True, "bytes": nbytes}
    out.update(extra)
    if session.sdef.score_goal:
        out["score_goal"] = score_goal.view(session.sdef)
    return out


def _apply_score_feedback(request, session, kind: str) -> None:
    changes = score_goal.apply(session.sdef, kind)
    if changes:
        session.sdef = replace(session.sdef, **changes)
        request.app["manager"].persist()


async def h_session_keys(request: web.Request) -> web.Response:
    session = _session(request)
    body = await _json_body(request)
    force = body.get("force", False)
    if not isinstance(force, bool):
        return json_error(400, "'force' must be a boolean")
    request_id = body.get("input_id")
    if request_id is not None and (
        not isinstance(request_id, str) or not request_id.strip()
    ):
        return json_error(400, "'input_id' must be a non-empty string")
    # One point of operator feedback may ride with an input send. It applies
    # only when that send actually lands — never on a duplicate replay and
    # never when nothing was delivered.
    try:
        feedback = score_goal.feedback(body.get("feedback", "none"))
    except ValueError as exc:
        return json_error(400, str(exc))
    if feedback != "none" and not session.sdef.score_goal:
        return json_error(409, "score goal is not enabled for this session")
    if request_id is not None:
        prior = session_input.latest(session.sdef.name, request_id)
        if prior and (prior.get("status") == "sent"
                      or session_input.delivering(session.sdef.name, request_id)):
            return json_response(_keys_payload(session, 0, duplicate=True))
    # Images the session line held for this send (claunch-wxmcw): each was
    # staged by `POST .../paste-image?stage=1` and is handed to the composer
    # here, right ahead of the text, so a picture pasted into the line lands
    # with the words it was pasted for instead of attaching to whatever the
    # session was doing at that moment. A send may be images alone.
    try:
        images = _staged_images(session, body.get("images"))
    except ValueError as exc:
        return json_error(400, str(exc))
    image_records = _image_records(images)
    if request_id is not None and (
        session.exited or getattr(session, "held_at", None)
        or session_input.pending(session.sdef.name)
        or session_input.flushing(session.sdef.name)
    ):
        return _queue_session_input(request, session, body, request_id,
                                    feedback, images=image_records)
    paste = body.get("paste")
    if paste is not None:
        if not isinstance(paste, str):
            return json_error(400, "'paste' must be a string")
        if getattr(session, "held_at", None):
            session = await request.app["manager"].wake_async(session.sdef.name, by="input")
            await session.await_input_ready()
        # A paste is text by definition: like send_keys with text, it queues
        # behind a human typing at this terminal rather than splicing into
        # their half-written line — and refuses outright rather than typing
        # over a composer that never emptied (see Session.send_keys).
        #
        # 'force' carries the same operator meaning it has for keys: the web
        # session line sends a multi-line composition this way (a newline in
        # the keys path would submit the block a line at a time), so it must
        # not turn into a 30s wait or a 409 on a busy session.
        quiet = await session.await_keyboard_quiet(
            terminal_only=True,
            timeout=session_mod.FORCE_TYPING_GRACE if force else None,
        )
        if not quiet and session.draft_open():
            if force:
                await session.submit_open_draft()
            else:
                return json_error(
                    409,
                    f"session {session.sdef.name!r}: someone is typing there "
                    f"right now — nothing was pasted. Retry in a moment.",
                )
        if request_id is not None:
            prior = session_input.latest(session.sdef.name, request_id)
            if prior and prior.get("status") == "sent":
                return json_response(_keys_payload(session, 0, duplicate=True))
            session_input.write(session.sdef.name, "input_accepted",
                                request_id=request_id, text=paste,
                                status="accepted", pid=session.pid,
                                images=image_records)
        failed_images: List[dict] = []
        if images:
            failed_images = await _paste_image_series(
                session, images, what="session line images"
            )
        try:
            data = await session.paste(paste, enter=bool(body.get("enter")))
        except Exception:
            if request_id is not None:
                session_input.write(session.sdef.name, "input_failed",
                                    request_id=request_id, text=paste,
                                    status="failed", pid=session.pid,
                                    images=image_records)
            raise
        if request_id is not None:
            session_input.write(session.sdef.name, "input_sent",
                                request_id=request_id, text=paste,
                                status="sent", pid=session.pid,
                                images=image_records)
        _apply_score_feedback(request, session, feedback)
        return json_response(_keys_payload(session, len(data),
                                           images_failed=failed_images))
    keys = body.get("keys")
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        return json_error(400, "'keys' must be a list of strings")
    if getattr(session, "held_at", None):
        session = await request.app["manager"].wake_async(session.sdef.name, by="input")
        await session.await_input_ready()
    audit_text = keys[0] if request_id and len(keys) == 2 and keys[1] == "Enter" else None
    if request_id is not None:
        if audit_text is None:
            return json_error(400, "'input_id' requires [text, 'Enter'] keys")
        prior = session_input.latest(session.sdef.name, request_id)
        if prior and prior.get("status") == "sent":
            return json_response(_keys_payload(session, 0, duplicate=True))
        session_input.write(session.sdef.name, "input_accepted",
                            request_id=request_id, text=audit_text,
                            status="accepted", pid=session.pid,
                            images=image_records)
    failed_images: List[dict] = []
    if images:
        # The attachments go in ahead of the line, so the same rule the text
        # follows has to hold for them: not into a composer somebody is
        # writing in, and with 'force' the operator's draft is submitted
        # rather than typed over.
        quiet = await session.await_keyboard_quiet(
            terminal_only=True,
            timeout=session_mod.FORCE_TYPING_GRACE if force else None,
        )
        if not quiet and session.draft_open():
            if force:
                await session.submit_open_draft()
            else:
                return json_error(
                    409,
                    f"session {session.sdef.name!r}: someone is typing there "
                    f"right now — nothing was sent. Retry in a moment.",
                )
        failed_images = await _paste_image_series(
            session, images, what="session line images"
        )
    try:
        data = await session.send_keys(
            keys, literal=bool(body.get("literal")), force=force
        )
    except Exception:
        if request_id and audit_text is not None:
            session_input.write(session.sdef.name, "input_failed",
                                request_id=request_id, text=audit_text,
                                status="failed", pid=session.pid,
                                images=image_records)
        raise
    if request_id and audit_text is not None:
        session_input.write(session.sdef.name, "input_sent",
                            request_id=request_id, text=audit_text,
                            status="sent", pid=session.pid,
                            images=image_records)
    _apply_score_feedback(request, session, feedback)
    return json_response(_keys_payload(session, len(data),
                                       images_failed=failed_images))


def _queue_session_input(request, session, body: dict, request_id: str,
                         feedback: str, *, images: Optional[List[dict]] = None
                         ) -> web.Response:
    """The session-line send for a session that has exited: record the line
    as ``queued`` in its input journal and answer 202. The manager types it
    when the session is launched again (``session_input.flush``).

    Only the operator's session line queues (it always carries ``input_id``);
    a bare keys call to an exited session still fails, because a caller with
    no durable id has nothing to see the queued line by.

    ``images`` are the staged images the line carried. They are recorded with
    it and handed over by the flush, ahead of the text, so a line that waited
    for a relaunch still arrives with its picture.
    """
    name = session.sdef.name
    if getattr(session, "archived_at", None):
        return json_error(
            409, f"session {name!r} is archived — nothing was queued; "
                 f"resume it first")
    if feedback != "none":
        return json_error(
            409, "a reward/penalty point cannot ride a queued line — it applies "
                 "only to input that lands; nothing was queued")
    paste = body.get("paste")
    if paste is not None:
        if not isinstance(paste, str):
            return json_error(400, "'paste' must be a string")
        text = paste
    else:
        keys = body.get("keys")
        if not (isinstance(keys, list) and len(keys) == 2
                and isinstance(keys[0], str) and keys[1] == "Enter"):
            return json_error(400, "'input_id' requires [text, 'Enter'] keys")
        text = keys[0]
    prior = session_input.latest(name, request_id)
    if prior:
        if prior.get("status") == "queued" and getattr(session, "held_at", None):
            request.app["manager"].wake_soon(name, by="input")
        return json_response({"ok": True, "bytes": 0, "duplicate": True,
                              "status": prior.get("status")})
    session_input.queue(name, request_id=request_id, text=text,
                        images=list(images or []))
    waiting = session_input.pending(name)
    # A respawn can land between reading the record and writing the line:
    # the new incarnation's launch-time flush found nothing, so start one.
    manager = request.app["manager"]
    try:
        current = manager.get(name)
    except Exception:  # noqa: BLE001 — cleared meanwhile; stays queued
        current = None
    if current is not None and getattr(current, "held_at", None):
        manager.wake_soon(name, by="input")
    elif current is not None and not current.exited:
        manager.flush_queued_input(current)
    return json_response({
        "ok": True, "bytes": 0, "queued": True, "input_id": request_id,
        "position": len(waiting),
    }, status=202)


async def h_session_input_journal(request: web.Request) -> web.Response:
    """Recent durable submissions made through the session-line control.

    ``entries`` is the raw event log; ``requests`` folds it to one row per
    submitted line with its current status (queued / accepted / sent /
    failed / cancelled), which is what the panel shows.
    """
    session = _session(request)
    try:
        limit = int(request.query.get("limit", "50"))
    except ValueError:
        return json_error(400, "'limit' must be an integer")
    name = session.sdef.name
    return json_response({
        "session": name,
        "entries": session_input.read(name, limit=limit),
        "requests": session_input.requests(name, limit=limit),
        "queued": len(session_input.pending(name)),
    })


async def h_session_input_cancel(request: web.Request) -> web.Response:
    """Withdraw a line that is still queued for an exited session."""
    session = _session(request)
    name = session.sdef.name
    request_id = request.match_info["request_id"]
    entry = session_input.cancel(name, request_id)
    if entry is None:
        prior = session_input.latest(name, request_id)
        if prior is None:
            return json_error(404, f"no input {request_id!r} for {name!r}")
        return json_error(
            409, f"input {request_id!r} is {prior.get('status')!r}, not "
                 f"queued — only a queued line can be withdrawn")
    return json_response({"ok": True, "entry": entry})


async def h_session_deliver(request: web.Request) -> web.Response:
    """Hand a message to the agent in this session — the out-of-process door
    to :meth:`Session.deliver`, for senders that live outside the daemon (the
    CLI's cflow nudges). ``defer: true`` accepts the message into the session's
    in-memory queue and returns immediately with ``queued``, not a delivery
    receipt. ``/keys`` stays the raw keyboard passthrough."""
    session = _session(request)
    body = await _json_body(request)
    text = body.get("text")
    if not isinstance(text, str) or not text:
        return json_error(400, "'text' must be a non-empty string")
    if body.get("defer") is True:
        if cflow_clock.is_held(session):
            # A held session wakes for it and takes it once back (the CLI's
            # cflow nudges, claunch-2xyjw); acceptance is not a receipt here
            # either.
            queued = request.app["manager"].wake_soon(
                session.sdef.name, by="deliver", deliver=text)
            return json_response({"ok": True, "queued": queued, "delivered": False,
                                  "woken": queued})
        queued = session.queue_delivery(text)
        return json_response({"ok": True, "queued": queued, "delivered": False})
    delivered = await session.deliver(text)
    return json_response({"ok": True, "delivered": delivered})


async def h_session_pr_preview(request: web.Request) -> web.Response:
    """What the PR wizard shows before it asks anything: the session's
    directory as git sees it (checkout branch, HEAD, uncommitted counts,
    remotes) and whether ``gh`` can open a pull request there. Off the loop:
    a handful of git processes and a ``gh auth status`` per host."""
    session = _session(request)
    cwd = _session_cwd(session)
    if not cwd:
        return json_error(400, "this session runs in no directory of its own")
    doc = await asyncio.to_thread(prflow.preview, cwd, session=session.sdef.name)
    doc["monitor_workflow"] = PR_MONITOR_WORKFLOW
    doc["monitor_available"] = await asyncio.to_thread(_pr_monitor_declared, cwd)
    return json_response(doc)


#: The bundled workflow the wizard's second checkbox spawns a child on. The
#: bundle is not a search layer (see ``cflow.state.bundled_workflows_dir``),
#: so the name has to be *declared* where the session works -- the global
#: layer ``claunch cflow update`` fills, or the project layer -- before a
#: child can be started on it; the preview says which it is.
PR_MONITOR_WORKFLOW = "improv-worker-pr-monitor"


def _pr_monitor_declared(cwd: str) -> bool:
    """Whether :data:`PR_MONITOR_WORKFLOW` resolves for a session in ``cwd``."""
    try:
        return any(n == PR_MONITOR_WORKFLOW for n, _ in cflow_state.list_workflows(cwd))
    except Exception:  # an unreadable layer is "not offered", not a 500
        return False


async def _spawn_pr_monitor(
    request: web.Request, session, result: dict, warnings: list
) -> Optional[dict]:
    """The wizard's second checkbox: a child of ``session`` that watches the
    PR just opened and reports back.

    Only after a push that produced a PR -- a monitor with nothing to watch
    is a session that starts and ends. The child is spawned through the same
    two halves as ``POST /children`` (:meth:`SessionManager.stage_child`,
    :func:`_onboard_and_launch`) so it inherits the parent's harness,
    profile, directory and mesh like any other child; what differs is the
    daemon's own say-so on the way in:

    * ``exempt_depth=True`` -- the tree's count limits do not apply. A
      worker three levels down that opens a PR still gets it watched; the
      watcher is not the fan-out the limits exist for. The keyword never
      comes from a request body (see :func:`spawn.check`).
    * no board issue (``beads: false``): the monitor works nobody's issue,
      and the wizard's own PR is not a round on the board. The parent's
      issue id rides in the run context for the final comment instead.
    * the facts go in as the run's ``context`` (JSON): the monitor workflow
      is a standalone run, and a standalone run starts with context, not
      inputs (:mod:`cflow.model`).

    A refusal (policy off, workflow not declared, harness failure) is a
    warning on the wizard's answer rather than a failed request: the push
    and the PR have already happened, and the body says so.
    """
    manager: SessionManager = request.app["manager"]
    parent = session.sdef.name
    pr = result.get("pr") or {}
    if not (result.get("ok") and pr.get("url")):
        warnings.append("monitor: no pull request was opened -- nothing to watch, nothing spawned")
        return None
    if not _pr_monitor_declared(session.sdef.cwd):
        warnings.append(
            f"monitor: workflow {PR_MONITOR_WORKFLOW!r} is not declared for "
            f"{session.sdef.cwd} (run 'claunch cflow update' to install the "
            "bundled copy) -- nothing spawned"
        )
        return None
    facts = {
        "pr_url": pr.get("url", ""),
        "pr_number": pr.get("number"),
        "branch": result.get("branch", ""),
        "tip": result.get("tip", ""),
        "remote": result.get("remote", ""),
        "repo": result.get("repo", ""),
        "base": result.get("base", ""),
        "parent": parent,
        "issue": session.sdef.issue or "",
    }
    body = {
        "workflow": PR_MONITOR_WORKFLOW,
        "role": "worker",
        "beads": False,
        "context": json.dumps(facts, ensure_ascii=False),
        "task": (
            f"Watch pull request {facts['pr_url']} (branch "
            f"{facts['remote']}/{facts['branch']} @ {facts['tip'][:8]}) and report "
            f"to {parent}. Report-only: never rebase, push, merge or touch this "
            "directory's checkout -- it is the parent's working tree. The facts "
            "are the run's context (JSON); the workflow says what to do with them."
        ),
    }
    try:
        child = await manager.stage_child_async(
            parent, body, warnings=warnings, exempt_depth=True,
            created_by=actors.with_reason(actors.from_request(request), "pr-monitor"),
        )
    except spawn_mod.SpawnDenied as exc:
        warnings.append(f"monitor: spawn refused -- {exc}")
        return None
    except (ManagerError, HarnessError, ValueError, TypeError) as exc:
        warnings.append(f"monitor: could not stage a child -- {exc}")
        return None
    try:
        arranged = await _onboard_and_launch(request, child, body, parent=parent)
    except (onboard.OnboardError, HarnessError, ValueError, TypeError) as exc:
        warnings.append(f"monitor: the child could not be started -- {exc}")
        return None
    # ``_onboard_and_launch`` reports each leg beside the session: the run
    # leg is ``workflow`` -- ``{ok, workflow, scope, step}`` when it started,
    # ``{ok: False, error}`` when the engine refused. A child that exists
    # but runs nothing is still a child, so that is a warning, not a None.
    leg = arranged.get("workflow") if isinstance(arranged, dict) else None
    started = bool(isinstance(leg, dict) and leg.get("ok"))
    if not started:
        warnings.append(
            f"monitor: child {child.sdef.name} was started but its run was not -- "
            f"{(leg or {}).get('error') if isinstance(leg, dict) else 'no run leg reported'}"
        )
    return {
        "session": child.sdef.name,
        "workflow": PR_MONITOR_WORKFLOW,
        "run_started": started,
    }


async def h_session_pr(request: web.Request) -> web.Response:
    """Push what the session's directory holds under a new branch name and
    open the pull request -- the wizard's confirm button.

    Body: the form (``remote``, ``base``, ``branch``, ``title``, ``body``,
    ``draft``, ``include_uncommitted``, ``force``) plus two switches that are
    about the *session* rather than the push: ``report`` types the outcome
    into its terminal (:func:`prflow.report_block` through
    :meth:`Session.deliver`), and ``monitor`` spawns a child session on
    :data:`PR_MONITOR_WORKFLOW` that watches the PR and reports back
    (:func:`_spawn_pr_monitor`). ``monitor`` is gated on ``report`` -- a
    watcher for a session that was not even told about the PR makes no
    sense, and the form greys it the same way -- and on a PR actually
    having been opened. The monitor is spawned *before* the report is
    typed, so the block names the child. The push result is the body
    whatever happened: ``ok`` false with ``failed``/``error`` is a step
    that was refused, not a request that was malformed, so it is a 200 with
    a step list rather than an error the form would have to parse out of a
    message.
    """
    session = _session(request)
    cwd = _session_cwd(session)
    if not cwd:
        return json_error(400, "this session runs in no directory of its own")
    body = await _json_body(request)
    name = session.sdef.name
    result = await asyncio.to_thread(prflow.run, cwd, body, session=name)
    warnings: list = []
    try:
        await asyncio.to_thread(session_prs.record, name, result, body)
        # An exited row is kept and its files looked at every CHECK_TTL
        # seconds (claunch-lcwv3): this record shows on the next poll.
        exited_rows.expire(name)
    except OSError as exc:
        warnings.append(f"PR record: {exc}")
    monitor = None
    if body.get("monitor"):
        if not body.get("report"):
            warnings.append("monitor: needs the report checkbox -- nothing spawned")
        elif session.exited:
            warnings.append("monitor: the session has exited; nothing spawned")
        else:
            monitor = await _spawn_pr_monitor(request, session, result, warnings)
    if monitor:
        result["monitor"] = monitor
    delivered = None
    if body.get("report"):
        if session.exited and not getattr(session, "held_at", None):
            warnings.append("report: the session has exited; nothing was delivered")
        else:
            delivered = await session.deliver(prflow.report_block(result))
    return json_response({**result, "delivered": delivered, "warnings": warnings})


async def h_session_notice(request: web.Request) -> web.Response:
    """Show a line to whoever is looking at this session — the out-of-process
    door to :meth:`Session.notify`. Nothing reaches the PTY: ``/deliver`` is
    for the agent, this is for the person watching it. Body: ``text``
    (required), ``ttl`` seconds (optional, clamped), ``level`` (``info`` /
    ``warn`` / ``error``). ``viewers`` in the answer is how many sockets were
    sent it; 0 means nobody was looking and the line is gone."""
    session = _session(request)
    body = await _json_body(request)
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        return json_error(400, "'text' must be a non-empty string")
    ttl = body.get("ttl")
    if ttl is not None and not isinstance(ttl, (int, float)):
        return json_error(400, "'ttl' must be a number of seconds")
    level = body.get("level", "info")
    if level not in notice_mod.LEVELS:
        return json_error(400, "'level' must be one of " + ", ".join(notice_mod.LEVELS))
    viewers = session.notify(text, ttl=ttl, level=level)
    return json_response({"ok": True, "viewers": viewers})


async def h_session_line_sync(request: web.Request) -> web.Response:
    """The session line's shared state (:mod:`line_sync`).

    GET answers the state. POST changes it: ``mode`` (``local`` /
    ``remote``) switches the session -- every viewer is moved with it -- and
    ``text`` (with ``if_text`` for a conditional write) replaces the shared
    text, which is refused with 409 while the session is ``local``. ``client``
    is the writing page's own id, echoed back so it can tell its write from
    somebody else's. Either change goes out to every attached viewer as a
    ``line_sync`` frame; ``viewers`` says how many."""
    session = _session(request)
    name = session.sdef.name
    if request.method == "GET":
        return json_response(line_sync.get(name).frame())
    body = await _json_body(request)
    client = str(body.get("client") or "")[:64]
    mode = body.get("mode")
    has_text = "text" in body
    if mode is None and not has_text:
        return json_error(400, "give 'mode' or 'text'")
    changed = False
    try:
        if mode is not None:
            _, moved = line_sync.set_mode(name, mode, client=client)
            changed = changed or moved
        if has_text:
            if_text = body.get("if_text")
            if if_text is not None and not isinstance(if_text, str):
                return json_error(400, "'if_text' must be a string")
            _, wrote = line_sync.set_text(
                name, body.get("text"), client=client, if_text=if_text
            )
            changed = changed or wrote
    except line_sync.LineSyncError as exc:
        status = 409 if isinstance(exc, line_sync.NotRemote) else 400
        return json_error(status, str(exc))
    state = line_sync.get(name)
    viewers = line_sync.publish(session, state) if changed else 0
    return json_response({**state.frame(), "changed": changed, "viewers": viewers})


async def h_session_rebrief(request: web.Request) -> web.Response:
    """The session's re-briefing, composed fresh from daemon state.

    See :mod:`rebrief` for what goes in it and why. GET returns the text and
    touches nothing — the SessionStart hook prints it to claude, the MCP tool
    and CLI hand it to the agent that asked. POST delivers the same text into
    the session's own terminal instead, best-effort like every delivery; an
    empty composition is reported rather than typed, so pressing the button on
    a bare session does not paste an empty message into it.

    ``GET ?id=`` is the narrow door onto the same state: one addressed block
    by its content id (:func:`rebrief.recall`), for an agent that a reminder
    told the id of and that cannot find the text in its own context. It is
    deliberately not a POST — a pull is the agent's own turn, and nothing
    about it belongs in someone else's terminal. ``GET ?pack=`` is the same
    kind of pull for an mcp- prompt pack the session was not given at
    creation (:func:`rebrief.load_pack`).
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    ident = (request.query.get("id") or "").strip()
    pack = (request.query.get("pack") or "").strip()
    if request.method == "GET" and pack:
        # An mcp- prompt pack, loaded on demand whether or not it was ticked
        # at creation (rebrief.load_pack, claunch-6esft).
        return json_response(
            {
                "session": name,
                **await asyncio.to_thread(
                    rebrief.load_pack, name, pack, manager=manager
                ),
            }
        )
    if request.method == "GET" and ident:
        manager.get(name)  # unknown session refused here, as compose does
        return json_response(
            {
                "session": name,
                **rebrief.recall(
                    name, ident, manager=manager, mesh_mgr=_mesh_mgr(request)
                ),
            }
        )
    block = rebrief.compose(name, manager=manager, mesh_mgr=_mesh_mgr(request))
    if request.method == "GET":
        return json_response({"session": name, "block": block})
    if not block:
        return json_response({"ok": True, "delivered": False, "empty": True})
    delivered = await manager.get(name).deliver(block)
    return json_response({"ok": True, "delivered": delivered, "empty": False})


async def h_session_retrospective(request: web.Request) -> web.Response:
    """The retrospective pack, for a session that is already running.

    An on-demand prompt pack (prompt_packs.on_demand_block): the copy the
    session's workspace installed, else claunch's. GET returns the text and
    touches nothing -- a run's last node has the agent pull it with
    ``claunch retro --print``. POST types it into the session's terminal, the
    person's door for a session whose run did not end normally. ``?pack=``
    names another on-demand pack; an opening pack is refused (400).

    A POST of the retrospective pack heads the block with
    ``retrospection: trigger=manual, auto record=<bool>`` (claunch-lmnlv): the
    pack records the result on the Retrospection page and takes ``auto`` from
    that line. ``?auto=0`` (``claunch retro --review``) leaves it a wrap-up
    draft for the person; the default records it at once, since the person
    sending it is the one who asked. A GET carries no such line: the run's
    node gives its own input instead.
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    session = manager.get(name)
    pack_id = (request.query.get("pack") or prompt_packs.RETROSPECTIVE).strip()
    owner = workspaces.owning(str(session.sdef.cwd))
    try:
        block = await asyncio.to_thread(
            prompt_packs.on_demand_block,
            Path(owner.path) if owner is not None else None,
            pack_id,
        )
    except prompt_packs.PackError as exc:
        return json_error(400, str(exc))
    if request.method == "GET":
        return json_response({"session": name, "pack": pack_id, "block": block})
    auto = None
    if pack_id == prompt_packs.RETROSPECTIVE:
        auto = request.query.get("auto", "1").strip().lower() not in ("0", "false", "no")
        block = prompt_packs.with_header_line(
            block, f"retrospection: trigger=manual, auto record={'true' if auto else 'false'}")
    delivered = await session.deliver(block)
    doc = {"ok": True, "session": name, "pack": pack_id, "delivered": delivered}
    if auto is not None:
        doc["auto_record"] = auto
    return json_response(doc)


async def h_session_packs(request: web.Request) -> web.Response:
    """The session's prompt packs, for the web UI's packs pane.

    GET returns what :func:`session_packs.view` draws: the packs the opening
    carried, the others the session could be sent, and the sends recorded so
    far. ``GET ?pack=`` returns the block sending that pack would type, so the
    pane previews exactly what goes in. POST ``{"pack": id}`` types it into
    the terminal once and records the send (claunch-6esft.1); nothing is
    written to the session definition. A delivered mcp- or other pack the
    opening did not carry is also held, so the session reminder names its id
    and ``rebrief`` serves it back after a compaction
    (:func:`session_packs.held_entries`); ``DELETE ?pack=`` stops holding it.
    An on-demand pack is not held: it asks for work once.
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    session = manager.get(name)
    if request.method == "DELETE":
        pack = (request.query.get("pack") or "").strip().lower()
        dropped = await asyncio.to_thread(session_packs.drop, name, pack)
        return json_response({"ok": True, "session": name, "pack": pack, "dropped": dropped})
    if request.method == "GET":
        pack = (request.query.get("pack") or "").strip()
        if not pack:
            return json_response(
                await asyncio.to_thread(session_packs.view, name, manager=manager)
            )
    else:
        body = await _json_body(request)
        pack = body.get("pack")
        if not isinstance(pack, str) or not pack.strip():
            return json_error(400, "'pack' must be a prompt pack id")
    try:
        block, how, text = await asyncio.to_thread(
            session_packs.block_for, name, pack, manager=manager
        )
    except prompt_packs.PackError as exc:
        return json_error(400, str(exc))
    pack_id = pack.strip().lower()
    if request.method == "GET":
        return json_response({
            "session": name, "pack": pack_id, "how": how, "block": block,
            "text_id": session_packs.text_id_of(block),
        })
    delivered = await session.deliver(block)
    row = session_packs.sent_row(pack_id, how, block, delivered)
    keep = text if how in (session_packs.MCP, session_packs.OTHER) else None
    await asyncio.to_thread(session_packs.record_sent, name, row, keep)
    return json_response({"ok": True, "session": name, **row})


#: How long a re-injection waits for the terminal to take the block. A session
#: that has been up latches input readiness, so what remains is the composer's
#: grace (``FORCE_TYPING_GRACE``) and the paste; the bound exists so a harness
#: that never reads answers the panel instead of holding the request open.
OPENING_DELIVER_TIMEOUT = 90.0


async def h_session_contexts(request: web.Request) -> web.Response:
    """The context items this session was created with (gds6-bfu7): each
    one's number, title, size and path, without the text. Read by the detail
    panel's Opening task section and by the MCP ``context_list`` tool."""
    session = _session(request)
    name = session.sdef.name
    items = await asyncio.to_thread(opening_contexts.listing, name)
    return json_response({"session": name, "items": items})


async def h_session_context(request: web.Request) -> web.Response:
    """One context item's text, a window of it at a time: ``offset`` (in
    characters) and ``max_chars`` page through an item larger than one
    answer; ``next_offset`` says where the next window starts."""
    session = _session(request)
    name = session.sdef.name
    try:
        n = int(request.match_info["n"])
        offset = int(request.query.get("offset") or 0)
        raw_max = request.query.get("max_chars")
        max_chars = int(raw_max) if raw_max not in (None, "") else None
    except ValueError:
        return json_error(400, "n, offset and max_chars must be whole numbers")
    try:
        item = await asyncio.to_thread(
            opening_contexts.read, name, n, offset=offset, max_chars=max_chars)
    except opening_contexts.ContextError as exc:
        return json_error(404, str(exc))
    return json_response({"session": name, **item})


async def h_session_opening(request: web.Request) -> web.Response:
    """The opening this session was created with: read it, or type it in again.

    A session's opening is handed over once, at creation, and is never
    replayed (``SessionDef.task`` says so in its own comment). When that one
    delivery does not land -- the harness was not reading yet, or the paste's
    Enter was swallowed -- the agent sits with no idea what it exists for and
    nothing in the dashboard offers to hand it over again. This is that offer:
    the block the daemon actually composed (``daemon/session_opening.py``),
    not a description of it.

    GET returns the text and where it came from: ``recorded`` is the bytes
    handed over at creation; ``recomposed`` is a session older than the record
    (its prompt packs and opening task, and nothing that no record can
    rebuild); ``none`` is a session with no opening at all. ``transport``
    says how the original travelled -- ``argv`` means the harness took it as
    a command-line argument and there was never a paste to lose, so a second
    hand-over is a second copy and the panel asks before sending one.
    POST delivers the same text with ``force`` -- the press is a person's, and
    a start that never landed is the case where waiting for a clear composer
    can mean waiting forever. Nothing is written to the definition by either
    call.
    """
    session = _session(request)
    name = session.sdef.name
    found = await asyncio.to_thread(session_opening.view, name, session.sdef)
    body = {
        "session": name,
        "source": found["source"],
        "chars": found["chars"],
        "images": found["images"],
        "recorded_at": found["at"],
        # How the opening actually travelled: a harness that takes it as an
        # argument never had a paste to lose, and handing it over again types
        # a second copy. Read off the argv the session started with, like
        # onboard.open_with does, so a block that did not fit the command line
        # reads as ``typed`` -- which is what it was.
        "transport": (
            "argv" if carries_opening(getattr(session, "argv", None) or [],
                                       found["text"]) else "typed"
        ),
    }
    if request.method == "GET":
        return json_response({**body, "text": found["text"]})
    if not found["text"].strip():
        return json_response({**body, "ok": True, "delivered": False, "empty": True,
                              "reason": "this session has no opening to hand over"})
    if session.exited:
        return json_response({**body, "ok": False, "delivered": False,
                              "reason": "the session is not running"})
    try:
        delivered = await asyncio.wait_for(
            session.deliver(found["text"], force=True),
            timeout=OPENING_DELIVER_TIMEOUT,
        )
    except asyncio.TimeoutError:
        # `deliver` can be cancelled mid-paste, so this says what was NOT
        # confirmed rather than what was not written: the caller may have to
        # look at the terminal before pressing again.
        return json_response(
            {**body, "ok": True, "delivered": False, "reason":
             f"no delivery was confirmed within {OPENING_DELIVER_TIMEOUT:.0f}s"})
    return json_response({
        **body, "ok": True, "delivered": bool(delivered),
        "reason": "" if delivered else "the session did not take it: it is not reading input",
    })


async def h_session_opening_attachments(request: web.Request) -> web.Response:
    """The images and uploaded files this session's opening carried
    (``session_opening.attachments``), so the detail panel can show them
    under the opening task. Each entry is named, not served: the two routes
    below serve the bytes."""
    session = _session(request)
    name = session.sdef.name
    found = await asyncio.to_thread(session_opening.attachments, name)
    return json_response({"session": name, **found})


async def h_session_opening_image(request: web.Request) -> web.Response:
    """One image the opening carried, as an image the browser can draw."""
    session = _session(request)
    name = session.sdef.name
    image = request.match_info["image"]
    # Only images this opening names: the folder may hold an earlier
    # same-name session's (session_opening.image_names).
    named = image in await asyncio.to_thread(session_opening.image_names, name)
    path = (await asyncio.to_thread(opening_images.claimed_path, name, image)) if named else None
    if path is None:
        return json_response(
            {"error": f"{session.sdef.name}'s opening has no image {image}"}, status=404)
    return web.FileResponse(path, headers={
        "Content-Type": opening_images.media_type(image),
        # The name carries a random id and never names other bytes.
        "Cache-Control": "private, max-age=31536000, immutable",
    })


async def h_session_opening_file(request: web.Request) -> web.Response:
    """One uploaded file the opening carried, as a download. Only files the
    recorded opening names: the session's uploads folder also holds files
    sent later from the session line, and this route is the opening's."""
    session = _session(request)
    name = session.sdef.name
    fid, fname = request.match_info["fid"], request.match_info["fname"]
    found = await asyncio.to_thread(session_opening.read, name)
    named = any(f.get("id") == fid and f.get("name") == fname
                for f in (found or {}).get("files") or [])
    path = (await asyncio.to_thread(uploads.session_file, name, fid, fname)) if named else None
    if path is None:
        return json_response(
            {"error": f"{name}'s opening has no file {fid}/{fname}"}, status=404)
    return web.FileResponse(path, headers={
        "Content-Type": "application/octet-stream",
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(fname),
    })


async def h_session_conversation(request: web.Request) -> web.Response:
    """Record the conversation id the harness says this session is on.

    Body: ``{"conversation_id": ..., "source": ..., "transcript_path": ...}``.
    ``conversation_id`` is required; the rest is carried into the log line.
    The caller is the session's own SessionStart hook (``claunch rebrief``
    reads claude's hook payload off stdin and posts it here), and the moment
    it matters is ``/clear``: claude continues in a new conversation under a
    new id, and until the daemon hears of it a restore reopens the old one and
    the transcript page reads it. Reporting the id already pinned is a no-op
    (``/compact`` keeps the id), so the hook can post unconditionally.
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    conversation_id = str(body.get("conversation_id") or "").strip()
    if not conversation_id:
        return json_error(400, "'conversation_id' is required")
    source = str(body.get("source") or "")
    try:
        outcome = manager.repin_conversation(
            name, conversation_id, source=source,
        )
    except ManagerError as exc:
        return json_error(404, str(exc))
    if source in ("compact", "clear"):
        # Signal 1 of the session-wide compaction estimate: the hook fires
        # once the context was compacted or cleared (``/clear`` counts as a
        # compaction, compaction_state).
        try:
            compaction_state.TRACKER.record(
                name, compaction_state.SIGNAL_HOOK, detail=f"SessionStart:{source}",
            )
        except Exception:  # noqa: BLE001 - the estimate never fails the pin
            log.debug("compaction hook signal for %r not recorded", name, exc_info=True)
    return json_response({"ok": True, "session": name, **outcome})


async def h_compaction(request: web.Request) -> web.Response:
    """The session-wide compaction estimate (:mod:`compaction_state`).

    One row per session the daemon has heard a signal for: the verdict seq,
    when and from which signal the last compaction was estimated, signal
    counts, the consumers' acknowledgements, and the ``detection`` counters
    (hook verdicts the context size also saw). ``?session=<name>`` narrows
    it to one session. The full history is ``<daemon dir>/compaction.jsonl``.
    """
    name = (request.query.get("session") or "").strip()
    if name:
        return json_response({"sessions": {name: compaction_state.TRACKER.state(name)}})
    return json_response({"sessions": compaction_state.TRACKER.snapshot()})


async def h_session_loops(request: web.Request) -> web.Response:
    """A session's open loops: stored entries plus the mesh's reply-waits.

    ``?all=1`` includes closed entries — the ledger keeps them, so what a
    session waited on and when it resolved stays readable after the fact.
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    manager.get(name)
    payload = loops.summary(name, _mesh_mgr(request))
    if request.query.get("all"):
        payload["all"] = loops.all_entries(name)
    return json_response(payload)


async def h_session_loop_add(request: web.Request) -> web.Response:
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    manager.get(name)
    body = await _json_body(request)
    what = body.get("what")
    if not isinstance(what, str) or not what.strip():
        return json_error(400, "'what' is required")
    expires_in = body.get("expires_in")
    if expires_in is not None:
        try:
            expires_in = float(expires_in)
        except (TypeError, ValueError):
            return json_error(400, "'expires_in' must be a number of seconds")
    refs = body.get("refs")
    try:
        entry = loops.add(
            name,
            what,
            resume_when=str(body.get("resume_when") or ""),
            then=str(body.get("then") or ""),
            refs=refs if isinstance(refs, dict) else None,
            key=str(body.get("key") or "") or None,
            expires_in=expires_in,
        )
    except ValueError as exc:
        return json_error(400, str(exc))
    return json_response({"session": name, "loop": entry})


async def h_session_loop_close(request: web.Request) -> web.Response:
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    manager.get(name)
    body = await _json_body(request)
    loop_id = request.match_info["loop"]
    note = str(body.get("note") or "")
    entry = loops.close(name, loop_id, note=note)
    if entry is None:
        # ``reply:`` waits are derived from the mesh's response watches, so
        # they have no stored row for ``close`` to find -- the wait ends by
        # deleting the watch the id was read from.
        entry = loops.close_reply_wait(name, loop_id, _mesh_mgr(request), note=note)
    if entry is None:
        return json_error(404, f"no open loop {loop_id!r}")
    return json_response({"session": name, "loop": entry})


async def h_session_briefing(request: web.Request) -> web.Response:
    """One session's LLM-composed status briefing (see :mod:`briefing`).

    404 for an unknown session (not the middleware's 400: the web UI keys its
    cards by name and must tell "gone" from "misconfigured"), 400 when the
    ``llm:`` block is absent or incomplete, 502 when the configured endpoint
    fails. ``?refresh=1`` bypasses the cache. ``?cached=1`` reads the last
    saved result regardless of changed evidence, composing only if absent.
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    try:
        session = manager.get(name)
    except ManagerError:
        return json_error(404, f"no session named {name!r}")
    refresh = request.query.get("refresh") in ("1", "true")
    if not refresh and request.query.get("cached") in ("1", "true"):
        saved = briefing.cached_result(name)
        if saved is not None:
            return json_response(saved)
    cfg = briefing.llm_config()
    if not briefing.llm_configured(cfg):
        return json_error(400, "llm not configured")
    try:
        payload = await briefing.compose(session, cfg, refresh=refresh)
    except briefing.BriefingError as exc:
        return json_error(502, str(exc))
    return json_response(payload)


async def h_session_status_checks(request: web.Request) -> web.Response:
    """Enabled Y/N checks and the latest direct report for one session."""
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    try:
        manager.get(name)
        return json_response({
            "session": name,
            "checks": status_checks.session_entries(name, enabled_only=True),
        })
    except ManagerError:
        return json_error(404, f"no session named {name!r}")
    except status_checks.StatusCheckError as exc:
        return json_error(500, str(exc))


async def h_session_status_checks_report(request: web.Request) -> web.Response:
    """Accept the current managed session's direct MCP report."""
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    try:
        manager.get(name)
        body = await _json_body(request)
        answers = body.get("answers")
        if not isinstance(answers, list):
            return json_error(400, "'answers' must be an array")
        return json_response({
            "session": name,
            "checks": status_checks.report(name, answers),
        })
    except ManagerError:
        return json_error(404, f"no session named {name!r}")
    except ValueError as exc:
        return json_error(400, str(exc))
    except status_checks.StatusCheckError as exc:
        return json_error(500, str(exc))


async def h_session_status_checks_refresh(request: web.Request) -> web.Response:
    """Ask an active agent to read current checks and report fresh values.

    A held session is asleep, not gone: the request wakes it and the refresh
    block is queued into the woken session (``woken: true``, claunch-t1r9j).
    """
    manager: SessionManager = request.app["manager"]
    name = request.match_info["name"]
    try:
        session = manager.get(name)
    except ManagerError:
        return json_error(404, f"no session named {name!r}")
    held = bool(session.exited and getattr(session, "held_at", None))
    if session.exited and not held:
        return json_error(409, f"session {name!r} has exited")
    try:
        checks = status_checks.session_entries(name, enabled_only=True)
    except status_checks.StatusCheckError as exc:
        return json_error(500, str(exc))
    if not checks:
        return json_response({"session": name, "delivered": False, "checks": []})
    if held:
        delivered = manager.wake_soon(
            name, by="status-checks", deliver=status_checks.REFRESH_PROMPT)
        return json_response({"session": name, "delivered": delivered,
                              "woken": delivered, "checks": checks})
    delivered = await session.deliver(status_checks.REFRESH_PROMPT)
    return json_response({"session": name, "delivered": delivered, "checks": checks})


async def h_session_capture(request: web.Request) -> web.Response:
    """What a session's program last painted — plain text, or JSON lines.

    The canvas reads its stopped and restored tiles from here (contract
    ``claunch-canvas-view-mode-e6w1s`` 2.7 「화면 읽기 라우트」, 4절 3b), and
    the conditions that make it safe to call on a tile nobody is watching are
    this route's own shape rather than a second route's:

    * it wakes nothing — a held session is a retired record whose
      :meth:`~claude_launcher.daemon.session.DeadSession.capture` replays its
      log, so a read of a held session leaves it held;
    * it records no visit — :meth:`Session.note_visit` is called by an
      attaching viewer (``ws.py``), never here, so a picture does not count as
      somebody having looked in;
    * it counts as no focus — no ``set_viewer_focused``, so the session's
      attach-only parking is untouched;
    * it asks for no history (``?history=1`` is the explicit ask), so the
      scrollback limit is whatever the session was built with;
    * how often one tile may ask, and how many sessions one request may name,
      are the reader's business: ``canvas-page.js`` holds the floor
      (``SCREEN_EVERY_MS``) and batches the reads through ``POST /api/batch``,
      whose ``BATCH_MAX`` is the per-request cap.

    ``tests/test_canvas_screen_read.py`` holds the conditions still.
    """
    session = _session(request)
    history = request.query.get("history") in ("1", "true")
    trim = request.query.get("trim", "1") not in ("0", "false")
    # The grid renders a slice behind the byte stream (ScreenFeeder), and a
    # capture is the one read that means "what is on screen NOW" -- so wait
    # for it, by awaiting rather than by blocking the loop.
    synced = getattr(session, "screen_synced", None)
    if synced is not None:
        await synced()
    lines = session.capture(history=history)
    if trim:
        while lines and not lines[-1]:
            lines.pop()
    if request.query.get("format") == "json":
        x, y = session.screen.cursor()
        return json_response(
            {"lines": lines, "cursor": {"x": x, "y": y}, "status": session.status()}
        )
    text = "\n".join(lines)
    return web.Response(text=text + ("\n" if text else ""), content_type="text/plain")


async def h_session_transcript(request: web.Request) -> web.Response:
    """One page of the session's conversation, for a pane that scrolls itself.

    The terminal cannot answer this. A claude session repaints the alternate
    screen rather than scrolling it, so its history never reaches any
    scrollback — the daemon's included — and the readable record of what the
    session said lives only in claude's own jsonl. See
    :mod:`~claude_launcher.daemon.transcript_view`.

    ``before`` is the cursor a reader walks backwards as they scroll up;
    omitted, the page is the tail. Run in a thread: the index scan touches a
    file that reaches tens of megabytes the first time it is asked, and the
    event loop has terminals to pump.
    """
    session = _session(request)
    try:
        limit = int(request.query.get("limit", transcript_view.PAGE_DEFAULT))
    except ValueError:
        return json_error(400, "'limit' must be an integer")
    before_raw = request.query.get("before")
    try:
        before = int(before_raw) if before_raw not in (None, "") else None
    except ValueError:
        return json_error(400, "'before' must be an integer")

    page = await asyncio.to_thread(
        transcript_view.page,
        session.sdef.name,
        session.sdef,
        before=before,
        limit=limit,
    )
    return json_response(page)


async def h_session_chat(request: web.Request) -> web.Response:
    """The tail of the session's conversation as chat messages -- the chat
    pane beside the terminal (web/static/chat-mode.js).

    The same transcript the HTML view pages, interpreted by the session's
    provider strategy and assembled into turns
    (:mod:`~claude_launcher.daemon.chat_stream`). ``limit`` is records read
    from the end; ``known_total`` lets a poll learn that nothing was written
    without reading anything. A harness with no strategy yet answers
    ``supported: false`` rather than an error, so the pane can say so.
    """
    session = _session(request)
    try:
        limit = int(request.query.get("limit", chat_stream.RECORDS_DEFAULT))
    except ValueError:
        return json_error(400, "'limit' must be an integer")
    known_raw = request.query.get("known_total")
    try:
        known = int(known_raw) if known_raw not in (None, "") else None
    except ValueError:
        return json_error(400, "'known_total' must be an integer")
    doc = await asyncio.to_thread(
        chat_stream.chat, session.sdef.name, session.sdef,
        limit=limit, known_total=known)
    return json_response(doc)


async def h_session_transcript_info(request: web.Request) -> web.Response:
    """Where one session's conversation is, and how big it is.

    The question "which file is this session's conversation" on its own,
    without building the index a page or a search would. Deep by default,
    unlike the fleet listing: this resolves one session, and the walk it may
    cost is one walk.
    """
    session = _session(request)
    row = await asyncio.to_thread(
        transcript_view.info,
        session.sdef.name,
        session.sdef,
        deep=request.query.get("deep") not in ("0", "false"),
    )
    return json_response(row)


async def h_session_transcript_search(request: web.Request) -> web.Response:
    """Where in this session's conversation a string or pattern was said.

    The page answers "what is in front of me"; this answers "when did X come
    up", which is the question a person asks of a conversation they did not
    watch. ``q`` is a literal unless ``regex=1``; ``role``, ``prose`` and
    ``case`` narrow it. Run in a thread for the same reason the page is: the
    first search of a large transcript builds the index, and the event loop
    has terminals to pump.
    """
    session = _session(request)
    query = request.query.get("q") or ""
    if not query:
        return json_error(400, "'q' is required")
    try:
        limit = int(
            request.query.get("limit", transcript_view.SEARCH_LIMIT_DEFAULT)
        )
    except ValueError:
        return json_error(400, "'limit' must be an integer")
    roles = [r for r in (request.query.get("role") or "").split(",") if r]
    try:
        view = await asyncio.to_thread(
            transcript_view.search,
            session.sdef.name,
            session.sdef,
            query=query,
            regex=request.query.get("regex") in ("1", "true"),
            ignore_case=request.query.get("case") not in ("1", "true"),
            limit=limit,
            roles=roles or None,
            prose_only=request.query.get("prose") in ("1", "true"),
        )
    except ValueError as exc:
        return json_error(400, str(exc))
    return json_response(view)


async def h_transcripts_list(request: web.Request) -> web.Response:
    """Which sessions have a conversation on disk, and where each one is.

    The fleet's index of readable conversations: one row per session that
    has a transcript, newest written first, so a reader looking for where
    something was said starts with the sessions that said something
    recently. ``all=1`` keeps the sessions with nothing to read as well.

    The lookup is the shallow one by default (see
    :func:`transcript_view.source_of`): the deep searches cost a directory
    walk per session, and this endpoint resolves hundreds at once. ``deep=1``
    asks for them anyway, for a reader who knows a session's file is filed
    under a slug we spell differently.
    """
    manager: SessionManager = request.app["manager"]
    state = request.query.get("state") or "all"
    states = {
        "all": None,
        "active": session_mod.CATEGORY_RUNNING,
        "killed": session_mod.CATEGORY_KILLED,
        "paused": session_mod.CATEGORY_PAUSED,
        "hold": session_mod.CATEGORY_HOLD,
        "delayed": session_mod.CATEGORY_DELAYED,
        "failed": session_mod.CATEGORY_FAILED,
        "archived": session_mod.CATEGORY_ARCHIVED,
    }
    if state not in states:
        return json_error(400, f"invalid session list state: {state!r}")
    want = states[state]
    deep = request.query.get("deep") in ("1", "true")
    keep_empty = request.query.get("all") in ("1", "true")

    listed = []
    for s in manager.list():
        category = session_mod.session_category(s)
        if want is not None and category != want:
            continue
        listed.append((s.sdef.name, s.sdef, category, s.status()))

    def resolve():
        out = []
        for name, sdef, category, status in listed:
            row = transcript_view.info(name, sdef, deep=deep)
            row["status"] = status
            row["category"] = category
            if row["source"] or keep_empty:
                out.append(row)
        # Newest conversation first; the ones with no file (``all=1``) sort
        # last, having no time to be ordered by.
        out.sort(key=lambda r: r.get("modified_at") or "", reverse=True)
        return out

    rows = await asyncio.to_thread(resolve)
    return json_response({"sessions": rows, "total": len(rows)})


async def h_session_wait(request: web.Request) -> web.Response:
    session = _session(request)
    state = request.query.get("state", "idle")
    if state not in ("idle", "exited"):
        return json_error(400, "state must be 'idle' or 'exited'")
    try:
        timeout = float(request.query.get("timeout", 30.0))
        threshold = float(request.query.get("threshold", session.idle_threshold))
    except ValueError:
        return json_error(400, "timeout/threshold must be numbers")
    try:
        final = await session.wait_for(state, timeout=timeout, threshold=threshold)
    except asyncio.TimeoutError:
        return json_response({"timeout": True, "status": session.status()}, status=408)
    return json_response({**session.info(), "timeout": False, "status": final})


async def h_session_resize(request: web.Request) -> web.Response:
    session = _session(request)
    body = await _json_body(request)
    try:
        cols, rows = int(body["cols"]), int(body["rows"])
    except (KeyError, ValueError, TypeError):
        return json_error(400, "'cols' and 'rows' must be integers")
    session.resize(cols, rows)
    return json_response({"ok": True})


async def h_index(request: web.Request) -> web.Response:
    index = _STATIC_DIR / "index.html"
    if not index.is_file():
        return web.Response(text="claunch daemon is running (web UI assets missing)")
    return web.FileResponse(index)


def _beads_extra_roots(request: web.Request) -> list:
    """The directories a Beads view should show a board for beyond the
    sessions' own.

    The daemon's own directory has always been one, so the page is never
    empty. Every registered **workspace** is one now as well: a workspace's
    board is its own (:mod:`claude_launcher.beads_db`), and a board nobody
    happens to have a session in is exactly the one the operator is about to
    file the first issue on. Without them the create form could offer only
    the boards the fleet was already standing in, which is how every issue
    ended up on the daemon's.

    ``?cwd=`` goes first when it is given, because it is the board the caller
    asked about and the form uses the first entry as its default.
    """
    roots = [os.getcwd()]
    for ws in workspaces.list_all():
        if ws.exists():
            roots.append(ws.path)
    cwd = request.query.get("cwd")
    if cwd:
        roots.insert(0, cwd)
    return roots


async def h_beads_fleet(request: web.Request) -> web.Response:
    """Every board the fleet touches — the Beads page.

    One entry per board: every registered workspace's, plus the boards the
    sessions' own directories resolve to and the daemon's own. Each issue is
    tagged with the sessions it belongs to and why, so the page can draw the
    session↔issue match the rail draws per session, for everybody at once.
    """
    manager: SessionManager = request.app["manager"]
    extra = _beads_extra_roots(request)
    view = await request.app["beads"].fleet_view(list(manager.list()), extra)
    return json_response(view)


async def h_beads_stream(request: web.Request) -> web.Response:
    """One numbered Beads page.

    ``status`` may be repeated and narrows the page in the board's database,
    so the page the reader is on is a page of what is being drawn rather than
    fifty rows of which some happen to match. Omitted, every status is
    included. Each board entry carries ``total``, which is what the page
    control counts pages with.
    """
    sort = request.query.get("sort", "updated_at")
    direction = request.query.get("direction", "desc")
    if sort not in {"updated_at", "created_at", "priority", "title"}:
        return json_error(400, "sort must be updated_at, created_at, priority or title")
    if direction not in {"asc", "desc"}:
        return json_error(400, "direction must be asc or desc")
    try:
        offset = int(request.query.get("offset", "0"))
        limit = int(request.query.get("limit", "50"))
    except ValueError:
        return json_error(400, "offset and limit must be integers")
    if offset < 0 or not 1 <= limit <= 200:
        return json_error(400, "offset must be non-negative and limit must be 1..200")
    raw_priority = request.query.get("priority")
    try:
        priority = int(raw_priority) if raw_priority is not None else None
    except ValueError:
        return json_error(400, "priority must be an integer")
    if priority is not None and not 0 <= priority <= 9:
        return json_error(400, "priority must be 0..9")
    manager: SessionManager = request.app["manager"]
    extra = _beads_extra_roots(request)
    statuses = [s for s in request.query.getall("status", []) if s]
    unknown = [s for s in statuses if s not in beads_mod.KNOWN_STATUSES]
    if unknown:
        return json_error(
            400,
            "unknown status "
            + ", ".join(repr(s) for s in unknown)
            + " (known: "
            + ", ".join(beads_mod.KNOWN_STATUSES)
            + ")",
        )
    view = await request.app["beads"].stream_view(
        list(manager.list()), extra, offset=offset, limit=limit, priority=priority,
        sort=sort, direction=direction, statuses=statuses,
        assignee=request.query.get("assignee", ""),
        board_root=request.query.get("board"),
    )
    return json_response(view)


async def h_beads_text_search(request: web.Request) -> web.Response:
    """Substring search of one board — the search box's no-rag path.

    ``q`` is required; ``cwd`` names the board (any directory inside the
    repository, default the daemon's own). This is the fallback the board
    page reaches for when the rag block is absent or its embeddings are
    unreachable, so it must work with nothing configured beyond ``br``.
    """
    q = request.query.get("q", "").strip()
    if not q:
        return json_error(400, "q is required")
    if len(q) > 200:
        return json_error(400, "q must be at most 200 characters")
    try:
        limit = int(request.query.get("limit", "30"))
    except ValueError:
        return json_error(400, "limit must be an integer")
    if not 1 <= limit <= 100:
        return json_error(400, "limit must be 1..100")
    board = request.app["beads"]
    cwd = request.query.get("cwd") or os.getcwd()
    root = await board.root_for(cwd)
    if not board.has_board(root):
        return json_error(404, f"no board for {cwd}")
    rows = await board.text_search(root, q, limit=limit)
    return json_response({"issues": rows[:limit], "root": str(root)})


async def h_beads_boards(request: web.Request) -> web.Response:
    """Where an issue can be filed, and where its session can be opened.

    Two lists the creation form needs before it can be drawn, and neither is
    derivable in the browser: ``boards`` -- one entry per board the fleet can
    file on, the same grouping :func:`h_beads_fleet` uses, each carrying its
    name and database (:func:`daemon.beads.Board.board_head`) and the sessions
    on it so the assignee picker offers names that exist -- and
    ``workspaces``, the registry a recorded workspace is checked against
    (``claunch workspace add <dir>``).

    Cheap on purpose: no issue is listed. A form that had to wait for a
    board listing to draw its own fields would be paying the cost this
    round was about removing.
    """
    manager: SessionManager = request.app["manager"]
    board = request.app["beads"]
    sessions = list(manager.list())
    extra = _beads_extra_roots(request)
    view = await board.boards_view(sessions, extra)
    return json_response({
        **view,
        "default": view["boards"][0]["root"] if view["boards"] else None,
        "workspaces": [w.to_dict() for w in workspaces.list_all()],
    })


async def h_beads_connection(request: web.Request) -> web.Response:
    """One row per board: where it lives, whose it is, and who may take it.

    The Settings ▸ Beads tab's read model (claunch-6hhbz.2). ``/api/beads/
    settings`` answers the DATABASE side and ``/api/relays`` the relay side;
    this answer is the join, done here rather than in the browser so the tab
    cannot disagree with either source.

    Every row carries the listing's own keys plus:

    ``transport`` / ``host``
        ``"local"`` or ``"remote"`` and the machine for a remote board.
    ``host_known`` / ``host_duplicate``
        Whether the machine is a relay the daemon can reach, and whether more
        than one relay carries it — a name on two relays is refused by
        ``peer_http_json``, and that refusal is otherwise invisible until a
        board call fails.
    ``error``
        The ``beads_relay.REASONS`` word for a remote board that is not
        currently answerable, if one is known. ``None`` when this daemon has
        not learned one (it never probes here: a probe per row on a page
        that polls would be a network call every two seconds).

    ``serve`` and ``relays`` carry the host side: the two environment
    variables ``bd serve`` is configured by (D3 keeps them there — this
    reports them, it does not offer to edit them, and it never echoes the
    token's value), and the gates that decide what leaves this machine.
    """
    rows = await asyncio.to_thread(
        beads_db.listing, request.app["beads_board_root"]
    )
    board = request.app["beads"]
    await asyncio.gather(*(_beads_fill_row(board, r) for r in rows))

    mm = _mesh_mgr(request)
    known_hosts = await _beads_known_hosts(mm)
    duplicates = await _beads_duplicate_hosts(mm)

    for row in rows:
        host = row.get("host") or ""
        row["host_known"] = bool(host) and host in known_hosts
        row["host_duplicate"] = bool(host) and host in duplicates
        # The last failure's layer, when one has been learned. This does NOT
        # probe: a chip that made a network call on every board-list poll
        # would be a round trip every two seconds per tab.
        row["error"] = (
            _beads_remote_reason(board, row["board"]) if host else None
        )

    serve = {
        # D3: these stay environment variables. The screen SHOWS them.
        "addr": beads_relay_serve_addr(),
        "addr_set": bool((os.environ.get("CLAUNCH_BEADS_SERVE_ADDR") or "").strip()),
        "token_set": bool(
            (os.environ.get("CLAUNCH_BEADS_SERVE_TOKEN_FILE") or "").strip()
        ),
        # A value the daemon would actually dial, or the default's own words —
        # ``serve_addr`` raises on a malformed value, and a screen must show
        # the breakage rather than a 500.
        "ready": None,
        "default_addr": "127.0.0.1:47305",
    }
    try:
        serve["ready"] = bool(beads_relay_ready())
    except Exception:      # noqa: BLE001 -- Unsupported on the whole hop
        serve["ready"] = False
    # Per-board residency (claunch-wjty1). ADDED under the same ``serve``
    # block and nothing removed: the card that draws ``addr``/``token_set``
    # above and the card that toggles a board below read one answer, and a
    # missing key is what makes one of them paint an empty box.
    #
    # The state here is what this daemon knows WITHOUT probing: a board is
    # ``running`` because this process started it (or adopted a record that
    # dialled when it started). A dial per row on a page that polls would be
    # a network round trip every two seconds per open tab.
    manager = _beads_serve_manager(request.app)
    serve["boards"] = [
        manager.state(r["board"]).to_dict() for r in rows
    ]
    serve["enabled"] = sorted(
        name for name in manager.states()
        if manager.state(name).state in ("starting", "running")
    )

    return json_response({
        "boards": rows,
        "default_board": beads_db.DEFAULT_BOARD,
        "available": board.available(),
        "serve": serve,
        "relays": _beads_gate_rows(request.app),
    })


async def h_beads_serve_set(request: web.Request) -> web.Response:
    """Turn one board's ``bd serve`` on or off (claunch-wjty1).

    Body: ``{"enabled": true}`` starts that board's serve as a child of this
    daemon and stores the address it answered on; ``{"enabled": false}``
    stops the process group and drops both the record and the setting. The
    answer is the board's :class:`claude_launcher.daemon.bd_serve.ServeState`,
    so the card shows what actually happened instead of the value it asked
    for.

    A start that failed is **200 with ``state: "failed"``**, not an error: the
    usual failure is upstream's own refusal (an embedded Dolt board cannot be
    served), which is a fact about the board the operator has to read, and
    collapsing it into ``400`` would hide the sentence that names the fix.
    A malformed body or an unknown board is still a 4xx.

    ``addr`` is accepted for the case the operator runs the serve themselves
    (D3's environment variables): the address is stored as given without
    starting anything, and :meth:`ServeManager.state` reports it as
    ``running`` only after a dial — the setting alone is not a promise that
    something answers there.
    """
    name = request.match_info["board"]
    row = await _beads_board_row(request, name)
    if row is None:
        return json_error(
            404,
            f"no board named {name!r} — boards are the registered workspaces "
            f"plus {beads_db.DEFAULT_BOARD!r}",
        )
    body = await _json_body(request)
    manager = _beads_serve_manager(request.app)
    ref = _beads_row_ref(row)

    if "addr" in body:
        addr = body.get("addr")
        if addr is not None and not isinstance(addr, str):
            return json_error(400, "'addr' must be a URL string, or null")
        address = str(addr or "").strip()
        if address:
            # DIAL BEFORE STORING. The stored value is what every later read
            # goes by, so an address nothing answers at must not reach the
            # file — that is the stale-record case the reader warns about,
            # arrived at from the other side.
            state = manager.adopt(name, ref, url=address)
            if state.state != "running":
                return json_error(
                    400,
                    f"nothing answers at {address} — a bd serve that is not "
                    f"answering is not an address this daemon can use",
                )
            try:
                await asyncio.to_thread(beads_db.set_bd_serve, name, address)
            except store.StoreError as exc:
                return json_error(500, str(exc))
            return json_response({"board": name, "serve": state.to_dict()})
        state = await asyncio.to_thread(manager.stop, name, ref)
        return json_response({"board": name, "serve": state.to_dict()})

    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return json_error(400, "'enabled' must be true or false")
    if enabled:
        state = await asyncio.to_thread(manager.start, name, ref)
        if state.state == "running":
            try:
                await asyncio.to_thread(
                    beads_db.set_bd_serve, name, state.url or "")
            except store.StoreError as exc:
                return json_error(500, str(exc))
    else:
        state = await asyncio.to_thread(manager.stop, name, ref)
    return json_response({"board": name, "serve": state.to_dict()})


def _beads_serve_manager(app):
    """The app's ``ServeManager``, built on first ask.

    Built lazily so a daemon that never opens the Beads tab pays nothing, and
    so ``build_app``'s long argument list does not grow a parameter every
    surface has to thread. A test injects its own through ``app["bd_serve"]``
    — the same door ``build_app`` uses for the board itself.
    """
    manager = app.get("bd_serve")
    if manager is not None:
        return manager
    from . import bd_serve

    manager = bd_serve.ServeManager()
    app["bd_serve"] = manager
    return manager


async def h_beads_connection_probe(request: web.Request) -> web.Response:
    """Read-only "check connection" for one machine (claunch-6hhbz.2 step C).

    Body: ``{"machine": "<relay backend name>"}``. Answers
    ``{machine, reachable, reason, boards: [{board, ready, reason}]}`` — the
    daemon asks the peer's ``POST /peer/beads`` probe, which round-trips a
    ``ready`` per board rather than reporting whether a link is wired
    (``RemoteBackend.available()`` answers only the latter, and that
    distinction is the reason this route exists).

    Nothing here writes: the probe on the far side reads, and this route does
    not touch the settings.
    """
    body = await _json_body(request)
    machine = str(body.get("machine") or "").strip()
    if not machine:
        return json_error(400, "'machine' is required")
    answer = await _beads_probe_machine(request, machine)
    return json_response({"machine": machine, **answer})


def beads_relay_serve_addr() -> str:
    """The ``bd serve`` address this daemon dials, or the default's words."""
    from . import beads_relay

    try:
        host, port = beads_relay.serve_addr()
    except beads_relay.RelayError:
        return (os.environ.get(beads_relay.ADDR_ENV) or beads_relay.DEFAULT_ADDR)
    return f"{host}:{port}"


def beads_relay_ready() -> bool:
    """Whether this host's own ``bd serve`` answers right now.

    Asked ONLY when the tab asks for the connection view, so a loopback HTTP
    call does not run on the polling board view.
    """
    from . import beads_relay

    db = beads_db.configured(beads_db.DEFAULT_BOARD)
    if not db:
        return False
    return beads_relay.BoardRoute(
        board=beads_db.DEFAULT_BOARD, db=db
    ).ready()


def _beads_gate_rows(app=None) -> list:
    """Each relay row and the boards it may hand out, for the tab's toggles.

    Assembled from the FILE (``store.relays_config``) rather than the live
    pool, because the gate is a setting and must be visible on a row whose
    uplink happens to be down. A row in the file is editable.

    An ENVIRONMENT-ONLY uplink is appended with ``editable: False`` — D6's
    third duty, and it was unreachable until this read model carried it
    (claunch-6hhbz.2 review ③). ``store.relays_config`` walks the file and an
    environment-only uplink has no file row by definition, so the very relay
    ``store.migrate_default_board_allow`` RECORDS as skipped never appeared
    here; ``editable`` was the literal ``True`` and the tab's "declared by the
    environment" branch could never run. The list to merge is the live one
    (``RelaySettings.state``), which already reports these as
    ``environment_only``.

    ``reason`` carries the same word the backfill wrote into its own record
    (``"no_row"``), so the line the operator reads and the line in the log are
    the same fact said once.
    """
    rows = []
    file_ids = set()
    for row in store.relays_config():
        file_ids.add(row["id"])
        rows.append({
            "id": row["id"],
            "name": row.get("name", ""),
            "url": row.get("url", ""),
            "allow_boards": list(row.get("allow_boards") or []),
            # The write column reads from this same document (claunch-0rz8h).
            # ``relays_config`` has already intersected it with the read list,
            # so the two tick columns the card draws agree with what the
            # daemon would accept.
            "allow_writes": list(row.get("allow_writes") or []),
            "editable": True,
            "environment_only": False,
            "reason": "",
        })
    service = app.get("relay_settings") if app is not None else None
    if service is None:
        return rows
    try:
        state = service.state() or {}
    except Exception:      # noqa: BLE001 -- a read model, not a gate
        return rows
    for row in state.get("relays") or []:
        if not row.get("environment_only"):
            continue
        if row.get("id") in file_ids:
            continue
        rows.append({
            "id": row.get("id", ""),
            "name": row.get("name", ""),
            "url": row.get("url", ""),
            # Nowhere to store the key (D6=A): the row reports nothing, and
            # says why instead of offering a toggle that would refuse a save.
            "allow_boards": [],
            "allow_writes": [],
            "editable": False,
            "environment_only": True,
            "reason": "no_row",
        })
    return rows


async def _beads_known_hosts(mm) -> set:
    """The relay names this daemon can see, or an empty set when it cannot ask."""
    lister = getattr(mm, "peer_lister", None)
    if lister is None:
        return set()
    try:
        return set(await lister())
    except Exception:      # noqa: BLE001 -- "cannot tell" is a real answer
        return set()


async def _beads_duplicate_hosts(mm) -> set:
    """Relay names more than one relay carries (``peer_http_json`` refuses them)."""
    lister = getattr(mm, "peer_lister", None)
    if lister is None:
        return set()
    owner = mesh_mod_duplicate_finder(lister)
    if owner is None:
        return set()
    try:
        return set(owner.duplicate_peers())
    except Exception:      # noqa: BLE001
        return set()


def mesh_mod_duplicate_finder(lister):
    """``mesh._duplicate_finder``, imported where it is used.

    ``mesh`` is a heavy import for this one call, and the two callers (this
    module and the settings page) are not on a hot path.
    """
    from .mesh import _duplicate_finder

    return _duplicate_finder(lister)


def _beads_remote_reason(board, name: str):
    """The layer a remote board's last failure named, or ``None``."""
    try:
        reason = board.unavailable_reason_for(name)
    except Exception:      # noqa: BLE001 -- an older board has no such call
        return None
    return reason or None


async def h_beads_settings(request: web.Request) -> web.Response:
    """Which database every board is — the Settings page's Beads boards card.

    One row per registered workspace plus ``claunch-default``, each carrying
    the database in effect, whether that path was set or derived, whether the
    file is there yet, and the default it would fall back to
    (:func:`claude_launcher.beads_db.listing`). ``suggestions`` lists the
    ``.db`` files already sitting where that board would be, so the field can
    offer them rather than have the operator type a path out.

    ``issues`` is filled per row for a database that exists: a count asked
    of ``br`` (:func:`_beads_issue_count`), so a board that is about to be
    repointed can be seen to have (or not have) work on it before the change
    is made. ``setup`` is :func:`cli_beads.setup_state` -- whether the
    board's ``policy.yaml`` and ``.gitignore`` are what br 0.7 needs, so the
    card can offer to finish a board that exists but was made before them.
    """
    rows = await asyncio.to_thread(
        beads_db.listing, request.app["beads_board_root"]
    )
    board = request.app["beads"]
    await asyncio.gather(*(_beads_fill_row(board, r) for r in rows))
    return json_response({
        "boards": rows,
        "default_board": beads_db.DEFAULT_BOARD,
        "available": request.app["beads"].available(),
    })


async def _beads_fill_row(board, row: dict) -> None:
    """Add what the card shows beyond the listing: ``issues`` and ``setup``.

    A REMOTE row is filled with ``None`` for both: its files are on another
    machine, so ``setup_state`` would read whatever ``Path("")`` names on
    THIS one (the daemon's own directory) and report it as the host's. The
    row already says ``transport: "remote"`` and names the host.
    """
    if row.get("transport") == "remote" or not row.get("root"):
        row["issues"] = None
        row["setup"] = None
        return
    row["issues"] = await _beads_issue_count(board, row)
    row["setup"] = await asyncio.to_thread(
        cli_beads.setup_state, _beads_row_ref(row)
    )


def _beads_row_ref(row: dict) -> beads_db.BoardRef:
    """The board a settings row describes, exactly as the card showed it."""
    return beads_db.BoardRef(
        name=row["board"], db=row["db"], root=row["root"],
        workspace=row["workspace"], configured=row["configured"],
    )


async def _beads_issue_count(board, row: dict) -> Optional[int]:
    """How many issues a board holds, or ``None``.

    Asked of ``br`` -- ``list --all --limit 1`` reports the total -- and not
    read out of the database file. It used to be read with SQLite directly,
    to spare the Settings page a fork per board, but br 0.7's engine keeps
    its own WAL index and treats one a SQLite reader initialised as
    poisoned: every such read left a ``.beads/.br-wal-index-*/`` directory
    behind and made br's next call rebuild the index. Deleted issues
    (tombstones) are not in ``--all`` and are not counted.

    ``None`` for a board whose database is not there, when ``br`` is not
    installed, or when it cannot answer -- the card then says nothing instead
    of claiming zero, which is a different fact from "no issues".
    """
    if not row.get("exists") or not board.available():
        return None
    ref = _beads_row_ref(row)
    try:
        data = await board.br(
            Path(ref.root), ["list", "--all", "--limit", "1"], ref=ref
        )
    except (BeadsError, beads_mod.BeadsUnavailable, OSError):
        return None
    total = data.get("total") if isinstance(data, dict) else None
    return total if isinstance(total, int) else None


async def _beads_board_row(request: web.Request, name: str) -> Optional[dict]:
    """The settings row for one board name, or ``None`` if there is no such
    board. What the two writes below answer with, so a caller sees the state
    it has just put the board in without a second request.

    The listing is drawn from ``app["beads_board_root"]`` — the root fixed at
    startup — and never from the process's directory at request time. That is
    what keeps the row ``reset`` and ``init`` look for by name (claunch-6d3ih:
    a ``None`` here made both answer as if no such board existed).
    """
    rows = await asyncio.to_thread(
        beads_db.listing, request.app["beads_board_root"]
    )
    for row in rows:
        if row["board"] == name:
            await _beads_fill_row(request.app["beads"], row)
            return row
    return None


async def h_beads_settings_set(request: web.Request) -> web.Response:
    """Point one board at a database file, or drop the override.

    Body: ``db``, an **absolute path ending in .db**, or ``null``/``""`` to
    go back to the default (``<workspace>/.beads/beads.db``). The path names
    the file itself rather than a directory holding it, and it is checked
    before it is stored (:func:`claude_launcher.beads_db.check_path`): a
    relative path, a directory, a name with another suffix, or a parent
    directory that is not there are all refused with the reason. A path that
    passes but has no file yet is accepted — the board is created on first
    use, or now with the ``init`` route below.

    404 for a name that is neither ``claunch-default`` nor a registered
    workspace, 400 for a path that cannot be stored.

    ``remote`` (claunch-6hhbz.2 step 4) declares the board hosted by a
    MACHINE — a relay backend name — and ``null``/``""`` makes it local
    again. The declaration is VERIFIED AT THE MOMENT IT IS MADE, and the three
    outcomes are deliberately different:

    * the host answered and does not serve the board → **refused (400)**. Stored,
      it would look like a working setting and refuse every call forever.
    * the host could not be reached → **stored**, with ``remote_verified:
      false``. A host that is down for a minute must not make the setting
      unwritable, and the row's chip reports it until the host answers.
    * the host answered and serves it → stored, ``remote_verified: true``.

    A declaration made earlier that the host has since stopped serving is NOT
    touched here: the row's chip carries the ``beads_relay.REASONS`` value, and
    that chip is the only durable channel for this fact.

    :data:`beads_db.DEFAULT_BOARD` is the ONE name this cannot point elsewhere
    (claunch-jydvt ②): a ``remote`` naming a machine for it answers **400**.
    Clearing it (``null``) is still allowed — that is how an operator undoes a
    declaration stored by an older build.
    """
    name = request.match_info["board"]
    if await _beads_board_row(request, name) is None:
        return json_error(
            404,
            f"no board named {name!r} — boards are the registered workspaces "
            f"plus {beads_db.DEFAULT_BOARD!r}",
        )
    body = await _json_body(request)
    if "remote" in body:
        return await _beads_set_remote(request, name, body.get("remote"))
    raw = body.get("db")
    if raw is not None and not isinstance(raw, str):
        return json_error(400, "'db' must be a path to a .db file, or null")
    try:
        if raw is None or not raw.strip():
            await asyncio.to_thread(beads_db.clear_db, name)
        else:
            await asyncio.to_thread(beads_db.set_db, name, raw)
    except beads_db.BoardPathError as exc:
        return json_error(400, str(exc))
    except store.StoreError as exc:
        return json_error(500, str(exc))
    # Every directory the daemon had already resolved may now read a
    # different file, so nothing resolved against the old one survives.
    request.app["beads"].forget_paths()
    return json_response({"board": await _beads_board_row(request, name)})


async def _beads_set_remote(
    request: web.Request, name: str, raw
) -> web.Response:
    """Store (or clear) one board's remote declaration, verified if possible.

    Split out of :func:`h_beads_settings_set` because the verification step is
    the part with the three-way outcome, and reading it beside the path branch
    hides which refusal belongs to which.

    :data:`beads_db.DEFAULT_BOARD` cannot be declared remote (claunch-jydvt
    ②). It is the board of a directory that belongs to no workspace, and
    ``daemon.beads.Board._group_by_root`` places every remote board under the
    directory its local board would have — a default board has that directory
    by definition on whichever machine is asking, so "hosted elsewhere" is a
    statement about a board that has no single home to move. Measured before
    this arm: ``PUT /api/beads/settings/claunch-default {"remote":
    "wsl-host"}`` answered **200** and wrote the entry. The tab hid the input
    (``app.js``'s ``b.kind !== "default"``), and a hidden input is not a
    contract — the TEST-SUITE-side caller and any curl reach the route.
    """
    if raw is not None and not isinstance(raw, str):
        return json_error(400, "'remote' must be a machine name, or null")
    machine = str(raw or "").strip()
    if machine and name == beads_db.DEFAULT_BOARD:
        return json_error(
            400,
            f"{name!r} cannot be hosted by another machine — it is the board "
            f"of whatever directory belongs to no workspace, and every "
            f"machine has its own. Declare a workspace board remote instead.",
        )
    verified = False
    if machine:
        # The DECLARATION is checked against the machine before it is stored.
        # ``no_link`` / ``unreachable`` are the "could not ask" answers and
        # store anyway; anything else that is not a served board refuses.
        #
        # "Served" is ``served`` (the host has a route), NOT ``boards`` (the
        # host is ready right now): a board that is temporarily not ready
        # still has a route, and refusing on that would read a bd outage as
        # "wrong board name".
        answer = await _beads_probe_machine(request, machine)
        if answer["reachable"] and name not in answer.get("served", []):
            served = answer.get("served", [])
            return json_error(
                400,
                f"{machine!r} does not serve a board named {name!r} — it "
                f"serves {', '.join(served) or 'nothing'}. Storing this "
                f"would make every call refuse; open the board on its host "
                f"first.",
            )
        verified = bool(answer["serves"].get(name))
    try:
        await asyncio.to_thread(beads_db.set_remote, name, machine)
    except store.StoreError as exc:
        return json_error(500, str(exc))
    request.app["beads"].forget_paths()
    row = await _beads_board_row(request, name)
    # ``remote_verified`` is the CHIP's first value: False means "stored but
    # not confirmed", which the row shows as a 미확인 badge rather than as an
    # error. A later change on the host is not reflected here — the row's
    # chip re-reads it on every board list.
    return json_response({"board": row, "remote_verified": verified})


async def _beads_probe_machine(request: web.Request, machine: str) -> dict:
    """What ``machine`` serves right now, in the shape the setter judges.

    ``reachable`` distinguishes "asked and got an answer" from "could not
    ask": only the first may refuse a save. ``serves`` is the per-board
    readiness map from ``/peer/beads``'s probe, so a caller can say WHICH
    layer failed (``beads_relay.REASONS``).

    A daemon with no link to ``machine`` answers ``reachable: False`` with the
    reason ``no_link`` — the same word the call path uses — rather than a bare
    exception, because the caller's decision depends only on whether it could
    ask.
    """
    mm = _mesh_mgr(request)
    probe = getattr(mm, "probe_remote_boards", None)
    if probe is not None:
        try:
            return await probe(machine)
        except Exception as exc:      # noqa: BLE001 -- "could not ask"
            return {"reachable": False, "reason": "unreachable",
                    "boards": [], "serves": {}, "detail": str(exc)}
    # An older manager (or a test double) has no probe: report "could not ask"
    # rather than refusing a save on an answer nobody made.
    return {"reachable": False, "reason": "unreachable", "boards": [],
            "serves": {}, "detail": "this daemon has no board probe"}



async def h_beads_settings_init(request: web.Request) -> web.Response:
    """Set a board up now, instead of on its first use.

    What ``claunch beads init --workspace <board>`` does
    (:func:`cli_beads.init_board`): the database, with ``br init --prefix
    <board name>`` against the path the board resolves to (or rebuilt from a
    tracked ``issues.jsonl``), so the operator can see the file appear and
    the issue prefix it will mint under before any session is pointed at it;
    then the ``policy.yaml`` and ``.gitignore`` br 0.7 needs beside it. Each
    part already there is left alone — a database that exists is never
    touched; this is not a reset. The answer says which parts were made now
    (``created``, ``imported``, ``policy``, ``gitignore``) and carries the
    row as it stands after.

    404 for a name with no board, 409 for a directory that cannot hold one,
    503 when ``br`` is not installed on this machine.
    """
    name = request.match_info["board"]
    row = await _beads_board_row(request, name)
    if row is None:
        return json_error(
            404,
            f"no board named {name!r} — boards are the registered workspaces "
            f"plus {beads_db.DEFAULT_BOARD!r}",
        )
    board = request.app["beads"]
    # Built from the row rather than resolved again, so the board that is set
    # up is exactly the one the card just showed.
    ref = _beads_row_ref(row)
    try:
        result = await board.init_board(ref)
    except beads_mod.BeadsUnavailable as exc:
        return json_error(503, str(exc))
    except (BeadsError, OSError) as exc:
        return json_error(409, str(exc))
    board.forget_paths()
    result.pop("state", None)
    return json_response({"board": await _beads_board_row(request, name), **result})


async def h_beads_create(request: web.Request) -> web.Response:
    """File an issue on a board — the Beads page's create form.

    Body: ``title`` (required), ``description``, ``priority`` (0..4, or
    ``P2``), ``type``, ``labels`` (a list or a comma-separated string),
    ``assignee``, ``parent``, ``status`` (``open`` or ``in_ready``),
    ``workspace`` (a registered workspace NAME, recorded on the description
    so a session started from this issue opens in the right directory) and
    ``cwd`` (which board; the daemon's own by default).

    Every rule is :func:`daemon.beads.check_new_issue`'s, so the route holds
    none of its own and the refusal text is the same one the tests pin.
    400 for a request the board would not accept, 404 for a directory with
    no board.
    """
    board = request.app["beads"]
    body = await _json_body(request)
    cwd = str(body.get("cwd") or request.query.get("cwd") or os.getcwd())
    root = await board.root_for(cwd)
    if not board.has_board(root):
        return json_error(404, f"no board for {cwd}")
    try:
        spec = beads_mod.check_new_issue(body)
    except beads_mod.BoardRequestError as exc:
        return json_error(400, str(exc))
    try:
        made = await board.create_issue(root, spec)
    except beads_mod.BeadsUnavailable as exc:
        return json_error(503, str(exc))
    except BeadsError as exc:
        return json_error(400, str(exc))
    return json_response(made, status=201)


def _lane_activity(session) -> dict:
    """The status dot's readings for one Queues lane -- the fields the rail's
    dot is graded by (``rail_fields`` in h_sessions_list), read off the session
    directly rather than through ``ctxsize.attach``: attach also reads the
    context window, and the rail runs it in a worker for that reason. Here it
    is one lane head per drawn session, on the loop, so only the four cheap
    readings are taken (``tool_calls_for_session`` is cached on the
    transcript's stat)."""
    out: dict = {
        "last_activity_at": session.last_activity_at(),
        "paused_at": getattr(session, "paused_at", None),
    }
    tracker = getattr(session, "tracker", None)
    if tracker is not None:  # a DeadSession has no screen to have moved
        out["moved_rows"] = tracker.moved_rows(time.monotonic())
    calls = ctxsize.tool_calls_for_session(getattr(session, "sdef", None))
    if calls is not None:
        out["tool_calls"] = calls
    return out


@shared_reads.shared("beads-queues")
async def h_beads_queues(request: web.Request) -> web.Response:
    """Every board's queues, one lane per session — the Beads page's Queues
    tab. Same boards as :func:`h_beads_fleet` (the sessions' directories and
    the daemon's own, or ``?cwd=``); each lane carries the session's issues in
    the order its worker takes them, its status, and the cflow step it is on,
    so the operator sees who is doing what next without opening a terminal.

    ``?fold=1`` answers the rows the tab draws folded as counts, and
    ``?open=spent`` / ``?open=pool`` (repeatable) the folds the reader has
    opened in full -- see :meth:`daemon.beads.Board.queues_view`.
    """
    manager: SessionManager = request.app["manager"]
    extra = _beads_extra_roots(request)
    fold = request.query.get("fold", "") in ("1", "true")
    opened = request.query.getall("open", [])
    # One summarizer per response: every lane's containment check lists the
    # lane's directory, and lanes share directories heavily (this machine's
    # board: 703 sessions over 132 of them). See cflow_clock.run_summarizer.
    view = await request.app["beads"].queues_view(
        list(manager.list()), extra, cflow_for=cflow_clock.run_summarizer(),
        # Only the tab draws lane dots; the rail's pills (no fold) read none.
        activity_for=_lane_activity if fold else None,
        fold=fold, open_folds=opened,
    )
    return json_response(view)


async def h_beads_assign(request: web.Request) -> web.Response:
    """Move an issue onto a session's queue — the Queues tab's drag.

    Body: ``session`` (a name, or ``null``/``""`` for the unassigned pool),
    ``cwd`` (which board; the daemon's by default), ``force`` (move it even
    off a running session that is mid-round). The daemon writes exactly what
    a leader would type — ``br update <id> --assignee <session>`` and a
    ``QUEUED``/``UNQUEUED`` comment — and never a status: see
    :meth:`daemon.beads.Board.assign`. 404 for an issue the board does not
    have, 409 for the one refusal (in_progress under a running session).
    """
    manager: SessionManager = request.app["manager"]
    board = request.app["beads"]
    body = await _json_body(request)
    cwd = str(body.get("cwd") or request.query.get("cwd") or os.getcwd())
    root = await board.root_for(cwd)
    if not board.has_board(root):
        return json_error(404, f"no board for {cwd}")
    session = body.get("session")
    if session is not None and not isinstance(session, str):
        return json_error(400, "'session' must be a session name or null")
    try:
        moved = await board.assign(
            root, request.match_info["id"], session,
            manager=manager, force=bool(body.get("force")),
        )
    except beads_mod.AssignRefused as exc:
        return json_error(409, str(exc))
    except BeadsError as exc:
        return json_error(404 if "no issue" in str(exc) else 500, str(exc))
    return json_response({"root": str(root), **moved})


async def h_beads_candidates(request: web.Request) -> web.Response:
    """The issues a creation form may offer for a directory's board.

    What the new-session and spawn forms fill their "existing issue" picker
    from, and the reason that picker can be honest: each row carries the
    daemon's own verdict on it (:func:`daemon.beads.adoption`) — whether a new
    session would take it or only join a running holder — computed from the
    same session list the creation path will use, so the form promises exactly
    what the daemon is about to do.

    ``?cwd=`` says which board (any directory inside the repository) and
    defaults to the daemon's own. ``?parent=`` names the session a spawn would
    hang off, so a child form asks about the board of the directory its child
    will actually run in rather than the daemon's.
    """
    manager: SessionManager = request.app["manager"]
    cwd = request.query.get("cwd") or ""
    parent = request.query.get("parent") or ""
    if not cwd and parent:
        try:
            cwd = manager.get(parent).sdef.cwd
        except ManagerError:
            return json_error(404, f"no session named {parent!r}")
    view = await request.app["beads"].candidates(cwd or os.getcwd(), manager)
    return json_response(view)


async def h_beads_issue(request: web.Request) -> web.Response:
    """One issue in full, comments included, with the round reports written
    for it. ``?cwd=`` says which board — any directory inside the repository —
    and defaults to the daemon's. An id that board does not have is looked
    for on the fleet's other boards (:meth:`daemon.beads.Board.show_on_any`),
    and the answer's ``root`` names the board it was found on: most links to
    an issue carry no board, and the page asks with the one it is showing.
    ``strict=1`` confines the lookup to the selected board.

    The reports ride along rather than sitting behind a second call because
    they are the same answer: the issue says what the round was for, and the
    report says what came of it. They are looked up by issue across every
    session (:func:`reports.for_issue`), not under the session that happens to
    be running now — the reader who needs this most is looking at a closed
    issue whose session ended days ago.
    """
    board = request.app["beads"]
    cwd = request.query.get("cwd") or os.getcwd()
    root = await board.root_for(cwd)
    if not board.has_board(root):
        return json_error(404, f"no board for {cwd}")
    issue_id = request.match_info["id"]
    try:
        if request.query.get("strict") == "1":
            issue = await board.show(root, issue_id)
        else:
            root, issue = await board.show_on_any(
                root, issue_id, list(request.app["manager"].list()),
                _beads_extra_roots(request),
            )
    except BeadsError as exc:
        return json_error(404, str(exc))
    linked = []
    for session in request.app["manager"].list():
        sdef = session.sdef
        matches = beads_mod.match([issue], sdef.name, issue=sdef.issue, task=sdef.task)
        if matches and await board.root_for(sdef.cwd) == root:
            linked.append({
                "name": sdef.name, "status": session.status(), "via": matches[0]["via"],
            })
    try:
        family = await board.family(root, issue.get("id") or issue_id)
    except Exception:  # a family is drawn beside an issue that already answered
        log.exception("beads: family read failed for %s", issue_id)
        family = {"ancestors": [], "children": []}
    # One listdir per session that ever wrote a report, plus a head read per
    # hit: on the live fleet (819 report directories) that walk held
    # the loop for 2.1s (claunch-4p0st.1), so it runs on a worker thread.
    # It reads only the filesystem, nothing the loop mutates.
    reports = await asyncio.to_thread(reports_mod.for_issue, issue_id)
    return json_response({
        # The board this issue is on, by name as well as by root: an issue id
        # is unique on its own board and nowhere else, so the panel says which
        # one rather than leaving it to the tab the reader arrived through.
        **board.board_head(root),
        "issue": issue,
        # Where the issue sits in its family, read from its own parent-child
        # edges. It cannot come from the listing the page holds: that listing
        # is paged, so a parent and a child are usually on different pages or
        # filtered out, and the pane would say nothing about a family that is
        # there (claunch-3hubh).
        "hierarchy": family,
        "sessions": linked,
        "reports": reports,
        # Derived here rather than re-parsed in the page: the front matter's
        # spelling is the daemon's (beads_meta), and a second reader of it in
        # JavaScript is a second place for it to drift.
        "workspace": beads_meta.workspace_of(issue),
        # Whether that name is STILL registered. It was checked when it was
        # written (Board.set_workspace refuses an unregistered one), but a
        # workspace can be removed afterwards and the issue keeps naming it.
        # Said here because the page cannot tell the two apart otherwise: a
        # name it cannot resolve looks exactly like no name at all, and the
        # creation modal would open on its own default while the board went
        # on claiming the issue's directory had been honoured.
        "workspace_known": bool(
            beads_meta.workspace_of(issue)
            and workspaces.get(beads_meta.workspace_of(issue)) is not None
        ),
        # What the workspace picker may offer. The issue may only name one of
        # these, so the form that writes it and the daemon that refuses an
        # unregistered name are reading the same list.
        "workspaces": [
            {"name": w.name, "path": w.path} for w in workspaces.list_all()
        ],
    })


async def h_beads_workspace(request: web.Request) -> web.Response:
    """Record which workspace an issue's session should be created in.

    Body: ``workspace`` (a registered workspace NAME, or ``null``/``""`` to
    clear it) and ``cwd`` (which board; the daemon's by default). The value is
    written as YAML front matter on the issue's description
    (:meth:`daemon.beads.Board.set_workspace`), which is what lets the Beads
    page open a creation modal already pointed at the right directory instead
    of asking the operator to pick it again.

    404 for an issue the board does not have, 400 for a name nobody registered.
    """
    board = request.app["beads"]
    body = await _json_body(request)
    cwd = str(body.get("cwd") or request.query.get("cwd") or os.getcwd())
    root = await board.root_for(cwd)
    if not board.has_board(root):
        return json_error(404, f"no board for {cwd}")
    name = body.get("workspace")
    if name is not None and not isinstance(name, str):
        return json_error(400, "'workspace' must be a workspace name or null")
    try:
        written = await board.set_workspace(root, request.match_info["id"], name)
    except BeadsError as exc:
        text = str(exc)
        status = 404 if "no issue" in text else 400 if "no workspace" in text else 500
        return json_error(status, text)
    return json_response({"root": str(root), **written})


def _int_query(request: web.Request, key: str, default: int, lo: int, hi: int) -> Optional[int]:
    """A bounded integer query parameter; ``None`` when it does not parse."""
    raw = request.query.get(key)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if lo <= value <= hi else None


async def _search_root(request: web.Request, kind: str):
    """The board a search or reindex is about, from ``?cwd=`` or ``?parent=``
    the way the candidates picker resolves it. ``(root, error_response)``."""
    if kind != "beads":
        return None, None
    manager: SessionManager = request.app["manager"]
    cwd = request.query.get("cwd") or ""
    parent = request.query.get("parent") or ""
    if not cwd and parent:
        try:
            cwd = manager.get(parent).sdef.cwd
        except ManagerError:
            return None, json_error(404, f"no session named {parent!r}")
    cwd = cwd or os.getcwd()
    root = await request.app["rag"].resolve_root(cwd)
    if root is None:
        return None, json_error(404, f"no board for {cwd}")
    return root, None


async def _search_args(request: web.Request):
    """The query string a search reads, validated the same way for the JSON
    answer and the stream. ``(args, error_response)``."""
    service: rag_mod.RagService = request.app["rag"]
    # ``all`` was the combined corpus's name until the rename and is not a
    # corpus any more: it falls through to the 400 below, which lists the
    # names that do answer (claunch-7aujp.1).
    kind = (request.query.get("kind") or "beads").strip()
    if kind not in rag_mod.KINDS:
        return None, json_error(400, f"kind must be one of {', '.join(rag_mod.KINDS)}")
    mode = request.query.get("mode", "general")
    if mode not in ("general", "active") or (mode == "active" and kind != "unified"):
        return None, json_error(400, "mode must be general, or active with kind=unified")
    query = (request.query.get("q") or "").strip()
    if not query:
        return None, json_error(400, "q is required")
    if not service.configured():
        return None, json_error(400, "rag: block not configured (base_url, api_key, embedding_model)")
    limit = _int_query(request, "limit", 10, 1, 50)
    wait = _int_query(request, "wait", 2, 0, 30)
    if limit is None or wait is None:
        return None, json_error(400, "limit must be 1..50 and wait 0..30")
    rerank = (request.query.get("rerank") or "1") not in ("0", "false", "no")
    root, err = await _search_root(request, kind)
    if err is not None:
        return None, err
    return SimpleNamespace(
        service=service, kind=kind, query=query, root=root,
        limit=limit, rerank=rerank, wait=float(wait), mode=mode,
    ), None


async def h_search(request: web.Request) -> web.Response:
    """Rank a corpus for a query: ``?q=`` (required), ``?kind=beads|sessions|unified``
    (default beads; ``all`` was ``unified``'s name before the rename and is
    refused), ``?limit=`` (1..50, default 10), ``?rerank=0`` to skip
    the reranker, ``?wait=`` seconds to give a running index sync (0..30,
    default 2), and for the board ``?cwd=`` or ``?parent=`` as the
    candidates picker takes them.

    The answer carries the index's coverage (``index.indexed`` of
    ``index.total``) beside the results: a first search of a large board
    ranks what has been embedded so far and says so, rather than blocking
    for the ten minutes a full index takes. 400 when the ``rag:`` block is
    not configured or the query is empty; 502 when the endpoint fails.
    """
    args, err = await _search_args(request)
    if err is not None:
        return err
    try:
        view = await args.service.search(
            args.kind, args.query, root=args.root, limit=args.limit,
            rerank=args.rerank, wait=args.wait, mode=args.mode,
        )
    except rag_mod.RagError as exc:
        return json_error(502, str(exc))
    return json_response(view)


async def h_search_stream(request: web.Request) -> web.StreamResponse:
    """The same search as ``GET /api/search``, answered as server-sent events.

    ``event: ranked`` carries the vector ranking as soon as it exists (tens
    of milliseconds on the zvec index); ``event: reranked`` follows with the
    reranker's order, or ``event: error`` when the reranker fails -- the
    ranked answer already went out, so a page keeps showing it. ``ranked``
    says in ``rerank_pending`` whether a second event is coming. Each event's
    ``data`` is one JSON object shaped like the ``/api/search`` answer.

    Measured on the live daemon before this existed: 43-104 ms without the
    reranker, 1.2-11 s with it, top-10 overlap 8-10 of 10 (claunch-1sszr).
    One request instead of two lets the query embedding be computed once.

    Failures before the first event answer as JSON (400/502) with the codes
    ``/api/search`` uses, so a reader checks the status once. A client that
    goes away closes the generator, which abandons the reranker call.
    """
    args, err = await _search_args(request)
    if err is not None:
        return err
    stream = args.service.search_stream(
        args.kind, args.query, root=args.root, limit=args.limit,
        rerank=args.rerank, wait=args.wait, mode=args.mode,
    )
    async with contextlib.aclosing(stream):
        try:
            event, view = await stream.__anext__()
        except rag_mod.RagError as exc:
            return json_error(502, str(exc))
        except ValueError as exc:
            return json_error(400, str(exc))
        resp = web.StreamResponse(headers={
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        })
        await resp.prepare(request)
        try:
            while True:
                await resp.write(_sse(event, view))
                try:
                    event, view = await stream.__anext__()
                except StopAsyncIteration:
                    break
        except (ConnectionResetError, asyncio.CancelledError):
            raise
        except Exception as exc:  # noqa: BLE001 -- the stream already started
            log.exception("search stream failed after it started")
            with contextlib.suppress(ConnectionResetError):
                await resp.write(_sse("error", {"error": str(exc)}))
        with contextlib.suppress(ConnectionResetError):
            await resp.write_eof()
        return resp


def _sse(event: str, payload) -> bytes:
    """One server-sent event. ``_dumps`` writes no newlines, so ``data`` is
    one line and needs no splitting."""
    return f"event: {event}\ndata: {_dumps(payload)}\n\n".encode("utf-8")


async def h_beads_related(request: web.Request) -> web.Response:
    """The issues nearest to one, by embedding — the "is this a duplicate"
    question asked of the index. ``?cwd=`` names the board, ``?limit=``
    (1..30, default 8) how many neighbours."""
    service: rag_mod.RagService = request.app["rag"]
    if not service.configured():
        return json_error(400, "rag: block not configured (base_url, api_key, embedding_model)")
    limit = _int_query(request, "limit", 8, 1, 30)
    if limit is None:
        return json_error(400, "limit must be 1..30")
    root, err = await _search_root(request, "beads")
    if err is not None:
        return err
    try:
        view = await service.related(root, request.match_info["id"], limit=limit)
    except rag_mod.RagError as exc:
        return json_error(502, str(exc))
    return json_response(view)


async def h_rag_status(request: web.Request) -> web.Response:
    """The search feature's state: configured or not, which models, and each
    loaded index's coverage. Never the api key."""
    return json_response(request.app["rag"].status())


async def h_gh_status(request: web.Request) -> web.Response:
    """Whether ``gh`` is installed and signed in, per host, with the guide.

    Read-only, and off the loop: it forks git per registered repository and
    ``gh auth status`` per host, and the latter talks to the host. Nothing
    here is cached -- the card has a Re-check button precisely so the user
    can install, log in, and see the answer change.

    ``?cwd=`` narrows it to one directory -- what the new-session form asks
    for an input declared ``precheck: gh`` (improv-worker-v2's force_pr)
    before the user may turn it on.
    """
    cwd = str(request.query.get("cwd") or "").strip()
    if cwd:
        path = cflow_state.resolve_cwd(cwd)
        repos = [(Path(path).name or path, path)]
    else:
        repos = None
    return json_response(
        await asyncio.to_thread(
            lambda: ghcli.status(repos if repos is not None else ghcli.daemon_repositories()))
    )


async def h_rag_reindex(request: web.Request) -> web.Response:
    """Start (or restart) an index sync. Body: ``kind`` (beads|sessions|unified,
    default beads; ``all`` was ``unified``'s name before the rename and is
    refused), ``cwd`` for the board, ``force`` to re-embed everything.

    Returns 202 with the sync's progress and, in ``started`` / ``running`` /
    ``force_applied`` / ``force_pending``, what the request actually did. The
    card used to send this request and read none of it, so a Rebuild clicked
    during a sync looked like it had worked while the pass dropped its force
    (claunch-i2i95).
    """
    service: rag_mod.RagService = request.app["rag"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    kind = str(body.get("kind") or "beads").strip()
    if kind not in rag_mod.KINDS:
        return json_error(400, f"kind must be one of {', '.join(rag_mod.KINDS)}")
    if not service.configured():
        return json_error(400, "rag: block not configured (base_url, api_key, embedding_model)")
    root = None
    if kind == "beads":
        cwd = str(body.get("cwd") or "") or os.getcwd()
        root = await service.resolve_root(cwd)
        if root is None:
            return json_error(404, f"no board for {cwd}")
    force = bool(body.get("force"))
    before = service.progress(kind, root).task
    running = before is not None and not before.done()
    prog = service.ensure_sync(kind, root, force=force)
    started = prog.task is not None and not prog.task.done() and prog.task is not before
    return json_response(
        {
            "kind": kind,
            "root": str(root) if root else None,
            "index": prog.view(),
            "started": started,
            "running": running and not started,
            "force": force,
            "force_applied": bool(force and started),
            "force_pending": bool(prog.force_pending),
        },
        status=202,
    )


async def h_rag_cancel(request: web.Request) -> web.Response:
    """Stop the pass a corpus is running. Body: ``kind``, ``cwd`` for beads.

    Cooperative: the pass stops before its next embedding group and keeps
    what it already wrote, so the collection can be partial — the status row
    says so. Before this route a running rebuild had no stop at all outside a
    daemon restart (claunch-i2i95).
    """
    service: rag_mod.RagService = request.app["rag"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    kind = str(body.get("kind") or "beads").strip()
    if kind not in rag_mod.KINDS:
        return json_error(400, f"kind must be one of {', '.join(rag_mod.KINDS)}")
    root = None
    if kind == "beads":
        cwd = str(body.get("cwd") or "") or os.getcwd()
        root = await service.resolve_root(cwd)
        if root is None:
            return json_error(404, f"no board for {cwd}")
    result = service.cancel_sync(kind, root)
    return json_response(
        {"kind": kind, "root": str(root) if root else None, **result},
        status=200 if result.get("running") else 409,
    )


async def h_rag_compact(request: web.Request) -> web.Response:
    """Merge every open index's segments (zvec's ``optimize``).

    zvec keeps the segment a write batch landed in until something merges it,
    and each segment reserves its vector files; the live indexes reached 122
    segments / 4.7 GB for 3,426 documents before the daemon ever asked
    (claunch-4rie4). A pass now merges on its own past
    ``rag.COMPACT_AT_SEGMENTS``, and this is the manual path behind
    ``claunch rag compact``. Body: ``force`` (default true) merges regardless
    of the threshold. Answers each open index's segment count before and
    after; merges run one at a time on a worker thread.
    """
    service: rag_mod.RagService = request.app["rag"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if not service.configured():
        return json_error(400, "rag: block not configured (base_url, api_key, embedding_model)")
    indexes = await service.compact(force=bool(body.get("force", True)))
    return json_response({
        "indexes": indexes,
        "compacted": sum(1 for row in indexes if row.get("compacted")),
    })


async def h_session_beads(request: web.Request) -> web.Response:
    """A session's slice of its board — the same object the meta call carries."""
    manager: SessionManager = request.app["manager"]
    session = manager.get(request.match_info["name"])
    return json_response(await request.app["beads"].session_view(session))


async def h_session_beads_tree(request: web.Request) -> web.Response:
    """The issues this session and its descendants hold, as a forest
    (claunch-e8nos) — the session's beads tree pane.

    Read-only, and unlike the slice above it reaches past one session: the
    pane exists so a lead can see what its children are on without opening
    each of them. The board's own writing routes stay where they are.
    """
    manager: SessionManager = request.app["manager"]
    session = manager.get(request.match_info["name"])
    return json_response(await request.app["beads"].session_tree(session, manager))


async def h_session_beads_create(request: web.Request) -> web.Response:
    """File an issue for a session from its detail panel and assign it there
    and then (claunch-4g76d). Body: ``title`` (required), ``description``
    (optional; added under the title in the goal section), ``priority``
    (0..4 or ``P2``; 2 by default), ``notify`` (default true).

    The creator is the person (:data:`daemon.beads.USER_ACTOR`), the assignee
    the session, the status ``open`` -- the listing the worker's queue steps
    read. A session with no issue yet takes it as its own (linked the way a
    creation-time one is); a session that has one gets it on its queue. A
    running session is also told, with a block typed into it, so the loop
    picks it up without waiting for its next board read. 409 for an exited
    session: nothing would ever take the work up.
    """
    manager: SessionManager = request.app["manager"]
    session = manager.get(request.match_info["name"])
    body = await _json_body(request)
    try:
        spec = beads_mod.check_new_issue(
            {"title": body.get("title"), "priority": body.get("priority", 2)}
        )
    except beads_mod.BoardRequestError as exc:
        return json_error(400, str(exc))
    if session.exited and not getattr(session, "held_at", None):
        return json_error(
            409, f"{session.sdef.name} has exited -- file it on the board "
            "and queue it to a running session instead"
        )
    board = request.app["beads"]
    try:
        made = await board.create_for(
            session, title=spec["title"],
            description=str(body.get("description") or ""),
            priority=spec["priority"],
        )
    except beads_mod.BeadsUnavailable as exc:
        return json_error(503, str(exc))
    except BeadsError as exc:
        return json_error(400, str(exc))
    primary = not session.sdef.issue
    if primary:
        beads_mod.link_issue(session, made["issue"])
        manager.persist()
    notified = False
    if body.get("notify", True) is not False:
        notified = session.queue_delivery(beads_mod.compose_filed_notice(
            session.sdef.name, made["issue"], spec["title"],
            priority=spec["priority"], primary=primary,
        ))
    return json_response(
        {**made, "primary": primary, "notified": bool(notified),
         "beads": await board.session_view(session)},
        status=201,
    )


async def h_session_reports(request: web.Request) -> web.Response:
    """A session's round reports, newest first — the same list the beads view
    carries, for a caller that wants only the files.

    No session lookup, like the page route below and for the same reason: the
    point of keeping reports outside ``sessions/<name>/`` is that they outlive
    the record, and a listing that 404'd once ``clear-sessions`` ran would
    hand back exactly nothing at the moment the files matter most.
    """
    name = request.match_info["name"]
    try:
        reports_mod.check_session(name)
    except reports_mod.ReportError as exc:
        return json_error(400, str(exc))
    # One listdir plus a head read per report file, on a worker thread like
    # the other report walks (claunch-4p0st.1.1). It reads only the disk.
    listed = await asyncio.to_thread(reports_mod.listing, name)
    return json_response({"session": name, "reports": listed})


async def h_reports_index(request: web.Request) -> web.Response:
    """Every round report on this machine, newest first — the Reports page.

    The rows come off the disk (:func:`reports.index`), which is what lets
    this answer at all: of the sessions that have written one, only a couple
    are usually still running, and the rest were cleared long ago. Asking the
    registry for the list would have returned the two.

    So the registry is asked the other way round — not "which sessions are
    there" but "does the daemon still know THIS one", per row. A live session
    gets its status, a record that has exited gets ``"exited"``, and a session
    the daemon has never heard of (or has cleared) gets ``None``. None of the
    three is a reason to drop the row; the field exists so the page can say
    which link is worth following.
    """
    manager: SessionManager = request.app["manager"]
    known = {s.sdef.name: s.status() for s in manager.list()}
    # The walk is a listdir per session that ever wrote a report plus a head
    # read per file: 1564 reports took 1.41s with a cold page cache
    # (claunch-4p0st.1.1), so it runs on a worker thread. It reads only the
    # disk; the registry lookup above stays on the loop, which owns it.
    found = await asyncio.to_thread(reports_mod.index)
    rows = [
        {**row, "session_status": known.get(row["session"])}
        for row in found
    ]
    return json_response({"reports": rows})


async def h_session_report_file(request: web.Request) -> web.StreamResponse:
    """Serve one report page.

    The session need not exist any more: a report outlives the pane it was
    written in, and refusing to serve a dead session's report would defeat the
    reason it is kept outside ``sessions/<name>/``. The name is validated as a
    path component instead, and the filename must match the indexed form,
    which admits no separators — that, not the session lookup, is what keeps
    the read inside the reports directory.

    The page is agent-written HTML served from the daemon's own origin, where
    the dashboard's auth cookie lives. ``Content-Security-Policy: sandbox``
    drops it into an opaque origin, so a report can style and script itself
    but cannot turn around and call the API as the logged-in operator.
    """
    try:
        path = reports_mod.resolve(request.match_info["name"], request.match_info["file"])
    except reports_mod.ReportError as exc:
        return json_error(400, str(exc))
    if not reports_mod.is_report(path):
        return json_error(404, f"no such report: {request.match_info['file']}")
    return web.FileResponse(
        path,
        headers={
            "Content-Type": "text/html; charset=utf-8",
            "Content-Security-Policy": "sandbox allow-scripts allow-popups",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-cache",
        },
    )


async def _json_body(request: web.Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}
