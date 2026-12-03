"""MCP tools for session wrap-up drafts (claunch-ar8jn).

Thin clients of the daemon's ``/api/wrapup`` routes. A session files a
glossary term, a category placement, a knowledge record or a retrospective
as a draft; the user edits, discards or confirms it in the session's wrap-up
pane, and only a confirm writes it into the workspace store. A session
cannot confirm -- except that a category placement or a retrospective filed
with ``auto`` is confirmed by the daemon at once (claunch-lmnlv,
claunch-vgzxn).
"""

from __future__ import annotations

import json
import urllib.parse

from . import daemon_client, mcp_rpc
from claude_launcher import request_context

_ID = {"id": {"type": "string", "description": "draft id (wd-xxxxxxxx)"}}
_REV = {"revision": {"type": "integer", "description": "the draft's revision as you last read it"}}
_PAYLOAD = {
    "type": "object",
    "description": "the entry, shaped as the matching direct tool's arguments: "
                   "glossary = glossary_suggest {term, definition, aliases?, source?}; "
                   "knowledge = knowledge_record {kind, title, body, tags?, refs?, source?, supersedes?}; "
                   "category = category_assign {node_id | new | fold | split | group, items?, reason?} "
                   "(items default to this session and its issue); "
                   "retrospection = {title, body (markdown), trigger? run|manual, run?, workflow?, issue?, "
                   "problems?, proposals?, tags?, form? full|quiet, findings? [{node, problem, evidence, "
                   "change, priority P2|P3|P4}] (at most 10)} -- the run's facts and signals are filled "
                   "by the daemon from the run's journal; do not type them",
}

TOOLS = [
    {"name": "wrapup_draft",
     "description": "File a wrap-up draft for the user to confirm: a glossary term, a category placement, "
                    "a knowledge record or a session retrospective. Nothing reaches the workspace store until "
                    "the user confirms it in your wrap-up pane; what the user does to it (edit, delete, "
                    "confirm) arrives as a \"[claunch wrapup]\" block. A category placement or a "
                    "retrospection filed with auto=true "
                    "is confirmed by the daemon at once, without the user (the reply's draft.status says "
                    "confirmed, or failed and why). Returns the draft (id, revision, status).",
     "inputSchema": {"type": "object", "properties": {
         "kind": {"type": "string", "enum": ["glossary", "category", "knowledge", "retrospection"]},
         "payload": _PAYLOAD,
         "reason": {"type": "string", "description": "one line for the user: why this entry"},
         "auto": {"type": "boolean",
                  "description": "category and retrospection only: confirm it at once, without the user "
                                 "(default false). Give the value your instructions name (a run's "
                                 "retrospection_auto_record, the category-refresh step of improv-worker-v2); "
                                 "refused for glossary and knowledge"},
     }, "required": ["kind", "payload"]}},
    {"name": "wrapup_update",
     "description": "Rewrite one of your drafts while it waits on the user (draft or failed). "
                    "Give the whole payload.",
     "inputSchema": {"type": "object", "properties": {
         **_ID, **_REV, "payload": _PAYLOAD, "reason": {"type": "string"},
     }, "required": ["id", "revision"]}},
    {"name": "wrapup_withdraw",
     "description": "Withdraw one of your drafts (filed by mistake, or no longer true).",
     "inputSchema": {"type": "object", "properties": {**_ID, **_REV}, "required": ["id", "revision"]}},
    {"name": "wrapup_list",
     "description": "Your wrap-up drafts with status (draft, applying, confirmed, failed, discarded), "
                    "revision and, for a failed one, why its store refused it. Each draft is listed by its "
                    "title (the glossary term, the knowledge or retrospection title, the category label or "
                    "the path it was placed at); full=true returns each draft's whole payload.",
     "inputSchema": {"type": "object", "properties": {
         "settled": {"type": "boolean", "description": "include confirmed and discarded drafts (default false)"},
         "full": {"type": "boolean", "description": "each draft's whole record (payload, reason, applied) "
                                                    "instead of its title (default false)"},
     }}},
]


class WrapupMcpError(Exception):
    pass


def _client():
    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        raise WrapupMcpError(f"cannot reach the claunch daemon: {daemon_client.unreachable_reason(why)}")
    return client


def _session() -> str:
    session = request_context.getenv("CLAUNCH_SESSION")
    if not session:
        raise WrapupMcpError("no $CLAUNCH_SESSION -- wrap-up drafts only work inside a managed claunch session")
    return session


def _did(args: dict) -> str:
    did = str(args.get("id") or "")
    if not did:
        raise WrapupMcpError("id is required")
    return urllib.parse.quote(did, safe="")


def call_tool(name: str, args: dict) -> dict:
    me = _session()
    c = _client()
    try:
        return _call(c, me, name, args)
    except daemon_client.DaemonClientError as exc:
        if name in ("wrapup_update", "wrapup_withdraw") and "revision" in str(exc):
            current = _current(c, me, str(args.get("id") or ""))
            if current is not None:
                raise WrapupMcpError(f"{exc}\ncurrent: {json.dumps(current, ensure_ascii=False)}") from exc
        raise


def _current(c, me: str, did: str):
    try:
        doc = c.get("/api/wrapup?" + urllib.parse.urlencode({"session": me, "caller": me, "settled": "1"}))
    except daemon_client.DaemonClientError:
        return None
    return next((d for d in doc.get("drafts") or [] if d.get("id") == did), None)


def _title(d: dict) -> str:
    """A draft named in a line: what the person would call it in the pane."""
    p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
    kind = d.get("kind")
    if kind == "glossary":
        return str(p.get("term") or "")
    if kind == "category":
        path = (d.get("applied") or {}).get("path") if isinstance(d.get("applied"), dict) else None
        if path:
            return "/".join(str(x) for x in path)
        for key in ("new", "fold", "group"):
            if isinstance(p.get(key), dict) and p[key].get("label"):
                return f"{key}: {p[key]['label']}"
        if isinstance(p.get("split"), dict):
            return "split: " + ", ".join(str(x.get("label")) for x in p["split"].get("parts") or []
                                         if isinstance(x, dict))
        return str(p.get("node_id") or "")
    return str(p.get("title") or "")


def _brief_draft(d):
    """A draft as wrapup_list names it by default (claunch-2ybw3.5): enough to
    find it, update it (id, revision) and see where it stands."""
    if not isinstance(d, dict):
        return d
    out = {k: d[k] for k in ("id", "kind", "status", "revision", "settled_by", "author")
           if d.get(k) not in (None, "")}
    out["title"] = _title(d)
    applied = d.get("applied")
    if isinstance(applied, dict):
        # where a confirmed draft was written: a knowledge record's id is what
        # a later record's ``supersedes`` names
        kept = {k: applied[k] for k in ("id", "node_id") if applied.get(k)}
        if kept:
            out["applied"] = kept
    if d.get("error"):
        out["error"] = d["error"]
    return out


def _call(c, me: str, name: str, args: dict) -> dict:
    if name == "wrapup_list":
        # ``caller``: the daemon answers with the drafts this session owns,
        # which for a quick-fork are its origin's (claunch-az237.3).
        # ``session`` is kept for a daemon that predates ``caller``.
        q = {"session": me, "caller": me, "settled": "1" if args.get("settled") else "0"}
        doc = c.get("/api/wrapup?" + urllib.parse.urlencode(q))
        if args.get("full") or not isinstance(doc, dict) or not isinstance(doc.get("drafts"), list):
            return doc
        return {**doc, "drafts": [_brief_draft(d) for d in doc["drafts"]]}
    if name == "wrapup_draft":
        body = {k: args[k] for k in ("kind", "payload", "reason", "auto") if k in args}
        return c.post("/api/wrapup", {**body, "session": me})
    if name == "wrapup_update":
        body = {k: args[k] for k in ("revision", "payload", "reason") if k in args}
        return c.post(f"/api/wrapup/{_did(args)}", {**body, "session": me})
    if name == "wrapup_withdraw":
        return c.post(f"/api/wrapup/{_did(args)}/discard", {"revision": args.get("revision"), "session": me})
    raise WrapupMcpError(f"unknown tool {name!r}")


SERVER = mcp_rpc.Server(
    name="claunch-wrapup",
    tools=tuple(TOOLS),
    dispatch=call_tool,
    errors=(WrapupMcpError, daemon_client.DaemonClientError),
)
