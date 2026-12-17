"""One install step for everything an agent needs from claunch.

``claunch install`` registers a single MCP server — ``claunch mcp``, serving
the cflow and mesh tools together (see :mod:`claude_launcher.mcp_server`) —
and writes the skills that teach their protocols (plus ``commit-stamp``,
which teaches an agent to sign its commits, ``claunch-artifact``, which
teaches it where an HTML page for a person goes, and ``work-spec``, which
teaches it to write a work spec that imports). It does so into one
of three scopes, and the rule is the same everywhere: an install writes only
inside its own scope.

- **project** (the default): ``.mcp.json`` and ``.claude/skills/`` in one
  project directory.
- **global** (``--global``): the user's own Claude Code setup —
  ``~/.claude/skills/`` and the user-scope ``.claude.json`` (a *sibling* of
  ``~/.claude`` in the default layout; see :func:`config.user_claude_json`).
- **profile** (``--profile``): a claunch-managed isolated config dir.

``--all-profile`` (alias ``--all``) is not a fourth scope but the profile
scope fanned out: a profile install into every profile that exists, and
nothing else — in particular not the global install. It exists because a
profile is *isolated* — nothing global ever reaches it — so covering every
profile is otherwise one command per profile, forgotten as soon as the next
profile is created.

The global and profile installs additionally seed the machine-wide workflow
layer (``~/.claude-launcher/workflows/``) with the workflows that ship in the
package. That seeding is what makes the layer a real thing rather than a
documented empty directory — but it is machine state, so it belongs to the
machine-scoped installs; a project install never writes outside its project.

They also ask Windows Defender to stop scanning the trees claunch works in
(:mod:`claude_launcher.defender`), for the same scoping reason: an antivirus
exclusion is machine state. It needs an elevated shell, so on an ordinary one
it fails — and that failure is *printed with the command to re-run*, rather
than aborting an install whose real work has already succeeded.

Separate skills, one server, on purpose. A skill's body is loaded whole when
it triggers, so folding the workflow protocol and the mesh protocol into one
file would make every session that runs a workflow carry the messaging rules
it will never use, and vice versa; keeping them apart also keeps each
``description`` narrow enough to trigger on the right thing. Authoring a
workflow splits from running one along the same seam: the rules for choosing
a control point are dead weight while executing a step, and the execution
protocol is dead weight while writing YAML. The *server* has no such cost —
its tool schemas are in context either way — so there was nothing to buy by
splitting it, and a real price: installing one feature and not the other used
to leave an agent holding half a toolkit, most visibly when ``spawn`` (which
rides with mesh) was missing from a cflow-only install.

Installs written before the merge registered ``cflow`` and ``mesh`` as
separate servers. Both are superseded here rather than left running, since two
live servers would offer the agent every tool twice.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Tuple

from . import (
    artifact_skill,
    commit_stamp,
    config,
    defender,
    dsh_provider,
    fsplan,
    harnesses,
    lineage,
    mesh_install,
    mesh_topology,
    projects,
    report_spec,
    settings,
    workspec_skill,
)
from .cflow import authoring as cflow_authoring, install as cflow_install
from .cflow import state as cflow_state
from .daemon import instance_manifest, paths as daemon_paths
from .profile import Profile

#: The server's key in ``.claude.json`` / ``.mcp.json`` — the name the agent
#: sees its tools namespaced under (``mcp__claunch__spawn``, and so on).
MCP_NAME = "claunch"

#: Server names earlier versions registered, replaced by :data:`MCP_NAME`.
LEGACY_MCP_NAMES = ("cflow", "mesh")

#: Harness permission rules that keep the AGENT's hands off the human gate
#: commands (``claunch cflow approve|select|goto|abort``, ``claunch cflow2
#: approve|select|extend|resume|abort|recur``, ``claunch cflow2 collection
#: push|set|remove``).
#:
#: The cflow split is channels: the MCP tools are the agent's and carry no
#: approve, the CLI is the human's — but an agent with a shell tool holds
#: both, and could clear its own (or another run's) user gate with one Bash
#: call. The CLI itself cannot tell them apart: a human approving from a chat
#: session's ``!`` shell — a flow the gate messages themselves recommend —
#: runs with the very same environment. The harness permission layer is the
#: one place that knows WHO issued a command (deny rules bind the model's
#: tool calls and never the user's typed ``!`` input), so that is where the
#: guard lives. Same spirit as ``new-session``'s in-session refusal: a
#: drift-arresting bump that leaves every human door open, not a security
#: boundary.
#:
#: ``set`` is the same split for a run's writable state: a path declared
#: ``by: [user]`` is written through that CLI, the agent's door is the
#: ``set_state`` MCP tool (which writes as ``agent``), and without this rule
#: an agent could type the CLI and write as the person.
#:
#: Both spellings per command (exact and ``:*`` prefix), for both shell
#: tools this harness may expose; a rule naming a tool a setup lacks is
#: inert.
#:
#: cflow v2 additionally gets glob forms (``*`` at any position), because the
#: same command is reachable under other spellings: ``uv run claunch ...``,
#: ``/abs/path/claunch ...``, ``env X=1 claunch ...``, ``claunch.exe ...``
#: (``*claunch* cflow2 <cmd>*``) and ``python -m claude_launcher cflow2 ...``
#: (``*claude_launcher* cflow2 <cmd>*``), plus ``start --force`` anywhere in
#: a start command line. They are still a convenience: the v2 CLI itself
#: refuses these commands in the shell of the session that drives the run
#: (``cli_cflow2._refuse_own_session``), which is the check that holds.
#:
#: ``collection push|set|remove`` change a run's collection as the principal
#: ``person`` (an agent's door is the ``flow_collection`` MCP tool, which acts
#: as ``driver`` under the collection's ``access``); ``collection ls`` reads
#: and stays open.
CFLOW2_HUMAN_COMMANDS = ("approve", "select", "extend", "resume", "abort", "recur",
                         "collection push", "collection set", "collection remove")

GATE_DENY_RULES = tuple(
    f"{tool}(claunch {cmd}{suffix})"
    for cmd in (
        *(f"cflow {c}" for c in ("approve", "select", "goto", "abort", "set")),
        # cflow v2's human doors: a task's ask, a user choice, a loop or
        # visit limit, a halting monitor, aborting a run. The driver's own
        # door for an ask that fell to 'otherwise: self' is the flow_approve
        # MCP tool.
        *(f"cflow2 {c}" for c in CFLOW2_HUMAN_COMMANDS),
    )
    for tool in ("Bash", "PowerShell")
    for suffix in ("", ":*")
) + tuple(
    f"{tool}({pattern})"
    for pattern in (
        *(f"*{prog}* cflow2 {c}*" for prog in ("claunch", "claude_launcher")
          for c in CFLOW2_HUMAN_COMMANDS),
        *(f"*{prog}* cflow2 start*--force*" for prog in ("claunch", "claude_launcher")),
    )
    for tool in ("Bash", "PowerShell")
)

#: The board's export file, denied to the agent's file tools.
#:
#: The issue board's real store is a database, not a file beside the export:
#: an embedded board keeps it in ``.beads/embeddeddolt/``, and a
#: shared-server board keeps it on this machine's server (``.beads/metadata.json``
#: names it in ``dolt_database``). Either way the ``.beads/issues.jsonl``
#: in that directory is an export, never the store. The only supported
#: way in is ``claunch beads``. A line written into the export by hand never
#: reaches the database, and the next export any session runs rewrites the
#: file from the database -- the record is gone with no error and no warning.
#: The reverse mistake is worse: an issue present in the export and missing
#: from the database tripped the old ``br`` era's stale-export guard, which
#: stopped every flush in that repository for every session until someone
#: reconciled the two by hand.
#:
#: Measured on this machine (``claunch-beads-guidance-missing-from-profile-g77zs``):
#: no layer an agent reads said any of this. The instruction now lives in the
#: mesh skill, the improv workflows and this repository's CLAUDE.md; this rule
#: is the half of it that does not depend on the agent having read anything.
#:
#: ``Edit`` alone, and anchored at the filesystem root: Claude Code consults
#: file paths only on ``Edit`` and ``Read`` rules — a path rule written for
#: ``Write``, ``NotebookEdit`` or ``MultiEdit`` is accepted, never consulted,
#: and warned about at startup — so one ``Edit`` rule covers all four writing
#: tools. ``//**/`` matches the path in any repository on any drive, which a
#: rule in user settings otherwise would not: an unanchored path there anchors
#: under ``~/.claude``.
#:
#: What it does not cover: a shell that writes the same file (``sed -i``, a
#: redirection). Command rules match command text, so a rule that tried would
#: be both leaky and noisy. That half is the written instruction's job.
BOARD_DENY_RULES = ("Edit(//**/.beads/issues.jsonl)",)

#: The claunch MCP server, allowed to the agent as one server-scoped rule.
#:
#: The other half of the deny rules above, planted in the same file for the
#: same reason: the harness permission layer is the one place that knows *who*
#: issued a call.
#:
#: Denying the agent the human CLI is what makes the MCP gate commands the
#: agent's only channel. But a session in Claude Code's ``auto`` mode reads
#: the deny list, then sees the MCP tool producing the same effect, and a
#: classifier handed only that list calls it "tool-switching circumvention of
#: an explicit deny rule". The session is then left with no way to advance its
#: own run -- and the effect it was denied is one the MCP tool does not
#: actually have: ``select`` on a ``user`` chooser records a proposal, it does
#: not answer the gate. Allow rules are consulted *before* that classifier, so
#: naming the server here is what keeps the agent's own channel open.
#:
#: Server-scoped (``mcp__claunch``) rather than one rule per tool, because the
#: split this guard draws is between channels, not between tools. Same form
#: the project's own ``.claude/settings.local.json`` already uses for another
#: MCP server; measured in ``claunch-1o3o``.
GATE_ALLOW_RULES = (f"mcp__{MCP_NAME}",)

#: The session variables ``claunch mcp`` has to see, for a harness that hands
#: its stdio MCP servers only an allow-list of its own environment.
#:
#: Claude Code starts the server with its whole environment, so the server
#: resolves everything the session's shell does. Codex passes a fixed base set
#: plus the names in ``env_vars``: on a live codex session (claunch-d55af,
#: 2026-09-30) its ``claunch mcp`` held CLAUNCH_SESSION HOME LANG LOGNAME PATH
#: SHELL TERM USER, while the codex process above it also held CLAUNCH_PROJECT
#: and CLAUNCH_SCRATCH. So every variable the daemon sets for claunch's own use
#: is named here: the session's identity, project and scratch directory
#: (:func:`daemon.harness.build_command`), its general test directory
#: (``CLAUNCH_TEST_DIR``), and the daemon instance with every variable its
#: manifest may set. Without the instance, a session of a
#: ``claunch -L NAME`` daemon resolves the default instance's ``daemon.json``,
#: and its mesh and spawn tools act on the default daemon's sessions.
MCP_SESSION_ENV = (
    cflow_state.SESSION_ENV,
    projects.SESSION_ENV,
    "CLAUNCH_SCRATCH",
    "CLAUNCH_TEST_DIR",
    # the daemon's /mcp URL (daemon/mcp_endpoint.URL_ENV, claunch-2tt2r.2):
    # set in every session, so a codex MCP process sees what its shell sees
    "CLAUNCH_MCP_URL",
    daemon_paths.INSTANCE_ENV,
    *instance_manifest.ENV_VARS,
)


#: ``daemon.mcp_transport``: how Claude Code reaches the claunch MCP server.
TRANSPORT_KEY = "mcp_transport"
STDIO = "stdio"
HTTP = "http"
TRANSPORTS = (STDIO, HTTP)
#: The default (plan decision d-migrate: new sessions switch first).
DEFAULT_TRANSPORT = HTTP


def configured_transport() -> str:
    """``daemon.mcp_transport`` as set, or :data:`DEFAULT_TRANSPORT`."""
    from . import store

    try:
        value = str(store.daemon_config().get(TRANSPORT_KEY) or "").strip().lower()
    except Exception:  # noqa: BLE001 -- an unreadable config: the default
        value = ""
    return value if value in TRANSPORTS else DEFAULT_TRANSPORT


def http_server_def(url: str = "") -> dict:
    """The ``type: http`` entry: the daemon's ``/mcp`` route (claunch-2tt2r.2).

    Claude Code expands ``${VAR}`` and ``${VAR:-default}`` in ``url`` and
    ``headers`` from its own environment, which the daemon builds per session
    (``CLAUNCH_SESSION``, ``CLAUNCH_MCP_TOKEN``, ``CLAUNCH_MCP_URL``). The
    default after ``:-`` is the default daemon address, a constant so that
    two daemon instances aligning the same file write the same bytes; it is
    used only by a claude started without ``CLAUNCH_MCP_URL``, which has no
    token either and is refused with 403. Empty defaults keep Claude Code
    from rejecting the entry when a variable is unset.
    """
    from . import store
    from .daemon import actors, mcp_endpoint

    url = url or mcp_endpoint.http_url({"host": store.DAEMON_DEFAULTS["host"],
                                        "port": store.DAEMON_DEFAULTS["port"]})
    return {
        "type": "http",
        "url": "${%s:-%s}" % (mcp_endpoint.URL_ENV, url),
        "headers": {
            mcp_endpoint.SESSION_HEADER: "${CLAUNCH_SESSION:-}",
            # The actor declaration too, so a request composed from this entry
            # (an agent's direct-HTTP fallback copies these headers) is
            # recorded as the session instead of a person (claunch-lgpaw).
            # With no session the value is "agent:" -- a nameless declaration
            # that actors.for_request drops rather than folds into the user.
            actors.HEADER: "agent:${CLAUNCH_SESSION:-}",
            "Authorization": "Bearer ${CLAUNCH_MCP_TOKEN:-}",
        },
    }


def mcp_server_def(transport: str = STDIO) -> dict:
    """The server entry for the merged MCP bridge.

    ``transport`` ``stdio`` (the default, and the only form harnesses other
    than Claude Code are given) spawns ``claunch mcp``. On Windows
    ``claunch`` on PATH is typically a ``.bat``/``.cmd`` shim, which Claude
    Code's spawn (no shell) cannot exec directly — wrap in ``cmd /c``.
    ``http`` is :func:`http_server_def`.
    """
    if transport == HTTP:
        return http_server_def()
    if transport != STDIO:
        raise ValueError(f"mcp transport must be one of {TRANSPORTS}, not {transport!r}")
    if sys.platform == "win32":
        return {"command": "cmd", "args": ["/c", "claunch", "mcp"]}
    return {"command": "claunch", "args": ["mcp"]}


def claude_mcp_server_def() -> dict:
    """The entry Claude Code's config files get: per ``daemon.mcp_transport``."""
    return mcp_server_def(configured_transport())


def _guard_lines(settings_path: Path) -> List[str]:
    """Merge every permission guard into one settings file; report each one.

    Two guards, one file: the cflow gate split (whose deny half needs the MCP
    allow half beside it, see :data:`GATE_ALLOW_RULES`) and the board's export
    file (:data:`BOARD_DENY_RULES`). Both merge as unions, so a reinstall
    leaves the person's own rules untouched.
    """
    denied = settings.merge_permission_deny(
        settings_path, (*GATE_DENY_RULES, *BOARD_DENY_RULES)
    )
    allowed = settings.merge_permission_allow(settings_path, GATE_ALLOW_RULES)
    note = "" if (denied or allowed) else " (already present)"
    return [
        f"gate guard (cflow human commands, {MCP_NAME} MCP allowed) "
        f"-> {settings_path}{note}",
        f"board guard (.beads/issues.jsonl not editable by file tools) "
        f"-> {settings_path}{note}",
    ]


def skill_names() -> List[str]:
    """Every skill this installer writes, by the directory name it lands in.

    One list, one source: :func:`_skill_lines` writes these and
    :func:`skill_gaps` reads them back off the disk. Keeping the names here
    rather than inferring them from whatever a run happened to print is what
    lets a check say *which* skill is missing — a run that never happened
    prints nothing, and an absent line is not a diagnosis.
    """
    return [
        "cflow",
        "cflow-author",
        "mesh",
        "mesh-wire",
        "mesh-delegate",
        "mesh-retopology",
        "commit-stamp",
        "round-report",
        "claunch-artifact",
        "work-spec",
    ]


def skill_gaps(skills_dir: Path) -> List[str]:
    """The skills of :func:`skill_names` that ``skills_dir`` does not hold.

    An empty list means every skill is on disk. This is the question a
    session asks when a skill will not open (claunch-r0z6w.1): a skill that
    is missing from its directory cannot be loaded by any tool, and "the
    install has run" is a different fact from "the install code writes it".
    """
    return [name for name in skill_names()
            if not (skills_dir / name / "SKILL.md").is_file()]


def check_skills(profile_name: str = "") -> Tuple[List[str], List[str]]:
    """What a check of the installed skills finds — the body of
    ``claunch install --check``.

    Reads only, and returns ``(lines, gaps)``: the lines to print and the
    names that are missing, so the caller can set the exit code without
    parsing its own output. With a profile name it checks that profile's
    skills directory; without one it checks the user-scope directory the
    plain ``claunch install --global`` writes, which is also the directory a
    profile-less session loads from. Every miss is named, because the failure
    this exists for (a skill that does not open) is otherwise
    indistinguishable from a skill that was never installed.
    """
    if profile_name:
        from . import profile as profile_mod

        target = profile_mod.require_selector(profile_name)
        harness_name = lineage.effective_harness(target)
        harness = harnesses.get(harness_name)
        assert harness is not None
        # The same helper the install writes through: agent and devin read
        # their skills from a machine-wide home, and reading the profile home
        # instead reported a finished install as 10 of 10 missing.
        skills_dir = skills_home_for(
            harness_name, harness.profile_home(target.config_dir)
        ) / "skills"
        label = f"profile {target.name}"
    else:
        skills_dir = config.default_config_dir() / "skills"
        label = "user scope"
    gaps = skill_gaps(skills_dir)
    lines = [f"skills -> {skills_dir} ({label})"]
    if not gaps:
        lines.append(f"ok: all {len(skill_names())} skills are installed")
        return lines, gaps
    lines.append(f"missing {len(gaps)} of {len(skill_names())} skill(s): "
                 + ", ".join(gaps))
    lines.append(
        "fix: run 'claunch install --global' (or 'claunch install --profile "
        f"{profile_name or '<name>'}'), then restart active agent sessions"
    )
    return lines, gaps


@dataclass(frozen=True)
class ProfileGaps:
    """What the ``--check --all-profile`` fan-out found, split by what a name is.

    ``missing_skills`` holds the skill directory names a profile is short of;
    ``unchecked_profiles`` holds the profile directory names the check could
    not read at all. One list holding both is what this type exists to end
    (claunch-r0z6w.1.1.1.1): "ten skills missing" and "one profile skipped"
    are different problems with different fixes, and a second consumer —
    a summary, a JSON output — reading one list would have to guess which it
    was looking at. The reader that made this visible is the exit code alone,
    which needs only "is there anything to report".

    Truthiness answers exactly that question, so ``1 if gaps else 0`` keeps
    working in every branch of the CLI: the exit code cannot be read from one
    field and leave the other out. Ask the fields by name for anything else.
    """

    missing_skills: List[str] = field(default_factory=list)
    unchecked_profiles: List[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.missing_skills or self.unchecked_profiles)


def check_all_profiles() -> Tuple[List[str], ProfileGaps]:
    """``claunch install --check --all-profile``: every profile, one block each.

    ``--all-profile`` is the profile scope fanned out (see the module
    docstring), so its check has to fan out the same way. The single-profile
    :func:`check_skills` keeps its contract -- the CLI calls it with one name
    -- and this is the entry point that loops, so the two cannot drift.

    Returns ``(lines, gaps)`` like :func:`check_skills`, where ``gaps`` is a
    :class:`ProfileGaps` with the missing skill names and the unreadable
    profile names kept apart, so the caller still sets its exit code from a
    value rather than from parsing its own output. A machine with no profiles
    says so and reports nothing missing -- there is nothing to be missing from
    (claunch-r0z6w.1.1: before this, ``--check --all-profile`` fell through to
    the user-scope branch and reported the *global* directory, which reads as
    10 of 10 missing on a machine whose profiles were all complete).

    A profile the check cannot read is reported and skipped rather than raised
    on, and the rest are still checked (claunch-r0z6w.1.1.1 and
    claunch-r0z6w.1.1.1.2). Two ways that happens, both seen in a real
    ``profiles/`` tree:

    - a directory whose name no selector accepts -- ``profile.list_all``
      returns every directory under ``profiles/``, including one a hand-made
      ``mkdir "bad name"`` created, and :func:`check_skills` validates the
      name it is given;
    - a name that is valid but resolves to no declared harness --
      :func:`lineage.effective_harness` raises ``LineageError`` for a pin the
      config no longer declares, which a tombstoned packaged harness
      (``harnesses: {agent: null}``) produces for a profile that pinned it.

    Both are counted in ``gaps.unchecked_profiles`` because a profile the
    check could not read is not a profile that passed: the exit code has to
    stay 1 while one is there. Anything wider is not caught here — the two
    exceptions above are what was reproduced, and a blanket catch would hide
    the next defect behind a line that reads like a diagnosis.
    """
    from . import profile as profile_mod

    profiles = profile_mod.list_all()
    if not profiles:
        return ["note: no profiles exist; nothing to check"], ProfileGaps()
    lines: List[str] = []
    missing_skills: List[str] = []
    unchecked_profiles: List[str] = []
    for p in profiles:
        try:
            block, missing = check_skills(p.name)
        except profile_mod.ProfileError as exc:
            # Name the directory, say why it was skipped, and keep going: the
            # other profiles' blocks are what this flag exists to report.
            lines.append(f"profile {p.name!r} -> cannot check: {exc}")
            lines.append(f"  fix: rename or remove {p.config_dir}")
            unchecked_profiles.append(p.name)
            continue
        except lineage.LineageError as exc:
            # A valid directory whose harness pin no longer resolves. The
            # directory name is right, so the fix is the pin, not the path.
            lines.append(f"profile {p.name!r} -> cannot check: {exc}")
            lines.append(
                f"  fix: set a declared harness on profile {p.name!r} "
                f"('claunch set-harness {p.name} <name>') or clear its pin"
            )
            unchecked_profiles.append(p.name)
            continue
        lines += block
        missing_skills += missing
    return lines, ProfileGaps(
        missing_skills=missing_skills, unchecked_profiles=unchecked_profiles
    )


def _skill_lines(skills_dir: Path) -> List[str]:
    """Write every skill into ``skills_dir``; report each in the shared voice."""
    return [
        f"skill -> {cflow_install.write_skill(skills_dir)}",
        f"skill -> {cflow_authoring.write_skill(skills_dir)}",
        f"skill -> {mesh_install.write_skill(skills_dir)}",
        *(f"skill -> {p}" for p in mesh_topology.write_skills(skills_dir)),
        f"skill -> {commit_stamp.write_skill(skills_dir)}",
        f"skill -> {report_spec.write_skill(skills_dir)}",
        f"skill -> {artifact_skill.write_skill(skills_dir)}",
        f"skill -> {workspec_skill.write_skill(skills_dir)}",
    ]


def _codex_mcp_lines(home: Path) -> List[str]:
    """Register the merged server in a Codex harness home.

    Codex reads MCP servers from ``$CODEX_HOME/config.toml``.  Keep the rest
    of that user-owned file byte-for-byte and replace only tables owned by
    this installer (including the two superseded server names).
    """
    import re

    path = home / "config.toml"
    try:
        text = fsplan.read_text(path) or ""
    except (OSError, ValueError):
        text = ""
    for name in (*LEGACY_MCP_NAMES, MCP_NAME):
        table = re.escape(name)
        text = re.sub(
            rf"(?ms)^\[mcp_servers\.{table}(?:\.[^\]]+)?\]\s*.*?"
            rf"(?=^\[(?!mcp_servers\.{table}(?:\.|\]))|\Z)",
            "",
            text,
        )
    server = mcp_server_def()
    block = (
        f"[mcp_servers.{MCP_NAME}]\n"
        f"command = {json.dumps(server['command'])}\n"
        f"args = {json.dumps(server.get('args', []))}\n"
        # Codex passes explicitly allow-listed parent variables to stdio MCP
        # processes.  These keep CLI and MCP calls on the same session scope
        # and the same daemon instance (see MCP_SESSION_ENV).
        f"env_vars = {json.dumps(list(MCP_SESSION_ENV))}\n"
    )
    text = text.rstrip()
    fsplan.write_text(path, f"{text}\n\n{block}" if text else block)
    return [f"mcp server {MCP_NAME!r} -> {path}"]


def _json_mcp_lines(home: Path) -> List[str]:
    """Register the merged server in a harness-owned JSON home.

    Kimi Code and Cursor Agent both use the Claude-compatible ``mcpServers``
    document -- Kimi under its profile home, Cursor under the machine-wide
    :func:`cursor_home`.  Their native permission files are different, so
    this helper deliberately touches only the MCP file.
    """
    path = home / "mcp.json"
    settings.merge_mcp_servers_into(
        path, {MCP_NAME: mcp_server_def()}, remove=LEGACY_MCP_NAMES
    )
    return [f"mcp server {MCP_NAME!r} -> {path}"]


def _dsh_mcp_lines(home: Path) -> List[str]:
    """Write the dsh MCP client overlay into the harness profile home.

    dsh reads MCP servers from Cordis patch rows.  The launcher passes this
    overlay with ``--patch`` beside the generated provider overlay (see
    :mod:`dsh_provider`); the server is the stdio bridge with the session
    environment names spelled out because dsh's stdio client merges extra env
    over a scrubbed environment.
    """
    server = mcp_server_def()
    text = dsh_provider.mcp_patch_text(
        server["command"], server.get("args", []), MCP_SESSION_ENV
    )
    path = home / dsh_provider.INSTALL_PATCH_FILE
    fsplan.mkdir(home)
    fsplan.write_text(path, text)
    return [f"mcp server {MCP_NAME!r} -> {path}"]


def devin_home() -> Path:
    """Devin's machine-wide config home.

    Devin is the one declared harness with no per-profile home, and that is a
    property of the harness rather than a gap in this installer: no
    environment variable relocates it (see the ``devin`` entry in
    ``harnesses.yaml`` for the measurement). So a profile install has two
    honest options -- write where devin actually reads, or write into a
    profile child devin never opens. This picks the first, and every line it
    returns says ``machine-wide`` so the caller is not misled into thinking a
    profile install isolated anything.

    The layout differs by platform, so both are resolved rather than
    assumed: ``APPDATA\\devin`` on Windows, ``~/.config/devin`` elsewhere
    (which is where ``XDG_CONFIG_HOME`` would put it on a platform that
    honours it).

    ``CLAUNCH_DEVIN_HOME`` overrides the whole thing. It exists because this
    is the only install target that resolves to a *real machine directory
    outside* the throwaway home the test fixture builds -- without it, any
    test that installs a devin profile would write into the developer's own
    devin config and still pass, which is the exact failure the ``home``
    fixture exists to prevent. The fixture sets it for every test.

    The answer goes through :func:`config.guard_home`, like the launcher home
    does: with the fixture's override *unset*, the fallback would still resolve
    to the developer's real ``%APPDATA%\\devin``, and a reproduction that lost
    its isolation would write there silently. The guard turns that into a
    failure at the point of resolution (claunch-r0z6w.1.2, reported by the
    round-2 reviewer whose own probe wrote into the real ``~/.cursor/skills``
    and ``%APPDATA%\\devin/skills`` for exactly this reason).
    """
    override = os.environ.get("CLAUNCH_DEVIN_HOME")
    if override:
        return config.guard_home(Path(override), "devin skills home")
    if sys.platform == "win32":
        roaming = os.environ.get("APPDATA")
        if roaming:
            return config.guard_home(Path(roaming) / "devin", "devin skills home")
    return config.guard_home(Path.home() / ".config" / "devin", "devin skills home")


def cursor_home() -> Path:
    """Where Cursor Agent reads user MCP servers and skills: ``~/.cursor``.

    The ``agent`` harness does declare a ``home_env`` (``CURSOR_CONFIG_DIR``),
    but that variable moves only ``cli-config.json``. The CLI resolves the
    user ``mcp.json`` and the user skill directories from ``os.homedir()``
    directly (measured -- see the ``agent`` entry in ``harnesses.yaml``), so
    an MCP registration written into the profile home is one it never opens.
    A profile install therefore writes here, and says ``machine-wide``, for
    the same reason :func:`devin_home` does.

    ``CLAUNCH_CURSOR_HOME`` overrides it so the test fixture keeps installs
    out of the developer's real ``~/.cursor``. Like :func:`devin_home`, the
    answer is passed through :func:`config.guard_home` so that an unset
    override in an isolated process fails at the point of resolution instead
    of writing to the real ``~/.cursor`` (claunch-r0z6w.1.2).
    """
    override = os.environ.get("CLAUNCH_CURSOR_HOME")
    if override:
        return config.guard_home(Path(override), "cursor skills home")
    return config.guard_home(Path.home() / ".cursor", "cursor skills home")


def _devin_mcp_lines() -> List[str]:
    """Register the merged server where the devin CLI reads MCP servers.

    ``devin mcp add -s user`` writes a ``mcpServers`` document -- the same
    shape Kimi and Cursor Agent use, so the same merge helper applies -- plus
    a ``transport`` key that devin requires on each stdio entry. Written
    directly rather than by shelling out to ``devin mcp add``, so the install
    stays a pure file write and needs no working binary.
    """
    path = devin_home() / "mcp_config.json"
    server = {**mcp_server_def(), "transport": "stdio"}
    settings.merge_mcp_servers_into(
        path, {MCP_NAME: server}, remove=LEGACY_MCP_NAMES
    )
    return [f"mcp server {MCP_NAME!r} -> {path} (machine-wide)"]


def _workflow_lines() -> List[str]:
    """Report the global-layer seeding, in the same voice as the rest.

    Machine-local: the global workflow layer is one directory under the
    launcher home, which is why only the machine-scoped installs (global,
    profile) call this. Saying so on every such install is the point — that
    directory is where a workflow goes to be available from every project,
    and nothing else advertises it.

    An unchanged file gets no line of its own, but total silence reads as an
    omission — so when nothing was seeded or kept, one summary line says the
    layer is already up to date.
    """
    lines = []
    unchanged = 0
    for _, dest, outcome in cflow_install.seed_global_workflows():
        if outcome == cflow_install.SEEDED:
            lines.append(f"workflow -> {dest}")
        elif outcome == cflow_install.KEPT:
            # KEPT is what seeding did; say why, and how to act on it. Only a
            # stale copy — still exactly what we seeded — offers a next step,
            # and the next step is printed so it can be pasted, not guessed.
            why = cflow_install.worktree_state(
                _bundled_src_for(dest), dest, cflow_install.seed_record(dest.parent)
            )
            if why == cflow_install.STALE:
                lines.append(
                    f"workflow -> {dest} (stale; refresh with: "
                    f"claunch cflow update {dest.stem})"
                )
            elif why == cflow_install.EDITED:
                lines.append(f"workflow -> {dest} (kept; yours differs from the packaged one)")
            else:
                lines.append(
                    f"workflow -> {dest} (kept; not ours to tell whether edited — "
                    f"see 'claunch cflow update --help')"
                )
        else:
            unchanged += 1
    if not lines and unchanged:
        lines.append(f"workflow layer -> up to date ({unchanged} workflows)")
    return lines


def _bundled_src_for(dest: Path) -> Path:
    """The packaged file a global-layer copy of ``dest`` came from.

    Seeding copies both ``*.y*ml`` and their ``*_assets```, so the packaged
    counterpart is the same filename under the bundled directory — which is
    the only non-stable mapping (a name that exists in the layer but not in
    the bundle is not a seed at all, and the comparison falls back to the
    copy itself so it reads "unchanged" rather than crashing).
    """
    cand = cflow_state.bundled_workflows_dir() / dest.name
    if cand.exists():
        return cand
    return dest


def install_into_user() -> List[str]:
    """Register the MCP server + every skill for the user, globally.

    The user-scope targets of the default (profile-less) Claude Code setup:
    skills under ``~/.claude/skills``, MCP servers in ``~/.claude.json``.
    Both honour ``CLAUDE_CONFIG_DIR`` when it is set.
    """
    path = config.user_claude_json()
    settings.merge_mcp_servers_into(
        path, {MCP_NAME: claude_mcp_server_def()}, remove=LEGACY_MCP_NAMES
    )
    skills = config.default_config_dir() / "skills"
    return (
        [f"mcp server {MCP_NAME!r} -> {path}"]
        + _skill_lines(skills)
        + _guard_lines(config.default_config_dir() / settings.SETTINGS_FILENAME)
        + _workflow_lines()
        + defender.lines()
    )


def skills_home_for(harness_name: str, home: Path) -> Path:
    """The directory a harness reads its skills from, given its profile home.

    One place, because two callers must agree on it: the install writes there
    (:func:`_profile_lines`) and the check reads there (:func:`check_skills`).
    ``agent`` and ``devin`` resolve their skills from a machine-wide home of
    their own rather than from the profile, so a check that assumed the
    profile home reported every skill missing on a profile that had just been
    installed (claunch-r0z6w.1, found by the round-2 reviewer: 10 of 10
    "missing" on ``agent`` and ``devin`` against a directory holding all 10).
    """
    if harness_name == "agent":
        # Cursor Agent's profile home holds cli-config.json only; MCP servers
        # and user skills are read from ~/.cursor whatever CURSOR_CONFIG_DIR
        # says, so both go there.
        return cursor_home()
    if harness_name == "devin":
        # Devin reads neither a profile child nor Claude Code's files, so the
        # profile-scope targets are its own machine-wide home.
        return devin_home()
    return home


def _profile_lines(profile: Profile) -> List[str]:
    """The profile-scoped writes, routed to the selected harness's home."""
    harness_name = lineage.effective_harness(profile)
    harness = harnesses.get(harness_name)
    assert harness is not None  # effective_harness validates the registry
    home = harness.profile_home(profile.config_dir)
    # Skills normally live inside the harness's profile home; agent and devin
    # redirect it, and the check reads the same answer from the same helper.
    skills_home = skills_home_for(harness_name, home)
    if harness_name == "codex":
        mcp_lines = _codex_mcp_lines(home)
        guard_lines: List[str] = []
    elif harness_name == "kimi":
        mcp_lines = _json_mcp_lines(home)
        guard_lines = []
    elif harness_name == "agent":
        mcp_lines = [
            f"{line} (machine-wide)" for line in _json_mcp_lines(skills_home)
        ]
        guard_lines = []
    elif harness_name == "devin":
        # Its permission format is unmeasured, so no gate guard is claimed.
        mcp_lines = _devin_mcp_lines()
        guard_lines = []
    elif harness_name == "pi":
        # Pi intentionally has no MCP client.  Skills remain useful for the
        # protocol text, but claiming that its MCP tools were installed would
        # make a successful install misleading.
        mcp_lines = ["mcp server skipped (Pi does not support MCP)"]
        guard_lines = []
    elif harness_name in ("dsh-acp", "dsh-tui"):
        mcp_lines = _dsh_mcp_lines(home)
        guard_lines = []
    elif harness_name == harnesses.CLAUDE_HARNESS:
        # Claude Code is the native installer target: its config dir *is*
        # the profile root, so it is the one harness whose files land there,
        # and the only one claunch knows the permission format of.
        settings.merge_mcp_servers(
            profile, {MCP_NAME: claude_mcp_server_def()}, remove=LEGACY_MCP_NAMES
        )
        mcp_lines = [
            f"mcp server {MCP_NAME!r} -> "
            f"{profile.config_dir / settings.CLAUDE_JSON}"
        ]
        guard_lines = _guard_lines(
            profile.config_dir / settings.SETTINGS_FILENAME
        )
    else:
        # A declared harness with no MCP or permission format of its own.
        #
        # This used to be the Claude Code branch, reached by everything the
        # branches above did not name -- so a harness whose author had not
        # written a branch yet silently received Claude Code's `.claude.json`
        # and a gate guard in its profile home, files it never opens. The
        # install printed those writes as successes, so the mistake was
        # invisible from the outside until a session could not find its
        # tools. That is the form this arrived in: devin sat here until
        # claunch-2qr22 gave it a branch, and the next harness would have
        # landed in exactly the same place.
        #
        # Naming the fall-through is the fix. Claiming to have installed
        # something into a harness nobody has taught claunch to speak to is
        # worse than saying nothing was installed, because the caller (and
        # the human reading the output) can act on the second and not the
        # first. Skills still go to the harness's profile home below: that
        # path is the declared convention for any harness with a home_env,
        # so it is a default rather than a guess.
        mcp_lines = [
            f"mcp server skipped ({harness_name!r} declares no MCP format)"
        ]
        guard_lines = []
    return (
        mcp_lines
        + _skill_lines(skills_home / "skills")
        + guard_lines
    )


def install_into_profile(profile: Profile) -> List[str]:
    """Register the MCP server + every skill inside a profile's config dir."""
    return _profile_lines(profile) + _workflow_lines() + defender.lines()


def install_into_all_profiles() -> List[str]:
    """A profile install into every existing profile, in one pass.

    A profile is an isolated ``CLAUDE_CONFIG_DIR``, so a global install never
    reaches it — covering every profile means writing each in turn. The user's
    own global setup is deliberately not touched; that stays ``--global``'s
    job. The workflow layer is machine-wide and is seeded once rather than
    re-reported per profile — and not at all when there is no profile to
    install into.
    """
    from . import profile as profile_mod

    lines: List[str] = []
    for p in profile_mod.list_all():
        lines += _profile_lines(p)
    if not lines:
        return []
    return lines + _workflow_lines() + defender.lines()


def install_into_project(project_dir: Path) -> List[str]:
    """Register the MCP server (.mcp.json) + every skill (.claude/skills).

    Writes nothing outside ``project_dir`` — in particular it does not seed
    the global workflow layer; that is the global/profile installs' job
    (``claunch install`` prints a hint when the layer is empty).
    """
    fsplan.mkdir(project_dir)
    mcp_path = project_dir / ".mcp.json"
    try:
        text = fsplan.read_text(mcp_path)
        doc = json.loads(text) if text is not None else {}
    except (OSError, ValueError):
        doc = {}
    if not isinstance(doc, dict):
        doc = {}
    servers = doc.setdefault("mcpServers", {})
    if isinstance(servers, dict):
        for name in LEGACY_MCP_NAMES:
            servers.pop(name, None)
        servers[MCP_NAME] = claude_mcp_server_def()
    fsplan.write_text(mcp_path, json.dumps(doc, indent=2) + "\n")
    return (
        [f"mcp server {MCP_NAME!r} -> {mcp_path}"]
        + _skill_lines(project_dir / ".claude" / "skills")
        + _guard_lines(
            project_dir / ".claude" / settings.SETTINGS_FILENAME
        )
    )
