"""The MCP server instructions stay short and point at the mcp-* prompt
packs that carry the guidance (claunch-8do04).

Claude Code keeps only the first 4096 characters of a server's
instructions; at 5128 the threads section was cut mid-sentence and its
guidance never reached the agent."""

import pytest

from claude_launcher import cflow_watch, mcp_server, prompt_packs, prompt_packs_mcp

#: What a client is measured to keep (Claude Code: 4096); the budget leaves
#: room under it so one more pointer does not tip the tail off again.
BUDGET = 3200

MCP_PACKS = ["mcp-threads", "mcp-qa", "mcp-sim"]


def test_the_vm_family_points_at_its_pack():
    assert "'mcp-vm'" in mcp_server.SERVER.instructions
    assert prompt_packs.shipped("mcp-vm").title.startswith("MCP")


def test_the_merged_instructions_fit_the_client_window():
    assert len(mcp_server.SERVER.instructions) <= BUDGET


@pytest.mark.parametrize("pack_id", MCP_PACKS)
def test_each_tool_family_points_at_its_shipped_default_pack(pack_id):
    assert f"'{pack_id}'" in mcp_server.SERVER.instructions
    assert pack_id in prompt_packs.shipped_default_packs()
    pack = prompt_packs.shipped(pack_id)
    assert pack.title.startswith("MCP")


def test_prompt_pack_reads_a_pack_and_lists_them(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(prompt_packs_mcp, "_workspace", lambda: None)
    names = {t["name"] for t in mcp_server.TOOLS}
    assert "prompt_pack" in names
    doc = mcp_server.SERVER.dispatch("prompt_pack", {"id": "mcp-qa"})
    assert doc["id"] == "mcp-qa" and doc["source"] == prompt_packs.PACKAGE
    assert "qa_ask" in doc["body"]
    listed = {p["id"] for p in mcp_server.SERVER.dispatch("prompt_pack", {})["packs"]}
    assert set(MCP_PACKS) <= listed
    with pytest.raises(prompt_packs_mcp.PromptPackMcpError):
        mcp_server.SERVER.dispatch("prompt_pack", {"id": "no-such-pack"})


def test_the_cflow_watch_pack_ships_loadable_but_not_in_the_opening():
    """Watching another session's run is a supervisor's job, not every
    session's: the pack ships and is named by the instructions, and a session
    loads it through rebrief when it first uses the family -- so it is not a
    default pack (claunch-ijg51.1.1)."""
    pack = prompt_packs.shipped("mcp-cflow-watch")
    assert pack.title.startswith("MCP")
    assert "'mcp-cflow-watch'" in mcp_server.SERVER.instructions
    assert "mcp-cflow-watch" not in prompt_packs.shipped_default_packs()
    assert "mcp-cflow-watch" in prompt_packs.mcp_ids()
    # loadable_copy is the on-demand path; it refuses anything but mcp- packs
    assert prompt_packs.loadable_copy(None, "mcp-cflow-watch").body == pack.body
    body = pack.body
    for tool in ("runs", "subscribe", "unsubscribe", "subscriptions", "run_find"):
        assert tool in body
    names = {t["name"] for t in mcp_server.TOOLS}
    assert {"runs", "subscribe", "unsubscribe", "subscriptions", "run_find"} <= names


def test_the_cflow_watch_pack_quotes_the_frame_the_daemon_composes():
    """The pack tells the agent which block to trust; a frame change on the
    daemon side must not leave the pack describing a block that never comes."""
    block = cflow_watch.compose_block("s1", ["kid [1] reported node=a outcome=ok"])
    body = prompt_packs.shipped("mcp-cflow-watch").body
    lines = block.splitlines()
    header = next(ln for ln in lines if ln.startswith("# "))
    assert header in body
    # the field names of the lines under the header, as the daemon writes them
    for line in lines[lines.index(header) + 1:]:
        if line.startswith("- ") or line == "---":
            continue
        assert line.split(" ", 1)[0] in body, line


def test_the_cflow_watch_pack_does_not_promise_a_gates_only_delivery():
    """A subscription's row names its kinds explicitly, and the gate filter
    runs only when kinds is None (``cflow_watch.reading``), so the default
    delivery can carry a pacing ``waiting``. The pack says so instead of
    telling the agent pacing is filtered out (claunch-ijg51.1.2)."""
    body = prompt_packs.shipped("mcp-cflow-watch").body
    assert "filtered out" not in body
    assert "kind=pause" in body
    assert "claunch-ijg51.1.2" in body


def test_the_instructions_say_to_load_a_missing_pack_through_rebrief():
    """A pack unticked at creation is loaded on demand, like a skill
    (claunch-6esft): the instructions name the rebrief tool's 'pack'."""
    text = mcp_server.SERVER.instructions
    assert "call rebrief with\npack=<id>" in text
    assert "whether or not it was ticked at creation" in text
    names = {t["name"]: t for t in mcp_server.TOOLS}
    assert "pack" in names["rebrief"]["inputSchema"]["properties"]
