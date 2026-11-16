#!/usr/bin/env python3
"""Keep a tile's copy of the session-header CSS in step with the original.

The session header (`#term-header` in index.html) is mounted more than once
since a canvas tile took it (contract `claunch-canvas-view-mode-e6w1s` 4절
단계 A). An `id` may appear once per document, so only the session screen's
copy keeps the `term-*` ids; every other copy carries `data-sh="term-x"`
instead (web/static/session-header.js). The header's look is written against
those ids, so a copy with no ids matches none of it.

This tool derives the copy's rules from the id rules, so there is one text and
it is the id rule. It scans `style.css` for every style rule whose selector
reaches `#term-header` or one of the header's control ids and appends a block
at the end of the file with the same rules, selector for selector, rewritten:

    #term-header  ->  .term-header
    #term-x       ->  [data-sh="term-x"]

The block is delimited by the marker comment, and everything from that marker
to the end of the file is owned by this tool.

Usage:
    uv run --no-sync python tools/mirror_header_css.py           # rewrite
    uv run --no-sync python tools/mirror_header_css.py --check   # exit 1 if stale
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "src/claude_launcher/web/static/index.html"
STYLE = ROOT / "src/claude_launcher/web/static/style.css"

MARKER = "/* ---- The same header, mounted again (a canvas tile) ----"
COMMENT = re.compile(r"/\*.*?\*/", re.S)


def header_ids(html: str) -> list[str]:
    """The ids inside the header markup, wherever index.html keeps it.

    The markup sits in `<template id="term-header-template">` (a canvas tile
    mounts a second copy), so the ids are read from there; the plain
    `<div id="term-header">` form is accepted too so this tool does not depend
    on which of the two the file happens to hold.
    """
    marker = '<template id="term-header-template">'
    if marker in html:
        body = html[html.index(marker) + len(marker):]
        body = body[:body.index("</template>")]
        return sorted(set(re.findall(r'id="([^"]+)"', body)) - {"term-header"})
    start = html.index('<div id="term-header"')
    depth = 0
    i = start
    end = None
    while i < len(html):
        if html.startswith("<div", i):
            depth += 1
            i += 4
            continue
        if html.startswith("</div>", i):
            depth -= 1
            if depth == 0:
                end = i + 6
                break
            i += 6
            continue
        i += 1
    if end is None:
        raise SystemExit("index.html: #term-header is not closed")
    block = html[start:end]
    return sorted(set(re.findall(r'id="([^"]+)"', block)) - {"term-header"})


def rules(css: str, ids: list[str]) -> list[tuple[list[str], str, str]]:
    """Every style rule whose selector reaches the header.

    Each entry is (enclosing at-rules, selector, body). Comments inside a
            selector are kept with the rule's body so nothing is lost.
    """
    idpat = re.compile(
        r"#(?:" + "|".join(re.escape(n) for n in sorted(ids, key=len, reverse=True))
        + r")(?![a-zA-Z0-9_-])"
    )
    rootpat = re.compile(r"#term-header(?![a-zA-Z0-9_-])")
    found: list[tuple[list[str], str, str]] = []
    stack: list[str] = []
    i, n, buf = 0, len(css), ""
    while i < n:
        if css.startswith("/*", i):
            j = css.find("*/", i)
            j = n if j < 0 else j + 2
            buf += css[i:j]
            i = j
            continue
        ch = css[i]
        if ch == "{":
            code = COMMENT.sub("", buf).strip()
            if code.startswith("@"):
                stack.append(code)
                buf, i = "", i + 1
                continue
            depth, j = 1, i + 1
            while j < n and depth:
                if css.startswith("/*", j):
                    k = css.find("*/", j)
                    j = n if k < 0 else k + 2
                    continue
                if css[j] == "{":
                    depth += 1
                elif css[j] == "}":
                    depth -= 1
                j += 1
            if idpat.search(code) or rootpat.search(code):
                found.append((list(stack), code, css[i + 1:j - 1]))
            buf, i = "", j
            continue
        if ch == "}":
            if stack:
                stack.pop()
            buf, i = "", i + 1
            continue
        buf += ch
        i += 1
    return found


def variant(selector: str, ids: list[str]) -> str:
    idpat = re.compile(
        r"#(" + "|".join(re.escape(n) for n in sorted(ids, key=len, reverse=True))
        + r')(?![a-zA-Z0-9_-])'
    )
    out = idpat.sub(lambda m: '[data-sh="%s"]' % m.group(1), selector)
    return re.sub(r"#term-header(?![a-zA-Z0-9_-])", ".term-header", out)


def render(found: list[tuple[list[str], str, str]], ids: list[str]) -> str:
    out = [
        MARKER,
        "   A canvas tile mounts a second copy of the header, and that copy",
        "   carries `data-sh=\"term-x\"` instead of the ids (an id may appear once",
        "   per document — web/static/session-header.js). These are the rules",
        "   above, selector for selector, rewritten to match it. The id rule still",
        "   wins wherever both match one element, so the session screen's own bar",
        "   is drawn by the rules above and these change nothing on it.",
        "",
        "   Generated by tools/mirror_header_css.py. Do not edit: edit the id rule",
        "   above and re-run the tool. `--check` fails the build when the two have",
        "   drifted apart. */",
    ]
    cur: list[str] = []
    for stack, selector, body in found:
        if stack != cur:
            for _ in cur[len(stack):]:
                out.append("}")
            for lvl, at in enumerate(stack):
                if lvl >= len(cur):
                    out.append(at + " {")
            cur = stack
        out.append(variant(selector, ids) + " {" + body.strip() + "}")
    for _ in cur:
        out.append("}")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true",
                    help="exit 1 when the mirror block is not what the id rules imply")
    args = ap.parse_args(argv)

    ids = header_ids(INDEX.read_text(encoding="utf-8"))
    css = STYLE.read_text(encoding="utf-8")
    at = css.find(MARKER)
    head = css if at < 0 else css[:at]
    head = head.rstrip("\n") + "\n"
    found = rules(head, ids)
    if not found:
        print("style.css: no header rules found", file=sys.stderr)
        return 2
    want = head + "\n" + render(found, ids) + "\n"

    if args.check:
        if css != want:
            print("style.css: the header mirror is stale; run "
                  "tools/mirror_header_css.py", file=sys.stderr)
            return 1
        print("header mirror is current (%d rules)" % len(found))
        return 0
    if css == want:
        print("header mirror is current (%d rules)" % len(found))
        return 0
    STYLE.write_text(want, encoding="utf-8")
    print("rewrote the header mirror (%d rules)" % len(found))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
