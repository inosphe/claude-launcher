#!/usr/bin/env python3
"""Count one bd board's dependency edges three ways, by type (claunch-nw6b1).

    uv run --no-sync python tools/beads_edge_tally.py \
        --board <dir holding .beads> --serve http://127.0.0.1:<port> \
        [--source <issues.jsonl>] [--json]

The three counts the bd migration is checked by:

1. **db** -- the board's ``dependencies`` table, through ``bd sql`` (the
   database's own rows).
2. **scan** -- the same edges read the way the daemon reads them on bd:
   every listed row's id, in ``/v0/beads/dependencies`` requests of at most
   100 ids. *Every* row: no ``dependency_count`` filter, because bd counts
   ``blocks`` alone there and a filtered scan answered 133 of 1,012.
3. **source** -- the ``dependencies`` arrays of the JSONL the board was
   imported from, when ``--source`` is given.
4. **daemon** -- with ``--daemon-path``: the edges the daemon's own code
   answers, ``Board.edges()`` on the real ``LocalBackend`` with
   ``beads.bd_serve.<board>`` pointed at ``--serve``. ``br`` is replaced by a
   function that raises, so a run that fell back to the ``br`` path fails
   loudly instead of counting. db = daemon is the claim the shipped read
   path misses nothing (claunch-nw6b1 check 1).

db = scan is the claim that the bulk read misses nothing; source = db plus
the rejections the import printed is the claim the import lost nothing it
did not say it refused. Comparing the edge SETS, not only the counts, is
what makes the first claim checkable (two equal counts can hold different
edges).

This file exists because the first measurement of this kind (``edges=121``)
could not be reproduced once its script was deleted. Keep it; the test
``tests/test_beads_edge_tally.py`` pins that :func:`scan_ids` passes every
row.

Run it against an ISOLATED board only (``$CLAUNCH_SCRATCH``), never the live
one -- it reads, but the board under test should be the one you built.
"""
from __future__ import annotations

import argparse
import collections
import json
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, Iterable, List, Sequence, Tuple

#: bd's per-request limit on ``issue_id`` (bd 1.3.4: 101 is a 400).
BATCH = 100

Edge = Tuple[str, str, str]


def scan_ids(rows: Iterable[dict]) -> List[str]:
    """Every listed row's id, in listing order. No filter of any kind."""
    return [str(r["id"]) for r in rows if isinstance(r, dict) and r.get("id")]


def chunks(ids: Sequence[str], size: int = BATCH) -> List[List[str]]:
    return [list(ids[i:i + size]) for i in range(0, len(ids), size)]


def by_type(edges: Iterable[Edge]) -> Dict[str, int]:
    return dict(sorted(collections.Counter(t for _, _, t in edges).items()))


def source_edges(lines: Iterable[str]) -> List[Edge]:
    out: List[Edge] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        for dep in row.get("dependencies") or []:
            out.append((dep["issue_id"], dep["depends_on_id"],
                        dep.get("type") or dep.get("dependency_type") or ""))
    return out


def _get(base: str, path: str, query) -> dict:
    url = f"{base}{path}?{urllib.parse.urlencode(query, doseq=True)}"
    with urllib.request.urlopen(url, timeout=60) as resp:
        return json.loads(resp.read())


def list_rows(base: str) -> List[dict]:
    doc = _get(base, "/v0/beads/issues", {"all": "true", "limit": "0"})
    if doc.get("has_more"):
        raise SystemExit("listing answered has_more=true; this tool reads one page")
    return list(doc.get("items") or [])


def scan_edges(base: str, ids: Sequence[str]) -> Tuple[List[Edge], List[str], int]:
    edges: List[Edge] = []
    missing: List[str] = []
    requests = 0
    for chunk in chunks(ids):
        doc = _get(base, "/v0/beads/dependencies", [("issue_id", i) for i in chunk])
        requests += 1
        for e in doc.get("items") or []:
            edges.append((e["issue_id"], e["depends_on_id"], e["type"]))
        missing += doc.get("missing") or []
    return edges, missing, requests


def db_edges(board: str) -> List[Edge]:
    out = subprocess.run(
        ["bd", "sql", "--json",
         "select issue_id, depends_on_issue_id, type from dependencies"],
        cwd=board, capture_output=True, text=True, check=True,
    ).stdout
    return [(r["issue_id"], r["depends_on_issue_id"], r["type"])
            for r in json.loads(out)]


def daemon_edges(board: str, rows: Sequence[dict], serve: str) -> List[Edge]:
    """Edges through ``Board.edges`` on the production LocalBackend."""
    import asyncio
    from pathlib import Path

    from claude_launcher.daemon import beads as beads_mod

    root = Path(board)
    b = beads_mod.Board(None, root_for=lambda cwd: root,
                        remote_for=lambda name: None,
                        bd_serve_for=lambda name: serve)

    async def no_br(*a, **kw):
        raise SystemExit(f"the daemon path fell back to br: {a[1:]}")

    b.br = no_br
    if b._local_bulk_read(root, "dependencies") is None:
        raise SystemExit("the daemon path does not take the bulk read")
    out = asyncio.run(b.edges(root, list(rows)))
    return [(e["from"], e["to"], e["type"]) for e in out]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--board", required=True)
    ap.add_argument("--serve", required=True, help="bd serve base URL")
    ap.add_argument("--source")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--daemon-path", action="store_true",
                    help="also count through Board.edges on the real LocalBackend")
    a = ap.parse_args(argv)

    rows = list_rows(a.serve.rstrip("/"))
    ids = scan_ids(rows)
    scan, missing, requests = scan_edges(a.serve.rstrip("/"), ids)
    db = db_edges(a.board)
    report = {
        "rows": len(rows),
        "scan": {"total": len(scan), "by_type": by_type(scan),
                 "requests": requests, "missing": len(missing)},
        "db": {"total": len(db), "by_type": by_type(db)},
        "db_equals_scan": set(db) == set(scan) and len(db) == len(scan),
        "db_minus_scan": sorted(set(db) - set(scan))[:20],
        "scan_minus_db": sorted(set(scan) - set(db))[:20],
    }
    ok = report["db_equals_scan"]
    if a.daemon_path:
        dmn = daemon_edges(a.board, rows, a.serve.rstrip("/"))
        report["daemon"] = {"total": len(dmn), "by_type": by_type(dmn)}
        report["db_equals_daemon"] = set(db) == set(dmn) and len(db) == len(dmn)
        report["db_minus_daemon"] = sorted(set(db) - set(dmn))[:20]
        ok = ok and report["db_equals_daemon"]
    if a.source:
        with open(a.source, encoding="utf-8") as fh:
            src = source_edges(fh)
        report["source"] = {"total": len(src), "by_type": by_type(src)}
        report["source_minus_db"] = sorted(set(src) - set(db))
    if a.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for k, v in report.items():
            print(f"{k}: {v}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
