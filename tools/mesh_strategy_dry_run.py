#!/usr/bin/env python3
"""Report what the load-time ``member_edges`` -> link-strategy conversion would
keep for one mesh directory, without writing anything (claunch-noib2).

    uv run --no-sync python tools/mesh_strategy_dry_run.py <mesh dir> \
        [--sessions-db <sessions.db>] [--json]

``<mesh dir>`` holds ``mesh.json`` and ``log.jsonl`` (copy them out of
``<launcher home>/daemon/mesh/<name>/`` first; this tool only reads, but a
live daemon rewrites those files while it runs).

Without ``--sessions-db`` the numbers are what the daemon's own load does:
the session tree is not available at load, so pairs the default rule already
connects stay on the whitelist. With it, the lineage is rebuilt from the
sessions' ``def.parent`` (nearest enrolled ancestor; an empty parent with a
recorded spawner outside the roster is an orphan of that spawner) and the
pairs the default rule explains are counted as ``dropped_default`` -- the
number of exceptions the strategy really needs. Open the database read-only
or pass a copy (``sqlite3 .backup``).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Dict, Optional

from claude_launcher.daemon import mesh_strategy
from claude_launcher.daemon.mesh_strategy import MemberFacts


def _session_parents(db: Path) -> Dict[str, Optional[str]]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        out: Dict[str, Optional[str]] = {}
        for name, data in conn.execute("SELECT name, data FROM sessions"):
            try:
                sdef = (json.loads(data) or {}).get("def") or {}
            except ValueError:
                continue
            out[name] = sdef.get("parent") or None
        return out
    finally:
        conn.close()


def lineage_facts(members: dict, parents: Dict[str, Optional[str]]) -> Dict[str, MemberFacts]:
    by_session = {
        m.get("session"): h for h, m in members.items() if m.get("session")
    }
    facts: Dict[str, MemberFacts] = {}
    for handle, member in members.items():
        roles = tuple(member.get("roles") or [member.get("role") or ""])
        session = member.get("session")
        first = parents.get(session) if session else None
        parent, seen, cur = None, set(), first
        while cur and cur not in seen:
            seen.add(cur)
            if cur in by_session and by_session[cur] != handle:
                parent = by_session[cur]
                break
            if cur not in parents:
                break
            cur = parents.get(cur)
        orphan_of = first if (parent is None and first) else None
        facts[handle] = MemberFacts(parent=parent, orphan_of=orphan_of, roles=roles)
    return facts


def run(mesh_dir: Path, sessions_db: Optional[Path]) -> dict:
    doc = json.loads((mesh_dir / "mesh.json").read_text(encoding="utf-8"))
    members = doc.get("members") or {}
    edges = doc.get("member_edges") or {}
    used = mesh_strategy.used_pairs_from_log(mesh_dir / "log.jsonl")
    facts = None
    if sessions_db is not None:
        facts = lineage_facts(members, _session_parents(sessions_db))
    result = mesh_strategy.migrate_member_edges(
        {str(k): bool(v) for k, v in edges.items()},
        members=members,
        wire_requests=doc.get("wire_requests") or {},
        used=used,
        facts=None if facts is None else (lambda h: facts.get(h) or MemberFacts()),
    )
    out = {
        "mesh": doc.get("name"),
        "members": len(members),
        "member_edges": len(edges),
        "used_pairs_in_log": len(used),
        "already_strategy": isinstance(doc.get("link_strategy"), dict),
        "lineage": sessions_db is not None,
        **result.summary(),
    }
    if facts is not None:
        out["roots"] = sum(1 for f in facts.values() if not f.parent and not f.orphan_of)
        out["orphans"] = sum(1 for f in facts.values() if f.orphan_of)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("mesh_dir", type=Path)
    ap.add_argument("--sessions-db", type=Path)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    out = run(a.mesh_dir, a.sessions_db)
    if a.json:
        print(json.dumps(out, indent=2, sort_keys=True))
    else:
        for k, v in out.items():
            print(f"{k:>20}: {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
