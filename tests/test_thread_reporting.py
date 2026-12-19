"""Thread reporting mode (claunch-4bm7l): 1:1 with the thread-reporting pack.

The state is read from session_packs' records alone (the opening's packs,
held sends, off marks); the Packs pane's DELETE turns an opening pack off and
a send turns it back on; while on, every session reminder carries a Thread
reporting section with the session's recent open threads; the CLI makes the
pane's own calls. The nudge half is tests/test_thread_report_nudge.py.
"""

from __future__ import annotations

import types

import pytest

from claude_launcher import cli_threads, prompt_packs
from claude_launcher.daemon import session_packs, session_reminder, thread_reporting
from claude_launcher.threads import store as S

PACK = session_packs.THREAD_REPORTING


def _sdef(name="w1", packs=()):
    return types.SimpleNamespace(name=name, prompt_packs=list(packs), cwd=None)


def _given():
    body = prompt_packs.shipped(PACK).body
    return {"id": PACK, "text": body, "source": "package", "ticked": True}


def _row(pack, delivered=True):
    return {"pack": pack, "how": "sent", "text_id": "x", "at": "2026-12-19T00:00:00Z",
            "delivered": delivered}


# --------------------------------------------------------------------------- #
# the one state source
# --------------------------------------------------------------------------- #
def test_an_opening_pack_is_on_until_dropped_and_a_send_turns_it_back_on(home):
    sdef = _sdef(packs=[_given()])
    assert session_packs.thread_reporting("w1", sdef) == {"on": True, "why": "opening"}
    assert session_packs.drop("w1", PACK, given=True) is True
    assert session_packs.thread_reporting("w1", sdef) == {"on": False, "why": "off"}
    assert session_packs.off("w1").keys() == {PACK}
    # A second drop changes nothing.
    assert session_packs.drop("w1", PACK, given=True) is False
    # An undelivered send leaves it off; a delivered one clears the mark.
    session_packs.record_sent("w1", _row(PACK, delivered=False))
    assert session_packs.thread_reporting("w1", sdef)["on"] is False
    session_packs.record_sent("w1", _row(PACK))
    assert session_packs.thread_reporting("w1", sdef) == {"on": True, "why": "opening"}
    assert session_packs.off("w1") == {}


def test_a_held_send_is_on_and_a_drop_of_it_is_off(home):
    sdef = _sdef()
    assert session_packs.thread_reporting("w1", sdef) == {"on": False, "why": "absent"}
    session_packs.record_sent("w1", _row(PACK), text="body")
    assert session_packs.thread_reporting("w1", sdef) == {"on": True, "why": "sent"}
    assert session_packs.drop("w1", PACK) is True
    assert session_packs.thread_reporting("w1", sdef) == {"on": False, "why": "absent"}
    # Not the opening's pack: no off mark is left behind.
    assert session_packs.off("w1") == {}


def test_an_old_record_without_off_marks_still_reads(home):
    path = session_packs._path("w1")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"log": [], "held": {}}', encoding="utf-8")
    assert session_packs.off("w1") == {}
    assert session_packs.thread_reporting("w1", _sdef(packs=[_given()]))["on"] is True


def test_the_view_answers_the_state(home, tmp_path):
    mgr = types.SimpleNamespace(get=lambda name: types.SimpleNamespace(
        sdef=types.SimpleNamespace(name=name, prompt_packs=[_given()], cwd=str(tmp_path))))
    view = session_packs.view("w1", manager=mgr)
    assert view["thread_reporting"] == {"on": True, "why": "opening"}


# --------------------------------------------------------------------------- #
# the reminder section
# --------------------------------------------------------------------------- #
def test_the_shipped_pack_declares_the_reminder_section():
    text = thread_reporting.reminder_text(None)
    assert text and "thread_reply" in text and "thread_open" in text
    assert not text.lstrip().startswith("#"), "the heading is the reminder's own"


def test_a_workspace_copy_with_the_section_overrides_it(monkeypatch):
    from dataclasses import replace
    from pathlib import Path

    raw = "---\ntitle: t\ndescription: d\n---\n## x\n\n### r {#reminder}\n\nworkspace words\n"
    own = prompt_packs.Pack(id=PACK, title="t", description="d", body=raw, raw=raw,
                            source=prompt_packs.WORKSPACE)
    real = prompt_packs.pack_copy
    monkeypatch.setattr(prompt_packs, "pack_copy",
                        lambda ws, pid: own if ws is not None else real(ws, pid))
    assert thread_reporting.reminder_text(Path("ws")) == "workspace words"
    # A workspace copy without the section falls back to the shipped one.
    bare = replace(own, raw="## x\n\nnothing\n", body="## x\n")
    monkeypatch.setattr(prompt_packs, "pack_copy",
                        lambda ws, pid: bare if ws is not None else real(ws, pid))
    assert thread_reporting.reminder_text(Path("ws")) == thread_reporting.reminder_text(None)


def test_the_section_is_there_only_while_the_mode_is_on(home):
    recent = [{"id": "th-aaa111", "title": "deploy", "topic": "deploy plan",
               "at": "2026-12-19T01:00:00Z", "guest": False},
              {"id": "th-bbb222", "title": "review", "topic": None,
               "at": "2026-12-19T00:00:00Z", "guest": True}]
    on = _sdef(packs=[_given()])
    lines = thread_reporting.section("w1", on, workspace=None, recent=lambda n: recent)
    joined = "\n".join(lines)
    assert thread_reporting.reminder_text(None).splitlines()[0] in joined
    assert "- th-aaa111  deploy plan  (last write 2026-12-19T01:00:00Z)" in lines
    assert "- th-bbb222  review  (last write 2026-12-19T00:00:00Z, as guest)" in lines
    session_packs.drop("w1", PACK, given=True)
    assert thread_reporting.section("w1", on, workspace=None, recent=lambda n: recent) == []
    assert thread_reporting.section("w2", _sdef("w2"), workspace=None,
                                    recent=lambda n: recent) == []


def test_the_section_lists_at_most_five_and_survives_a_failing_read(home):
    many = [{"id": f"th-{i:06d}", "title": "t", "topic": None, "at": "x"} for i in range(8)]
    on = _sdef(packs=[_given()])
    lines = thread_reporting.section("w1", on, workspace=None, recent=lambda n: many)
    assert sum(1 for line in lines if line.startswith("- th-")) == thread_reporting.RECENT_LIMIT

    def boom(_name):
        raise RuntimeError("db gone")

    lines = thread_reporting.section("w1", on, workspace=None, recent=boom)
    assert "you have written in no open thread yet." in lines


def test_the_reminder_renders_it_before_the_temporary_instructions():
    block = session_reminder.reminder_block(
        "w1", roles=[], instructions="keep going", reporting=["report in threads"])
    assert "## Thread reporting\nreport in threads" in block
    assert block.index("## Thread reporting") < block.index("## Temporary instructions")
    assert "## Thread reporting" not in session_reminder.reminder_block("w1", roles=[])


# --------------------------------------------------------------------------- #
# the threads a session wrote in
# --------------------------------------------------------------------------- #
def test_recent_writes_are_the_open_threads_the_session_wrote_in(tmp_path):
    st = S.ThreadStore(tmp_path / "threads.sqlite3")
    own = [st.open("w1", "w1", f"mine {i}", f"m{i}")["thread"]["id"] for i in range(3)]
    other = st.open("w2", "w2", "theirs", "hello")["thread"]["id"]
    st.invite("w2", other, "w1")
    st.post("w1", other, "as guest")
    silent = st.open(S.USER, "w1", "user opened", "hi")["thread"]["id"]
    closed = st.open("w1", "w1", "done", "x")["thread"]["id"]
    st.set_status("w1", closed, "closed")
    st.post("w1", own[0], "latest")
    rows = st.recent_writes("w1")
    ids = [r["id"] for r in rows]
    assert ids[0] == own[0]
    assert set(ids) == {*own, other}
    assert silent not in ids and closed not in ids
    guest = next(r for r in rows if r["id"] == other)
    assert guest["guest"] is True and guest["title"] == "theirs"
    assert st.recent_writes("w1", limit=2) == rows[:2]
    assert st.recent_writes("w1", limit=0) == []
    assert st.recent_writes("nobody") == []


# --------------------------------------------------------------------------- #
# the CLI makes the pane's calls
# --------------------------------------------------------------------------- #
class _Client:
    def __init__(self):
        self.calls = []

    def get(self, path, **kw):
        self.calls.append(("GET", path, None))
        return {"thread_reporting": {"on": True, "why": "opening"}}

    def post(self, path, body=None, **kw):
        self.calls.append(("POST", path, body))
        return {"delivered": True, "thread_reporting": {"on": True, "why": "sent"}}

    def delete(self, path, **kw):
        self.calls.append(("DELETE", path, None))
        return {"thread_reporting": {"on": False, "why": "off"}}


@pytest.mark.parametrize("argv,call", [
    (["thread", "reporting", "w1"], ("GET", "/api/sessions/w1/packs", None)),
    (["thread", "reporting", "w1", "--on"],
     ("POST", "/api/sessions/w1/packs", {"pack": PACK})),
    (["thread", "reporting", "w1", "--off"],
     ("DELETE", f"/api/sessions/w1/packs?pack={PACK}", None)),
])
def test_the_cli_calls_the_packs_route(monkeypatch, capsys, argv, call):
    import argparse

    client = _Client()
    monkeypatch.setattr(cli_threads.daemon_client, "connect_with_diagnosis",
                        lambda: (client, None))
    p = argparse.ArgumentParser()
    cli_threads.register(p.add_subparsers(dest="command"))
    args = p.parse_args(argv)
    assert args.func(args) == 0
    assert client.calls == [call]
    assert "w1: thread reporting" in capsys.readouterr().out


def test_an_on_that_was_not_delivered_exits_1(monkeypatch, capsys):
    import argparse

    client = _Client()
    client.post = lambda path, body=None, **kw: {
        "delivered": False, "thread_reporting": {"on": False, "why": "absent"}}
    monkeypatch.setattr(cli_threads.daemon_client, "connect_with_diagnosis",
                        lambda: (client, None))
    p = argparse.ArgumentParser()
    cli_threads.register(p.add_subparsers(dest="command"))
    args = p.parse_args(["thread", "reporting", "w1", "--on"])
    assert args.func(args) == 1
    out = capsys.readouterr()
    assert "not delivered" in out.err and "w1: thread reporting off" in out.out


def test_the_cli_refuses_on_and_off_together():
    import argparse

    p = argparse.ArgumentParser()
    cli_threads.register(p.add_subparsers(dest="command"))
    with pytest.raises(SystemExit):
        p.parse_args(["thread", "reporting", "w1", "--on", "--off"])


def test_the_cli_and_the_daemon_name_the_same_pack():
    assert cli_threads.THREAD_REPORTING == session_packs.THREAD_REPORTING


# --------------------------------------------------------------------------- #
# the routes: DELETE turns an opening pack off; rows carry the state
# --------------------------------------------------------------------------- #
def test_the_packs_route_turns_an_opening_pack_off(home, tmp_path):
    import asyncio
    import sys
    import time

    from aiohttp.test_utils import TestClient, TestServer

    from claude_launcher import lineage, profile, store
    from claude_launcher.daemon.api import build_app
    from claude_launcher.daemon.harness import SessionDef
    from claude_launcher.daemon.manager import SessionManager

    store.update(lambda doc: doc.update(
        {"harnesses": {"py": {"command": [sys.executable, "-u", "-c", "print('x')"]}}}))
    if not profile.resolve("py").exists():
        lineage.set_harness(profile.create("py"), "py")
    mgr = SessionManager(idle_threshold=0.5, scrollback=200, restore_default=True)
    bearer = {"Authorization": "Bearer sekrit"}

    async def scenario():
        mgr.stage(SessionDef(name="w1", harness="py", cwd=str(tmp_path),
                             prompt_packs=[_given()]))
        app = build_app(mgr, "sekrit", started_at=time.monotonic())
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            resp = await client.get("/api/sessions/w1/packs", headers=bearer)
            assert (await resp.json())["thread_reporting"] == {"on": True, "why": "opening"}
            resp = await client.delete(f"/api/sessions/w1/packs?pack={PACK}", headers=bearer)
            out = await resp.json()
            assert out["dropped"] is True
            assert out["thread_reporting"] == {"on": False, "why": "off"}
            resp = await client.get("/api/sessions/w1/packs", headers=bearer)
            assert (await resp.json())["thread_reporting"]["on"] is False
            # A pack that is neither held nor the opening's: nothing to drop.
            resp = await client.delete("/api/sessions/w1/packs?pack=mcp-qa", headers=bearer)
            assert (await resp.json())["dropped"] is False
            assert session_packs.off("w1").keys() == {PACK}
        finally:
            await client.close()

    asyncio.run(scenario())
