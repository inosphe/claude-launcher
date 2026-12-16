"""A person stops a gds6 delivery run from a thread card (claunch-px83d).

gds6 is a fake HTTP server here speaking the stop CONTRACT of gds6-0qw1.68
(gds6 bdf98a47, scheduler-actions.ts ``parseCommon`` and ``stopRunByPerson``):
a session header must equal the body's ``caller`` (400 caller_mismatch); a
call without ``caller_kind`` is a judgement; ``caller_kind: person`` with a
session header is 403 person_not_allowed; ``expect`` that differs from the
run is 409 stale with a new judgement; an ended run is 409 run_ended.

What is pinned:
  * the header gateway (planner_http.prepare): a session's calls carry
    ``X-Gds6-Session: claunch:<session>``, equal to the scheduler body's
    ``caller``; a call made without a session carries none, and the gateway
    never reads ``CLAUNCH_SESSION`` from the environment;
  * the person's confirmation from the daemon goes without the header even
    when the daemon's own environment carries a ``CLAUNCH_SESSION``;
  * the stop card's reference keeps the judgement and the request id; 409
    stale replaces both in the stored message; a confirmed stop records the
    action and leaves STOPPED on the scope.
"""
import json
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from claude_launcher import (milestone, milestone_gds6, milestone_unlock, planner_http,
                             planner_scheduler as ps, thread_cards, thread_cards_gds6 as G,
                             thread_cards_gds6stop as S)
from claude_launcher.daemon import actors
from claude_launcher.threads import store as thread_store

from test_threads_api import run


class FakeStop:
    """One run, stopped the way gds6 bdf98a47 stops it."""

    def __init__(self):
        self.run = {"run_id": "run.5a1", "frame_id": "fr-7", "status": "reviewing",
                    "round": 2, "round_stage": "review", "scan_id": "sc-9", "commit_sha": "c0ffee"}
        self.calls = []
        self.actions = {}
        self.lock = threading.Lock()
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, doc):
                data = json.dumps(doc).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _refuse(self, status, code, msg, **extra):
                return self._send(status, {"ok": False, "error": msg, "code": code, **extra})

            def do_GET(self):
                outer.calls.append({"method": "GET", "path": self.path,
                                    "session": self.headers.get(planner_http.SESSION_HEADER)})
                return self._send(200, {"ok": True, "runs": [{**outer.run, "created_at": "2026-12-16"}]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                header = (self.headers.get(planner_http.SESSION_HEADER) or "").strip()
                outer.calls.append({"method": "POST", "path": self.path, "body": body, "session": header})
                if header and header != body.get("caller"):
                    return self._refuse(400, "caller_mismatch", "header and caller differ")
                person = body.get("caller_kind") == "person"
                if person and header:
                    return self._refuse(403, "person_not_allowed", "a person sends no session header")
                with outer.lock:
                    rid = body.get("request_id")
                    if rid in outer.actions:
                        return self._send(200, {"ok": True, "replayed": True, "written": True,
                                                **outer.actions[rid]})
                    r = outer.run
                    if r["status"] in ("done", "stopped"):
                        return self._refuse(409, "run_ended", f"ended ({r['status']})")
                    ev = {k: r[k] for k in ("run_id", "round", "round_stage", "scan_id", "commit_sha")}
                    judgement = {"kind": "stop_run", "needs_person": True, "run_id": r["run_id"],
                                 "frame_id": r["frame_id"], "evidence": ev, "revertible": False,
                                 "question": f"배달 실행 {r['run_id']}({r['frame_id']}, "
                                             f"{r['round_stage']} 단계 {r['round']}회차)를 중단할까요?",
                                 "recommendation": {"choice": "stop", "why": body.get("reason")}}
                    expect = body.get("expect") if person else None
                    if expect and any(expect.get(k) != ev[k] for k in ("round", "round_stage", "scan_id")):
                        return self._refuse(409, "stale", "the run moved on", written=False,
                                            **judgement, dry_run=False, action_id=None)
                    if not person or body.get("dry_run"):
                        return self._send(200, {"ok": True, "written": False, "action_id": None,
                                                **judgement})
                    r["status"] = "stopped"
                    act = {"action_id": f"act-{len(outer.actions) + 1}", "kind": "stop_run",
                           "run_id": r["run_id"], "caller": body["caller"]}
                    outer.actions[rid] = act
                    return self._send(201, {"ok": True, "written": True, "needs_person": True, **act})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def posts(self):
        return [c for c in self.calls if c["method"] == "POST"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def gds6(monkeypatch):
    fake = FakeStop()
    monkeypatch.setattr(G, "SERVERS", G.ServerTable(lambda: {"ws1": [fake.url]}))
    monkeypatch.setattr(G, "CACHE", G.Cache())
    monkeypatch.setattr("claude_launcher.milestone_gds6._public_for", lambda server: "https://relay.example/t/gds6")
    yield fake
    fake.close()


class NoScopes:
    """A board on which the target is not a scope: every read refuses, so
    ``unlock stop`` reads it as a frame id."""
    cwd = ""

    def __getattr__(self, name):
        def refuse(*a, **k):
            raise milestone.MilestoneError("no such scope")
        return refuse


def conn(fake, session=""):
    return {"server": fake.url, "workspace": "ws1", "milestone": "", "session": session}


# -- the header gateway ----------------------------------------------------------

def _req():
    return urllib.request.Request("http://planner.test/w/ws1/api/delivery", method="GET")


def test_the_gateway_names_a_session_only_when_it_is_given(monkeypatch):
    monkeypatch.setenv("CLAUNCH_SESSION", "from-the-environment")
    with_session = planner_http.prepare(_req(), session="s9")
    assert with_session.get_header(planner_http.SESSION_HEADER.capitalize()) == "claunch:s9"
    # Nothing given, nothing sent -- the environment is never read for it.
    without = planner_http.prepare(_req())
    assert without.get_header(planner_http.SESSION_HEADER.capitalize()) is None


def test_the_header_and_the_scheduler_caller_are_one_string(gds6):
    """s1433 DECISION (msg-b6fd4a93a934): the session header equals the
    scheduler body's caller; if the two drift apart gds6 answers 400."""
    c = conn(gds6, "s9")
    ps.stop_run(c, "run.5a1", caller=ps.caller_name("s9"), reason="r", dry_run=True)
    call = gds6.posts()[-1]
    assert call["session"] == call["body"]["caller"] == "claunch:s9"
    assert ps.caller_name("s9") == planner_http.session_value("s9")


def test_a_caller_that_is_not_the_sessions_is_refused_before_sending(gds6):
    with pytest.raises(ValueError, match="not this session's"):
        ps.stop_run(conn(gds6, "s9"), "run.5a1", caller="claunch:other", reason="r", dry_run=True)
    assert gds6.posts() == []


def test_the_milestone_client_carries_the_session_of_its_connection(gds6):
    """milestone_gds6.connection carries the session the CLI passes; every
    call through it sends the header, and a person's shell sends none."""
    planner = {"kind": "gds6", "server": gds6.url, "workspace": "ws1"}
    agent = milestone_gds6.connection(planner, "s9")
    milestone_gds6._call(agent, "GET", "/api/delivery", opener=planner_http._open, timeout=5)
    person = milestone_gds6.connection(planner)
    milestone_gds6._call(person, "GET", "/api/delivery", opener=planner_http._open, timeout=5)
    assert [c["session"] for c in gds6.calls] == ["claunch:s9", None]


def test_the_freeze_post_goes_through_the_gateway(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout=None, context=None):
        seen["session"] = req.get_header(planner_http.SESSION_HEADER.capitalize())
        raise OSError("not sent")
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(OSError):
        milestone._post("http://planner.test/w/ws/api/rule-ledger/freeze", {}, 1.0, session="s9")
    assert seen["session"] == "claunch:s9"


# -- the judgement and the card --------------------------------------------------

def test_a_session_judges_and_the_card_keeps_the_judgement(gds6):
    out = milestone_unlock.stop_judge(NoScopes(), "m1", "fr-7", reason="선행 범위가 없다",
                                      conn=conn(gds6, "s9"), caller=ps.caller_name("s9"),
                                      run="run.5a1")
    post = gds6.posts()[-1]
    assert post["session"] == "claunch:s9" and "caller_kind" not in post["body"]
    assert post["body"]["dry_run"] is True
    g = out["embed"][S.NAME]
    assert g["run"] == "run.5a1" and g["ws"] == "ws1" and g["frame"] == "fr-7"
    assert g["evidence"]["round"] == 2 and g["evidence"]["scan_id"] == "sc-9"
    # The card's request id is the press's, not the judgement call's.
    assert g["request_id"] != post["body"]["request_id"]
    assert gds6.run["status"] == "reviewing", "a session's call never stops the run"


def judged(gds6, **over):
    ref = milestone_unlock.stop_judge(NoScopes(), "m1", "fr-7", reason="why",
                                      conn=conn(gds6, "s9"), caller="claunch:s9",
                                      run="run.5a1")["embed"]
    ref[S.NAME].update(over)
    return thread_cards.parse_embeds([ref])[0]


def test_a_read_draws_the_judgement_and_what_gds6_says_now(gds6):
    ref = judged(gds6)
    card = S.resolve(thread_cards.ReadContext({}, None, "user"), [ref])[0]
    assert card["status"] == "ok" and card["state"] == "open" and card["moved"] is False
    assert card["link"].endswith("/frames/fr-7?tab=delivery")
    assert card["revertible"] is False
    # The read's judgement is the daemon's: no session header.
    assert gds6.posts()[-1]["session"] == ""
    gds6.run["round"] = 3
    G.CACHE.clear()
    card = S.resolve(thread_cards.ReadContext({}, None, "user"), [ref])[0]
    assert card["moved"] is True and card["live"]["round"] == 3
    gds6.run["status"] = "done"
    G.CACHE.clear()
    assert S.resolve(thread_cards.ReadContext({}, None, "user"), [ref])[0]["state"] == "ended"


def test_the_persons_stop_goes_without_the_session_header_whatever_the_daemon_carries(
        gds6, monkeypatch, tmp_path):
    # The daemon was started from a session's shell (claunch-2yiij).
    monkeypatch.setenv("CLAUNCH_SESSION", "the-shell-that-started-the-daemon")
    comments = []
    monkeypatch.setattr(milestone, "CliBoard",
                        lambda d: type("B", (), {"comment": lambda self, i, t: comments.append((d, i, t))})())
    ref = judged(gds6, scope="claunch-x1", board=str(tmp_path))
    status, ans = S.action(None, ref, {"action": "stop"}, "person:kim")
    assert status == 200 and ans["result"] == "stopped"
    post = gds6.posts()[-1]
    assert post["session"] == "", "a person's confirmation carries no session header"
    assert post["body"]["caller_kind"] == "person" and post["body"]["person"] == "person:kim"
    assert post["body"]["request_id"] == ref[S.NAME]["request_id"]
    assert post["body"]["expect"] == {"round": 2, "round_stage": "review", "scan_id": "sc-9"}
    assert gds6.run["status"] == "stopped"
    assert ans["embed"][S.NAME]["action_id"] == "act-1"
    assert ans["card"]["state"] == "stopped"
    assert comments and comments[0][1] == "claunch-x1" and comments[0][2].startswith("STOPPED: run run.5a1 action act-1")


def test_a_person_stop_with_a_session_is_refused_before_sending(gds6):
    with pytest.raises(ValueError, match="without a session"):
        ps.stop_run(conn(gds6, "s9"), "run.5a1", person="person:kim", caller="claunch:s9", reason="r")
    assert gds6.posts() == []


def test_a_run_that_moved_on_gives_a_new_judgement_and_a_new_request_id(gds6):
    ref = judged(gds6)
    gds6.run.update(round=3, scan_id="sc-10")
    status, ans = S.action(None, ref, {"action": "stop"}, "person:kim")
    assert status == 409 and ans["result"] == "stale"
    new = ans["embed"][S.NAME]
    assert new["evidence"]["round"] == 3 and new["evidence"]["scan_id"] == "sc-10"
    assert new["request_id"] != ref[S.NAME]["request_id"]
    assert "3회차" in new["question"]
    assert gds6.run["status"] == "reviewing"
    # The new pair is what the next press confirms.
    status, ans = S.action(None, thread_cards.parse_embeds([ans["embed"]])[0], {"action": "stop"},
                           "person:kim")
    assert status == 200 and gds6.run["status"] == "stopped"


def test_an_ended_run_is_ended_and_a_card_has_one_action(gds6):
    ref = judged(gds6)
    gds6.run["status"] = "done"
    status, ans = S.action(None, ref, {"action": "stop"}, "person:kim")
    assert status == 409 and ans["result"] == "ended" and ans["card"]["state"] == "ended"
    assert S.action(None, ref, {"action": "pick"}, "person:kim")[0] == 400


def test_the_reference_is_the_object_form_only():
    with pytest.raises(thread_cards.EmbedError):
        thread_cards.parse_ref("gds6stop:ws1/run.5a1")
    with pytest.raises(thread_cards.EmbedError):
        thread_cards.parse_ref({S.NAME: {"ws": "ws1", "run": "run.5a1"}})   # no judgement


# -- the stored reference --------------------------------------------------------

def test_set_embed_replaces_a_card_of_the_same_kind_only(tmp_path, gds6):
    st = thread_store.ThreadStore(tmp_path / "t.db")
    tid = st.open("s1", "s1", "t")["thread"]["id"]
    ref = judged(gds6)
    msg = st.post("s1", tid, "stop?", embeds=[ref, "gds6:ws1/run-1/d1"])["message"]
    new = {S.NAME: {**ref[S.NAME], "request_id": "claunch:s9:new"}}
    out = st.set_embed(tid, msg["id"], 0, new)
    assert out["embeds"][0][S.NAME]["request_id"] == "claunch:s9:new"
    with pytest.raises(thread_store.ThreadError):
        st.set_embed(tid, msg["id"], 1, new)        # a decision card stays one
    with pytest.raises(thread_store.NotFound):
        st.set_embed(tid, msg["id"], 5, new)


def test_the_thread_api_stores_the_new_judgement_and_refuses_an_agent(tmp_path, gds6):
    ref = judged(gds6)

    async def scenario(req, mgr):
        a = await req("POST", "/api/threads", {"to": "s1", "title": "Stop", "text": "see"})
        tid = a["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/messages",
                  {"session": "s1", "text": "stop?", "embeds": [ref]})
        page = await req("GET", f"/api/threads/{tid}")
        msg = [m for m in page["messages"] if m.get("embeds")][0]
        assert msg["embed_cards"][0]["state"] == "open"
        path = f"/api/threads/{tid}/messages/{msg['id']}/cards/0"
        await req("POST", path, {"action": "stop"}, status=403, headers={actors.SESSION_HEADER: "s1"})
        assert gds6.run["status"] == "reviewing"

        gds6.run.update(round=3, scan_id="sc-10")
        stale = await req("POST", path, {"action": "stop"}, status=409)
        assert stale["result"] == "stale" and "embed" not in stale
        page = await req("GET", f"/api/threads/{tid}")
        stored = [m for m in page["messages"] if m["id"] == msg["id"]][0]["embeds"][0][S.NAME]
        assert stored["evidence"]["round"] == 3
        assert stored["request_id"] != ref[S.NAME]["request_id"]

        done = await req("POST", path, {"action": "stop"})
        assert done["result"] == "stopped"
        assert gds6.posts()[-1]["body"]["request_id"] == stored["request_id"]
        page = await req("GET", f"/api/threads/{tid}")
        m = [m for m in page["messages"] if m["id"] == msg["id"]][0]
        assert m["embeds"][0][S.NAME]["action_id"] == "act-1"
        assert m["embed_cards"][0]["state"] == "stopped"

    run(tmp_path, scenario, names=("s1",), auth=True)


def test_a_frame_id_finds_its_newest_open_run_with_the_sessions_header(gds6):
    found = milestone_unlock.stop_run_of(NoScopes(), "m1", "fr-7", conn=conn(gds6, "s9"))
    assert found == {"run": "run.5a1", "scope": "", "frame": "fr-7"}
    get = [c for c in gds6.calls if c["method"] == "GET"][-1]
    assert "frame_id=fr-7" in get["path"] and get["session"] == "claunch:s9"
    gds6.run["status"] = "stopped"
    with pytest.raises(milestone.MilestoneError, match="no open run"):
        milestone_unlock.stop_run_of(NoScopes(), "m1", "fr-7", conn=conn(gds6, "s9"))


def test_the_caller_never_comes_from_the_environment(monkeypatch):
    """px83d review c: the daemon's CLAUNCH_SESSION is the shell that started
    it; a caller named from it would be recorded in gds6's audit."""
    monkeypatch.setenv("CLAUNCH_SESSION", "the-shell-that-started-the-daemon")
    assert ps.caller_name("") == "claunch:" + ps.NO_SESSION
    assert ps.caller_name("s9") == "claunch:s9"


def test_the_stopped_note_goes_to_the_board_the_daemon_names(gds6, monkeypatch, tmp_path):
    """px83d review b: the embed's board is the session's to write; where a
    person's press writes STOPPED is the posting session's checkout."""
    boards = []
    monkeypatch.setattr(milestone, "CliBoard",
                        lambda d: type("B", (), {"comment": lambda self, i, t: boards.append(d)})())
    ref = judged(gds6, scope="claunch-x1", board="C:/somewhere/else")
    assert S.with_board(ref, str(tmp_path))[S.NAME]["board"] == str(tmp_path)
    assert S.with_board(ref, "")[S.NAME]["board"] == ""

    async def scenario(req, mgr):
        a = await req("POST", "/api/threads", {"to": "s1", "title": "Stop", "text": "see"})
        tid = a["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/messages",
                  {"session": "s1", "text": "stop?", "embeds": [ref]})
        page = await req("GET", f"/api/threads/{tid}")
        msg = [m for m in page["messages"] if m.get("embeds")][0]
        done = await req("POST", f"/api/threads/{tid}/messages/{msg['id']}/cards/0", {"action": "stop"})
        assert done["result"] == "stopped"
        cwd = mgr.get("s1").sdef.cwd or ""
        assert boards == ([cwd] if cwd else []), boards
        assert "C:/somewhere/else" not in boards

    run(tmp_path, scenario, names=("s1",), auth=True)
