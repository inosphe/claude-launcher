"""Delete a work spec's issues from its board (claunch-0h6d4).

A spec's issues are the ones whose ``external_ref`` starts with
``spec:<name>:`` -- the epic (``spec:<name>:milestone``) and every issue the
import made under it. Closing them does not free the name:
:meth:`claude_launcher.workspec_import.DaemonBackend.find_issues` reads the
board with ``list --all`` and re-uses a closed issue whose ref matches, so a
second import of the same name creates nothing. Deleting them does.

Three steps, each its own function so the Fleet page, the CLI and the tests
share them:

- :func:`preview` reads the whole board once (``list --all --limit 0``),
  picks the set, and answers what deleting it would do: counts by status,
  the dependency edges it removes, the issues OUTSIDE the set that depend on
  one inside it, and the reasons it is refused. bd's own
  ``delete <ids> --dry-run`` is asked as well when nothing outside depends on
  the set (bd fails the dry run otherwise) and its numbers are reported
  beside ours.
- :func:`export` writes the set's full records (``show <ids>
  --include-comments``) to a JSON file before anything is deleted, under
  ``<daemon dir>/spec-deletions/`` (:func:`record_path`).
- :func:`execute` runs :func:`preview` again, refuses on the same reasons,
  checks the typed confirmation against the spec name, exports, and deletes
  with ``delete <ids> --force``. Never ``--cascade``: the id list is the set
  and nothing else (the board call policy refuses ``--cascade`` too,
  :data:`claude_launcher.cli_beads.BOARD_CALL_ALLOWED_FLAGS`).

Refusals (``preview()["refusals"]``, each ``{code, why, ids}``):

- ``in_progress`` -- an issue in the set is being worked.
- ``live_assignee`` -- an issue in the set is assigned to a session that is
  alive (``alive(name)`` answers it; the daemon asks its session manager).
- ``outside_dependents`` -- an issue outside the set depends on one inside.
  Deleting orphans it (bd removes the edge and rewrites its text references
  to ``[deleted:<id>]``). Refused unless ``allow_outside`` is given: that is
  the explicit confirmation the caller asks the person for.

The Fleet side of a deletion (pending milestone proposals, queue rows) is the
daemon's (:mod:`claude_launcher.daemon.fleet_api`); this module only touches
the board.
"""
from __future__ import annotations

import datetime as _dt
import json
import re
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

#: How many characters of ids one ``show`` or ``delete`` call carries. A
#: command line on Windows holds 32767 characters; this leaves room for the
#: interpreter path and flags in front. sz-m1's 229 ids (~22 characters
#: each) fit in one call.
CHUNK_CHARS = 20000

#: Directory under the daemon directory the exports go to.
RECORD_DIR = "spec-deletions"

STATUSES = ("open", "in_progress", "closed")


class SpecDeleteError(Exception):
    """A deletion that did not run. ``preview`` is the preview it was
    refused on, when there is one."""

    def __init__(self, message: str, preview: Optional[dict] = None) -> None:
        super().__init__(message)
        self.preview = preview


def prefix(name: str) -> str:
    """The external ref prefix every issue of spec ``name`` carries."""
    return f"spec:{name}:"


def _rows(data) -> List[dict]:
    if isinstance(data, dict):
        data = data.get("issues") or data.get("rows") or []
    return [r for r in data or [] if isinstance(r, dict)]


def _edges(row: dict) -> Iterable[tuple]:
    """``(issue, depends_on, type)`` for every dependency ``row`` records.
    bd's list rows carry ``dependencies`` as stored edges."""
    for d in row.get("dependencies") or []:
        if not isinstance(d, dict):
            continue
        src = str(d.get("issue_id") or row.get("id") or "")
        dst = str(d.get("depends_on_id") or d.get("id") or "")
        if src and dst:
            yield src, dst, str(d.get("type") or d.get("dependency_type") or "")


def _brief(row: dict) -> dict:
    return {"id": str(row.get("id") or ""), "title": str(row.get("title") or ""),
            "status": str(row.get("status") or ""),
            "assignee": str(row.get("assignee") or "")}


def preview(board, name: str, *, alive: Optional[Callable[[str], bool]] = None,
            allow_outside: bool = False, dry_run: bool = True) -> dict:
    """What deleting spec ``name``'s issues from ``board`` would do.

    ``board.run(args)`` is ``claunch beads <args> --json``
    (:class:`claude_launcher.milestone.CliBoard`). ``alive(session)`` answers
    whether a session is alive; without it no assignee is treated as alive.

    Answers ``{spec, epic, count, ids, by_status, dependencies, outside,
    issues, refusals, ok, dry_run}``. ``ok`` is ``count > 0`` and no
    refusal. ``outside`` lists ``{id, title, status, assignee, on}`` for each
    issue outside the set that depends on one inside (``on``: the ids it
    depends on). ``dry_run`` is bd's own answer (``would_delete`` and the
    rest), or ``{"error": ...}`` when bd refused the dry run, or ``None``
    when it was not asked.
    """
    name = str(name or "").strip()
    if not name:
        raise SpecDeleteError("a spec name is required")
    pre = prefix(name)
    board_rows = _rows(board.run(["list", "--all", "--limit", "0"]))
    members = [r for r in board_rows
               if str(r.get("external_ref") or "").startswith(pre)]
    ids = [str(r["id"]) for r in members if r.get("id")]
    inside = set(ids)

    by_status: Dict[str, int] = {s: 0 for s in STATUSES}
    for r in members:
        st = str(r.get("status") or "")
        by_status[st] = by_status.get(st, 0) + 1

    edges = set()
    outside: Dict[str, dict] = {}
    for r in board_rows:
        for src, dst, kind in _edges(r):
            if src in inside or dst in inside:
                edges.add((src, dst, kind))
            if src not in inside and dst in inside:
                row = outside.setdefault(src, {**_brief(r), "on": []})
                if dst not in row["on"]:
                    row["on"].append(dst)

    epic = next((str(r.get("id")) for r in members
                 if str(r.get("external_ref") or "") == f"{pre}milestone"), "")
    if not epic:
        epic = next((str(r.get("id")) for r in members
                     if r.get("issue_type") == "epic"), "")

    refusals: List[dict] = []
    working = [i for i, r in zip(ids, members) if r.get("status") == "in_progress"]
    if working:
        refusals.append({"code": "in_progress", "ids": working,
                         "why": f"진행 중(in_progress)인 이슈 {len(working)}개가 있다: "
                                + ", ".join(working[:10])
                                + (" …" if len(working) > 10 else "")})
    if alive is not None:
        held = []
        for r in members:
            who = str(r.get("assignee") or "").strip()
            if who and r.get("status") != "closed" and alive(who):
                held.append(f"{r['id']}({who})")
        if held:
            refusals.append({"code": "live_assignee",
                             "ids": [h.split("(", 1)[0] for h in held],
                             "why": f"살아 있는 세션이 assignee인 이슈 {len(held)}개가 있다: "
                                    + ", ".join(held[:10])
                                    + (" …" if len(held) > 10 else "")})
    if outside and not allow_outside:
        refusals.append({"code": "outside_dependents", "ids": sorted(outside),
                         "why": f"세트 밖 이슈 {len(outside)}개가 이 이슈들에 의존한다: "
                                + ", ".join(sorted(outside)[:10])
                                + " — 삭제하면 그 의존이 끊긴다(명시적 확인이 필요하다)"})

    # bd's dry run is asked with the whole set in one call: split over two,
    # each half's edges to the other read as dependents outside the set and
    # bd fails the dry run. A set too large for one command line is not
    # asked (``None``), and neither is one with outside dependents, which bd
    # refuses without --force.
    bd_answer = None
    batches = list(_chunks(ids))
    if dry_run and len(batches) == 1 and not outside:
        try:
            got = board.run(["delete", *batches[0], "--dry-run"])
        except Exception as exc:  # noqa: BLE001 -- bd's refusal is the answer
            bd_answer = {"error": str(exc)}
        else:
            bd_answer = {k: v for k, v in (got or {}).items()
                         if k.startswith("would_")} if isinstance(got, dict) else {}

    return {
        "spec": name, "epic": epic, "count": len(ids), "ids": ids,
        "by_status": by_status, "dependencies": len(edges),
        "outside": [outside[k] for k in sorted(outside)],
        "issues": [_brief(r) for r in members],
        "refusals": refusals, "ok": bool(ids) and not refusals,
        "dry_run": bd_answer,
    }


def _chunks(ids: List[str]) -> Iterable[List[str]]:
    """``ids`` in runs whose joined length stays under :data:`CHUNK_CHARS`."""
    run: List[str] = []
    size = 0
    for i in ids:
        if run and size + len(i) + 1 > CHUNK_CHARS:
            yield run
            run, size = [], 0
        run.append(i)
        size += len(i) + 1
    if run:
        yield run


def record_path(root: Path, board: str, name: str,
                now: Optional[_dt.datetime] = None) -> Path:
    """``<root>/spec-deletions/<board>-<spec>-<UTC stamp>.json``. Characters
    a file name cannot carry are replaced."""
    stamp = (now or _dt.datetime.now(_dt.timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    safe = lambda s: re.sub(r"[^A-Za-z0-9._-]+", "_", str(s or "")) or "_"  # noqa: E731
    return Path(root) / RECORD_DIR / f"{safe(board)}-{safe(name)}-{stamp}.json"


def export(board, plan: dict, path: Path, *, by: str = "",
           board_dir: str = "") -> Path:
    """Write the set's full records (``show <ids> --include-comments``) and
    the preview to ``path``. Raises when it cannot: nothing is deleted
    without the record."""
    records: List[dict] = []
    for chunk in _chunks(list(plan["ids"])):
        records.extend(_rows(board.run(["show", *chunk, "--include-comments"])))
    if len(records) < len(plan["ids"]):
        got = {str(r.get("id")) for r in records}
        missing = [i for i in plan["ids"] if i not in got]
        raise SpecDeleteError(f"could not read {len(missing)} issue(s) for the record: "
                              + ", ".join(missing[:10]))
    doc = {
        "spec": plan["spec"], "epic": plan["epic"], "board_dir": board_dir,
        "deleted_by": by,
        "at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "preview": {k: v for k, v in plan.items() if k != "issues"},
        "issues": records,
    }
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def execute(board, name: str, *, confirm: str, record: Path,
            alive: Optional[Callable[[str], bool]] = None,
            allow_outside: bool = False, by: str = "", board_dir: str = "") -> dict:
    """Delete spec ``name``'s issues. ``confirm`` must equal ``name`` (the
    person typed it). ``record`` is where :func:`export` writes first.

    Answers ``{spec, epic, deleted, count, record, remaining, preview}``;
    ``remaining`` lists ids still on the board afterwards (empty on
    success). Raises :class:`SpecDeleteError` when refused."""
    name = str(name or "").strip()
    if str(confirm or "").strip() != name or not name:
        raise SpecDeleteError(
            f"확인 문구가 명세 이름과 다르다 — 삭제하려면 '{name}' 를 그대로 입력한다")
    plan = preview(board, name, alive=alive, allow_outside=allow_outside, dry_run=False)
    if not plan["count"]:
        raise SpecDeleteError(f"보드에 external_ref '{prefix(name)}*' 인 이슈가 없다", plan)
    if plan["refusals"]:
        raise SpecDeleteError("; ".join(r["why"] for r in plan["refusals"]), plan)
    path = export(board, plan, record, by=by, board_dir=board_dir)
    deleted: List[str] = []
    for chunk in _chunks(plan["ids"]):
        got = board.run(["delete", *chunk, "--force"])
        if isinstance(got, dict):
            deleted.extend(str(i) for i in got.get("deleted") or [])
    left = {str(r.get("id")) for r in _rows(board.run(["list", "--all", "--limit", "0"]))
            if str(r.get("external_ref") or "").startswith(prefix(name))}
    return {"spec": name, "epic": plan["epic"], "deleted": deleted,
            "count": len(deleted), "record": str(path),
            "remaining": sorted(left), "preview": plan}
