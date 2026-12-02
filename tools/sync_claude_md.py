"""Generate CLAUDE.md from AGENTS.md.

AGENTS.md is the only place this repository's agent instructions are written.
CLAUDE.md is a *generated* copy of it: the same text, with one note under the
title saying where it came from. Nothing else differs, on purpose — a sentence
typed into CLAUDE.md instead of AGENTS.md is drift, and the next generation
would silently overwrite it.

The two files used to be maintained by hand (``make-claude-md.bat`` tried a
symlink, a hardlink, then a plain copy). Both got edited, in different rounds,
and each ended up with sections the other lacked: CLAUDE.md grew the daemon
restart, test-tier, execution-mode and browser-harness sections, while
AGENTS.md kept the newer PM-overlay and package-remote-layer paragraphs. The
fix is the one ``tools/sync_project_layer.py`` already uses: one source, a
mechanical regeneration, and a ``--check`` the test suite runs.

    uv run --no-sync python tools/sync_claude_md.py            # rewrite
    uv run --no-sync python tools/sync_claude_md.py --check    # exit 1 on drift

``--check`` compares the whole file, header included, against the generation
of AGENTS.md, byte for byte. Output is UTF-8 with LF newlines, so a second run
writes an identical file.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / "AGENTS.md"
CLAUDE = ROOT / "CLAUDE.md"

#: The note every generated CLAUDE.md carries under its title. It names the
#: procedure, not just the source file: a reader who finds the file generated
#: over needs the command that regenerates it, not a warning alone.
GENERATED_NOTE = (
    "이 파일은 `tools/sync_claude_md.py`가 `AGENTS.md`에서 생성한다 — "
    "직접 고치지 않는다. 재생성: "
    "`uv run --no-sync python tools/sync_claude_md.py`"
)


def generate(agents_text: str) -> str:
    """The CLAUDE.md text an AGENTS.md body corresponds to.

    The title line stays first (Claude Code reads it as the document title);
    the generation note follows it, separated by one blank line, and the body
    from the source follows after another. Newlines are normalised to LF and
    the file ends with exactly one, so regenerating the same source twice
    produces byte-identical output.
    """
    text = agents_text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if not lines or not lines[0].startswith("# "):
        raise ValueError("AGENTS.md must start with a '# ' title line")
    body = lines[1:]
    while body and body[0] == "":
        body.pop(0)
    while body and body[-1] == "":
        body.pop()
    return "\n".join([lines[0], "", GENERATED_NOTE, ""] + body) + "\n"


def check(agents: Path = AGENTS, claude: Path = CLAUDE) -> bool:
    """True when ``claude`` is exactly the generation of ``agents``."""
    expected = generate(Path(agents).read_text(encoding="utf-8")).encode("utf-8")
    try:
        current = Path(claude).read_bytes()
    except FileNotFoundError:
        return False
    return current == expected


def regenerate(agents: Path = AGENTS, claude: Path = CLAUDE) -> None:
    expected = generate(Path(agents).read_text(encoding="utf-8"))
    Path(claude).write_bytes(expected.encode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true",
                        help="exit 1 when CLAUDE.md differs from the generation of AGENTS.md")
    parser.add_argument("--agents", type=Path, default=AGENTS,
                        help=argparse.SUPPRESS)
    parser.add_argument("--claude", type=Path, default=CLAUDE,
                        help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.check:
        if check(args.agents, args.claude):
            print(f"{args.claude.name} is the generation of {args.agents.name}")
            return 0
        print(
            f"{args.claude.name} differs from the generation of {args.agents.name} "
            "— edit AGENTS.md, then run tools/sync_claude_md.py",
            file=sys.stderr,
        )
        return 1

    regenerate(args.agents, args.claude)
    print(f"wrote {args.claude}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
