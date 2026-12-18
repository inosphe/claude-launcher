"""The cflow v2 agent tools (``flow_*``, ``docs/cflow-v2.md`` section 5).

Served by the merged ``claunch mcp`` server next to the v1 cflow tools, whose
names they never share. The run is the one in this process's working
directory under the session's scope (``$CLAUNCH_SESSION``, else ``default``).

Authority: the caller is the session in ``$CLAUNCH_SESSION`` (never an
argument). A run records its driver at start; every tool works only a run the
caller drives. ``side`` names one of the session's side runs (slot
``<session>+<side>``, doc 2.9) -- the caller drives those too, and
``flow_start`` with ``side`` starts one beside the main run that declares it.
``scope``/``cwd`` name another run only for the cases the
runtime allows (:func:`.runtime.may_drive`): a nested delegation run the
caller is the delegate of, and -- through ``flow_delegate`` -- a ``session``
delegation the caller was spawned for. ``flow_start`` starts only in the
caller's own slot. Aborting a run is a person's act (``claunch cflow2 abort``)
and has no tool.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

from .. import mcp_rpc
from . import ir, reply_delta, reply_next, reply_schema, runtime, store
from claude_launcher import request_context

AUTHORITY = (
    "cflow v2 (flow_*) tools are the intended agent interface for a v2 workflow "
    "run in this directory: call them within the task without "
    "confirmation. The engine enforces the workflow's guards and "
    "who may choose; a choice whose chooser is 'user' is refused to the driver "
    "and taken by a person with 'claunch cflow2 select' -- or, with a parent "
    "session, by that parent via flow_select on the child's scope (flow_gates "
    "lists what your children wait on). A task's ask is "
    "answered by its routed responders (flow_answer) or a person ('claunch "
    "cflow2 approve'); flow_approve only for an ask that fell to "
    "'otherwise: self'. A halted run refuses all moves until a person resumes "
    "it. Aborting is the user's ('claunch cflow2 abort'); no tool exists."
)

_SCOPE = {
    "type": "string",
    "description": "run slot. Omit: this session's run. Name another slot only for a "
    "nested delegation run you were briefed to drive (scope '<parent>~<delegation>')",
}
_SIDE = {
    "type": "string",
    "description": "a side run of this session (the main run's 'sides:' names them, e.g. "
    "'stack'): the tool works that run (slot '<session>+<side>') instead of the main run. "
    "Omit for the main run",
}
_CWD = {
    "type": "string",
    "description": "directory of the run. Omit: this session's directory. Only with a "
    "nested run's scope, when its brief names another directory",
}

TOOLS = [
    {
        "name": "flow_landing_ack",
        "description": "Read the landing owner's structured receipts, or atomically acknowledge/reorder them. "
        "Omit updates to list. Each update needs request_id, expected_revision, expected_tip, phase "
        "(queued/preflight/preview/merging/deferred), order_key (nonnegative int), message (1..240 chars). "
        "Optional review_by and expected_start {earliest,latest} take epoch seconds or timezone-qualified ISO timestamps. "
        "review_by defaults to ten minutes. expected_start is the estimated processing START, only for queued. "
        "Pass owner_run from the list when updating. Does not change queue status, merge permission or git's landed verdict.",
        "inputSchema": {"type": "object", "properties": {
            "cwd": _CWD, "scope": _SCOPE, "side": _SIDE,
            "owner_run": {"type": "string"},
            "updates": {"type": "array", "items": {"type": "object"}},
        }},
    },
    {
        "name": "flow_start",
        "description": (
            "Start a cflow v2 run here. 'workflow' is a v2 definition name (found "
            "in .claunch/workflows/v2/, the global workflows/v2/, or the package) "
            "or the path of a generated procedure under .cflow2/generated/ (any "
            "other path is refused). The definition is compiled and its IR is "
            "snapshotted, so later edits do not change this run. Returns the "
            "same payload as flow_status: the active tasks with rendered prompts, "
            "choices, waits and delegations. Refused while a run is still live "
            "here (continue it with flow_status). A finished run is archived. The "
            "run belongs to this session (its driver). With 'side' it starts that "
            "side run of this session instead (the live main run must declare it "
            "under 'sides:'; 'workflow' may be omitted and must match if given); "
            "the side runs until it finishes or the session ends."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workflow": {"type": "string", "description": "v2 definition name or .yaml path"},
                "side": {"type": "string", "description": "start this session's side run of "
                         "that name (declared by the main run's 'sides:')"},
                "params": {"type": "object", "description": "values for the definition's params"},
                "inputs": {"type": "object", "description": "values for the definition's "
                           "typed start inputs (its 'inputs' schema)"},
                "mesh": {"type": "string", "description": "the mesh the run's asks are "
                         "routed in. Omit: the one team mesh this session is in now, kept "
                         "for the run ('claunch cflow2 mesh <name>' changes it later)"},
                "force": {
                    "type": "boolean",
                    "description": "abort and archive a live run of yours first -- only "
                    "with the user's explicit go-ahead; refused while that run waits on a "
                    "person (a user choice, an ask, a halt, a loop or visit limit)",
                },
            },
        },
    },
    {
        "name": "flow_status",
        "description": (
            "Where the v2 run stands. 'tasks' are the active tasks: do each one "
            "('prompt' is rendered with run data, 'done_when' says when it is "
            "done, 'returns' is the result schema you report against, 'rules' "
            "apply). 'choices' are open decisions with the options their guards "
            "allow now. 'waits' are external conditions the engine polls (this "
            "call checks them). 'delegations' with status 'pending' carry a "
            "'brief' to run in a fresh sub-agent. 'loop_limits' mean a loop hit "
            "its max: a person extends it ('claunch cflow2 extend'), and one "
            "whose entry carries 'self_answer' you may open yourself with "
            "flow_extend once that check passes. 'person_picks' are choices a "
            "person took for you, newest last: each 'reason' is their note, an "
            "instruction to follow. Several tasks can be active at "
            "once under concurrent/foreach/group: each has its own 'instance' id. "
            "'result' holds completed nodes' {outcome, value} in brief: one entry per "
            "distinct record ('same' lists the other keys holding it), a value field "
            "over 80 characters elided as '<elided: N chars>'; 'results' or 'full' "
            "reads them whole. A rule's text is in 'rules' beside its own 'text_id', "
            "not in the prompt; a rule text this reply or an earlier one already "
            "carried has 'text_omitted' instead (flow_rule reads it). Every flow_* call "
            "that returns this payload returns it in brief. When the daemon's "
            "flow_reply_reduce is on, a reply that carries 'reply' is a delta: it "
            "leaves out what your previous flow_* reply already carried and names "
            "it (reply.unchanged, a task or choice with 'unchanged': true, a "
            "collection's unchanged_items); full=true returns everything. A list "
            "in reply.unchanged longer than 8 names is {count: N} with 'removed' "
            "naming what the previous reply had and this one has not: every other "
            "name of the previous reply is unchanged. reply.unchanged.calls / "
            ".delegations list finished ones left out as before; a result record "
            "with 'same_added' alone is the previous one whose 'same' grew. A "
            "reply without 'reply' (or with reply.mode 'full') is whole. Every "
            "task and choice carrying a prompt carries its 'text_id'. A whole "
            "reply after this MCP process restarted (reply.why 'first') or the "
            "periodic one ('full_every') leaves out the prompt of a text this "
            "session was sent in full before: the task carries "
            "'prompt_omitted': true and reply.prompt_omitted lists the ids -- use "
            "the text from your conversation. When it is not there (a compaction "
            "this process did not see), recall=[<text_id>] answers each id's "
            "current full text (title, prompt, done_when), or 'stale_id' with the "
            "ids open now; a recall does not move the run. With the daemon's "
            "flow_reply_schema v3 on, every reply carries schema ('cflow2.mcp.v3'), "
            "run, scope, status and a schema-validated next, defaults to a summary "
            "(current task/choice with the current task's prompt, returns and "
            "done_when, open ids, waits/asks, terminal state), and takes "
            "sections=[...] or full=true to read the current run state whole plus "
            "as_of and changed_since_reference ('true'/'false'/'unknown' against "
            "observed_at/state_revision or this session's last reply). With "
            "sections=[...] only the requested sections are returned beside the "
            "common metadata and open -- 'tasks' is not included automatically, so "
            "add \"tasks\" (e.g. sections=[\"tasks\",\"inputs\"]) when you need the "
            "current task guidance; full=true returns every section."
        ),
        "inputSchema": {"type": "object",
                        "properties": {
                            "results": {"type": "array", "items": {"type": "string"},
                                        "description": "result keys (node label or id) "
                                        "to return whole"},
                            "full": {"type": "boolean", "description": "return the "
                                     "whole payload: every result value, rule text "
                                     "and data.inputs"},
                            "recall": {"type": "array", "items": {"type": "string"},
                                       "description": "text ids whose current full "
                                       "text to return instead of the run's status"},
                            "scope": _SCOPE, "cwd": _CWD, "side": _SIDE}},
    },
    {
        "name": "flow_report",
        "description": (
            "Report an active task's result and advance the run. 'node' is the "
            "task's instance id (or its name when only one instance is active). "
            "'outcome' must be one the task's 'returns' declares (default 'ok'); "
            "'fail' is always accepted. 'value' must carry that outcome's fields "
            "with the declared types (fields marked '?' are optional). The engine "
            "routes the outcome: a non-ok outcome stops the enclosing sequence "
            "and goes to the try/catch that names it. 'text' is your prose "
            "summary for the journal. Returns the new flow_status payload. "
            "Results you already hold for the nodes that come next go in the same "
            "call: 'select' picks the choice this report opens, 'steps' adds more "
            "reports/picks in order. Each is checked and journaled as its own call; "
            "the batch stops at the first refused step and after any step that "
            "opens a verify, ask, wait or a person's choice, and before a later "
            "report of a task on its first visit (its brief comes in the reply). "
            "'batch' in the reply "
            "says how many applied and where it stopped. With flow_reply_schema v3 "
            "on the default reply is a receipt (recorded result and open ids) plus "
            "next; sections=[...], results=[...] or full=true reads the current run "
            "state back. With sections=[...] only the requested sections are "
            "returned beside the common metadata and open -- 'tasks' is not "
            "included automatically, so add \"tasks\" (e.g. "
            "sections=[\"tasks\",\"inputs\"]) when you need the current task guidance; "
            "full=true returns every section."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "task instance id or task name"},
                "outcome": {"type": "string", "description": "declared outcome (default ok)"},
                "value": {"type": "object", "description": "the outcome's fields"},
                "text": {"type": "string", "description": "markdown summary of what happened"},
                "select": {"type": "object", "description": "{node, option, reason, value?}: "
                           "pick in the choice this report opens (as flow_select)"},
                "steps": {"type": "array", "items": {"type": "object"},
                          "description": "more steps after this report, in order: "
                          "{node, outcome?, value?, text?, select?} reports a task, "
                          "{node, option, reason, value?} picks a choice; 'node' is "
                          "the label or node id (later instance ids are not known yet)"},
                "scope": _SCOPE, "cwd": _CWD, "side": _SIDE,
            },
        },
    },
    {
        "name": "flow_select",
        "description": (
            "Pick an option of an open choice (flow_status 'choices'). Only "
            "options listed as available can be picked; their guards are "
            "re-checked. A choice with require_reason needs 'reason' (give the "
            "evidence). A choice whose chooser is 'user' is refused to the "
            "driver: show the user the options and your recommendation instead. "
            "The one exception is a child of yours -- name its run with 'scope' "
            "(and 'cwd' when it lives elsewhere) and the choice its driver may "
            "not take is yours to take, as flow_gates lists. Your answer is "
            "journaled as the parent's; the user may still answer it too. An "
            "option that lists 'fields' needs 'value': an object with those "
            "fields (a list type names the strings it may be; '?' is optional). "
            "With flow_reply_schema v3 on the default reply is a receipt plus next; "
            "sections=[...], results=[...] or full=true reads the current run state. "
            "With sections=[...] only the requested sections are returned beside "
            "the common metadata and open -- 'tasks' is not included automatically, "
            "so add \"tasks\" (e.g. sections=[\"tasks\",\"inputs\"]) when you need "
            "the current task guidance; full=true returns every section."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "choice instance id or label"},
                "option": {"type": "string"},
                "reason": {"type": "string", "description": "why; journaled. Always say why as an agent -- what you read and what you saw in it, not the option's name again. Steps downstream read your reason ('end-new-task' takes its new task from it), so when you answer for a child include the work issue id and the evidence. Only a person may leave it out"},
                "value": {"type": "object", "description": "the option's fields, when the option lists 'fields' (flow_status choices[].options[].fields); refused for an option without fields"},
                "scope": _SCOPE, "cwd": _CWD, "side": _SIDE,
            },
            "required": ["option"],
        },
    },
    {
        "name": "flow_gates",
        "description": (
            "What your child sessions' runs wait on a person for: each live or "
            "held child's open 'chooser: user' choices (prompt, options, which "
            "are available now), a pending move/report request, and a loop or "
            "visit limit. This is the list the delegation exists for -- a child's "
            "end 'new-task'/hold decision and its 'move to round' request are "
            "yours to answer here instead of waiting for the user. Answer a "
            "choice with flow_select(scope=<child run>), a request with "
            "flow_move(scope=<child run>, decision approve|deny), and an ask "
            "(end-decision, release-decision) with flow_approve(node, option, "
            "scope=<child run>). An ask whose delegate.allow does not name the "
            "option you pick is refused and stays with the person. A loop or "
            "visit limit is a person's ('claunch cflow2 extend'); it is listed "
            "so you know why the child is stuck. A child that is held counts as "
            "live: hold stops its program, its run and its question stay open, "
            "and your answer wakes it. A child with no live parent-answerable "
            "gate does not appear."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "flow_move",
        "description": (
            "Answer a child run's pending move or report request as its parent "
            "session (flow_gates shows the request; name the child's run with "
            "'scope', and 'cwd' when it lives elsewhere). 'approve' performs what "
            "the driver asked -- moving its run to the force_target node, or "
            "reporting a task with the outcome it asked for (the task's verify "
            "still runs) -- and 'deny' leaves the run where it is with your "
            "reason kept for the driver to read. Say why in 'reason'. This is "
            "the only agent-side grant: the driving session itself can never "
            "approve its own request, and no other session can."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "decision": {"type": "string", "enum": ["approve", "deny"],
                             "description": "answer the pending request"},
                "reason": {"type": "string", "description": "why; journaled in the run. Always say why as an agent -- what you read and what you saw in it, not the option's name again. Only a person may leave it out"},
                "scope": _SCOPE, "cwd": _CWD,
            },
            "required": ["decision"],
        },
    },
    {
        "name": "flow_request_child_move",
        "description": (
            "As a parent session: ask a person to move your child's run back to a "
            "force_target node -- by default 'item', where its plan is written again -- "
            "because a change in your plan makes the child's plan need redoing "
            "(claunch-pubfq). It files a request on the child's run and moves nothing; "
            "the child's run waits until a PERSON answers it (the child's run page, or "
            "'claunch cflow2 move --approve|--deny' there). You cannot grant it yourself "
            "with flow_move, the child cannot withdraw it, and no deadline approves it. "
            "Refused when the child's own move request is already waiting. 'cancel: true' "
            "withdraws yours. Only the child's spawn parent may call it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "child": {"type": "string", "description": "the child session (its run's driver)"},
                "node": {"type": "string",
                         "description": "the force_target node's id or label (default 'item')"},
                "reason": {"type": "string",
                           "description": "what changed in your plan and why the child's plan "
                                          "must be redone (required unless cancel)"},
                "cancel": {"type": "boolean",
                           "description": "withdraw your pending request instead"},
            },
            "required": ["child"],
        },
    },
    {
        "name": "flow_fork",
        "description": (
            "Add a member to a running group (flow_status 'groups' with "
            "can_fork). The member runs the group's procedure with 'with' as its "
            "params, in parallel with the rest of the run; its tasks appear in "
            "flow_status under their own instance ids. A group with "
            "'member_executor' delegates each member instead: with 'fork' the "
            "daemon quick-forks you for it (a copy of this conversation in this "
            "checkout) and the copy drives the member; when the copy cannot be "
            "started (fewer than cflow2_fork_min_context tokens left before your "
            "auto-compact, you are a quick-fork yourself, the spawn policy "
            "refuses) the member's tasks come back to you. Refused past the "
            "group's limit or once its do-part finished."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "group": {"type": "string", "description": "group instance id or name"},
                "with": {"type": "object", "description": "the member's params"},
                "scope": _SCOPE, "cwd": _CWD, "side": _SIDE,
            },
        },
    },
    {
        "name": "flow_call",
        "description": (
            "Call a procedure from an active task (doc 2.12). Callable: a name the "
            "task lists in 'calls', or a procedure of a pack installed in this "
            "workspace, named '<pack>:<procedure>' (flow_status task 'pack_calls'); "
            "the procedure's filter_roles and its pack's roles must admit your mesh "
            "role. The procedure is resolved by name now and starts as a nested "
            "run under the scope in 'called.scope' (flow_status 'calls'). When the "
            "task declares fork_calls and the procedure is forkable, the call is "
            "'fork' mode: the daemon quick-forks you and the copy drives the callee "
            "in this same checkout -- do not drive it yourself; if the fork cannot "
            "start, the call falls back to inline (a terminal block says so and "
            "why) and you drive it. Otherwise you drive it with the flow_* tools. "
            "Meanwhile the task waits ('calling'); when the callee finishes, the "
            "task is active again with 'call_result' (outcome, value) and you "
            "report it as usual. One open call per task. With flow_reply_schema v3 "
            "on the reply is a receipt (called scope/procedure) plus next; "
            "sections=[...], results=[...] or full=true reads the run state back. "
            "With sections=[...] only the requested sections are returned beside "
            "the common metadata and open -- 'tasks' is not included automatically, "
            "so add \"tasks\" (e.g. sections=[\"tasks\",\"inputs\"]) when you need "
            "the current task guidance; full=true returns every section."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "procedure": {"type": "string", "description": "procedure name (from 'calls')"},
                "node": {"type": "string", "description": "the calling task's instance id "
                         "or name (omit when one task is active)"},
                "with": {"type": "object", "description": "the procedure's params"},
                "mode": {"type": "string", "enum": ["auto", "inline"],
                         "description": "auto (default): fork when the task declares "
                         "fork_calls and the procedure is forkable; inline: never fork"},
                "scope": _SCOPE, "cwd": _CWD, "side": _SIDE,
            },
            "required": ["procedure"],
        },
    },
    {
        "name": "flow_delegate",
        "description": (
            "Delegated subtrees (executor subagent). Without 'outcome'/'value'/"
            "'receipt_path' this returns the BRIEF of a delegation: the rendered "
            "task prompts in order, the return schema, rules and the route plan. "
            "Run it in a fresh-context sub-agent and give it only the brief. "
            "Then submit the sub-agent's single result with 'outcome' and "
            "'value', or with 'receipt_path' (a JSON file {outcome, value} the "
            "sub-agent wrote). The engine validates it against 'returns': the "
            "first invalid result is refused with the problems (re-run once with "
            "them), the second fails the node. A child session spawned for a "
            "'session' or 'fork' delegation calls this with the 'scope' and 'cwd' of its "
            "parent's run. A delegation whose brief names a 'nested' run is not "
            "submitted here: drive that run with the flow_* tools under its scope. "
            "Only the run's driver submits a subagent delegation and only the "
            "assigned child session a session or fork delegation. "
            "'receipt_path' must be in the run's receipts directory "
            "or this session's $CLAUNCH_SCRATCH."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "delegation": {"type": "string", "description": "delegation id (d1, d2, ...)"},
                "outcome": {"type": "string"},
                "value": {"type": "object"},
                "receipt_path": {"type": "string"},
                "scope": {
                    "type": "string",
                    "description": "run slot (session name). Omit for this session's run; "
                    "a child session running a 'session' delegation passes its parent's "
                    "name, as its opening task says",
                },
                "cwd": {
                    "type": "string",
                    "description": "directory the run lives in. Omit for this session's "
                    "directory; a 'session' delegation's child passes the one its opening "
                    "task names",
                },
            },
        },
    },
    {
        "name": "flow_approve",
        "description": (
            "Answer an ask of your own run (flow_status 'asks') that fell through to "
            "'otherwise: self' -- every candidate group was tried and nobody could "
            "answer, and the workflow leaves the decision to you. Refused for any other "
            "ask of your own run: those are answered by the responders they were routed "
            "to or by a person ('claunch cflow2 approve'). As a child run's parent you "
            "may also answer with scope=<child run> -- the same hand flow_select and "
            "flow_move give -- when the ask is a person's (end-decision, "
            "release-decision): an option outside the ask's delegate.allow is refused "
            "there and goes nowhere. For an approval give nothing (enter the task) or "
            "decline=true (the task finishes with its on_decline outcome); for an ask "
            "with options give 'option'. Say why in 'reason'. Answers with a receipt "
            "(what was recorded, the run's status, the ids now open); flow_status or "
            "full=true returns the whole state."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "ask's task instance id or name"},
                "option": {"type": "string", "description": "the option (asks with options)"},
                "decline": {"type": "boolean"},
                "reason": {"type": "string", "description": "why; journaled. Always say why as an agent -- what you read and what you saw in it, not the option's name again. Only a person may leave it out"},
                "scope": _SCOPE, "cwd": _CWD, "side": _SIDE,
            },
        },
    },
    {
        "name": "flow_extend",
        "description": (
            "Open a loop_limit of your own run by one iteration, when the loop declares "
            "a 'self_answer' check (flow_status 'loop_limits' entries that carry one). The "
            "workflow's command is run first: it must exit 0 or the limit stays exactly "
            "where it is, and a person still owns it ('claunch cflow2 extend'). So this "
            "does not approve anything -- it produces the machine's answer that the wait "
            "is over, and then the loop's own options (e.g. the 'landed' branch) become "
            "reachable again. Use it when something woke you (a mesh message, a daemon "
            "notice) and the fact the check names is now true; do not call it to buy more "
            "waiting. Say why in 'reason'. Answers with a receipt (the run's status, "
            "the ids now open); flow_status or full=true returns the whole state."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "loop instance id or label "
                         "(omit when one loop limit is open)"},
                "reason": {"type": "string", "description": "why; journaled. Name what "
                           "woke you and what the check measured"},
                "scope": _SCOPE, "cwd": _CWD, "side": _SIDE,
            },
            "required": ["reason"],
        },
    },
    {
        "name": "flow_answer",
        "description": (
            "Answer a cflow2 question another session routed to you (a mesh 'decide' "
            "message naming an ask2-... id; flow_asks lists them). 'decision' is one of "
            "the options the question lists (approve/decline for an approval), or "
            "'abstain' when you have no basis to decide -- it then goes to the next "
            "candidate group. Judge it yourself; 'reason' is journaled in the asking "
            "run. Your identity is your session, not an argument; the asking session "
            "cannot answer its own question. An 'ask-...' id is a cflow v1 ask and "
            "is answered through the v1 'answer' tool's gate either way."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ask_id": {"type": "string"},
                "decision": {"type": "string"},
                "reason": {"type": "string", "description": "why; journaled in the asking run. Always say why as an agent -- what you read and what you saw in it, not the option's name again. Only a person may leave it out"},
            },
            "required": ["ask_id", "decision"],
        },
    },
    {
        "name": "flow_ask_extend",
        "description": (
            "Ask for more time on a cflow2 question routed to you (an ask2-... id from a "
            "'decide' message or flow_asks), when you are still checking and its deadline "
            "is near. Only a step that declares ask.extend allows it; the step bounds how "
            "many times and how many seconds each, and inside those bounds the extension is "
            "granted at once. 'reason' is required and journaled in the asking run: say "
            "what you are still checking. 'seconds' defaults to the most the step allows. "
            "Your identity is your session; only a responder the question is with may ask."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ask_id": {"type": "string"},
                "reason": {"type": "string", "description": "what you are still checking and why it needs the time; journaled"},
                "seconds": {"type": "number", "description": "how much to add (default: the most the step allows)"},
            },
            "required": ["ask_id", "reason"],
        },
    },
    {
        "name": "flow_asks",
        "description": (
            "cflow2 questions waiting on this session's answer (from other sessions' "
            "runs): ask id, prompt, options, deadline, the asking session. Answer each "
            "with flow_answer."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "flow_collection",
        "description": (
            "Read or change the run's collections (records the workflow declares under "
            "'collections:', e.g. a landing queue or a signal log). action 'list' returns "
            "every collection with its records, counts and cursors. 'push' adds 'item' "
            "(a queue replaces the record with the same key and resets its status), "
            "'set' changes 'fields' of the queue record 'key' (status included), "
            "'remove' deletes record 'key'. You act as the run's driver: the "
            "collection's 'access' decides what the driver may do (a status reserved "
            "for the daemon, such as 'landed', is refused). Fields must match the "
            "declared item types. A write answers with a receipt (the changed record, "
            "the counts by status, what is open); list or full=true returns the whole state."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "push", "set", "remove"]},
                "collection": {"type": "string", "description": "collection name "
                               "(push/set/remove; list: optional filter)"},
                "key": {"description": "the queue record's key (set, remove)"},
                "item": {"type": "object", "description": "the record to push"},
                "fields": {"type": "object", "description": "fields to change (set)"},
                "scope": _SCOPE, "cwd": _CWD, "side": _SIDE,
            },
            "required": ["action"],
        },
    },
    {
        "name": "flow_input",
        "description": (
            "Write one start input of this running run (data.inputs.<name>, read by "
            "prompts as ${data.inputs.<name>}). Only an input whose declaration has "
            "'set_by: [agent]' and that is still empty is written; a filled one is "
            "refused with the value it holds (nothing overwrites, including a value "
            "the daemon put in at start). The value is checked like a start input "
            "(type, enum choices, input_constraints). Only the run's driver may "
            "write. Returns the new flow_status payload."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "the input's name"},
                "value": {"description": "the value (text, number or list, as declared)"},
                "scope": _SCOPE, "cwd": _CWD, "side": _SIDE,
            },
            "required": ["name", "value"],
        },
    },
    {
        "name": "flow_request_move",
        "description": (
            "Ask a person to move this run to a node the definition marks force_target "
            "(e.g. a worker's 'round', which starts a new round from intake). Use it when "
            "the run has to go somewhere its route does not lead -- typically a NEW task "
            "arriving while the run waits on something else (an end decision, a user "
            "choice). It files a REQUEST and moves nothing: until a person answers, "
            "flow_report/flow_select/flow_fork/flow_approve are refused. Then stop your "
            "turn and write the person a decision brief. They answer from the run page "
            "(Move / Refuse) or 'claunch cflow2 move --approve|--deny'. 'cancel: true' "
            "withdraws your pending request. Doing the new work outside the run instead "
            "is what this tool exists to replace. With 'outcome' it asks for the other "
            "thing only a person may do: report one of your ACTIVE tasks ('node' is its "
            "instance id or label) with that outcome and 'value' -- e.g. a task whose "
            "verify failed for a reason outside the work. The task's verify still runs "
            "on their grant. Use this instead of writing the user a "
            "'claunch cflow2 report ...' line to type."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "node": {"type": "string",
                         "description": "the force_target node's id or label; with "
                                        "'outcome', the active task's instance id or label"},
                "reason": {"type": "string",
                           "description": "why the run must go there, or why the task "
                                          "cannot be reported the normal way, with the "
                                          "evidence (required): the person answering "
                                          "did not watch you work"},
                "outcome": {"type": "string",
                            "description": "ask for a person's report of the task 'node' "
                                           "with this declared outcome instead of a move"},
                "value": {"type": "object",
                          "description": "the outcome's fields (with 'outcome')"},
                "cancel": {"type": "boolean",
                           "description": "withdraw your pending request instead"},
                "scope": _SCOPE, "cwd": _CWD, "side": _SIDE,
            },
        },
    },
    {
        "name": "flow_nudge",
        "description": (
            "Raise this session's run on the user's dashboard notification channel (a "
            "corner card, a row in the notification history, the bell's waiting count) "
            "when it waits on something only a person releases and they may not be "
            "watching this terminal: a choice whose chooser is 'user' (e.g. an end "
            "decision where a new task must be taken in), an ask that fell to a person, "
            "your flow_request_move, a loop/visit limit, a halt -- or a cflow v1 run's "
            "waiting_selection/waiting_approval. Works for v1 and v2 runs. Refused when "
            "the run waits on no person. Write your decision brief in the terminal "
            "first; 'message' is the card's one or two lines: what to decide and your "
            "recommendation. One card per run: asking again within a few minutes for the "
            "same thing only updates its message, and the card settles by itself once "
            "the person acts. Then stop your turn and wait."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "message": {"type": "string",
                            "description": "what the person is asked to do, in one or two "
                                           "lines (required): the decision and your "
                                           "recommendation"},
                "side": _SIDE,
            },
            "required": ["message"],
        },
    },
    {
        "name": "flow_rule",
        "description": (
            "Read one of the run's rules: its text, and 'why' (the incident or "
            "reason behind it, which task prompts do not carry)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "scope": _SCOPE, "cwd": _CWD, "side": _SIDE},
            "required": ["name"],
        },
    },
]

# The reply-shaping arguments of the write tools (claunch-2ybw3.8): with
# daemon.flow_reply_reduce on, a reply carries only what changed since the
# previous one; these ask for it whole.  v3 (reply_schema.py) uses the same
# arguments to read the current run state back from the summary default.
_REPLY_ARGS = {
    "full": {"type": "boolean", "description": "return the whole payload: "
             "every result value, rule text and data.inputs, and nothing "
             "left out as unchanged since the previous reply (v3: all sections "
             "whole in the envelope)"},
    "results": {"type": "array", "items": {"type": "string"},
                "description": "result keys (node label or id) to return whole"},
}
_SECTION_ARGS = {
    "sections": {"type": "array", "items": {"type": "string"},
                 "description": "v3 only: current run-state sections to return whole "
                 "instead of the default summary, which includes the current task "
                 "(e.g. tasks, choices, data, result, collections, waits, calls). "
                 "With sections=[...] only the requested sections are added beside "
                 "the common metadata and open -- 'tasks' is not included "
                 "automatically, so add \"tasks\" (e.g. sections=[\"tasks\",\"inputs\"]) "
                 "when you need the current task guidance. full=true returns every "
                 "section"},
    "observed_at": {"type": "string",
                    "description": "v3 only: reference observation timestamp to compare "
                    "the run state against for changed_since_reference"},
    "state_revision": {"type": "integer",
                       "description": "v3 only: reference run state revision (as_of."
                       "state_revision of an earlier reply) to compare against"},
}
#: Status-returning flow_* tools: every one takes the reply/section selectors.
_STATUS_TOOLS = ("flow_start", "flow_status", "flow_report", "flow_select", "flow_call",
                 "flow_fork", "flow_approve", "flow_extend", "flow_input",
                 "flow_collection", "flow_request_move", "flow_move")
for _tool in TOOLS:
    if _tool["name"] in _STATUS_TOOLS:
        props = _tool["inputSchema"]["properties"]
        for _k, _v in {**_REPLY_ARGS, **_SECTION_ARGS}.items():
            props.setdefault(_k, _v)
_V3_TOOL_NOTE = (
    " With daemon.flow_reply_schema v3 on the reply is the cflow2.mcp.v3 envelope "
    "(schema, run, scope, status, schema-validated next), defaults to a summary "
    "(the current task carries its prompt, returns and done_when) or receipt, and "
    "takes sections=[...], results=[...] or full=true for the current run state "
    "plus as_of and changed_since_reference. With sections=[...] only the "
    "requested sections are returned beside the common metadata and open -- "
    "'tasks' is not included automatically, so add \"tasks\" (e.g. "
    "sections=[\"tasks\",\"inputs\"]) when you need the current task guidance; "
    "full=true returns every section.")
for _tool in TOOLS:
    if _tool["name"] in _STATUS_TOOLS and "flow_reply_schema" not in _tool["description"]:
        _tool["description"] += _V3_TOOL_NOTE
del _tool, _k, _v


def _scope(args: dict) -> Any:
    """The slot a call names: ``side`` (this session's side run) or
    ``scope``; None for the session's own slot."""
    side = str(args.get("side") or "").strip()
    scope = str(args.get("scope") or "").strip() or None
    if not side:
        return scope
    if scope:
        raise runtime.FlowError("give 'side' or 'scope', not both")
    return store.side_scope(store.normalize_scope(None), side)


def _session() -> str:
    return request_context.getenv(store.SESSION_ENV, "").strip()


def _input_catalog() -> Any:
    """The catalog that checks inputs with ``options:`` (claunch-iq1xc),
    with this session's profile read from its environment (the MCP server
    runs in the calling session)."""
    from .. import input_options

    return input_options.Catalog(session_profile=input_options.profile_from_env())


def _where(args: dict) -> tuple:
    """``(cwd, scope)`` a tool works on, refused unless the caller may drive
    that run (:func:`runtime.authorize`)."""
    cwd = str(args.get("cwd") or "").strip() or request_context.cwd()
    scope = _scope(args)
    runtime.authorize(cwd=cwd, scope=scope, session=_session())
    return cwd, scope


def _where_gate(args: dict) -> tuple:
    """``(cwd, scope, authority)`` for a tool the driver's parent may also
    call (claunch-vjp4y): the same run the driver works, or a child's run the
    caller is the parent of. ``authority`` is ``runtime.CALLER_AGENT`` for the
    driver and ``runtime.CALLER_PARENT`` for the parent; any other session is
    refused by :func:`runtime.authorize` as before."""
    cwd = str(args.get("cwd") or "").strip() or request_context.cwd()
    scope = _scope(args)
    authority = runtime.authorize(cwd=cwd, scope=scope, session=_session(), gate=True)
    return cwd, scope, authority


#: The line typed into a child's session after its parent answered one of its
#: gates (claunch-vjp4y). The child's turn had ended -- that is why the gate
#: was open -- and filing the answer in its run files does not wake it.
PARENT_PICKED = (
    "cflow2: your parent session {parent} answered this run's gate "
    "({what}) -- call the flow_status tool and continue (person_picks keeps "
    "the pick and its reason)"
)


def _wake_driver(cwd: str, scope: Any, message: str) -> None:
    """Ask the daemon to type ``message`` into the run's session. Best effort:
    without a daemon, or with the driver gone, the answer is recorded and the
    driver reads it on its next status."""
    from . import asks

    try:
        asks.nudge_driver(message, cwd=cwd, scope=scope)
    except Exception:  # noqa: BLE001 - the answer stands either way
        pass


def _daemon():
    """A client for the running daemon, or None. The parent edge lives in the
    session registry, so the parent-aware calls ask it -- and lose only the
    delegation when it cannot be reached, never the call itself."""
    from .. import daemon_client

    try:
        return daemon_client.connect()
    except Exception:  # noqa: BLE001 - a missing daemon is an ordinary answer here
        return None


def _daemon_parent(session: str) -> str:
    """The session that spawned ``session``, from the daemon's registry."""
    if not session:
        return ""
    client = _daemon()
    if client is None:
        return ""
    try:
        info = client.get(f"/api/sessions/{session}")
    except Exception:  # noqa: BLE001 - unknown session, unreachable daemon
        return ""
    parent = info.get("parent") if isinstance(info, dict) else None
    return str(parent or "").strip()


def _live_children(session: str):
    """``[(name, cwd)]`` of ``session``'s children that are still live or
    held, in the daemon's own order. Empty when there is no daemon or no
    session."""
    client = _daemon()
    if client is None or not session:
        return []
    try:
        answer = client.get(f"/api/sessions/{session}/children")
    except Exception:  # noqa: BLE001
        return []
    out = []
    for row in (answer or {}).get("children") or []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()
        # A held child is live in the sense that matters here: its cflow run
        # is running and its question is open, only its program is stopped
        # (daemon/cflow2_triggers.live_session(include_held=True) reads the
        # same pair). Its gate must reach the parent, which is what wakes it
        # (claunch-7vf2z).
        held = bool(row.get("held"))
        ended = str(row.get("status") or "") in ("exited", "archived")
        if not name or (ended and not held):
            continue
        cwd = str(row.get("cwd") or "").strip()
        if not cwd:
            try:
                info = client.get(f"/api/sessions/{name}")
                cwd = str((info or {}).get("cwd") or "").strip()
            except Exception:  # noqa: BLE001
                cwd = ""
        if cwd:
            out.append((name, cwd))
    return out


def _request_child_move(args: dict, session: str) -> Dict[str, Any]:
    """``flow_request_child_move`` (claunch-pubfq): the child's run is found
    by the daemon's child list (its cwd); the parent check is the run's own
    (``runtime.request_child_move`` reads ``driver_parent``)."""
    if not session:
        raise runtime.FlowError("flow_request_child_move works inside a managed claunch "
                                "session ($CLAUNCH_SESSION is not set)")
    child = str(args.get("child") or "").strip()
    if not child:
        raise runtime.FlowError("'child' is required: the child session whose run to move")
    cwd = next((c for name, c in _live_children(session) if name == child), "")
    if not cwd:
        raise runtime.FlowError(f"{child} is not a live child of {session} (the daemon's "
                                f"child list does not hold it)")
    authority = runtime.authorize(cwd=cwd, scope=child, session=session, gate=True)
    if authority != runtime.CALLER_PARENT:
        raise runtime.FlowError(f"{session} is not the parent of {child}'s run")
    if args.get("cancel"):
        out = runtime.cancel_child_move(parent=session, cwd=cwd, scope=child)
        what = "withdrew its move request"
    else:
        node = str(args.get("node") or "").strip() or "item"
        out = runtime.request_child_move(node, str(args.get("reason") or ""), parent=session,
                                         cwd=cwd, scope=child)
        what = f"asked a person to move this run to {node!r} (plan again)"
    _wake_driver(cwd, child, CHILD_MOVE_FILED.format(parent=session, what=what))
    return out


#: The line typed into a child after its parent filed (or withdrew) a move
#: request on its run (claunch-pubfq).
CHILD_MOVE_FILED = (
    "cflow2: your parent session {parent} {what} -- call the flow_status tool; the run "
    "does not advance by your hand while that request waits for a person"
)


def _child_gates(session: str) -> Dict[str, Any]:
    """What ``session``'s live or held children's runs wait on a person for
    (``flow_gates``). Read from each child's own run files, the same payload
    the child's ``flow_status`` shows; only the parts a parent may answer (or
    must know) are carried."""
    children = []
    for name, cwd in _live_children(session):
        try:
            payload = runtime.status(cwd=cwd, scope=name, tick=False)
        except Exception:  # noqa: BLE001 - a slot with no run, an unreadable one
            continue
        if payload.get("status") not in runtime.LIVE_STATUSES:
            continue
        choices = []
        for c in payload.get("choices") or []:
            if ir.CHOOSER_USER not in set(c.get("choosers") or [c.get("chooser")]):
                continue
            unavailable = {str(u) for u in c.get("unavailable") or []}
            choices.append({
                "instance": c.get("instance"), "node": c.get("node"),
                "label": c.get("label"), "prompt": c.get("prompt"),
                "require_reason": bool(c.get("require_reason")),
                "options": [{"name": o.get("name"), "description": o.get("description"),
                             "available": str(o.get("name")) not in unavailable,
                             **runtime.option_view(o)}
                            for o in c.get("options") or []],
                # When the enclosing ``timeout`` window shuts (claunch-pgsuo.1):
                # past it the run moves on without this answer, so a parent
                # that leaves the gate to a person has to know how long it has
                # (claunch-xznwr). Absent when no window bounds the gate.
                **({"closes_at": c["closes_at"]} if c.get("closes_at") else {}),
            })
        move_req = payload.get("move_request")
        if isinstance(move_req, dict) and move_req.get("decision"):
            move_req = None
        # Who the run's own record says its parent is: a line for any other
        # session would promise a door the engine refuses (a stale or empty
        # edge), so the parent-facing `how` is only built for that session.
        run_parent = str(payload.get("driver_parent") or "")
        asks = [{"instance": a.get("instance"), "label": a.get("label"),
                 "resolution": a.get("resolution"),
                 # The options a delegated answerer may take (claunch-vjp4y.2):
                 # without it the parent read "a person decides" and went to the
                 # user about a question it could close itself (claunch-az237.21).
                 "delegate": a.get("delegate"),
                 "options": [o.get("name") for o in a.get("options") or []],
                 # The call that works for this ask's *state*: flow_answer while
                 # it is routed to the parent, flow_approve once it fell to a
                 # person and names the parent (runtime.parent_ask_how).
                 "how": runtime.parent_ask_how(
                     a, parent=session if run_parent == session else "",
                     scope=name, otherwise=a.get("how") or ""),
                 **({"closes_at": a["closes_at"]} if a.get("closes_at") else {})}
                for a in payload.get("asks") or []]
        gates = {
            "child": name, "cwd": cwd, "run": payload.get("run"),
            "workflow": payload.get("workflow"), "status": payload.get("status"),
            "choices": choices,
            "move_request": move_req,
            "asks": asks,
            "loop_limits": payload.get("loop_limits") or [],
            "visit_limits": payload.get("visit_limits") or [],
        }
        # A loop or visit limit is answered by a person (`claunch cflow2
        # extend`), and an ask that fell to 'human' is a person's: both are
        # listed so the parent knows why the child is stuck, not as something
        # it can grant.
        if not (choices or move_req or asks or gates["loop_limits"]
                or gates["visit_limits"]):
            continue
        children.append(gates)
    return {"session": session or None, "children": children,
            "note": ("answer a choice with flow_select(node, option, reason, scope=<child>), "
                     "a move/report request with flow_move(decision approve|deny, "
                     "scope=<child>, reason=...), an ask that was routed to you with "
                     "flow_answer(ask_id, decision, reason=...), and an ask that fell to a "
                     "person but names you among its answerers with flow_approve(node, "
                     "option, scope=<child>, reason=...). Each ask's `how` names the call "
                     "that works in its current state -- use that one, and read "
                     "`delegate.allow` for the options you may take there. An option "
                     "outside the allow list is refused and stays with the person. A loop "
                     "or visit limit is a person's: tell the user, no tool takes it. A gate "
                     "with closes_at sits in a timeout window: past that time the child's "
                     "run moves on without the answer")}


def _route(cwd: str, scope: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Put a new ask's question to its responders now rather than on the
    daemon clock's next tick; re-read the status if anything moved."""
    from . import asks

    try:
        if asks.needs_routing(cwd, scope):
            asks.route(cwd=cwd, scope=scope)
            return runtime.status(cwd=cwd, scope=scope, tick=False)
    except (runtime.FlowError, store.StoreError):
        pass
    return payload


def _foreign_run(args: dict) -> bool:
    """Whether the call names a run this session does not drive and only
    reads -- a parent's look at its child's run (claunch-vjp4y). Such a read
    routes nothing: the child's asks are the child's clock's business, not
    the reader's."""
    scope = _scope(args)
    if scope is None:
        return False
    cwd = str(args.get("cwd") or "").strip() or request_context.cwd()
    try:
        state = store.RunStore(cwd, scope).load_state()
    except Exception:  # noqa: BLE001 - no run there: nothing to route either
        return False
    return not runtime.may_drive(state, _session())


def call_tool(name: str, args: dict) -> Dict[str, Any]:
    name, args = reply_schema.normalize_call(name, args)
    v3 = reply_schema.policy()["schema"] == "v3"
    if name == "flow_status" and args.get("recall"):
        return _recall_v3(args) if v3 else _recall(args)
    entry = reply_schema.registry_entry(name)
    # claunch-2ybw3.15: the runtime tells the driver's own calls (which show it
    # the run) from everybody else's (whose time moves the clock announces).
    with runtime.acting_as(_session()):
        try:
            out = _call(name, args)
        except runtime.FlowError as exc:
            # claunch-1uvx5.2: a refusal the run can correct says how
            fix = _correction(name, args, exc)
            if fix is None:
                raise
            raise runtime.FlowError(f"{exc}\n{reply_next.fix_line(fix)}") from None
        if name == "flow_report" and isinstance(out, dict) and out.get("verifying"):
            out = _await_verify(args, out)
    status_tools = ("flow_start", "flow_status", "flow_report", "flow_select", "flow_fork",
                    "flow_move", "flow_call", "flow_extend",
                    "flow_approve", "flow_delegate", "flow_collection", "flow_input")
    handled = name in status_tools or (v3 and name in _STATUS_TOOLS)
    if handled and isinstance(out, dict) and ("run" in out or (v3 and "status" in out)):
        cwd = str(args.get("cwd") or "").strip() or request_context.cwd()
        if "run" in out and not _foreign_run(args):
            out = _route(cwd, _scope(args), out)
        # claunch-1uvx5.1: what the driver does next, first in the reply
        nxt = _next(name, args, out)
        # claunch-trh9f.13: a write answers with a receipt; flow_status (or
        # full=true) reads the state back. Nothing here is stored for the
        # delta, so the driver's next reply still diffs against its last read.
        # v3 extends the receipt to flow_report/flow_select/flow_call and wraps
        # the answer in the versioned envelope (reply_schema.py).
        if v3 and entry is not None and _receipt_wanted_v3(name, args, entry):
            rec = write_receipt(name, args, out, v3=True)
            try:
                return reply_schema.wrap_v3(rec, args=args, nxt=nxt, session=_session(),
                                            cwd=cwd, scope=_scope(args))
            except ValueError as exc:
                raise runtime.FlowError(str(exc)) from None
        if not v3 and _receipt_wanted(name, args):
            return reply_next.put_first(write_receipt(name, args, out), nxt)
        keep = args.get("results")
        keep = keep if isinstance(keep, list) else ()
        sections_req = args.get("sections") if v3 else None
        if isinstance(sections_req, list) and "result" in sections_req \
                and isinstance(out.get("result"), dict):
            # v3 section lookups read the current state whole: keep every
            # result record from brief's value elision
            keep = list(dict.fromkeys([*keep, *out["result"].keys()]))
        settled_brief = name != "flow_collection"
        if isinstance(sections_req, list) and "collections" in sections_req:
            settled_brief = False
        # claunch-trh9f.2: the id of each task's text, whole or brief
        out = reply_delta.with_text_ids(out)
        if not args.get("full"):
            # claunch-trh9f.11: flow_collection is where the settled records
            # are read back, so its own reply keeps them
            out = brief(out, keep=keep, settled=settled_brief)
            if v3 and entry is not None:
                try:
                    out = reply_schema.select_v3(out, args, entry, nxt)
                except ValueError as exc:
                    raise runtime.FlowError(str(exc)) from None
        # claunch-2ybw3.8: what changed since this run's previous reply, when
        # daemon.flow_reply_reduce is on (off: the brief payload as before).
        out = reply_delta.shape(name, args, out, session=_session(), keep=keep)
        if not args.get("full"):
            # claunch-trh9f.13: a task of a node sent before, as a diff of its
            # prompt -- before dedupe_rules, so "above" never points at a task
            # that carries no rules here
            out = reply_delta.fold_tasks(out, session=_session(),
                                         why=reply_delta.last_why(args, out))
            # claunch-trh9f.10: a rule text once per reply -- after shape, so
            # "above" never points at a task the delta left out
            out = reply_delta.dedupe_rules(out)
            # claunch-trh9f.11: after shape, so same_as names a choice whose
            # prompt this very reply carries
            out = reply_delta.fold_choices(out, session=_session())
        if v3 and entry is not None:
            out = reply_schema.convert_returns_v3(out)
            try:
                out = reply_schema.wrap_v3(out, args=args, nxt=nxt, session=_session(),
                                           cwd=cwd, scope=_scope(args))
            except ValueError as exc:
                raise runtime.FlowError(str(exc)) from None
        else:
            out = reply_next.put_first(out, nxt)
    return out


def _await_verify(args: dict, out: Dict[str, Any]) -> Dict[str, Any]:
    """A report's reply after the verify it started, when that ends within
    :data:`reply_next.VERIFY_WAIT` seconds (claunch-1uvx5.1): the run as it
    stands then, with ``verified`` naming the instance and how it ended.
    The verify runs on a thread of this process (runtime ``_launch``)."""
    import time

    job = out.get("verifying") or {}
    iid = job.get("instance")
    cwd = str(args.get("cwd") or "").strip() or request_context.cwd()
    deadline = time.monotonic() + reply_next.VERIFY_WAIT
    while True:
        try:
            now = runtime.status(cwd=cwd, scope=_scope(args), tick=False)
        except (runtime.FlowError, store.StoreError):
            return out
        if not any(isinstance(v, dict) and v.get("instance") == iid
                   for v in now.get("verifying") or []):
            break
        if time.monotonic() >= deadline:
            return out
        time.sleep(reply_next.VERIFY_POLL)
    back = next((t for t in now.get("tasks") or [] if isinstance(t, dict)
                 and t.get("instance") == iid and t.get("last_verify")), None)
    now["verified"] = {"instance": iid, "passed": back is None}
    if back is not None:
        now["verified"]["last_verify"] = back.get("last_verify")
    return now


def _next(name: str, args: dict, out: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """``next`` for this reply (claunch-1uvx5.1). It follows the run the
    driver acts on next: the calling run after a report that finished a
    callee, the callee after an inline ``flow_call`` (with its first task
    whole -- the driver has not been sent it)."""
    if args.get("recall"):
        return None
    try:
        if name == "flow_call" and isinstance(out.get("called"), dict):
            return _next_callee(args, out) or reply_next.next_of(out)
        if out.get("status") in runtime.FINISHED_STATUSES and isinstance(out.get("parent"), dict) \
                and name in ("flow_report", "flow_select", "flow_status", "flow_approve"):
            return _next_parent(out) or reply_next.next_of(out)
        return reply_next.next_of(out)
    except Exception:  # noqa: BLE001 - next is advice: a failure leaves the reply as it was
        return None


def _next_callee(args: dict, out: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    called = out["called"]
    scope = called.get("scope")
    if not scope:
        return None
    if called.get("fork"):
        return {"do": "wait", "scope": scope, "on": [called.get("call")],
                "ends": ("a quick-fork drives the callee and its result is typed into this "
                         "session, or the daemon hands the call back to you inline with a "
                         "notice naming this scope"),
                "call": False, "action": reply_next.WAIT_ENDS}
    sub = {"scope": scope}
    if args.get("cwd"):
        sub["cwd"] = args["cwd"]
    payload = _call("flow_status", sub)
    if payload.get("status") not in runtime.LIVE_STATUSES:
        # the callee ended on entry: its result is already the caller's task's
        return None
    nxt = reply_next.next_of(payload)
    if nxt is None:
        return None
    nxt = {"do": nxt.pop("do"), "scope": scope, **nxt}
    nxt["action"] = (f"drive the callee: its tools take scope {scope!r}. "
                     + str(nxt.get("action") or ""))
    task = next((t for t in payload.get("tasks") or []
                 if isinstance(t, dict) and t.get("instance") == nxt.get("instance")), None)
    if task is not None:
        task = _brief_task(reply_delta.with_text_ids({"tasks": [task]})["tasks"][0])
        nxt["task"] = {k: v for k, v in task.items() if k not in ("returns", "instance", "label")}
        reply_delta.record_sent(_session(), reply_delta._prompted_ids({"tasks": [task]}))
    return nxt


def _next_parent(out: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The calling run's next, after its callee ended."""
    link = out["parent"]
    scope = link.get("scope")
    if not scope:
        return None
    sub = {"scope": scope}
    here = request_context.cwd()
    if link.get("cwd") and str(link["cwd"]) != str(here):
        sub["cwd"] = link["cwd"]
    payload = _call("flow_status", sub)
    nxt = reply_next.next_of(payload)
    if nxt is None:
        return None
    nxt = {"do": nxt.pop("do"), "scope": scope, **({"cwd": sub["cwd"]} if "cwd" in sub else {}),
           **nxt}
    nxt["after"] = (f"this run ({out.get('scope')}) ended {out.get('status')}; scope {scope!r} "
                    f"is the run that called it" + ("; call_result is this reply's outcome and "
                                                    "value" if nxt.get("call_result") else ""))
    return nxt


def _correction(name: str, args: dict, exc: Exception) -> Optional[Dict[str, Any]]:
    """The ``fix`` a refused flow_report/flow_select/flow_call carries
    (:func:`reply_next.correction`), or None."""
    if name not in ("flow_report", "flow_select", "flow_call"):
        return None
    try:
        cwd = str(args.get("cwd") or "").strip() or request_context.cwd()
        payload = runtime.status(cwd=cwd, scope=_scope(args), tick=False)
        params = None
        if name == "flow_call" and str(exc).startswith("missing required param"):
            chart, _pack = runtime._call_target(str(args.get("procedure") or "").strip(), cwd)
            params = dict(chart.params or {})
        return reply_next.correction(name, args, str(exc), payload, callee_params=params)
    except Exception:  # noqa: BLE001 - the refusal itself still goes out
        return None


#: Tools whose write answers with a receipt, not the run's whole state
#: (claunch-trh9f.13). Receipts do not depend on ``flow_reply_reduce``: shrinking
#: write answers is SCOPE 4 of the issue, while deltas and folds need the setting.
RECEIPT_TOOLS = ("flow_approve", "flow_extend", "flow_delegate", "flow_collection")

#: What a receipt leaves out of the status payload: the parts a driver reads
#: back with flow_status (or ``full=true``) when it needs them.
RECEIPT_DROP = frozenset({
    "inputs", "context", "collections", "landing_receipts", "sides", "data", "result",
    "result_elided", "tasks", "choices", "waits", "calls", "delegations", "asks", "groups",
    "loop_limits", "visit_limits", "verifying", "waiting_window", "invoke_refusals",
    "acceptance", "reply", "tasks_outline_only", "nested"})

RECEIPT_NOTE = ("a write's receipt: what it recorded, the run's status and what is open "
                "(ids only); flow_status or full=true returns the whole state")
RECEIPT_NOTE_V3 = ("a write's receipt: what it recorded, the run's status and open ids; "
                   "flow_status, sections=[...] or full=true returns the state it carries")


def _receipt_wanted(name: str, args: dict) -> bool:
    if args.get("full") or name not in RECEIPT_TOOLS:
        return False
    if name == "flow_collection":
        return str(args.get("action") or "list").strip() in ("push", "set", "remove")
    if name == "flow_delegate":
        # reading a delegation's brief is a read; only a submit is a write
        return any(args.get(k) is not None for k in ("outcome", "value", "receipt_path"))
    return True


def _receipt_wanted_v3(name: str, args: dict, entry: Optional[dict]) -> bool:
    """v3 default receipts: the existing write tools plus flow_report,
    flow_select and flow_call (stage 2), unless the caller asks for the run
    state itself with full/sections/results."""
    if not entry or not entry.get("receipt"):
        return False
    if args.get("full") or args.get("sections") is not None or args.get("results") is not None:
        return False
    if name in ("flow_report", "flow_select", "flow_call", "flow_move"):
        return True
    return _receipt_wanted(name, args)


def _col_receipt(args: dict, cols: Any) -> Optional[Dict[str, Any]]:
    """The collection a write touched: its counts by status and the record
    the write changed (a remove has none)."""
    name = str(args.get("collection") or "").strip()
    entry = (cols or {}).get(name) if isinstance(cols, dict) else None
    if not isinstance(entry, dict):
        return None
    out: Dict[str, Any] = {"name": name, "kind": entry.get("kind"), "count": entry.get("count")}
    if entry.get("statuses") is not None:
        out["statuses"] = entry["statuses"]
    key = entry.get("key")
    wanted = args.get("key")
    if wanted is None and isinstance(args.get("item"), dict) and key:
        wanted = args["item"].get(key)
    if key and wanted is not None:
        row = next((i for i in entry.get("items") or []
                    if isinstance(i, dict) and str(i.get(key)) == str(wanted)), None)
        if row is not None:
            out["row"] = row
    return out


def write_receipt(name: str, args: dict, payload: Dict[str, Any], *,
                  v3: bool = False) -> Dict[str, Any]:
    """The reply to a write tool: the payload's own answer (``applied``,
    ``answered``, ...) and the run's status, with the state it carries left
    for flow_status: ids of the tasks, choices, asks and waits now open, and
    for a collection write the changed row and the counts by status.  With
    ``v3`` it also carries ``recorded`` (what flow_report/flow_select/
    flow_call recorded) and the open ids of running calls, delegations and
    verifying tasks when there are any."""
    out = {k: v for k, v in payload.items() if k not in RECEIPT_DROP}
    out["open"] = {
        "tasks": [t.get("instance") for t in payload.get("tasks") or [] if isinstance(t, dict)],
        "choices": [c.get("instance") for c in payload.get("choices") or [] if isinstance(c, dict)],
        "asks": [a.get("ask") or a.get("instance") for a in payload.get("asks") or []
                 if isinstance(a, dict)],
        "waits": len(payload.get("waits") or []),
    }
    extra_open: Dict[str, Any] = {}
    calls = [c.get("id") for c in payload.get("calls") or []
             if isinstance(c, dict) and c.get("status") == reply_delta.CALL_OPEN
             and c.get("id")]
    if calls:
        extra_open["calls"] = calls
    delegs = [d.get("id") for d in payload.get("delegations") or []
              if isinstance(d, dict) and d.get("status") in reply_delta.OPEN_DELEGATION
              and d.get("id")]
    if delegs:
        extra_open["delegations"] = delegs
    verifying = payload.get("verifying")
    ver_ids = ([v.get("instance") for v in verifying if isinstance(v, dict) and v.get("instance")]
               if isinstance(verifying, list) else [])
    if ver_ids:
        extra_open["verifying"] = ver_ids
    if extra_open:
        out["open"].update(extra_open)
    if name == "flow_collection":
        col = _col_receipt(args, payload.get("collections"))
        if col:
            out["collection"] = col
    if v3:
        if name == "flow_report":
            rec: Dict[str, Any] = {"outcome": str(args.get("outcome") or ir.OUTCOME_OK)}
            if args.get("node") is not None:
                rec["node"] = args.get("node")
            if args.get("value") is not None:
                rec["value"] = reply_schema._brief_value(args.get("value"))
            out["recorded"] = rec
            if payload.get("verifying") is not None:
                out["verifying"] = payload["verifying"]
        elif name == "flow_select":
            rec = {"option": args.get("option")}
            if args.get("node") is not None:
                rec["node"] = args.get("node")
            if args.get("reason") is not None:
                rec["reason"] = args.get("reason")
            if args.get("value") is not None:
                rec["value"] = reply_schema._brief_value(args.get("value"))
            out["recorded"] = rec
        elif name == "flow_call":
            rec = {"procedure": args.get("procedure")}
            if args.get("node") is not None:
                rec["node"] = args.get("node")
            rec["with"] = args.get("with") if isinstance(args.get("with"), dict) else {}
            out["recorded"] = rec
        elif name == "flow_move":
            rec = {"decision": args.get("decision")}
            if args.get("reason") is not None:
                rec["reason"] = args.get("reason")
            out["recorded"] = rec
    out["receipt"] = RECEIPT_NOTE_V3 if v3 else RECEIPT_NOTE
    return out


def _recall_parts(args: dict) -> tuple:
    """The status payload and the ``recall`` answer for this call (read
    without a tick -- recalling a text does not move the run)."""
    ids = args.get("recall")
    ids = [ids] if isinstance(ids, str) else ids
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise runtime.FlowError("'recall' must be a text id or a list of them")
    cwd, scope, _authority = _where_gate(args)
    with runtime.acting_as(_session()):
        payload = runtime.status(cwd=cwd, scope=scope, tick=False)
    return payload, reply_delta.recall(payload, ids), cwd, scope


def _recall(args: dict) -> Dict[str, Any]:
    """flow_status with ``recall`` (claunch-trh9f.2): the current text behind
    each text id among the run's open tasks and choices, read without a tick
    -- recalling a text does not move the run."""
    _payload, answer, _cwd, _scope = _recall_parts(args)
    return answer


def _recall_v3(args: dict) -> Dict[str, Any]:
    """v3 recall: the same recall answer inside the versioned envelope with
    ``as_of``/``changed_since_reference`` (the envelope is never bypassed)."""
    payload, answer, cwd, scope = _recall_parts(args)
    nxt = reply_next.next_of(payload)
    base = {
        "run": payload.get("run"),
        "scope": payload.get("scope", scope),
        "status": payload.get("status"),
        "recall": answer.get("recall"),
        "of_run": answer.get("of_run"),
    }
    try:
        return reply_schema.wrap_v3(base, args=args, nxt=nxt, session=_session(),
                                    cwd=cwd, scope=scope)
    except ValueError as exc:
        raise runtime.FlowError(str(exc)) from None


# A value field longer than this (as JSON) is elided in brief payloads.
BRIEF_LIMIT = 80


def _brief_field(v: Any) -> Any:
    text = json.dumps(v, ensure_ascii=False, sort_keys=True)
    return v if len(text) <= BRIEF_LIMIT else f"<elided: {len(text)} chars>"


def brief(payload: Dict[str, Any], keep: Any = (), settled: bool = True) -> Dict[str, Any]:
    """The status payload an agent tool returns (claunch-ejvoy.1): the run's
    status with completed results in brief and nothing carried twice.

    The driver gets this payload after every flow_* call, and on a long run
    ``result`` re-sent each completed node's whole value, several times over:
    a node's record is stored under its label and again under each enclosing
    node it completes (``prior-context``, ``round/prior-search.try``,
    ``prior-search``). Here each distinct record appears once, under its
    first label key (else its first key), with ``same`` naming the others; a value field over
    :data:`BRIEF_LIMIT` is elided (``by``/``decision`` of an answered ask stay
    readable). Keys in ``keep`` stay whole, and so does a record whose outcome
    is not ``ok``: a wait's timeout carries the checks the next prompt reads
    (improv-leader-v2 reflect-pregate reads ``deployed-wait``'s exit and
    output from flow_status), a failure its reason. A rule whose text the task prompt
    still carries (the compiler appends it under ``── 규칙 ──``; one
    :func:`reply_delta.split_rules` could not move) keeps only its id. ``data.inputs`` is dropped when it equals the top-level
    ``inputs``. A finished call keeps only :data:`FINISHED_CALL_KEYS`, and
    an open one's ``fork.cause`` goes when ``fallback.cause`` says the same
    (:func:`_brief_call`). With ``settled`` a collection leaves out its
    settled records and a log its records (:func:`_brief_collections`).
    :func:`runtime.status` itself is unchanged: the web UI, CLI
    and daemon read the whole payload."""
    out = dict(payload)
    keep = {str(k) for k in keep or ()}
    result = out.get("result")
    if isinstance(result, dict) and result:
        groups: Dict[str, list] = {}
        for key, rec in result.items():
            groups.setdefault(json.dumps(rec, ensure_ascii=False, sort_keys=True), []).append(key)
        slim: Dict[str, Any] = {}
        elided = False
        for keys in groups.values():
            # a label (`peer-review`) before an id path (`round/land/...`):
            # prompts name results by label
            keys.sort(key=lambda k: "/" in k or "." in k)
            rec = result[keys[0]]
            if (keep.intersection(keys) or not isinstance(rec, dict)
                    or rec.get("outcome", ir.OUTCOME_OK) != ir.OUTCOME_OK):
                entry = dict(rec) if isinstance(rec, dict) else {"value": rec}
            else:
                entry = {k: v for k, v in rec.items() if k != "value"}
                value = rec.get("value")
                if isinstance(value, dict):
                    entry["value"] = {k: _brief_field(v) for k, v in value.items()}
                else:
                    entry["value"] = _brief_field(value)
                elided = elided or entry["value"] != value
            if len(keys) > 1:
                entry["same"] = keys[1:]
            slim[keys[0]] = entry
        out["result"] = slim
        if elided:
            out["result_elided"] = ("values marked '<elided: N chars>' are cut; "
                                    "flow_status(results=[key]) or full=true returns them")
    tasks = out.get("tasks")
    if isinstance(tasks, list):
        out["tasks"] = [_brief_task(t) for t in tasks]
    calls = out.get("calls")
    if isinstance(calls, list):
        out["calls"] = [_brief_call(c) for c in calls]
    data = out.get("data")
    if isinstance(data, dict) and "inputs" in data and data.get("inputs") == out.get("inputs"):
        out["data"] = {k: v for k, v in data.items() if k != "inputs"}
    if settled and isinstance(out.get("collections"), dict):
        cols, left_out = _brief_collections(out["collections"])
        if left_out:
            out["collections"] = cols
            out["collections_omitted"] = COLLECTIONS_NOTE
    return out


#: The line a brief payload carries when it left collection records out.
COLLECTIONS_NOTE = ("collections leave out settled queue records (omitted) and log records "
                    "(count only): flow_collection(action='list') or full=true returns them")


def _brief_collections(cols: Dict[str, Any]) -> tuple:
    """``cols`` as a brief payload carries them (claunch-trh9f.11): a queue
    without the records whose status is settled -- their number, and their
    keys while there are no more than :data:`reply_delta.NAMES_MAX`, under
    ``omitted`` -- and a log with its count, seq and cursor but no records.
    A finished job's evidence is what the coordinator's replies repeated;
    the open records are the ones a driver acts on. Returns the collections
    and whether anything was left out."""
    from . import reply_delta

    out: Dict[str, Any] = {}
    left_out = False
    for name, entry in cols.items():
        items = entry.get("items") if isinstance(entry, dict) else None
        if not isinstance(items, list) or not items:
            out[name] = entry
            continue
        if entry.get("kind") == "log":
            out[name] = {**entry, "items": [], "omitted": {"records": len(items)}}
            left_out = True
            continue
        settled = set(entry.get("settled") or ())
        done = [i for i in items if isinstance(i, dict) and i.get("status") in settled]
        if not done:
            out[name] = entry
            continue
        omitted: Dict[str, Any] = {"settled": len(done)}
        key = entry.get("key")
        if key and len(done) <= reply_delta.NAMES_MAX:
            omitted["keys"] = [i.get(key) for i in done]
        out[name] = {**entry, "items": [i for i in items if not (
            isinstance(i, dict) and i.get("status") in settled)], "omitted": omitted}
        left_out = True
    return out, left_out


#: What a finished call keeps in a brief payload (claunch-trh9f.1). The
#: packaged prompts read ``calls`` only for an open call (its ``scope`` to
#: drive it, its ``mode`` after a fallback, whether one is open at all); a
#: finished call's result reaches the task as ``call_result``. Its scope,
#: fork and timing stay in :func:`runtime.status` and with ``full=true``.
FINISHED_CALL_KEYS = ("id", "instance", "label", "procedure", "status", "outcome",
                      "finished", "masked_fail")


def _brief_call(call: Any) -> Any:
    """A call as the driver needs it: a finished one in brief, an open one
    whole -- except ``fork.cause``, which a fallback writes again as
    ``fallback.cause`` (runtime ``fork_fallback``): it is kept once there."""
    if not isinstance(call, dict):
        return call
    from . import reply_delta

    if reply_delta.call_finished(call):
        out = {k: call[k] for k in FINISHED_CALL_KEYS if k in call}
        reason = _failed_reason(call)
        if reason is not None:
            # a failed callee whose task does not wait for it (runtime
            # masked_fail) has no call_result to carry why: keep it here
            out["reason"] = reason
        return out
    fork, fallback = call.get("fork"), call.get("fallback")
    if (isinstance(fork, dict) and isinstance(fallback, dict) and "cause" in fork
            and fork.get("cause") == fallback.get("cause")):
        call = {**call, "fork": {k: v for k, v in fork.items() if k != "cause"}}
    return call


def _failed_reason(call: dict) -> Any:
    """A finished call's failure reason, when its outcome is not ``ok``."""
    if call.get("outcome", ir.OUTCOME_OK) == ir.OUTCOME_OK:
        return None
    value = call.get("value")
    if isinstance(value, dict) and value.get("reason") is not None:
        return value["reason"]
    return call.get("reason")


def _brief_task(task: Any) -> Any:
    if not isinstance(task, dict) or not task.get("rules"):
        return task
    prompt = str(task.get("prompt") or "")
    rules = []
    for rule in task["rules"]:
        text = (rule or {}).get("text") if isinstance(rule, dict) else None
        if text and text.strip() and text.strip() in prompt:
            rules.append({"id": rule.get("id"), "in_prompt": True})
        else:
            rules.append(rule)
    return {**task, "rules": rules}


def _call(name: str, args: dict) -> Dict[str, Any]:
    session = _session()
    if name == "flow_start":
        cwd = request_context.cwd()
        own = store.normalize_scope(None)
        side = str(args.get("side") or "").strip()
        if side:
            return _start_side(side, args, cwd, own, session)
        scope = _scope(args)
        if scope and store.normalize_scope(scope) != own:
            raise runtime.FlowError(
                f"a run starts in this session's own slot ({own!r}); scope {scope!r} is "
                f"another's")
        if args.get("cwd"):
            raise runtime.FlowError("a run starts in this session's own directory")
        workflow = str(args.get("workflow") or "").strip()
        if not workflow:
            raise runtime.FlowError("'workflow' is required")
        params = args.get("params")
        if params is not None and not isinstance(params, dict):
            raise runtime.FlowError("'params' must be an object")
        inputs = args.get("inputs")
        if inputs is not None and not isinstance(inputs, dict):
            raise runtime.FlowError("'inputs' must be an object")
        force = bool(args.get("force"))
        if force:
            runtime.authorize(cwd=cwd, scope=own, session=session)
        # One live run per session across both engines (claunch-9hq34): a
        # live v1 main run is this session's run, force or not. Not a start
        # failure either -- the slot is not left runless, the v1 run holds it.
        from .. import cflow_engines

        other = cflow_engines.v1_live(cwd, cflow_engines.session_of(own))
        if other is not None:
            raise runtime.FlowError(cflow_engines.start_refusal(other, workflow))
        try:
            chart = runtime.load_definition(workflow, cwd)
            mesh = str(args.get("mesh") or "").strip()
            if not mesh:
                from . import asks

                mesh = asks.home_mesh(session, cwd=cwd)
            started = runtime.start(chart, cwd=cwd, scope=own, params=params, inputs=inputs,
                                    caps=runtime.resolve_caps(), force=force,
                                    driver=session, caller=runtime.CALLER_AGENT, mesh=mesh,
                                    catalog=_input_catalog(),
                                    driver_parent=_daemon_parent(session))
            # The message channel sees the start; the daemon's clock does not
            # (it scans the live sessions' own cwds). Tell it where this slot
            # lives (claunch-gwxi6), and carry back what it answered: a
            # directory the clock refused leaves the run exactly as stalled as
            # no announcement at all (claunch-miiov).
            announced = runtime.announce_slot(cwd, own)
            if announced.get("state") != runtime.ANNOUNCE_REGISTERED:
                started = dict(started)
                started["slot_announce"] = announced
            return started
        except Exception as exc:
            _start_failed(cwd, own, session, workflow, exc)
            raise
    if name == "flow_status":
        cwd, scope, authority = _where_gate(args)
        if authority == runtime.CALLER_PARENT:
            # a parent reads its child's run to decide its gates; ticking it
            # would let the reader advance somebody else's run
            return _other_engine(runtime.status(cwd=cwd, scope=scope, tick=False),
                                 cwd, scope)
        st = store.RunStore(cwd, scope)
        if st.exists() and st.load_state().get("status") in runtime.LIVE_STATUSES:
            return runtime.wait_tick(probe_runner=runtime.default_probe_runner,
                                     cwd=cwd, scope=scope)
        return _other_engine(runtime.status(cwd=cwd, scope=scope), cwd, scope)
    if name == "flow_report":
        cwd, scope = _where(args)
        steps = _report_batch(args)
        if steps is not None:
            return runtime.report_steps(steps, cwd=cwd, scope=scope)
        return runtime.report(
            str(args.get("node") or "").strip() or None,
            str(args.get("outcome") or ir.OUTCOME_OK), args.get("value"),
            args.get("text"), cwd=cwd, scope=scope,
        )
    if name == "flow_select":
        cwd, scope, authority = _where_gate(args)
        parent = authority == runtime.CALLER_PARENT
        out = runtime.select(
            str(args.get("node") or "").strip() or None, str(args.get("option") or ""),
            args.get("reason"),
            caller=runtime.CALLER_PARENT if parent else runtime.CALLER_AGENT,
            cwd=cwd, scope=scope, by=session if parent else None,
            value=args.get("value"),
        )
        if parent and not out.get("held"):
            _wake_driver(cwd, scope, PARENT_PICKED.format(
                parent=session or "its parent", what=str(args.get("option") or "")))
        return out
    if name == "flow_gates":
        return _child_gates(session)
    if name == "flow_move":
        cwd, scope, authority = _where_gate(args)
        if authority != runtime.CALLER_PARENT:
            raise runtime.FlowError(
                "flow_move answers a child run's move/report request as its parent; this "
                "run is yours, so its request is not something you may grant. Present it "
                "to the user ('claunch cflow2 move --approve|--deny'), or answer a child's "
                "with scope=<child run>")
        out = runtime.resolve_move(
            str(args.get("decision") or ""), reason=args.get("reason"), by=session,
            cwd=cwd, scope=scope, caller=runtime.CALLER_PARENT,
        )
        req = out.get("move_request") or {}
        what = ("report of " if req.get("kind") == runtime.MOVE_KIND_REPORT
                else "move to ")
        _wake_driver(cwd, scope, PARENT_PICKED.format(
            parent=session or "its parent",
            what=f"{req.get('decision') or 'answered'}: {what}"
                 f"{req.get('label') or req.get('node') or ''}"))
        return out
    if name == "flow_request_child_move":
        return _request_child_move(args, session)
    if name == "flow_fork":
        cwd, scope = _where(args)
        return runtime.fork(str(args.get("group") or "").strip() or None,
                            args.get("with"), cwd=cwd, scope=scope)
    if name == "flow_call":
        cwd, scope = _where(args)
        return runtime.call(str(args.get("procedure") or ""),
                            str(args.get("node") or "").strip() or None,
                            args.get("with"), cwd=cwd, scope=scope,
                            mode=str(args.get("mode") or "").strip() or None)
    if name == "flow_delegate":
        # A 'session' delegation is submitted by a child session that stands
        # in its own directory (often its own worktree) under its own name:
        # it names the run's slot explicitly. The runtime checks it is that
        # delegation's assignee (or, for a subagent, the run's driver).
        cwd = str(args.get("cwd") or "").strip() or request_context.cwd()
        scope = _scope(args)
        did = str(args.get("delegation") or "").strip() or None
        submitting = any(args.get(k) is not None for k in ("outcome", "value", "receipt_path"))
        if not submitting:
            return runtime.delegate_brief(did, cwd=cwd, scope=scope, session=session,
                                          via=runtime.VIA_MCP)
        if not did:
            raise runtime.FlowError("submitting needs 'delegation'")
        return runtime.delegate_submit(did, args.get("outcome"), args.get("value"),
                                       args.get("receipt_path"), cwd=cwd, scope=scope,
                                       session=session, via=runtime.VIA_MCP)
    if name == "flow_approve":
        cwd, scope, authority = _where_gate(args)
        parent = authority == runtime.CALLER_PARENT
        option = str(args.get("option") or "").strip() or None
        out = runtime.approve(
            str(args.get("node") or "").strip() or None, decision=option,
            decline=bool(args.get("decline")), reason=args.get("reason"),
            caller=runtime.CALLER_PARENT if parent else runtime.CALLER_AGENT,
            by=session if parent else None, cwd=cwd, scope=scope)
        if parent and (out.get("answered") or {}).get("decision"):
            from . import asks as asks_mod

            answered = out.get("answered") or {}
            # The ask id index is how a responder finds a question by id
            # alone; this answer closes it, so the entry goes (`asks.
            # human_approve` drops the same one for a person's answer).
            if answered.get("ask"):
                asks_mod._index_drop(str(answered["ask"]))
            _wake_driver(cwd, scope, PARENT_PICKED.format(
                parent=session or "its parent", what=str(answered.get("decision"))))
        return out
    if name == "flow_extend":
        cwd, scope, authority = _where_gate(args)
        if authority != runtime.CALLER_AGENT:
            # The driver's own answer to its own limit: a parent that holds a
            # child's gate answers through flow_move, and this check reads the
            # run's own checkout (its cwd), which a parent does not own.
            raise runtime.FlowError(
                "flow_extend answers this run's own loop limit as its driver; a run "
                "that is not yours keeps the limit for its own session or a person "
                "('claunch cflow2 extend')")
        return runtime.self_extend_loop(
            str(args.get("node") or "").strip() or None,
            reason=args.get("reason"), cwd=cwd, scope=scope)
    if name == "flow_answer":
        from . import asks

        ask_id = str(args.get("ask_id") or "").strip()
        decision = str(args.get("decision") or "")
        if ask_id and not ask_id.startswith(asks.ID_PREFIX):
            # A cflow v1 ask id answered through this tool. The family is in
            # the id, so hand it to the v1 gate: otherwise the responder is
            # told a request that is open and waiting on it "moved past" it
            # (claunch-c3vq4 — the mirror of the v1 'answer' tool's case).
            from ..cflow import engine as v1_engine

            return v1_engine.answer_ask(ask_id, decision, args.get("reason"),
                                        by_session=session)
        return asks.answer_by_id(ask_id, decision, args.get("reason"),
                                 by_session=session)
    if name == "flow_ask_extend":
        from . import asks

        seconds = args.get("seconds")
        return asks.extend_by_id(str(args.get("ask_id") or "").strip(), args.get("reason"),
                                 None if seconds in (None, "") else seconds,
                                 by_session=session)
    if name == "flow_asks":
        from . import asks

        return {"session": session or None, "asks": asks.pending_for(session)}
    if name == "flow_landing_ack":
        cwd, scope = _where(args)
        return runtime.landing_ack(cwd=cwd, scope=scope, session=session,
                                   owner_run=str(args.get("owner_run") or ""),
                                   updates=args.get("updates"))
    if name == "flow_collection":
        cwd, scope = _where(args)
        action = str(args.get("action") or "list").strip()
        col = str(args.get("collection") or "").strip()
        if action == "list":
            view = runtime.collection_view(cwd, scope)
            if col:
                cols = view.get("collections") or {}
                if col not in cols:
                    raise runtime.FlowError(f"no collection {col!r} in this run "
                                            f"(declared: {', '.join(cols) or 'none'})")
                view["collections"] = {col: cols[col]}
            return view
        if action not in runtime.COLLECTION_OPS:
            raise runtime.FlowError(f"unknown action {action!r} (list, push, set, remove)")
        if not col:
            raise runtime.FlowError(f"{action} needs 'collection'")
        if action == "push" and not isinstance(args.get("item"), dict):
            raise runtime.FlowError("push needs 'item' (an object)")
        if action == "set" and not isinstance(args.get("fields"), dict):
            raise runtime.FlowError("set needs 'fields' (an object)")
        if action in ("set", "remove") and args.get("key") is None:
            raise runtime.FlowError(f"{action} needs 'key'")
        return runtime.collection_op(action, col, cwd=cwd, scope=scope,
                                     principal=runtime.PR_DRIVER, session=session,
                                     key=args.get("key"), item=args.get("item"),
                                     fields=args.get("fields"))
    if name == "flow_input":
        cwd, scope = _where(args)
        return runtime.set_input(str(args.get("name") or "").strip(), args.get("value"),
                                 session=session, cwd=cwd, scope=scope,
                                 catalog=_input_catalog())
    if name == "flow_request_move":
        cwd, scope = _where(args)
        by = session or runtime.CALLER_AGENT
        if args.get("cancel"):
            return runtime.cancel_move_request(by=by, cwd=cwd, scope=scope)
        node = str(args.get("node") or "").strip()
        if not node:
            raise runtime.FlowError("'node' is required (a force_target node's id or label, "
                                    "or with 'outcome' the active task's)")
        outcome = args.get("outcome")
        if outcome is not None:
            outcome = str(outcome).strip()
        return runtime.request_move(node, str(args.get("reason") or ""), by=by,
                                    cwd=cwd, scope=scope, outcome=outcome,
                                    value=args.get("value"))
    if name == "flow_nudge":
        return _nudge(args, session)
    if name == "flow_rule":
        cwd, scope = _where(args)
        return runtime.rule(str(args.get("name") or ""), cwd=cwd, scope=scope)
    raise runtime.FlowError(f"unknown tool {name!r}")


def _report_batch(args: dict) -> Optional[list]:
    """The steps a flow_report call carries (claunch-1uvx5.3), or ``None``
    for the single report every call made before: the call's own report
    (``node``/``outcome``/``value``/``text``, with its ``select``) first,
    then ``steps`` in order, flattened by :func:`runtime.batch_steps`."""
    sel, extra = args.get("select"), args.get("steps")
    if sel is None and (extra is None or extra == []):
        return None
    if extra is not None and not isinstance(extra, list):
        raise runtime.FlowError("'steps' must be a list of steps")
    head = {k: args[k] for k in ("node", "outcome", "value", "text", "select")
            if args.get(k) is not None}
    lead = [head] if (head or not extra) else []
    return runtime.batch_steps(lead + list(extra or []))


def _nudge(args: dict, session: str) -> Dict[str, Any]:
    """``flow_nudge``: ask the daemon to raise this session's own run (main
    or a side run) on the dashboard (``daemon/flow_nudge.py``). The daemon
    reads what the run owes a person from its files, v1 or v2 alike, and
    refuses when it owes nothing."""
    from .. import daemon_client
    from ..daemon import flow_nudge

    if not session:
        raise runtime.FlowError("flow_nudge works inside a managed claunch session "
                                "($CLAUNCH_SESSION is not set)")
    message = str(args.get("message") or "").strip()
    if not message:
        raise runtime.FlowError("'message' is required: what the person is asked to do")
    side = str(args.get("side") or "").strip()
    scope = store.side_scope(store.normalize_scope(None), side) if side else session
    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        raise runtime.FlowError(f"cannot reach the claunch daemon: "
                                f"{daemon_client.unreachable_reason(why)}")
    try:
        result = client.post("/api/flow-nudges", {
            "session": session, "cwd": request_context.cwd(), "scope": scope, "message": message,
        })
    except daemon_client.DaemonClientError as exc:
        raise runtime.FlowError(f"nudge not raised: {exc}") from None
    return flow_nudge.reply(result)


def _other_engine(payload: Dict[str, Any], cwd: str, scope: Any) -> Dict[str, Any]:
    """An idle ``flow_status`` names the session's live cflow v1 run instead
    of advising ``flow_start`` (claunch-9hq34)."""
    if not isinstance(payload, dict) or payload.get("status") != "idle":
        return payload
    from .. import cflow_engines

    other = cflow_engines.v1_live(cwd, cflow_engines.session_of(
        payload.get("scope") or scope or store.normalize_scope(None)))
    if other is None:
        return payload
    return {**payload, "other_engine": other, "note": cflow_engines.idle_note(other)}


def _start_failed(cwd: str, scope: str, session: str, workflow: str,
                  exc: BaseException) -> None:
    """A main-slot ``flow_start`` that raised (claunch-jlr6m): when the slot
    is left without a live run, write the failure where the daemon's
    kill-on-end reads it (:mod:`.start_failure`) and raise it on the
    dashboard as an error card. Best effort on both halves -- the caller
    re-raises the original error either way, so the agent still sees it."""
    from . import start_failure

    try:
        rec = start_failure.record(cwd, scope, workflow=workflow, error=exc,
                                   session=session,
                                   live_statuses=runtime.LIVE_STATUSES)
    except Exception:  # noqa: BLE001 -- the start's own error is what matters
        return
    if rec is None or not session:
        return
    from .. import daemon_client

    try:
        client = daemon_client.connect()
        client.post("/api/flow-nudges", {
            "session": session, "cwd": cwd, "scope": scope,
            "start_failure": True, "workflow": rec["workflow"],
            "message": rec["error"],
        })
    except Exception:  # noqa: BLE001 -- the file still holds the kill-on-end
        pass


def _start_side(side: str, args: dict, cwd: str, own: str, session: str) -> Dict[str, Any]:
    if args.get("scope") or args.get("cwd"):
        raise runtime.FlowError("a side run starts beside this session's own main run; "
                                "give 'side' without 'scope' or 'cwd'")
    if store.side_of(own):
        raise runtime.FlowError("a side run is started from the session's main run")
    for key in ("params", "inputs"):
        if args.get(key) is not None and not isinstance(args.get(key), dict):
            raise runtime.FlowError(f"'{key}' must be an object")
    runtime.authorize(cwd=cwd, scope=own, session=session)
    force = bool(args.get("force"))
    if force:
        runtime.authorize(cwd=cwd, scope=store.side_scope(own, side), session=session)
    return runtime.start_side(side, cwd=cwd, main=own,
                              workflow=str(args.get("workflow") or "").strip() or None,
                              params=args.get("params"), inputs=args.get("inputs"),
                              caps=runtime.resolve_caps(), force=force, driver=session,
                              caller=runtime.CALLER_AGENT)


def _errors() -> tuple:
    from . import expr, frontend

    return (runtime.FlowError, store.StoreError, frontend.FrontendError, ir.IRError,
            expr.ExprError)


SERVER = mcp_rpc.Server(
    name="cflow2",
    tools=tuple(TOOLS),
    dispatch=call_tool,
    errors=_errors(),
    instructions=AUTHORITY,
)
