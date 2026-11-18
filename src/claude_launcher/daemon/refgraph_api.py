"""Read API of the reference graph (claunch-5cijd.15).

``GET  /api/refgraph/node?id=<kind:id>[&direction=out|in|both][&src=code|model]``
    The live edges touching one node, each with the other end's ``title``
    and ``status`` read from its source now (nothing is copied into the
    graph).
``GET  /api/refgraph/edges?since=<epoch|ISO>&until=<epoch|ISO>[&src=][&rel=][&describe=1][&owners=1]``
    The live edges whose ``at`` falls in the window (default: the last day).
    ``owners=1`` adds ``owners``: for every ``thread``/``tmsg`` end, the
    session that owns its thread (the attention path page,
    claunch-5cijd.12, draws such an edge on that session's lane).
``GET  /api/refgraph/stats?since=&until=``
    Edge counts by ``src`` and ``rel`` and the unresolved tally per kind.
``POST /api/refgraph/scan``
    Run one extraction pass now.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, Optional, Tuple

from aiohttp import web

from . import refgraph as rg
from . import refgraph_extract, refgraph_store
from .ctxsum_events import to_epoch

DAY = 86400.0
#: Edges answered per read.
LIMIT_MAX = 5000


def _error(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status)


def _time(value: Any) -> Optional[float]:
    """Epoch seconds (a number, written as text in a query) or ISO 8601."""
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return to_epoch(value)


def _window(q) -> Tuple[float, float]:
    until, since = _time(q.get("until")), _time(q.get("since"))
    until = time.time() if until is None else until
    since = until - DAY if since is None else since
    return since, until


def _limit(q, default: int) -> int:
    try:
        return max(1, min(LIMIT_MAX, int(q.get("limit") or default)))
    except ValueError:
        return default


def _src(q) -> Optional[str]:
    src = q.get("src") or None
    if src is not None and src not in refgraph_store.SOURCES:
        raise ValueError(f"src must be one of {', '.join(refgraph_store.SOURCES)}")
    return src


async def _describe(scanner: refgraph_extract.Scanner, edges, *, center: Optional[str] = None
                    ) -> Dict[str, Dict[str, Any]]:
    resolver, _ = await scanner.resolver()
    nodes = {e["from"] for e in edges} | {e["to"] for e in edges}
    if center:
        nodes.add(center)
    return {n: resolver.describe(n) for n in sorted(nodes)}


def thread_owners(threads, node_ids) -> Dict[str, str]:
    """``{node: session}`` for the ``thread:``/``tmsg:`` ids among
    ``node_ids``: the session column of the thread store's ``threads`` row
    (a ``tmsg`` through its ``messages`` row). Read only; an id the store
    does not hold is left out."""
    tids, mids = {}, {}
    for n in node_ids:
        kind, ident = rg.split(n)
        if kind == "thread":
            tids[ident] = n
        elif kind == "tmsg":
            mids[ident] = n
    if threads is None or not (tids or mids):
        return {}
    out: Dict[str, str] = {}
    with threads._connect() as db:
        if tids:
            q = ",".join("?" * len(tids))
            for tid, session in db.execute(
                    f"SELECT id, session FROM threads WHERE id IN ({q})", list(tids)):
                out[tids[tid]] = session
        if mids:
            q = ",".join("?" * len(mids))
            for mid, session in db.execute(
                    "SELECT m.mid, t.session FROM messages m JOIN threads t ON t.id = m.thread "
                    f"WHERE m.mid IN ({q})", list(mids)):
                out[mids[mid]] = session
    return out


async def h_node(request: web.Request) -> web.Response:
    scanner: refgraph_extract.Scanner = request.app["refgraph"]
    q = request.query
    node_id = q.get("id") or ""
    if rg.split(node_id)[0] not in rg.KINDS or not rg.split(node_id)[1]:
        return _error(f"id must be <kind>:<id>, kind one of {', '.join(rg.KINDS)}")
    direction = q.get("direction") or "both"
    if direction not in ("out", "in", "both"):
        return _error("direction must be out, in or both")
    try:
        src = _src(q)
    except ValueError as exc:
        return _error(str(exc))
    edges = await asyncio.to_thread(scanner.graph.neighbors, node_id, direction=direction,
                                    src=src, limit=_limit(q, 500))
    nodes = await _describe(scanner, edges, center=node_id)
    return web.json_response({"node": node_id, "edges": edges, "nodes": nodes})


async def h_edges(request: web.Request) -> web.Response:
    scanner: refgraph_extract.Scanner = request.app["refgraph"]
    q = request.query
    try:
        src = _src(q)
    except ValueError as exc:
        return _error(str(exc))
    since, until = _window(q)
    if until <= since:
        return _error("until must be after since")
    edges = await asyncio.to_thread(scanner.graph.between, since, until, src=src,
                                    rel=q.get("rel") or None, limit=_limit(q, 2000))
    out: Dict[str, Any] = {"since": since, "until": until, "edges": edges}
    if q.get("describe") in ("1", "true"):
        out["nodes"] = await _describe(scanner, edges)
    if q.get("owners") in ("1", "true"):
        ends = {e["from"] for e in edges} | {e["to"] for e in edges}
        out["owners"] = await asyncio.to_thread(thread_owners, request.app.get("threads"), ends)
    return web.json_response(out)


async def h_stats(request: web.Request) -> web.Response:
    scanner: refgraph_extract.Scanner = request.app["refgraph"]
    since, until = _window(request.query)
    stats = await asyncio.to_thread(scanner.graph.stats, since, until)
    return web.json_response({"since": since, "until": until, **stats})


async def h_scan(request: web.Request) -> web.Response:
    scanner: refgraph_extract.Scanner = request.app["refgraph"]
    return web.json_response(await scanner.scan())


def install(app) -> refgraph_extract.Scanner:
    """Routes plus the scan clock, started and stopped with the app."""
    scanner = refgraph_extract.Scanner(app)
    app["refgraph"] = scanner
    app.router.add_get("/api/refgraph/node", h_node)
    app.router.add_get("/api/refgraph/edges", h_edges)
    app.router.add_get("/api/refgraph/stats", h_stats)
    app.router.add_post("/api/refgraph/scan", h_scan)

    async def _start(_app) -> None:
        scanner.start()

    async def _stop(_app) -> None:
        await scanner.shutdown()

    app.on_startup.append(_start)
    app.on_shutdown.append(_stop)
    return scanner
