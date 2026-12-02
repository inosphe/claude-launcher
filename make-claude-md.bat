@echo off
REM Wrapper: generate CLAUDE.md from AGENTS.md (tools/sync_claude_md.py).
REM Run this after editing AGENTS.md. Pass --check to report drift without writing.
setlocal
cd /d "%~dp0"
uv run --no-sync python "%~dp0tools\sync_claude_md.py" %*
