"""Every in-tree read of the session list names its ``state`` (claunch-0ephi.9).

``GET /api/sessions`` defaults to ``state=current`` now (archived rows left
out). A caller that relied on the old default -- every record -- would not
fail: it would quietly get fewer rows, and the difference would surface as a
screen missing a session. So each caller names what it means, and this file
holds both halves:

* the scan: no in-tree call to the list endpoint leaves ``state`` out;
* the table: each caller's state is the one its own docstring argues for
  (``all`` where the caller reads archived records, ``current`` where it
  judges a live place, ``active`` where only running sessions will do).

A new caller that changes the list is expected to add its line here.

The mega thread picker left this table in claunch-e303z.2: it reads
``/api/megathreads/candidates`` by status chip, and that route reads the
rail's partition per chip (``megathread_api.CANDIDATE_STATES``, held by
``tests/test_megathread_candidates.py``).
"""

from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "claude_launcher"

#: A string literal that IS the list endpoint: ``"/api/sessions"`` or
#: ``"/api/sessions?..."``. A single-session path (``/api/sessions/<name>``)
#: and a computed query (``f"/api/sessions{query}"``) are not matched.
_LIST_LITERAL = re.compile(r"""["'`](/api/sessions(?:\?[^"'`]*)?)["'`]""")

#: The call shapes this file knows. Anything else that merely mentions the
#: path (the cache-invalidation table in ``daemon/shared_reads.py``, a create
#: POST, a clear DELETE) is not a list read.
_CALL = re.compile(r"(?:\bapi|\bapiGet|\bclient\.get|\bself\.c\.get|\b_get|\brequest)\s*\(")
#: A module constant naming the read (``ROSTER_PATH = "/api/sessions?..."``),
#: which is how the two occupancy clients spell it.
_ASSIGN = re.compile(r"^\s*[A-Z][A-Z0-9_]*\s*=")
_WRITE = re.compile(r"\.post\(|\.delete\(|method\s*:\s*[\"'](?:POST|DELETE)[\"']")

#: caller (repo-relative) -> the state it names, and why that one.
EXPECTED = {
    "cli_sessions.py": ("active", "_cmd_attach reads the running sessions"),
    "cli_worktree.py": ("all", "an archived record's checkout can still be on disk"),
    "wizard.py": ("all", "the picker shows exited and archived sessions"),
    "workspace_check.py": ("current", "archived rows carry no work_cwd, exited ones do"),
    "cflow/checkout.py": ("current", "archived rows carry no work_cwd, exited ones do"),
}


def _list_reads():
    """``(relative path, literal, line)`` for every in-tree list read."""
    found = []
    for path in sorted(SRC.rglob("*")):
        if path.suffix not in (".py", ".js") or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if _WRITE.search(line):
                continue
            if not (_CALL.search(line) or _ASSIGN.search(line)):
                continue
            for match in _LIST_LITERAL.finditer(line):
                found.append((path.relative_to(SRC).as_posix(), match.group(1), number))
    return found


def test_no_in_tree_list_read_leaves_state_out():
    missing = [f"{path}:{number}: {literal}"
               for path, literal, number in _list_reads()
               if "state=" not in literal]
    assert missing == []


def test_each_caller_names_the_state_its_own_reason_asks_for():
    by_path = {}
    for path, literal, _number in _list_reads():
        by_path.setdefault(path, set()).add(literal)
    # Other pages read the list too (chart/hive ask for the archived
    # partition, sim and profile-usage for the live one). The scan above
    # holds that they all name a state; this table pins the eight the
    # default-state change had to reason about.
    assert set(EXPECTED) <= set(by_path), sorted(set(EXPECTED) - set(by_path))
    for path, (state, why) in EXPECTED.items():
        literals = by_path[path]
        # One caller may read twice (the CLI's count-only read shares the
        # same query builder); every literal here must name the same state.
        assert all(f"state={state}" in literal for literal in literals), (path, why, literals)
