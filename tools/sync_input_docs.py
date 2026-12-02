"""Generate the input-declaration table in ``docs/cflow-v2.md`` (claunch-az237.34).

The definitions under ``src/claude_launcher/workflows/v2/`` are the source for
a definition's ``inputs:`` facts; the document must not hold a second copy that
drifts. This tool rewrites the block between the two markers and nothing else,
so other sections of the document stay hand-edited::

    <!-- begin: generated input declarations (tools/sync_input_docs.py) -->
    ...
    <!-- end: generated input declarations -->

Usage (from the repository root)::

    uv run --no-sync python tools/sync_input_docs.py            # rewrite
    uv run --no-sync python tools/sync_input_docs.py --check    # exit 1 on drift
                                                                # or a duplicated heading

``--doc`` and ``--defs`` point at another document or definition directory
(the tests use temporary copies).
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

import yaml

BEGIN = "<!-- begin: generated input declarations (tools/sync_input_docs.py) -->"
END = "<!-- end: generated input declarations -->"
HEADING = "#### 정의별 시작 입력 선언 (yaml에서 생성)"

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DOC = ROOT / "docs" / "cflow-v2.md"
DEFAULT_DEFS = ROOT / "src" / "claude_launcher" / "workflows" / "v2"


def _cell(value: str) -> str:
    """One Markdown table cell: no line breaks, no cell separators."""
    return value.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ").strip()


def _type_cell(decl: Dict[str, Any]) -> str:
    typ = str(decl.get("type") or "string")
    choices = decl.get("choices")
    if typ == "enum" and isinstance(choices, list) and choices:
        return f"enum: {', '.join(str(c) for c in choices)}"
    return typ


def _default_cell(decl: Dict[str, Any]) -> str:
    if "default" not in decl or decl.get("default") is None:
        return "-"
    value = decl["default"]
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return f"`{value}`" if value else '""'
    if isinstance(value, list):
        return ", ".join(f"`{v}`" for v in value) or "-"
    return str(value)


def rows(defs: Path) -> List[List[str]]:
    """``[definition, input, type, required, default, set_by]`` for every
    definition that declares inputs, sorted by definition then declaration."""
    out: List[List[str]] = []
    for path in sorted(defs.glob("*.yaml")):
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:  # a broken file is not a table row
            raise SystemExit(f"{path}: {exc}") from None
        if not isinstance(doc, dict):
            continue
        decls = doc.get("inputs") or {}
        if not isinstance(decls, dict):
            continue
        for name, decl in decls.items():
            decl = decl if isinstance(decl, dict) else {}
            out.append([
                path.stem,
                str(name),
                _type_cell(decl),
                "true" if decl.get("required") else "",
                _default_cell(decl),
                ", ".join(str(x) for x in (decl.get("set_by") or [])) or "-",
            ])
    return out


def render(defs: Path = DEFAULT_DEFS) -> str:
    """The whole marked block, markers included.

    The block opens with the table. The section heading belongs to the
    document, hand-written above the markers; writing it here too put the same
    title twice in ``docs/cflow-v2.md`` (claunch-az237.34.1).
    """
    body = ["| 정의 | 입력 | type | required | default | set_by |",
            "|---|---|---|---|---|---|"]
    for row in rows(defs):
        body.append("| " + " | ".join(_cell(c) for c in row) + " |")
    return "\n".join([BEGIN, "", *body, END])


def heading_lines(text: str) -> int:
    """How many lines of ``text`` are the section heading, exactly.

    The heading is the document's own title. A line counts only when its
    stripped text is ``HEADING`` itself, so the same words inside a table cell
    or a prose line (which are not a line of their own) do not count.
    """
    return sum(1 for line in text.splitlines() if line.strip() == HEADING)


def replace_block(text: str, block: str) -> str:
    """``text`` with the marked block replaced. Exactly one block must exist:
    the generator owns no other part of the document."""
    start = text.find(BEGIN)
    if start < 0 or text.find(BEGIN, start + 1) >= 0:
        raise SystemExit(f"expected exactly one {BEGIN!r} marker in the document")
    end = text.find(END, start)
    if end < 0:
        raise SystemExit(f"the {BEGIN!r} marker has no {END!r} after it")
    return text[:start] + block + text[end + len(END):]


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--doc", default=str(DEFAULT_DOC))
    ap.add_argument("--defs", default=str(DEFAULT_DEFS))
    ap.add_argument("--check", action="store_true",
                    help="exit 1 when the document block differs from the definitions")
    args = ap.parse_args(argv)
    doc = Path(args.doc)
    text = doc.read_text(encoding="utf-8")
    block = render(Path(args.defs))
    updated = replace_block(text, block)
    duplicated = heading_lines(updated) > 1
    if args.check:
        if updated == text and not duplicated:
            print(f"{doc}: input declaration table is current")
            return 0
        if duplicated:
            print(f"{doc}: the section heading {HEADING!r} appears more than once"
                  " (keep the hand-written heading; the generated block writes none)",
                  file=sys.stderr)
        else:
            print(f"{doc}: input declaration table is stale (run tools/sync_input_docs.py)",
                  file=sys.stderr)
        return 1
    if duplicated:
        print(f"{doc}: the section heading {HEADING!r} appears more than once"
              " (keep the hand-written heading; the generated block writes none) —"
              " nothing was written",
              file=sys.stderr)
        return 1
    if updated != text:
        doc.write_text(updated, encoding="utf-8")
        print(f"{doc}: updated the input declaration table")
    else:
        print(f"{doc}: input declaration table is current")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
