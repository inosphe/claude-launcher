"""Install fastsh into a Claude Code profile, and take it out again.

fastsh is an external Windows command runner (https://github.com/QwinkleTee/fastsh)
that ships a stdio MCP server (``fastsh mcp``) plus a Claude Code ``PreToolUse``
hook (``fastsh hook claude-code``). This module only registers those two pieces
in a claunch profile's ``CLAUDE_CONFIG_DIR``; it does not download or build the
executable, and it never modifies the user's global Claude setup.

What :func:`install` writes inside ``profile.config_dir``:

- ``.claude.json`` -- ``mcpServers.fastsh = {"command": <exe>, "args": ["mcp"]}``
- ``settings.json`` -- a ``PreToolUse`` entry matching ``Bash|PowerShell`` whose
  command is ``"<exe>" hook claude-code``, and ``permissions.allow`` gains
  ``mcp__fastsh`` so an auto-mode session can reach the MCP tools the hook
  points at.
- ``rules/fastsh.md`` -- the usage rule fastsh's own installer writes for
  Claude Code.

:func:`uninstall` reverses exactly those four edits: it removes only the
fastsh MCP server, only fastsh hook commands (leaving any other PreToolUse
entries, such as claunch's guards and the user's own hooks, intact), the
``mcp__fastsh`` allow rule, and the rule file.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import List, Optional, Tuple

from . import fsplan, harnesses, lineage, settings
from .profile import Profile

MCP_NAME = "fastsh"
#: Server key in ``.claude.json``; tools appear as ``mcp__fastsh__run`` etc.
ALLOW_RULE = f"mcp__{MCP_NAME}"
HOOK_MATCHER = "Bash|PowerShell"
HOOK_ARGV = " hook claude-code"
RULE_RELPATH = Path("rules") / "fastsh.md"
RULE_HEADING = "# fastsh Usage (Windows)"

#: The rule file fastsh's ``install --with-rules`` writes for Claude Code
#: (``render_rule_content`` with ``RuleNaming::DoubleUnderscore`` and
#: ``include_allow_shell = true``). Kept verbatim so a claunch install and a
#: fastsh install leave the same file behind.
RULE_CONTENT = (
    RULE_HEADING + "\n"
    "- Use `fastsh` MCP (`mcp__fastsh__run`, `mcp__fastsh__run_batch`, "
    "`mcp__fastsh__session`) instead of built-in `bash`/`powershell`/`pwsh` "
    "for local code/file searches, log/JSON inspection, multi-step checks, "
    "git/build/test runs, and web fetches.\n"
    "- Batch independent lookups in 1 call with `mcp__fastsh__run_batch` "
    "(`cwd` + `cmds: [...]`), or chain dependent steps via `jobs: [{id, cmd, "
    "after: [\"prev\"]}]` (`$OUT_prev` / `$FILE_prev`).\n"
    "- Built-ins (0ms spawn, 64 MB cached): `rg --counts -F -e pat1 -e pat2`, "
    "`fd -e py . | xargs wc -l | grep -v ' total$' | sort -rn | head -n 5`, "
    "`awk`, `jq`, `cut`, `tr`, `outline`, `slice a:1-80 b:20-90`, `diff`.\n"
    "- Web docs: `fetch <url>` then drill from 1h cache via `--query`, "
    "`--find`, `--section`, or `--lines A-B`.\n"
    "- Keep payloads under context budgets: pass `compact: true` for "
    "builds/tests/logs/diffs, set explicit `max_output_bytes` (e.g. "
    "`4000`\u2013`8000`) on large reads, and narrow reads with `outline --match`, "
    "`slice file:a-b`, or `rg --counts`.\n"
    "- Background servers/REPLs: `mcp__fastsh__session(action=\"start\", "
    "wait_for=\"READY\"|\"port:3000\")`, then `read`, `write`, `kill`.\n"
    "- Subset POSIX parser (no `if`/`for`/`while`/`case` loops, shell "
    "functions, or PowerShell cmdlets like `Get-ChildItem`; built-in `ls` "
    "omits `total` header lines): use `mcp__fastsh__run_batch` (`cmds`) "
    "instead of loops. If `fastsh` reports `shell parse error` or "
    "`unsupported flag`, fall back immediately to the native shell or bypass "
    "a shadowed built-in with `FASTSH_NO_BUILTIN=<tool>`.\n"
    "- Include `# allow-shell` when shell loops/PowerShell cmdlets, "
    "interactive TTYs, host-only shell environment variables, long-running "
    "(>30s) tasks, or immediate native-shell fallback after `shell parse "
    "error` are required while enforcement hooks are active.\n"
)


class FastshError(Exception):
    """Raised when fastsh cannot be located or a profile cannot take it."""


def default_binary_path() -> Optional[Path]:
    """Where fastsh's own installer puts the executable by default."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        if base:
            return Path(base) / "fastsh" / "fastsh.exe"
    return None


def resolve_binary(explicit: Optional[str] = None) -> Path:
    """The fastsh executable to register: explicit, ``FASTSH_EXE``, PATH, default."""
    candidate: Optional[Path] = None
    if explicit:
        candidate = Path(explicit).expanduser()
        if not candidate.is_file():
            raise FastshError(f"fastsh binary not found at {candidate}")
    else:
        env = os.environ.get("FASTSH_EXE", "").strip()
        if env:
            candidate = Path(env).expanduser()
            if not candidate.is_file():
                raise FastshError(f"FASTSH_EXE points at a missing file: {candidate}")
        if candidate is None:
            found = shutil.which("fastsh")
            if found:
                candidate = Path(found)
        if candidate is None:
            default = default_binary_path()
            if default is not None and default.is_file():
                candidate = default
    if candidate is None or not candidate.is_file():
        raise FastshError(
            "no fastsh executable found: pass --binary PATH, set FASTSH_EXE, "
            "put fastsh on PATH, or install it to %LOCALAPPDATA%\\fastsh\\fastsh.exe"
        )
    return candidate.resolve()


def hook_command(binary: Path) -> str:
    """The Claude Code hook command line fastsh's installer generates.

    Claude Code passes the command through a shell, so the path uses forward
    slashes and backslash-escapes ``$`` and backticks (fastsh
    ``claude_code_hook_command``).
    """
    fwd = str(binary).replace("\\", "/").replace("$", "\\$").replace("`", "\\`")
    return f'"{fwd}"{HOOK_ARGV}'


def is_fastsh_exe_name(name: str) -> bool:
    low = name.lower()
    return low == "fastsh" or (low.endswith(".exe") and "fastsh" in low)


def is_fastsh_hook(hook: object) -> bool:
    """Whether a hook item is the fastsh Claude Code guard (any executable name)."""
    if not isinstance(hook, dict):
        return False
    cmd = hook.get("command")
    if not isinstance(cmd, str):
        return False
    text = cmd.strip()
    if not text.endswith(HOOK_ARGV):
        return False
    exe = text[: -len(HOOK_ARGV)].strip()
    if len(exe) >= 2 and exe[0] == '"' and exe[-1] == '"':
        exe = exe[1:-1]
    base = exe.replace("\\", "/").rsplit("/", 1)[-1]
    return is_fastsh_exe_name(base)


def _read_json(path: Path) -> dict:
    text = fsplan.read_text(path)
    if text is None:
        return {}
    text = text.lstrip("\ufeff")
    if not text.strip():
        return {}
    try:
        doc = json.loads(text)
    except ValueError as exc:
        raise FastshError(
            f"{path}: not valid JSON ({exc}); refusing to overwrite it"
        ) from exc
    if not isinstance(doc, dict):
        raise FastshError(
            f"{path}: top-level JSON value is not an object; refusing to overwrite it"
        )
    return doc


def _write_json(path: Path, doc: dict) -> bool:
    """Write ``doc`` (indent 2) when it differs from the file as read."""
    text = json.dumps(doc, indent=2) + "\n"
    if fsplan.read_text(path) == text:
        return False
    fsplan.write_text(path, text)
    return True


def _require_dict(parent: dict, key: str, path: Path) -> dict:
    value = parent.get(key)
    if value is None:
        value = {}
        parent[key] = value
    if not isinstance(value, dict):
        raise FastshError(
            f"{path}: '{key}' is not a JSON object; refusing to overwrite it"
        )
    return value


def _require_list(parent: dict, key: str, path: Path) -> list:
    value = parent.get(key)
    if value is None:
        value = []
        parent[key] = value
    if not isinstance(value, list):
        raise FastshError(
            f"{path}: '{key}' is not a JSON array; refusing to overwrite it"
        )
    return value


def _strip_fastsh_hooks(pre: list) -> Tuple[list, bool]:
    """Drop fastsh hook commands from ``PreToolUse``; prune emptied groups."""
    kept: list = []
    changed = False
    for entry in pre:
        if not isinstance(entry, dict):
            kept.append(entry)
            continue
        hooks = entry.get("hooks")
        if not isinstance(hooks, list):
            kept.append(entry)
            continue
        remaining = [h for h in hooks if not is_fastsh_hook(h)]
        entry_changed = len(remaining) != len(hooks)
        if entry_changed:
            changed = True
        if not remaining and entry_changed:
            continue
        if entry_changed:
            entry = dict(entry)
            entry["hooks"] = remaining
        kept.append(entry)
    return kept, changed


def _claude_profile(profile: Profile, doc: Optional[dict] = None) -> None:
    name = lineage.effective_harness(profile, doc)
    if name != harnesses.CLAUDE_HARNESS:
        raise FastshError(
            f"profile {profile.name!r} runs {name!r}; fastsh install supports "
            f"only the {harnesses.CLAUDE_HARNESS!r} harness"
        )


def resolve_profile(name: Optional[str] = None) -> Profile:
    """The target profile: ``--profile`` or the one this shell is running in."""
    if name:
        target = settings_profile(name)
    else:
        from . import input_options

        active = input_options.profile_from_env()
        if not active:
            raise FastshError(
                "no profile selected: pass --profile NAME (this shell's "
                "CLAUDE_CONFIG_DIR is not a claunch profile)"
            )
        target = settings_profile(active)
    _claude_profile(target)
    return target


def settings_profile(selector: str) -> Profile:
    """``profile.require_selector`` kept in one place for tests and the CLI."""
    from . import profile as profile_mod

    return profile_mod.require_selector(selector)


def install(profile: Profile, binary: Path, *, hooks: bool = True) -> List[str]:
    """Register fastsh MCP (+ hook, allow rule, rules file) in ``profile``."""
    _claude_profile(profile)
    lines: List[str] = []

    mcp_path = profile.config_dir / settings.CLAUDE_JSON
    doc = _read_json(mcp_path)
    servers = _require_dict(doc, "mcpServers", mcp_path)
    servers[MCP_NAME] = {"command": str(binary), "args": ["mcp"]}
    changed = _write_json(mcp_path, doc)
    lines.append(
        f"mcp server {MCP_NAME!r} -> {mcp_path}"
        + ("" if changed else " (already present)")
    )

    settings_path = profile.config_dir / settings.SETTINGS_FILENAME
    sd = _read_json(settings_path)
    touched = False
    if hooks:
        hooks_root = _require_dict(sd, "hooks", settings_path)
        pre = _require_list(hooks_root, "PreToolUse", settings_path)
        pre, _ = _strip_fastsh_hooks(pre)
        pre.append({
            "matcher": HOOK_MATCHER,
            "hooks": [{
                "type": "command",
                "command": hook_command(binary),
                "timeout": 5,
            }],
        })
        hooks_root["PreToolUse"] = pre
        touched = True
        lines.append(
            f"hook (PreToolUse {HOOK_MATCHER}) -> {settings_path}"
        )
    perms = _require_dict(sd, "permissions", settings_path)
    allow = _require_list(perms, "allow", settings_path)
    if ALLOW_RULE not in allow:
        allow.append(ALLOW_RULE)
        touched = True
        lines.append(f"permission allow {ALLOW_RULE} -> {settings_path}")
    if touched:
        _write_json(settings_path, sd)

    rule_path = profile.config_dir / RULE_RELPATH
    if fsplan.read_text(rule_path) != RULE_CONTENT:
        fsplan.write_text(rule_path, RULE_CONTENT)
        lines.append(f"rule -> {rule_path}")
    else:
        lines.append(f"rule -> {rule_path} (already present)")
    return lines


def uninstall(profile: Profile) -> List[str]:
    """Remove fastsh's MCP entry, hook, allow rule and rules file from ``profile``."""
    _claude_profile(profile)
    lines: List[str] = []

    mcp_path = profile.config_dir / settings.CLAUDE_JSON
    doc = _read_json(mcp_path)
    servers = doc.get("mcpServers")
    if isinstance(servers, dict) and MCP_NAME in servers:
        servers.pop(MCP_NAME, None)
        if not servers:
            doc.pop("mcpServers", None)
        _write_json(mcp_path, doc)
        lines.append(f"mcp server {MCP_NAME!r} removed -> {mcp_path}")

    settings_path = profile.config_dir / settings.SETTINGS_FILENAME
    sd = _read_json(settings_path)
    touched = False
    hooks_root = sd.get("hooks")
    if isinstance(hooks_root, dict):
        pre = hooks_root.get("PreToolUse")
        if isinstance(pre, list):
            kept, changed = _strip_fastsh_hooks(pre)
            if changed:
                touched = True
                if kept:
                    hooks_root["PreToolUse"] = kept
                else:
                    hooks_root.pop("PreToolUse", None)
                lines.append(f"hook removed -> {settings_path}")
        if not hooks_root and "hooks" in sd:
            sd.pop("hooks", None)
    perms = sd.get("permissions")
    if isinstance(perms, dict):
        allow = perms.get("allow")
        if isinstance(allow, list) and ALLOW_RULE in allow:
            perms["allow"] = [r for r in allow if r != ALLOW_RULE]
            touched = True
            lines.append(f"permission allow {ALLOW_RULE} removed -> {settings_path}")
    if touched:
        _write_json(settings_path, sd)

    rule_path = profile.config_dir / RULE_RELPATH
    rule_text = fsplan.read_text(rule_path)
    if rule_text is not None:
        if rule_text.lstrip("\ufeff").startswith(RULE_HEADING):
            fsplan.remove(rule_path)
            lines.append(f"rule removed -> {rule_path}")
        else:
            lines.append(f"rule kept (not fastsh's) -> {rule_path}")
    return lines


def status(profile: Profile, *, doc: Optional[dict] = None) -> dict:
    """What of fastsh's integration is present in ``profile``."""
    _claude_profile(profile, doc)
    mcp_path = profile.config_dir / settings.CLAUDE_JSON
    servers = _read_json(mcp_path).get("mcpServers")
    server = servers.get(MCP_NAME) if isinstance(servers, dict) else None
    settings_path = profile.config_dir / settings.SETTINGS_FILENAME
    sd = _read_json(settings_path)
    hooks_found: List[str] = []
    hooks_root = sd.get("hooks")
    if isinstance(hooks_root, dict) and isinstance(hooks_root.get("PreToolUse"), list):
        for entry in hooks_root["PreToolUse"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
                continue
            for h in entry["hooks"]:
                if is_fastsh_hook(h):
                    hooks_found.append(str(h.get("command", "")))
    perms = sd.get("permissions")
    allow = perms.get("allow") if isinstance(perms, dict) else None
    rule_path = profile.config_dir / RULE_RELPATH
    mcp = server if isinstance(server, dict) else None
    installed = bool(mcp and str(mcp.get("command") or "").strip())
    return {
        "profile": profile.name,
        "config_dir": str(profile.config_dir),
        "installed": installed,
        "mcp": mcp,
        "hooks": hooks_found,
        "allowed": isinstance(allow, list) and ALLOW_RULE in allow,
        "rule": fsplan.read_text(rule_path) is not None,
    }
