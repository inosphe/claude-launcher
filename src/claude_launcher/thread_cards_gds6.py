"""The gds6 design-decision card: the first external embed kind (claunch-gi2ru).

A session that needs a person's design decision used to copy the question
into the thread with ``thread_ask`` -- a delegate that drifted from the gds6
original (th-c3e992 m-67bd547e), and the person then had to press the same
choice again on the gds6 delivery screen. Instead the session embeds a
reference, ``gds6:<ws>/<run>/<key>``, and this kind draws the decision as
gds6 holds it now and records the person's pick there.

The contract is gds6-0qw1.63.2, API SHAPE @ 3f39f80f (th-c3e992 m-8d6fe80c;
the "CONTRACT 갱신" comment on claunch-gi2ru):

* read  ``GET  /w/<ws>/api/delivery/<run>/decisions/<key>`` -> ``200 {ok,
  ref, run_id, frame_id, key, kind, question, rationale,
  options[{id,label,consequence}], recommended|null, round,
  state: open|answered|closed, pick{option,by,at}|null,
  chosen{option,source}|null, path}``; ``404`` for an unknown run or key;
  ``409 {state: "proposing"}`` while the decision has no proposal yet -- the
  card shows that as a state ("제안 대기"), not as an error.
* pick  ``POST /w/<ws>/api/delivery/<run>/decisions/<key>/pick``
  ``{option, round, by: "person:<name>"}`` -> ``200 {ok, ref, key, round,
  state, pick, previous|null}``: the value only (no session, no approval).
  ``400`` for an option outside the list, a bad ``by`` or no ``round``;
  ``409 {ok: false, error, round, state}`` when the round moved on (``open``
  and the open round), closed (``closed`` and ``null``) or the decision is
  already confirmed (``answered``).
* auth: the machine token every milestone gds6 call sends
  (:func:`planner_http.auth_headers`, ``Authorization: Bearer <token>``).
* the confirmation (approval) stays a person's act on the gds6 delivery tab;
  the card only picks.

Nothing of the decision is stored in the thread (gds6 is canonical): the
message keeps the reference, and the read asks gds6. To keep a slow gds6 from
holding the thread read, every gds6 card of one page is asked in parallel
under one deadline (:data:`READ_BUDGET`), and an answer is kept for
:data:`CACHE_TTL` seconds keyed by the decision. A pick or a 409 drops that
decision's entry so the next read -- anyone's -- shows the new value.

Where the server is: the reference names the workspace only. The address is
the one the milestone epics already record -- the planner block
(``planner.server`` / ``planner.workspace``) that fleet_status and
milestone_gds6 read -- so it is written in one place (th-684efd m-23557f66):
:func:`server_for` looks through the open milestone epics of the boards the
daemon knows for a gds6 planner block naming that workspace. None, or two
different servers, is a ``missing`` card that says which.
"""
from __future__ import annotations

import getpass
import json
import logging
import re
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import planner_http
from .thread_cards import EMBED_EXCERPT, CardKind, EmbedError, ReadContext, register

log = logging.getLogger("claunch.thread_cards_gds6")

SYNTAX = "gds6:<ws>/<run>/<key>"
_SEG = r"[A-Za-z0-9_.:\-]{1,120}"
REF_RE = re.compile(rf"([A-Za-z0-9_.\-]{{1,80}})/({_SEG})/({_SEG})")
#: Seconds one thread read waits for all of its gds6 cards together.
READ_BUDGET = 2.5
#: Seconds one pick waits for gds6.
PICK_TIMEOUT = 5.0
#: Seconds a decision's answer is reused.
CACHE_TTL = 15.0
#: Seconds the workspace -> server table (built from the boards) is reused.
SERVERS_TTL = 300.0
STATES = ("open", "answered", "closed", "proposing")


# -- the reference --------------------------------------------------------------

def _ref(ws: str, run: str, key: str, raw: Any) -> dict:
    m = REF_RE.fullmatch(f"{ws}/{run}/{key}") if ws and run and key else None
    if m is None:
        raise EmbedError(f"embed {raw!r} names no gds6 decision: write {SYNTAX}")
    return {"gds6": {"ws": m.group(1), "run": m.group(2), "key": m.group(3)}}


def parse_token(token: str) -> Optional[dict]:
    if not token.startswith("gds6:"):
        return None
    parts = token[len("gds6:"):].split("/")
    if len(parts) != 3:
        raise EmbedError(f"embed {token!r} names no gds6 decision: write {SYNTAX}")
    return _ref(*[p.strip() for p in parts], token)


def parse_object(raw: dict) -> Optional[dict]:
    g = raw.get("gds6")
    if not isinstance(g, dict):
        return None
    return _ref(*(str(g.get(k) or "").strip() for k in ("ws", "run", "key")), raw)


def token_of(ref: dict) -> str:
    g = ref.get("gds6") or {}
    return f"gds6:{g.get('ws')}/{g.get('run')}/{g.get('key')}"


# -- where the server is ----------------------------------------------------------

def _board_dirs() -> List[str]:
    """The directories whose boards may hold a milestone epic: every
    registered workspace that exists (the repositories a fleet runs in)."""
    from . import workspaces
    try:
        return [w.path for w in workspaces.list_all() if w.exists()]
    except Exception:  # noqa: BLE001 -- no workspace registry: no boards
        return []


def _planners_of(directory: str) -> List[dict]:
    from . import fleet_preflight, milestone
    try:
        return [e.get("planner") or {} for e in fleet_preflight.milestone_epics(milestone.CliBoard(directory))]
    except Exception:  # noqa: BLE001 -- a board that cannot be read adds nothing
        return []


def collect_servers(dirs: List[str], planners_of: Callable[[str], List[dict]]) -> Dict[str, List[str]]:
    """``{workspace: [server, ...]}`` from the gds6 planner blocks of the
    open milestone epics on the boards of ``dirs``. Two boards naming the
    same server are one entry."""
    out: Dict[str, List[str]] = {}
    for d in dirs:
        for p in planners_of(d):
            if str(p.get("kind") or "gds6") not in planner_http.KINDS:
                continue
            ws = str(p.get("workspace") or "")
            server = str(p.get("server") or "").rstrip("/")
            if not ws or not server:
                continue
            got = out.setdefault(ws, [])
            if server not in got:
                got.append(server)
    return out


#: The lookup's answer while no table has been built yet. Callers tell this
#: case from an unknown workspace by this value (a post answers 503 for it,
#: a recheck answers at once), not by reading the table themselves.
COLD_WHY = ("gds6 서버 목록(마일스톤 에픽의 planner 블록)을 아직 읽지 못했다: "
            "데몬 시작 뒤 첫 읽기가 진행 중이면 잠시 뒤 다시 시도한다")

#: Seconds after a build that raised before the next one starts (s1433-bl's
#: review of claunch-5ms4g): without it a table that stays cold is rebuilt by
#: every lookup as soon as the last build ends, each with its warning line.
FAIL_BACKOFF = 30.0


class ServerTable:
    """The workspace -> server table, built off the read path.

    Building reads every known board's epics (a ``claunch beads`` process per
    board), far too slow for a thread read. So the read only looks up the
    table it has; when the table is older than :data:`SERVERS_TTL` a
    background thread rebuilds it. Before the first build finishes the
    lookup waits for it up to the caller's ``wait``. A build that raised keeps
    the old table, and no new build starts for ``backoff`` seconds."""

    def __init__(self, build: Callable[[], Dict[str, List[str]]], ttl: float = SERVERS_TTL,
                 clock: Callable[[], float] = time.monotonic, backoff: float = FAIL_BACKOFF) -> None:
        self._build = build
        self._ttl = ttl
        self._clock = clock
        self._backoff = backoff
        self._failed_at: Optional[float] = None
        self._lock = threading.Lock()
        self._table: Optional[Dict[str, List[str]]] = None
        self._at = 0.0
        self._running: Optional[threading.Thread] = None
        self._ready = threading.Event()

    def _refresh(self) -> None:
        try:
            table = self._build()
        except Exception as exc:  # noqa: BLE001 -- keep the old table
            # One line per failed build (claunch-5ms4g); the backoff keeps
            # failed builds at least FAIL_BACKOFF apart.
            log.warning("gds6 card server table: build failed: %s", exc)
            table = None
        with self._lock:
            if table is not None:
                self._table, self._at = table, self._clock()
                self._failed_at = None
            else:
                self._failed_at = self._clock()
            self._running = None
        self._ready.set()

    def _kick(self) -> None:
        with self._lock:
            stale = self._table is None or self._clock() - self._at > self._ttl
            if not stale or self._running is not None:
                return
            if self._failed_at is not None and 0 <= self._clock() - self._failed_at < self._backoff:
                return
            if self._table is None:
                # A cold lookup waits for THIS build: after a build that
                # raised, the event is still set from it (claunch-5ms4g).
                self._ready.clear()
            self._running = threading.Thread(target=self._refresh, name="gds6-card-servers", daemon=True)
            self._running.start()

    def warm(self) -> None:
        """Start a build now if the table is cold or stale, without waiting
        for it: the daemon calls this shortly after start (claunch-5ms4g), so
        the first card posted after a restart finds the table built."""
        self._kick()

    @property
    def cold(self) -> bool:
        """No table has been built yet."""
        return self._table is None

    def lookup(self, ws: str, wait: float = 0.0) -> Tuple[Optional[str], str]:
        """``(server, "")`` or ``(None, why)``."""
        self._kick()
        if self._table is None and wait > 0:
            self._ready.wait(wait)
        table = self._table
        if table is None:
            return None, COLD_WHY
        servers = table.get(ws) or []
        if not servers:
            return None, f"워크스페이스 {ws!r}를 가리키는 gds6 planner 블록(마일스톤 에픽)이 없다"
        if len(servers) > 1:
            return None, f"워크스페이스 {ws!r}를 가리키는 gds6 서버가 둘 이상이다: {', '.join(servers)}"
        return servers[0], ""

    def forget(self) -> None:
        with self._lock:
            self._table, self._at = None, 0.0
            self._ready.clear()


SERVERS = ServerTable(lambda: collect_servers(_board_dirs(), _planners_of))


def server_for(ws: str, wait: float = 0.0) -> Tuple[Optional[str], str]:
    return SERVERS.lookup(ws, wait)


def warm() -> bool:
    """Start building the server table in the background when there is a
    board to read; False (nothing started) with no registered workspace."""
    if not _board_dirs():
        return False
    SERVERS.warm()
    return True


# -- the calls -------------------------------------------------------------------

def _path(run: str, key: str, tail: str = "") -> str:
    q = lambda s: urllib.parse.quote(str(s), safe="")  # noqa: E731
    return f"/api/delivery/{q(run)}/decisions/{q(key)}{tail}"


def read_decision(server: str, ws: str, run: str, key: str, *, timeout: float,
                  opener: planner_http.Opener = planner_http._open) -> dict:
    url = planner_http._base(server, ws) + _path(run, key)
    req = urllib.request.Request(url, method="GET", headers={"accept": "application/json"})
    # The daemon reads for whoever opens the thread: no session header
    # (claunch-px83d), whatever the daemon's own environment carries.
    return planner_http._request(req, timeout, opener, session="")


def post_pick(server: str, ws: str, run: str, key: str, body: dict, *, timeout: float = PICK_TIMEOUT,
              opener: planner_http.Opener = planner_http._open) -> dict:
    url = planner_http._base(server, ws) + _path(run, key, "/pick")
    req = urllib.request.Request(url, method="POST", data=json.dumps(body).encode("utf-8"),
                                 headers={"accept": "application/json", "content-type": "application/json"})
    # A person's pick from the dashboard: never a session's header.
    return planner_http._request(req, timeout, opener, session="")


#: Tests replace this to talk to a fake server.
OPENER: planner_http.Opener = planner_http._open


class Cache:
    """Answers kept for :data:`CACHE_TTL`, keyed by (server, ws, run, key).
    The value holds the decision's ``round``; a pick drops the entry."""

    def __init__(self, ttl: float = CACHE_TTL, clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl = ttl
        self.clock = clock
        self._lock = threading.Lock()
        self._rows: Dict[tuple, Tuple[float, dict]] = {}

    def get(self, key: tuple) -> Optional[dict]:
        with self._lock:
            row = self._rows.get(key)
            if row is None or self.clock() - row[0] > self.ttl:
                return None
            return row[1]

    def put(self, key: tuple, value: dict) -> None:
        with self._lock:
            self._rows[key] = (self.clock(), value)

    def drop(self, key: tuple) -> None:
        with self._lock:
            self._rows.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._rows.clear()


#: How many decisions :class:`Frames` remembers before it forgets the one
#: least recently used.
FRAMES_MAX = 512


class Frames:
    """The frame of each decision last read, keyed by (ws, run, key), so a
    card gds6 cannot answer now still links to its delivery screen. Memory
    only, like the cache, and bounded: past :data:`FRAMES_MAX` entries the
    least recently used one is dropped. A card whose frame was dropped is
    drawn without a link until gds6 answers for it again."""

    def __init__(self, limit: int = FRAMES_MAX) -> None:
        self.limit = limit
        self._lock = threading.Lock()
        self._rows: "OrderedDict[tuple, str]" = OrderedDict()

    def get(self, key: tuple) -> str:
        with self._lock:
            frame = self._rows.get(key)
            if frame is None:
                return ""
            self._rows.move_to_end(key)
            return frame

    def put(self, key: tuple, frame: str) -> None:
        with self._lock:
            self._rows[key] = frame
            self._rows.move_to_end(key)
            while len(self._rows) > self.limit:
                self._rows.popitem(last=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._rows)

    def __contains__(self, key: object) -> bool:
        with self._lock:
            return key in self._rows


CACHE = Cache()
FRAMES = Frames()
_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="gds6-card")


# -- the card --------------------------------------------------------------------

_FRAME_RE = re.compile(r"frames/([^/?#]+)")


def _frame_of(path: Any) -> str:
    m = _FRAME_RE.search(str(path or ""))
    return urllib.parse.unquote(m.group(1)) if m else ""


def _link(server: str, ws: str, frame: str) -> str:
    """The delivery screen under the public address (claunch milestone rule:
    ``daemon.fleet_planner_public``, else the server when it is public). The
    answer's own ``path`` may name a loopback address, so it is not used."""
    if not server or not frame:
        return ""
    from . import milestone_gds6
    try:
        return planner_http.delivery_link(milestone_gds6._public_for(server), ws, frame)
    except Exception:  # noqa: BLE001 -- no link rather than a broken one
        return ""


def _options(raw: Any) -> List[dict]:
    out = []
    for o in raw if isinstance(raw, list) else []:
        if not isinstance(o, dict) or not str(o.get("id") or ""):
            continue
        out.append({"id": str(o["id"]), "label": str(o.get("label") or o["id"]),
                    "consequence": str(o.get("consequence") or "")})
    return out


def _value(raw: Any, keys: Tuple[str, ...]) -> Optional[dict]:
    if not isinstance(raw, dict) or not raw.get(keys[0]):
        return None
    return {k: str(raw.get(k) or "") for k in keys}


def card_of(ref: dict, data: dict, server: str) -> dict:
    """The ``ok`` card from gds6's answer."""
    g = ref["gds6"]
    frame = str(data.get("frame_id") or "") or _frame_of(data.get("path"))
    if frame:
        FRAMES.put((g["ws"], g["run"], g["key"]), frame)
    else:
        frame = FRAMES.get((g["ws"], g["run"], g["key"]))
    state = str(data.get("state") or "")
    return {"gds6": dict(g), "status": "ok",
            "question": str(data.get("question") or ""),
            "rationale": str(data.get("rationale") or "")[:EMBED_EXCERPT],
            "options": _options(data.get("options")),
            "recommended": str(data.get("recommended") or ""),
            "pick": _value(data.get("pick"), ("option", "by", "at")),
            "chosen": _value(data.get("chosen"), ("option", "source")),
            "round": data.get("round"),
            "state": state if state in STATES else (state or "open"),
            "link": _link(server, g["ws"], frame)}


#: What gds6 answers while a decision has no proposal yet (GET 409).
PROPOSING = {"state": "proposing", "options": [], "round": None}


def failed_card(ref: dict, status: str, why: str, server: str = "") -> dict:
    g = ref["gds6"]
    frame = FRAMES.get((g["ws"], g["run"], g["key"]))
    return {"gds6": dict(g), "status": status, "why": why, "link": _link(server, g["ws"], frame)}


def _fetch(ref: dict, server: str, timeout: float) -> dict:
    g = ref["gds6"]
    key = (server, g["ws"], g["run"], g["key"])
    hit = CACHE.get(key)
    if hit is not None:
        return card_of(ref, hit, server)
    try:
        data = read_decision(server, g["ws"], g["run"], g["key"], timeout=timeout, opener=OPENER)
    except planner_http.Unreachable as exc:
        return failed_card(ref, "remote", f"gds6에 닿지 못했다: {exc}", server)
    except planner_http.Refused as exc:
        if exc.status == 409 and str((exc.body or {}).get("state") or "") == "proposing":
            # Not an error: the decision exists and waits for its proposal.
            CACHE.put(key, PROPOSING)
            return card_of(ref, PROPOSING, server)
        return failed_card(ref, "missing", f"gds6가 거절했다: {exc}", server)
    except Exception as exc:  # noqa: BLE001 -- one card, not the read
        return failed_card(ref, "missing", f"gds6를 읽지 못했다: {exc}", server)
    CACHE.put(key, data)
    return card_of(ref, data, server)


def resolve(ctx: ReadContext, refs: List[dict], *, budget: Optional[float] = None) -> List[dict]:
    """Every gds6 card of the page, asked in parallel under one deadline."""
    budget = READ_BUDGET if budget is None else budget
    deadline = time.monotonic() + budget
    cards: List[Optional[dict]] = [None] * len(refs)
    futures = {}
    for i, ref in enumerate(refs):
        g = ref["gds6"]
        server, why = server_for(g["ws"], wait=max(0.0, deadline - time.monotonic()))
        if not server:
            cards[i] = failed_card(ref, "missing", why)
            continue
        futures[_POOL.submit(_fetch, ref, server, max(0.1, deadline - time.monotonic()))] = (i, server)
    if futures:
        done, _ = wait(futures, timeout=max(0.0, deadline - time.monotonic()))
        for fut, (i, server) in futures.items():
            if fut in done:
                try:
                    cards[i] = fut.result()
                except Exception as exc:  # noqa: BLE001
                    cards[i] = failed_card(refs[i], "missing", str(exc), server)
            else:
                cards[i] = failed_card(refs[i], "remote", f"gds6가 {budget:g}초 안에 답하지 않았다", server)
    return [c or failed_card(refs[i], "missing", "") for i, c in enumerate(cards)]


# -- the action ------------------------------------------------------------------

def person_name() -> str:
    """The person a dashboard pick is recorded as: ``person:<OS login>``.

    The dashboard's cookie authenticates the one person who owns this daemon
    and carries no name, so the OS login stands for it (claunch-gi2ru plan
    d-person-name, agreed in th-684efd m-23557f66). When the web login
    carries a person's identity, record that instead."""
    try:
        name = getpass.getuser()
    except Exception:  # noqa: BLE001
        name = ""
    return f"person:{name or 'unknown'}"


def pick(app: Any, ref: dict, body: dict, person: str) -> Tuple[int, dict]:
    """Record ``body.option`` for the decision at gds6 (``by`` is ``person``;
    gds6 takes no note). Answers
    ``(200, {result: "recorded", previous, card})``,
    ``(409, {result: "stale", round, state, card})`` or
    ``(4xx/5xx, {result: "refused"|"unreachable", error, card?})``."""
    g = ref["gds6"]
    option = str(body.get("option") or "").strip()
    if not option:
        return 400, {"result": "refused", "error": "option is required"}
    if body.get("round") is None:
        return 400, {"result": "refused", "error": "round is required: the round the card showed"}
    server, why = server_for(g["ws"], wait=PICK_TIMEOUT)
    if not server:
        return 404, {"result": "refused", "error": why}
    payload = {"option": option, "round": body.get("round"), "by": person}
    key = (server, g["ws"], g["run"], g["key"])
    try:
        answer = post_pick(server, g["ws"], g["run"], g["key"], payload, opener=OPENER)
    except planner_http.Refused as exc:
        CACHE.drop(key)
        b = exc.body if isinstance(exc.body, dict) else {}
        if exc.status == 409:
            return 409, {"result": "stale", "round": b.get("round"), "state": b.get("state"),
                         "error": str(exc), "card": _fetch(ref, server, PICK_TIMEOUT)}
        return (exc.status if 400 <= exc.status < 600 else 502), {"result": "refused", "error": str(exc)}
    except planner_http.Unreachable as exc:
        return 502, {"result": "unreachable", "error": f"gds6에 닿지 못했다: {exc}"}
    CACHE.drop(key)
    previous = answer.get("previous") if isinstance(answer, dict) else None
    return 200, {"result": "recorded", "previous": previous, "answer": answer,
                 "card": _fetch(ref, server, PICK_TIMEOUT)}


def action(app: Any, ref: dict, body: dict, person: str) -> Tuple[int, dict]:
    what = str(body.get("action") or "pick")
    if what != "pick":
        return 400, {"result": "refused", "error": f"a gds6 card has one action, pick (not {what!r})"}
    return pick(app, ref, body, person)


KIND = register(CardKind(
    name="gds6", syntax=SYNTAX,
    parse_token=parse_token, parse_object=parse_object,
    owns=lambda r: isinstance(r.get("gds6"), dict),
    dedupe=lambda r: (r["gds6"]["ws"], r["gds6"]["run"], r["gds6"]["key"]),
    resolve=resolve, action=action))
