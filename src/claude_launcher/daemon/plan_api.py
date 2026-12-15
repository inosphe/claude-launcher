"""Session plan routes (claunch-7jzp8): the plan a session writes into its
plan pane, and the decisions the user takes there.

  GET  /api/plan?session=<name>          one session's plan ({"plan": null} without one)
  GET  /api/plan?session=&round=<run>/<n>  one sealed round of it (claunch-r3j1o.1; <run>/unknown too)
  GET  /api/plan/rounds?session=<name>   its sealed rounds, oldest first, and the current plan's round
  GET  /api/plan/rail                    per session with a plan: title, context, summary
  GET  /api/plan/joint?session=<name>    the joint tree holding it (plan/joint.py); no session: every tree
  GET  /api/plan/overview[?all=1&project=]  every running session's stage, run and plan progress (plan/overview.py)
  GET  /api/plan/aggregators             each project's aggregation session
  POST /api/plan/aggregators/{project}/start  start it {profile, model?, effort?, name?}         (the user)
  POST /api/plan                         set       {session, revision, title, goal?, issue?, steps?, closure?}
  POST /api/plan/node/{id}               patch     {session, title?, detail?, status?, options?, reopen?}
  POST /api/plan/clear                   clear     {session, revision}  (the plan is sealed first)
  POST /api/plan/round                   new_round {session, run, round, title?, goal?, issue?, leftover?}
  POST /api/plan/node/{id}/decide        decide    {session, rev, choice?|verdict?|action?|ruling?, note?}  (the user;
                                         ruling = agree | revise | exclude on an invariant, claunch-sq0g4.1)
  POST /api/plan/stance/{axis}           set_stance {session, rev, level, note?}  (the user: risk | exploration | refactor)
  POST /api/plan/feedback                feedback  {session, text, node?}                       (the user)
  POST /api/plan/node/{id}/deliver       deliver the waiting notification now {session}        (the user)

Every decision the user reads carries one choice the session did not write:
``plan_store.REDISCUSS``, 「결정 불가 - 재논의 요망」 (claunch-fiv0g). Picking
it settles nothing -- the decision stays unchosen and waits on the user -- and
the session is told (``rediscuss_text``) to rework the decision.

Who is calling follows qa_api, with one difference: every plan route names
the plan's ``session``, so the caller is told by ``by`` -- the plan_* MCP
tools send ``by: $CLAUNCH_SESSION``; a body without ``by`` is the user (the
dashboard). The store refuses the user's hand on the plan and a session's
hand on a decision, and any session's hand on another session's plan.

Reading is open: any session may read any plan (``plan_get session=``), so a
leader reads its workers' plans and the joint views (claunch-7jzp8.1, .3)
need no second surface.

A decision or a comment the user saves is typed into the owning session as
a ``[claunch plan]`` block that carries what was decided and on what, so the
agent acts on it without a read. Delivery is tracked the way QA tracks it
(qa_api.Outbox, one latest notification per node).

A project's aggregation session (claunch-7jzp8.3) is started from the plan
page the way an operator v2's session is started from its view: one session
per project, bound in ``plan_aggregators.json`` and kept alive. It reads the
project's sessions (plan_overview, plan_get) and writes the project plan as
its own plan, so the page shows it and the user's decisions on it are typed
back into it like any session's.

The plan's ``context`` (project, cwd, spawn parent) is written by the daemon
from the session's record on every set, not by the session: the aggregated
views group plans by it, and a session cannot misplace itself.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Optional

from aiohttp import web

from .. import atomic
from ..plan import joint as plan_joint
from ..plan import overview as plan_overview
from ..plan import store as plan_store
from . import actors, paths
from .qa_api import Outbox
from .session import delivery_wake

log = logging.getLogger(__name__)

PREFIX = "[claunch plan]"


def _paused_in_plan_gate(outbox, session: str) -> bool:
    """Whether ``session``'s v2 run waits in the plan gate's ``pause``.

    The pause is the run's (``daemon/cflow2_pause``), not the session's
    reminder pause, so the wake and recovery paths see an ordinary session.
    """
    try:
        from . import cflow2_pause
        return cflow2_pause.session_paused(outbox.manager, session)
    except Exception:  # noqa: BLE001 - unreadable is not paused
        return False


def _quote(text: str) -> str:
    return "\n".join("  > " + line for line in (text or "").splitlines()) or "  > (empty)"


def _what(node: dict) -> list[str]:
    lines = [f"  {node['kind']} {node['id']} (rev {node['rev']}): {node['title']}"]
    if node.get("detail"):
        lines.append(_quote(node["detail"]))
    return lines


def decided_text(session: str, node: dict, previous: Optional[dict]) -> str:
    res = node.get("result") or {}
    kind = node["kind"]
    if kind == "decision":
        opts = {o["label"]: o for o in node.get("options") or []}
        opt = opts.get(res.get("choice"), {})
        was = (previous or {}).get("choice")
        changed = bool(was) and was != res.get("choice")
        if changed:
            whose = "your default" if previous.get("by") == "agent" else "their earlier choice"
            head = (f"{PREFIX} The user CHANGED your plan's decision {node['id']}: \"{was}\" -> "
                    f"\"{res.get('choice')}\" (replacing {whose}):")
            old = opts.get(was, {})
            body = _what(node) + [
                f"  before: \"{was}\"",
                f"    expected effect: {old.get('effect', '(the option is no longer listed)')}",
                f"    risk: {old.get('risk', '')}",
                f"  after: \"{res.get('choice')}\"",
                f"    expected effect: {opt.get('effect', '')}",
                f"    risk: {opt.get('risk', '')}",
            ]
            then = (f"Steer to the new branch now. Re-check what you did on \"{was}\": steps you finished or "
                    f"started for it, code and commits it shaped, and the nodes under \"{was}\" (they no "
                    f"longer count). Undo or redo what the new choice changes, and rewrite the plan with "
                    f"plan_set so the nodes under \"{res.get('choice')}\" show the path you now take. If "
                    f"switching costs more than the note suggests the user expects, say so in a thread "
                    f"before you undo work.")
        else:
            head = f"{PREFIX} The user chose \"{res.get('choice')}\" on your plan's decision {node['id']}:"
            body = _what(node) + [f"  expected effect: {opt.get('effect', '')}", f"  risk: {opt.get('risk', '')}"]
            then = ("Follow that branch: rewrite the steps under it with plan_set (or patch them with plan_node) "
                    "so the plan shows the path you now take. Send this decision's own words back exactly as "
                    "plan_get returns them: a rewrite that rewords an answered decision is refused, and asking "
                    "again is plan_node reopen=<what changed>.")
            if was:
                then = ("They confirmed " + ("your default" if previous.get("by") == "agent" else
                                             "their earlier choice") + "; nothing changes. " + then)
    elif kind == "invariant":
        if node.get("revision_requested") and not res:
            # a revise settles nothing, so the user's opinion sits on the request, not on a result
            res = {"note": node["revision_requested"].get("note", "")}
        head, body, then = _invariant_text(node, res)
    elif kind == "verify":
        head = f"{PREFIX} The user checked your plan's verify item {node['id']}: {res.get('verdict')}."
        body = _what(node)
        then = {
            "passed": "Nothing to do but keep going. Rewording the item later keeps this result; if what was "
                      "checked changes, ask again with plan_node reopen=<what changed>.",
            "deferred": "It cannot be checked yet (보류). It no longer waits on the user or keeps the session "
                        "open: hand it over -- file it as a beads issue (claunch beads create ... --parent "
                        "<your issue>) that says what to check and how -- and name the issue id in the item's "
                        "detail with plan_node (the result stays).",
        }.get(res.get("verdict"),
              "It failed by hand. Fix what the note says, then reword the item with plan_node so the user "
              "checks it again (a changed item asks again).")
    elif kind == "note":
        # claunch-i0whx: an optional pick on a note. It gates nothing either
        # way, so there is no status to close -- the record of what was done
        # goes into the note's detail (rewording keeps the user's result).
        action = res.get("action")
        head = f"{PREFIX} The user picked up your plan's note {node['id']}: {action}."
        body = _what(node)
        then = {
            "here": "Take it into this round: add its steps to the plan (plan_set, keep the ids) and do them. "
                    "The note itself waits on nobody; write what became of it into its detail with plan_node.",
            "issue": "Hand it over: file it as a beads issue (claunch beads create ... --parent <your issue>) "
                     "and name the issue id in the note's detail with plan_node (the result stays).",
        }.get(action, "")
    else:
        action = res.get("action")
        head = f"{PREFIX} The user disposed of your plan's followup {node['id']}: {action}."
        body = _what(node)
        then = {
            "here": "Do it in this session: add its steps to the plan, and mark the followup done "
                    "(plan_node status=done) when it is.",
            "issue": "Hand it over: file it as a beads issue (claunch beads create ... --parent <your issue>), "
                     "then mark the followup done (plan_node status=done) naming the issue id in its detail.",
            "drop": "Drop it; nothing more to do on it.",
        }.get(action, "")
    lines = [head, *body]
    if res.get("note"):
        lines += ["their note:", _quote(res["note"])]
    if previous and kind != "decision":
        before = previous.get("verdict") or previous.get("action") or previous.get("ruling") or previous
        lines.append(f"(this replaces an earlier result: {before})")
    lines.append(then)
    return "\n".join(lines)


def _invariant_text(node: dict, res: dict) -> tuple:
    """(head, body, then) of the block for the user's ruling on an invariant."""
    ruling = res.get("ruling") or ("revise" if node.get("revision_requested") else "")
    ask = f"your plan's invariant {node['id']}"
    if ruling == "revise":
        return (f"{PREFIX} The user asked you to REVISE {ask}:", _what(node),
                "It is not agreed: it stays unsettled and waits on the user (work that depends on it does not "
                "start). Reword it with plan_node(id, title/detail) as their note asks -- no reopen is needed. "
                "They then agree to it or exclude it. An obvious item they objected to is now a judgment one.")
    if ruling == "exclude":
        return (f"{PREFIX} The user EXCLUDED {ask}:", _what(node),
                "Do not rely on it and do not do work that exists only to keep it. It stays listed as excluded: "
                "send it back unchanged in plan_set (or leave invariants out of the call); putting the same "
                "statement back under another id is refused.")
    return (f"{PREFIX} The user agreed to {ask}:", _what(node),
            "It is agreed: keep it true while you work. Send it back with its words exactly as plan_get "
            "returns them; rewording an agreed invariant is refused unless you reopen it with plan_node "
            "reopen=<what changed>.")


def stance_text(session: str, axis: str, item: dict, previous: dict) -> str:
    """The block for the user's change to one stance axis."""
    was, now = previous.get("level"), item.get("level")
    if was == now:
        head = f"{PREFIX} The user confirmed your plan's stance {axis}: \"{now}\"."
        then = "Nothing changes; the level is now the user's and you cannot write another."
    else:
        head = (f"{PREFIX} The user CHANGED your plan's stance {axis}: \"{was}\" -> \"{now}\" "
                f"({'your level' if previous.get('by') == 'session' else 'their earlier level'}).")
        then = (f"Work at \"{now}\" on this axis from now on, and revisit what you did at \"{was}\" where the "
                f"new level calls for it. Send plan_set the same level (stance.{axis}.level) with your grounds; "
                "you cannot write another one -- raise a disagreement in a thread.")
    lines = [head, f"  grounds you gave: {previous.get('why', '')}"]
    if item.get("note"):
        lines += ["their note:", _quote(item["note"])]
    lines.append(then)
    return "\n".join(lines)


def child_changed_text(child: str, plan: Optional[dict], what: str) -> str:
    """The block a parent gets when its child's plan changed (claunch-pubfq).

    Built when it is typed, from the plan as it stands then: a burst of
    writes collapses into one block (the outbox keeps one per child) that
    reads the latest revision, not the first one."""
    if not plan:
        return (f"{PREFIX} child {child} cleared its plan ({what}). "
                f"Read it: plan_get session={child}")
    summ = plan.get("summary") or {}
    lines = [f"{PREFIX} child {child} changed its plan ({what}): rev {plan.get('revision')} "
             f"\"{plan.get('title') or ''}\"",
             f"  steps {summ.get('done', 0)}/{summ.get('steps', 0)} done, "
             f"decisions waiting on the user {summ.get('waiting_decisions', summ.get('waiting', 0))}"]
    lines.append(f"Read it: plan_get session={child}. This is a notice only -- your own plan is "
                 f"not changed and the child is not told about yours. Discuss it in the child's "
                 f"parent-child thread (thread_open_child child={child}) if it needs your word.")
    return "\n".join(lines)


def child_decided_text(child: str, node: dict) -> str:
    """The block a parent gets when the user decided on its child's plan."""
    res = node.get("result") or {}
    pick = res.get("choice") or res.get("verdict") or res.get("action") or res.get("ruling") or (
        "revise" if node.get("revision_requested") else "")
    lines = [f"{PREFIX} the user decided on child {child}'s plan: {node['kind']} {node['id']} "
             f"\"{node.get('title') or ''}\" -> \"{pick}\""]
    if res.get("note"):
        lines += ["their note:", _quote(res["note"])]
    lines.append(f"Read it: plan_get session={child}. Notice only -- the child acts on it.")
    return "\n".join(lines)


def rediscuss_text(session: str, node: dict, previous: Optional[dict], rediscuss: dict) -> str:
    """The block for the user's 「결정 불가 - 재논의 요망」 (claunch-fiv0g):
    they could not pick among the session's options, so the decision was not
    taken and the session reworks it."""
    lines = [f"{PREFIX} The user could NOT decide on your plan's decision {node['id']}: they chose "
             f"\"{plan_store.REDISCUSS}\" -- discuss it again and make it decidable.", *_what(node)]
    labels = [o["label"] for o in node.get("options") or []]
    if labels:
        lines.append("  options they saw: " + ", ".join(f'"{label}"' for label in labels))
    if previous:
        was = previous.get("choice") or previous.get("verdict") or previous.get("action") or ""
        if was:
            lines.append(f"  (this sets aside an earlier choice: \"{was}\")")
    if rediscuss.get("note"):
        lines += ["their note:", _quote(rediscuss["note"])]
    lines.append(
        "Do not start or continue work on any branch of it, and do not pick one yourself: the decision "
        "stays open and waits on the user. Rework it with plan_set (keep the node ids) or plan_node "
        "options= -- split it into decisions that can be answered one at a time, state each option's "
        "expected effect and risk more plainly, add a `default` when the trade-off is obvious, or drop "
        "an option the session cannot really take. If what is missing is information only the user has, "
        "ask in a thread (thread_open) instead of guessing. The user decides again once you write it.")
    return "\n".join(lines)


def feedback_text(session: str, node: Optional[dict], text: str) -> str:
    on = f"on step {node['id']} ({node['title']})" if node else "on your plan"
    return "\n".join([
        f"{PREFIX} The user commented {on}:",
        _quote(text),
        "Answer by changing the plan where it calls for that (plan_set / plan_node); if it asks a question "
        "back, reply in a thread (thread_open) rather than in the terminal.",
    ])


def aggregator_handle(project: str) -> str:
    return f"plan-{project}"


def aggregator_task(project: str, mesh: Optional[str] = None) -> str:
    """The aggregator's opening task. With no ``mesh`` the session is on no
    mesh, so the task does not tell it to relay by mesh send."""
    relay = (f"그 결정이 닿는 세션들에 메시 '{mesh}'의 send로 전달한다(네 handle은 "
             f"{aggregator_handle(project)}). " if mesh else
             "너는 어느 메시에도 등록되지 않았으므로 메시로 전달하지 않는다: 그 결정이 닿는 세션들의 "
             "이름을 네 계획의 해당 결정 아래에 적어, 사용자가 각 세션의 plan 패널에서 전달하게 한다. ")
    return (f"너는 프로젝트 '{project}'의 plan 집계 세션이다. 이 프로젝트의 세션들이 각자 쓴 계획을 모아 "
            "프로젝트 계획 하나로 정리하는 것이 일이다. 다른 세션의 작업을 직접 하지 않는다. "
            f"plan_overview(project='{project}')로 세션마다 단계·런·계획 진행을 읽고, "
            "plan_get(joint=true)와 plan_get(session=...)으로 연관 세션 묶음과 각 계획을 읽는다. "
            "결과는 plan_set으로 네 계획에 쓴다: 단계는 연관 세션 묶음마다 한 줄(진행, 막힘, 내 결정 대기 수), "
            "결정은 여러 세션에 걸친 선택(착지 순서, 겹치는 작업 정리, 우선순위)마다 선택지별 기대효과·리스크와 "
            "함께 둔다. 계획에 쓰는 글은 한국어로 쓰고, 명령·경로·식별자는 원문 그대로 둔다. 개별 세션의 결정은 사용자가 그 세션의 plan 패널에서 하므로 옮겨 적지 않는다. "
            "사용자가 고른 분기는 [claunch plan] 블록으로 오고, " + relay +
            "10분마다(wait/timer) 다시 읽어 계획을 갱신한다.")


class Aggregators:
    """``{project: {session, profile, started_at}}`` in one JSON file."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {k: v for k, v in data.items() if isinstance(v, dict) and v.get("session")} \
            if isinstance(data, dict) else {}

    def bind(self, project: str, session: str, profile: str) -> dict:
        data = self.load()
        data[project] = {"session": session, "profile": profile, "started_at": int(time.time())}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with atomic.scratch(self.path) as tmp:
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            atomic.replace(tmp, self.path)
        return data[project]


def _v2_rows(app, pairs: list) -> dict:
    """The v2 rail rows of ``pairs`` ((session, cwd)), the same read and
    cache the session rail uses (cflow2_web.rail_entries)."""
    from . import cflow2_web
    return cflow2_web.rail_entries(pairs, registry=app.get("gates"))


def install(app, store: Optional[plan_store.PlanStore] = None, runs_of=None, create=None,
            aggregators: Optional[Aggregators] = None):
    """``create(request, spec) -> (status, payload)`` makes a session the way
    the new-session route does (api._create_session); without it the
    aggregator start answers 503."""
    manager = app["manager"]
    plans = store or plan_store.PlanStore(paths.plan_db())
    app["plans"] = plans
    bound = aggregators or Aggregators(paths.plan_aggregators())
    app["plan_aggregators"] = bound
    outbox = Outbox(manager)
    app["plan_outbox"] = outbox

    def context_of(name: str) -> dict:
        try:
            sdef = manager.get(name).sdef
        except Exception:  # noqa: BLE001 -- no such session
            return {}
        out = {}
        for key in ("project", "cwd", "parent"):
            value = getattr(sdef, key, None)
            if value:
                out[key] = str(value)
        return out

    def parent_of(name: str) -> Optional[str]:
        """The live spawn parent ("" for none); None for a session this
        daemon does not hold, so joint.py falls back to the plan's context."""
        try:
            sdef = manager.get(name).sdef
        except Exception:  # noqa: BLE001
            return None
        return str(getattr(sdef, "parent", None) or "")

    def known(name: str) -> bool:
        try:
            manager.get(name)
            return True
        except Exception:  # noqa: BLE001
            return False

    def live(name: str):
        try:
            s = manager.get(name)
        except Exception:  # noqa: BLE001
            return None
        return None if s.exited else s

    def notify_parent(session: str, kind: str, make) -> None:
        """Tell ``session``'s live spawn parent about its plan (claunch-pubfq).

        Only the parent is told, never the other way round. ``kind``
        ``child-plan`` (a change the child wrote) keeps one waiting block per
        child, so a burst of writes types once; it is not sent while the
        child's run stands on the parent's plan accept, whose own question
        already carries the plan. ``child-decide`` (the user's pick) keeps its
        own slot and is always sent. Best effort: a failure here never fails
        the plan write."""
        try:
            parent = parent_of(session)
            if not parent or live(parent) is None:
                return
            if kind == "child-plan":
                from . import cflow2_pause
                if cflow2_pause.session_at_parent_accept(manager, session):
                    return
            outbox.send(f"{parent}:{kind}:{session}", parent, kind, make)
        except Exception:  # noqa: BLE001 -- a notice, not part of the write
            log.debug("plan: parent notice for %s failed", session, exc_info=True)

    def notify_change(session: str, actor: str, what: str) -> None:
        if actor != session:
            return
        notify_parent(session, "child-plan",
                      lambda: child_changed_text(session, with_delivery(plans.get(session)), what))

    def wake_clock(session: str, why: str) -> None:
        """A plan write that can settle a plan wait: have the clock measure
        that run's plan wait now instead of at its next poll
        (claunch-1uvx5.11 -- a decision is exactly what the gate waits for,
        and its poll interval is 30 seconds).

        Only records the slot and sets the clock's event; the pass runs on
        the clock's own thread, so the save stays as fast as it was. Best
        effort: a failure here never fails the write."""
        try:
            clock = app.get("cflow2_clock")
            if clock is None:
                return
            clock.request_pass(session)
        except Exception:  # noqa: BLE001 -- a wake, not part of the write
            log.debug("plan: clock wake for %s (%s) failed", session, why, exc_info=True)

    def mesh_of(project: str, asked: str) -> tuple:
        """``(mesh, why)``: the mesh an aggregator of ``project`` joins --
        ``asked`` when it exists, else the one team mesh the project's
        running sessions are on -- and, when there is none, why."""
        mm = app.get("mesh")
        if mm is None:
            return None, "this daemon has no meshes"
        if asked:
            try:
                mm.get(asked)
            except Exception as exc:  # noqa: BLE001 -- MeshError, or an ambiguous name
                return None, str(exc)
            return asked, ""
        found = set()
        for s in manager.list():
            if s.exited or getattr(s.sdef, "project", None) != project:
                continue
            found.update(row["mesh"] for row in mm.meshes_for_session(s.sdef.name)
                         if not row.get("parent_channel"))
        if len(found) == 1:
            return found.pop(), ""
        return None, (f"the sessions of {project!r} are on several meshes ({', '.join(sorted(found))}); "
                      "name one" if found else f"no running session of {project!r} is on a mesh")

    async def free_handle(project: str, mesh: str, prior: Optional[str]) -> tuple:
        """``(mesh, why)`` once ``plan-<project>`` is free on ``mesh``: a
        membership outlives its session, so the handle the project's last
        aggregator (``prior``, now ended) held is released here; one any
        other session holds is not touched and the start goes without a
        mesh."""
        handle = aggregator_handle(project)
        mm = app["mesh"]
        member = mm.get(mesh).members.get(handle)
        if member is None:
            return mesh, ""
        holder = getattr(member, "session", None)
        if holder != prior or live(holder) is not None:
            return None, f"handle {handle!r} on mesh {mesh!r} is held by session {holder!r}"
        try:
            await mm.leave(mesh, handle)
        except Exception as exc:  # noqa: BLE001 -- MeshError: the start goes on without a mesh
            return None, f"handle {handle!r} on mesh {mesh!r} could not be released: {exc}"
        return mesh, ""

    def aggregator_rows() -> list:
        return [{"project": project, **rec, "running": live(rec["session"]) is not None}
                for project, rec in sorted(bound.load().items())]

    async def body_of(request) -> dict:
        try:
            body = await request.json()
        except (ValueError, UnicodeError):
            body = None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text='{"error": "body must be a JSON object"}',
                                     content_type="application/json")
        return body

    def actor_of(request, body: dict) -> str:
        """Who writes this plan (claunch-ra1vt.1): the header's declaration,
        else the body's ``by`` (the writer), else the person. ``session``
        names whose plan it is and is never actor material here -- a caller
        that leaves ``by`` out must not be recorded as the plan's owner."""
        return actors.name_of(actors.for_request(request, body, field="by"))

    def session_of(body: dict) -> str:
        s = body.get("session")
        if not isinstance(s, str) or not s:
            raise web.HTTPBadRequest(text='{"error": "session (whose plan) is required"}',
                                     content_type="application/json")
        return s

    async def call(fn, *args, **kw):
        try:
            return await asyncio.to_thread(fn, *args, **kw), None
        except plan_store.PlanError as exc:
            doc = {"error": str(exc)}
            if exc.current is not None:
                doc["current"] = exc.current
            return None, web.json_response(doc, status=exc.status)

    def with_delivery(plan: Optional[dict]) -> Optional[dict]:
        if plan is None:
            return None
        for axis, item in (plan.get("stance") or {}).items():
            view = outbox.view(f"{plan['session']}:stance:{axis}")
            if view:
                item["delivery"] = view
        for node in [*plan_store.walk(plan.get("steps") or []), *(plan.get("closure") or []),
                     *(plan.get("invariants") or [])]:
            if node.get("kind") == "invariant":
                # the pane's word for it, so it is not worked out twice (claunch-sq0g4.1)
                node["state"] = plan_store.invariant_state(node)
            if node.get("kind") == "decision":
                # the store's own choice, so the pane (and plan_get) reads the
                # label from one place instead of retyping it (claunch-fiv0g)
                node["rediscuss"] = dict(plan_store.REDISCUSS_CHOICE)
            view = outbox.view(f"{plan['session']}:{node['id']}")
            if view:
                node["delivery"] = view
        return plan

    async def h_get(request):
        session = request.query.get("session") or ""
        if not session:
            return web.json_response({"error": "session is required"}, status=400)
        key = request.query.get("round") or ""
        if key:
            res, err = await call(plans.get_round, session, key)
            return err or web.json_response({"session": session, "round": key, "plan": res})
        res, err = await call(plans.get, session)
        return err or web.json_response({"session": session, "plan": with_delivery(res)})

    async def h_rounds(request):
        session = request.query.get("session") or ""
        if not session:
            return web.json_response({"error": "session is required"}, status=400)
        res, err = await call(plans.rounds, session)
        return err or web.json_response(res)

    async def h_rail(_request):
        res, err = await call(plans.rail)
        if err:
            return err
        # 413 KB on the live daemon (claunch-d5yp4.1): encoded off the loop and
        # gzip-compressed when the client accepts it, as every other JSON answer
        # on the dashboard's five-second poll already is. ``web.json_response``
        # neither moved the encode nor turned compression on, so the answer
        # crossed the relay uplink as raw bytes every tick.
        #
        # ``dumps=json.dumps`` keeps this route's wire bytes exactly as
        # ``web.json_response`` wrote them (escaped non-ASCII), the rule
        # ``json_response_offloop`` documents for the routes it took over
        # (claunch-ay0vd): compression is the only change here.
        from .api import json_response_offloop
        return await json_response_offloop({"sessions": res}, dumps=json.dumps)

    def step_tree(nodes: list) -> list:
        """A plan's steps as the plan page draws them (claunch-7jzp8.5):
        what each node says and how far it got, without revs or history.
        ``auto`` marks a decision the session answered with its default;
        ``under`` keeps a child's option branch (claunch-vmcg7)."""
        out = []
        for n in nodes:
            item = {k: n[k] for k in ("id", "kind", "title", "detail", "status", "options", "under") if n.get(k)}
            res = n.get("result") or {}
            if res.get("choice"):
                item["choice"] = res["choice"]
                if res.get("by") == "agent":
                    item["auto"] = True
            if n["kind"] == "decision":
                item["rediscuss"] = dict(plan_store.REDISCUSS_CHOICE)
                if n.get("rediscussed"):
                    item["rediscussed"] = n["rediscussed"]
            item["children"] = step_tree(n.get("children") or [])
            out.append(item)
        return out

    async def with_steps(groups: list) -> list:
        """Every planned member's step tree, read in one thread hop: one hop
        per member made the plan page's tree wait 2-4 s for ~850 plans
        (claunch-az31y.2.1)."""
        names = [m["session"] for g in groups for m in g["members"] if m.get("has_plan")]

        def read_all() -> dict:
            out = {}
            for name in names:
                try:
                    out[name] = plans.get(name)
                except plan_store.PlanError:
                    out[name] = None
            return out

        read = await asyncio.to_thread(read_all) if names else {}
        for g in groups:
            for m in g["members"]:
                if m.get("has_plan"):
                    m["tree"] = step_tree((read.get(m["session"]) or {}).get("steps") or [])
        return groups

    def live_sessions() -> set:
        """The sessions the plan overview lists by default: neither archived
        nor exited (h_overview without ``all``)."""
        from . import session as session_mod
        return {s.sdef.name for s in manager.list()
                if not s.exited
                and session_mod.session_category(s) != session_mod.CATEGORY_ARCHIVED}

    async def h_joint(request):
        """``steps=1`` adds each planned member's step tree as ``tree``, for
        the plan page's tree view (``steps`` there is the rail's count).
        ``live=1`` keeps only the trees holding a session the overview lists
        by default -- the ones the page draws (claunch-az31y.2.1)."""
        session = request.query.get("session") or ""
        steps = request.query.get("steps") in ("1", "true", "yes")
        live = request.query.get("live") in ("1", "true", "yes")
        rail, err = await call(plans.rail)
        if err:
            return err
        if not session:
            groups = plan_joint.groups(rail, parent_of)
            if live:
                shown = live_sessions()
                groups = [g for g in groups if any(m["session"] in shown for m in g["members"])]
            return web.json_response({"groups": await with_steps(groups) if steps else groups})
        group = plan_joint.group_of(rail, parent_of, session)
        if group and steps:
            await with_steps([group])
        return web.json_response({"session": session, "group": group})

    async def h_overview(request):
        """Running sessions by default; ``all=1`` adds every unarchived
        ended one (held, paused, failed, killed)."""
        from . import session as session_mod
        from ..cflow import state as cflow_state
        everyone = request.query.get("all") in ("1", "true", "yes")
        only = request.query.get("project") or ""
        aggs = aggregator_rows()
        agg_of = {a["session"]: a["project"] for a in aggs}
        rows, pairs = [], []
        for s in manager.list():
            category = session_mod.session_category(s)
            if category == session_mod.CATEGORY_ARCHIVED or (s.exited and not everyone):
                continue
            sdef = s.sdef
            project = getattr(sdef, "project", None) or None
            if only and project != only:
                continue
            rows.append({"session": sdef.name, "category": category,
                         "status": "exited" if s.exited else s.status(),
                         "project": project,
                         "parent": getattr(sdef, "parent", None) or None,
                         "aggregator": agg_of.get(sdef.name)})
            if getattr(sdef, "cwd", None):
                pairs.append((sdef.name, cflow_state.resolve_cwd(sdef.cwd)))
        rail, err = await call(plans.rail)
        if err:
            return err
        try:
            runs = await asyncio.to_thread(runs_of or (lambda p: _v2_rows(app, p)), pairs)
        except Exception:  # noqa: BLE001 -- the plans still answer
            log.exception("plan overview: reading the v2 rail failed")
            runs = {}
        out = plan_overview.overview(rows, rail, runs)
        out["aggregators"] = [a for a in aggs if not only or a["project"] == only]
        return web.json_response(out)

    async def h_aggregators(_request):
        return web.json_response({"aggregators": aggregator_rows()})

    async def h_aggregator_start(request):
        from .. import projects
        from . import actors
        if (actors.from_request(request) or {}).get("kind") == actors.AGENT:
            return web.json_response({"error": "only the user starts an aggregation session"}, status=403)
        if create is None:
            return web.json_response({"error": "this daemon cannot create sessions here"}, status=503)
        project = request.match_info["project"]
        try:
            project = projects.require(project).name
        except projects.ProjectError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        rec = bound.load().get(project)
        if rec and live(rec["session"]) is not None:
            return web.json_response({"error": f"project {project!r} is already aggregated by {rec['session']}",
                                      "session": rec["session"]}, status=409)
        body = await body_of(request)
        profile = str(body.get("profile") or "").strip()
        if not profile:
            return web.json_response({"error": "profile is required"}, status=400)
        mesh, why = mesh_of(project, str(body.get("mesh") or "").strip())
        if why and body.get("mesh"):
            return web.json_response({"error": why}, status=400)
        if mesh:
            mesh, why = await free_handle(project, mesh, (rec or {}).get("session"))
        spec = {"profile": profile, "project": project, "beads": False,
                "context": json.dumps({"plan_aggregator": project}),
                "name": str(body.get("name") or "").strip(), "task": aggregator_task(project, mesh)}
        if mesh:
            spec["mesh"], spec["handle"] = mesh, aggregator_handle(project)
        for key in ("model", "effort"):
            value = str(body.get(key) or "").strip()
            if value:
                spec[key] = value
        status, payload = await create(request, spec)
        if status >= 300:
            return web.json_response(payload, status=status)
        await asyncio.to_thread(bound.bind, project, payload["name"], profile)
        try:
            manager.set_keep_alive(payload["name"], True)
            payload["keep_alive"] = True
        except Exception:  # noqa: BLE001 -- the session is up; it only may close after a run
            log.exception("plan aggregator keep-alive of %r failed", payload["name"])
        payload["project"] = project
        payload["mesh"] = mesh
        if why:
            payload["mesh_note"] = why
        return web.json_response(payload, status=201)

    async def h_set(request):
        body = await body_of(request)
        session = session_of(body)
        actor = actor_of(request, body)
        if actor != plan_store.USER and not known(actor):
            return web.json_response({"error": f"no session {actor!r} on this daemon"}, status=404)
        res, err = await call(plans.set, actor, session, body.get("revision"), title=body.get("title"),
                              goal=body.get("goal"), issue=body.get("issue"), steps=body.get("steps"),
                              closure=body.get("closure"), context=context_of(session),
                              invariants=body.get("invariants"), stance=body.get("stance"))
        if err:
            return err
        notify_change(session, actor, "plan_set")
        return web.json_response({"plan": res})

    async def h_patch(request):
        body = await body_of(request)
        fields = {k: body.get(k) for k in ("title", "detail", "status", "options", "class")}
        actor, session = actor_of(request, body), session_of(body)
        res, err = await call(plans.patch, actor, session, request.match_info["id"],
                              reopen=body.get("reopen"), **fields)
        if err:
            return err
        node = res.get("node") or {}
        if node.get("kind") == "decision" and node.get("result"):
            # 세션이 자기 결정을 default로 답한 경우(claunch-vmcg7)가 여기로
            # 온다 -- 그 답도 plan-waiting 게이트를 닫으므로 같은 깨우기를 한다.
            wake_clock(session, f"patch {node.get('id')}")
        notify_change(session, actor, f"node {request.match_info['id']}")
        return web.json_response(res)

    async def h_clear(request):
        body = await body_of(request)
        res, err = await call(plans.clear, actor_of(request, body), session_of(body), body.get("revision"))
        return err or web.json_response(res)

    async def h_round(request):
        body = await body_of(request)
        session = session_of(body)
        res, err = await call(plans.new_round, actor_of(request, body), session, run=body.get("run"),
                              round=body.get("round"), title=body.get("title"), goal=body.get("goal"),
                              issue=body.get("issue"), context=context_of(session),
                              leftover=body.get("leftover"))
        if err:
            return err
        notify_change(session, actor_of(request, body), f"new round {body.get('round')}")
        return web.json_response(res)

    async def h_decide(request):
        body = await body_of(request)
        session = session_of(body)
        res, err = await call(plans.decide, actor_of(request, body), session, request.match_info["id"], body.get("rev"),
                              choice=body.get("choice"), verdict=body.get("verdict"), action=body.get("action"),
                              note=body.get("note"), ruling=body.get("ruling"))
        if err:
            return err
        node = res["node"]
        if not res.get("rediscuss"):
            notify_parent(session, "child-decide", lambda: child_decided_text(session, node))
        text = (rediscuss_text(session, node, res["previous"], res["rediscuss"]) if res.get("rediscuss")
                else decided_text(session, node, res["previous"]))
        key = f"{session}:{node['id']}"
        if _paused_in_plan_gate(outbox, session):
            # pause(라운드 막바지 plan 게이트, claunch-umf88.1): 사용자가 이 세션을
            # 재촉하지 않기로 고른 동안에는 블록을 타이핑하지 않는다. 결정은 이미
            # plan에 저장됐고, 이 세션은 pause에서 깨어날 때 plan_get으로 읽는다.
            res["delivery"] = {"state": "deferred", "queued_at": None, "settled_at": None,
                               "forced": False, "kind": "decide"}
            res["delivered"] = False
            return web.json_response(res)
        if not res.get("rediscuss"):
            # 재논의 요망은 결정을 정하지 않는다 -- 깨울 게이트가 없다. 그 밖의
            # 결정(선택·검증 판정·후속 처분)은 plan-waiting 게이트가 기다리던
            # 바로 그 답이므로 clock이 그 런의 plan-wait를 지금 다시 잰다.
            wake_clock(session, f"decide {node['id']}")
        # A person's pick is their own action on the session (claunch-dwde7):
        # it wakes a held one and, being a person's, ends a pinned hold.
        with delivery_wake("plan"):
            outbox.send(key, session, "decide", lambda: text, by="plan")
        res["delivery"] = outbox.view(key)
        res["delivered"] = res["delivery"]["state"] != "failed"
        return web.json_response(res)

    async def h_stance(request):
        body = await body_of(request)
        session, axis = session_of(body), request.match_info["axis"]
        res, err = await call(plans.set_stance, actor_of(request, body), session, axis, body.get("rev"),
                              level=body.get("level"), note=body.get("note"))
        if err:
            return err
        item = res["node"]
        notify_parent(session, "child-decide",
                      lambda: f"{PREFIX} the user set child {session}'s stance {axis} -> \"{item['level']}\"\n"
                              f"Read it: plan_get session={session}. Notice only -- the child acts on it.")
        text = stance_text(session, axis, item, res["previous"])
        key = f"{session}:stance:{axis}"
        if _paused_in_plan_gate(outbox, session):
            res["delivery"] = {"state": "deferred", "queued_at": None, "settled_at": None,
                               "forced": False, "kind": "stance"}
            res["delivered"] = False
            return web.json_response(res)
        with delivery_wake("plan"):
            outbox.send(key, session, "stance", lambda: text, by="plan")
        res["delivery"] = outbox.view(key)
        res["delivered"] = res["delivery"]["state"] != "failed"
        return web.json_response(res)

    async def h_feedback(request):
        body = await body_of(request)
        session = session_of(body)
        res, err = await call(plans.feedback, actor_of(request, body), session, text=body.get("text"),
                              node=body.get("node") or None)
        if err:
            return err
        text = feedback_text(session, res["node"], res["text"])
        key = f"{session}:{(res['node'] or {}).get('id', '_feedback')}"
        if _paused_in_plan_gate(outbox, session):
            # pause 중에는 블록을 타이핑하지 않는다(claunch-umf88.1, decide와 같은 규칙).
            return web.json_response({"delivery": {"state": "deferred", "queued_at": None,
                                                   "settled_at": None, "forced": False,
                                                   "kind": "feedback"},
                                      "delivered": False})
        with delivery_wake("plan"):
            outbox.send(key, session, "feedback", lambda: text, by="plan")
        delivery = outbox.view(key)
        return web.json_response({"delivery": delivery, "delivered": delivery["state"] != "failed"})

    async def h_deliver(request):
        body = await body_of(request)
        key = f"{session_of(body)}:{request.match_info['id']}"
        rec = await outbox.force(key)
        if rec is None:
            return web.json_response({"error": "no notification for that node is waiting",
                                      "delivery": outbox.view(key)}, status=409)
        return web.json_response({"delivery": outbox.view(key)})

    app.router.add_get("/api/plan", h_get)
    app.router.add_get("/api/plan/rail", h_rail)
    app.router.add_get("/api/plan/rounds", h_rounds)
    app.router.add_get("/api/plan/joint", h_joint)
    app.router.add_get("/api/plan/overview", h_overview)
    app.router.add_get("/api/plan/aggregators", h_aggregators)
    app.router.add_post("/api/plan/aggregators/{project}/start", h_aggregator_start)
    app.router.add_post("/api/plan", h_set)
    app.router.add_post("/api/plan/clear", h_clear)
    app.router.add_post("/api/plan/round", h_round)
    app.router.add_post("/api/plan/feedback", h_feedback)
    app.router.add_post("/api/plan/node/{id}", h_patch)
    app.router.add_post("/api/plan/stance/{axis}", h_stance)
    app.router.add_post("/api/plan/node/{id}/decide", h_decide)
    app.router.add_post("/api/plan/node/{id}/deliver", h_deliver)
    return plans
