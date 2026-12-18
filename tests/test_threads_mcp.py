"""MCP tools for session threads (threads_mcp.py, claunch-doj98): every call
is the calling session, and reads name it as the reader."""

from urllib.parse import parse_qs, urlsplit

import pytest

from claude_launcher import prompt_packs, mcp_server, threads_mcp


class Client:
    def __init__(self):
        self.calls = []

    def get(self, path):
        self.calls.append(("GET", path))
        return {"threads": []}

    def post(self, path, body):
        self.calls.append(("POST", path, body))
        return {"thread": {"id": "th-1"}}


def test_tools_are_registered():
    names = {t["name"] for t in mcp_server.TOOLS}
    assert {"thread_list", "thread_read", "thread_reply", "thread_open", "thread_close"} <= names
    assert "[claunch thread" in threads_mcp.INSTRUCTIONS


def test_the_instructions_point_at_the_threads_pack():
    """The server instructions point at the mcp-threads pack (claunch-8do04)."""
    assert "'mcp-threads'" in threads_mcp.INSTRUCTIONS
    prompt_packs.shipped("mcp-threads")


def test_calls_carry_the_session(monkeypatch):
    client = Client()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    threads_mcp.call_tool("thread_list", {})
    assert parse_qs(urlsplit(client.calls[-1][1]).query) == {"session": ["s7"], "closed": ["0"]}
    threads_mcp.call_tool("thread_list", {"closed": True})
    assert parse_qs(urlsplit(client.calls[-1][1]).query)["closed"] == ["1"]
    threads_mcp.call_tool("thread_read", {"thread_id": "th-1", "after": 4})
    path = urlsplit(client.calls[-1][1])
    assert path.path == "/api/threads/th-1" and parse_qs(path.query) == {"reader": ["s7"], "after": ["4"]}
    threads_mcp.call_tool("thread_reply", {"thread_id": "th-1", "text": "done"})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/messages", {"session": "s7", "text": "done"})
    threads_mcp.call_tool("thread_open", {"title": "side", "text": "hi"})
    assert client.calls[-1] == ("POST", "/api/threads", {"session": "s7", "title": "side", "text": "hi"})
    threads_mcp.call_tool("thread_close", {"thread_id": "th-1"})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/close", {"session": "s7"})


def test_thread_ask_withdraw_cancels_by_message_id_with_a_reason(monkeypatch):
    """claunch-8aw16.14: the asking session calls its own ask off by the ask's
    message id, always as a cancel carrying the reason."""
    client = Client()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    assert "thread_ask_withdraw" in {t["name"] for t in mcp_server.TOOLS}
    threads_mcp.call_tool("thread_ask_withdraw",
                          {"thread_id": "th-1", "message": "m-1a2b3c4d", "reason": "다른 경로로 답을 얻음"})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/asks/m-1a2b3c4d/withdraw",
                                {"session": "s7", "kind": "cancel", "text": "다른 경로로 답을 얻음"})
    with pytest.raises(threads_mcp.ThreadMcpError, match="reason"):
        threads_mcp.call_tool("thread_ask_withdraw", {"thread_id": "th-1", "message": "m-1a2b3c4d"})
    with pytest.raises(threads_mcp.ThreadMcpError, match="message"):
        threads_mcp.call_tool("thread_ask_withdraw", {"thread_id": "th-1", "message": "12", "reason": "x"})


def test_needs_a_session_and_a_thread_id(monkeypatch):
    monkeypatch.delenv("CLAUNCH_SESSION", raising=False)
    with pytest.raises(threads_mcp.ThreadMcpError, match="CLAUNCH_SESSION"):
        threads_mcp.call_tool("thread_list", {})
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    monkeypatch.setattr(threads_mcp, "_client", lambda: Client())
    with pytest.raises(threads_mcp.ThreadMcpError, match="thread_id"):
        threads_mcp.call_tool("thread_reply", {"text": "x"})


# -- images on the agent's message (claunch-euaz6) ---------------------------

PNG = bytes.fromhex("89504e470d0a1a0a") + b"a pretend png body"
JPEG = b"\xff\xd8\xff\xe0" + b"a pretend jpeg body"
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"body"


class UploadClient(Client):
    def request(self, method, path, *, data=None, content_type=None):
        self.calls.append((method, path, content_type, data))
        return {"id": f"{len(self.calls):020x}.png", "bytes": len(data), "type": content_type}


def test_images_are_uploaded_then_named_on_the_message(monkeypatch, tmp_path):
    client = UploadClient()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    (tmp_path / "chart.png").write_bytes(PNG)
    (tmp_path / "photo.webp").write_bytes(JPEG)          # the type comes from the bytes, not the name
    (tmp_path / "w.bin").write_bytes(WEBP)

    threads_mcp.call_tool("thread_reply", {"thread_id": "th-1", "text": "see",
                                           "images": [str(tmp_path / "chart.png"), str(tmp_path / "photo.webp")]})
    assert client.calls[0] == ("POST", "/api/threads/images", "image/png", PNG)
    assert client.calls[1] == ("POST", "/api/threads/images", "image/jpeg", JPEG)
    assert client.calls[2] == ("POST", "/api/threads/th-1/messages",
                               {"session": "s7", "text": "see", "images": [f"{1:020x}.png", f"{2:020x}.png"]})

    client.calls.clear()
    threads_mcp.call_tool("thread_reply", {"thread_id": "th-1", "images": [str(tmp_path / "w.bin")]})
    assert client.calls[0][2] == "image/webp"
    assert client.calls[1] == ("POST", "/api/threads/th-1/messages",
                               {"session": "s7", "text": "", "images": [f"{1:020x}.png"]})

    client.calls.clear()
    threads_mcp.call_tool("thread_open", {"title": "Chart", "images": [str(tmp_path / "chart.png")]})
    assert client.calls[1] == ("POST", "/api/threads",
                               {"session": "s7", "title": "Chart", "images": [f"{1:020x}.png"]})


def test_bad_images_post_nothing(monkeypatch, tmp_path):
    """Every file is checked before the first upload: a bad one refuses the
    call and nothing reaches the daemon."""
    client = UploadClient()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    good = tmp_path / "ok.png"
    good.write_bytes(PNG)
    (tmp_path / "notes.txt").write_text("hello")
    cases = [
        ([str(good), str(tmp_path / "missing.png")], "cannot read"),
        ([str(good), str(tmp_path / "notes.txt")], "not a PNG, JPEG, GIF or WebP"),
        ([str(tmp_path)], "not a file"),
        ([str(good)] * (threads_mcp.MAX_IMAGES + 1), "at most"),
        ("ok.png", "list of image file paths"),
    ]
    for images, why in cases:
        with pytest.raises(threads_mcp.ThreadMcpError, match=why):
            threads_mcp.call_tool("thread_reply", {"thread_id": "th-1", "text": "x", "images": images})
    with pytest.raises(threads_mcp.ThreadMcpError, match="text or images"):
        threads_mcp.call_tool("thread_reply", {"thread_id": "th-1"})
    monkeypatch.setattr(threads_mcp, "MAX_IMAGE_BYTES", len(PNG) - 1)
    with pytest.raises(threads_mcp.ThreadMcpError, match="larger than"):
        threads_mcp.call_tool("thread_open", {"title": "t", "images": [str(good)]})
    assert client.calls == []


def test_the_tools_and_the_pack_name_images():
    tools = {t["name"]: t for t in threads_mcp.TOOLS}
    for name in ("thread_reply", "thread_open"):
        assert tools[name]["inputSchema"]["properties"]["images"]["type"] == "array"
    assert tools["thread_reply"]["inputSchema"]["required"] == ["thread_id"]
    assert "`images`" in prompt_packs.shipped("mcp-threads").body


def test_an_image_goes_through_the_real_upload_route(monkeypatch, tmp_path):
    """End to end over HTTP: the daemon client sends the file as a raw body
    under its media type, the staging route takes it, and the post keeps it
    with the thread on the agent's message."""
    import asyncio
    import threading

    from aiohttp import web

    from claude_launcher import daemon_client
    from claude_launcher.daemon import api, thread_images, threads_api
    from claude_launcher.threads import store as S

    class Manager:
        def get(self, name):
            if name != "s7":
                raise KeyError(name)
            return object()

    app = web.Application()
    app["manager"] = Manager()
    threads = threads_api.install(app, S.ThreadStore(tmp_path / "threads.sqlite3"))
    app.router.add_post("/api/threads/images", api.h_opening_image_upload)

    loop = asyncio.new_event_loop()
    runner = web.AppRunner(app)
    loop.run_until_complete(runner.setup())
    site = web.TCPSite(runner, "127.0.0.1", 0)
    loop.run_until_complete(site.start())
    port = site._server.sockets[0].getsockname()[1]
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    try:
        client = daemon_client.DaemonClient(f"http://127.0.0.1:{port}", "tok", actor="")
        monkeypatch.setattr(threads_mcp, "_client", lambda: client)
        monkeypatch.setenv("CLAUNCH_SESSION", "s7")
        (tmp_path / "chart.png").write_bytes(PNG)
        res = threads_mcp.call_tool("thread_open", {"title": "Chart", "text": "here", "full": True,
                                                    "images": [str(tmp_path / "chart.png")]})
        img = res["message"]["images"][0]
        assert res["message"]["author"] == "agent" and img["type"] == "image/png"
        assert (thread_images.folder() / img["name"]).read_bytes() == PNG
        assert threads.has_image(res["thread"]["id"], img["name"])
    finally:
        asyncio.run_coroutine_threadsafe(runner.cleanup(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)
        t.join(10)
        loop.close()


def test_invite_and_uninvite_carry_the_session(monkeypatch):
    """claunch-p9wes: thread_invite names the guest; thread_uninvite removes
    one, or without a session leaves the thread as this session."""
    client = Client()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    names = {t["name"] for t in mcp_server.TOOLS}
    assert {"thread_invite", "thread_uninvite"} <= names
    threads_mcp.call_tool("thread_invite", {"thread_id": "th-1", "session": " s8 "})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/guests", {"session": "s7", "guest": "s8"})
    threads_mcp.call_tool("thread_uninvite", {"thread_id": "th-1", "session": "s8"})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/guests/s8/remove", {"session": "s7"})
    threads_mcp.call_tool("thread_uninvite", {"thread_id": "th-1"})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/guests/s7/remove", {"session": "s7"})
    with pytest.raises(threads_mcp.ThreadMcpError, match="session is required"):
        threads_mcp.call_tool("thread_invite", {"thread_id": "th-1"})


def test_invite_carries_the_guests_first_request(monkeypatch):
    """claunch-8aw16.13: thread_invite takes the guest's first request and
    passes it on; its description says the text is posted to the thread as a
    message naming the guest (not carried by the invite block), and an empty
    value sends no field."""
    client = Client()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    threads_mcp.call_tool("thread_invite", {"thread_id": "th-1", "session": "s8",
                                            "first_request": "review the plan"})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/guests",
                                {"session": "s7", "guest": "s8", "first_request": "review the plan"})
    threads_mcp.call_tool("thread_invite", {"thread_id": "th-1", "session": "s8", "first_request": ""})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/guests", {"session": "s7", "guest": "s8"})
    tools = {t["name"]: t for t in threads_mcp.TOOLS}
    prop = tools["thread_invite"]["inputSchema"]["properties"]["first_request"]
    assert prop["type"] == "string"
    desc = tools["thread_invite"]["description"]
    assert "posted to the thread as the inviter's message naming the guest" in desc
    assert "invite block itself does not carry it" in desc


def test_invite_and_brief_carry_the_role(monkeypatch):
    """claunch-c6uni: thread_invite passes the role (preset, brief) and
    thread_guest_brief rewrites it."""
    client = Client()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    threads_mcp.call_tool("thread_invite", {"thread_id": "th-1", "session": "s8", "preset": "collaborator"})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/guests",
                                {"session": "s7", "guest": "s8", "preset": "collaborator"})
    threads_mcp.call_tool("thread_guest_brief", {"thread_id": "th-1", "session": "s8", "brief": "do step 2"})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/guests/s8/brief", {"session": "s7", "brief": "do step 2"})
    threads_mcp.call_tool("thread_guest_brief", {"thread_id": "th-1", "session": "s8"})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/guests/s8/brief", {"session": "s7"})
    with pytest.raises(threads_mcp.ThreadMcpError, match="session is required"):
        threads_mcp.call_tool("thread_guest_brief", {"thread_id": "th-1"})
    tools = {t["name"]: t for t in threads_mcp.TOOLS}
    assert tools["thread_invite"]["inputSchema"]["properties"]["preset"]["enum"] == [
        "reviewer", "investigator", "collaborator", "custom"]
    assert "thread_guest_brief" in {t["name"] for t in mcp_server.TOOLS}


def test_thread_ask_posts_to_the_asks_route(monkeypatch):
    """claunch-etw0s: thread_ask posts a kind 'ask' through the asks route,
    carrying the session; defaults to an approve ask."""
    client = Client()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    threads_mcp.call_tool("thread_ask", {"thread_id": "th-1", "text": "이대로 진행?"})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/asks",
                                {"session": "s7", "text": "이대로 진행?", "type": "approve"})
    threads_mcp.call_tool("thread_ask", {"thread_id": "th-1", "text": "어느 쪽?", "type": "choice",
                                         "choices": ["a", "b"]})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/asks",
                                {"session": "s7", "text": "어느 쪽?", "type": "choice",
                                 "choices": ["a", "b"]})
    with pytest.raises(threads_mcp.ThreadMcpError, match="thread_id"):
        threads_mcp.call_tool("thread_ask", {"text": "no thread"})


def test_thread_ask_is_a_registered_tool_with_its_types():
    tools = {t["name"]: t for t in threads_mcp.TOOLS}
    ask = tools["thread_ask"]
    # text is not required any more: the gate form carries no question of its
    # own (claunch-1kd6q), and the daemon refuses a call with neither
    assert ask["inputSchema"]["required"] == ["thread_id"]
    assert "gate" in ask["inputSchema"]["properties"]
    assert ask["inputSchema"]["properties"]["type"]["enum"] == ["approve", "choice", "text"]
    assert "QA" in ask["description"]            # the lighter-than-qa_ask line is told


def test_a_gate_ask_sends_the_gate_and_the_cwd(monkeypatch, tmp_path):
    """claunch-1kd6q: thread_ask(gate=...) posts the gate id with the agent's
    working directory -- the one its flow_* tools read the run from -- and
    sends no free-form question with it."""
    import os

    client = Client()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    monkeypatch.chdir(tmp_path)
    threads_mcp.call_tool("thread_ask", {"thread_id": "th-1", "gate": "ask2-abc"})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/asks",
                                {"session": "s7", "gate": "ask2-abc", "cwd": os.getcwd()})
    threads_mcp.call_tool("thread_ask", {"thread_id": "th-1", "text": "q"})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/asks",
                                {"session": "s7", "text": "q", "type": "approve"})
    tools = {t["name"]: t for t in threads_mcp.TOOLS}
    schema = tools["thread_ask"]["inputSchema"]
    assert "gate" in schema["properties"]
    assert schema["required"] == ["thread_id"]     # text is not required when a gate is posted
    assert "cflow run" in tools["thread_ask"]["description"]


def test_a_child_gate_ask_sends_the_child_scope(monkeypatch, tmp_path):
    """claunch-sfyz8: a parent posts a waiting child's gate by naming the child
    with 'scope'; the daemon reads the gate from that child's own run, so the
    parent's cwd is not what decides it."""
    import os

    client = Client()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    monkeypatch.chdir(tmp_path)
    threads_mcp.call_tool("thread_ask",
                          {"thread_id": "th-1", "gate": "ask2-abc", "scope": "s9"})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/asks",
                                {"session": "s7", "gate": "ask2-abc", "cwd": os.getcwd(),
                                 "scope": "s9"})
    schema = {t["name"]: t for t in threads_mcp.TOOLS}["thread_ask"]["inputSchema"]
    assert "scope" in schema["properties"] and "child" in schema["properties"]["scope"]["description"]


def test_a_reply_names_the_message_it_answers(monkeypatch):
    """claunch-vkkmp: every message carries an id (thread_read reports it as
    ``id``), thread_reply takes that id as ``reply_to``, and the pack says a
    reply that names no session reaches the message's author."""
    client = Client()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    threads_mcp.call_tool("thread_reply", {"thread_id": "th-1", "text": "답", "reply_to": "m-1a2b3c4d"})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/messages",
                                {"session": "s7", "text": "답", "reply_to": "m-1a2b3c4d"})
    tools = {t["name"]: t for t in threads_mcp.TOOLS}
    assert "reply_to" in tools["thread_reply"]["inputSchema"]["properties"]
    assert "reply_to" in tools["thread_reply"]["description"]
    body = prompt_packs.shipped("mcp-threads").body
    assert "m-xxxxxxxx" in body and "reply_to" in body


def test_a_reply_to_a_closed_thread_says_it_stayed_closed(monkeypatch):
    """claunch-8aw16.16: an agent's reply does not reopen a closed thread, so
    the write's answer has to say that -- silence would read as "it is open
    again". An open thread's answer gains nothing."""
    class ClosedClient(Client):
        def post(self, path, body):
            self.calls.append(("POST", path, body))
            return {"thread": {"id": "th-1", "status": "closed"}, "message": {"id": "m-1"}}

    client = ClosedClient()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    res = threads_mcp.call_tool("thread_reply", {"thread_id": "th-1", "text": "메모"})
    assert res["thread"]["status"] == "closed"
    assert res["stayed_closed"] is True
    assert "did not reopen it" in res["closed_note"] and "user" in res["closed_note"]
    tools = {t["name"]: t for t in threads_mcp.TOOLS}
    assert "does NOT reopen it" in tools["thread_reply"]["description"]
    assert "stayed_closed" in tools["thread_reply"]["description"]
    body = prompt_packs.shipped("mcp-threads").body
    assert "does not reopen a closed" in body and "stayed_closed" in body   # the pack says the rule too

    open_res = Client()
    monkeypatch.setattr(threads_mcp, "_client", lambda: open_res)
    plain = threads_mcp.call_tool("thread_reply", {"thread_id": "th-1", "text": "메모"})
    assert "stayed_closed" not in plain


def test_a_reply_carries_the_messages_it_embeds(monkeypatch):
    """claunch-8aw16.10: thread_reply takes 'embeds' -- other threads' messages
    to show as cards in this one -- and the handler passes the references
    through as strings. The schema says what a reference looks like and that
    the card is resolved when the thread is read (the user chose a live
    reference), so a schema sentence that drifted or a handler that dropped
    the field turns this red."""
    client = Client()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    threads_mcp.call_tool("thread_reply", {"thread_id": "th-1", "text": "see this",
                                           "embeds": ["m-1a2b3c4d", "th-9f8e7d/m-5a6b7c8d"]})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/messages",
                                {"session": "s7", "text": "see this",
                                 "embeds": ["m-1a2b3c4d", "th-9f8e7d/m-5a6b7c8d"]})
    tools = {t["name"]: t for t in threads_mcp.TOOLS}
    prop = tools["thread_reply"]["inputSchema"]["properties"]["embeds"]
    assert prop["type"] == "array" and prop["items"]["type"] == "string"
    assert "m-xxxxxxxx" in prop["description"] and "<th-id>/m-xxxxxxxx" in prop["description"]
    assert "card" in prop["description"] and "read" in prop["description"]


class MessageClient(Client):
    """A client whose reads answer with a message carrying both names, the
    way the daemon's own responses do."""

    def __init__(self):
        super().__init__()
        self.msg = {"seq": 7, "id": "m-1a2b3c4d", "thread": "th-1", "author": "user",
                    "body": "hi", "at": "2026-11-15T00:00:00+00:00", "images": [], "kind": "message"}

    def get(self, path):
        self.calls.append(("GET", path))
        return {"thread": {"id": "th-1", "last": self.msg}, "messages": [self.msg], "more": False,
                "threads": [{"id": "th-1", "last": dict(self.msg)}], "guest_threads": []}


def test_reads_name_messages_by_id_and_drop_the_cursor(monkeypatch):
    """claunch-ioter: the agent's tools hand out one name per message, its id.
    ``seq`` stays in the daemon's responses (the pane answers a gate through
    ``/asks/{seq}/answer``), so it is dropped here rather than in the store."""
    client = MessageClient()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    read = threads_mcp.call_tool("thread_read", {"thread_id": "th-1", "full": True})
    assert "seq" not in read["messages"][0] and read["messages"][0]["id"] == "m-1a2b3c4d"
    assert "seq" not in read["thread"]["last"]
    brief = threads_mcp.call_tool("thread_read", {"thread_id": "th-1"})
    assert "seq" not in brief["messages"][0] and "last" not in brief["thread"]
    listed = threads_mcp.call_tool("thread_list", {})
    assert "seq" not in listed["threads"][0]["last"]
    # The daemon's own dict is untouched: the pane still needs the cursor.
    assert client.msg["seq"] == 7


def test_writes_also_hand_back_the_id_alone(monkeypatch):
    """The first time an agent sees its own message is the write's answer
    (`{thread, message}`), so those three returns mask the cursor too
    (claunch-ioter, review of 3dee5125a). A client that keeps the daemon's
    own shape would leak `seq` only here."""
    client = MessageClient()
    client.post = lambda path, body: {"thread": {"id": "th-1"}, "message": dict(client.msg)}
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    for name, args in (
        ("thread_reply", {"thread_id": "th-1", "text": "done"}),
        ("thread_ask", {"thread_id": "th-1", "text": "ok?"}),
        ("thread_open", {"title": "side", "text": "first"}),
    ):
        out = threads_mcp.call_tool(name, args)
        assert "seq" not in out["message"], name
        assert out["message"]["id"] == "m-1a2b3c4d", name


def test_after_takes_a_message_id(monkeypatch):
    """``after`` accepts the id a reader holds; the daemon resolves it."""
    client = Client()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    threads_mcp.call_tool("thread_read", {"thread_id": "th-1", "after": "m-1a2b3c4d"})
    assert parse_qs(urlsplit(client.calls[-1][1]).query)["after"] == ["m-1a2b3c4d"]
    threads_mcp.call_tool("thread_read", {"thread_id": "th-1", "after": 4})
    assert parse_qs(urlsplit(client.calls[-1][1]).query)["after"] == ["4"]
    tools = {t["name"]: t for t in threads_mcp.TOOLS}
    after = tools["thread_read"]["inputSchema"]["properties"]["after"]
    assert "string" in after["type"] and "m-xxxxxxxx" in after["description"]


def test_the_pack_says_the_id_is_the_only_name():
    """The rule the agent reads (claunch-ioter): name a message by its id."""
    body = prompt_packs.shipped("mcp-threads").body
    assert "seq" in body and "after=\"m-" in body
    assert "seq" in threads_mcp.__doc__


# -- brief answers (claunch-2ybw3.5) ------------------------------------------

class StoreClient:
    """The daemon's thread routes over a real store: enough of
    ``daemon/threads_api.py`` to answer what these tools send, so the answer
    sizes below are the store's own views, not a hand-made stand-in."""

    def __init__(self, store):
        self.store = store
        self.calls = []

    def get(self, path):
        self.calls.append(("GET", path))
        url = urlsplit(path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        tid = url.path.rsplit("/", 1)[-1]
        return self.store.read(tid, after=q.get("after") or 0, before=q.get("before") or None,
                               limit=int(q.get("limit") or 500), reader=q.get("reader") or "user",
                               unread=q.get("unread") in ("1", "true"), context=int(q.get("context") or 0),
                               tail=int(q.get("tail") or 0))

    def post(self, path, body):
        self.calls.append(("POST", path, body))
        tid = path.split("/")[3]
        return self.store.post(body["session"], tid, body.get("text"), reply_to=body.get("reply_to"))


class OldStoreClient(StoreClient):
    """A daemon from before the guest window (claunch-2ybw3.10): it does not
    know ``unread``/``context``/``tail`` and answers them as a plain read."""

    def get(self, path):
        self.calls.append(("GET", path))
        url = urlsplit(path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        tid = url.path.rsplit("/", 1)[-1]
        return self.store.read(tid, after=q.get("after") or 0, before=q.get("before") or None,
                               limit=int(q.get("limit") or 500), reader=q.get("reader") or "user")


def _thread(tmp_path, monkeypatch, *, messages: int):
    """A thread of ``messages`` user/agent pairs, the person having read it
    after every pair (one ``thread_reads`` row each -- the log that made
    every write's answer grow with the thread)."""
    import json as _json

    from claude_launcher.threads import store as S
    store = S.ThreadStore(tmp_path / f"t{messages}.sqlite3")
    tid = store.open("s7", "s7", "topic")["thread"]["id"]
    for i in range(messages):
        store.post("user", tid, f"question {i} " + "x" * 200)
        store.post("s7", tid, f"answer {i} " + "y" * 200)
        store.read(tid, reader="user", mark_read=True)
    client = StoreClient(store)
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    return store, tid, client, _json


def test_a_reply_answers_with_ids_not_the_thread(monkeypatch, tmp_path):
    """The write's default answer: the thread's id and status, the new
    message's id, the routing -- no read log, no last message, no body."""
    store, tid, _client, json = _thread(tmp_path, monkeypatch, messages=3)
    last_user = store.read(tid)["messages"][-2]["id"]
    out = threads_mcp.call_tool("thread_reply", {"thread_id": tid, "text": "z" * 500, "reply_to": last_user})
    assert out["thread"] == {"id": tid, "status": "open"}
    assert out["message"]["id"].startswith("m-") and out["message"]["reply_to"] == last_user
    text = json.dumps(out)
    assert "user_reads" not in text and "last" not in out["thread"] and "z" * 50 not in text
    full = threads_mcp.call_tool("thread_reply", {"thread_id": tid, "text": "again", "full": True})
    assert len(full["thread"]["user_reads"]) == 3 and full["message"]["body"] == "again"
    assert full["thread"]["last"]["body"] == "again" and "seq" not in full["message"]


def test_a_write_answer_does_not_grow_with_the_thread(monkeypatch, tmp_path):
    """The O(N^2) the issue measured: each answer carried every read row, so N
    replies cost N rows each. The brief answer is the same size at 2 and 60."""
    import json
    sizes = {}
    for n in (2, 60):
        _store, tid, _client, _ = _thread(tmp_path, monkeypatch, messages=n)
        brief = threads_mcp.call_tool("thread_reply", {"thread_id": tid, "text": "same text"})
        full = threads_mcp.call_tool("thread_reply", {"thread_id": tid, "text": "same text", "full": True})
        sizes[n] = (len(json.dumps(brief)), len(json.dumps(full)))
    assert sizes[2][0] == sizes[60][0]
    assert sizes[60][1] > sizes[2][1] + 58 * 40     # the full answer still carries the read log


def test_a_default_read_is_the_unread_and_five_before(monkeypatch, tmp_path):
    """No cursor: what this session has not read and READ_CONTEXT read
    messages before it, marked read; has_older says more precede them."""
    store, tid, client, _ = _thread(tmp_path, monkeypatch, messages=10)
    store.post("user", tid, "new one")
    store.post("user", tid, "new two")
    out = threads_mcp.call_tool("thread_read", {"thread_id": tid})
    bodies = [m["body"] for m in out["messages"]]
    assert bodies[-2:] == ["new one", "new two"]
    assert len(bodies) == threads_mcp.READ_CONTEXT + 2 and bodies[0].startswith("answer 7")
    assert out["has_older"] is True and "user_reads" not in out["thread"]
    assert all("seq" not in m for m in out["messages"])
    # read now: the next default read has nothing unread, only the context
    again = threads_mcp.call_tool("thread_read", {"thread_id": tid})
    assert [m["body"] for m in again["messages"]][-1] == "new two"
    assert len(again["messages"]) == threads_mcp.READ_CONTEXT
    # the peek named no reader: only the reads that return unread messages moved the position
    assert store.read(tid)["thread"]["agent_unread"] == 0
    # every message is still one call away
    whole = threads_mcp.call_tool("thread_read", {"thread_id": tid, "after": 0})
    assert len(whole["messages"]) == 22
    back = threads_mcp.call_tool("thread_read", {"thread_id": tid, "before": out["messages"][0]["id"],
                                                 "limit": 3})
    assert [m["body"][:10] for m in back["messages"]] == ["question 6", "answer 6 y", "question 7"]


def test_a_read_previews_each_body_and_full_restores_it(monkeypatch, tmp_path):
    """claunch-trh9f.16: paging to check a ``reply_to`` id or to skim a long
    thread paid for every body in full. A brief read cuts each body to
    ``BODY_PREVIEW`` characters and says the whole length in ``body_chars``
    with a ``note``; ``bodies="full"`` and ``full=true`` give the original
    back -- the two restore paths the parent accepted the plan on."""
    store, tid, _client, _ = _thread(tmp_path, monkeypatch, messages=2)
    whole = [m["body"] for m in store.read(tid)["messages"]]
    assert len(whole[0]) == len("question 0 ") + 200 > threads_mcp.BODY_PREVIEW   # the pairs are long enough to cut
    out = threads_mcp.call_tool("thread_read", {"thread_id": tid, "after": 0})
    m = out["messages"][0]
    assert len(m["body"]) == threads_mcp.BODY_PREVIEW + 1 and m["body"].endswith("…")
    assert m["body"][:-1] == whole[0][:threads_mcp.BODY_PREVIEW]
    assert m["body_chars"] == len(whole[0])
    assert "4 message body(ies)" in out["note"] and 'bodies="full"' in out["note"]
    by_arg = threads_mcp.call_tool("thread_read", {"thread_id": tid, "after": 0, "bodies": "full"})
    assert [x["body"] for x in by_arg["messages"]] == whole
    assert "body_chars" not in by_arg["messages"][0] and "note" not in by_arg
    by_full = threads_mcp.call_tool("thread_read", {"thread_id": tid, "after": 0, "full": True})
    assert [x["body"] for x in by_full["messages"]] == whole
    assert "user_reads" in by_full["thread"], "full=true is still the daemon's own answer"
    # a short body is not cut and still says how long it is
    store.post("user", tid, "short")
    tail = threads_mcp.call_tool("thread_read", {"thread_id": tid, "before": "0", "limit": 1})
    assert tail["messages"][0]["body"] == "short" and tail["messages"][0]["body_chars"] == 5


def test_a_preview_keeps_the_fields_a_reader_acts_on(monkeypatch, tmp_path):
    """The cut is on the body alone (the choice claunch-trh9f.16 records):
    images, the gate card in ``data``, ``reply_to`` and ``embeds`` stay, so a
    previewed read still says there is a picture to open, a gate to answer
    and a message the reply quotes."""
    from claude_launcher.threads import store as S
    store = S.ThreadStore(tmp_path / "fields.sqlite3")
    tid = store.open("user", "s7", "t", "first")["thread"]["id"]
    img = {"name": "0123456789abcdef0123.png", "type": "image/png", "bytes": 12}
    pic = store.post("s7", tid, "y" * 400, images=[img])["message"]["id"]
    ask = store.post("s7", tid, "z" * 400, kind="ask",
                     data={"type": "approve", "choices": [], "answer": None})["message"]["id"]
    store.post("s7", tid, "w" * 400, reply_to=pic, embeds=["m-1a2b3c4d", "th-9f8e7d/m-5a6b7c8d"])
    monkeypatch.setattr(threads_mcp, "_client", lambda: StoreClient(store))
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    out = threads_mcp.call_tool("thread_read", {"thread_id": tid, "after": 0})
    by_id = {m["id"]: m for m in out["messages"]}
    assert by_id[pic]["images"] == [img] and len(by_id[pic]["body"]) <= threads_mcp.BODY_PREVIEW + 1
    assert by_id[ask]["data"] == {"type": "approve", "choices": [], "answer": None}
    assert by_id[ask]["kind"] == "ask"
    quoted = [m for m in out["messages"] if m.get("reply_to")][0]
    stored = store.read(tid)["messages"][-1]
    assert quoted["reply_to"] == pic and quoted["embeds"] == stored["embeds"]


def test_a_read_says_where_the_next_page_starts(monkeypatch, tmp_path):
    """claunch-trh9f.16: the daemon's ``next`` (the id the next page starts
    after) reaches the tool answer, so a caller pages with
    ``after=<next>`` instead of unpacking the last message."""
    _store, tid, _client, _ = _thread(tmp_path, monkeypatch, messages=3)
    first = threads_mcp.call_tool("thread_read", {"thread_id": tid, "after": 0, "limit": 2})
    assert first["more"] is True and first["next"] == first["messages"][-1]["id"]
    rest = threads_mcp.call_tool("thread_read", {"thread_id": tid, "after": first["next"], "limit": 2})
    assert [m["body"][:8] for m in rest["messages"]] == ["question", "answer 1"]
    assert rest["more"] is True and rest["next"] == rest["messages"][-1]["id"]
    last = threads_mcp.call_tool("thread_read", {"thread_id": tid, "after": rest["next"], "limit": 2})
    assert [m["body"][:8] for m in last["messages"]] == ["question", "answer 2"]
    assert last["more"] is False and "next" not in last


def test_bodies_is_preview_or_full(monkeypatch):
    """The schema names the two values, and a call that passes another one is
    refused here rather than silently answered as a preview."""
    client = Client()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    prop = {t["name"]: t for t in threads_mcp.TOOLS}["thread_read"]["inputSchema"]["properties"]["bodies"]
    assert prop["enum"] == ["preview", "full"] and str(threads_mcp.BODY_PREVIEW) in prop["description"]
    with pytest.raises(threads_mcp.ThreadMcpError, match="bodies"):
        threads_mcp.call_tool("thread_read", {"thread_id": "th-1", "bodies": "some"})
    assert client.calls == [], "the refusal comes before any request"


def test_a_never_read_thread_reads_whole(monkeypatch, tmp_path):
    """An owner that has read nothing gets every message (all unread)."""
    from claude_launcher.threads import store as S
    store = S.ThreadStore(tmp_path / "fresh.sqlite3")
    tid = store.open("user", "s7", "from the person", "first")["thread"]["id"]
    for i in range(7):
        store.post("user", tid, f"more {i}")
    monkeypatch.setattr(threads_mcp, "_client", lambda: StoreClient(store))
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    out = threads_mcp.call_tool("thread_read", {"thread_id": tid})
    assert len(out["messages"]) == 8 and out["has_older"] is False


def test_a_guest_default_read_is_the_newest(monkeypatch, tmp_path):
    """A guest's read position is not in the daemon's answer: it gets the
    newest GUEST_TAIL messages, read as itself (the guest cursor moves)."""
    store, tid, client, _ = _thread(tmp_path, monkeypatch, messages=12)
    store.invite("s7", tid, "s9")
    monkeypatch.setenv("CLAUNCH_SESSION", "s9")
    out = threads_mcp.call_tool("thread_read", {"thread_id": tid})
    assert len(out["messages"]) == threads_mcp.GUEST_TAIL and out["has_older"] is True
    assert parse_qs(urlsplit(client.calls[-1][1]).query)["reader"] == ["s9"]


def _guest_reads(store, tid, client, monkeypatch):
    store.invite("s7", tid, "s9")
    monkeypatch.setenv("CLAUNCH_SESSION", "s9")
    first = threads_mcp.call_tool("thread_read", {"thread_id": tid})
    assert first["window"]["kind"] == "tail"                         # first read: the newest
    return first


def test_a_guest_default_read_starts_where_it_last_read(monkeypatch, tmp_path):
    """claunch-2ybw3.10: read_seq = k, then N > 10 more -- the guest's next
    default read is k+1 onwards with the READ_CONTEXT before, in one request
    after the peek, and the position ends on the last message."""
    store, tid, client, json = _thread(tmp_path, monkeypatch, messages=6)
    _guest_reads(store, tid, client, monkeypatch)
    for i in range(14):
        store.post("user", tid, f"late {i}")
    n = len(client.calls)
    out = threads_mcp.call_tool("thread_read", {"thread_id": tid})
    bodies = [m["body"] for m in out["messages"]]
    assert len(bodies) == threads_mcp.READ_CONTEXT + 14
    assert bodies[threads_mcp.READ_CONTEXT:] == [f"late {i}" for i in range(14)]
    assert bodies[0].startswith("answer 3") and out["has_older"] is True and out["more"] is False
    assert all("seq" not in m for m in out["messages"])
    sent = client.calls[n:]
    assert len(sent) == 2                                     # the peek and the window
    q = parse_qs(urlsplit(sent[-1][1]).query)
    assert q["reader"] == ["s9"] and q["unread"] == ["1"] and q["limit"] == [str(threads_mcp.GUEST_UNREAD)]
    assert store.list("s9")["guest_threads"][0]["guest"]["unread"] == 0
    # the size line of the issue: the same thread's guest default read, before and after
    store.post("user", tid, "one more")
    window = len(json.dumps(threads_mcp.call_tool("thread_read", {"thread_id": tid})))
    store.post("user", tid, "and one more")
    monkeypatch.setattr(threads_mcp, "_client", lambda: OldStoreClient(store))
    tail = len(json.dumps(threads_mcp.call_tool("thread_read", {"thread_id": tid})))
    print(f"guest default read, 1 unread: window {window} bytes, old tail {tail} bytes")
    assert window < tail


def test_a_guest_unread_run_past_the_cap_comes_in_two_reads(monkeypatch, tmp_path):
    store, tid, client, _ = _thread(tmp_path, monkeypatch, messages=2)
    _guest_reads(store, tid, client, monkeypatch)
    for i in range(60):
        store.post("user", tid, f"late {i}")
    one = threads_mcp.call_tool("thread_read", {"thread_id": tid})
    two = threads_mcp.call_tool("thread_read", {"thread_id": tid})
    assert one["more"] is True and two["more"] is False
    assert one["window"]["unread"] == threads_mcp.GUEST_UNREAD and two["window"]["unread"] == 10
    got = ([m["body"] for m in one["messages"]][one["window"]["context"]:]
           + [m["body"] for m in two["messages"]][two["window"]["context"]:])
    assert got == [f"late {i}" for i in range(60)]


def test_a_guest_default_read_on_an_old_daemon_is_the_newest(monkeypatch, tmp_path):
    """A daemon without the window answers no 'window': the guest gets the
    newest GUEST_TAIL, as every guest read was before."""
    store, tid, _client, _ = _thread(tmp_path, monkeypatch, messages=12)
    old = OldStoreClient(store)
    monkeypatch.setattr(threads_mcp, "_client", lambda: old)
    store.invite("s7", tid, "s9")
    monkeypatch.setenv("CLAUNCH_SESSION", "s9")
    out = threads_mcp.call_tool("thread_read", {"thread_id": tid})
    assert [m["body"][:9] for m in out["messages"]][-1] == "answer 11"
    assert len(out["messages"]) == threads_mcp.GUEST_TAIL and out["has_older"] is True


def test_the_list_drops_the_read_log(monkeypatch):
    """thread_list keeps a short last message per thread, not its body or the
    read log; full=true returns the daemon's rows."""
    class ListClient(Client):
        def get(self, path):
            self.calls.append(("GET", path))
            row = {"id": "th-1", "title": "t", "status": "open", "agent_unread": 2, "user_read": 9,
                   "user_reads": [{"seq": i, "at": "x"} for i in range(50)], "guests": [{"session": "s9"}],
                   "last": {"seq": 9, "id": "m-1a2b3c4d", "thread": "th-1", "author": "user",
                            "body": "b" * 1000, "at": "2026"}}
            return {"session": "s7", "threads": [row], "guest_threads": [dict(row, guest={"owner": "s1"})]}

    monkeypatch.setattr(threads_mcp, "_client", lambda: ListClient())
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    out = threads_mcp.call_tool("thread_list", {})
    t = out["threads"][0]
    assert "user_reads" not in t and t["guests"] == ["s9"] and t["agent_unread"] == 2
    assert t["last"]["id"] == "m-1a2b3c4d" and len(t["last"]["excerpt"]) == threads_mcp.EXCERPT
    assert out["guest_threads"][0]["guest"] == {"owner": "s1"}
    full = threads_mcp.call_tool("thread_list", {"full": True})
    assert len(full["threads"][0]["user_reads"]) == 50


def test_every_tool_offers_full():
    for tool in threads_mcp.TOOLS:
        assert "full" in tool["inputSchema"]["properties"], tool["name"]
    assert "before" in {t["name"]: t for t in threads_mcp.TOOLS}["thread_read"]["inputSchema"]["properties"]


# --- the read sizes and the brief default are daemon settings (claunch-2ybw3.16)

def test_the_settings_default_to_the_constants():
    """The keys' defaults in store.DAEMON_DEFAULTS are the constants, and a
    config without them reads as those constants."""
    from claude_launcher import store as launcher_store

    for key, (default, _low, _high) in threads_mcp.SETTINGS.items():
        assert launcher_store.DAEMON_DEFAULTS[key] == default, key
    assert launcher_store.DAEMON_DEFAULTS[threads_mcp.BRIEF_KEY] is True
    assert threads_mcp.policy({}) == {
        "thread_read_context": threads_mcp.READ_CONTEXT, "thread_guest_tail": threads_mcp.GUEST_TAIL,
        "thread_guest_unread": threads_mcp.GUEST_UNREAD, "thread_list_excerpt": threads_mcp.EXCERPT,
        threads_mcp.BRIEF_KEY: True}


def test_a_hand_edited_value_is_clamped_or_dropped():
    pol = threads_mcp.policy({"thread_read_context": 1000, "thread_guest_tail": 0,
                              "thread_guest_unread": "many", "thread_list_excerpt": True,
                              threads_mcp.BRIEF_KEY: "no"})
    assert pol["thread_read_context"] == 100 and pol["thread_guest_tail"] == 1
    assert pol["thread_guest_unread"] == threads_mcp.GUEST_UNREAD
    assert pol["thread_list_excerpt"] == threads_mcp.EXCERPT and pol[threads_mcp.BRIEF_KEY] is True


def test_an_owner_read_follows_a_changed_context_on_the_next_call(home, monkeypatch, tmp_path):
    """The setting is read from the settings file on every call: a value
    written between two calls of the same MCP process changes the second."""
    from claude_launcher import store as launcher_store

    store, tid, _client, _ = _thread(tmp_path, monkeypatch, messages=10)
    store.post("user", tid, "new one")
    first = threads_mcp.call_tool("thread_read", {"thread_id": tid})
    assert len(first["messages"]) == threads_mcp.READ_CONTEXT + 1
    launcher_store.set_daemon_field("thread_read_context", 2)
    store.post("user", tid, "new two")
    second = threads_mcp.call_tool("thread_read", {"thread_id": tid})
    assert [m["body"] for m in second["messages"]][-1] == "new two"
    assert len(second["messages"]) == 2 + 1


def test_a_guest_read_follows_changed_tail_and_unread(home, monkeypatch, tmp_path):
    from claude_launcher import store as launcher_store

    store, tid, client, _ = _thread(tmp_path, monkeypatch, messages=12)
    store.invite("s7", tid, "s9")
    monkeypatch.setenv("CLAUNCH_SESSION", "s9")
    launcher_store.set_daemon_field("thread_guest_tail", 3)
    launcher_store.set_daemon_field("thread_guest_unread", 4)
    launcher_store.set_daemon_field("thread_read_context", 1)
    first = threads_mcp.call_tool("thread_read", {"thread_id": tid})
    assert len(first["messages"]) == 3 and first["window"]["kind"] == "tail"
    for i in range(9):
        store.post("user", tid, f"late {i}")
    out = threads_mcp.call_tool("thread_read", {"thread_id": tid})
    q = parse_qs(urlsplit(client.calls[-1][1]).query)
    assert q["limit"] == ["4"] and q["tail"] == ["3"] and q["context"] == ["1"]
    assert [m["body"] for m in out["messages"]][1:] == [f"late {i}" for i in range(4)]
    assert out["more"] is True


def test_thread_list_follows_a_changed_excerpt(home, monkeypatch, tmp_path):
    from claude_launcher import store as launcher_store

    store, tid, client, _ = _thread(tmp_path, monkeypatch, messages=2)
    client.get = lambda path: {"threads": [store.read(tid)["thread"]]}
    launcher_store.set_daemon_field("thread_list_excerpt", 40)
    out = threads_mcp.call_tool("thread_list", {})
    excerpt = out["threads"][0]["last"]["excerpt"]
    assert len(excerpt) == 40 and excerpt.endswith("…")


def test_brief_off_makes_the_whole_answer_the_default(home, monkeypatch, tmp_path):
    """thread_reply_brief off: a call with no ``full`` gets the daemon's whole
    answer; ``full: false`` still asks for the brief one."""
    from claude_launcher import store as launcher_store

    _store, tid, _client, _ = _thread(tmp_path, monkeypatch, messages=3)
    brief = threads_mcp.call_tool("thread_reply", {"thread_id": tid, "text": "a"})
    assert "user_reads" not in brief["thread"]
    launcher_store.set_daemon_field(threads_mcp.BRIEF_KEY, False)
    whole = threads_mcp.call_tool("thread_reply", {"thread_id": tid, "text": "b"})
    assert len(whole["thread"]["user_reads"]) == 3 and whole["message"]["body"] == "b"
    asked = threads_mcp.call_tool("thread_reply", {"thread_id": tid, "text": "c", "full": False})
    assert "user_reads" not in asked["thread"]


def test_an_unreadable_config_keeps_the_defaults(monkeypatch):
    def broken():
        raise OSError("unreadable")
    monkeypatch.setattr(threads_mcp.store, "daemon_config", broken)
    assert threads_mcp.policy()["thread_read_context"] == threads_mcp.READ_CONTEXT
    assert threads_mcp.policy()[threads_mcp.BRIEF_KEY] is True


def test_thread_open_muted_and_thread_mute(monkeypatch):
    """claunch-1a6ol: ``muted`` on thread_open and thread_open_child, and the
    thread_mute tool's two routes."""
    client = Client()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    tools = {t["name"]: t for t in threads_mcp.TOOLS}
    assert "muted" in tools["thread_open"]["inputSchema"]["properties"]
    assert "muted" in tools["thread_open_child"]["inputSchema"]["properties"]
    threads_mcp.call_tool("thread_open", {"title": "review", "muted": True})
    assert client.calls[-1] == ("POST", "/api/threads", {"session": "s7", "title": "review", "muted": True})
    threads_mcp.call_tool("thread_open", {"title": "side", "muted": False})
    assert "muted" not in client.calls[-1][2]
    threads_mcp.call_tool("thread_open_child", {"child": "c1", "muted": False})
    assert client.calls[-1][2] == {"session": "s7", "child": "c1", "muted": False}
    threads_mcp.call_tool("thread_open_child", {"child": "c1"})
    assert "muted" not in client.calls[-1][2]
    threads_mcp.call_tool("thread_mute", {"thread_id": "th-1"})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/mute", {"session": "s7"})
    threads_mcp.call_tool("thread_mute", {"thread_id": "th-1", "muted": False})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/unmute", {"session": "s7"})


def test_the_mcp_threads_pack_names_thread_mute():
    body = prompt_packs.shipped("mcp-threads").body
    assert "thread_mute" in body and "@user" in body


# -- the agent's own summary of the thread's subject (claunch-f9q9z) --------

class TopicClient(Client):
    """The daemon's answer to a topic write, and a thread that carries one."""

    def __init__(self):
        super().__init__()
        self.get_doc = {
            "threads": [
                {"id": "th-1", "session": "s7", "title": "사용자가 정한 제목", "status": "open",
                 "topic_summary": "요약: 로그 형식을 json으로 바꿀지", "topic_by": "agent",
                 "topic_at": "2026-11-25T00:00:00+00:00"},
                {"id": "th-2", "session": "s7", "title": "요약 없는 쓰레드", "status": "open"},
            ],
            "open": 2, "agent_seq": 0,
        }

    def get(self, path):
        self.calls.append(("GET", path))
        return self.get_doc

    def post(self, path, body):
        self.calls.append(("POST", path, body))
        return {"thread": {"id": "th-1", "status": "open",
                           "topic_summary": body.get("summary") or None}}


def test_thread_topic_writes_the_summary_and_not_the_title(monkeypatch):
    client = TopicClient()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    res = threads_mcp.call_tool("thread_topic", {"thread_id": "th-1", "summary": "로그 형식 결정"})
    assert client.calls[-1] == ("POST", "/api/threads/th-1/topic",
                                {"session": "s7", "summary": "로그 형식 결정"})
    # The brief write answer names the thread; the title is not a field it
    # ever sends, and an empty summary is the clear.
    assert res["thread"]["id"] == "th-1"
    threads_mcp.call_tool("thread_topic", {"thread_id": "th-1"})
    assert client.calls[-1][2] == {"session": "s7", "summary": ""}


def test_the_pack_narrows_when_a_summary_is_written():
    """claunch-f9q9z.1: the rule says which answers move the subject and
    which do not, and that the person's own refresh request is always
    written. Without the narrow half, a session rewrote the summary on every
    turn and the field stopped telling the user anything new."""
    body = prompt_packs.shipped("mcp-threads").body
    assert "is not a subject move" in body, "a follow-up, a confirmation and a progress report are told apart"
    assert "the pane's ↻ button" in body, "the refresh request is named where a session reads the rule"
    assert "do not write — say" in body, "an unchanged value is said, not rewritten"


def test_thread_list_carries_the_summary_beside_the_title(monkeypatch):
    client = TopicClient()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    doc = threads_mcp.call_tool("thread_list", {})
    first, second = doc["threads"]
    assert first["title"] == "사용자가 정한 제목"
    assert first["topic_summary"] == "요약: 로그 형식을 json으로 바꿀지" and first["topic_by"] == "agent"
    assert "topic_summary" not in second




# -- thread_work_report (claunch-z9bx5) ----------------------------------------

class WorkClient:
    def __init__(self):
        self.calls = []

    def post(self, path, body, **kw):
        self.calls.append(("POST", path, body))
        if path == "/api/threads":
            return {"thread": {"id": "th-new", "status": "open", "title": body["title"]}}
        return {"thread": {"id": path.split("/")[3], "status": "open"},
                "message": {"id": "m-0000beef", "kind": "message", "body": "long text form"}}


WORK_ITEMS = [{"title": "서기 장부 회귀", "state": "doing", "issue": "gds6-acsq", "sessions": ["s7-a"],
               "note": "코딩 중"}]


def test_thread_work_report_posts_the_rows_as_work(monkeypatch):
    client = WorkClient()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    res = threads_mcp.call_tool("thread_work_report", {
        "thread_id": "th-1", "heading": "진행 상황", "text": "한 건 착지", "items": WORK_ITEMS})
    assert client.calls == [("POST", "/api/threads/th-1/messages", {
        "session": "s7", "text": "한 건 착지", "work": {"items": WORK_ITEMS, "heading": "진행 상황"}})]
    # The brief answer names what was written, not the body.
    assert res == {"thread": {"id": "th-1", "status": "open"}, "message": {"id": "m-0000beef"}}


def test_thread_work_report_opens_a_thread_when_given_a_title(monkeypatch):
    client = WorkClient()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    res = threads_mcp.call_tool("thread_work_report", {"thread_title": "gds6 진행 상황", "items": WORK_ITEMS})
    assert client.calls[0] == ("POST", "/api/threads", {"session": "s7", "title": "gds6 진행 상황"})
    assert client.calls[1] == ("POST", "/api/threads/th-new/messages",
                               {"session": "s7", "text": "", "work": {"items": WORK_ITEMS}})
    assert res["thread"]["id"] == "th-new" and res["opened"] is True


@pytest.mark.parametrize("args, says", [
    ({"items": WORK_ITEMS}, "thread_id (an existing thread) or thread_title"),
    ({"thread_id": "th-1", "thread_title": "x", "items": WORK_ITEMS}, "not both"),
    ({"thread_title": "x", "items": [{"title": "x", "state": "coding"}]}, "state is one of"),
    ({"thread_id": "th-1", "items": []}, "non-empty list"),
    # Every field inside its own limit, the text form past the body's.
    ({"thread_title": "x", "items": [{"title": "t" * 300, "state": "doing", "note": "n" * 500}] * 30},
     "work report as text is"),
    ({"thread_title": "x", "text": "l" * 19990, "items": WORK_ITEMS}, "work report as text is"),
])
def test_thread_work_report_refuses_before_it_writes(monkeypatch, args, says):
    """A refused report reaches no endpoint -- in particular it does not
    leave an empty thread behind when it was to open one."""
    client = WorkClient()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    with pytest.raises(threads_mcp.ThreadMcpError) as err:
        threads_mcp.call_tool("thread_work_report", args)
    assert says in str(err.value)
    assert client.calls == []


# -- thread_shell_request (claunch-ontps) --------------------------------------

class ShellRequestClient(WorkClient):
    def post(self, path, body):
        if path.endswith("/shell/suggestions"):
            self.calls.append(("POST", path, body))
            return {"suggestion": {"id": "sh-abc123", "state": "pending", "text": body["text"]}}
        return super().post(path, body)


def test_thread_shell_request_proposes_then_posts_the_card(monkeypatch):
    client = ShellRequestClient()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    res = threads_mcp.call_tool("thread_shell_request", {
        "thread_title": "실행 요청", "text": "claunch daemon status", "why": "상태 확인", "lead": "부탁합니다"})
    assert client.calls == [
        ("POST", "/api/sessions/s7/shell/suggestions",
         {"session": "s7", "text": "claunch daemon status", "why": "상태 확인"}),
        ("POST", "/api/threads", {"session": "s7", "title": "실행 요청"}),
        ("POST", "/api/threads/th-new/messages", {"session": "s7", "text": "부탁합니다", "shell": "sh-abc123"}),
    ]
    assert res["suggestion"] == "sh-abc123" and res["proposed"] is True and res["opened"] is True


def test_thread_shell_request_posts_a_proposal_already_made(monkeypatch):
    client = ShellRequestClient()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    res = threads_mcp.call_tool("thread_shell_request", {"thread_id": "th-1", "suggestion": "sh-0a1b2c"})
    assert client.calls == [("POST", "/api/threads/th-1/messages",
                             {"session": "s7", "text": "", "shell": "sh-0a1b2c"})]
    assert res["suggestion"] == "sh-0a1b2c" and "proposed" not in res and "opened" not in res


@pytest.mark.parametrize("args, says", [
    ({"text": "ls"}, "thread_id (an existing thread) or thread_title"),
    ({"thread_id": "th-1", "thread_title": "x", "text": "ls"}, "not both"),
    ({"thread_id": "th-1"}, "give text"),
    ({"thread_id": "th-1", "text": "ls", "suggestion": "sh-abc123"}, "not both"),
    ({"thread_id": "th-1", "suggestion": "ls -la"}, "proposal id"),
])
def test_thread_shell_request_refuses_before_it_writes(monkeypatch, args, says):
    client = ShellRequestClient()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    with pytest.raises(threads_mcp.ThreadMcpError) as err:
        threads_mcp.call_tool("thread_shell_request", args)
    assert says in str(err.value)
    assert client.calls == []


def test_the_shell_request_tool_is_listed():
    names = [t["name"] for t in threads_mcp.TOOLS]
    assert "thread_shell_request" in names
    assert "thread_shell_request" in threads_mcp.INSTRUCTIONS


def test_a_brief_read_does_not_carry_a_work_reports_rows_twice():
    doc = {"messages": [{"id": "m-1", "body": "**작업 현황** (1건)\n- [예정] x",
                         "data": {"work_report": {"items": [{"title": "x", "state": "todo"}]}}},
                        {"id": "m-2", "body": "plain"}]}
    out = threads_mcp._brief_read(doc, "full")
    assert out["messages"][0]["data"] == {"work_report": {"items": 1}}
    assert out["messages"][0]["body"].endswith("- [예정] x") and out["messages"][1] == {"id": "m-2", "body": "plain"}


def test_the_work_report_tool_is_listed_with_the_stores_states():
    tool = next(t for t in threads_mcp.TOOLS if t["name"] == "thread_work_report")
    item = tool["inputSchema"]["properties"]["items"]["items"]
    assert item["properties"]["state"]["enum"] == list(threads_mcp.WORK_STATES)
    assert item["required"] == ["title", "state"]
    assert "thread_work_report" in threads_mcp.INSTRUCTIONS


# -- thread_link_card (claunch-qssy1) --------------------------------------------

LINK_ROUTE = "#/frames/f1?tab=delivery&decision=impl.44b7e02213e3"


def test_thread_link_card_posts_the_fields_as_link(monkeypatch):
    client = WorkClient()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    threads_mcp.call_tool("thread_link_card", {
        "thread_id": "th-1", "workspace": "shelter-zero", "path": LINK_ROUTE, "title": "결정",
        "question": "앞점 연장?", "waiting_session": "s7-w3", "worker": ""})
    assert client.calls == [("POST", "/api/threads/th-1/messages", {
        "session": "s7", "text": "", "link": {"workspace": "shelter-zero", "path": LINK_ROUTE, "title": "결정",
                                              "question": "앞점 연장?", "waiting_session": "s7-w3"}})]


def test_thread_link_card_opens_a_thread_only_for_a_card_the_store_takes(monkeypatch):
    client = WorkClient()
    monkeypatch.setattr(threads_mcp, "_client", lambda: client)
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    import pytest as _pytest
    with _pytest.raises(threads_mcp.ThreadMcpError, match="hash route"):
        threads_mcp.call_tool("thread_link_card", {"thread_title": "gds6", "workspace": "ws",
                                                   "path": "https://evil.example/", "title": "t"})
    assert client.calls == []
    res = threads_mcp.call_tool("thread_link_card", {"thread_title": "gds6", "workspace": "ws",
                                                     "path": LINK_ROUTE, "title": "t"})
    assert [c[1] for c in client.calls] == ["/api/threads", "/api/threads/th-new/messages"]
    assert res.get("opened") is True
    tool = next(t for t in threads_mcp.TOOLS if t["name"] == "thread_link_card")
    assert tool["inputSchema"]["required"] == ["workspace", "path", "title"]
    assert "thread_link_card" in threads_mcp.INSTRUCTIONS


def test_thread_link_card_waits_longer_than_the_daemons_cold_table_wait(monkeypatch):
    from claude_launcher import thread_link_cards
    seen = []

    class Client(WorkClient):
        def post(self, path, body, **kw):
            seen.append(kw.get("timeout"))
            return super().post(path, body)

    monkeypatch.setattr(threads_mcp, "_client", lambda: Client())
    monkeypatch.setenv("CLAUNCH_SESSION", "s7")
    threads_mcp.call_tool("thread_link_card", {"thread_id": "th-1", "workspace": "ws", "path": LINK_ROUTE,
                                               "title": "t"})
    assert seen == [thread_link_cards.POST_CLIENT_TIMEOUT]
    assert thread_link_cards.POST_CLIENT_TIMEOUT > thread_link_cards.POST_COLD_WAIT
