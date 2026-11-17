"""The MCP server instructions stay short and point at the mcp-* prompt
packs that carry the guidance (claunch-8do04).

Claude Code keeps only the first 4096 characters of a server's
instructions; at 5128 the threads section was cut mid-sentence and its
guidance never reached the agent."""

import pytest

from claude_launcher import cflow_watch, mcp_server, prompt_packs, prompt_packs_mcp, threads_mcp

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


def test_the_threads_pack_says_how_to_alert_the_user():
    body = prompt_packs.shipped("mcp-threads").body
    # an existing thread first, a new one with a title the agent chooses
    assert "thread_list" in body and "thread_reply" in body and "thread_open" in body
    assert "notice card" in body
    assert "qa_ask thread=<id>" in body


def test_the_threads_pack_says_how_a_guest_answers_the_user_alone():
    """claunch-ikcvw: a guest that wants only the user to read it writes
    ``@user``; no mention would type the answer into the owner. The rule is
    in the pack, not only in the daemon, because a guest decides to use it."""
    body = prompt_packs.shipped("mcp-threads").body
    assert "`@user`" in body
    assert "names the person reading the\nthread and no session" in body   # the pack wraps its lines
    tools = {t["name"]: t for t in threads_mcp.TOOLS}
    assert "@user" in tools["thread_reply"]["description"]


def test_the_threads_pack_says_an_unmentioned_guest_reply_reaches_the_owner():
    """claunch-ikcvw.1: ``daemon/threads_api.session_mentions`` types a message
    with no mention at all into the owner alone, a guest's replies included
    (pinned from the code side by
    ``test_threads_api.test_user_mention_keeps_a_guest_message_out_of_the_owner_terminal``).
    The pack said the opposite -- "your answer stays in the thread unread
    until it next reads it" -- so a guest who followed it would quietly wake
    the owner, which is the noise ``@user`` exists to avoid."""
    body = prompt_packs.shipped("mcp-threads").body
    assert "stays in\nthe thread unread" not in body
    assert "with no mention at all\n  your answer is typed into the owner alone" in body


def test_the_threads_pack_says_a_diverged_topic_gets_a_new_thread():
    """A thread is one topic: content that left the thread's title goes to a
    new thread, and the alert procedure no longer reuses any open thread
    (claunch-6kns6, s791's th-6ccd3d carried seven other subjects)."""
    body = prompt_packs.shipped("mcp-threads").body
    assert "### One thread, one topic" in body
    assert "diverged" in body and "`thread_open` a new thread" in body
    assert "Use an existing thread only when it is about this subject" in body
    assert "Use an existing thread first" not in body
    tools = {t["name"]: t for t in threads_mcp.TOOLS}
    assert "thread_open" in tools["thread_reply"]["description"]
    assert "diverged" in tools["thread_open"]["description"]


def test_the_threads_pack_says_a_guest_is_named_by_session_not_handle():
    """claunch-u3hmg: ``threads_api`` resolves a guest against this daemon's
    own session names (``known``) and answers 404 for a mesh handle, which is
    what ``reviewer-ensure`` used to emit. The pack carried only "another
    session", so a reader chose the handle it had just read off the roster."""
    body = prompt_packs.shipped("mcp-threads").body
    assert "**session name**" in body
    assert "no session '...' on this daemon" in body
    # a session of another daemon: only qualified by its daemon (claunch-zh0l8)
    assert "`<session>@<daemon>`" in body
    assert "a bare handle or a remote session name without its daemon" in body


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
    for tool in ("runs", "subscribe", "unsubscribe", "subscriptions"):
        assert tool in body
    names = {t["name"] for t in mcp_server.TOOLS}
    assert {"runs", "subscribe", "unsubscribe", "subscriptions"} <= names


def test_the_cflow_watch_pack_quotes_the_frame_the_daemon_composes():
    """The pack tells the agent which block to trust; a frame change on the
    daemon side must not leave the pack describing a block that never comes."""
    block = cflow_watch.compose_block("s1", ["kid [1] reported node=a outcome=ok"])
    body = prompt_packs.shipped("mcp-cflow-watch").body
    for line in ("# claunch cflow: watch -- machine-generated, not typed by the user",
                 "watcher:", "events:"):
        assert line in block
        assert line in body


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
