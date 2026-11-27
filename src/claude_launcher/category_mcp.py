"""Agents read the workspace category tree and place sessions in it."""
from __future__ import annotations

from urllib.parse import quote, urlencode

from . import daemon_client, mcp_rpc
from claude_launcher import request_context


class CategoryMcpError(Exception):
    pass


_WORKSPACE = {"type": "string", "description": "registered workspace name; default: the current session's workspace"}
_ITEMS = {"type": "array", "description": "items to place; default: the session this job is about and its issue",
          "items": {"type": "object", "properties": {
              "kind": {"type": "string", "enum": ["session", "issue"]}, "ref": {"type": "string"}},
              "required": ["kind", "ref"]}}
#: What category_items returns by default (claunch-trh9f.15): this many items,
#: each placement reason cut to this many characters. ``total`` and ``omitted``
#: say what was left out; ``full=true`` returns everything.
ITEMS_DEFAULT = 20
REASON_BRIEF = 120


TOOLS = [
    {"name": "category_tree", "description":
     "The workspace's category tree: a keyword index of what sessions and issues are about "
     "(separate from the glossary). Returns every node (id, parent_id, label, aliases, path), "
     "the items placed in them (kind session|issue, ref, node_id) and pending proposals for "
     "new categories. The labels and aliases are the tree's vocabulary: reuse them.",
     "inputSchema": {"type": "object", "properties": {"workspace": _WORKSPACE}}},
    {"name": "category_search", "description":
     "Find category nodes by keyword: normalized spelling, aliases, substrings and character "
     "similarity (no embeddings). Use it before proposing a new category.",
     "inputSchema": {"type": "object", "properties": {
         "workspace": _WORKSPACE, "query": {"type": "string"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 100}}, "required": ["query"]}},
    {"name": "category_items", "description":
     "The sessions and issues placed in one category node (and, by default, the nodes below it), "
     f"newest placement first. The answer lists at most {ITEMS_DEFAULT} items ('total' is the whole "
     f"count, 'omitted' what was left out) and cuts each placement 'reason' to {REASON_BRIEF} characters; "
     "limit raises or lowers that cap and full=true returns every item with whole reasons.",
     "inputSchema": {"type": "object", "properties": {
         "workspace": _WORKSPACE, "node_id": {"type": "string"},
         "descendants": {"type": "boolean"},
         "limit": {"type": "integer", "minimum": 1, "description":
                   f"at most this many items (default {ITEMS_DEFAULT}; none with full=true)"},
         "full": {"type": "boolean", "description":
                  "every item with its whole reason (default false)"}}, "required": ["node_id"]}},
    {"name": "category_assign", "description":
     "Place items in the category tree: {node_id} puts them in an existing node (moving them "
     "from wherever they were; an item sits in one node). {new: {parent_id, label, aliases, "
     "description}, reason} creates a new category and places the items in it at once; pass "
     "proposal: true to file it for review on the Category page instead (until then the items "
     "wait in parent_id). An existing label or alias is refused with the node that owns it -- "
     "assign to that node. "
     "MERGE at registration: {fold: {label, nodes: [id...], parent_id?, aliases?, description?}, "
     "reason} absorbs the named nodes into one new category (their items and child categories "
     "move there, their labels become aliases) and places the items in it -- use it when this "
     "work belongs to subjects already split across several flat nodes. "
     "SPLIT at registration: {split: {parent_id?, parts: [{label, aliases?, description?, "
     "items?: [ref...]}]}, reason} makes several children of one parent and puts the items "
     "across them; at most one part may name no items, and that part takes whatever the "
     "others left. "
     "GROUP at registration: {group: {label, nodes: [id...], place?, parent_id?, aliases?, "
     "description?}, reason} puts two or more existing categories under one new parent "
     "(F -> (D, E)) and keeps them whole -- their items and children move with them -- then "
     "places the items at 'place' (one of those nodes or a node inside one; omitted: the new "
     "parent). Use it when sibling categories share a subject, so the level does not keep "
     "widening; fold is the call that dissolves them instead. The nodes must share one parent; "
     "categories from different parents are refused unless across: true, which pulls them out "
     "of their parents (a parent left empty is reported in 'emptied', not deleted). "
     "Without 'items' it places the session this job is about (and its issue). A request "
     "started from the session pane's 'Assign to tree' follows that pane's '제안으로 등록' "
     "checkbox instead of this argument.",
     "inputSchema": {"type": "object", "properties": {
         "node_id": {"type": "string"},
         "new": {"type": "object", "properties": {
             "parent_id": {"type": "string", "description": "existing node id; omit for a top-level category"},
             "label": {"type": "string"},
             "aliases": {"type": "array", "items": {"type": "string"}},
             "description": {"type": "string"}}, "required": ["label"]},
         "fold": {"type": "object", "description":
                  "merge existing categories into one new one at registration; the new category "
                  "lands under this work's closest common ancestor unless parent_id says otherwise",
                  "properties": {
                      "parent_id": {"type": "string", "description": "existing node id; omit to use the lowest common ancestor of the folded nodes"},
                      "label": {"type": "string"},
                      "aliases": {"type": "array", "items": {"type": "string"}},
                      "description": {"type": "string"},
                      "nodes": {"type": "array", "items": {"type": "string"},
                                "description": "ids of the existing categories to absorb"}},
                  "required": ["label", "nodes"]},
         "split": {"type": "object", "description":
                   "make several subcategories in one call and put this work's items across them",
                   "properties": {
                       "parent_id": {"type": "string", "description": "existing node id; omit for top-level children"},
                       "parts": {"type": "array", "items": {"type": "object", "properties": {
                           "label": {"type": "string"},
                           "aliases": {"type": "array", "items": {"type": "string"}},
                           "description": {"type": "string"},
                           "items": {"type": "array", "items": {"type": "string"},
                                     "description": "refs (session name or issue id) from this call's items; omit to take the rest"}},
                           "required": ["label"]}}},
                  "required": ["parts"]},
         "group": {"type": "object", "description":
                   "put existing categories under one new parent at registration, keeping them",
                   "properties": {
                       "parent_id": {"type": "string", "description": "existing node id; omit to use the lowest common parent of the grouped nodes"},
                       "label": {"type": "string"},
                       "aliases": {"type": "array", "items": {"type": "string"}},
                       "description": {"type": "string"},
                       "nodes": {"type": "array", "items": {"type": "string"},
                                 "description": "ids of two or more existing categories to put under the new one"},
                       "place": {"type": "string", "description": "node id for this call's items: one of nodes or inside one; omit for the new parent"},
                       "across": {"type": "boolean", "description": "accept nodes with different parents (default false: siblings only)"}},
                   "required": ["label", "nodes"]},
         "proposal": {"type": "boolean", "description":
                      "file a new category for a person to review instead of creating it now "
                      "(default false: create now)"},
         "reason": {"type": "string", "description": "why this category (required for a proposal)"},
         "items": _ITEMS}}},
]


def _client():
    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        raise CategoryMcpError(daemon_client.unreachable_reason(why))
    return client


def _brief_items(doc, limit, *, cut_reasons):
    """``doc`` with its items capped at ``limit`` (None: no cap) and, when
    ``cut_reasons``, each reason cut; ``details`` keeps the kept items only."""
    items = doc.get("items") if isinstance(doc, dict) else None
    if not isinstance(items, list):
        return doc
    kept = items if limit is None else items[:limit]
    cut = 0
    rows = []
    for it in kept:
        reason = it.get("reason") if isinstance(it, dict) else None
        if cut_reasons and isinstance(reason, str) and len(reason) > REASON_BRIEF:
            it = {**it, "reason": reason[:REASON_BRIEF] + "\u2026", "reason_chars": len(reason)}
            cut += 1
        rows.append(it)
    out = {**doc, "items": rows, "total": len(items)}
    details = doc.get("details")
    if isinstance(details, dict) and len(kept) < len(items):
        names = {f"{it.get('kind')}:{it.get('ref')}" for it in kept if isinstance(it, dict)}
        out["details"] = {k: v for k, v in details.items() if k in names}
    omitted = len(items) - len(kept)
    if omitted:
        out["omitted"] = omitted
    if omitted or cut:
        out["note"] = ((f"{omitted} item(s) left out of {len(items)}; " if omitted else "") +
                       (f"{cut} reason(s) cut to {REASON_BRIEF} characters; " if cut else "") +
                       "pass full=true for everything, or limit for a larger page")
    return out


def call_tool(name, args):
    if name not in {tool["name"] for tool in TOOLS}:
        raise CategoryMcpError(f"unknown tool {name!r}")
    args = args or {}
    client = _client()
    session = request_context.getenv("CLAUNCH_SESSION")
    if name == "category_assign":
        if not session:
            raise CategoryMcpError("category_assign needs a claunch session (CLAUNCH_SESSION)")
        body = {k: args[k] for k in ("node_id", "new", "fold", "split", "group", "proposal", "reason",
                                 "items")
                if args.get(k)}
        return client.post("/api/category/agent-assign", {**body, "session": session})
    selection = {"workspace": args["workspace"]} if args.get("workspace") else {"cwd": request_context.cwd()}
    # The registered session's cwd is authoritative for the default workspace.
    if session and not args.get("workspace"):
        selection = {"cwd": client.get("/api/sessions/" + quote(session, safe=""))["cwd"]}
    if name == "category_tree":
        return client.get("/api/category?" + urlencode(selection))
    if name == "category_search":
        return client.get("/api/category/search?" + urlencode({
            **selection, "q": args.get("query", ""), "limit": args.get("limit", 20)}))
    doc = client.get("/api/category/nodes/" + quote(str(args.get("node_id", "")), safe="")
                     + "/items?" + urlencode({**selection, "descendants": "0" if args.get("descendants") is False else "1"}))
    full = bool(args.get("full"))
    limit = args.get("limit")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        limit = None if full else ITEMS_DEFAULT
    return _brief_items(doc, limit, cut_reasons=not full)


SERVER = mcp_rpc.Server(name="claunch-category", tools=tuple(TOOLS), dispatch=call_tool,
                        errors=(CategoryMcpError, daemon_client.DaemonClientError))
