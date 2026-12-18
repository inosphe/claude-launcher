"""The gds6 page link card (claunch-qssy1): addresses and the status read.

A session posts a card that opens one gds6 planner screen
(``thread_link_card``); the store keeps the workspace and a hash route under
``/w/<workspace>/plane/`` (:func:`threads.store.link_card`). This module is
the daemon's side of the card:

* **where it opens** -- the workspace names a planner server through the
  milestone epics' planner blocks (:func:`thread_cards_gds6.server_for`, the
  same table the decision card reads), and the server names its public
  addresses through ``daemon.fleet_planner_public`` (a string, or a list of
  ``{name, url}`` for a LAN address and relays,
  :func:`planner_http.public_addresses`). Each address joined with the route
  is one link; the thread read attaches them (:func:`attach_links`), so no
  URL is ever stored and a changed relay moves every card.
* **what it says now** -- the gds6 status API (th-16de28 m-aa746b13, the
  "GDS6 STATUS API" comment on claunch-qssy1):
  ``GET /w/<ws>/api/card-state?address=<route without '#'>`` (the parameter
  repeated for a batch, at most :data:`BATCH` of them) answers
  ``{ok, cards: [{ok, address, kind, scope_id, title, milestone, worker,
  question, recommended, waiting_on, status: waiting|answered|gone, reason,
  answer: {option, label, by}|null, answered_at, path}]}``; a card gds6 does
  not know is ``kind: unknown`` with its address only.
  :func:`read_states` is the adapter the polling clock
  (:mod:`daemon.link_card_clock`) calls.
"""
from __future__ import annotations

import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple

from . import planner_http

#: Addresses one status read may carry (gds6 answers 400 past it).
BATCH = 50
#: Seconds one status read waits.
READ_TIMEOUT = 10.0
#: Seconds the post waits for the workspace table while none has been built
#: yet: the first build after a daemon start reads every registered board's
#: milestone epics (18.8 s for 12 boards measured, claunch-5ms4g). A built
#: table, even a stale one, answers at once, so only a cold post waits.
POST_COLD_WAIT = 45.0
#: Seconds a client posting a link card waits for the daemon's answer: the
#: cold wait plus the ordinary 30 s.
POST_CLIENT_TIMEOUT = POST_COLD_WAIT + 30.0
#: Seconds the thread read waits for the workspace table.
READ_WAIT = 1.0
STATUSES = ("waiting", "answered", "gone")

#: Tests replace this to talk to a fake server.
OPENER: planner_http.Opener = planner_http._open


def server_for(ws: str, wait: float = 0.0) -> Tuple[Optional[str], str]:
    from . import thread_cards_gds6
    return thread_cards_gds6.server_for(ws, wait)


def warm() -> bool:
    """Start building the workspace table in the background (claunch-5ms4g)."""
    from . import thread_cards_gds6
    return thread_cards_gds6.warm()


def links_for(ws: str, route: str, wait: float = READ_WAIT) -> Tuple[List[dict], str]:
    """``([{name, url}], "")``: the screen at every public address of the
    workspace's server, in the setting's order; or ``([], why)``."""
    server, why = server_for(ws, wait)
    if not server:
        return [], why
    out = []
    for a in planner_http.public_addresses(server):
        url = planner_http.plane_link(a["url"], ws, route)
        if url:
            out.append({"name": a["name"], "url": url})
    if not out:
        return [], (f"gds6 서버 {server}의 공개 주소가 없다: daemon.fleet_planner_public에 "
                    "그 서버의 주소(문자열 또는 {name, url} 목록)를 적는다")
    return out, ""


def attach_links(messages: list, wait: float = READ_WAIT) -> None:
    """Give every link card of ``messages`` its ``links`` (and ``why`` when
    there are none). The read path only: the thread list never carries them,
    so its change cursor does not move with the setting."""
    memo: Dict[tuple, Tuple[List[dict], str]] = {}
    for m in messages or []:
        data = m.get("data") if isinstance(m, dict) else None
        card = data.get("link_card") if isinstance(data, dict) else None
        if not isinstance(card, dict):
            continue
        key = (str(card.get("workspace") or ""), str(card.get("path") or ""))
        if key not in memo:
            try:
                memo[key] = links_for(*key, wait=wait)
            except Exception as exc:  # noqa: BLE001 -- one card, not the read
                memo[key] = [], str(exc)
        links, why = memo[key]
        card = {**card, "links": [dict(x) for x in links]}
        if why:
            card["why"] = why
        m["data"] = {**data, "link_card": card}


def address_of(route: str) -> str:
    """The status API's ``address``: the route without its ``#``."""
    return str(route or "")[1:] if str(route or "").startswith("#") else str(route or "")


def read_states(server: str, ws: str, routes: List[str], *, timeout: float = READ_TIMEOUT,
                opener: Optional[planner_http.Opener] = None) -> Dict[str, dict]:
    """``{route: card}`` for the routes gds6 answered for, at most
    :data:`BATCH` per call (the caller splits). A card of ``kind: unknown``
    or with no known ``status`` is left out: the clock changes nothing for
    it. Raises :class:`planner_http.Unreachable` / ``Refused`` as every
    planner call does."""
    routes = list(dict.fromkeys(routes))[:BATCH]
    if not routes:
        return {}
    by_address = {address_of(r): r for r in routes}
    query = urllib.parse.urlencode([("address", a) for a in by_address])
    url = planner_http._base(server, ws) + "/api/card-state?" + query
    req = urllib.request.Request(url, method="GET", headers={"accept": "application/json"})
    # The daemon reads for the card's poster: no session header (as the
    # decision card's read, claunch-px83d).
    body = planner_http._request(req, timeout, opener or OPENER, session="")
    out: Dict[str, dict] = {}
    for c in (body or {}).get("cards") or [] if isinstance(body, dict) else []:
        if not isinstance(c, dict):
            continue
        route = by_address.get(str(c.get("address") or ""))
        if route is None or str(c.get("kind") or "") == "unknown":
            continue
        status = str(c.get("status") or "")
        if status not in STATUSES:
            continue
        out[route] = state_of(c)
    return out


def state_of(c: dict) -> dict:
    """The part of a status answer the card keeps (``link_card.state``)."""
    answer = c.get("answer") if isinstance(c.get("answer"), dict) else None
    out = {"status": str(c.get("status") or ""), "kind": str(c.get("kind") or "")}
    if answer:
        out["answer"] = {k: str(answer.get(k) or "") for k in ("option", "label", "by")}
    for k in ("answered_at", "reason", "waiting_on"):
        if c.get(k):
            out[k] = str(c[k])[:500]
    return out


def notice_text(card: dict, state: dict, thread: str) -> str:
    """One line for the poster and the waiting worker:
    ``impl.44b7e02213e3 답함: extend-front-point``, or
    ``<decision> 사라짐: <reason>``."""
    what = card.get("decision") or card.get("title") or card.get("path") or "카드"
    if state.get("status") == "answered":
        a = state.get("answer") or {}
        line = f"{what} 답함: {a.get('option') or a.get('label') or '?'}"
        if a.get("label") and a.get("label") != a.get("option"):
            line += f" ({a['label']})"
    else:
        line = f"{what} 사라짐: {state.get('reason') or '사유 없음'}"
    return f"{line} — gds6 {card.get('workspace')} {card.get('path')} (스레드 {thread})"
