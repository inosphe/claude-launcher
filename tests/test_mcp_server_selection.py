"""Per-session MCP server selection (claunch-lbkt6).

A claude session on a profile normally attaches every MCP server the profile
declares in its ``.claude.json`` (and any project ``.mcp.json``). A profile
can leave servers out by default (``profiles.<name>.mcp_servers_exclude``),
and a session can pick its own list (``--mcp-servers``, the spawn tool's
``mcp_servers``, the web form's boxes). With a selection active the launch
pins Claude to exactly those servers through ``--mcp-config`` and
``--strict-mcp-config``; with none it leaves the command line as it was.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from claude_launcher import cli, profile, spawn, store
from claude_launcher.daemon import api, harness, mcp_ready, profile_facts
from claude_launcher.daemon.harness import HarnessError, SessionDef

SERVERS = {
    "claunch": {"type": "http", "url": "http://127.0.0.1:8378/mcp"},
    "varco-sound": {"type": "http", "url": "https://sound.varco.ai/api/mcp"},
}


def _claude_profile(name: str = "sh", doc: dict | None = None):
    p = profile.create(name)
    payload = {"mcpServers": SERVERS} if doc is None else doc
    (p.config_dir / ".claude.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )
    return p


def _sdef(**extra) -> SessionDef:
    return harness.normalize(
        SessionDef(name="x", profile="sh", cwd=".", **extra)
    )


def _selection_file(argv):
    assert "--strict-mcp-config" in argv
    i = argv.index("--mcp-config")
    path = argv[i + 1]
    return path, json.loads(open(path, encoding="utf-8").read())


# --------------------------------------------------------------------------- #
# the session definition
# --------------------------------------------------------------------------- #
def test_session_def_roundtrips_the_selection():
    sdef = SessionDef(name="x", profile="sh:claude", cwd="/tmp",
                      mcp_servers=("claunch",))
    assert "mcp_servers" in sdef.to_dict()
    assert SessionDef.from_dict(sdef.to_dict()).mcp_servers == ("claunch",)
    # Absent is not the same as "none": an old record keeps no key.
    bare = SessionDef(name="x")
    assert "mcp_servers" not in bare.to_dict()
    assert SessionDef.from_dict({"name": "x"}).mcp_servers is None
    assert SessionDef.from_dict({"name": "x", "mcp_servers": []}).mcp_servers == ()
    assert SessionDef.from_dict(
        {"name": "x", "mcp_servers": "none"}
    ).mcp_servers == ()
    assert SessionDef.from_dict(
        {"name": "x", "mcp_servers": "claunch, varco-sound"}
    ).mcp_servers == ("claunch", "varco-sound")


def test_the_selection_is_claude_only(home, tmp_path):
    p = profile.create("other")
    store.update(lambda doc: doc.setdefault("profiles", {})["other"].update(
        {"harness": "codex"}
    ))
    with pytest.raises(HarnessError, match="claude harness"):
        harness.normalize(
            SessionDef(name="x", profile="other", cwd=str(tmp_path),
                       mcp_servers=("claunch",))
        )


# --------------------------------------------------------------------------- #
# the launch command
# --------------------------------------------------------------------------- #
def test_no_selection_and_no_profile_exclusion_leaves_the_command_unchanged(
    home, tmp_path
):
    _claude_profile()
    sdef = _sdef()
    argv, _, _ = harness.build_command(sdef)
    assert "--mcp-config" not in argv
    assert "--strict-mcp-config" not in argv


def test_an_explicit_selection_pins_claude_to_those_servers(home, tmp_path):
    _claude_profile()
    sdef = _sdef(mcp_servers=("claunch",))
    argv, _, _ = harness.build_command(sdef)
    _, doc = _selection_file(argv)
    assert set(doc["mcpServers"]) == {"claunch"}
    # The definition keeps the selection for a restore.
    restored = SessionDef.from_dict(sdef.to_dict())
    argv2, _, _ = harness.build_command(restored, restoring=True)
    _, doc2 = _selection_file(argv2)
    assert set(doc2["mcpServers"]) == {"claunch"}


def test_an_empty_selection_attaches_no_servers(home, tmp_path):
    _claude_profile()
    argv, _, _ = harness.build_command(_sdef(mcp_servers=()))
    _, doc = _selection_file(argv)
    assert doc == {"mcpServers": {}}


def test_profile_default_exclusion_keeps_the_server_out(home, tmp_path):
    _claude_profile()
    store.set_profile_field("sh", "mcp_servers_exclude", ["varco-sound"])
    argv, _, _ = harness.build_command(_sdef())
    _, doc = _selection_file(argv)
    assert set(doc["mcpServers"]) == {"claunch"}


def test_an_explicit_selection_can_opt_back_in(home, tmp_path):
    _claude_profile()
    store.set_profile_field("sh", "mcp_servers_exclude", ["varco-sound"])
    argv, _, _ = harness.build_command(
        _sdef(mcp_servers=("claunch", "varco-sound"))
    )
    _, doc = _selection_file(argv)
    assert set(doc["mcpServers"]) == {"claunch", "varco-sound"}


# --------------------------------------------------------------------------- #
# the opening wait follows the selection
# --------------------------------------------------------------------------- #
def test_opening_wait_covers_only_the_selected_servers(home, tmp_path):
    _claude_profile()
    claunch_only = mcp_ready.plan_for(_sdef(mcp_servers=("claunch",)))
    assert claunch_only.signal is True
    assert claunch_only.settle == 0.0

    other_only = mcp_ready.plan_for(_sdef(mcp_servers=("varco-sound",)))
    assert other_only.signal is False
    assert other_only.settle == mcp_ready.SETTLE

    assert not mcp_ready.plan_for(_sdef(mcp_servers=())).waits

    store.set_profile_field("sh", "mcp_servers_exclude", ["varco-sound"])
    default = mcp_ready.plan_for(_sdef())
    assert default.signal is True
    assert default.settle == 0.0


# --------------------------------------------------------------------------- #
# profile listing and defaults
# --------------------------------------------------------------------------- #
class _Request:
    def __init__(self):
        self.app = {"profile_facts": profile_facts.ProfileFacts(interval=0)}


def _profile_row(name: str) -> dict:
    body = json.loads(asyncio.run(api.h_profiles(_Request())).text)
    rows = [r for r in body["profile_details"]
            if r.get("name") == name and r.get("explicit") is False]
    assert rows, name
    return rows[0]


def test_the_profile_listing_publishes_servers_and_exclusions(home):
    _claude_profile()
    row = _profile_row("sh")
    assert sorted(row["mcp_servers"]) == ["claunch", "varco-sound"]
    assert row["mcp_servers_excluded"] == []

    store.set_profile_field("sh", "mcp_servers_exclude", ["varco-sound"])
    row = _profile_row("sh")
    assert row["mcp_servers_excluded"] == ["varco-sound"]


def test_the_session_listing_projection_carries_the_selection():
    """The spawn form seeds a child's MCP boxes from the parent row in the
    session list, which keeps only RAIL_FIELDS; an explicit selection left out
    of that whitelist reaches the form as undefined."""
    assert "mcp_servers" in api.RAIL_FIELDS
    assert "mcp_servers" in api.LISTING_FIELDS


def test_the_cli_sets_the_profile_exclusion(home, capsys):
    _claude_profile()
    rc = cli._cmd_mcp_servers(
        cli.build_parser().parse_args(["mcp-servers", "sh", "--exclude", "varco-sound"])
    )
    assert rc == 0
    assert mcp_ready.profile_default_excluded("sh") == ["varco-sound"]
    out = capsys.readouterr().out
    assert "varco-sound" in out and "off" in out

    cli._cmd_mcp_servers(
        cli.build_parser().parse_args(["mcp-servers", "sh", "--clear"])
    )
    assert mcp_ready.profile_default_excluded("sh") == []


# --------------------------------------------------------------------------- #
# spawn policy and the CLI
# --------------------------------------------------------------------------- #
PARENT = {
    "name": "lead", "harness": "claude", "profile": "work",
    "cwd": ".", "args": [], "env": {}, "mcp_servers": ["claunch"],
}


def test_spawn_inherits_and_gates_the_selection(home):
    profile.create("work")
    store.update(lambda doc: doc.update({"spawn": {"allow_args": False}}))
    policy = spawn.SpawnPolicy.load()
    inherited = spawn.check(policy, {}, parent=PARENT, depth=0)
    assert inherited["mcp_servers"] == ["claunch"]
    with pytest.raises(spawn.SpawnDenied, match="allow_args"):
        spawn.check(policy, {"mcp_servers": []}, parent=PARENT, depth=0)

    store.update(lambda doc: doc.update({"spawn": {"allow_args": True}}))
    policy = spawn.SpawnPolicy.load()
    cleared = spawn.check(
        policy, {"mcp_servers": ["claunch", "varco-sound"]}, parent=PARENT, depth=0
    )
    assert cleared["mcp_servers"] == ["claunch", "varco-sound"]
    none = spawn.check(policy, {"mcp_servers": []}, parent=PARENT, depth=0)
    assert none["mcp_servers"] == []


def test_the_cli_accepts_the_mcp_servers_flag(home):
    parser = cli.build_parser()
    args = parser.parse_args(
        ["new-session", "--profile", "sh", "--mcp-servers", "claunch,varco-sound"]
    )
    assert args.mcp_servers == "claunch,varco-sound"
    assert parser.parse_args(["spawn", "--mcp-servers", "none"]).mcp_servers == "none"
    assert parser.parse_args(["new-session", "--profile", "sh"]).mcp_servers is None


def test_the_mcp_spawn_tool_offers_and_forwards_mcp_servers():
    from claude_launcher import mesh_mcp

    tool = next(t for t in mesh_mcp.TOOLS if t["name"] == "spawn")
    assert "mcp_servers" in tool["inputSchema"]["properties"]
    assert "mcp_servers" in mesh_mcp._SPAWN_KEYS
