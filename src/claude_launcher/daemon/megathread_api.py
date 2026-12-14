"""HTTP surface of mega threads (claunch-v5nhp).

A mega thread is created from the dashboard, members join as
``(session, thread)`` pairs -- a session with no open thread gets one opened
for it, so the pair always exists -- and the user posts one message that the
router (``daemon/megathread_route.py``) either delivers to the single member
that cleared the threshold or offers to the user as a short list.

Delivery is the threads path and nothing else: the message becomes a normal
user message in the chosen thread (``app["threads_post_user"]``), which types
it into that session and any guests exactly as the threads pane does. The
members that were not chosen are not written to at all; there is no shared
log for them to read later, which is what "does not know about this
conversation" has to mean.

Endpoints (``/api/megathreads``):
  GET    ?closed=          list clusters
  POST   {title, members?} create; members join in the same call
  GET    /settings         the router's policy and the rolling budget in use
  PUT    /settings         partial update of that policy
  GET    /{id}             one cluster with its members
  POST   /{id}/status      {status: open|closed} close or reopen
  POST   /{id}/members     {session, thread?} join (thread opened when absent)
  DELETE /{id}/members/{thread}
  POST   /{id}/route       {text} judge, or {text, choose: [thread, ...]} deliver
  GET    /{id}/routes      the routing log, newest first
  GET    /candidates       ?status=running,paused,...: the sessions the create
                           panel and the add-member select may offer
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from typing import Optional

from aiohttp import web

from .. import store as store_mod
from ..megathread import store as mega_store
from ..threads import store as thread_store
from . import beads as beads_mod, jev, megathread_route as route_mod, paths
from . import session as session_mod

log = logging.getLogger(__name__)

#: How many sessions one preview may score. Each candidate is one Jev call,
#: so the cap is a spend cap: a machine carrying a thousand session records
#: would otherwise turn one click into a thousand requests. The page sends
#: its own shortened list when the reader has narrowed the picker; this is
#: the ceiling for the "score everything I can see" case, newest activity
#: first.
DRAFT_MAX_CANDIDATES = 40


#: The picker's status chips (megathread-page.js ``CATEGORIES``), each read as
#: the ``?state=`` word of the rail's session list that holds exactly that
#: partition (``api._STATE_WORDS``; claunch-e303z.2). ``running`` is the rail's
#: own ``state=current`` -- on a rail read that word is the live partition, and
#: it is the key the shared-reads builder keeps warm, so the default candidate
#: read is the rail poll's stored answer. Every other chip names its partition.
CANDIDATE_STATES = {
    session_mod.CATEGORY_RUNNING: "current",
    session_mod.CATEGORY_HOLD: "hold",
    session_mod.CATEGORY_PAUSED: "paused",
    session_mod.CATEGORY_KILLED: "killed",
    session_mod.CATEGORY_DELAYED: "delayed",
    session_mod.CATEGORY_FAILED: "failed",
    session_mod.CATEGORY_ARCHIVED: "archived",
}

#: The row keys the page reads (megathread-page.js: ``sessionLine``,
#: ``metaLine``, ``roleOf``, ``briefLine``, ``matchesFilter``, ``SORTS``,
#: ``hierarchyOrder``, ``sessionCategory``, ``statusTone``, ``filterChoices``).
#: A key the page reads and this list leaves out would draw an empty column on
#: every row; ``tests/test_megathread_candidates.py`` holds the two together.
CANDIDATE_FIELDS = (
    "name", "status", "role", "project", "parent", "issue", "branch", "note", "kind",
    "progress", "briefing", "created_at", "last_activity_at", "exited_at",
    "archived_at", "held_at", "delayed_at", "failed_at", "paused_at",
)

#: The briefing keys ``briefLine`` falls through, in its order. The rest of
#: the briefing (its state, the summariser's other fields) is not drawn.
CANDIDATE_BRIEFING = ("one_line", "one-line-job-description", "now", "goal")


def candidate_row(row: dict) -> dict:
    """One rail row cut to what the picker draws (:data:`CANDIDATE_FIELDS`).

    ``progress`` keeps its ``text`` (the only key the page reads) and a
    mapping ``briefing`` keeps :data:`CANDIDATE_BRIEFING`; a string briefing
    is the digest itself and is kept whole. Keys the row does not carry stay
    absent rather than written as null, as the rail sends them.
    """
    out = {}
    for key in CANDIDATE_FIELDS:
        if key not in row:
            continue
        value = row[key]
        if key == "progress" and isinstance(value, dict):
            value = {"text": value.get("text")} if value.get("text") else None
        elif key == "briefing" and isinstance(value, dict):
            value = {k: value[k] for k in CANDIDATE_BRIEFING if value.get(k)} or None
        out[key] = value
    return out


def candidate_statuses(raw: str) -> list:
    """The chips a ``?status=`` asks for, in order, without repeats.

    Absent or blank is ``running``: the panel opens on it, and the
    add-member select offers only it (th-48d96d m-531cbb63). An unknown word
    raises ``ValueError`` -- a typo answered with an empty list would read as
    "nobody is in that state".
    """
    words = [w.strip() for w in str(raw or "").split(",") if w.strip()]
    if not words:
        return [session_mod.CATEGORY_RUNNING]
    unknown = [w for w in words if w not in CANDIDATE_STATES]
    if unknown:
        raise ValueError(f"unknown status: {', '.join(unknown)}; "
                         f"one of {', '.join(CANDIDATE_STATES)}")
    return list(dict.fromkeys(words))


def _cfg() -> dict:
    return store_mod.daemon_config()


async def _body(request: web.Request) -> dict:
    try:
        body = await request.json()
    except (ValueError, UnicodeError):
        return {}
    return body if isinstance(body, dict) else {}


def install(app, store: Optional[mega_store.MegaThreadStore] = None):
    manager = app["manager"]
    threads = app["threads"]
    megas = store or mega_store.MegaThreadStore(paths.megathread_db())
    app["megathreads"] = megas

    def fail(exc: Exception) -> web.Response:
        status = getattr(exc, "status", 400)
        return web.json_response({"error": str(exc)}, status=status)

    # -- membership --------------------------------------------------------
    def known(name: str) -> bool:
        try:
            manager.get(name)
            return True
        except Exception:  # noqa: BLE001 -- no such session
            return False

    def open_thread(session: str) -> str:
        """The thread a session joins with: its most recent open one, or a
        new one named after the session."""
        listing = threads.list(session, closed=False)
        if listing["threads"]:
            return listing["threads"][0]["id"]
        res = threads.open(thread_store.USER, session, session)
        return res["thread"]["id"]

    def join(mid: str, session: str, tid: Optional[str] = None) -> dict:
        if not known(session):
            raise mega_store.NotFound(f"no session {session!r} on this daemon")
        if tid:
            thread = threads.get(tid)
            if thread["session"] != session:
                raise mega_store.Conflict(
                    f"thread {tid} belongs to {thread['session']}, not {session}")
        else:
            tid = open_thread(session)
        return megas.add_member(mid, session, tid)

    def member_view(member: dict) -> dict:
        """A member with what the dashboard shows beside it: whether the
        session is up, and the thread's title and unread count."""
        name, tid = member["session"], member["thread"]
        out = dict(member)
        try:
            out["status"] = (manager.get(name).info() or {}).get("status") or "unknown"
        except Exception:  # noqa: BLE001
            out["status"] = "gone"
        try:
            thread = threads.get(tid)
            out.update({
                "thread_title": thread["title"],
                "thread_status": thread["status"],
                "unread": thread.get("agent_unread", 0),
            })
        except Exception:  # noqa: BLE001 -- the thread was dropped outside
            out.update({"thread_title": "", "thread_status": "gone", "unread": 0})
        return out

    def cluster_view(cluster: dict) -> dict:
        return {**cluster, "members": [member_view(m) for m in cluster["members"]]}

    # -- handlers ----------------------------------------------------------
    async def h_list(request: web.Request) -> web.Response:
        closed = (request.query.get("closed") or "") not in ("0", "false", "no")
        res = await asyncio.to_thread(megas.list, closed=closed)
        return web.json_response({**res, "megathreads": [cluster_view(m) for m in res["megathreads"]]})

    async def h_create(request: web.Request) -> web.Response:
        body = await _body(request)
        try:
            cluster = await asyncio.to_thread(megas.create, body.get("title"), actor="user")
        except mega_store.MegaError as exc:
            return fail(exc)
        joined = []
        for entry in body.get("members") or []:
            if not isinstance(entry, dict) or not entry.get("session"):
                continue
            try:
                res = await asyncio.to_thread(
                    join, cluster["id"], str(entry["session"]),
                    str(entry["thread"]) if entry.get("thread") else None)
                joined.append({"session": entry["session"],
                               "thread": entry.get("thread"), "added": res["added"]})
            except mega_store.MegaError as exc:
                joined.append({"session": entry.get("session"), "error": str(exc)})
        cluster = await asyncio.to_thread(megas.get, cluster["id"])
        return web.json_response({"mega": cluster_view(cluster), "joined": joined})

    async def h_get(request: web.Request) -> web.Response:
        try:
            cluster = await asyncio.to_thread(megas.get, request.match_info["id"])
        except mega_store.MegaError as exc:
            return fail(exc)
        return web.json_response({"mega": cluster_view(cluster)})

    async def h_status(request: web.Request) -> web.Response:
        """Close a cluster or open it again.

        Routing refuses a closed cluster with 409, so this is the only way
        back: without it the status column could be set but never changed.
        """
        body = await _body(request)
        status = str(body.get("status") or "").strip()
        if status not in mega_store.STATUSES:
            return web.json_response(
                {"error": f"'status' is one of {', '.join(mega_store.STATUSES)}"}, status=400)
        try:
            cluster = await asyncio.to_thread(
                megas.set_status, request.match_info["id"], status)
        except mega_store.MegaError as exc:
            return fail(exc)
        return web.json_response({"mega": cluster_view(cluster)})

    async def h_add_member(request: web.Request) -> web.Response:
        body = await _body(request)
        session = str(body.get("session") or "")
        if not session:
            return web.json_response({"error": "session is required"}, status=400)
        tid = str(body["thread"]) if body.get("thread") else None
        try:
            res = await asyncio.to_thread(join, request.match_info["id"], session, tid)
        except mega_store.MegaError as exc:
            return fail(exc)
        return web.json_response({"mega": cluster_view(res["mega"]), "added": res["added"]})

    async def h_remove_member(request: web.Request) -> web.Response:
        try:
            res = await asyncio.to_thread(
                megas.remove_member, request.match_info["id"], request.match_info["thread"])
        except mega_store.MegaError as exc:
            return fail(exc)
        return web.json_response({"mega": cluster_view(res["mega"]), "removed": res["removed"]})

    async def h_routes(request: web.Request) -> web.Response:
        try:
            res = await asyncio.to_thread(
                megas.routes, request.match_info["id"], limit=request.query.get("limit") or 50)
        except mega_store.MegaError as exc:
            return fail(exc)
        return web.json_response(res)

    async def h_settings(request: web.Request) -> web.Response:
        cfg = await asyncio.to_thread(_cfg)
        pol = route_mod.policy(cfg)
        used = await asyncio.to_thread(megas.usage_tokens, kind="route")
        draft_used = await asyncio.to_thread(megas.usage_tokens, kind="draft")
        key, source = jev.resolve_key(cfg)
        return web.json_response({"settings": {
            **pol,
            "model_pin": str(cfg.get("jev_model_megathread") or ""),
            "budget_used_tokens": used,
            "budget_remaining_tokens": max(0, pol["budget_tokens"] - used) if pol["budget_tokens"] else None,
            "draft_budget_used_tokens": draft_used,
            "draft_budget_remaining_tokens": (max(0, pol["draft_budget_tokens"] - draft_used)
                                              if pol["draft_budget_tokens"] else None),
            "key_set": bool(key),
            "key_source": source,
        }})

    async def h_put_settings(request: web.Request) -> web.Response:
        body = await _body(request)
        numbers = {
            "threshold_ratio": ("megathread_threshold_ratio", 1.0, None),
            "budget_tokens": ("megathread_jev_budget_tokens", 0.0, None),
            "draft_budget_tokens": ("megathread_draft_budget_tokens", 0.0, None),
            "max_chars": ("megathread_max_chars", 200.0, 60000.0),
            "concurrency": ("megathread_concurrency", 1.0, 32.0),
        }
        writes = []
        for field, (key, low, high) in numbers.items():
            if field not in body:
                continue
            try:
                value = float(body[field])
            except (TypeError, ValueError):
                return web.json_response({"error": f"'{field}' must be a number"}, status=400)
            # NaN compares false against every bound, so it would slip past the
            # span check and then sit in the config: a budget that is NaN
            # raises on every routing, and a NaN threshold would make no
            # member clear it.
            if not math.isfinite(value):
                return web.json_response({"error": f"'{field}' must be a finite number"}, status=400)
            if value < low or (high is not None and value > high):
                span = f"{low:g}..{high:g}" if high is not None else f">= {low:g}"
                return web.json_response({"error": f"'{field}' must be {span}"}, status=400)
            writes.append((key, int(value) if field != "threshold_ratio" else value))
        if "model" in body:
            model = body["model"]
            if model is not None and not isinstance(model, str):
                return web.json_response({"error": "'model' must be a string"}, status=400)
            # An empty model clears the pin: the feature follows jev_model.
            writes.append(("jev_model_megathread", (model or "").strip() or None))
        try:
            for key, value in writes:
                await asyncio.to_thread(store_mod.set_daemon_field, key, value)
        except store_mod.StoreError as exc:
            return web.json_response({"error": str(exc)}, status=500)
        return await h_settings(request)

    # -- routing -----------------------------------------------------------
    #: One lock per cluster, for the budget check -> Jev calls -> log window.
    locks: dict = {}

    def cluster_lock(mid: str) -> asyncio.Lock:
        """One routing at a time per cluster.

        The budget is read, the calls are made, and the spend is written in
        that order. Two routings of the same cluster at once would each read
        the same usage and each pass a ceiling that only one of them fits
        under. The lock is per cluster, so a ten-member routing does not hold
        up a one-member routing somewhere else. The window also covers
        delivery, because the log row is what the next routing checks.
        """
        lock = locks.get(mid)
        if lock is None:
            lock = locks[mid] = asyncio.Lock()
        return lock

    async def ledger(mid: str, text: str, **fields):
        """Write one routing to the log; return ``(row, error)``.

        A failure here must not turn a message the user already received into
        a 500: the answer still says what was delivered, and ``ledger_error``
        says the accounting for it did not land.
        """
        try:
            return await asyncio.to_thread(megas.record_route, mid, text, **fields), None
        except Exception as exc:  # noqa: BLE001 -- the delivery already happened
            log.exception("megathread: could not log the routing of %s", mid)
            return None, str(exc)

    def deliver(chosen: list[dict], text: str) -> list[dict]:
        """Post the message into each chosen thread; nothing else is written."""
        post = app.get("threads_post_user")
        out = []
        for member in chosen:
            tid = member["thread"]
            try:
                if post is None:
                    raise RuntimeError("threads_api is not installed")
                res = post(tid, text)
                hold = res.get("hold")
                # A message whose mentions name only guests is typed into them
                # and nowhere else (threads_api.session_mentions), so the
                # owner's ``delivered`` alone would record it as undelivered
                # while a guest read it (claunch-p9wes.1.1).
                guests = [n for n, ok in (res.get("guests_delivered") or {}).items() if ok]
                gholds = res.get("guests_hold") or {}
                # A block queued for an exited session is typed in only when
                # that session is launched again (daemon/thread_notices.py),
                # so it is not "delivered" yet in the ledger's sense (its
                # ``delivered`` means typed into a terminal, and the thread row
                # itself stays after the session is gone). Which target was
                # typed decides: one exited guest beside a live owner leaves
                # the row delivered, and ``queued`` is only for a message that
                # reached no terminal at all (claunch-p9wes.1.1).
                typed = (bool(res.get("delivered")) and hold != "exited") or any(
                    gholds.get(n) != "exited" for n in guests)
                queued = (not typed) and (hold == "exited" or any(h == "exited" for h in gholds.values()))
                out.append({
                    "thread": tid,
                    "session": member.get("session") or res["thread"]["session"],
                    "delivered": typed,
                    "queued": queued,
                    "hold": hold,
                    "guests": guests,
                    "guests_hold": gholds,
                })
            except Exception as exc:  # noqa: BLE001 -- one thread, one report
                log.info("megathread: could not deliver to %s: %s", tid, exc)
                out.append({"thread": tid, "session": member.get("session"), "delivered": False,
                            "error": str(exc)})
        return out

    # -- the picker's candidates (claunch-e303z.2) ---------------------------
    async def carried(request: web.Request, path: str):
        """One of this daemon's own GET reads, answered by its route.

        The read goes through the router (``api._batch_one``), so it is the
        same handler -- and the same shared-reads store and its invalidation
        -- that answers the rail's direct poll. No answer is kept here: what
        is stale here is stale there, and nowhere else.
        """
        from . import api as api_mod  # api installs this module; import at call time
        answer = await api_mod._batch_one(request, path)  # noqa: SLF001
        payload = answer.payload
        if isinstance(payload, str):
            payload = await asyncio.to_thread(json.loads, payload)
        return payload if isinstance(payload, dict) else {}

    async def h_candidates(request: web.Request) -> web.Response:
        """The sessions the picker may offer, by status chip.

        Starts from what the page asks for rather than the whole registry:
        the panel opens on ``running`` and asks for another partition only
        when its chip is ticked, so the archived records (13,392 rows and
        17.5 MB with the rest on 2026-12-14, 25.6 s for the first read after
        a boot) are read only by a reader who asked to see them. Each chip is
        the rail's own partition read (:data:`CANDIDATE_STATES`) cut to
        :data:`CANDIDATE_FIELDS`, joined with the mesh roster the page used
        to read beside it.
        """
        try:
            statuses = candidate_statuses(request.query.get("status") or "")
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        from . import api as api_mod
        sessions: list = []
        seen: set = set()
        try:
            for status in statuses:
                doc = await carried(
                    request, f"/api/sessions?view=rail&state={CANDIDATE_STATES[status]}")
                for row in doc.get("sessions") or []:
                    name = str((row or {}).get("name") or "")
                    if not name or name in seen:
                        continue
                    seen.add(name)
                    sessions.append(candidate_row(row))
        except api_mod._ReadRefused as exc:  # noqa: SLF001
            return web.json_response({"error": exc.message}, status=502)
        mesh_of: dict = {}
        mesh_names: list = []
        try:
            roster = await carried(request, "/api/mesh?view=rail")
        except Exception as exc:  # noqa: BLE001 -- the join is optional, as it was
            log.debug("megathread candidates: no mesh roster: %s", exc)
            roster = {}
        for mesh in roster.get("meshes") or []:
            mname = str((mesh or {}).get("name") or "")
            if mname and mname not in mesh_names:
                mesh_names.append(mname)
            for member in (mesh or {}).get("members") or []:
                session = str((member or {}).get("session") or "")
                if session in seen:
                    mesh_of[session] = {"mesh": mname, "role": (member or {}).get("role") or ""}
        return web.json_response({
            "statuses": statuses,
            "sessions": sessions,
            "mesh_of": mesh_of,
            "mesh_names": mesh_names,
        })

    # -- the create form's preview -----------------------------------------
    def draft_candidates() -> list:
        """Every session a preview may score: the live fleet, newest
        activity first, capped at :data:`DRAFT_MAX_CANDIDATES`.

        Archived records are left out -- nobody is putting a retired session
        into a new conversation -- and so is nothing else: a hold or a killed
        record is still a place a thread can be written to, and the reader
        sees its state in the picker before ticking it.
        """
        rows = []
        for session in manager.list():
            if getattr(session, "archived_at", None):
                continue
            try:
                info = session.info() or {}
            except Exception:  # noqa: BLE001 -- a record that will not answer
                info = {}
            rows.append({
                "name": session.sdef.name,
                "at": str(info.get("last_activity_at") or info.get("created_at") or ""),
            })
        rows.sort(key=lambda r: r["at"], reverse=True)
        return [r["name"] for r in rows[:DRAFT_MAX_CANDIDATES]]

    async def draft_facts(sessions: list) -> dict:
        """:func:`route_mod.draft_facts` for each candidate (claunch-wlk6g).

        The board listing is the cached one the rail reads
        (``issues_or_stale``), one per board, so a preview over forty
        sessions forks ``br`` at most once per board and usually not at all.
        A board that cannot be read leaves the issues out and keeps the rest:
        the preview scored without these facts before, and it still can.
        """
        board = app.get("beads")
        listings: dict = {}
        out: dict = {}
        for name in sessions:
            try:
                sdef = manager.get(name).sdef
            except Exception:  # noqa: BLE001 -- checked by the caller; gone since
                continue
            cwd = getattr(sdef, "cwd", "") or ""
            issues: list = []
            if board is not None and cwd:
                try:
                    if board.available():
                        root = await board.root_for(cwd)
                        if board.has_board(root):
                            key = str(root)
                            if key not in listings:
                                listings[key] = await board.issues_or_stale(root)
                            issues = beads_mod.match(listings[key], name,
                                                     issue=getattr(sdef, "issue", None),
                                                     task=getattr(sdef, "task", None))
                except Exception as exc:  # noqa: BLE001 -- no board, no titles
                    log.debug("megathread: no board facts for %s: %s", name, exc)
            try:
                out[name] = await asyncio.to_thread(
                    route_mod.draft_facts, name, sdef,
                    workspace=beads_mod.workspace_for(cwd), issues=issues)
            except Exception as exc:  # noqa: BLE001 -- the record still stands
                log.debug("megathread: no facts for %s: %s", name, exc)
        return out

    async def h_draft(request: web.Request) -> web.Response:
        """Score a topic against sessions; write nothing but the ledger row.

        The create form asks which sessions a topic belongs to before the
        cluster exists, so this endpoint opens no thread and adds no member.
        It spends Jev input tokens, and it is charged to its own rolling
        budget (``megathread_draft_budget_tokens``) rather than to the
        routing budget: a preview the user abandons must not eat the ceiling
        that decides whether a real message reaches anyone.
        """
        body = await _body(request)
        topic = str(body.get("topic") or "").strip()
        if not topic:
            return web.json_response({"error": "topic is required"}, status=400)
        wanted = body.get("sessions")
        if wanted is None:
            sessions = await asyncio.to_thread(draft_candidates)
        elif isinstance(wanted, list):
            sessions = []
            for entry in wanted:
                name = str(entry or "").strip()
                if name and name not in sessions:
                    sessions.append(name)
            missing = [name for name in sessions if not known(name)]
            if missing:
                return web.json_response(
                    {"error": f"no such session: {', '.join(missing)}"}, status=400)
            if len(sessions) > DRAFT_MAX_CANDIDATES:
                return web.json_response(
                    {"error": f"at most {DRAFT_MAX_CANDIDATES} sessions per preview"},
                    status=400)
        else:
            return web.json_response({"error": "'sessions' is a list of names"}, status=400)
        if not sessions:
            return web.json_response({"error": "no sessions to score"}, status=400)

        cfg = await asyncio.to_thread(_cfg)
        pol = route_mod.policy(cfg)
        limit = pol["draft_budget_tokens"]
        if limit:
            used = await asyncio.to_thread(megas.usage_tokens, kind="draft")
            estimate = len(sessions) * (pol["max_chars"] // route_mod.CHARS_PER_TOKEN + 200) \
                + len(topic) // route_mod.CHARS_PER_TOKEN
            if used + estimate > limit:
                exc = route_mod.BudgetExceeded(used, limit, estimate)
                return web.json_response(
                    {"error": str(exc), "used_tokens": used, "limit_tokens": limit,
                     "estimated_tokens": estimate}, status=429)

        facts = await draft_facts(sessions)
        result = await route_mod.draft(manager, threads, sessions, topic, cfg=cfg, facts=facts)
        ledger_error = None
        try:
            await asyncio.to_thread(
                megas.record_route, "", topic, kind="draft",
                verdict="choose" if result["recommended"] else "none",
                threshold=result["threshold"],
                candidates=result["members"],
                # A preview delivers nothing, so there is no chosen set: the
                # user has not decided yet, and the log must not read as if
                # the recommended members had been written to.
                chosen=[],
                tokens=result.get("tokens") or 0,
                model=result.get("model") or pol["model"],
                error="; ".join(f"{m['session']}: {m['error']}"
                                for m in result["members"] if m.get("error"))[:500],
            )
        except Exception as exc:  # noqa: BLE001 -- the preview still stands
            log.exception("megathread: could not log the draft preview")
            ledger_error = str(exc)
        used = await asyncio.to_thread(megas.usage_tokens, kind="draft")
        return web.json_response({
            **result,
            "ledger_error": ledger_error,
            "budget_used_tokens": used,
            "budget_remaining_tokens": max(0, limit - used) if limit else None,
        })

    async def h_route(request: web.Request) -> web.Response:
        mid = request.match_info["id"]
        body = await _body(request)
        text = str(body.get("text") or "").strip()
        if not text:
            return web.json_response({"error": "text is required"}, status=400)
        try:
            cluster = await asyncio.to_thread(megas.get, mid)
        except mega_store.MegaError as exc:
            return fail(exc)
        if cluster["status"] != "open":
            return web.json_response(
                {"error": f"mega thread {mid} is {cluster['status']}; only an open one routes"},
                status=409)
        members = cluster["members"]
        if not members:
            return web.json_response({"error": "this mega thread has no members"}, status=400)

        cfg = await asyncio.to_thread(_cfg)
        pol = route_mod.policy(cfg)

        # The user already chose (the answer to an earlier "choose" or
        # "none"): deliver without asking Jev again.
        choose = body.get("choose")
        if choose is not None:
            if not isinstance(choose, list) or not choose:
                return web.json_response({"error": "'choose' is a list of thread ids"}, status=400)
            by_thread = {m["thread"]: m for m in members}
            # A repeated id is the same thread, and posting twice would put the
            # message in it twice.
            picked_ids: list[str] = []
            for entry in choose:
                tid = str(entry)
                if tid not in picked_ids:
                    picked_ids.append(tid)
            unknown = [tid for tid in picked_ids if tid not in by_thread]
            if unknown:
                return web.json_response(
                    {"error": f"not members of {mid}: {', '.join(unknown)}"}, status=400)
            picked = [by_thread[tid] for tid in picked_ids]
            sent = await asyncio.to_thread(deliver, picked, text)
            row, ledger_error = await ledger(
                mid, text, verdict="manual", threshold=pol["threshold"],
                candidates=[], chosen=picked_ids, tokens=0,
                model=pol["model"], delivered=any(s.get("delivered") for s in sent))
            return web.json_response({
                "verdict": "manual", "delivered": sent, "route": row,
                "ledger_error": ledger_error,
                "budget_used_tokens": await asyncio.to_thread(
                    megas.usage_tokens, kind="route"),
            })

        async with cluster_lock(mid):
            # Budget: refuse before spending, not after. The estimate is rough
            # on purpose (a state is assembled per member), and over-counting
            # only means the ceiling bites slightly early. Only ``route`` rows
            # count here: the create form's previews have their own ceiling,
            # and an abandoned topic must not close the way to a real message.
            if pol["budget_tokens"]:
                used = await asyncio.to_thread(megas.usage_tokens, kind="route")
                estimate = len(members) * (pol["max_chars"] // route_mod.CHARS_PER_TOKEN + 200) \
                    + len(text) // route_mod.CHARS_PER_TOKEN
                if used + estimate > pol["budget_tokens"]:
                    exc = route_mod.BudgetExceeded(used, pol["budget_tokens"], estimate)
                    return web.json_response(
                        {"error": str(exc), "used_tokens": used,
                         "limit_tokens": pol["budget_tokens"],
                         "estimated_tokens": estimate}, status=429)

            judgment = await route_mod.evaluate(manager, threads, members, text, cfg=cfg)
            delivered = []
            if judgment["verdict"] == "auto":
                delivered = await asyncio.to_thread(deliver, judgment["options"], text)
            row, ledger_error = await ledger(
                mid, text,
                verdict=judgment["verdict"], threshold=judgment["threshold"],
                candidates=[{k: r.get(k) for k in ("session", "thread", "p_mine", "p_not_mine",
                                                   "logit", "choice", "confidence", "error")}
                            for r in judgment["candidates"]],
                chosen=[m["thread"] for m in judgment["options"]]
                if judgment["verdict"] == "auto" else [],
                tokens=judgment.get("tokens") or 0, model=judgment.get("model") or pol["model"],
                # The list itself only says a delivery was attempted. The flag
                # is whether any thread actually accepted the message; an
                # exited session leaves a row but types nothing.
                delivered=any(d.get("delivered") for d in delivered),
                error="; ".join(f"{e.get('thread') or e.get('session')}: {e['error']}"
                                for e in judgment.get("errors") or [])[:500])
            used = await asyncio.to_thread(megas.usage_tokens, kind="route")
        return web.json_response({
            **judgment,
            "delivered": delivered,
            "route": row,
            "ledger_error": ledger_error,
            "budget_used_tokens": used,
            "budget_remaining_tokens": (max(0, pol["budget_tokens"] - used)
                                        if pol["budget_tokens"] else None),
        })

    # -- wiring ------------------------------------------------------------
    # No exit hook: a session that ends keeps its seat. Membership is the
    # user's arrangement, not a liveness fact, and a resumed session with the
    # same name and thread would otherwise find itself outside the cluster it
    # was put in. A member whose session is down shows as ``gone`` instead
    # (``member_view``), and delivery to its thread still goes through the
    # threads path.
    r = app.router
    r.add_get("/api/megathreads", h_list)
    r.add_post("/api/megathreads", h_create)
    r.add_get("/api/megathreads/settings", h_settings)
    r.add_get("/api/megathreads/candidates", h_candidates)
    r.add_put("/api/megathreads/settings", h_put_settings)
    # The preview's retry is a second POST of the same body: a separate
    # route would be the same handler under another name.
    r.add_post("/api/megathreads/draft", h_draft)
    r.add_get("/api/megathreads/{id}", h_get)
    r.add_get("/api/megathreads/{id}/routes", h_routes)
    r.add_post("/api/megathreads/{id}/status", h_status)
    r.add_post("/api/megathreads/{id}/members", h_add_member)
    r.add_delete("/api/megathreads/{id}/members/{thread}", h_remove_member)
    r.add_post("/api/megathreads/{id}/route", h_route)
    return megas
