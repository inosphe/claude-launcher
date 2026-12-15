"""Thread embed card kinds (claunch-gi2ru).

The registry (``thread_cards``) declares each kind's grammar, read-time
resolve and action; the message and plan kinds moved onto it without
changing a field (their cards are pinned in test_threads_api.py), and the
gds6 design-decision kind is the first external one. Its gds6 is a fake HTTP
server here speaking the CONTRACT (gds6-0qw1.63.2, API SHAPE @ 3f39f80f):
GET decisions/<key> and POST .../pick, 409 for a stale round and for a
decision still proposing.
"""
import dataclasses
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from claude_launcher import planner_http, thread_cards, thread_cards_gds6 as G
from claude_launcher.daemon import actors

from test_threads_api import run


# -- the registry ----------------------------------------------------------------

def test_the_kinds_are_registered_with_message_last():
    names = [k.name for k in thread_cards.KINDS]
    assert names[-1] == "message" and {"plan", "gds6"} <= set(names)


def test_every_written_form_parses_to_its_stored_reference():
    got = thread_cards.parse_embeds([
        "m-0123abcd", "th-abcdef01/m-0123abcd",          # one message, written twice
        "plan:s1/p-x", {"plan": {"session": "s1", "item": "p-x"}},
        "gds6:ws1/run-1/d-key", {"gds6": {"ws": "ws1", "run": "run-1", "key": "d-key"}},
        "gds6:ws1/run-1/d-other"])
    assert got == [{"thread": "", "id": "m-0123abcd"},
                   {"plan": {"session": "s1", "item": "p-x"}},
                   {"gds6": {"ws": "ws1", "run": "run-1", "key": "d-key"}},
                   {"gds6": {"ws": "ws1", "run": "run-1", "key": "d-other"}}]
    assert thread_cards.parse_embeds([]) is None


@pytest.mark.parametrize("bad", ["gds6:", "gds6:ws/run", "gds6:ws//key", "gds6:a/b/c/d",
                                 {"gds6": {"ws": "w", "run": "r"}}, "plan:", "th-abcdef", "nothing"])
def test_a_malformed_reference_is_refused(bad):
    with pytest.raises(thread_cards.EmbedError):
        thread_cards.parse_embeds([bad])


def test_an_embeds_value_that_is_not_a_list_names_every_written_form():
    with pytest.raises(thread_cards.EmbedError) as err:
        thread_cards.parse_embeds("plan:s-1")
    text = str(err.value)
    assert text.startswith("embeds must be a list of references: write ")
    for kind in thread_cards.KINDS:
        assert kind.syntax in text
    assert "gds6:" in text


def test_a_kind_that_fails_leaves_its_cards_missing_and_the_others_resolve():
    def boom(ctx, refs):
        raise RuntimeError("down")
    kind = G.KIND
    broken = dataclasses.replace(kind, resolve=boom)
    thread_cards.register(broken)
    try:
        msgs = [{"embeds": [{"gds6": {"ws": "w", "run": "r", "key": "k"}},
                            {"plan": {"session": "s9", "item": "p"}}]}]
        thread_cards.resolve_messages(thread_cards.ReadContext({}, None, "user"), msgs)
        cards = msgs[0]["embed_cards"]
        assert cards[0]["status"] == "missing" and cards[0]["gds6"]["key"] == "k"
        assert cards[1]["status"] == "missing" and cards[1]["plan"]["session"] == "s9"
    finally:
        thread_cards.register(kind)


# -- a fake gds6 ------------------------------------------------------------------

class FakeGds6:
    """One decision per key, served the way the CONTRACT says."""

    def __init__(self):
        self.decisions = {}
        self.calls = []
        self.delay = 0.0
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

            def _key(self):
                parts = self.path.split("/")      # /w/<ws>/api/delivery/<run>/decisions/<key>[/pick]
                return parts[2], parts[5], parts[7]

            def do_GET(self):
                outer.calls.append(("GET", self.path, self.headers.get("Authorization")))
                time.sleep(outer.delay)
                ws, run_id, key = self._key()
                d = outer.decisions.get(key)
                if d is None:
                    return self._send(404, {"ok": False, "error": "no such decision"})
                if d.get("state") == "proposing":
                    return self._send(409, {"ok": False, "state": "proposing"})
                return self._send(200, {"ok": True, "ref": f"gds6:{ws}/{run_id}/{key}", "run_id": run_id,
                                        "frame_id": "fr-1", "key": key, "kind": "design", **d,
                                        "path": "/plane/#/frames/fr-1?tab=delivery"})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                outer.calls.append(("POST", self.path, body))
                ws, run_id, key = self._key()
                with outer.lock:
                    d = outer.decisions[key]
                    if d["state"] != "open" or body.get("round") != d["round"]:
                        return self._send(409, {"ok": False, "error": "stale",
                                                "round": d["round"] if d["state"] == "open" else None,
                                                "state": d["state"]})
                    previous = d.get("pick")
                    d["pick"] = {"option": body["option"], "by": body["by"], "at": "2026-12-14T00:00:00Z"}
                return self._send(200, {"ok": True, "ref": f"gds6:{ws}/{run_id}/{key}", "key": key,
                                        "round": d["round"], "state": "open", "pick": d["pick"],
                                        "previous": previous})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def add(self, key, **over):
        d = {"question": f"which {key}?", "rationale": "because",
             "options": [{"id": "a", "label": "A", "consequence": "a happens"},
                         {"id": "b", "label": "B", "consequence": "b happens"}],
             "recommended": "a", "round": 1, "state": "open", "pick": None, "chosen": None}
        d.update(over)
        self.decisions[key] = d

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def gds6(monkeypatch):
    fake = FakeGds6()
    table = {"ws1": [fake.url]}
    monkeypatch.setattr(G, "SERVERS", G.ServerTable(lambda: table))
    monkeypatch.setattr(G, "CACHE", G.Cache())
    monkeypatch.setattr(G, "FRAMES", G.Frames())
    monkeypatch.setattr("claude_launcher.milestone_gds6._public_for", lambda server: "https://relay.example/t/gds6")
    monkeypatch.setenv(planner_http.TOKEN_ENV, "tok-123")
    fake.table = table
    yield fake
    fake.close()


def ref(key, ws="ws1"):
    return {"gds6": {"ws": ws, "run": "run-1", "key": key}}


def ctx():
    return thread_cards.ReadContext({}, None, "user")


def test_a_decision_is_drawn_as_gds6_holds_it_with_the_token_and_a_public_link(gds6):
    gds6.add("d1", pick={"option": "b", "by": "person:kim", "at": "t"})
    (card,) = G.resolve(ctx(), [ref("d1")])
    assert card["status"] == "ok" and card["question"] == "which d1?" and card["rationale"] == "because"
    assert card["options"][1] == {"id": "b", "label": "B", "consequence": "b happens"}
    assert card["recommended"] == "a" and card["round"] == 1 and card["state"] == "open"
    assert card["pick"] == {"option": "b", "by": "person:kim", "at": "t"} and card["chosen"] is None
    # The link is the delivery screen under the public address, never gds6's own.
    assert card["link"] == "https://relay.example/t/gds6/w/ws1/plane/#/frames/fr-1?tab=delivery"
    assert gds6.calls[0] == ("GET", "/w/ws1/api/delivery/run-1/decisions/d1", "Bearer tok-123")


def test_a_proposing_decision_is_a_state_and_an_unknown_one_is_missing(gds6):
    gds6.add("d1", state="proposing")
    a, b = G.resolve(ctx(), [ref("d1"), ref("nope")])
    assert a["status"] == "ok" and a["state"] == "proposing" and a["options"] == []
    assert b["status"] == "missing" and "404" in b["why"]


def test_a_workspace_without_one_server_is_missing_with_the_reason(gds6):
    gds6.table["ws2"] = [gds6.url, "http://other:1"]
    none, two = G.resolve(ctx(), [ref("d1", ws="ws9"), ref("d1", ws="ws2")])
    assert none["status"] == "missing" and "planner" in none["why"]
    assert two["status"] == "missing" and "둘 이상" in two["why"]
    assert gds6.calls == []


def test_all_cards_of_a_read_share_one_deadline(gds6):
    for k in ("d1", "d2", "d3"):
        gds6.add(k)
    gds6.delay = 0.6
    started = time.monotonic()
    cards = G.resolve(ctx(), [ref("d1"), ref("d2"), ref("d3")], budget=0.3)
    took = time.monotonic() - started
    assert took < 0.55, took                  # one deadline, not one per card
    assert [c["status"] for c in cards] == ["remote"] * 3
    gds6.delay = 0.0
    time.sleep(0.7)                           # the late answers are not kept as cards
    assert all(c["status"] == "ok" for c in G.resolve(ctx(), [ref("d1"), ref("d2"), ref("d3")]))


def test_an_answer_is_cached_and_a_pick_drops_it(gds6):
    gds6.add("d1")
    G.resolve(ctx(), [ref("d1")])
    G.resolve(ctx(), [ref("d1")])
    assert [c[0] for c in gds6.calls] == ["GET"]
    status, answer = G.pick({}, ref("d1"), {"option": "b", "round": 1}, "person:me")
    assert status == 200 and answer["result"] == "recorded" and answer["previous"] is None
    assert answer["card"]["pick"]["option"] == "b"
    assert gds6.calls[1] == ("POST", "/w/ws1/api/delivery/run-1/decisions/d1/pick",
                             {"option": "b", "round": 1, "by": "person:me"})
    assert [c[0] for c in gds6.calls] == ["GET", "POST", "GET"]   # re-read after the pick
    status, answer = G.pick({}, ref("d1"), {"option": "a", "round": 1}, "person:me")
    assert answer["previous"]["option"] == "b"


def test_a_stale_round_is_409_with_the_open_round_and_a_fresh_card(gds6):
    gds6.add("d1", round=2)
    G.resolve(ctx(), [ref("d1")])
    status, answer = G.pick({}, ref("d1"), {"option": "a", "round": 1}, "person:me")
    assert status == 409 and answer["result"] == "stale" and answer["round"] == 2 and answer["state"] == "open"
    assert answer["card"]["round"] == 2
    gds6.decisions["d1"]["state"] = "closed"
    status, answer = G.pick({}, ref("d1"), {"option": "a", "round": 2}, "person:me")
    assert status == 409 and answer["round"] is None and answer["state"] == "closed"


def test_the_frames_remembered_are_bounded_and_the_least_recent_goes_first():
    frames = G.Frames(limit=2)
    frames.put(("w", "r", "a"), "fa")
    frames.put(("w", "r", "b"), "fb")
    assert frames.get(("w", "r", "a")) == "fa"       # a is now the most recent
    frames.put(("w", "r", "c"), "fc")
    assert len(frames) == 2 and ("w", "r", "b") not in frames
    assert frames.get(("w", "r", "b")) == "" and frames.get(("w", "r", "a")) == "fa"
    assert G.FRAMES_MAX == 512 and G.Frames().limit == G.FRAMES_MAX


def test_a_card_whose_frame_was_forgotten_is_drawn_without_a_link(monkeypatch, gds6):
    monkeypatch.setattr(G, "FRAMES", G.Frames(limit=1))
    gds6.add("d1")
    gds6.add("d2")
    G.resolve(ctx(), [ref("d1")])
    G.resolve(ctx(), [ref("d2")])                     # d1's frame is dropped
    assert ("ws1", "run-1", "d1") not in G.FRAMES
    # gds6 cannot answer for d1 now: the card says so, without a link, and raises nothing.
    del gds6.decisions["d1"]
    monkeypatch.setattr(G, "CACHE", G.Cache())
    (card,) = G.resolve(ctx(), [ref("d1")])
    assert card["status"] == "missing" and card["link"] == ""
    # Once gds6 answers again the frame comes back from the answer.
    gds6.add("d1")
    (card,) = G.resolve(ctx(), [ref("d1")])
    assert card["status"] == "ok" and card["link"].endswith("/frames/fr-1?tab=delivery")


def test_a_pick_needs_an_option_and_a_round(gds6):
    gds6.add("d1")
    assert G.pick({}, ref("d1"), {"round": 1}, "person:me")[0] == 400
    assert G.pick({}, ref("d1"), {"option": "a"}, "person:me")[0] == 400
    assert not [c for c in gds6.calls if c[0] == "POST"]


def test_the_person_is_named_by_the_os_login(monkeypatch):
    monkeypatch.setattr(G.getpass, "getuser", lambda: "kim")
    assert G.person_name() == "person:kim"


def test_the_server_table_reads_the_milestone_planner_blocks():
    blocks = {"a": [{"kind": "gds6", "server": "http://h:1/", "workspace": "ws1"}],
              "b": [{"server": "http://h:1", "workspace": "ws1"}, {"server": "http://g:2", "workspace": "ws2"},
                    {"kind": "other", "server": "http://x", "workspace": "ws3"}, {"workspace": "ws4"}]}
    assert G.collect_servers(["a", "b"], lambda d: blocks[d]) == {"ws1": ["http://h:1"], "ws2": ["http://g:2"]}


# -- through the thread routes ----------------------------------------------------

def test_a_thread_read_draws_the_card_and_only_the_person_picks(tmp_path, gds6):
    gds6.add("d1")

    async def scenario(req, mgr):
        a = await req("POST", "/api/threads", {"to": "s1", "title": "Decide", "text": "see"})
        tid = a["thread"]["id"]
        await req("POST", f"/api/threads/{tid}/messages",
                  {"session": "s1", "text": "pick one", "embeds": ["gds6:ws1/run-1/d1"]})
        page = await req("GET", f"/api/threads/{tid}")
        msg = [m for m in page["messages"] if m.get("embeds")][0]
        # The thread keeps the reference only -- gds6 is canonical.
        assert msg["embeds"] == [{"gds6": {"ws": "ws1", "run": "run-1", "key": "d1"}}]
        assert msg["embed_cards"][0]["question"] == "which d1?"
        path = f"/api/threads/{tid}/messages/{msg['id']}/cards/0"

        # An agent -- by header or by a body session -- and a bearer call are refused.
        await req("POST", path, {"option": "a", "round": 1}, status=403,
                  headers={actors.SESSION_HEADER: "s1"})
        await req("POST", path, {"option": "a", "round": 1, "session": "s1"}, status=403)
        await req("POST", path, {"option": "a", "round": 1}, status=403,
                  headers={"Authorization": "Bearer x"})
        assert not [c for c in gds6.calls if c[0] == "POST"]

        done = await req("POST", path, {"action": "pick", "option": "a", "round": 1})
        assert done["result"] == "recorded" and done["card"]["pick"]["option"] == "a"
        assert gds6.calls[-2][2]["by"].startswith("person:")
        stale = await req("POST", path, {"option": "b", "round": 7}, status=409)
        assert stale["round"] == 1
        await req("POST", f"/api/threads/{tid}/messages/{msg['id']}/cards/5", {"option": "a", "round": 1},
                  status=404)

        # A card kind without an action answers 400.
        await req("POST", f"/api/threads/{tid}/messages",
                  {"session": "s1", "text": "plan", "embeds": ["plan:s1/p-x"]})
        page = await req("GET", f"/api/threads/{tid}")
        plan_msg = [m for m in page["messages"] if m.get("embeds") and "plan" in m["embeds"][0]][0]
        await req("POST", f"/api/threads/{tid}/messages/{plan_msg['id']}/cards/0", {}, status=400)

        # gds6 down: the read still answers, the card says why.
        gds6.close()
        G.CACHE.clear()
        page = await req("GET", f"/api/threads/{tid}")
        card = [m for m in page["messages"] if m.get("embeds") and "gds6" in m["embeds"][0]][0]["embed_cards"][0]
        assert card["status"] in ("remote", "missing") and card["why"]
        assert card["link"].endswith("/frames/fr-1?tab=delivery")   # the frame read earlier

    run(tmp_path, scenario, names=("s1",), auth=True)
