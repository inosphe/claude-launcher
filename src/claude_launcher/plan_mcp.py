"""MCP tools for session plans (claunch-7jzp8).

Thin clients of the daemon's ``/api/plan`` routes. A session writes its plan
into its dashboard plan pane -- steps of one to a few lines, decisions with
an expected effect and a risk per option, and the closure items (checks a
person makes by hand, followup candidates) that keep it from closing. The
user decides there, and each decision is typed back as a ``[claunch plan]``
block. The daemon keeps the plan and decides who may write it; every call
carries ``$CLAUNCH_SESSION``.

There is no INSTRUCTIONS paragraph: the merged server instructions sit at
the client's budget (tests/test_mcp_instructions_packs.py), so the guidance
is in the tool descriptions below and in the workflows that call for a plan.
"""

from __future__ import annotations

import urllib.parse

from . import daemon_client, mcp_rpc
from claude_launcher import request_context

# claunch-lp7c6: the plan pane is read by the user, who reads Korean. Every
# tool that writes text into it carries this sentence.
LANGUAGE = ("Write every text the user reads (title, goal, detail, an option's label, effect and risk) "
            "in Korean; keep commands, paths, identifiers and quoted errors as written.")

_NODE_COMMON = {
    "id": {"type": "string", "description": "stable id (letters, digits, _ . -); reuse the ids plan_get returns "
                                            "when you rewrite the plan, or the user's decisions are lost"},
    "title": {"type": "string", "description": "one line the user reads first"},
    "detail": {"type": "string", "description": "at most a few lines more; no transcripts"},
}
_OPTION = {"type": "object", "properties": {
    "label": {"type": "string"},
    "effect": {"type": "string", "description": "what the user gets by picking it"},
    "risk": {"type": "string", "description": "what can go wrong; irreversible effects, cost, other sessions hit"},
    "recommended": {"type": "boolean", "description": "your recommendation (at most one)"},
    "default": {"type": "boolean",
                "description": "take this option yourself now (it is also your recommendation): the decision is "
                               "answered by you, waits on nobody, and the pane shows it as 자동 선택됨 -- the user "
                               "may still pick another option, which reaches you as a [claunch plan] change. Use "
                               "it for a plain call you want the user to see with its alternatives; a call with "
                               "no real alternative needs no decision at all"},
    "rejected": {"type": "string",
                 "description": "you weighed this option and ruled it out: why, in a line. The pane shows it "
                                "struck out with the reason; nobody can pick it. Keep the options you set aside "
                                "here instead of dropping them, so the user sees what was ruled out"},
}, "required": ["label", "effect", "risk"]}
_STEP = {"type": "object", "properties": {
    **_NODE_COMMON,
    "kind": {"type": "string", "enum": ["step", "decision"], "description": "default step"},
    "status": {"type": "string", "enum": ["todo", "doing", "done", "skipped", "blocked"],
               "description": "a step's status (default todo)"},
    "options": {"type": "array", "items": _OPTION, "description": "a decision's branches (2-8)"},
    "children": {"type": "array", "items": {"type": "object"},
                 "description": "sub-steps, same shape, up to 5 levels deep. Under a decision, a child that "
                                "depends on one option names it in 'under'; the others belong to the whole "
                                "decision"},
    "under": {"type": "string",
              "description": "only on a child of a decision, and only when it depends on one of its options: "
                             "that option's label. It counts (waits, blocks) only while that option is the "
                             "decision's choice. Do not hang a sub-decision under every option -- only where the "
                             "choice actually opens it"},
}, "required": ["title"]}
_CLOSURE = {"type": "object", "properties": {
    **_NODE_COMMON,
    "kind": {"type": "string", "enum": ["verify", "followup", "note"],
             "description": "verify: a check a person must make by hand (say what and how in detail); "
                            "followup: related work whose fate the user has to decide (scope, priority) -- "
                            "keep here, hand over as an issue, or drop; when where it goes is plain, do it "
                            "(add the steps, or file the issue) and write it done -- an open followup puts 'here / issue / "
                            "drop' buttons in front of the user, so leave one open only when its scope or "
                            "priority is theirs, and never make that same disposition a decision's options; "
                            "note: for the record only (a further recommendation, an aside) -- it never "
                            "waits on the user or keeps the session open, the user reads notes once at the end; "
                            "the user may still pick 'here' or 'issue' on it (an optional [claunch plan] block "
                            "that gates nothing) -- then do that and write what became of it in its detail"},
    "status": {"type": "string", "enum": ["open", "done"],
               "description": "a followup's: done once you acted on the user's 'here' or 'issue', or on "
                              "your own when its disposition was plain (then it waits on nobody)"},
}, "required": ["kind", "title"]}

_INVARIANT = {"type": "object", "properties": {
    **_NODE_COMMON,
    "title": {"type": "string", "description": "the invariant as one statement the work must keep true"},
    "detail": {"type": "string", "description": "its grounds, optional"},
    "class": {"type": "string", "enum": ["obvious", "judgment"],
              "description": "obvious: adopted as you propose it (the user may revise or exclude it); "
                             "judgment (default): waits for the user's ruling before work starts"},
}, "required": ["title"]}
_STANCE_AXIS = {"type": "object", "properties": {
    "level": {"type": "string", "enum": ["conservative", "standard", "aggressive"]},
    "why": {"type": "string", "description": "the grounds for that level, one line"},
}, "required": ["level", "why"]}
_STANCE = {"type": "object", "description": "how bold the work may be; nothing waits on it. risk: risk taking; "
                                            "exploration: how closely the existing design is explored and "
                                            "tested; refactor: how far refactoring reaches. A level the user "
                                            "set stays",
           "properties": {"risk": _STANCE_AXIS, "exploration": _STANCE_AXIS, "refactor": _STANCE_AXIS}}

_FULL = {"full": {"type": "boolean",
                  "description": "answer with the whole plan (every step and closure item) instead of the "
                                 "brief answer: revision, title, summary and, for plan_node, the changed node "
                                 "(default false)"}}

TOOLS = [
    {"name": "plan_set",
     "description": "Write your whole plan into this session's plan pane, where the user aligns with you by "
                    "reading it and deciding branches instead of reading your prose. Steps: one line each (a "
                    "few more in detail), status todo/doing/done/skipped/blocked. A decision is a branch the "
                    "user picks: give each option its expected effect and risk, and mark your recommendation. "
                    "Closure: the verify items a person must test by hand and the followup candidates -- what "
                    "keeps the session open; the pane says when it may close. Only hand the user a choice "
                    "that is theirs; notes carry what is merely worth knowing. Every decision also carries "
                    "one choice the store adds -- '결정 불가 - 재논의 요망': the user could not pick and asks you "
                    "to rework the decision, which stays open until you rewrite it. Do not list that label "
                    "as an option (it is reserved). The user's choices arrive as "
                    "'[claunch plan]' blocks. A decision the user answered keeps its answer only on the words "
                    "it was given for: send it back as a decision with the id, title, detail and options plan_get "
                    "returns, or the write is refused -- leaving it out or changing its id or kind is refused "
                    "too (to ask it again or take it out on purpose, plan_node with reopen first). "
                    "revision: the plan's revision as you last read it (0 for the "
                    "first plan); a refusal carries the current plan -- the user may have just decided. "
                    "The answer is brief -- the plan's revision, title and summary (what waits on the user, "
                    "whether it may close); plan_get or full=true reads the steps back. "
                    "invariants: the statements the work must keep true, each 'obvious' or 'judgment' -- a "
                    "judgment one (or one the user asked to revise) waits for their agree before work starts, an "
                    "excluded one stays out, and what you leave out of the call stays as it is. stance: the "
                    "level of each axis with its grounds. " + LANGUAGE,
     "inputSchema": {"type": "object", "properties": {
         "revision": {"type": "integer"},
         "title": {"type": "string", "description": "the plan's name: the goal in a few words"},
         "goal": {"type": "string", "description": "the goal and scope in one to three lines"},
         "issue": {"type": "string", "description": "the beads issue this plan is for"},
         "steps": {"type": "array", "items": _STEP},
         "closure": {"type": "array", "items": _CLOSURE},
         "invariants": {"type": "array", "items": _INVARIANT, "description": "left out: unchanged; []: none"},
         "stance": _STANCE, **_FULL,
     }, "required": ["revision", "title"]}},
    {"name": "plan_node",
     "description": "Change one node of your plan: a step's status as you work (no revision needed), or its "
                    "title, detail or options (an invariant's: title, detail, class; the user's agree or "
                    "exclude is set aside only with reopen, a revise request is answered by rewording). Changing what the user decides on (title, detail, options) "
                    "asks the user again: your own default on a decision, or a failed or unchecked check, is "
                    "set aside. A decision the user answered is not: a change to its words is refused (here "
                    "and in plan_set) unless you give reopen with the reason the question changed -- then the "
                    "answer is set aside and the user answers the new words. That is also how you answer the "
                    "user's 「결정 불가 - 재논의 요망」 on a decision: rewrite its options (keeping the node "
                    "id) and it waits on the user again (no reopen needed: it holds no answer). "
                    "A settled closure item -- a passed or deferred verify item, a disposed "
                    "followup -- keeps its result when you only reword it; when what was checked actually "
                    "changed (you edited the code it checked, the procedure changed), give reopen with the "
                    "reason and the user is asked again. The answer is the changed node and the plan's "
                    "revision and summary; full=true returns the whole plan. " + LANGUAGE,
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": "string", "description": "the node id"},
         "status": {"type": "string", "enum": ["todo", "doing", "done", "skipped", "blocked", "open"]},
         "title": {"type": "string"}, "detail": {"type": "string"},
         "class": {"type": "string", "enum": ["obvious", "judgment"], "description": "an invariant's class"},
         "options": {"type": "array", "items": _OPTION},
         "reopen": {"type": "string", "description": "ask the user again about a settled verify item or "
                                                     "followup, or an answered decision (the user's answer "
                                                     "or your own default): why (what changed in what was "
                                                     "checked or asked). Give the new title/detail/options "
                                                     "in the same call"}, **_FULL,
     }, "required": ["id"]}},
    {"name": "plan_get",
     "description": "Read a plan: yours (default) or another session's (a leader reading a worker's). It "
                    "carries the revision, every node with its rev and the user's result, and the summary "
                    "(waiting on the user, closable, and the blockers that keep it from closing). A decision "
                    "carries 'rediscuss' -- the store's own 「결정 불가 - 재논의 요망」 choice -- and "
                    "'rediscussed' once the user picked it: the decision is still open and yours to rework. "
                    "joint: the "
                    "related sessions' summaries instead -- spawn parent and children, and the sessions on its "
                    "issue's parent, child or same issue -- as one tree.",
     "inputSchema": {"type": "object", "properties": {
         "session": {"type": "string", "description": "whose plan; default this session"},
         "joint": {"type": "boolean", "description": "the joint tree holding that session"},
         "round": {"type": "string", "description": "a sealed round instead of the current plan: "
                                                    "'<run>/<round>' as plan_rounds lists it"},
     }}},
    {"name": "plan_new_round",
     "description": "Start the plan of a new workflow round: the current plan is sealed (kept, readable with "
                    "plan_rounds) and an empty one opens, so no decision of the old round answers the new one. "
                    "Checks and followups the user still owes are carried over, marked with their round. Same "
                    "(run, round) again changes nothing. Then write the round's plan with plan_set. run and "
                    "round: flow_status's run and round_now.",
     "inputSchema": {"type": "object", "properties": {
         "run": {"type": "string", "description": "the cflow run id"},
         "round": {"type": "integer", "description": "the round number in that run"},
         "issue": {"type": "string", "description": "the round's beads issue"},
         "leftover": {"type": "string", "enum": ["carry", "require_disposed"],
                      "description": "what the user still owes in the old round's closure: carry it over "
                                     "(default), or require_disposed -- refuse while anything is owed"},
     }, "required": ["run", "round"]}},
    {"name": "plan_rounds",
     "description": "List a session's sealed plan rounds (yours by default), oldest first, with each one's "
                    "summary and the round the current plan is in.",
     "inputSchema": {"type": "object", "properties": {
         "session": {"type": "string", "description": "whose rounds; default this session"},
     }}},
    {"name": "plan_overview",
     "description": "Every running session's progress stage on one read: user (a person owes it a choice), "
                    "blocked, closable, working or idle, with its cflow v2 run's current task and what the run "
                    "waits on, and its plan's progress. A project's aggregation session reads its project here "
                    "before it writes the project plan.",
     "inputSchema": {"type": "object", "properties": {
         "project": {"type": "string", "description": "only this project's sessions"},
         "all": {"type": "boolean", "description": "also the ended (unarchived) sessions"},
     }}},
    {"name": "plan_clear",
     "description": "Remove your plan (written by mistake, or the session's work changed altogether). It is "
                    "sealed first, so plan_rounds still lists it. For the next workflow round use "
                    "plan_new_round instead.",
     "inputSchema": {"type": "object", "properties": {"revision": {"type": "integer"}},
                     "required": ["revision"]}},
]

# Keep the reading prerequisite on every entry point, including read-only tools.
PLAN_GUIDANCE = (
    "Before using any plan_* tool, including reading a plan, first read the 'mcp-plan' "
    "prompt pack via rebrief(pack='mcp-plan') (or prompt_pack(id='mcp-plan')). "
    "Read it again after context compaction if its guidance is no longer in context. "
    "Apply its inline explanations of technical terms to all user-facing plan text."
)
for tool in TOOLS:
    tool["description"] = PLAN_GUIDANCE + "\n\n" + tool["description"]

TOOL_NAMES = tuple(str(tool["name"]) for tool in TOOLS)


class PlanMcpError(Exception):
    pass


def _client():
    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        raise PlanMcpError(f"cannot reach the claunch daemon: {daemon_client.unreachable_reason(why)}")
    return client


def _session() -> str:
    session = request_context.getenv("CLAUNCH_SESSION")
    if not session:
        raise PlanMcpError("no $CLAUNCH_SESSION -- session plans only work inside a managed claunch session")
    return session


#: The plan fields a write answers with by default (claunch-2ybw3.5): the
#: write's caller sent the steps itself, and the whole plan echoed back on
#: every status change was most of a 12K-character answer.
PLAN_BRIEF = ("session", "revision", "title", "issue", "run", "round", "summary", "updated_at")


def _brief_plan(plan):
    if not isinstance(plan, dict):
        return plan
    return {k: plan[k] for k in PLAN_BRIEF if k in plan}


def _brief_write(res):
    if not isinstance(res, dict):
        return res
    out = dict(res)
    if "plan" in res:
        out["plan"] = _brief_plan(res["plan"])
    return out


def call_tool(name: str, args: dict) -> dict:
    me = _session()
    c = _client()
    if name == "plan_get":
        who = str(args.get("session") or me)
        if args.get("round") and not args.get("joint"):
            return c.get("/api/plan?" + urllib.parse.urlencode({"session": who, "round": str(args["round"])}))
        route = "/api/plan/joint?" if args.get("joint") else "/api/plan?"
        return c.get(route + urllib.parse.urlencode({"session": who}))
    if name == "plan_rounds":
        who = str(args.get("session") or me)
        return c.get("/api/plan/rounds?" + urllib.parse.urlencode({"session": who}))
    if name == "plan_new_round":
        body = {k: args[k] for k in ("run", "round", "issue", "leftover") if k in args}
        return c.post("/api/plan/round", {**body, "session": me, "by": me})
    if name == "plan_overview":
        query = {k: v for k, v in (("project", args.get("project")), ("all", "1" if args.get("all") else None))
                 if v}
        return c.get("/api/plan/overview" + ("?" + urllib.parse.urlencode(query) if query else ""))
    if name == "plan_set":
        body = {k: args[k] for k in ("revision", "title", "goal", "issue", "steps", "closure", "invariants",
                                     "stance") if k in args}
        res = c.post("/api/plan", {**body, "session": me, "by": me})
        return res if args.get("full") else _brief_write(res)
    if name == "plan_node":
        nid = str(args.get("id") or "")
        if not nid:
            raise PlanMcpError("id is required")
        body = {k: args[k] for k in ("title", "detail", "status", "options", "reopen", "class") if k in args}
        res = c.post(f"/api/plan/node/{urllib.parse.quote(nid, safe='')}", {**body, "session": me, "by": me})
        return res if args.get("full") else _brief_write(res)
    if name == "plan_clear":
        return c.post("/api/plan/clear", {"revision": args.get("revision"), "session": me, "by": me})
    raise PlanMcpError(f"unknown tool {name!r}")


SERVER = mcp_rpc.Server(
    name="claunch-plan",
    tools=tuple(TOOLS),
    dispatch=call_tool,
    errors=(PlanMcpError, daemon_client.DaemonClientError),
)
