"""MCP interface for this session's bounded artifact cleanup."""
from __future__ import annotations

from . import daemon_client, mcp_rpc
from claude_launcher import request_context


#: A list inside an item's ``run`` longer than this is answered by its length
#: (claunch-trh9f.15): one run's selected test files were 12,000 characters.
LIST_BRIEF = 10

TOOLS = [{
    "name": "artifact_cleanup",
    "description": (
        "Plan or execute deletion of this session's completed test artifacts. "
        "Omit plan_id for a read-only plan; inspect its exact paths, evidence and "
        "pending reasons before submitting that plan_id to delete ready items. "
        "Plans expire after ten minutes and are revalidated before deletion. "
        "No arbitrary paths, commands, other sessions, force removal or ref "
        "deletion are accepted. Unknown, changed or incomplete artifacts, and "
        "artifacts that are links themselves, are kept as cleanup_pending; a link "
        "inside an artifact is unlinked, never followed. Execution requires an idle measurement "
        "window and writes a durable receipt. When that window is busy the apply is "
        "scheduled instead and the daemon runs it once the window frees up -- report "
        "status 'scheduled' as the outcome and do not re-plan; 'already': true there means "
        "a schedule was standing before this call. A plan whose response carries "
        "'scheduled' means this session already has a cleanup waiting, so do not submit "
        "that plan_id. Any other denial must "
        "be reported, not retried through shell commands or another tool. An item's "
        "'run' names the test run that produced it; a list in it longer than "
        f"{LIST_BRIEF} entries (the selected test files) is answered as '<name>_count', "
        "and full=true returns the lists."
    ),
    "inputSchema": {"type": "object", "additionalProperties": False,
                    "properties": {"plan_id": {"type": "string"},
                                   "full": {"type": "boolean", "description":
                                            "the whole run records, lists included (default false)"}}},
}]


class CleanupMcpError(ValueError):
    pass


def _brief_run(run):
    out = {}
    for key, value in run.items():
        if isinstance(value, list) and len(value) > LIST_BRIEF:
            out[key + "_count"] = len(value)
        else:
            out[key] = value
    return out


def _brief_plan(doc):
    """A plan or apply answer with the long lists of each item's ``run`` named
    by their length. Path, status, bytes, files, reason and the run's other
    fields (tree, kind, seconds) stay: they are what a plan is read for."""
    items = doc.get("items") if isinstance(doc, dict) else None
    if not isinstance(items, list):
        return doc
    return {**doc, "items": [{**i, "run": _brief_run(i["run"])} if isinstance(i, dict) and isinstance(i.get("run"), dict)
                             else i for i in items]}


def call_tool(name, args):
    if name != "artifact_cleanup" or set(args) - {"plan_id", "full"}:
        raise CleanupMcpError("only artifact_cleanup with optional plan_id and full is accepted")
    session = request_context.getenv("CLAUNCH_SESSION")
    if not session:
        raise CleanupMcpError("artifact_cleanup requires $CLAUNCH_SESSION")
    body = {"session": session}
    if "plan_id" in args:
        if not isinstance(args["plan_id"], str) or not args["plan_id"]:
            raise CleanupMcpError("plan_id must be a nonempty string")
        body["plan_id"] = args["plan_id"]
    client, why = daemon_client.connect_with_diagnosis()
    if client is None:
        raise CleanupMcpError(daemon_client.unreachable_reason(why))
    doc = client.post("/api/artifact-cleanup", body, timeout=120)
    return doc if args.get("full") is True else _brief_plan(doc)


SERVER = mcp_rpc.Server(name="claunch-artifact-cleanup", tools=tuple(TOOLS),
                        dispatch=call_tool,
                        errors=(CleanupMcpError, daemon_client.DaemonClientError))
