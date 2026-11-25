"""Dump a client's LOCAL board into the board host's board (claunch-6hhbz.3).

A daemon that declares a board remote (``beads.remote.<board>``) stops reading
its own copy of that board: every call goes through the relay to the host. The
issues this machine managed locally before that switch are still in the local
database, and nothing carries them over. This module does, by hand, from the
Workspaces page.

The flow is two calls and both are here:

* :func:`preview` READS both boards and classifies every local issue. It
  writes nothing -- the dry run is the default, and the only thing the page
  shows before the user acts.
* :func:`apply` reads both boards AGAIN and writes what the user chose. It
  re-reads rather than trusting the preview because time passes between the
  two: an issue the server changed in between is refused for that issue
  (its revision moved) instead of being overwritten with a choice made
  against a version the user never saw.

The three kinds (:data:`KINDS`):

* ``missing`` -- the server has no issue with that id. Created under the same
  id, with the status the client has (bd serve takes ``status`` on create,
  closed included -- measured on 1.3.4, so no separate close step).
* ``same`` -- every compared field (:data:`FIELDS`) matches. No field write.
* ``conflict`` -- at least one compared field differs. The user picks
  ``client`` (the server's fields become the client's) or ``server`` (the
  server keeps its fields).

Comments and dependency edges are not compared and never make a conflict:
they are MERGED in every kind and under either choice (user decision 2,
m-8cc1856c) -- what the server lacks is added, nothing is removed.

Three rules came from the user and are not re-decided here (m-8cc1856c):
an issue is the same issue only when the id is the same AND both boards
carry the same prefix (``excluded`` otherwise); comments and edges are
merged; the local board is left as it is.

Writes go through :meth:`Board.br` and nothing else -- the call policy, the
relay's ``allow_writes`` gate and its actor stamping (``_with_actor``) all
apply. There is no other path to the host in this module.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .. import cli_beads

#: The fields a classification compares. Everything else (timestamps, the
#: author fields the relay overwrites, counts) is bookkeeping that differs
#: between any two copies and says nothing about the content.
FIELDS = ("title", "description", "status", "priority", "issue_type",
          "assignee", "labels", "notes")

KINDS = ("missing", "same", "conflict", "excluded")

#: Statuses that are not dumped. A tombstone is a deleted issue's marker; it
#: has no content to carry and bd refuses to create one.
SKIP_STATUSES = frozenset({"tombstone"})

#: What the dump puts in front of a comment it copies. The relay stamps the
#: comment's ``author`` with the CLIENT MACHINE's name (``_with_actor``), so
#: the original author and time would be lost without it.
HEADER_PREFIX = "[dumped from client: "
_HEADER_RE = re.compile(r"^\[dumped from client: [^\]\n]*\]\n?")

#: How many ids one ``show`` reads at a time.
SHOW_BATCH = 40


class DumpError(cli_beads.BeadsError):
    """The dump cannot start at all for this board (not a per-issue failure)."""


# --------------------------------------------------------------------------- #
# pure pieces
# --------------------------------------------------------------------------- #
def prefix_of(issue_id: str) -> str:
    """The board prefix an id was minted under: the part before the last ``-``.

    ``claunch-6hhbz.3`` -> ``claunch``; ``shelter-zero-ab1`` -> ``shelter-zero``.
    The hash after the last dash never holds a dash (children add ``.N``).
    """
    head, sep, _tail = str(issue_id or "").rpartition("-")
    return head if sep else ""


def normalize(row: Optional[dict]) -> dict:
    """The compared fields of one issue, in a form two boards agree on.

    Strings are stripped and ``None`` reads as ``""``; labels are a sorted
    set. A missing key reads as empty: bd leaves ``labels``/``assignee``/
    ``notes`` out of a row that has none (measured), and an absent key and an
    empty one are the same content.
    """
    row = row or {}
    out: dict = {}
    for field in FIELDS:
        value = row.get(field)
        if field == "labels":
            out[field] = sorted({str(x).strip() for x in (value or [])
                                 if str(x).strip()})
        elif field == "priority":
            out[field] = value if isinstance(value, int) else (
                int(value) if str(value or "").strip().lstrip("-").isdigit()
                else None)
        else:
            out[field] = "" if value is None else str(value).strip()
    return out


def field_diff(client: dict, server: dict) -> List[dict]:
    """``[{field, client, server}]`` for every compared field that differs."""
    a, b = normalize(client), normalize(server)
    return [{"field": f, "client": a[f], "server": b[f]}
            for f in FIELDS if a[f] != b[f]]


def edges_of(row: dict) -> Set[Tuple[str, str, str]]:
    """The edges ``row`` starts, as ``(issue_id, depends_on_id, type)``.

    Two shapes arrive for ``dependencies[]`` and both are read: a STORED edge
    (``issue_id``/``depends_on_id``/``type`` -- a list row) and a RESOLVED one
    (the other issue's row with ``dependency_type`` -- a ``show``/``get``).
    """
    own = str(row.get("id") or "")
    out: Set[Tuple[str, str, str]] = set()
    for dep in row.get("dependencies") or []:
        if not isinstance(dep, dict):
            continue
        if dep.get("depends_on_id"):
            frm = str(dep.get("issue_id") or own)
            to = str(dep["depends_on_id"])
            kind = str(dep.get("type") or dep.get("dependency_type") or "blocks")
        elif dep.get("id"):
            frm, to = own, str(dep["id"])
            kind = str(dep.get("dependency_type") or dep.get("type") or "blocks")
        else:
            continue
        if frm == own and to:
            out.add((frm, to, kind))
    return out


def comment_body(text: str) -> str:
    """A comment's text without the dump header, for the duplicate check."""
    return _HEADER_RE.sub("", str(text or ""), count=1).strip()


def comment_header(comment: dict) -> str:
    author = str(comment.get("author") or "?").replace("]", ")")
    when = str(comment.get("created_at") or "?").replace("]", ")")
    return f"{HEADER_PREFIX}{author} @ {when}]\n"


def comments_to_add(client: Sequence[dict], server: Sequence[dict]) -> List[str]:
    """The texts to add so the server holds every client comment once.

    The duplicate check is on the body without the header, so a comment the
    dump copied on an earlier run (which carries the header) and a comment
    that was already on both boards (which does not) are both seen as
    present. Two identical client comments go once.
    """
    have = {comment_body(c.get("text")) for c in server if isinstance(c, dict)}
    out: List[str] = []
    for c in client:
        if not isinstance(c, dict):
            continue
        body = comment_body(c.get("text"))
        if not body or body in have:
            continue
        have.add(body)
        out.append(comment_header(c) + body)
    return out


def protected(server: Optional[dict]) -> bool:
    """Whether the server's copy is live work another session holds.

    bd serve lets a status change through from any actor but refuses an
    assignee transfer away from a live owner (409 ``already_claimed``,
    measured), and ``force`` would cut that claim. Such a row is never
    included in the bulk 「모두 use client」, and ``client`` for it is applied
    only when the user picked it for that row by itself (parent review
    th-2a84e9 m-da67a188).
    """
    s = server or {}
    return (str(s.get("status") or "") == "in_progress"
            and bool(str(s.get("assignee") or "").strip()))


def depth(issue_id: str) -> int:
    """How many parents an id's name says it has (``a.1.2`` -> 2)."""
    return str(issue_id).count(".")


def classify(client_rows: Sequence[dict], server_rows: Dict[str, dict],
             server_prefixes: Set[str]) -> List[dict]:
    """One item per local issue: kind, diff, and what the merge would add.

    ``server_rows`` maps id -> the server's full row (only ids the server
    has). ``server_prefixes`` is every prefix the server board's ids carry;
    empty means the server board is empty and its prefix is not known, and
    then no client id is excluded for it -- bd refuses an id outside its
    configured prefix on create (400, measured), and that refusal is reported
    per issue.
    """
    items: List[dict] = []
    for row in sorted(client_rows, key=lambda r: (depth(r.get("id", "")),
                                                   str(r.get("id", "")))):
        iid = str(row.get("id") or "")
        if not iid:
            continue
        item: dict = {"id": iid, "title": str(row.get("title") or ""),
                      "client": normalize(row)}
        status = str(row.get("status") or "")
        if status in SKIP_STATUSES:
            item.update(kind="excluded", reason=f"status {status} is not dumped")
        elif server_prefixes and prefix_of(iid) not in server_prefixes:
            item.update(kind="excluded", reason=(
                f"prefix {prefix_of(iid)!r} is not the server board's "
                f"({', '.join(sorted(server_prefixes))}) — a different prefix "
                f"is not the same issue"))
        elif iid not in server_rows:
            item.update(kind="missing")
        else:
            server = server_rows[iid]
            diff = field_diff(row, server)
            item.update(kind="conflict" if diff else "same", diff=diff,
                        server=normalize(server),
                        revision=str(server.get("revision") or ""),
                        protected=protected(server))
        items.append(item)
    return items


def plan_edges(items: Sequence[dict], client_full: Dict[str, dict],
               server_full: Dict[str, dict]) -> None:
    """Fill ``edges_to_add`` / ``edges_skipped`` on every non-excluded item.

    An edge goes when the server lacks it AND its far end is on the server
    or is being created by this dump; one whose far end is neither is
    skipped with the reason, because bd would refuse it (and the far end
    being absent is the thing to tell the user).
    """
    landing = {i["id"] for i in items if i["kind"] == "missing"}
    for item in items:
        if item["kind"] == "excluded":
            continue
        mine = edges_of(client_full.get(item["id"], {"id": item["id"]}))
        have = edges_of(server_full.get(item["id"], {"id": item["id"]}))
        add, skipped = [], []
        for edge in sorted(mine - have):
            far = edge[1]
            if far in server_full or far in landing:
                add.append(list(edge))
            else:
                skipped.append({"edge": list(edge), "reason": (
                    f"{far} is not on the server and is not part of this dump")})
        item["edges_to_add"] = add
        item["edges_skipped"] = skipped


def summary(items: Sequence[dict]) -> dict:
    counts = {k: 0 for k in KINDS}
    for item in items:
        counts[item["kind"]] = counts.get(item["kind"], 0) + 1
    return counts


def create_argv(item: dict) -> List[str]:
    """``create`` for a ``missing`` item, every value bound with ``=``.

    ``=`` binding is what lets a value that starts with a dash reach the
    remote parser as a value (``RemoteBackend`` reads ``--flag=value``).
    ``priority`` is always sent: bd serve defaults it to 0 when it is left
    out (measured), which is not the client's value.
    """
    c = item["client"]
    argv = ["create", f"--title={c['title']}", f"--id={item['id']}",
            f"--type={c['issue_type'] or 'task'}"]
    if c["priority"] is not None:
        argv.append(f"--priority={c['priority']}")
    if c["status"]:
        argv.append(f"--status={c['status']}")
    for flag, field in (("--description", "description"),
                        ("--assignee", "assignee"), ("--notes", "notes")):
        if c[field]:
            argv.append(f"{flag}={c[field]}")
    if c["labels"]:
        argv.append("--labels=" + ",".join(c["labels"]))
    return argv


def update_argv(item: dict, *, force: bool) -> Optional[List[str]]:
    """``update`` that makes the server's fields the client's, or ``None``."""
    c, s = item["client"], item["server"]
    argv = ["update", item["id"]]
    for field, flag in (("title", "--title"), ("description", "--description"),
                        ("status", "--status"), ("issue_type", "--type"),
                        ("assignee", "--assignee"), ("notes", "--notes")):
        if c[field] != s[field]:
            argv.append(f"{flag}={c[field]}")
    if c["priority"] != s["priority"] and c["priority"] is not None:
        argv.append(f"--priority={c['priority']}")
    add = sorted(set(c["labels"]) - set(s["labels"]))
    drop = sorted(set(s["labels"]) - set(c["labels"]))
    if add:
        argv.append("--add-label=" + ",".join(add))
    if drop:
        argv.append("--remove-label=" + ",".join(drop))
    if len(argv) == 2:
        return None
    if force:
        argv.append("--force")
    return argv


# --------------------------------------------------------------------------- #
# reading the two boards
# --------------------------------------------------------------------------- #
def _rows(doc) -> List[dict]:
    if isinstance(doc, list):
        return [r for r in doc if isinstance(r, dict)]
    if isinstance(doc, dict):
        for key in ("issues", "items"):
            if isinstance(doc.get(key), list):
                return [r for r in doc[key] if isinstance(r, dict)]
        if doc.get("id"):
            return [doc]
    return []


async def _show_all(run, ids: Sequence[str]) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    ids = list(ids)
    for start in range(0, len(ids), SHOW_BATCH):
        chunk = ids[start:start + SHOW_BATCH]
        for row in _rows(await run(["show", *chunk])):
            if row.get("id"):
                out[str(row["id"])] = row
    return out


async def _comments(run, issue_id: str) -> List[dict]:
    return _rows(await run(["comments", issue_id]))


async def read_boards(board, root: Path) -> dict:
    """Both boards as the classification needs them.

    Local: ``list --all`` then ``show`` for full rows (``dependencies``) and
    ``comments <id>`` where ``comment_count`` says there are any (``show``
    carries no comments, measured). Server: ``list --all`` for which ids
    exist and their prefixes, ``show`` for the ids both boards have (that
    carries ``revision``), and ``comments <id>`` for those -- the host answers
    that from its CLI (``beads_relay.CLI_OPERATIONS``). A host that does not
    carry it yet is not a failure of the dump: ``comments_supported`` goes
    false and no comment is sent, which the page says.
    """
    async def local(args):
        return await board.br_local(root, args)

    async def remote(args):
        return await board.br(root, args)

    client_list = _rows(await local(["list", "--all", "--limit", "0"]))
    client_full = await _show_all(local, [r["id"] for r in client_list
                                          if r.get("id")])
    for row in client_list:
        client_full.setdefault(str(row["id"]), row)
    server_list = _rows(await remote(["list", "--all", "--limit", "0"]))
    server_ids = {str(r["id"]) for r in server_list if r.get("id")}
    both = sorted(server_ids & set(client_full))
    server_full = await _show_all(remote, both)
    for row in server_list:
        server_full.setdefault(str(row["id"]), row)

    client_comments: Dict[str, List[dict]] = {}
    for iid, row in client_full.items():
        count = row.get("comment_count")
        if count is None or count:
            client_comments[iid] = await _comments(local, iid)
    server_comments: Dict[str, List[dict]] = {}
    supported, why = True, ""
    for iid in both:
        if not client_comments.get(iid):
            continue
        if not server_full.get(iid, {}).get("comment_count", 1):
            server_comments[iid] = []
            continue
        try:
            server_comments[iid] = await _comments(remote, iid)
        except cli_beads.BeadsError as exc:
            supported, why = False, str(exc)
            break
    return {
        "client_list": client_list, "client_full": client_full,
        "server_full": server_full, "server_ids": server_ids,
        "server_prefixes": {prefix_of(i) for i in server_ids if prefix_of(i)},
        "client_comments": client_comments,
        "server_comments": server_comments,
        "comments_supported": supported, "comments_why": why,
    }


def build(read: dict) -> dict:
    """The preview document from :func:`read_boards`' answer. Pure."""
    server_rows = {i: read["server_full"][i] for i in read["server_ids"]
                   if i in read["server_full"]}
    items = classify(read["client_list"], server_rows, read["server_prefixes"])
    plan_edges(items, read["client_full"], read["server_full"])
    for item in items:
        if item["kind"] == "excluded":
            continue
        mine = read["client_comments"].get(item["id"], [])
        theirs = read["server_comments"].get(item["id"], [])
        if item["kind"] != "missing" and not read["comments_supported"]:
            item["comments_to_add"] = []
            item["comments_unknown"] = bool(mine)
        else:
            item["comments_to_add"] = comments_to_add(mine, theirs)
    return {
        "counts": summary(items),
        "items": items,
        "comments_supported": read["comments_supported"],
        "comments_why": read["comments_why"],
    }


async def preview(board, root: Path) -> dict:
    """Read both boards and classify; writes nothing."""
    return build(await read_boards(board, root))


# --------------------------------------------------------------------------- #
# applying
# --------------------------------------------------------------------------- #
def _result(item: dict, choice: Optional[str]) -> dict:
    return {"id": item["id"], "kind": item["kind"], "choice": choice,
            "done": [], "failed": None, "error": None, "skipped": None}


async def apply(board, root: Path, choices: Dict[str, str],
                revisions: Dict[str, str], force: Iterable[str] = ()) -> dict:
    """Write the dump: fields first (parents before children), then edges and
    comments. One issue is one unit -- a failed step stops THAT issue's
    remaining steps and the run goes on to the next issue. Nothing is undone:
    delete is not a board operation claunch calls, and the result says what
    landed.

    ``choices`` is ``{id: "client"|"server"}`` for conflicts; a conflict with
    no choice is skipped. ``revisions`` is the server revision each conflict
    had in the preview; a different one now skips that issue. ``force`` names
    the protected conflicts the user chose ``client`` for ONE BY ONE -- a
    protected row with ``client`` that is not in it is skipped, so the bulk
    button cannot cut a live claim even if the page sent the choice.
    """
    doc = build(await read_boards(board, root))
    forced = set(force or ())
    results: List[dict] = []
    alive: Set[str] = set()

    async def write(args):
        return await board.br(root, args)

    for item in doc["items"]:
        choice = choices.get(item["id"]) if item["kind"] == "conflict" else None
        res = _result(item, choice)
        results.append(res)
        kind = item["kind"]
        if kind == "excluded":
            res["skipped"] = item.get("reason") or "excluded"
            continue
        if kind == "missing":
            try:
                await write(create_argv(item))
                res["done"].append("create")
            except cli_beads.BeadsError as exc:
                res.update(failed="create", error=str(exc))
                continue
        elif kind == "conflict":
            if choice not in ("client", "server"):
                res["skipped"] = "no choice was made for this conflict"
                continue
            want = str(revisions.get(item["id"]) or "")
            if want and item.get("revision") and want != item["revision"]:
                res["skipped"] = ("changed on the server since the preview "
                                  "— preview again")
                continue
            if choice == "client":
                if item.get("protected") and item["id"] not in forced:
                    res["skipped"] = ("the server copy is in progress under "
                                      f"{item['server']['assignee']} — pick "
                                      f"use client for this row by itself")
                    continue
                argv = update_argv(item, force=item["id"] in forced)
                if argv is not None:
                    try:
                        await write(argv)
                        res["done"].append("update")
                    except cli_beads.BeadsError as exc:
                        res.update(failed="update", error=str(exc))
                        continue
        alive.add(item["id"])

    by_id = {r["id"]: r for r in results}
    for item in doc["items"]:
        res = by_id[item["id"]]
        if item["id"] not in alive:
            continue
        for edge in item.get("edges_to_add", []):
            far = edge[1]
            far_res = by_id.get(far)
            if far_res is not None and far not in alive and far_res["kind"] == "missing":
                res.setdefault("edges_skipped", []).append(
                    {"edge": edge, "reason": f"{far} was not created"})
                continue
            try:
                await write(["dep", "add", edge[0], edge[1], f"--type={edge[2]}"])
                res["done"].append("edge")
            except cli_beads.BeadsError as exc:
                res.update(failed="edge", error=str(exc))
                break
        if res["failed"]:
            continue
        for text in item.get("comments_to_add", []):
            try:
                await write(["comments", "add", item["id"], text])
                res["done"].append("comment")
            except cli_beads.BeadsError as exc:
                res.update(failed="comment", error=str(exc))
                break

    tally = {"written": 0, "unchanged": 0, "skipped": 0, "failed": 0}
    for res in results:
        if res["failed"]:
            tally["failed"] += 1
        elif res["skipped"]:
            tally["skipped"] += 1
        elif res["done"]:
            tally["written"] += 1
        else:
            tally["unchanged"] += 1
    return {"results": results, "tally": tally,
            "comments_supported": doc["comments_supported"],
            "comments_why": doc["comments_why"]}
