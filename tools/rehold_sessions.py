"""Put session records back on hold in the registry, with the daemon stopped.

A record the previous daemon left running is relaunched at the next boot.
When the run was itself a mistake -- on 2026-11-19 one agent's broadcast woke
185 held sessions and the machine ran out of memory (claunch-gaz90) -- the
boot would bring every one of them back. This marks the named records held
again, the state they were in before the wake: the next boot keeps them as
held records (exited, conversation kept, woken by a viewer or a message) and
starts nothing.

Per named row of ``<launcher home>/daemon/sessions.db``: ``held_at`` set
(kept when present), ``was_running`` / ``was_busy`` off, ``delayed_at`` and
``failed_at`` cleared (a delayed record is relaunched by the restore queue),
``exited_at`` set when empty. An archived record is left as it is.

It refuses while a daemon holds the singleton lock: a running daemon writes
the registry from memory and would overwrite the change. A copy of the
database is written first (``--backup``, default beside the database).

    uv run --no-sync python tools/rehold_sessions.py --names-file NAMES [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List


def rehold_entry(entry: dict, stamp: str) -> bool:
    """Mark one registry entry held. Returns whether it changed."""
    if entry.get("archived_at"):
        return False
    before = json.dumps(entry, sort_keys=True)
    entry["held_at"] = entry.get("held_at") or stamp
    entry["was_running"] = False
    entry["was_busy"] = False
    entry["delayed_at"] = None
    entry["failed_at"] = None
    entry["exited_at"] = entry.get("exited_at") or stamp
    return json.dumps(entry, sort_keys=True) != before


def rehold(db_path: Path, names: Iterable[str], *, dry_run: bool = False) -> Dict[str, List[str]]:
    """Apply :func:`rehold_entry` to the named rows in one transaction."""
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    out: Dict[str, List[str]] = {"changed": [], "unchanged": [], "archived": [], "missing": []}
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        with conn:
            for name in names:
                row = conn.execute("SELECT data FROM sessions WHERE name=?", (name,)).fetchone()
                if row is None:
                    out["missing"].append(name)
                    continue
                entry = json.loads(row[0])
                if entry.get("archived_at"):
                    out["archived"].append(name)
                    continue
                if not rehold_entry(entry, stamp):
                    out["unchanged"].append(name)
                    continue
                out["changed"].append(name)
                if not dry_run:
                    conn.execute(
                        "UPDATE sessions SET data=? WHERE name=?",
                        (json.dumps(entry, ensure_ascii=False), name),
                    )
    finally:
        conn.close()
    return out


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--names-file", required=True, help="one session name per line")
    parser.add_argument("--db", help="registry path (default: this instance's sessions.db)")
    parser.add_argument("--backup", help="where to copy the registry first")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    from claude_launcher.daemon import paths, runtime_state

    if not runtime_state.lock_is_free():
        print("refused: a daemon is running (it would overwrite the registry); "
              "stop it first", file=sys.stderr)
        return 2
    db_path = Path(args.db) if args.db else paths.sessions_db()
    names = [line.strip() for line in Path(args.names_file).read_text().splitlines()
             if line.strip() and not line.startswith("#")]
    if not args.dry_run:
        backup = Path(args.backup) if args.backup else db_path.with_name(
            db_path.name + ".before-rehold-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
        src = sqlite3.connect(str(db_path))
        dst = sqlite3.connect(str(backup))
        with dst:
            src.backup(dst)
        src.close()
        dst.close()
        print(f"backup: {backup}")
    result = rehold(db_path, names, dry_run=args.dry_run)
    for key in ("changed", "unchanged", "archived", "missing"):
        print(f"{key}: {len(result[key])}" + (f" ({', '.join(result[key])})"
                                               if result[key] and key != "changed" else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
